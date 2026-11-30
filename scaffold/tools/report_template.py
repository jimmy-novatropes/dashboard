"""
Read-only check (reconciliation / data health). NEVER writes to a live system. The tower runs it on the schedule in
tools/reports.json and shows only what changed since the last run, so print stable lines (ids sorted, no timestamps
needed). Register it:  {"reports": [{"name": "data_health", "command": "python tools/data_health.py",
"schedule": "daily 02:30"}]}
"""
import sys

# ------------------------------------------------------------------ settings
MAX_LISTED = 200               # ids listed per finding


def checks():
    """Yield (finding name, sorted list of record ids). Examples: contacts without an owner, deals missing the
    NetSuite id, records the sync should have created but didn't (inputs vs outputs)."""
    yield "example: records without an owner", []


def main():
    total = 0
    print("# Data health report\n")
    for name, ids in checks():
        ids = sorted(map(str, ids))
        total += len(ids)
        print(f"## {name}: {len(ids)}")
        for i in ids[:MAX_LISTED]:
            print(f"- {i}")
        if len(ids) > MAX_LISTED:
            print(f"- ... {len(ids) - MAX_LISTED} more")
        print()
    print(f"TOTAL findings: {total}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
