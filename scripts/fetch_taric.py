"""Fetch every quota order from TARIC and save data/latest.json (run by GitHub Actions).

Also keeps the final result of the previous quarter in data/history/<quarter start>.json.

Orders that fail keep their previous value, so one bad fetch never blanks the site.
If TARIC is down for the whole run, the previous file is kept and the run only fails once data is stale.
Run locally:  py scripts/fetch_taric.py
"""

import json
import os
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
HISTORY_DAYS = 7             # re-check the previous quarter once a week (late allocations still change it)
FRESH_MINUTES = 100          # scheduled runs do nothing while complete data is younger than this
STALE_HOURS = 30             # only fail the run (GitHub e-mails the owner) when data is older than this


def read_catalog():
    """{order: (category, origin)}"""
    with open(CATALOG, encoding="utf-8") as f:
        rows = re.findall(r'\["(09\.\d{4})", *"([^"]+)", *"([^"]+)"', f.read())
    return {no: (cat, origin) for no, cat, origin in rows}


def update_previous_quarter(catalog, start):
    prev = taric.previous_quarter_start(start)
    path = os.path.join(HISTORY_DIR, prev + ".json")
    items = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            old = json.load(f)
        age = datetime.now(timezone.utc) - datetime.fromisoformat(old["updatedAt"])
        if old["missing"] == 0 and age.days < HISTORY_DAYS:
            return
        items = old["items"]
        # the saved quarter keeps its own order list, even after catalog.js moves to a new regulation
        catalog = {**catalog, **{no: (i["cat"], i["origin"]) for no, i in items.items()}} if old["missing"] else \
                  {no: (i["cat"], i["origin"]) for no, i in items.items()}

    result = taric.fetch_many(list(catalog), prev, force=True)
    if not result["success"]:
        print(f"::warning::Previous quarter {prev}: no order could be read this run")
        return
    for it in result["items"]:
        if it["error"] or it["periodStart"] != prev:
            continue
        cat, origin = catalog[it["orderNo"]]
        items[it["orderNo"]] = {"orderNo": it["orderNo"], "cat": cat, "origin": origin, **{k: it[k] for k in (
            "quota", "balance", "transferredOut", "awaiting", "allocationDate", "exhaustionDate",
            "taricUpdated", "periodEnd", "fetchedAt")}}
    os.makedirs(HISTORY_DIR, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"start": prev, "end": max(i["periodEnd"] for i in items.values()),
                   "updatedAt": result["completedAt"], "missing": len(set(catalog) - set(items)),
                   "items": items}, f, ensure_ascii=False)
    print(f"Previous quarter {prev}: {len(items)} saved, {len(set(catalog) - set(items))} missing, {result['seconds']} s")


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
        update_current(list(catalog), start)
    finally:
        update_previous_quarter(catalog, start)


def update_current(orders, start):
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

    os.makedirs(os.path.dirname(OUT_FILE), exist_ok=True)
    with open(OUT_FILE, "w", encoding="utf-8") as f:
        json.dump({"start": start, "updatedAt": result["completedAt"],
                   "success": result["success"], "failed": result["failed"],
                   "items": items}, f, ensure_ascii=False)
    print(f"{result['success']} ok, {result['failed']} failed, {result['seconds']} s")


if __name__ == "__main__":
    main()
