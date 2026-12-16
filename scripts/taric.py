"""TARIC quota page fetch + parse (same logic as eng/server.py)."""

import html
import re
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

TARIC_URL = "https://ec.europa.eu/taxation_customs/dds2/taric/quota_tariff_details.jsp"
CACHE_TTL = 10 * 60          # same order is fetched from TARIC at most once per 10 minutes
RETRY_PASSES = 4             # failed orders are asked again (TARIC answers 429 when asked too fast)
RETRY_PAUSE = 10             # seconds between passes
RETRY_LIMIT = 8 * 60         # no new pass after this many seconds
MAX_WORKERS = 6              # parallel TARIC requests (too many may get blocked)
ORDER_RE = re.compile(r"^09\.\d{4}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_cache = {}                  # key: (orderNo, startDate) -> (fetched_ts, item); lives while the instance is warm
_lock = threading.Lock()


def quarter_start(d: date) -> str:
    return date(d.year, (d.month - 1) // 3 * 3 + 1, 1).isoformat()


def previous_quarter_start(start: str) -> str:
    return quarter_start(date.fromisoformat(start) - timedelta(days=1))


def dmy_to_iso(s):
    if not s:
        return None
    d, m, y = s.split("-")
    return f"{y}-{m}-{d}"


def num(s):
    return float(s.replace(",", "")) if s else None


def parse_taric(page: str) -> dict:
    text = re.sub(r"<[^>]+>", " ", page)
    text = html.unescape(text).replace("\xa0", " ")
    text = re.sub(r"\s+", " ", text)

    def find(pattern):
        m = re.search(pattern, text)
        return m.group(1).strip() if m else None

    amount = num(find(r"\bAmount ([\d.,]+) ?Kilogram"))
    balance = num(find(r"\bBalance ([\d.,]+) ?Kilogram"))
    if amount is None or balance is None:
        raise ValueError("Amount/Balance not found on TARIC page (no quota for this period?)")
    awaiting = num(find(r"Total awaiting allocation ?\( ?indicative ?\) ?([\d.,]+)")) or 0.0
    validity = re.search(r"Validity period (\d{2}-\d{2}-\d{4}) ?- ?(\d{2}-\d{2}-\d{4})", text)

    return {
        "number": find(r"Order number (\d{6})\b"),
        "quota": amount / 1000,          # kg -> t
        "balance": balance / 1000,
        "awaiting": awaiting / 1000,
        # unused volume moved to the next quarter after closing (TARIC then shows Balance 0)
        "transferredOut": (num(find(r"Transferred Amount ([\d.,]+) ?Kilogram To ON")) or 0.0) / 1000,
        "transferredIn": (num(find(r"Transferred Amount ([\d.,]+) ?Kilogram From ON")) or 0.0) / 1000,
        "initialQuota": (num(find(r"Initial amount ([\d.,]+) ?Kilogram")) or amount) / 1000,
        "originLive": find(r"Origin (.+?) Initial amount"),
        "taricUpdated": dmy_to_iso(find(r"Last TARIC update: ?(\d{2}-\d{2}-\d{4})")),
        "periodStart": dmy_to_iso(validity.group(1)) if validity else None,
        "periodEnd": dmy_to_iso(validity.group(2)) if validity else None,
        "allocationDate": dmy_to_iso(find(r"Last allocation date (\d{2}-\d{2}-\d{4})")),
        "lastImportDate": dmy_to_iso(find(r"Last import date (\d{2}-\d{2}-\d{4})")),
        "exhaustionDate": dmy_to_iso(find(r"Exhaustion date (\d{2}-\d{2}-\d{4})")),
        "critical": find(r"Critical (Yes|No)"),
        "closedForDrawing": find(r"Closed for drawing requests (Yes|No)"),
    }


def wrong_page(i: dict, order_no: str, start: str):
    """TARIC sometimes sends a page with broken dates when it is busy; returns the reason, or None if fine"""
    if i["number"] != order_no.replace(".", ""):
        return "TARIC returned another order"
    def days(a, b):
        try:
            return (date.fromisoformat(b) - date.fromisoformat(a)).days
        except (TypeError, ValueError):
            return 99999
    if not (0 <= days(i["periodStart"], start) <= 366 and 27 <= days(start, i["periodEnd"]) <= 366):
        return "TARIC returned another period"
    if any(d and abs(days(d, start)) > 800 for d in (i["taricUpdated"], i["allocationDate"], i["lastImportDate"], i["exhaustionDate"])):
        return "TARIC returned broken dates"
    if i["allocationDate"] and i["lastImportDate"] and i["allocationDate"] < i["lastImportDate"]:
        return "TARIC returned broken dates"
    if abs(i["initialQuota"] + i["transferredIn"] - i["quota"]) > 0.01 or i["balance"] > i["quota"] + 0.01:
        return "TARIC figures do not add up"
    return None


def source_url(order_no: str, start: str) -> str:
    code = order_no.replace(".", "")
    return f"{TARIC_URL}?Code={code}&Lang=en&StartDate={start}"


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fetch_order(order_no: str, start: str, force: bool) -> dict:
    key = (order_no, start)
    now = time.time()
    with _lock:
        hit = _cache.get(key)
    if hit and not force and now - hit[0] < CACHE_TTL:
        return hit[1]

    url = source_url(order_no, start)
    item = {"orderNo": order_no, "sourceUrl": url, "error": None}
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (EU steel quota monitor)"})
        with urllib.request.urlopen(req, timeout=20) as res:
            page = res.read().decode("utf-8", errors="replace")
        read = parse_taric(page)
        why = wrong_page(read, order_no, start)
        if why:
            raise ValueError(why)
        del read["number"]
        item.update(read)
    except Exception as e:  # one failure does not stop the rest
        item["error"] = str(e)[:200]
    item["fetchedAt"] = now_iso()

    if not item["error"]:
        with _lock:
            _cache[key] = (now, item)
    return item


def fetch_many(orders, start, force):
    started = time.time()
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        items = list(ex.map(lambda o: fetch_order(o, start, force), orders))
        for _ in range(RETRY_PASSES - 1):
            failed = [n for n, i in enumerate(items) if i["error"]]
            # everything failing = TARIC is down; the caller decides whether to wait longer
            if not failed or len(failed) == len(items) or time.time() - started > RETRY_LIMIT:
                break
            time.sleep(RETRY_PAUSE)
            for n, item in zip(failed, ex.map(lambda n: fetch_order(orders[n], start, force), failed)):
                items[n] = item
    return {
        "start": start,
        "requested": len(orders),
        "success": sum(1 for i in items if not i["error"]),
        "failed": sum(1 for i in items if i["error"]),
        "seconds": round(time.time() - started, 1),
        "completedAt": now_iso(),
        "items": items,
    }
