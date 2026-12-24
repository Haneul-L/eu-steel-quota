"""Fetch every quota order from TARIC and save data/latest.json (run by GitHub Actions).

Also keeps the final result of every closed quarter in data/history/<quarter start>.json (list: index.json).

Two checks run by themselves and correct what they can:
  re-check      after each update, a second reading of a sample is compared with the saved values;
                any difference -> every order is read again (result in latest.json "check")
  carry-over    unused volume moved out of the closed quarter must equal the volume added to the new one;
                orders that differ are read again in both quarters (result in the history file "carry")

Orders that fail keep their previous value, so one bad fetch never blanks the site.
If TARIC is down for the whole run, the previous file is kept and the run only fails once data is stale.
Run locally:  py scripts/fetch_taric.py
"""

import json
import os
import random
import re
import time
from datetime import date, datetime, timezone

import taric

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CATALOG = os.path.join(ROOT, "catalog.js")
OUT_FILE = os.path.join(ROOT, "data", "latest.json")
RETRIES = 3                  # attempts when every request fails
RETRY_WAIT = 180             # seconds between attempts
HISTORY_DIR = os.path.join(ROOT, "data", "history")
HISTORY_DAYS = 7             # re-read the previous quarter once a week (late allocations still change it)
SETTLING_DAYS = 60           # ... but once a day in the first weeks, while TARIC closes it and moves unused volume
SAMPLE = 40                  # orders in the second reading, on top of all Türkiye orders
TOLERANCE = 0.01             # tonnes
FRESH_MINUTES = 100          # scheduled runs do nothing while complete data is younger than this
STALE_HOURS = 30             # only fail the run (GitHub e-mails the owner) when data is older than this


def read_catalog():
    """{order: (category, origin)}"""
    with open(CATALOG, encoding="utf-8") as f:
        rows = re.findall(r'\["(09\.\d{4})", *"([^"]+)", *"([^"]+)"', f.read())
    return {no: (cat, origin) for no, cat, origin in rows}


def read_categories():
    with open(CATALOG, encoding="utf-8") as f:
        block = f.read().split("categories:", 1)[1].split("orders:", 1)[0]
    return [list(m) for m in re.findall(r'\["(\w+)", *"([^"]+)"', block)]


def load(path):
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)


HISTORY_KEYS = ("quota", "initialQuota", "balance", "transferredOut", "transferredIn", "awaiting",
                "allocationDate", "exhaustionDate", "taricUpdated", "periodEnd", "fetchedAt")


def put_history(hist, fetched, catalog):
    for it in fetched:
        if it["error"] or it["periodStart"] != hist["start"]:
            continue
        cat, origin = catalog[it["orderNo"]]
        # our own figure: the last balance read before TARIC moves the unused volume to the next quarter
        ours = (hist["items"].get(it["orderNo"]) or {}).get("ours")
        if not it["transferredOut"]:
            ours = {"balance": it["balance"], "allocationDate": it["allocationDate"], "at": it["fetchedAt"]}
        hist["items"][it["orderNo"]] = {"orderNo": it["orderNo"], "cat": cat, "origin": origin,
                                        **{k: it[k] for k in HISTORY_KEYS}, **({"ours": ours} if ours else {})}


def update_previous_quarter(catalog, start):
    prev = taric.previous_quarter_start(start)
    path = os.path.join(HISTORY_DIR, prev + ".json")
    hist = load(path)
    now = datetime.now(timezone.utc)
    if hist:
        # a saved quarter keeps its own order list, even after catalog.js moves to a new regulation
        own = {no: (i["cat"], i["origin"]) for no, i in hist["items"].items()}
        catalog = {**catalog, **own} if hist["missing"] else own
        settling = (now.date() - date.fromisoformat(start)).days < SETTLING_DAYS
        age_h = (now - datetime.fromisoformat(hist["updatedAt"])).total_seconds() / 3600
        due = hist["missing"] or age_h > (20 if settling else HISTORY_DAYS * 24)
    else:
        hist = {"start": prev, "categories": read_categories(), "items": {}}
        due = True

    if due:
        result = taric.fetch_many(list(catalog), prev, force=True)
        put_history(hist, result["items"], catalog)
        if not hist["items"]:
            print(f"::warning::Previous quarter {prev}: no order could be read this run")
            return
        if result["success"]:
            hist["updatedAt"] = result["completedAt"]
        hist["end"] = max(i["periodEnd"] for i in hist["items"].values())
        hist["missing"] = len(set(catalog) - set(hist["items"]))
        print(f"Previous quarter {prev}: {len(hist['items'])} saved, {hist['missing']} missing, {result['seconds']} s")

    changed = check_carry_over(hist, start, catalog)
    if due or changed:
        save(path, hist)
    quarters = sorted(f[:-5] for f in os.listdir(HISTORY_DIR) if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.json", f))
    if load(os.path.join(HISTORY_DIR, "index.json")) != quarters:
        save(os.path.join(HISTORY_DIR, "index.json"), quarters)


def check_carry_over(hist, start, catalog):
    """Volume moved out of the closed quarter == volume added to the new quarter? True if the result changed."""
    latest = load(OUT_FILE)
    if not latest or latest["start"] != start:
        return False

    def differing():
        both = [no for no in hist["items"] if no in latest["items"]]
        out = []
        for no in both:
            moved, new = hist["items"][no]["transferredOut"], latest["items"][no]
            added = new.get("transferredIn", new["quota"] - new["initialQuota"])
            if abs(moved - added) > TOLERANCE:
                out.append({"orderNo": no, "movedOut": moved, "added": added})
        return both, out

    both, diff = differing()
    reread = bool(diff)
    if diff:      # read these orders again in both quarters before reporting a difference
        nos = [d["orderNo"] for d in diff]
        put_history(hist, taric.fetch_many(nos, hist["start"], force=True)["items"], catalog)
        for it in taric.fetch_many(nos, start, force=True)["items"]:
            if not it["error"]:
                latest["items"][it["orderNo"]] = it
        save(OUT_FILE, latest)
        both, diff = differing()
    if diff:
        print(f"::warning::Carry-over differs for {len(diff)} orders: {', '.join(d['orderNo'] for d in diff[:10])}")
    moved = any(hist["items"][no]["transferredOut"] for no in both)
    result = {"to": start, "checked": len(both), "matched": len(both) - len(diff), "moved": moved, "differences": diff}
    old = hist.get("carry") or {}
    hist["carry"] = {**result, "checkedAt": taric.now_iso()}
    print(f"Carry-over {hist['start']} -> {start}: {result['matched']} of {result['checked']} match")
    return reread or {k: v for k, v in old.items() if k != "checkedAt"} != result


def recheck(items, orders, start, turkiye):
    """Second reading of a sample; on any difference read everything again. Corrects `items` in place."""
    def compare(fetched):
        ok, wrong = 0, []
        for it in fetched:
            if it["error"]:
                continue
            saved = items.get(it["orderNo"])
            if saved and all(abs(saved[k] - it[k]) <= TOLERANCE for k in ("quota", "balance", "awaiting")):
                ok += 1
            else:
                wrong.append(it["orderNo"])
            items[it["orderNo"]] = it
        return ok, wrong

    rest = [no for no in orders if no not in turkiye]
    sample = turkiye + random.sample(rest, min(SAMPLE, len(rest)))
    ok, wrong = compare(taric.fetch_many(sample, start, force=True)["items"])
    checked = ok + len(wrong)
    corrected = list(wrong)
    if wrong:     # TARIC published new figures while we were reading
        corrected += compare(taric.fetch_many(orders, start, force=True)["items"])[1]
    print(f"Re-check: {ok} of {checked} match, {len(set(corrected))} corrected")
    return {"checkedAt": taric.now_iso(), "checked": checked, "matched": ok, "corrected": sorted(set(corrected))}


def is_fresh(start):
    if not os.path.exists(OUT_FILE):
        return False
    with open(OUT_FILE, encoding="utf-8") as f:
        old = json.load(f)
    if old.get("start") != start or old.get("failed"):
        return False
    age = datetime.now(timezone.utc) - datetime.fromisoformat(old["updatedAt"])
    return age.total_seconds() < FRESH_MINUTES * 60


def main():
    catalog = read_catalog()
    start = taric.quarter_start(date.today())
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and is_fresh(start):
        print("Data is still fresh - nothing to do")
        return
    try:
        update_current(list(catalog), start, [no for no, (_, origin) in catalog.items() if origin == "Türkiye"])
    finally:
        update_previous_quarter(catalog, start)


def update_current(orders, start, turkiye):
    old = {}
    if os.path.exists(OUT_FILE):
        with open(OUT_FILE, encoding="utf-8") as f:
            old = json.load(f)
    items = old.get("items", {}) if old.get("start") == start else {}

    # TARIC is sometimes briefly unreachable (e.g. early-morning maintenance): retry before giving up
    for attempt in range(1, RETRIES + 1):
        result = taric.fetch_many(orders, start, force=True)
        if result["success"]:
            break
        print(f"Attempt {attempt}: all {len(orders)} requests failed - e.g. {result['items'][0]['error']}")
        if attempt < RETRIES:
            time.sleep(RETRY_WAIT)
    else:
        # keep the previous file untouched; only fail the run (→ e-mail) if data is getting stale
        last = old.get("updatedAt")
        age_h = (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds() / 3600 if last else 1e9
        if age_h > STALE_HOURS:
            raise SystemExit(f"All TARIC requests failed and data is {age_h:.0f} h old")
        print(f"::warning::TARIC unreachable this run; keeping data from {last} ({age_h:.0f} h old)")
        return

    for it in result["items"]:
        if not it["error"]:
            items[it["orderNo"]] = it

    check = recheck(items, orders, start, turkiye)
    save(OUT_FILE, {"start": start, "updatedAt": result["completedAt"], "success": result["success"],
                    "failed": result["failed"], "check": check, "items": items})
    print(f"{result['success']} ok, {result['failed']} failed, {result['seconds']} s")


if __name__ == "__main__":
    main()
