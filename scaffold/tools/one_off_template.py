"""
One-off data change: back up -> apply -> re-read and verify -> results CSV. Copy this file, fill in the three
functions, run with DRY_RUN = True first (writes nothing), then APPLY = True with a small LIMIT, then all.
Exit code 1 if any record failed to verify, so nothing fails silently.
"""
import csv
import json
import os
import sys
import time

# ------------------------------------------------------------------ settings
DRY_RUN = True                 # True = read + backup + show the plan only, nothing is written
APPLY = False                  # must ALSO be True to write (two switches on purpose)
LIMIT = 10                     # records per run (0 = all)
INPUT_CSV = ""                 # optional: ids / values to change (column names used in load_targets)
OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "_runs")   # git-ignored: backups + results
SLEEP_S = 0.15                 # pause between writes (API rate limits)


def load_targets():
    """Return a list of dicts: {"id": ..., "new": {...field: value...}}. From INPUT_CSV or a query."""
    rows = []
    if INPUT_CSV:
        with open(INPUT_CSV, newline="", encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                rows.append({"id": r["id"], "new": {k: v for k, v in r.items() if k != "id"}})
    return rows


def read_record(rid):
    """Return the record's current values (dict) from the live system, e.g. HubSpot GET."""
    raise NotImplementedError


def write_record(rid, new):
    """Write the new values to the live system, e.g. HubSpot PATCH. Raise on an HTTP error."""
    raise NotImplementedError


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    targets = load_targets()
    if LIMIT:
        targets = targets[:LIMIT]
    writing = APPLY and not DRY_RUN
    print(f"{len(targets)} record(s); {'WRITING' if writing else 'dry run - nothing is written'}")
    backup = os.path.join(OUT_DIR, f"backup_{stamp}.jsonl")
    results, failed = [], 0
    with open(backup, "w", encoding="utf-8") as bk:
        for t in targets:
            before = read_record(t["id"])
            bk.write(json.dumps({"id": t["id"], "before": before}) + "\n")
            row = {"id": t["id"], "planned": json.dumps(t["new"]), "status": "planned"}
            if writing:
                try:
                    write_record(t["id"], t["new"])
                    time.sleep(SLEEP_S)
                    after = read_record(t["id"])
                    bad = {k: (v, after.get(k)) for k, v in t["new"].items() if str(after.get(k)) != str(v)}
                    row["status"] = "verified" if not bad else "MISMATCH " + json.dumps(bad)
                except Exception as ex:
                    row["status"] = f"ERROR {type(ex).__name__}: {ex}"[:300]
                failed += row["status"] not in ("verified", "planned")
            results.append(row)
    out = os.path.join(OUT_DIR, f"results_{stamp}.csv")
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["id", "planned", "status"])
        w.writeheader()
        w.writerows(results)
    print(f"backup: {backup}\nresults: {out}\n"
          f"SUMMARY: {len(results)} record(s), {sum(r['status'] == 'verified' for r in results)} verified, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
