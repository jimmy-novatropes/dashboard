#!/usr/bin/env python3
"""
AWS Error Feed — quick & dirty multi-account CloudWatch Logs watcher.

Pulls the log events from every AWS profile you have (~/.aws/config + credentials)
and sorts each line into a level:

    error     logged as an error (ERROR/CRITICAL/FATAL, tracebacks, Lambda crashes/timeouts)
    suspect   NOT logged as an error but looks like one, e.g. a try/except that just
              print()s "failed to ...", "could not ...", a 500 status, "ValueError: ..."
    warning   logged as a warning
    info      everything else your code prints / logs
    platform  Lambda START / END / REPORT lines

Tabs: Errors · Hidden errors? · All logs · Patterns (grouped) · Volume (per log group).
Pick a longer time range and older history is pulled from CloudWatch in the background.

    pip install boto3
    python aws_error_feed.py                 # all profiles, their default region
    python aws_error_feed.py -c config.json  # pick profiles/regions/log groups
    python aws_error_feed.py --list-profiles # show what it will watch

Opens http://127.0.0.1:8766. Click "Enable notifications" once for desktop pop-ups.
errors.db (SQLite, next to this script) is only a 24-hour cache: older ranges are pulled from
AWS when you pick them and deleted again 24 hours later. Deleting the file is always safe.

Needs only read access in each account: logs:DescribeLogGroups, logs:FilterLogEvents,
for Step Functions: states:ListStateMachines, states:ListExecutions, states:GetExecutionHistory,
for deploy tracking: lambda:ListFunctions, and for the infrastructure tabs (each optional):
lambda:ListLayerVersions, lambda:GetLayerVersion, scheduler:ListSchedules, scheduler:GetSchedule,
events:ListRules, events:ListTargetsByRule, secretsmanager:ListSecrets (metadata only - secret
values are never read), apigateway:GET, cloudwatch:GetMetricData, cloudwatch:DescribeAlarms.

Step Functions: failed / timed-out / aborted executions show under Errors (with the failing
state, error code and cause). Successful runs that only got through because a Retry or Catch
absorbed a failure, and executions stuck RUNNING too long, show under Hidden errors?.
Express workflows are covered through their CloudWatch log group (if logging is enabled).
"""
import argparse
import csv
import datetime
import io
import json
import os
import re
import sqlite3
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# Windows: the dashboard runs under pythonw (no console), so every console program it starts
# (gh, git, ollama, ...) would flash its own window. Start them all without a window.
if os.name == "nt":
    import subprocess as _sp
    _popen_init = _sp.Popen.__init__

    def _popen_no_window(self, *a, **kw):
        kw["creationflags"] = kw.get("creationflags", 0) | _sp.CREATE_NO_WINDOW
        _popen_init(self, *a, **kw)
    _sp.Popen.__init__ = _popen_no_window

try:
    import boto3
    from botocore.config import Config as BotoConfig
except ImportError:
    sys.exit("boto3 is required:  pip install boto3")

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import aws_infra  # noqa: E402  (infrastructure scan: schedules, layers, secrets, APIs, alarms)
import aws_ops  # noqa: E402    (runs, did-nothing, trace, code links, notes, reports, clients)
import aws_local  # noqa: E402  (optional local model via Ollama: triage + summaries)
import aws_health  # noqa: E402 (health / efficiency stats, system log, Drain3 shadow grouping)
import aws_prefs  # noqa: E402  (project priority / on-demand projects, local model picker)
import aws_tasks  # noqa: E402  (tasks / follow-ups, kept in tasks.db)
import aws_intake  # noqa: E402  (daily: yesterday's Gmail + Fireflies -> proposed tasks)
import aws_prclose  # noqa: E402  (close tasks from merged "Fixes: TASK-n" PRs)
import aws_brief  # noqa: E402  (daily morning brief written by the tower's model)
import aws_updates  # noqa: E402  (weekly client update email drafts -> proposed tasks)
import aws_quality  # noqa: E402  (triage outcomes + eval, diff review, bug-class sweep, bad-deploy alerts)
import aws_personal  # noqa: E402  (personal tasks + background Ollama research, personal.db)
import aws_drafts  # noqa: E402  (history-checked client drafts: Gmail drafts + Drafts tab)
import aws_context  # noqa: E402  (client mail + meeting archive in each repo's _context folder)
import aws_repos  # noqa: E402  (not-deployed tracker: unpushed / unmerged / uncommitted work per client repo)
import aws_waiting  # noqa: E402  (waiting-on tracker: client reviews / vendor tickets, nudge drafts)
import aws_reports  # noqa: E402  (report runner: scheduled read-only checks per repo, history + delta)
import aws_repocheck  # noqa: E402  (secret sweep, repo hygiene, sandbox/prod drift, Step Functions Retry/Catch)
import aws_claude_plan  # noqa: E402  (Claude plan usage, all models: session logs on tower + laptop)
import aws_research  # noqa: E402  (web research: Ollama web search + fetch, cloud model writes a cited report)
DAY_MS = 86_400_000
LEVELS = ("error", "suspect", "warning", "info", "platform")

# --------------------------------------------------------------------------- config

# Used as a second, targeted pass when a log group is too busy to pull everything.
# CloudWatch filter syntax: terms are case-sensitive, ? = OR.
INTERESTING_PATTERN = (
    '?ERROR ?Error ?error ?CRITICAL ?FATAL ?Traceback ?Exception ?exception ?"Task timed out" '
    '?failed ?Failed ?FAILED ?failure ?Failure ?"could not" ?"Could not" ?"unable to" ?"Unable to" '
    '?cannot ?Cannot ?denied ?Denied ?refused ?timeout ?Timeout ?"timed out" ?invalid ?Invalid '
    '?WARN ?WARNING ?Warning ?warning ?retry ?Retry ?retrying ?Retrying'
)

DEFAULTS = {
    "profiles": [],              # [] = every profile found on this machine
    "exclude_profiles": [],
    "regions": [],               # [] = each profile's own default region (fallback us-east-1)
    "log_group_prefixes": [],    # [] = all log groups; e.g. ["/aws/lambda/", "/ecs/"]
    "exclude_log_group_substrings": [],
    "capture_all_logs": True,    # False = only pull lines matching filter_pattern
    "filter_pattern": INTERESTING_PATTERN,
    "skip_platform_lines": ["START", "END", "INIT_START"],   # Lambda noise; REPORT is kept
    # errors.db is a short-lived cache: anything older than this is deleted, unless you pulled
    # an older range in the last keep_hours (then it's kept until keep_hours after that pull)
    "keep_hours": 24,
    "info_keep_hours": 8,
    "on_demand_wake_hours": 2,
    "gpu_vram_gb": 12,            # tower GPU memory (RTX A2000 12 GB) - for the Health tab's GPU advice    # an on-demand project stays loaded this long after you open it
    "profile_priority": {},       # optional defaults, e.g. {"hrs": "high", "puretech": "on_demand"} (dashboard wins)
    "info_repeats_per_hour": 20,          # plain info lines: store this many of one pattern per log group per hour,
                                          # count the rest (lines with a record count are always stored); 0 = store all
    "full_lines_per_pattern_hour": 200,   # after this many lines of one pattern in an hour, store the rest short
    "repeat_line_chars": 1000,            # ...to this many characters: start + end kept (JSON lines always whole)         # plain info lines are dropped sooner (errors / hidden errors / warnings / platform keep keep_hours)
    "poll_seconds": 30,
    "lookback_minutes": 60,      # how far back to look the very first time
    # Fast start: the first pull after starting only catches up this many hours, so the feed is
    # live within a minute; the rest of the keep_hours window then fills in the background.
    "startup_hours": 2,
    # If errors.db grows past this, it's slimmed once at start (keeps the last keep_hours of lines,
    # 7 days of error / hidden-error lines, and everything else: notes, mutes, deploys, baselines).
    "slim_db_over_mb": 800,
    "group_refresh_minutes": 10,
    "max_groups_per_region": 300,
    "live_max_events_per_group": 10000,            # per poll; beyond this it's sampled
    "backfill_block_days": 3,
    "backfill_max_events_per_group_block": 5000,
    # Step Functions (Standard workflows, read from execution history)
    "step_functions": True,
    "sfn_inspect_succeeded": True,       # look inside successful runs for caught/retried failures
    "sfn_max_succeeded_per_poll": 25,    # per state machine, newest first
    "sfn_stuck_minutes": 60,             # flag RUNNING executions older than this
    "sfn_lookback_hours": 24,            # how long an execution may run and still be picked up
    "sfn_poll_seconds": 120,
    # Deploy tracking (lambda:ListFunctions). A deploy = the function's code fingerprint changed.
    "track_deploys": True,
    # Code links: folder holding your repos (default: the folder this dashboard folder sits in),
    # plus optional manual overrides in repos.json: {"function-name": "C:\\path\\to\\its\\folder"}
    "repos_root": None,
    "repos_file": "repos.json",
    # Extra regexes (one capture group = the number) for "N records processed" lines
    "record_count_patterns": [],
    # Optional local model (Ollama) that triages errors and summarises logs on your machine,
    # so Claude gets short answers instead of raw lines. Ignored if Ollama isn't running.
    "local_llm": {"enabled": True, "url": "http://localhost:11434", "model": "gpt-oss:20b",
                  "num_ctx": 16384, "triage_every_minutes": 5, "triage_per_cycle": 6, "triage_top_n": 8,
                  "parallel": 1},          # model calls at once; match OLLAMA_NUM_PARALLEL on the tower
    # Drain3 log-template mining next to the normal grouping: "shadow" = measure only (Health tab), "off"
    "grouping": {"drain3": "shadow", "drain3_similarity": 0.4},
    # Infrastructure scan (schedules, Lambda config + layers, secrets metadata, API Gateway, alarms)
    "infra_scan": True,
    "infra_refresh_minutes": 15,
    "infra_scan_layer_packages": True,   # download each layer version once to list its packages
    "infra_max_layer_mb": 100,
    # Baseline for "new since yesterday" / spikes: hourly error counts kept this many days
    "baseline_days": 90,          # also the history behind the Clients tab's 'usual' numbers
    "seed_baseline_days": 7,      # one-time errors-only pull per account to start the baseline
    # Partner API health: service -> words that identify it in a log line (case-insensitive)
    "partner_services": {
        "HubSpot": ["hubapi", "hubspot"],
        "NetSuite": ["netsuite", "suitetalk", "restlet"],
        "Epicor": ["epicor"],
        "QuickBooks": ["quickbooks", "intuit", "qbo"],
        "Salesforce": ["salesforce", "force.com"],
        "Keap": ["keap", "infusionsoft"],
    },
    # extra words that identify a service in a *function name* only (e.g. cp-sync-company-2-hs)
    "partner_function_hints": {"HubSpot": ["-2-hs", "hs-", "-hs-", "_hs"], "NetSuite": ["ns-", "-2-ns"]},
    "deploy_check_seconds": 120,             # Step Functions APIs are rate-limited; check less often
    "db_file": "errors.db",
    "port": 8766,
}


def load_config(path):
    """Defaults, then config.json next to this script (if there is one), or the file given with -c.
    Nested settings such as local_llm are merged, so you only list the keys you change."""
    cfg = json.loads(json.dumps(DEFAULTS))
    path = path or (os.path.join(HERE, "config.json") if os.path.exists(os.path.join(HERE, "config.json")) else None)
    if path:
        with open(path, encoding="utf-8-sig") as f:
            for k, v in json.load(f).items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k].update(v)
                else:
                    cfg[k] = v
        print("Config:", path)
    return cfg


# --------------------------------------------------------------------------- classification

EXC_LINE = re.compile(
    r"^\s*(?:\[\w+\]\s*)?([A-Za-z_][\w.$]*(?:Error|Exception|Exit|Interrupt|Fault|Timeout))\b:?\s*(.*)$"
)
EXC_ANYWHERE = re.compile(r"\b([A-Za-z_][\w.$]*[a-z](?:Exception|Error))\b")
LAMBDA_JSON_TYPE = re.compile(r'"errorType"\s*:\s*"([^"]+)"')
LAMBDA_JSON_MSG = re.compile(r'"errorMessage"\s*:\s*"((?:[^"\\]|\\.)*)"')
NOISE = [
    (re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?Z?\b"), "<ts>"),
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I), "<uuid>"),
    (re.compile(r"\b(?:arn:aws[\w-]*:[^\s'\"]+)"), "<arn>"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"), "<ip>"),
    (re.compile(r"\b[0-9a-f]{16,}\b", re.I), "<hex>"),
    (re.compile(r"\b\d+(?:\.\d+)?"), "<n>"),
]
LEVEL_PREFIX = re.compile(
    r"^\s*(?:\[?(?:ERROR|CRITICAL|FATAL|WARN|WARNING|INFO|DEBUG)\]?(?::[\w.]+:)?[\s:|-]*)+")

PLATFORM_RX = re.compile(
    r"^(START|END|REPORT|INIT_START|INIT_REPORT|INIT_RUNTIME_DONE|EXTENSION|TELEMETRY|RESTORE_START|RESTORE_REPORT)\b"
    r"\s+(?:RequestId|Runtime|Name|Version|Duration|Init|Restore)")
ERROR_RX = re.compile(   # case-sensitive on purpose: "ERROR" is a log level, "error" is just a word
    r"\b(?:ERROR|CRITICAL|FATAL)\b|Traceback \(most recent call last\)|Task timed out|\"errorType\"\s*:")
ERROR_RX_CI = re.compile(
    r"[\"']?(?:level|severity|levelname|lvl)[\"']?\s*[:=]\s*[\"']?(?:error|err|critical|fatal|crit|alert|emerg)\b",
    re.I)
WARN_RX = re.compile(r"\b(?:WARN|WARNING)\b|\[warn(?:ing)?\]", re.I)
WARN_LEVEL_RX = re.compile(r"\b(?:WARN|WARNING)\b|\[(?:warn|warning)\]"
                           r"|[\"']?(?:level|severity|levelname)[\"']?\s*[:=]\s*[\"']?warn", re.I)
SUSPECT_RX = re.compile(
    r"\b(errors?|exceptions?|failed|failure|failing|fails?|traceback|stack ?trace|could ?n[o']t|"
    r"cannot|can't|unable to|invalid|denied|refused|forbidden|unauthori[sz]ed|timed? ?out|timeout|"
    r"retry(?:ing)?|crash(?:ed)?|abort(?:ed)?|panic|rollback|rolled back|not found|missing|"
    r"unavailable|bad gateway|internal server error|too many requests|rate[ -]?limit(?:ed)?|throttl\w*)\b",
    re.I)
STATUS_RX = re.compile(
    r"(?:status(?:_?code)?|statusCode|http_status)[\"']?\s*[:=]\s*[\"']?([45]\d\d)\b|HTTP/\d(?:\.\d)?\"?\s+([45]\d\d)\b",
    re.I)
BENIGN_RX = re.compile(
    r"[\"']?(?:errors?|error_?count|failures?|failed(?:_?count)?|exceptions?)[\"']?\s*[:=]\s*"
    r"(?:0|null|none|false|\[\]|\{\}|\"\"|'')(?![\w.])"
    r"|\b(?:no|0|zero|without|none)\s+(?:errors?|failures?|failed|exceptions?|missing|skipped)\b",
    re.I)


# Progress / summary counters ("records=200, missing=49, failed=0") are bookkeeping, not errors.
COUNTER_PAIR_RX = re.compile(r"[\"']?\b([A-Za-z_][\w-]{0,40})[\"']?\s*[:=]\s*(\d+)\b")
REAL_FAIL_KEY = re.compile(r"fail|error|exception|timeout|crash|reject", re.I)


def strip_counters(text):
    """Blank out counter pairs that only look like problems: any zero count, and on lines that list
    several counters (progress/summary lines), non-failure counts like missing=49 / skipped=3."""
    pairs = COUNTER_PAIR_RX.findall(text)
    if not pairs:
        return text
    multi = len(pairs) >= 2

    def repl(m):
        key, val = m.group(1), int(m.group(2))
        if val == 0 or (multi and not REAL_FAIL_KEY.search(key)):
            return " "
        return m.group(0)
    return COUNTER_PAIR_RX.sub(repl, text)


# Step Functions log lines (Express workflows, or Standard with logging on) are JSON with "type"
SFN_TYPE_RX = re.compile(r'"type"\s*:\s*"(\w*(?:Failed|TimedOut|Aborted))"')
SFN_ERRFIELD_RX = re.compile(r'"error"\s*:\s*"([^"]+)"')
SFN_CAUSE_RX = re.compile(r'"cause"\s*:\s*"((?:[^"\\]|\\.)*)"')


def structured_level(d):
    """Level for an oflog JSON line: its own "level", plus runs that finished with failed records."""
    lvl = str(d.get("level") or "INFO").upper()
    if lvl in ("ERROR", "CRITICAL", "FATAL", "EXCEPTION"):
        return "error", ""
    if d.get("event") == "invocation_summary":       # per-run summary line (anew): judge by its fields
        if d.get("crashed") is True:
            return "error", ""
        bad = invocation_problems(d)
        if bad:
            return "suspect", ", ".join(bad)
        if d.get("rate_limited_429"):
            return "warning", ""
    if d.get("event") == "run_summary" and d.get("status") != "failed":
        res = d.get("results") if isinstance(d.get("results"), dict) else {}
        failed = d.get("records_failed") or res.get("failed")
        if failed:
            return "suspect", f"run finished with {failed} failed record(s)"
    if lvl.startswith("WARN"):
        return "warning", ""
    return "info", ""


def invocation_problems(d):
    """Problems an INVOCATION_SUMMARY line reports (an empty list = a clean run)."""
    bad, sc = [], d.get("status_code")
    if isinstance(sc, int) and not isinstance(sc, bool) and sc >= 400:
        bad.append(f"HTTP {sc}")
    hf = d.get("http_failures")
    if hf:
        bad.append("http failures: " + (", ".join(map(str, hf)) if isinstance(hf, (dict, list)) else str(hf)))
    if d.get("exceptions_logged"):
        bad.append(f"{d['exceptions_logged']} exception(s) logged")
    return bad


def structured_signature(d, level):
    """Group oflog lines by their stable event name, not the changing message."""
    ev, partner = d["event"], d.get("partner")
    if ev == "invocation_summary" and level in ("error", "suspect"):
        what = "crashed" if d.get("crashed") is True else "problems"
        kinds = normalize(" ".join(b.split(":")[0] for b in invocation_problems(d)))
        hf = d.get("http_failures")
        if isinstance(hf, (dict, list)) and hf:
            kinds += " | " + ", ".join(sorted(map(str, hf))[:4])     # keep 429 vs 500 apart
        return f"invocation_summary: {what}", kinds[:200]
    etype = ev + (f" ({partner})" if partner and str(partner) not in ev else "")
    if d.get("event") == "run_summary" and level == "suspect":
        return "run_summary: records failed", normalize(str(d.get("function") or ""))
    first = (d.get("first_errors") or [{}])[0] if isinstance(d.get("first_errors"), list) else {}
    parts = [",".join(map(str, d.get("categories") or [])) or None, d.get("error_type"),
             d.get("path") or d.get("where"), (first or {}).get("message") or d.get("error")]
    if not any(parts):
        parts.append(d.get("msg"))
    status = f"{d['status']} " if d.get("status") is not None else ""     # keep 429 vs 500 apart
    return etype, (status + normalize(" ".join(str(p) for p in parts if p not in (None, ""))))[:200]


def classify_level(msg):
    """Return (level, hint). hint = the words that made a 'suspect' line look like an error."""
    d = aws_ops.structured(msg)
    if d:
        return structured_level(d)
    m = SFN_TYPE_RX.search(msg)
    if m:
        if m.group(1).startswith("Execution"):
            return "error", ""
        return "suspect", m.group(1)        # a state failed; the workflow may have caught/retried it
    if PLATFORM_RX.match(msg):
        return "platform", ""
    if ERROR_RX.search(msg) or ERROR_RX_CI.search(msg):
        return "error", ""
    if WARN_LEVEL_RX.search(msg):
        return "warning", ""
    clean = strip_counters(BENIGN_RX.sub(" ", msg))
    hits = []
    for m in EXC_ANYWHERE.finditer(clean):
        hits.append(m.group(1).split(".")[-1])
    for m in SUSPECT_RX.finditer(clean):
        hits.append(m.group(1).lower())
    for m in STATUS_RX.finditer(clean):
        hits.append("HTTP " + (m.group(1) or m.group(2)))
    if hits:
        seen = []
        for h in hits:
            if h not in seen:
                seen.append(h)
        return "suspect", ", ".join(seen[:4])
    return "info", ""


def kind_of(msg, level):
    if level != "error":
        return level
    if "Traceback" in msg or "\tat " in msg or "stackTrace" in msg:
        return "traceback"
    if "Task timed out" in msg:
        return "timeout"
    if "CRITICAL" in msg or "FATAL" in msg:
        return "critical"
    return "error"


def normalize(text):
    """Strip the bits that change every time (ids, numbers, timestamps) so similar lines group."""
    for rx, rep in NOISE:
        text = rx.sub(rep, text)
    return re.sub(r"\s+", " ", text).strip()[:200]


def strip_prefix(line):
    """Drop Lambda/logging prefixes: '[INFO]\\t<ts>\\t<request-id>\\tmsg' -> 'msg'."""
    parts = line.split("\t")
    if len(parts) >= 3 and re.match(r"^\[?\w+\]?$|^\d{4}-\d\d-\d\d", parts[0].strip()):
        line = parts[-1]
    return LEVEL_PREFIX.sub("", line).strip()


def error_signature(msg):
    """(error_type, normalized message) for real errors."""
    if "Task timed out" in msg:
        return "LambdaTimeout", "Task timed out after <n> seconds"
    m = LAMBDA_JSON_TYPE.search(msg)
    if m:
        mm = LAMBDA_JSON_MSG.search(msg)
        return m.group(1), normalize(mm.group(1) if mm else "")
    lines = [l for l in msg.splitlines() if l.strip()]
    for line in reversed(lines):            # Python puts the real exception on the LAST line
        if line.lstrip().startswith(("File ", "at ", "Traceback")):
            continue
        m = EXC_LINE.match(strip_prefix(line)) or EXC_LINE.match(line)
        if m:
            return m.group(1).split(".")[-1], normalize(m.group(2))
    first = strip_prefix(lines[0] if lines else msg)
    m = EXC_ANYWHERE.search(first)
    if m:
        return m.group(1).split(".")[-1], normalize(first)
    level = "CRITICAL" if ("CRITICAL" in msg or "FATAL" in msg) else "ERROR"
    return level, normalize(first)


def signature(msg, level, hint):
    d = aws_ops.structured(msg)
    if d:
        return structured_signature(d, level)
    m = SFN_TYPE_RX.search(msg)
    if m:
        err, cause = SFN_ERRFIELD_RX.search(msg), SFN_CAUSE_RX.search(msg)
        return (err.group(1) if err else m.group(1)), normalize(
            m.group(1) + (": " + cause.group(1)[:150] if cause else ""))
    if level == "error":
        return error_signature(msg)
    lines = [l for l in msg.splitlines() if l.strip()]
    first = strip_prefix(lines[0] if lines else msg)
    if level == "platform":
        return first.split(" ")[0] if first else "PLATFORM", normalize(first)
    if level == "suspect":
        for line in reversed(lines):
            m = EXC_LINE.match(strip_prefix(line))
            if m:
                return m.group(1).split(".")[-1] + " (not logged as error)", normalize(m.group(2))
        return f'"{hint.split(", ")[0]}"' if hint else "SUSPECT", normalize(first)
    return level.upper(), normalize(first)


# --------------------------------------------------------------------------- store (SQLite)

COLS = ('seq, id, ts, profile, account, region, grp AS "group", stream, kind, etype, sig, '
        'message, live, level, hint')


SCHEMA_VERSION = 3      # 3 = 24-hour cache


def reset_old_db(path):
    """The database is only a cache now; an older (archive-style) one is simply replaced."""
    if not os.path.exists(path):
        return
    v = None
    c = sqlite3.connect(path)
    try:
        v = c.execute("SELECT v FROM meta WHERE k='schema'").fetchone()
    except sqlite3.Error:
        pass
    finally:
        c.close()          # must close before deleting, or Windows keeps the file locked
    if v and int(v[0]) >= SCHEMA_VERSION:
        return
    try:
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(path + suffix):
                os.remove(path + suffix)
    except OSError:
        sys.exit(f"Couldn't replace {os.path.basename(path)} - is another copy of the feed still "
                 f"running? Stop it and start this again.")
    print(f"Replaced the old {os.path.basename(path)}; it's now a 24-hour cache that is "
          f"re-pulled from AWS as needed.")


def slim_db(path, cfg):
    """One-time compaction when errors.db has grown too big: copy what matters into a fresh file
    (last keep_hours of lines, 7 days of error / hidden-error / warning lines, all other tables),
    then swap it in. Much faster than deleting millions of rows in place."""
    limit = cfg.get("slim_db_over_mb") or 0
    if not limit or not os.path.exists(path):
        return
    size = os.path.getsize(path) + (os.path.getsize(path + "-wal") if os.path.exists(path + "-wal") else 0)
    if size < limit * 1_048_576:
        return
    t0, new = time.time(), path + ".slim"
    print(f"{os.path.basename(path)} is {size / 1_073_741_824:.1f} GB - slimming it once (takes a minute or two)…",
          flush=True)
    for s in ("", "-wal", "-shm", "-journal"):
        if os.path.exists(new + s):
            os.remove(new + s)
    now = int(time.time() * 1000)
    keep_from, err_from = now - int(cfg["keep_hours"] * 3_600_000), now - 7 * DAY_MS
    c = sqlite3.connect(new, isolation_level=None)   # autocommit: one bad chunk never poisons the rest
    try:
        c.execute("PRAGMA auto_vacuum=INCREMENTAL")
        c.execute("PRAGMA journal_mode=MEMORY")      # failed statements roll back cleanly
        c.execute("PRAGMA synchronous=OFF")
        c.execute("ATTACH DATABASE ? AS src", (path,))
        objs = c.execute("SELECT type, name, tbl_name, sql FROM src.sqlite_master WHERE sql IS NOT NULL").fetchall()
        for typ, name, _, sql in objs:
            if typ == "table" and name != "sqlite_sequence":
                c.execute(sql)
        lines_lost = False
        for typ, name, _, sql in objs:
            if typ != "table" or name == "sqlite_sequence":
                continue
            if name == "events":
                # in chunks of rowid, so a damaged part of the file only loses that chunk
                top = c.execute("SELECT max(seq) FROM src.events").fetchone()[0] or 0
                n = bad = 0
                for hi in range(top, 0, -50_000):
                    try:
                        n += c.execute("INSERT INTO main.events SELECT * FROM src.events WHERE seq BETWEEN ? AND ? "
                                       "AND (ts >= ? OR (ts >= ? AND level IN ('error','suspect','warning')))",
                                       (hi - 49_999, hi, keep_from, err_from)).rowcount
                    except sqlite3.DatabaseError:
                        bad += 1
                print(f"  kept {n:,} log lines" + (f" ({bad} damaged chunk(s) skipped)" if bad else ""), flush=True)
                lines_lost = lines_lost or bad > 0
                continue
            try:
                c.execute(f'INSERT INTO main."{name}" SELECT * FROM src."{name}"')
            except sqlite3.DatabaseError as ex:      # e.g. a damaged file (the failed copy is rolled back)
                print(f"  couldn't copy {name} ({ex}) - skipped", flush=True)
        for typ, name, _, sql in objs:
            if typ in ("index", "trigger", "view"):
                c.execute(sql)
        # older ranges were dropped: forget they were loaded, so picking them pulls them fresh
        for key, cf, lp, tg in c.execute("SELECT key, covered_from, last_polled, target FROM coverage "
                                         "WHERE key LIKE 'v2|%' OR key LIKE 'sfn|%' OR key LIKE 'exp|%'").fetchall():
            if key.startswith("exp|"):
                c.execute("UPDATE coverage SET covered_from=0 WHERE key=?", (key,))
            elif lines_lost and key.startswith("v2|"):
                c.execute("UPDATE coverage SET covered_from=?, last_polled=0, target=? WHERE key=?",
                          (now, keep_from, key))
            else:
                c.execute("UPDATE coverage SET covered_from=?, target=? WHERE key=?",
                          (max(cf or 0, keep_from), max(tg or 0, keep_from) if tg else tg, key))
        c.commit()
        c.execute("DETACH DATABASE src")
    except Exception as ex:
        c.close()
        for s in ("", "-wal", "-shm", "-journal"):
            if os.path.exists(new + s):
                os.remove(new + s)
        if "malformed" in str(ex) or "not a database" in str(ex):
            # unreadable: it's only a cache, so set it aside and start a fresh one
            aside = path + ".damaged"
            try:
                for s in ("", "-wal", "-shm"):
                    if os.path.exists(path + s):
                        os.replace(path + s, aside + s)
                print(f"  the file is damaged ({ex}); moved it to {os.path.basename(aside)} (safe to delete) "
                      f"and starting a fresh cache", flush=True)
            except OSError:
                sys.exit(f"Couldn't move {os.path.basename(path)} - is another copy of the feed still running?")
            return
        print(f"  slimming failed ({ex}); keeping the existing file", flush=True)
        return
    c.close()
    try:
        for s in ("-wal", "-shm", ""):
            if os.path.exists(path + s):
                os.remove(path + s)
    except OSError:
        sys.exit(f"Couldn't replace {os.path.basename(path)} - is another copy of the feed still running? "
                 f"Stop it and start this again.")
    os.replace(new, path)
    print(f"  done in {time.time() - t0:.0f}s - now {os.path.getsize(path) / 1_048_576:.0f} MB", flush=True)


class Store:
    def __init__(self, path, cfg):
        self.lock = threading.Lock()
        self.slock = threading.Lock()   # status has its own lock so it answers even mid-query
        self.status = {}
        self.skip_platform = set(cfg["skip_platform_lines"])
        self.on_rows = None             # called with each batch of new rows (Drain3 shadow grouping)
        self.on_status = None           # called when an account connects / disconnects
        self.regroup = None             # Drain3 "on": (profile, etype, sig, ts) -> (pattern, [(old, new)])
        self.full_per_hour = int(cfg.get("full_lines_per_pattern_hour") or 0)   # 0 = keep every line in full
        self.short_chars = int(cfg.get("repeat_line_chars") or 500)
        self._seen_hour = {}            # (profile, etype, sig, hour) -> lines stored this hour
        self.info_repeats = int(cfg.get("info_repeats_per_hour") or 0)
        self.keep_info = None           # (message) -> True if an info line must always be stored (record counts)
        self._info_hour = {}            # (profile, grp, etype, sig, hour) -> info lines seen this hour
        self.info_skipped = 0           # repeated info lines counted, not stored (since start)
        reset_old_db(path)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(f"""
            PRAGMA auto_vacuum=INCREMENTAL;
            PRAGMA journal_mode=WAL;
            PRAGMA journal_size_limit=67108864;
            CREATE TABLE IF NOT EXISTS events(
                seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE, ts INTEGER,
                profile TEXT, account TEXT, region TEXT, grp TEXT, stream TEXT,
                kind TEXT, etype TEXT, sig TEXT, message TEXT, live INTEGER, level TEXT, hint TEXT);
            CREATE TABLE IF NOT EXISTS coverage(
                key TEXT PRIMARY KEY, covered_from INTEGER, last_polled INTEGER, target INTEGER);
            CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS pattern_hours(
                profile TEXT, grp TEXT, etype TEXT, sig TEXT, level TEXT, hour INTEGER, n INTEGER,
                PRIMARY KEY(profile, grp, etype, sig, hour));
            CREATE INDEX IF NOT EXISTS ix_ph_hour ON pattern_hours(hour);
            CREATE TABLE IF NOT EXISTS mutes(
                etype TEXT, sig TEXT, profile TEXT, status TEXT, at INTEGER, note TEXT,
                PRIMARY KEY(etype, sig, profile));
            CREATE TABLE IF NOT EXISTS infra_snap(key TEXT PRIMARY KEY, at INTEGER, data TEXT);
            CREATE TABLE IF NOT EXISTS layer_pkgs(arn TEXT PRIMARY KEY, data TEXT);
            CREATE TABLE IF NOT EXISTS deploys(
                profile TEXT, region TEXT, function TEXT, log_group TEXT, deployed_at INTEGER,
                code_sha TEXT, kind TEXT, label TEXT, runtime TEXT,
                PRIMARY KEY(profile, region, function, deployed_at));
            INSERT OR REPLACE INTO meta VALUES ('schema', '{SCHEMA_VERSION}');
        """)
        self.db.executescript("""
            CREATE INDEX IF NOT EXISTS ix_ts ON events(ts);
            CREATE INDEX IF NOT EXISTS ix_lvl_ts ON events(level, ts);
            CREATE INDEX IF NOT EXISTS ix_prof_ts ON events(profile, ts);
            CREATE INDEX IF NOT EXISTS ix_grp_ts ON events(grp, ts);
            CREATE INDEX IF NOT EXISTS ix_sig ON events(etype, sig);
        """)

    # ---- writes
    def add_many(self, evs, live):
        rows, changes = [], []
        for e in evs:
            msg = e["message"]
            if "level" in e:                 # pre-classified (Step Functions findings)
                level, hint, etype, sig, kind = e["level"], e["hint"], e["etype"], e["sig"], e["kind"]
            else:
                level, hint = classify_level(msg)
                if level == "platform" and msg.split(" ", 1)[0] in self.skip_platform:
                    continue
                etype, sig = signature(msg, level, hint)
                kind = kind_of(msg, level)
                if level == "info" and self.info_repeats:
                    hk = (e["profile"], e["group"], etype, sig, e["ts"] // 3_600_000)
                    c = self._info_hour[hk] = self._info_hour.get(hk, 0) + 1
                    if len(self._info_hour) > 200_000:
                        self._info_hour.clear()
                    if c > self.info_repeats and not (self.keep_info and self.keep_info(msg)):
                        self.info_skipped += 1
                        continue            # same info line again this hour: counted, not stored
            if self.regroup and level in ("error", "suspect", "warning"):
                try:
                    sig, ch = self.regroup(e["profile"], etype, sig, e["ts"])
                    changes += [(e["profile"], etype, o, n) for o, n in ch]
                except Exception:
                    pass
            width = 20000 if level in ("error", "suspect") else 4000
            if self.full_per_hour and level in ("error", "suspect", "warning"):
                hk = (e["profile"], etype, sig, e["ts"] // 3_600_000)
                c = self._seen_hour[hk] = self._seen_hour.get(hk, 0) + 1
                if c > self.full_per_hour and not msg.lstrip().startswith("{"):   # JSON (oflog) lines stay whole
                    width = self.short_chars    # the pattern already has plenty of full samples this hour
                if len(self._seen_hour) > 200_000:
                    self._seen_hour.clear()
            rows.append((e["id"], e["ts"], e["profile"], e["account"], e["region"], e["group"],
                         e["stream"], kind, etype, sig,
                         msg[:width] if len(msg) <= width or width >= 4000 else
                         msg[:300] + " … " + msg[-(width - 303):],     # keep the start and the end (the exception)
                         1 if live else 0, level, hint))
        if not rows:
            return 0
        with self.lock:
            cur = self.db.executemany(
                "INSERT OR IGNORE INTO events(id,ts,profile,account,region,grp,stream,kind,etype,sig,"
                "message,live,level,hint) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            self.db.commit()
            n = cur.rowcount
        for prof, etype, old, new in changes:
            self.remap_sig(prof, etype, old, new)
        if self.on_rows:
            try:
                self.on_rows(rows)
            except Exception:
                pass
        return n

    def remap_sig(self, profile, etype, old, new):
        """Rename a pattern (Drain3 made its template more general): lines, hourly baseline, mutes,
        notes and triage follow it. Global (all-profile) mutes / notes are copied, not moved."""
        with self.lock:
            db = self.db
            db.execute("UPDATE events SET sig = ? WHERE etype = ? AND sig = ? AND profile = ?", (new, etype, old, profile))
            db.execute("INSERT INTO pattern_hours (profile, grp, etype, sig, level, hour, n) "
                       "SELECT profile, grp, etype, ?, level, hour, n FROM pattern_hours "
                       "WHERE profile = ? AND etype = ? AND sig = ? "
                       "ON CONFLICT(profile, grp, etype, sig, hour) DO UPDATE SET n = n + excluded.n",
                       (new, profile, etype, old))
            db.execute("DELETE FROM pattern_hours WHERE profile = ? AND etype = ? AND sig = ?", (profile, etype, old))
            for t in ("mutes", "notes", "ai_triage"):
                try:
                    cols = [r[1] for r in db.execute(f"PRAGMA table_info({t})")]
                    sel = ", ".join("?" if c == "sig" else c for c in cols)
                    db.execute(f"INSERT OR IGNORE INTO {t} ({', '.join(cols)}) SELECT {sel} FROM {t} "
                               f"WHERE etype = ? AND sig = ? AND profile IN (?, '')", (new, etype, old, profile))
                    db.execute(f"DELETE FROM {t} WHERE etype = ? AND sig = ? AND profile = ?", (etype, old, profile))
                except sqlite3.Error:
                    pass
            db.commit()

    def _delete_batched(self, where, params, batch=5000):
        """Delete in small chunks, releasing the lock in between, so a big clean-up never
        freezes the feed or balloons the -wal file."""
        total = 0
        while True:
            with self.lock:
                n = self.db.execute(f"DELETE FROM events WHERE seq IN (SELECT seq FROM events WHERE {where} "
                                    f"LIMIT {batch})", params).rowcount
                self.db.commit()
            total += n
            if n < batch:
                break
            time.sleep(0.05)
        if total > 50_000:
            self.shrink()
        return total

    def delete_older(self, cutoff, profile, region):
        """Drop one account/region's lines older than cutoff."""
        return self._delete_batched("profile=? AND region=? AND ts < ?", (profile, region, cutoff))

    def delete_orphans(self, cutoff, keys):
        """Drop old lines from accounts that are no longer watched."""
        q = "ts < ?"
        if keys:
            q += f" AND profile || '/' || region NOT IN ({','.join('?' * len(keys))})"
        return self._delete_batched(q, [cutoff] + list(keys))

    def shrink(self):
        """Give freed space back to the disk."""
        with self.lock:
            self.db.execute("PRAGMA incremental_vacuum")
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.db.commit()

    def get_coverage(self, key):
        with self.lock:
            r = self.db.execute("SELECT * FROM coverage WHERE key=?", (key,)).fetchone()
            return dict(r) if r else None

    def set_coverage(self, key, covered_from, last_polled, target):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO coverage VALUES (?,?,?,?)",
                            (key, covered_from, last_polled, target))
            self.db.commit()

    # ---- reads
    @staticmethod
    def where(f):
        c, p = [], []
        if f.get("hours"):
            c.append("ts >= ?")
            p.append(int((time.time() - float(f["hours"]) * 3600) * 1000))
        for k, col in (("profile", "profile"), ("kind", "kind"), ("grp", "grp"), ("stream", "stream")):
            if f.get(k):
                c.append(f"{col} = ?")
                p.append(f[k])
        if f.get("not_profiles") and not f.get("profile"):
            np_ = [x for x in str(f["not_profiles"]).split(",") if x]
            if np_:
                c.append(f"profile NOT IN ({','.join('?' * len(np_))})")
                p += np_
        if f.get("grp_prefix"):
            esc = f["grp_prefix"].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            c.append("grp LIKE ? ESCAPE '\\'")
            p.append(esc + "%")
        if f.get("since_ms"):
            c.append("ts >= ?")
            p.append(int(f["since_ms"]))
        if f.get("until_ms"):
            c.append("ts <= ?")
            p.append(int(f["until_ms"]))
        if f.get("level"):
            lv = [l for l in f["level"].split(",") if l in LEVELS]
            if lv:
                c.append(f"level IN ({','.join('?' * len(lv))})")
                p += lv
        if f.get("etype"):
            c.append("etype = ? AND sig = ?")
            p += [f["etype"], f.get("sig", "")]
        if f.get("q"):
            c.append("(message LIKE ? OR grp LIKE ? OR etype LIKE ?)")
            p += [f"%{f['q']}%"] * 3
        if f.get("hide_muted") and f["hide_muted"] not in ("0", "false"):
            # muted = always hidden; marked fixed = hide only the lines from before it was fixed
            c.append("NOT EXISTS (SELECT 1 FROM mutes m WHERE m.etype = events.etype AND m.sig = events.sig "
                     "AND (m.profile = '' OR m.profile = events.profile) "
                     "AND (m.status = 'muted' OR events.ts <= m.at))")
        return (" WHERE " + " AND ".join(c)) if c else "", p

    def context(self, event_id, before_ms, after_ms, limit=300):
        """The line plus what the same log stream printed just before and after it."""
        with self.lock:
            r = self.db.execute(f"SELECT {COLS} FROM events WHERE id = ?", (event_id,)).fetchone()
            if not r:
                return None, []
            r = dict(r)
            rows = self.db.execute(
                f"SELECT {COLS} FROM events WHERE grp = ? AND stream = ? AND ts BETWEEN ? AND ? "
                f"ORDER BY ts, seq LIMIT ?",
                (r["group"], r["stream"], r["ts"] - before_ms, r["ts"] + after_ms, limit)).fetchall()
        return r, [dict(x) for x in rows]

    def list_events(self, f, limit=500):
        w, p = self.where(f)
        with self.lock:
            total = self.db.execute(f"SELECT COUNT(*) FROM events{w}", p).fetchone()[0]
            rows = self.db.execute(f"SELECT {COLS} FROM events{w} ORDER BY ts DESC LIMIT ?",
                                   p + [limit]).fetchall()
        return [dict(r) for r in rows], total

    def all_events(self, f):
        w, p = self.where(f)
        with self.lock:
            return [dict(r) for r in self.db.execute(
                f"SELECT {COLS} FROM events{w} ORDER BY ts LIMIT 500000", p)]

    def new_since(self, seq, levels):
        with self.lock:
            top = self.db.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]
            live = []
            if seq and levels:
                fresh = int((time.time() - 900) * 1000)   # only notify for lines < 15 min old
                rows = [dict(r) for r in self.db.execute(
                    f"SELECT {COLS} FROM events WHERE seq > ? AND live = 1 AND ts >= ? "
                    f"AND level IN ('error','suspect') ORDER BY ts DESC LIMIT 200", [seq, fresh])]
                mutes = self._mutes_locked()
                for r in rows:
                    m = mutes.get((r["etype"], r["sig"], r["profile"])) or mutes.get((r["etype"], r["sig"], ""))
                    if m and (m["status"] == "muted" or r["ts"] <= m["at"]):
                        continue                         # muted noise: no pop-up
                    r["regression"] = bool(m)            # marked fixed, but it's back
                    if r["level"] in levels or r["regression"]:
                        live.append(r)
                live = live[:50]
        return {"seq": top, "changed": top > seq, "live": live}

    # ---- mutes (kept forever)
    def _mutes_locked(self):
        return {(r["etype"], r["sig"], r["profile"]): dict(r) for r in self.db.execute("SELECT * FROM mutes")}

    def set_mute(self, etype, sig, profile, status, note=""):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO mutes VALUES (?,?,?,?,?,?)",
                            (etype, sig, profile or "", status, int(time.time() * 1000), note or ""))
            self.db.commit()

    def unmute(self, etype, sig, profile):
        with self.lock:
            n = self.db.execute("DELETE FROM mutes WHERE etype=? AND sig=? AND profile=?",
                                (etype, sig, profile or "")).rowcount
            self.db.commit()
        return n

    def list_mutes(self):
        """Every mute / fixed mark, with when it was last seen and whether a fixed one came back."""
        with self.lock:
            out = []
            for m in self.db.execute("SELECT * FROM mutes ORDER BY at DESC").fetchall():
                m = dict(m)
                pf, pp = ("", []) if not m["profile"] else (" AND profile = ?", [m["profile"]])
                last = self.db.execute(f"SELECT MAX(ts), COUNT(*) FROM events WHERE etype=? AND sig=?{pf} AND ts > ?",
                                       [m["etype"], m["sig"]] + pp + [m["at"]]).fetchone()
                lh = self.db.execute(f"SELECT MAX(hour), COALESCE(SUM(n),0) FROM pattern_hours WHERE etype=? AND sig=?{pf} "
                                     f"AND hour > ?", [m["etype"], m["sig"]] + pp + [m["at"] // 3_600_000]).fetchone()
                m["since_count"] = max(last[1] or 0, lh[1] or 0)
                m["last_seen"] = max(last[0] or 0, (lh[0] or 0) * 3_600_000)
                m["regression"] = m["status"] == "fixed" and m["since_count"] > 0
                out.append(m)
        return out

    # ---- hourly baseline for "new" / "spike"
    def rollup(self, since_ms, until_ms, profile=None, region=None):
        """Fold error/hidden-error counts into hourly buckets (kept beyond the 24h cache).
        Counts only ever grow (MAX), so re-running over partial data never loses anything."""
        extra, p = "", [since_ms, until_ms]
        if profile:
            extra, p = " AND profile = ? AND region = ?", p + [profile, region]
        with self.lock:
            self.db.execute(
                "INSERT INTO pattern_hours (profile, grp, etype, sig, level, hour, n) "
                "SELECT profile, grp, etype, sig, MAX(level), ts / 3600000, COUNT(*) FROM events "
                f"WHERE level IN ('error','suspect') AND ts BETWEEN ? AND ?{extra} "
                "GROUP BY profile, grp, etype, sig, ts / 3600000 "
                "ON CONFLICT(profile, grp, etype, sig, hour) DO UPDATE SET n = MAX(n, excluded.n)", p)
            self.db.commit()

    def prune_baseline(self, days):
        with self.lock:
            self.db.execute("DELETE FROM pattern_hours WHERE hour < ?",
                            (int(time.time() // 3600) - days * 24,))
            self.db.commit()

    def trends(self, profile=None):
        """Per pattern: first hour ever seen, count in the last 24h, and the 7 days before that."""
        now_h = int(time.time() // 3600)
        pf, pp = ("", []) if not profile else (" WHERE profile = ?", [profile])
        with self.lock:
            rows = self.db.execute(
                "SELECT etype, sig, MIN(hour), "
                "SUM(CASE WHEN hour > ? THEN n ELSE 0 END), "
                f"SUM(CASE WHEN hour <= ? AND hour > ? THEN n ELSE 0 END) FROM pattern_hours{pf} "
                "GROUP BY etype, sig", [now_h - 24, now_h - 24, now_h - 24 * 8] + pp).fetchall()
            oldest = self.db.execute(f"SELECT MIN(hour) FROM pattern_hours{pf}", pp).fetchone()[0]
        baseline_h = (now_h - oldest) if oldest is not None else 0
        out = {}
        for et, sg, first_h, last24, prev7 in rows:
            avg = (prev7 or 0) / 7
            new = first_h > now_h - 24 and baseline_h >= 48
            spike = (not new) and last24 >= 10 and last24 >= 3 * max(avg, 1)
            out[(et, sg)] = {"first_hour": first_h, "last24": last24 or 0, "prev7_daily_avg": round(avg, 1),
                             "is_new": new, "is_spike": spike,
                             "spike_ratio": round(last24 / max(avg, 0.5), 1) if spike else None}
        return out, baseline_h

    def annotate(self, rows, profile=None):
        """Add new/spike/mute info to summary rows."""
        tr, baseline_h = self.trends(profile)
        with self.lock:
            mutes = self._mutes_locked()
        for g in rows:
            g.update(tr.get((g["etype"], g["sig"]), {"is_new": False, "is_spike": False}))
            g["baseline_hours"] = baseline_h
            m = mutes.get((g["etype"], g["sig"], profile or "")) or mutes.get((g["etype"], g["sig"], ""))
            if not m and not profile:
                m = next((v for k, v in mutes.items() if k[0] == g["etype"] and k[1] == g["sig"]), None)
            g["mute"] = m["status"] if m else None
            g["regression"] = bool(m and m["status"] == "fixed" and g["last_seen"] > m["at"])
        self.mark_log_formats(rows)
        return aws_local.attach_triage(self, aws_ops.attach_notes(self, rows, profile), profile)

    _runs_cache = {"at": 0, "data": {}}

    def runs_per_group(self):
        """Lambda runs (REPORT lines) per log group in the last 24h, cached for a minute."""
        c = Store._runs_cache
        if time.time() - c["at"] > 60:
            since = int(time.time() * 1000) - DAY_MS
            with self.lock:
                c["data"] = {r[0]: r[1] for r in self.db.execute(
                    "SELECT grp, COUNT(*) FROM events WHERE level = 'platform' AND message LIKE 'REPORT %' "
                    "AND ts >= ? GROUP BY grp", (since,))}
            c["at"] = time.time()
        return c["data"]

    def mark_log_formats(self, rows):
        """A hidden-error pattern that shows up in nearly every run of a function is almost always the
        function's normal output (a progress line), not a problem: flag it so it can be muted."""
        runs = self.runs_per_group()
        for g in rows:
            g["likely_format"] = None
            if g.get("level") != "suspect" or g.get("count", 0) < 30 or str(g.get("etype", "")).startswith("run_summary"):
                continue          # a run that keeps failing records every time is a real problem, not a format
            grp, n = max((g.get("log_groups") or {"": 0}).items(), key=lambda kv: kv[1])
            total = runs.get(grp, 0)
            if total >= 30 and min(n, total) / total >= 0.8:
                g["likely_format"] = round(100 * min(n, total) / total)

    def pattern_totals(self, profile, since_ms, until_ms):
        """Error / hidden-error counts per pattern from the hourly baseline (kept 30 days)."""
        with self.lock:
            return {(r[0], r[1]): {"level": r[2], "n": r[3], "first": r[4] * 3_600_000, "last": r[5] * 3_600_000 + 3_599_999}
                    for r in self.db.execute(
                        "SELECT etype, sig, MAX(level), SUM(n), MIN(hour), MAX(hour) FROM pattern_hours "
                        "WHERE profile = ? AND hour >= ? AND hour <= ? GROUP BY etype, sig",
                        (profile, since_ms // 3_600_000, until_ms // 3_600_000))}

    def summary(self, f):
        w, p = self.where(f)
        with self.lock:
            main = self.db.execute(
                f"SELECT etype, sig, COUNT(*) AS count, MAX(ts) AS last_seen, "
                f"substr(message,1,2000) AS sample, kind, level, hint FROM events{w} "
                f"GROUP BY etype, sig ORDER BY count DESC LIMIT 2000", p).fetchall()
            first = {(r[0], r[1]): r[2] for r in self.db.execute(
                f"SELECT etype, sig, MIN(ts) FROM events{w} GROUP BY etype, sig", p)}
            per = {}
            for col, name in (("profile", "profiles"), ("grp", "log_groups")):
                for r in self.db.execute(
                        f"SELECT etype, sig, {col}, COUNT(*) FROM events{w} "
                        f"GROUP BY etype, sig, {col} ORDER BY COUNT(*) DESC", p):
                    per.setdefault((r[0], r[1]), {}).setdefault(name, {})[r[2]] = r[3]
        out = []
        for r in main:
            k = (r["etype"], r["sig"])
            out.append({**dict(r), "first_seen": first.get(k, r["last_seen"]),
                        "profiles": per.get(k, {}).get("profiles", {}),
                        "log_groups": per.get(k, {}).get("log_groups", {})})
        return out

    def volume(self, f):
        f = {k: v for k, v in f.items() if k != "level"}
        w, p = self.where(f)
        rows = {}
        with self.lock:
            for r in self.db.execute(
                    f"SELECT profile, grp, level, COUNT(*), MAX(ts) FROM events{w} "
                    f"GROUP BY profile, grp, level", p):
                g = rows.setdefault((r[0], r[1]), {"profile": r[0], "group": r[1], "total": 0,
                                                   "last": 0, **{l: 0 for l in LEVELS}})
                g[r[2]] = r[3]
                g["total"] += r[3]
                g["last"] = max(g["last"], r[4])
        return sorted(rows.values(), key=lambda g: -g["total"])

    # ---- infrastructure snapshots (latest per account/region) and layer package lists
    def save_infra(self, key, snap):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO infra_snap VALUES (?,?,?)",
                            (key, snap.get("at", 0), json.dumps(snap)))
            self.db.commit()

    def get_infra(self, key):
        with self.lock:
            r = self.db.execute("SELECT data FROM infra_snap WHERE key = ?", (key,)).fetchone()
        return json.loads(r[0]) if r else None

    def save_layer_pkgs(self, arn, pkgs):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO layer_pkgs VALUES (?,?)", (arn, json.dumps(pkgs)))
            self.db.commit()

    def get_layer_pkgs(self, arn):
        with self.lock:
            r = self.db.execute("SELECT data FROM layer_pkgs WHERE arn = ?", (arn,)).fetchone()
        return json.loads(r[0]) if r else None

    # ---- deploys (kept forever; tiny)
    def record_functions(self, profile, region, funcs):
        """Compare each function with what we last saw; record new code or config deploys."""
        new = []
        with self.lock:
            for f in funcs:
                last = self.db.execute(
                    "SELECT deployed_at, code_sha, label FROM deploys WHERE profile=? AND region=? "
                    "AND function=? ORDER BY deployed_at DESC LIMIT 1",
                    (profile, region, f["function"])).fetchone()
                kind = None
                if not last:
                    kind = "code"                      # first time we see it: its current deploy
                elif f["sha"] != last["code_sha"]:
                    kind = "code"
                elif f["last_modified"] - last["deployed_at"] > 5 * 60_000:
                    kind = "config"                    # settings/env changed, same code
                elif f["label"] and f["label"] != last["label"]:
                    self.db.execute("UPDATE deploys SET label=? WHERE profile=? AND region=? AND "
                                    "function=? AND deployed_at=?",
                                    (f["label"], profile, region, f["function"], last["deployed_at"]))
                if kind:
                    self.db.execute("INSERT OR IGNORE INTO deploys VALUES (?,?,?,?,?,?,?,?,?)",
                                    (profile, region, f["function"], f["log_group"], f["last_modified"],
                                     f["sha"], kind, f["label"], f["runtime"]))
                    if last:
                        new.append({**f, "kind": kind})
            self.db.commit()
        return new

    def list_deploys(self, profile=None, since_ms=0, function=None, limit=500):
        q, p = "SELECT * FROM deploys WHERE deployed_at >= ?", [since_ms]
        if profile:
            q += " AND profile = ?"
            p.append(profile)
        if function:
            q += " AND function = ?"
            p.append(function)
        with self.lock:
            return [dict(r) for r in self.db.execute(q + " ORDER BY deployed_at DESC LIMIT ?", p + [limit])]

    def level_counts(self, f):
        w, p = self.where(f)
        with self.lock:
            out = {l: 0 for l in LEVELS}
            for r in self.db.execute(f"SELECT level, COUNT(*) FROM events{w} GROUP BY level", p):
                out[r[0]] = r[1]
            w2 = (w + " AND " if w else " WHERE ") + "level = 'platform' AND message LIKE 'REPORT%'"
            out["invocations"] = self.db.execute(f"SELECT COUNT(*) FROM events{w2}", p).fetchone()[0]
        return out

    def set_status(self, key, **kw):
        with self.slock:
            st = self.status.setdefault(key, {})
            was_ok, was_err = st.get("ok"), st.get("error")
            st.update(kw, updated=time.time())
            now_ok, now_err = st.get("ok"), st.get("error")
        if self.on_status and "ok" in kw and "asleep" not in kw and was_ok is not None and bool(was_ok) != bool(now_ok) \
                and was_err != "starting…" and now_err != "starting…":
            try:
                self.on_status(key, was_ok, now_ok, now_err)
            except Exception:
                pass

    def get_status(self):
        with self.slock:
            return json.loads(json.dumps(self.status))


def _ctx_code(code):
    return (rf"(?:\b(?:status(?:_?code)?|http(?:/\d(?:\.\d)?)?|code|response|error)\b\W{{0,12}}{code}\b"
            rf"|\b{code}\s+(?:client|server)\s+error|\bHTTP {code}\b)")


PARTNER_PROBLEMS = [
    ("auth", re.compile(_ctx_code("401") + r"|unauthori[sz]ed|invalid[_ ]grant|token (?:has )?expired|expired[_ ]token"
                        r"|invalid[_ ](?:access[_ ])?token|INVALID_LOGIN|authentication (?:failed|required)|invalid_client", re.I)),
    ("permission", re.compile(_ctx_code("403") + r"|forbidden|MISSING_SCOPES|insufficient (?:permissions?|scopes?)"
                              r"|not authorized to|permission denied", re.I)),
    ("rate limit", re.compile(_ctx_code("429") + r"|too many requests|rate[ _-]?limit|throttl|SECONDLY"
                              r"|concurrency limit|request limit", re.I)),
    ("server error", re.compile(_ctx_code("50[0-4]") + r"|internal server error|bad gateway|service unavailable"
                                r"|gateway time-?out", re.I)),
    ("timeout", re.compile(r"timed? ?out|ReadTimeout|ConnectTimeout|connection (?:reset|refused|aborted)"
                           r"|RemoteDisconnected", re.I)),
]


def partner_health(store, f, services, hints=None):
    """Group error / hidden-error lines by partner service and kind of API problem."""
    kw = {svc: [w.lower() for w in words] for svc, words in services.items()}
    name_kw = {svc: words + [h.lower() for h in (hints or {}).get(svc, [])] for svc, words in kw.items()}
    w, p = store.where({**f, "level": "error,suspect"})
    with store.lock:
        rows = store.db.execute(f"SELECT id, ts, profile, grp, message FROM events{w} ORDER BY ts DESC LIMIT 200000",
                                p).fetchall()
    now = time.time() * 1000
    out = {}
    for rid, ts, prof, grp, msg in rows:
        low = msg.lower()
        for prob, rx in PARTNER_PROBLEMS:
            m = rx.search(msg)
            if not m:
                continue
            # the service named closest to the problem in the message; else from the function name
            hits = []
            for svc, words in kw.items():
                pos = [j for j in (low.find(x) for x in words) if j >= 0]
                if pos:
                    hits.append((min(abs(j - m.start()) for j in pos), svc))
            if hits:
                svc = min(hits)[1]
            elif prob in ("timeout", "server error"):
                continue      # e.g. a Lambda timeout - only count these when a partner is named
            else:
                in_name = [svc for svc, words in name_kw.items() if any(x in grp.lower() for x in words)]
                svc = in_name[0] if len(in_name) == 1 else ("/".join(in_name) + "?" if in_name else "Other")
            e = out.setdefault(svc, {}).setdefault(prob, {
                "count": 0, "last_hour": 0, "profiles": {}, "functions": {}, "first": ts, "last": ts,
                "sample": msg[:1500], "sample_id": rid, "recent_profiles": set()})
            e["count"] += 1
            e["profiles"][prof] = e["profiles"].get(prof, 0) + 1
            e["functions"][grp] = e["functions"].get(grp, 0) + 1
            e["first"], e["last"] = min(e["first"], ts), max(e["last"], ts)
            if ts > now - 3_600_000:
                e["last_hour"] += 1
                e["recent_profiles"].add(prof)
            break                                   # one problem per line
    result = []
    for svc, probs in out.items():
        for prob, e in probs.items():
            e["several_clients_now"] = len(e.pop("recent_profiles")) >= 2
            e["profiles"] = dict(sorted(e["profiles"].items(), key=lambda x: -x[1]))
            e["functions"] = dict(sorted(e["functions"].items(), key=lambda x: -x[1])[:10])
            result.append({"service": svc, "problem": prob, **e})
    result.sort(key=lambda r: (not r["several_clients_now"], -r["last_hour"], -r["count"]))
    return result


def sfn_run_input(client, execution_arn, max_failures=3):
    """Inputs needed to reproduce a Step Functions failure, read from its execution history."""
    events = []
    for page in client.get_paginator("get_execution_history").paginate(
            executionArn=execution_arn, includeExecutionData=True,
            PaginationConfig={"PageSize": 1000, "MaxItems": 5000}):
        events += page.get("events", [])
    events.sort(key=lambda e: e["id"])

    def pretty(text, n=20000):
        if text is None:
            return None
        try:
            text = json.dumps(json.loads(text), indent=1)
        except (ValueError, TypeError):
            pass
        return text if len(text) <= n else text[:n] + f"\n... [{len(text) - n} more chars]"

    run_input, state, state_input, payload, failures = None, None, None, None, []
    for ev in events:
        t = ev["type"]
        if t == "ExecutionStarted":
            run_input = ev.get("executionStartedEventDetails", {}).get("input")
        elif t.endswith("StateEntered"):
            d = ev.get("stateEnteredEventDetails", {})
            state, state_input, payload = d.get("name"), d.get("input"), None
        elif t == "LambdaFunctionScheduled":
            d = ev.get("lambdaFunctionScheduledEventDetails", {})
            payload = {"resource": d.get("resource"), "payload": d.get("input")}
        elif t == "TaskScheduled":
            d = ev.get("taskScheduledEventDetails", {})
            params = d.get("parameters")
            try:
                pj = json.loads(params)
                payload = {"resource": pj.get("FunctionName") or d.get("resource"),
                           "payload": json.dumps(pj.get("Payload", pj))}
            except (ValueError, TypeError, AttributeError):
                payload = {"resource": d.get("resource"), "payload": params}
        elif (t.endswith(("Failed", "TimedOut")) and not t.startswith("Execution")) and len(failures) < max_failures:
            det = _details(ev)
            failures.append({"state": state, "event": t, "error": det.get("error"), "cause": (det.get("cause") or "")[:3000],
                             "state_input": pretty(state_input),
                             "lambda": (payload or {}).get("resource"),
                             "lambda_payload": pretty((payload or {}).get("payload"))})
    return {"execution_arn": execution_arn, "run_input": pretty(run_input), "failures": failures}


def deploy_impact_hourly(store, d, window_hours=24):
    """Before/after for a deploy from the hourly counts (kept baseline_days), for when the raw lines from
    before the deploy are no longer loaded. Whole hours only; the deploy's own hour is skipped."""
    now_h = int(time.time() // 3600)
    t0 = d["deployed_at"] // 3_600_000
    W = max(1, int(round(window_hours)))
    b0, b1, a0, a1 = t0 - W, t0, t0 + 1, min(now_h, t0 + 1 + W)
    # only hours the run counts also cover, so errors and runs come from the same hours
    cov_sql = "hour IN (SELECT DISTINCT hour FROM run_hours WHERE profile = ? AND hour >= ? AND hour < ?)"
    q_bad = ("SELECT etype, sig, MAX(level), SUM(n) FROM pattern_hours WHERE profile = ? AND grp = ? "
             f"AND {cov_sql} AND level IN ('error','suspect') GROUP BY etype, sig")
    q_runs = "SELECT COALESCE(SUM(runs), 0) FROM run_hours WHERE profile = ? AND grp = ? AND hour >= ? AND hour < ?"
    q_cov = "SELECT COUNT(DISTINCT hour) FROM run_hours WHERE profile = ? AND hour >= ? AND hour < ?"
    p, g = d["profile"], d["log_group"]
    with store.lock:
        cov_b = store.db.execute(q_cov, (p, b0, b1)).fetchone()[0]
        cov_a = store.db.execute(q_cov, (p, a0, a1)).fetchone()[0] if a1 > a0 else 0
        pb = {(r[0], r[1]): (r[2], r[3]) for r in store.db.execute(q_bad, (p, g, p, b0, b1))}
        pa = {(r[0], r[1]): (r[2], r[3]) for r in store.db.execute(q_bad, (p, g, p, a0, a1))} if a1 > a0 else {}
        rb_n = store.db.execute(q_runs, (p, g, b0, b1)).fetchone()[0]
        ra_n = store.db.execute(q_runs, (p, g, a0, a1)).fetchone()[0] if a1 > a0 else 0
    if cov_b < max(1, W // 2):
        return None                      # not enough history before the deploy either
    lv = lambda m, l: sum(n for (lev, n) in m.values() if lev == l)
    cb = {"error": lv(pb, "error"), "suspect": lv(pb, "suspect"), "invocations": rb_n}
    ca = {"error": lv(pa, "error"), "suspect": lv(pa, "suspect"), "invocations": ra_n}
    per = "invocation" if rb_n and ra_n else "hour"
    rate = lambda c, h: (c["error"] + c["suspect"]) / (c["invocations"] if per == "invocation" else max(h, 1e-9))
    rb, ra = rate(cb, cov_b), rate(ca, max(cov_a, 1))
    eb, ea = cb["error"] + cb["suspect"], ca["error"] + ca["suspect"]
    new = [k for k in pa if k not in pb and pa[k][0] == "error"]
    if a1 - a0 < 1:
        verdict = "too early"
    elif new and ea:
        verdict = "new errors"
    elif eb and not ea:
        verdict = "fixed"
    elif not eb and not ea:
        verdict = "clean"
    elif ra < rb * 0.5:
        verdict = "better"
    elif ra > rb * 1.5:
        verdict = "worse"
    else:
        verdict = "no change"
    return {**d, "verdict": verdict, "before": cb, "after": ca, "rate_per": per, "rate_before": rb, "rate_after": ra,
            "after_hours": max(a1 - a0, 0), "window_hours": W, "source": "hourly counts"}


def deploy_impact(store, d, window_hours=24):
    """Errors / hidden errors for a function in equal windows before and after a deploy."""
    now = int(time.time() * 1000)
    t0, W = d["deployed_at"], int(window_hours * 3_600_000)
    after_end = min(now, t0 + W)
    base = {"profile": d["profile"], "grp": d["log_group"]}
    fb = {**base, "since_ms": t0 - W, "until_ms": t0 - 1}
    fa = {**base, "since_ms": t0, "until_ms": after_end}
    cb, ca = store.level_counts(fb), store.level_counts(fa)
    pb = {(g["etype"], g["sig"]): g for g in store.summary({**fb, "level": "error,suspect"})}
    pa = {(g["etype"], g["sig"]): g for g in store.summary({**fa, "level": "error,suspect"})}
    pats = []
    for k in set(pb) | set(pa):
        g = pa.get(k) or pb.get(k)
        nb, na = pb[k]["count"] if k in pb else 0, pa[k]["count"] if k in pa else 0
        pats.append({"etype": k[0], "sig": k[1], "level": g["level"], "before": nb, "after": na,
                     "status": "new" if not nb else "gone" if not na else "still",
                     "sample": (pa.get(k) or pb.get(k))["sample"][:1500]})
    pats.sort(key=lambda x: ({"new": 0, "still": 1, "gone": 2}[x["status"]], -(x["after"] + x["before"])))
    after_h = (after_end - t0) / 3_600_000

    def rate(c, hours):
        bad = c["error"] + c["suspect"]
        return bad / c["invocations"] if c["invocations"] else bad / max(hours, 1e-9)
    per = "invocation" if cb["invocations"] and ca["invocations"] else "hour"
    rb, ra = rate(cb, window_hours), rate(ca, after_h)
    new = sum(1 for x in pats if x["status"] == "new")
    gone = sum(1 for x in pats if x["status"] == "gone")
    eb, ea = cb["error"] + cb["suspect"], ca["error"] + ca["suspect"]
    if after_h < 0.25 and ca["invocations"] < 5:
        verdict = "too early"
    elif new and ea:
        verdict = "new errors"
    elif eb and not ea:
        verdict = "fixed"
    elif not eb and not ea:
        verdict = "clean"
    elif ra < rb * 0.5:
        verdict = "better"
    elif ra > rb * 1.5:
        verdict = "worse"
    else:
        verdict = "no change"
    return {"deploy": d, "window_hours": window_hours, "after_hours": round(after_h, 2),
            "before": cb, "after": ca, "rate_per": per, "rate_before": rb, "rate_after": ra,
            "new_patterns": new, "gone_patterns": gone, "verdict": verdict, "patterns": pats}


def deploy_check(store, workers, d, window_hours=6):
    """Before/after verdict for one deploy (as on the Clients tab), or None if the 'before' isn't loaded."""
    w = next((w for w in workers if w.profile == d["profile"] and w.region == d["region"]), None)
    covered = getattr(w, "covered_from", None) or int(time.time() * 1000)
    imp = deploy_impact(store, d, window_hours)
    if covered <= d["deployed_at"] - window_hours * 3_600_000:
        return imp
    return deploy_impact_hourly(store, d, window_hours)


VERSION_DESC_RX = re.compile(r"\b(?:git|commit|sha|version|release|v)[\s:=#]*([0-9a-f]{7,40}|v?\d[\w.\-]{0,38})\b", re.I)
VERSION_ENV_KEYS = ("GIT_SHA", "GIT_COMMIT", "COMMIT_SHA", "CODE_VERSION", "APP_VERSION", "VERSION",
                    "RELEASE", "BUILD_ID", "DEPLOY_VERSION")


def infra_views(store, workers, profile=None):
    """(worker, snapshot, REPORT stats) for each account/region, optionally one profile."""
    now = int(time.time() * 1000)
    out = []
    for w in workers:
        if profile and w.profile != profile:
            continue
        snap = store.get_infra(w.key) or {}
        stats = aws_infra.report_stats(store, w.profile, w.region, now - DAY_MS)
        out.append((w, snap, stats))
    return out


def tag(rows, w):
    for r in rows:
        r["profile"], r["region"] = w.profile, w.region
    return rows


def build_digest(store, workers, cfg, profile=None):
    """Per-client morning summary: what needs attention today."""
    now = int(time.time() * 1000)
    out = []
    by_profile = {}
    for w, snap, stats in infra_views(store, workers, profile):
        by_profile.setdefault(w.profile, []).append((w, snap, stats))
    for prof, views in sorted(by_profile.items(), key=lambda kv: (PREFS.rank(kv[0]) if PREFS else 1, kv[0])):
        if PREFS and not profile and PREFS.asleep(prof):
            continue
        sec = []

        def add(title, items):
            if items:
                sec.append({"title": title, "items": items[:8] + ([f"... and {len(items) - 8} more"] if len(items) > 8 else [])})
        sched, fns, apis, alarms, secrets, cost = [], [], [], [], [], 0.0
        for w, snap, stats in views:
            sched += [r for r in aws_infra.schedule_health(snap, stats, now, w.covered_from)
                      if r["status"] in ("not running", "missed runs", "target missing", "last run failed")]
            fh = aws_infra.function_health(snap, stats, now)
            fns += fh
            cost += sum(f["cost_24h"] for f in fh)
            apis += [a for a in aws_infra.api_report(snap) if a["e5"]]
            alarms += [a for a in snap.get("alarms", []) if a["state"] == "ALARM"]
        add("Scheduled jobs that didn't run properly",
            [f"{r['name']} ({r['expression']}) -> {r['function'] or r['state_machine'] or r['target']}: {r['status']}. {r['detail']}"
             for r in sched])
        pats = store.annotate(store.summary({"hours": 24, "profile": prof, "level": "error,suspect", "hide_muted": "1"}), prof)
        add("Regressions (marked fixed, came back)", [f"{g['etype']}: {g['sig'][:120]} ({g['count']}x)" for g in pats if g.get("regression")])
        add("New since yesterday", [f"{g['etype']}: {g['sig'][:120]} ({g['count']}x, {', '.join(list(g['log_groups'])[:2])})"
                                    for g in pats if g.get("is_new")])
        add("Spiking", [f"{g['etype']}: {g['sig'][:120]} ({g['last24']} today vs {g['prev7_daily_avg']}/day)"
                        for g in pats if g.get("is_spike") and not g.get("below_threshold")])
        nothing = [d for w, snap, stats in views for d in aws_ops.did_nothing(store, snap, w.profile, w.region, now, EXTRA_RX)]
        add("Ran but did nothing / went quiet", [f"{aws_ops.function_from_group(d['group']) or d['group']}: {d['detail']}"
                                                 for d in nothing])
        tot_e = sum(g["count"] for g in pats if g["level"] == "error")
        tot_s = sum(g["count"] for g in pats if g["level"] == "suspect")
        add("Top errors (24h)", [f"{g['etype']}: {g['sig'][:120]} - {g['count']}x" for g in pats[:3]])
        deps = []
        for d in store.list_deploys(prof, now - DAY_MS):
            imp = deploy_impact(store, d, 24)
            deps.append(f"{d['function']} {d['kind']}{' ' + d['label'] if d['label'] else ''} at {iso(d['deployed_at'])}: {imp['verdict']}")
        add("Deploys in the last 24h", deps)
        add("Partner API problems", [f"{p['service']} {p['problem']}: {p['count']} lines ({p['last_hour']} in last hour)"
                                     + (" - several clients" if p["several_clients_now"] else "")
                                     for p in partner_health(store, {"hours": 24, "profile": prof}, cfg["partner_services"],
                                                             cfg.get("partner_function_hints"))])
        add("CloudWatch alarms firing", [f"{a['name']}: {a['reason'][:150]}" for a in alarms])
        add("API Gateway server errors", [f"{a['api']} ({a['stage']}): {a['e5']} 5xx of {a['requests']} requests" for a in apis])
        add("Functions needing attention", [f"{f['name']}: {', '.join(x for x in f['flags'] if 'runtime' not in x and 'layer' not in x)}"
                                            for f in fns if any('runtime' not in x and 'layer' not in x for x in f['flags'])])
        dep_rt = sorted({f["runtime"] for f in fns if f["runtime_status"] == "deprecated"})
        n_old = sum(1 for f in fns if f["runtime_status"] in ("deprecated", "soon"))
        n_lay = sum(1 for f in fns if f["outdated_layers"])
        if n_old or n_lay:
            add("Upgrade backlog", ([f"{n_old} functions on deprecated / soon-deprecated runtimes ({', '.join(dep_rt)})"] if n_old else [])
                + ([f"{n_lay} functions on an outdated layer version"] if n_lay else []))
        out.append({"profile": prof, "errors_24h": tot_e, "hidden_24h": tot_s, "cost_24h": round(cost, 2),
                    "ok": not sec or all(x["title"] in ("Top errors (24h)", "Upgrade backlog", "Deploys in the last 24h") for x in sec),
                    "sections": sec})
    out.sort(key=lambda d: (d["ok"], -len(d["sections"])))
    return out


def digest_text(dg):
    lines = [f"AWS daily digest - {time.strftime('%a %d %b %Y %H:%M')}", ""]
    quiet = [d["profile"] for d in dg if d["ok"] and not d["sections"]]
    for d in dg:
        if d["profile"] in quiet:
            continue
        lines.append(f"## {d['profile']} - {d['errors_24h']} errors, {d['hidden_24h']} hidden errors, ~${d['cost_24h']} Lambda cost (24h)")
        for s in d["sections"]:
            lines.append(f"* {s['title']}:")
            lines += [f"    - {i}" for i in s["items"]]
        lines.append("")
    if quiet:
        lines.append("All quiet: " + ", ".join(quiet))
    return "\n".join(lines)


EXTRA_RX = []
OLLAMA_WAIT_S = 180                 # at start, keep checking this long for Ollama before warning
_clients_cache = {"at": 0, "data": None}


def ops_helpers(store, workers, cfg):
    now = int(time.time() * 1000)

    def schedules(profile):
        return [r for w, snap, st in infra_views(store, workers, profile)
                for r in aws_infra.schedule_health(snap, st, now, w.covered_from)]

    def functions(profile):
        return [r for w, snap, st in infra_views(store, workers, profile) for r in aws_infra.function_health(snap, st, now)]

    def deploys(profile, since):
        out = []
        for d in store.list_deploys(profile, since):
            out.append({**d, "verdict": deploy_impact(store, d, 24)["verdict"]})
        return out

    return {"infra": store.get_infra, "pattern_totals": store.pattern_totals, "mutes": store.list_mutes,
            "schedules": schedules, "functions": functions, "deploys": deploys,
            "partners": lambda p: partner_health(store, {"hours": 24, "profile": p}, cfg["partner_services"],
                                                 cfg.get("partner_function_hints"))}


def brief_context(store, workers, cfg):
    """Everything the morning brief is written from: client cards, hot patterns of red / amber clients, tasks."""
    cards = clients_overview(store, workers, cfg, max_age=300)
    out = [f"Snapshot {time.strftime('%Y-%m-%d %H:%M')} (tower time). Red = broken, amber = watch."]
    for c in cards:
        if c.get("asleep"):
            continue
        out.append(f"\n## {'(priority) ' if c.get('priority') == 'high' else ''}{c['profile']}: {c['status'].upper()}")
        out.append(f"errors 24h {c.get('errors_24h')} (day before {c.get('errors_prev')}), hidden {c.get('hidden_24h')} "
                   f"(day before {c.get('hidden_prev')}), runs {c.get('runs_24h')} ({c.get('failed_runs_24h')} failed, "
                   f"usual ~{c.get('failed_usual')}/day), records {c.get('records_24h')} (usual ~{c.get('records_usual')}/day)")
        out += [f"- {r}" for r in (c.get("reasons") or [])[:12]]
        out += [f"- deploy {d['function']} {_ago_s(d['at'])}: {d['verdict']}" for d in c.get("recent_deploys") or []]
        if c["status"] not in ("red", "amber"):
            continue
        pats = store.annotate(store.summary({"hours": 24, "profile": c["profile"], "level": "error,suspect",
                                             "hide_muted": "1"}), c["profile"])
        hot = [g for g in pats if (g.get("is_new") or g.get("is_spike") or g.get("regression"))
               and not g.get("likely_format")][:aws_brief.MAX_PATTERNS]
        for g in hot:
            a = g.get("ai") or {}
            tag = "REGRESSION" if g.get("regression") else "NEW" if g.get("is_new") else "SPIKE"
            out.append(f"  * [{g['level']}] {g['etype']}: {g['sig'][:200]} - {g['count']}x {tag} in "
                       f"{', '.join(list(g.get('log_groups') or {})[:2])}"
                       + (f" | tower triage: {a.get('verdict')}: {str(a.get('summary') or a.get('cause') or '')[:200]}" if a else ""))
    green = [c["profile"] for c in cards if c.get("status") == "green"]
    out.append(f"\n## GREEN (quiet): {', '.join(green) or 'none'}")
    for mod in (REPOS, WAITING, REPORTS, REPOCHECK):
        try:
            line = mod.short() if mod else ""
        except Exception:
            line = ""
        if line:
            out.append("\n## " + line[:900])
    if TASKS:
        today = time.strftime("%Y-%m-%d")
        prop = TASKS.list("proposed")
        over = [t for t in TASKS.list("open,in_progress,waiting") if t.get("due") and t["due"] < today]
        out.append(f"\n## Tasks\nproposed from yesterday's mail / meetings: {len(prop)}"
                   + (": " + "; ".join(f"{t['title']} ({t.get('client') or '-'})" for t in prop[:10]) if prop else ""))
        out.append(f"overdue: {len(over)}" + (": " + "; ".join(f"{t['title']} (due {t['due']})" for t in over[:10]) if over else ""))
        ready = TASKS.ready()
        out.append(f"READY for you (a fix PR or draft is attached - review / merge): {len(ready)}"
                   + (": " + "; ".join(f"#{t['id']} {t['title']} ({t.get('client') or '-'}) {t.get('pr_url') or 'draft'}"
                                       for t in ready[:15]) if ready else ""))
        if PRCLOSE and PRCLOSE.last.get("closed"):
            out.append("closed by merged PRs since the last scan: " + "; ".join(PRCLOSE.last["closed"][:10]))
    return "\n".join(out)


def _ago_s(ms):
    h = (time.time() * 1000 - ms) / 3_600_000
    return f"{h:.0f}h ago" if h < 48 else f"{h / 24:.0f}d ago"


def level_counts_window(store, profile, start, end, chronic=()):
    """Errors / hidden errors in a window; hidden errors from chronic patterns are left out."""
    with store.lock:
        rows = store.db.execute("SELECT level, etype, sig, COUNT(*) FROM events WHERE profile = ? AND ts >= ? AND ts < ? "
                                "AND level IN ('error','suspect') GROUP BY level, etype, sig", (profile, start, end)).fetchall()
    return {"errors": sum(r[3] for r in rows if r[0] == "error"),
            "hidden": sum(r[3] for r in rows if r[0] == "suspect" and (r[1], r[2]) not in chronic)}


def error_windows(store, profile, data_from, now, chronic=()):
    """Errors / hidden errors in the last 1h, 6h, 24h, each with the window just before it.
    Uses the loaded lines when they cover the window, else the hourly counts (kept baseline_days)."""
    out = {}
    for label, hrs in (("1h", 1), ("6h", 6), ("24h", 24)):
        w = hrs * 3_600_000
        cur = level_counts_window(store, profile, now - w, now, chronic)
        if now - 2 * w >= data_from:
            prev = level_counts_window(store, profile, now - 2 * w, now - w, chronic)
        else:
            pt = store.pattern_totals(profile, now - 2 * w, now - w - 1)
            prev = ({"errors": sum(v["n"] for v in pt.values() if v["level"] == "error"),
                     "hidden": sum(v["n"] for k, v in pt.items() if v["level"] == "suspect" and k not in chronic)}
                    if pt else None)
        out[label] = {**cur, "prev_errors": prev["errors"] if prev else None,
                      "prev_hidden": prev["hidden"] if prev else None}
    return out


def clients_overview(store, workers, cfg, max_age=60):
    if _clients_cache["data"] is not None and time.time() - _clients_cache["at"] < max_age:
        return _clients_cache["data"]
    now = int(time.time() * 1000)
    status = store.get_status()
    profiles = sorted({w.profile for w in workers})
    cards = []
    for prof in profiles:
        if PREFS and PREFS.asleep(prof):
            cards.append({"profile": prof, "priority": "on_demand", "asleep": True, "status": "asleep",
                          "reasons": [], "red": 0})
            continue
        views = infra_views(store, workers, prof)
        conn_err = [status.get(w.key, {}).get("error") for w, _, _ in views if not status.get(w.key, {}).get("ok")]
        starting = bool(conn_err) and all(e == "starting…" for e in conn_err)
        sched, fns, alarms, api5, nothing = [], [], [], [], []
        for w, snap, st in views:
            sched += aws_infra.schedule_health(snap, st, now, w.covered_from)
            fns += aws_infra.function_health(snap, st, now)
            alarms += [a for a in snap.get("alarms", []) if a["state"] == "ALARM"]
            api5 += [a for a in aws_infra.api_report(snap) if a["e5"]]
            nothing += aws_ops.did_nothing(store, snap, w.profile, w.region, now, EXTRA_RX)
        pats = store.annotate(store.summary({"hours": 24, "profile": prof, "level": "error,suspect", "hide_muted": "1"}), prof)
        cur, prev = store.pattern_totals(prof, now - DAY_MS, now), store.pattern_totals(prof, now - 2 * DAY_MS, now - DAY_MS)
        rt = aws_ops.run_totals(store, prof, now - DAY_MS, now)
        pbase = aws_ops.profile_baseline(store, prof, now)
        # chronic = hidden-error patterns seen nearly every day, or in nearly every run (EVERY RUN badge)
        usual_daily = aws_ops.chronic_patterns(store, prof, now)
        chronic = set(usual_daily) | {(g["etype"], g["sig"]) for g in pats if g.get("likely_format")}
        jumps = []
        for g in pats:
            k = (g["etype"], g["sig"])
            if g["level"] == "suspect" and k in chronic:
                g["chronic"] = True
                u = usual_daily.get(k)
                if u is not None and g["count"] >= aws_ops.CHRONIC_JUMP_MIN and g["count"] >= aws_ops.CHRONIC_JUMP_RATIO * max(u, 1):
                    jumps.append({"etype": g["etype"], "count": g["count"], "usual": u})
        chronic_cur = {k: v for k, v in cur.items() if v["level"] == "suspect" and k in chronic}
        data_from = max((w.covered_from for w, _, _ in views), default=now)
        cov = {(w.profile, w.region): w.covered_from for w, _, _ in views}

        def impact(d, win=6):
            """Before/after for one deploy; 'before' from the loaded lines, else from the hourly counts."""
            imp = deploy_impact(store, d, win)
            loaded = cov.get((d["profile"], d["region"]), now) <= d["deployed_at"] - win * 3_600_000
            if not loaded:
                hourly = deploy_impact_hourly(store, d, win)
                if hourly:
                    imp, loaded = hourly, True
            return {"function": d["function"], "at": d["deployed_at"], "label": d["label"], "kind": d["kind"],
                    "verdict": imp["verdict"] if loaded else "before not loaded", "before_loaded": loaded,
                    "before": imp["before"]["error"] + imp["before"]["suspect"],
                    "after": imp["after"]["error"] + imp["after"]["suspect"],
                    "rate_per": imp["rate_per"], "rate_before": imp["rate_before"], "rate_after": imp["rate_after"],
                    "after_hours": imp["after_hours"], "window_hours": win}
        deps = store.list_deploys(prof, now - 7 * DAY_MS)
        latest = {}
        for d in deps:                                   # newest first: keep each function's latest deploy
            latest.setdefault(d["function"], d)
        last_dep = impact(deps[0]) if deps else None
        recent = [impact(d) for d in latest.values() if d["deployed_at"] >= now - DAY_MS]
        bad_deps = [x for x in recent if x["verdict"] in ("worse", "new errors")]
        parts = {
            "connected": not conn_err, "connection_error": (conn_err or [""])[0], "starting": starting,
            "sched_bad": [x for x in sched if x["status"] in ("not running", "missed runs", "target missing")],
            "last_failed": [x for x in sched if x["status"] == "last run failed"],
            "regressions": [g for g in pats if g.get("regression")],
            "new": [g for g in pats if g.get("is_new") and not g.get("below_threshold")],
            "spikes": [g for g in pats if g.get("is_spike")],
            "alarms": alarms, "api5xx": api5, "nothing": nothing, "bad_deploys": bad_deps,
            "partners": partner_health(store, {"hours": 6, "profile": prof}, cfg["partner_services"],
                                       cfg.get("partner_function_hints")),
            "star": bool(PREFS and PREFS.priority(prof) == "high"),
            "chronic_jumps": jumps, "chronic_24h": sum(v["n"] for v in chronic_cur.values()),
            "chronic_patterns": len(chronic_cur), "failed_usual": pbase["failed_usual"], "baseline_days": pbase["days"],
            "near_limits": sum(1 for f in fns if any(("timeout" in x or "memory" in x) for x in f["flags"])),
            "deprecated": sum(1 for f in fns if f["runtime_status"] == "deprecated"),
            "errors_24h": sum(v["n"] for v in cur.values() if v["level"] == "error"),
            "errors_prev": sum(v["n"] for v in prev.values() if v["level"] == "error"),
            "hidden_24h": sum(v["n"] for k, v in cur.items() if v["level"] == "suspect" and k not in chronic),
            "hidden_prev": sum(v["n"] for k, v in prev.items() if v["level"] == "suspect" and k not in chronic),
            "runs_24h": sum(v["runs"] for v in rt.values()), "failed_runs_24h": sum(v["failed"] for v in rt.values()),
            "records_24h": sum(v["records"] for v in rt.values()),
            "records_usual": pbase["records_usual"],
            "sched_ok": sum(1 for x in sched if x["status"] == "ok"), "sched_total": len(sched),
            "last_deploy": last_dep, "cost_30d": round(sum(f["cost_30d"] for f in fns), 2),
            "windows": error_windows(store, prof, data_from, now, chronic),
            "recent_deploys": sorted(recent, key=lambda x: -x["at"])[:6],
            "functions": len(fns), "accounts": [w.key for w, _, _ in views]}
        card = aws_ops.client_card(prof, parts)
        card["priority"] = PREFS.priority(prof) if PREFS else "normal"
        card["asleep"] = False
        cards.append(card)
    # Starred projects first, on-demand last; within each: most critical first: most errors in the last 24h (then last 1h, hidden errors, status as tie-breakers)
    order = {"red": 0, "amber": 1, "green": 2, "asleep": 3}
    win = lambda c, k, f: ((c.get("windows") or {}).get(k) or {}).get(f) or 0   # the numbers shown on the card
    rank = lambda c: 3 if c.get("asleep") else aws_prefs.RANK.get(c.get("priority") or "normal", 1)
    cards.sort(key=lambda c: (rank(c), -(win(c, "24h", "errors") or c.get("errors_24h") or 0), -win(c, "1h", "errors"),
                              -win(c, "24h", "hidden"), order[c["status"]], -c["red"], c["profile"]))
    _clients_cache.update(at=time.time(), data=cards)
    return cards


def parse_aws_time(text):
    """Lambda LastModified, e.g. '2026-10-07T09:12:33.000+0000' (any fraction length / Z)."""
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?", text)
    dt = datetime.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")
    tz = m.group(3) or "Z"
    off = 0 if tz == "Z" else (1 if tz[0] == "+" else -1) * (int(tz[1:3]) * 60 + int(tz[-2:]))
    dt = dt.replace(tzinfo=datetime.timezone(datetime.timedelta(minutes=off)))
    return dt + datetime.timedelta(microseconds=int((m.group(2) or "0")[:6].ljust(6, "0")))


def version_label(description, env):
    """Version from the function description ('git abc1234') or a whitelisted env var.
    Other environment variables are never read or stored (they often hold secrets)."""
    m = VERSION_DESC_RX.search(description or "")
    if m:
        return m.group(1)[:40]
    for k in VERSION_ENV_KEYS:
        if env.get(k):
            return str(env[k])[:40]
    return ""


def iso(ms):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ms / 1000))


def events_csv(events):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["time", "profile", "account", "region", "log_group", "log_stream", "level",
                "kind", "type", "signature", "why_suspect", "message"])
    for e in events:
        w.writerow([iso(e["ts"]), e["profile"], e["account"], e["region"], e["group"],
                    e["stream"], e["level"], e["kind"], e["etype"], e["sig"], e["hint"], e["message"]])
    return buf.getvalue()


def summary_csv(rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["count", "level", "type", "signature", "why_suspect", "profiles",
                "log_groups", "first_seen", "last_seen", "latest_sample"])
    for g in rows:
        w.writerow([
            g["count"], g["level"], g["etype"], g["sig"], g["hint"],
            "; ".join(f"{p} ({n})" for p, n in g["profiles"].items()),
            "; ".join(f"{p} ({n})" for p, n in g["log_groups"].items()),
            iso(g["first_seen"]), iso(g["last_seen"]), g["sample"],
        ])
    return buf.getvalue()


def volume_csv(rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["profile", "log_group", "total", *LEVELS, "last_event"])
    for g in rows:
        w.writerow([g["profile"], g["group"], g["total"], *[g[l] for l in LEVELS], iso(g["last"])])
    return buf.getvalue()


# --------------------------------------------------------------------------- step functions

def _ms(dt):
    return int(dt.timestamp() * 1000) if dt else 0


def _dur(ms):
    s = ms / 1000
    return f"{s:.1f}s" if s < 120 else f"{s / 60:.1f}m" if s < 7200 else f"{s / 3600:.1f}h"


def _details(ev):
    for k, v in ev.items():
        if k.endswith("EventDetails") and isinstance(v, dict):
            return v
    return {}


def _cause_text(cause):
    """Lambda causes are JSON {errorType, errorMessage, stackTrace}; make them readable."""
    if not cause:
        return "", ""
    try:
        c = json.loads(cause)
    except (ValueError, TypeError):
        return cause[:3000], ""
    if isinstance(c, dict) and ("errorMessage" in c or "errorType" in c):
        trace = c.get("stackTrace") or []
        if isinstance(trace, list):
            trace = "\n".join(str(t).rstrip() for t in trace)
        text = f"{c.get('errorType', '')}: {c.get('errorMessage', '')}".strip(": ")
        return (text + ("\n" + str(trace) if trace else ""))[:3000], c.get("errorType", "")
    return json.dumps(c, indent=1)[:3000], ""


def summarize_history(events):
    """Walk an execution history: path of states, every failure (with the state it happened in)."""
    path, failures, final, state = [], [], None, None
    for ev in sorted(events, key=lambda e: e["id"]):
        t = ev["type"]
        if t.endswith("StateEntered"):
            state = ev.get("stateEnteredEventDetails", {}).get("name")
            path.append(state)
        elif t in ("ExecutionFailed", "ExecutionTimedOut", "ExecutionAborted"):
            final = (t, _details(ev))
        elif t.endswith(("Failed", "TimedOut")) and not t.startswith("Execution"):
            d = _details(ev)
            failures.append({"state": state, "type": t, "error": d.get("error") or t,
                             "cause": d.get("cause") or ""})
    return path, failures, final


class StepFunctionsScanner:
    """Turns Step Functions executions into feed entries for one account/region."""

    def __init__(self, worker):
        self.w = worker
        self.cfg = worker.cfg
        self.client = None
        self.machines = {}          # arn -> {"name", "type"}
        self.inspected = {}         # execution arn -> True (bounded)
        self.error = None

    def connect(self, session):
        self.client = session.client(
            "stepfunctions", config=BotoConfig(retries={"max_attempts": 8, "mode": "adaptive"}))

    def refresh(self):
        try:
            machines = {}
            for page in self.client.get_paginator("list_state_machines").paginate():
                for m in page.get("stateMachines", []):
                    machines[m["stateMachineArn"]] = {"name": m["name"], "type": m.get("type", "STANDARD")}
            self.machines, self.error = machines, None
        except Exception as ex:
            self.error = str(ex).splitlines()[0][:200]

    def executions(self, arn, status, start, end, cap, by_stop=True, max_scan=1000):
        """Newest-first executions with this status whose stop (or start) time is in [start, end]."""
        out, oldest_start = [], start - self.cfg["sfn_lookback_hours"] * 3_600_000
        pages = self.client.get_paginator("list_executions").paginate(
            stateMachineArn=arn, statusFilter=status,
            PaginationConfig={"PageSize": 100, "MaxItems": max_scan})
        for page in pages:
            for ex in page.get("executions", []):
                st = _ms(ex.get("startDate"))
                if st < oldest_start:
                    return out
                t = _ms(ex.get("stopDate")) if by_stop else st
                if t >= start and (not end or t <= end):
                    out.append(ex)
                    if len(out) >= cap:
                        return out
        return out

    def history(self, ex_arn):
        events = []
        pages = self.client.get_paginator("get_execution_history").paginate(
            executionArn=ex_arn, includeExecutionData=False,
            PaginationConfig={"PageSize": 1000, "MaxItems": 3000})
        for page in pages:
            events += page.get("events", [])
        return events

    def entry(self, ex, sm, level, kind, etype, sig, hint, message, suffix):
        w = self.w
        return {"id": f"{w.key}:sfn{suffix}:{ex['executionArn']}",
                "ts": _ms(ex.get("stopDate")) or int(time.time() * 1000),
                "profile": w.profile, "account": w.account, "region": w.region,
                "group": f"stepfunctions:{sm['name']}", "stream": ex["executionArn"],
                "message": message, "level": level, "hint": hint, "etype": etype,
                "sig": normalize(sig), "kind": kind}

    def failed_entry(self, ex, sm, status):
        path, failures, final = summarize_history(self.history(ex["executionArn"]))
        fd = final[1] if final else {}
        last = failures[-1] if failures else {}
        error = fd.get("error") or last.get("error") or status
        cause, ctype = _cause_text(fd.get("cause") or last.get("cause"))
        state = last.get("state") or (path[-1] if path else "?")
        dur = _ms(ex.get("stopDate")) - _ms(ex.get("startDate"))
        lines = [f"Step Functions execution {status}: {sm['name']} / {ex['name']}",
                 f"Failed in state: {state}",
                 f"Error: {error}" + (f" ({ctype})" if ctype and ctype not in error else ""),
                 f"Cause: {cause or '(none given)'}",
                 f"Started {iso(_ms(ex.get('startDate')))} · ran {_dur(dur)}",
                 f"Path: {' → '.join(p for p in path[-15:] if p)}"]
        earlier = failures[:-1]
        if earlier:
            lines.append("Earlier failures in this run: " + "; ".join(
                f"{f['state']}: {f['error']}" for f in earlier[-5:]))
        kind = "timeout" if status == "TIMED_OUT" or "Timeout" in error else "error"
        return self.entry(ex, sm, "error", kind, error, f"{state}: {(cause or error).splitlines()[0][:150]}",
                          "", "\n".join(lines), "")

    def caught_entry(self, ex, sm):
        path, failures, _ = summarize_history(self.history(ex["executionArn"]))
        if not failures:
            return None
        counts = {}
        for f in failures:
            k = (f["state"], f["error"])
            counts.setdefault(k, [0, f["cause"]])[0] += 1
        lines = [f"Step Functions execution SUCCEEDED but had {len(failures)} failure(s) "
                 f"that were retried or caught: {sm['name']} / {ex['name']}"]
        for (state, err), (n, cause) in counts.items():
            text, _ = _cause_text(cause)
            lines.append(f"- {state}: {err}" + (f" ×{n}" if n > 1 else "") +
                         (f" — {text.splitlines()[0][:300]}" if text else ""))
        dur = _ms(ex.get("stopDate")) - _ms(ex.get("startDate"))
        lines.append(f"Started {iso(_ms(ex.get('startDate')))} · ran {_dur(dur)}")
        (state, err), _ = next(iter(counts.items()))
        hint = "caught/retried: " + ", ".join(sorted({e for _, e in counts}))[:120]
        return self.entry(ex, sm, "suspect", "suspect", err + " (caught/retried)", f"{state}: {err}",
                          hint, "\n".join(lines), "-caught")

    def stuck_entry(self, ex, sm, now):
        age = now - _ms(ex.get("startDate"))
        e = self.entry(ex, sm, "suspect", "suspect", "Long-running execution", f"{sm['name']} running long",
                       f"running {_dur(age)}",
                       f"Step Functions execution still RUNNING after {_dur(age)}: {sm['name']} / {ex['name']}\n"
                       f"Started {iso(_ms(ex.get('startDate')))}", "-stuck")
        e["ts"] = now
        return e

    def seen(self, key):
        """Remember executions already read so their history isn't fetched again every poll."""
        if key in self.inspected:
            return True
        self.inspected[key] = True
        if len(self.inspected) > 50000:
            self.inspected.pop(next(iter(self.inspected)))
        return False

    def scan(self, start, end, live, max_scan=1000, succeeded_cap=None):
        """Collect findings for [start, end]; returns list of entries."""
        succeeded_cap = succeeded_cap or self.cfg["sfn_max_succeeded_per_poll"]
        if not self.client or not self.machines:
            return []
        out, now = [], int(time.time() * 1000)
        for arn, sm in list(self.machines.items()):
            if sm["type"] != "STANDARD":
                continue                        # Express runs are only visible through their log group
            try:
                for status in ("FAILED", "TIMED_OUT", "ABORTED"):
                    for ex in self.executions(arn, status, start, end, 500, max_scan=max_scan):
                        if self.seen("f:" + ex["executionArn"]):
                            continue
                        out.append(self.failed_entry(ex, sm, status))
                if self.cfg["sfn_inspect_succeeded"]:
                    for ex in self.executions(arn, "SUCCEEDED", start, end, succeeded_cap,
                                              max_scan=max_scan):
                        if self.seen("s:" + ex["executionArn"]):
                            continue
                        e = self.caught_entry(ex, sm)
                        if e:
                            out.append(e)
                if live:
                    limit = now - self.cfg["sfn_stuck_minutes"] * 60_000
                    for ex in self.executions(arn, "RUNNING", 0, None, 100, by_stop=False):
                        if _ms(ex.get("startDate")) < limit:
                            out.append(self.stuck_entry(ex, sm, now))
                self.error = None
            except Exception as ex:
                self.error = f"{sm['name']}: {str(ex).splitlines()[0][:200]}"
                if "AccessDenied" in str(ex):
                    break
        return out


# --------------------------------------------------------------------------- worker

class Worker(threading.Thread):
    """Polls one (profile, region) pair: live tail + background history backfill."""

    def __init__(self, profile, region, cfg, store):
        super().__init__(daemon=True)
        self.profile, self.region, self.cfg, self.store = profile, region, cfg, store
        self.key = f"{profile}/{region}"
        self.cov_key = "v2|" + self.key      # v2 = all-logs capture (re-pulls history once)
        self.groups = {}
        self.groups_refreshed = 0
        self.account = "?"
        self.sampled = 0                     # times a group was too busy to pull every line
        self.sfn = StepFunctionsScanner(self) if cfg["step_functions"] else None
        now = int(time.time() * 1000)
        sc = store.get_coverage("sfn|" + self.key)
        # Step Functions keeps execution history for 90 days; start with the same window as the logs
        self.sfn_covered_from = sc["covered_from"] if sc else now - cfg["lookback_minutes"] * 60_000
        self.keep_ms = int(cfg["keep_hours"] * 3_600_000)
        self.info_keep_ms = int(float(cfg.get("info_keep_hours") or cfg["keep_hours"]) * 3_600_000)
        ex = store.get_coverage("exp|" + self.key)
        self.hist_expires = ex["covered_from"] if ex else 0   # when an older pulled range expires
        self.last_expire_check = 0
        cov = store.get_coverage(self.cov_key)
        if cov:
            self.covered_from = cov["covered_from"]
            self.target = cov["target"] or self.covered_from
            keep_from = now - self.keep_ms
            if now >= self.hist_expires:
                # an older range picked earlier has expired: don't resume pulling weeks of history
                self.target = max(self.target, keep_from)
                self.covered_from = max(self.covered_from, keep_from)
                self.sfn_covered_from = max(self.sfn_covered_from, keep_from)
            # fast start: catch up only the last startup_hours live; the rest of the gap is
            # backfilled in the background after the feed is up
            fast_from = now - int(cfg["startup_hours"] * 3_600_000)
            last = cov["last_polled"] or 0
            if last < fast_from:
                # gap between the last poll and now: refill it backwards from fast_from
                # (lines already in the cache are skipped as duplicates)
                self.cursor = self.covered_from = fast_from
                self.target = min(self.target, keep_from)
            else:
                self.cursor = last
        else:
            self.cursor = self.covered_from = self.target = now - cfg["lookback_minutes"] * 60_000
            self.save()
        self.sfn_cursor, self.sfn_last_poll = self.cursor, 0
        self.lam, self.lambda_count, self.lambda_error, self.deploys_checked = None, 0, None, 0
        self.infra = None
        self.sleeping = False                # on-demand project not opened recently: not polled
        sd = store.get_coverage("seed|" + self.key)
        if sd:
            self.seed_from, self.seed_target = sd["covered_from"], sd["target"]
        else:   # one-time errors-only pull of the last week, so "new" / "spike" have a baseline
            self.seed_from = (now - cfg["lookback_minutes"] * 60_000) // 3_600_000 * 3_600_000
            self.seed_target = self.seed_from - cfg["seed_baseline_days"] * DAY_MS
            store.set_coverage("seed|" + self.key, self.seed_from, 0, self.seed_target)

    def save(self):
        self.store.set_coverage(self.cov_key, self.covered_from, self.cursor, self.target)
        self.store.set_coverage("sfn|" + self.key, self.sfn_covered_from, 0, 0)
        self.store.set_coverage("exp|" + self.key, self.hist_expires, 0, 0)

    def expire(self):
        """Once a pulled range is more than keep_hours old, delete it and forget it was loaded,
        so picking that range again pulls it fresh from AWS."""
        now = int(time.time() * 1000)
        if self.info_keep_ms < self.keep_ms:      # plain info lines in the live window go sooner
            self.store._delete_batched("profile=? AND region=? AND level='info' AND ts BETWEEN ? AND ?",
                                       (self.profile, self.region, now - self.keep_ms, now - self.info_keep_ms))
        if now < self.hist_expires:
            return 0
        cutoff = now - self.keep_ms
        if min(self.covered_from, self.target, self.sfn_covered_from) < cutoff:
            self.covered_from = max(self.covered_from, cutoff)
            self.target = max(self.target, cutoff)
            self.sfn_covered_from = max(self.sfn_covered_from, cutoff)
            if self.sfn:
                self.sfn.inspected.clear()
            self.save()
        return self.store.delete_older(cutoff, self.profile, self.region)

    def sfn_target(self):
        return max(self.target, int(time.time() * 1000) - 90 * DAY_MS)

    def needs_backfill(self):
        return self.covered_from > self.target or (
            self.sfn is not None and self.sfn.client is not None and self.sfn_covered_from > self.sfn_target())

    def request_history(self, hours):
        now = int(time.time() * 1000)
        target = int(now - hours * 3_600_000)
        if target < now - self.keep_ms:
            self.hist_expires = now + self.keep_ms     # keep this pulled range for keep_hours
        if target < self.target:
            self.target = target
        self.save()

    def client(self):
        session = boto3.Session(profile_name=self.profile, region_name=self.region)
        try:
            self.account = session.client("sts").get_caller_identity()["Account"]
        except Exception:
            pass
        if self.sfn:
            self.sfn.connect(session)
        if self.cfg["track_deploys"]:
            self.lam = session.client("lambda", config=BotoConfig(retries={"max_attempts": 5, "mode": "adaptive"}))
        return session.client(
            "logs", config=BotoConfig(retries={"max_attempts": 8, "mode": "adaptive"}))

    def refresh_groups(self, logs):
        prefixes = self.cfg["log_group_prefixes"] or [None]
        excl = self.cfg["exclude_log_group_substrings"]
        groups = {}
        pager = logs.get_paginator("describe_log_groups")
        for p in prefixes:
            kw = {"logGroupNamePrefix": p} if p else {}
            for page in pager.paginate(**kw):
                for g in page.get("logGroups", []):
                    name = g["logGroupName"]
                    if not any(s in name for s in excl):
                        groups[name] = {"created": g.get("creationTime", 0),
                                        "retention_days": g.get("retentionInDays")}
        names = sorted(groups)[: self.cfg["max_groups_per_region"]]
        self.groups = {n: groups[n] for n in names}
        if self.sfn:
            self.sfn.refresh()
        self.groups_refreshed = time.time()

    def refresh_functions(self):
        """Record Lambda deploys: a changed code fingerprint (CodeSha256) = a new deploy."""
        if not self.lam:
            return
        try:
            funcs = []
            for page in self.lam.get_paginator("list_functions").paginate():
                for f in page.get("Functions", []):
                    env = (f.get("Environment") or {}).get("Variables") or {}
                    lm = parse_aws_time(f["LastModified"])
                    funcs.append({
                        "function": f["FunctionName"],
                        "log_group": (f.get("LoggingConfig") or {}).get("LogGroup")
                        or "/aws/lambda/" + f["FunctionName"],
                        "last_modified": int(lm.timestamp() * 1000), "sha": f.get("CodeSha256", ""),
                        "label": version_label(f.get("Description", ""), env),
                        "runtime": f.get("Runtime", "") or f.get("PackageType", "")})
            for d in self.store.record_functions(self.profile, self.region, funcs):
                print(f"Deploy detected: {self.key} {d['function']} ({d['kind']}"
                      f"{', ' + d['label'] if d['label'] else ''}) at {iso(d['last_modified'])}")
            self.lambda_count, self.lambda_error = len(funcs), None
        except Exception as ex:
            self.lambda_error = str(ex).splitlines()[0][:200]
        self.deploys_checked = time.time()

    def fetch(self, logs, group, start, end, cap, pattern):
        out = []
        kw = dict(logGroupName=group, startTime=start,
                  PaginationConfig={"MaxItems": cap, "PageSize": min(cap, 10000)})
        if pattern:
            kw["filterPattern"] = pattern
        if end:
            kw["endTime"] = end
        for page in logs.get_paginator("filter_log_events").paginate(**kw):
            for e in page.get("events", []):
                out.append({
                    "id": f"{self.key}:{e['eventId']}", "ts": e["timestamp"],
                    "profile": self.profile, "account": self.account, "region": self.region,
                    "group": group, "stream": e.get("logStreamName", ""),
                    "message": e.get("message", "").rstrip(),
                })
        return out, len(out) >= cap

    def pull(self, logs, group, start, end, cap, live, want_all=True):
        """Everything if possible; if the group is too busy, make sure errors still come through."""
        n = 0
        if self.cfg["capture_all_logs"] and want_all:
            evs, hit = self.fetch(logs, group, start, end, cap, "")
            n += self.store.add_many(evs, live)
            if not hit:
                return n
            self.sampled += 1
        evs, _ = self.fetch(logs, group, start, end, cap, self.cfg["filter_pattern"])
        return n + self.store.add_many(evs, live)

    def poll(self, logs):
        start = self.cursor - 120_000          # 2-min overlap for late ingestion; deduped
        started = int(time.time() * 1000)
        new = 0
        for group in list(self.groups):
            try:
                new += self.pull(logs, group, start, None, self.cfg["live_max_events_per_group"], True)
            except logs.exceptions.ResourceNotFoundException:
                continue
            except Exception as ex:
                self.store.set_status(self.key, last_group_error=f"{group}: {ex}")
        if self.sfn and time.time() - self.sfn_last_poll >= self.cfg["sfn_poll_seconds"]:
            new += self.store.add_many(self.sfn.scan(self.sfn_cursor - 120_000, None, live=True), True)
            self.sfn_cursor, self.sfn_last_poll = started, time.time()
        self.cursor = started
        self.save()
        return new

    def backfill_step(self, logs, budget_s=20):
        deadline = time.time() + budget_s
        block = self.cfg["backfill_block_days"] * DAY_MS
        cap = self.cfg["backfill_max_events_per_group_block"]
        while self.covered_from > self.target and time.time() < deadline:
            end = self.covered_from
            start = max(self.target, end - block)
            now = time.time() * 1000
            for group, meta in list(self.groups.items()):
                if meta["created"] and meta["created"] > end + 14 * DAY_MS:
                    continue      # group didn't exist yet (AWS accepts events up to 14 days old)
                if meta["retention_days"] and end < now - meta["retention_days"] * DAY_MS:
                    continue      # already expired in CloudWatch
                try:
                    # only the last keep_hours get every line; older ranges get error-type lines only
                    # (Trace a record searches CloudWatch directly for anything older)
                    self.pull(logs, group, start, end, cap, False, want_all=end > now - self.keep_ms)
                except logs.exceptions.ResourceNotFoundException:
                    continue
                except Exception as ex:
                    self.store.set_status(self.key, last_group_error=f"{group}: {ex}")
            self.covered_from = start
            self.save()
            self.store.rollup(start, end, self.profile, self.region)
            self.report()
        if self.sfn and self.sfn.client and self.sfn_covered_from > self.sfn_target() and time.time() < deadline:
            # Failures are rare, so scan the whole requested range in one go (newest first);
            # successful runs are only inspected for the newest few hundred.
            target = self.sfn_target()
            self.store.add_many(self.sfn.scan(target, self.sfn_covered_from, live=False,
                                              max_scan=20000, succeeded_cap=200), False)
            self.sfn_covered_from = target
            self.save()
            self.report()

    def seed_step(self, logs, budget_s=15):
        """Errors-only pull of older days, folded into the hourly baseline (not kept as lines)."""
        deadline = time.time() + budget_s
        cap = self.cfg["backfill_max_events_per_group_block"]
        while self.seed_from > self.seed_target and time.time() < deadline:
            end = self.seed_from
            start = max(self.seed_target, end - DAY_MS)
            now = time.time() * 1000
            for group, meta in list(self.groups.items()):
                if meta["retention_days"] and end < now - meta["retention_days"] * DAY_MS:
                    continue
                try:
                    self.pull(logs, group, start, end, cap, False, want_all=False)
                except Exception:
                    continue
            self.store.rollup(start, end, self.profile, self.region)
            self.seed_from = start
            self.store.set_coverage("seed|" + self.key, self.seed_from, 0, self.seed_target)

    def report(self, **extra):
        self.store.set_status(
            self.key, covered_from=self.covered_from, target=self.target,
            backfilling=self.covered_from > self.target, sampled=self.sampled,
            groups=len(self.groups), account=self.account,
            state_machines=len(self.sfn.machines) if self.sfn else 0,
            lambdas=self.lambda_count, lambda_error=self.lambda_error,
            sfn_error=self.sfn.error if self.sfn else None,
            baseline_loading=self.seed_from > self.seed_target, **extra)

    def rewind_for_wake(self):
        """Woken after sleeping: catch up the last startup_hours live, backfill the rest of keep_hours
        in the background (like a fresh start) instead of pulling the whole sleep gap at once."""
        now = int(time.time() * 1000)
        keep_from = now - self.keep_ms
        fast_from = now - int(self.cfg["startup_hours"] * 3_600_000)
        if self.cursor < fast_from:
            self.cursor = self.covered_from = fast_from
            self.target = min(self.target, keep_from)
            self.save()

    def run(self):
        logs = None
        while True:
            if PREFS and PREFS.asleep(self.profile):
                if not self.sleeping:
                    self.sleeping = True
                    self.store.set_status(self.key, ok=True, error=None, asleep=True,
                                          profile=self.profile, region=self.region)
                time.sleep(5)
                continue
            if self.sleeping:
                self.sleeping = False
                self.rewind_for_wake()
                self.store.set_status(self.key, asleep=False)
            try:
                if logs is None:
                    logs = self.client()
                if time.time() - self.groups_refreshed > self.cfg["group_refresh_minutes"] * 60:
                    self.refresh_groups(logs)
                t0 = time.time()
                new = self.poll(logs)
                self.report(ok=True, error=None, last_poll=time.time(),
                            poll_secs=round(time.time() - t0, 1), new_last_poll=new)
                if self.lam and time.time() - self.deploys_checked > self.cfg["deploy_check_seconds"]:
                    self.refresh_functions()
                if time.time() - self.last_expire_check > 300:
                    self.expire()
                    self.last_expire_check = time.time()
                if self.needs_backfill():
                    self.backfill_step(logs)
                    time.sleep(1)
                    continue
                if self.seed_from > self.seed_target:
                    self.seed_step(logs)
                    self.report()
                    time.sleep(1)
                    continue
            except Exception as ex:
                # Typical: expired SSO session -> run `aws sso login --profile X`
                logs = None
                self.store.set_status(self.key, ok=False, profile=self.profile,
                                      region=self.region, error=str(ex).splitlines()[0][:300])
            time.sleep(self.cfg["poll_seconds"])


def build_workers(cfg, store):
    base = boto3.Session()
    profiles = cfg["profiles"] or base.available_profiles or ["default"]
    profiles = [p for p in profiles if p not in cfg["exclude_profiles"]]
    pairs = []
    for p in profiles:
        regions = cfg["regions"]
        if not regions:
            try:
                regions = [boto3.Session(profile_name=p).region_name or "us-east-1"]
            except Exception:
                regions = ["us-east-1"]
        pairs += [(p, r) for r in regions]
    if store is None:
        return pairs
    return [Worker(p, r, cfg, store) for p, r in pairs]


# --------------------------------------------------------------------------- web

TRACES = aws_ops.TraceJobs()
LLM = None
AIJOBS = None
TRIAGE = None
QUALITY = None
HEALTH = None
PLAN = None           # Claude plan usage (aws_claude_plan)
CONTEXT = None        # client mail + meeting archive (aws_context)
REPOS = None          # not-deployed tracker (aws_repos)
WAITING = None        # waiting-on tracker (aws_waiting)
REPORTS = None        # report runner (aws_reports)
REPOCHECK = None      # repo checks (aws_repocheck)
DRAFTS = None         # history-checked client drafts (aws_drafts)
DRAIN = None
PREFS = None
PICKER = None
CODE = None
TASKS = None
PERSONAL = None       # personal tasks (personal.db)
PRESEARCH = None      # their background researcher
INTAKE = None
BRIEF = None
PRCLOSE = None
UPDATES = None


def make_handler(store, workers, cfg):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, body, ctype, filename=None):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if filename:
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.end_headers()
            try:
                self.wfile.write(data)
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                pass                                # the browser / connector closed the request early

        def json(self, obj):
            self.send(200, json.dumps(obj), "application/json")

        def ai(self, path, q):
            if path == "/api/ai/status":
                st = LLM.check(force=bool(q.get("force")))
                rt = HEALTH.runtime(LLM) if HEALTH else {}
                gpu = next((x for x in rt.get("loaded") or [] if x.get("name", "").startswith(LLM.model.split(":")[0])), None)
                return self.json({**{k: v for k, v in st.items() if k != "models"}, "model": LLM.model,
                                  "queue": LLM.gate.state(), "last_call": LLM.last_call, "gpu": gpu,
                                  "cloud": LLM.cloud_status(),
                                  "backlog": getattr(TRIAGE, "backlog", None),
                                  "triaged": TRIAGE.done if TRIAGE else 0,
                                  "working_on": TRIAGE.running_now if TRIAGE else None,
                                  "last_error": TRIAGE.last_error if TRIAGE else None})
            if path == "/api/ai/savings":
                return self.json(aws_local.savings(store, int(q.get("days") or 7)))
            if path == "/api/ai/claude_usage":          # the connector reports what it returned to Claude
                aws_local.record_usage(store, "claude", q.get("tool") or "?", 0, int(q.get("chars") or 0))
                if HEALTH:
                    HEALTH.tool_call(q.get("tool") or "?", int(float(q.get("ms") or 0)), int(q.get("chars") or 0),
                                     q.get("err") or None)
                return self.json({"ok": True})
            if path == "/api/ai/triage_map":
                return self.json({f"{k[0]}|{k[1]}|{k[2]}": v for k, v in aws_local.get_triage(store).items()})
            if path == "/api/ai/job":
                return self.json(AIJOBS.get(q.get("id", "")) or {"error": "unknown job"})
            if path == "/api/ai/summarize":
                if not LLM.ready:
                    return self.json({"error": "Local model not available: " + LLM.state["detail"]})
                kind, question = q.get("kind", "lines"), q.get("question", "")
                if kind == "run":
                    r = aws_ops.get_run(store, q["profile"], q["region"], q["grp"], q["request_id"], EXTRA_RX) or {}
                    lines = [dict(l, group=q["grp"]) for l in r.get("lines_list", [])]
                elif kind == "trace":
                    j = TRACES.get(q.get("id", "")) or {"hits": []}
                    lines = sorted(j["hits"], key=lambda h: h["ts"])
                    question = question or f"Follow record {j.get('term')} through the systems: what happened to it, in order?"
                else:
                    f = {k: q.get(k) for k in ("profile", "level", "grp", "grp_prefix", "q", "hours", "etype", "sig",
                                               "since_ms", "until_ms") if q.get(k)}
                    f.setdefault("hours", "24")
                    evs, total = store.list_events(f, int(q.get("limit") or 400))
                    lines = sorted(evs, key=lambda e: e["ts"])
                    question = question or ""
                    if total > len(evs):
                        question = (question + f" (Note: showing the newest {len(evs)} of {total} matching lines.)").strip()
                if not lines:
                    return self.json({"error": "No lines matched."})
                jid = AIJOBS.start(question, aws_local.lines_text(lines, LLM.max_input_for(kind) - 2000), kind)
                return self.json({"id": jid, "lines": len(lines), "model": LLM.model_for(kind),
                                  "cloud": LLM.route(kind) == "cloud",
                                  "event_ids": [l.get("id") for l in reversed(lines)          # newest first
                                                if l.get("level") in ("error", "suspect")][:8]})
            if path == "/api/ai/models":
                return self.json(PICKER.status())
            if path == "/api/ai/model":
                r = PICKER.switch(q.get("name", ""), q.get("num_ctx") or None)
                _clients_cache["at"] = 0
                return self.json(r)
            if path == "/api/ai/pull":
                return self.json(PICKER.pull(q.get("name", "")))
            if path == "/api/ai/triage_now":
                if not LLM.ready:
                    return self.json({"error": "Local model not available: " + LLM.state["detail"]})
                rows = store.annotate(store.summary({"hours": 24, "profile": q.get("profile"), "level": "error,suspect",
                                                     "etype": q["etype"], "sig": q.get("sig", "")}), q.get("profile"))
                if not rows:
                    return self.json({"error": "pattern not found in the last 24h"})
                prof = q.get("profile") or next(iter(rows[0]["profiles"]))
                threading.Thread(target=TRIAGE.triage_one, args=(prof, rows[0]), daemon=True).start()
                return self.json({"ok": True, "message": "Triage started; it shows up in a minute or two."})
            self.send(404, "not found", "text/plain")

        def ops(self, path, q):
            now = int(time.time() * 1000)
            prof = q.get("profile") or None
            if path == "/api/ops/clients":
                return self.json(clients_overview(store, workers, cfg, 0 if q.get("fresh") else 60))
            if path == "/api/ops/groups":
                rows = aws_ops.lambda_groups(store, prof, now - float(q.get("hours") or 24) * 3_600_000)
                return self.json([{"profile": p, "region": r, "group": g, "function": aws_ops.function_from_group(g)}
                                  for p, r, g in sorted(rows)])
            if path == "/api/ops/runs":
                hrs = float(q.get("hours") or 24)
                return self.json(aws_ops.build_runs(store, q["profile"], q["region"], q["grp"], now - int(hrs * 3_600_000),
                                                    now, EXTRA_RX))
            if path == "/api/ops/run":
                return self.json(aws_ops.get_run(store, q["profile"], q["region"], q["grp"], q["request_id"], EXTRA_RX) or {})
            if path == "/api/ops/nothing":
                return self.json([d for w, snap, _ in infra_views(store, workers, prof)
                                  for d in aws_ops.did_nothing(store, snap, w.profile, w.region, now, EXTRA_RX)])
            if path == "/api/ops/trace/start":
                ws = [w for w in workers if not prof or w.profile == prof]
                jid = TRACES.start(store, ws, q["term"].strip(), float(q.get("days") or 7), q.get("sfn", "1") != "0",
                                   classify_level)
                return self.json({"id": jid})
            if path == "/api/ops/trace":
                j = TRACES.get(q.get("id", ""))
                if not j:
                    return self.json({"error": "unknown trace id"})
                j["timeline"] = aws_ops.trace_timeline(j)
                return self.json(j)
            if path in ("/api/ops/code", "/api/ops/code_index"):
                names = set()
                for w in workers:
                    names |= {f["name"] for f in (store.get_infra(w.key) or {}).get("functions", [])}
                names |= {aws_ops.function_from_group(g) for _, _, g in aws_ops.lambda_groups(store, since=now - DAY_MS)}
                CODE.build(sorted(n for n in names if n))
                if path == "/api/ops/code_index":
                    return self.json({"root": CODE.root, "functions": CODE.map,
                                      "unmapped": sorted(n for n in names if n and n not in CODE.map)})
                ev, _ = store.context(q.get("id", ""), 0, 0, 1)
                if not ev:
                    return self.json({"error": "event not loaded"})
                fn = aws_ops.function_from_group(ev["group"])
                return self.json({"function": fn, "mapped": CODE.map.get(fn), "frames": CODE.locate(fn, ev["message"]),
                                  "message": ev["message"]})
            if path == "/api/ops/notes":
                return self.json(aws_ops.all_notes(store))
            if path == "/api/ops/note":
                aws_ops.set_note(store, q["etype"], q.get("sig", ""), q.get("profile", ""), q.get("note", ""),
                                 q.get("ignore_below") or None)
                _clients_cache["at"] = 0
                return self.json({"ok": True})
            if path in ("/api/ops/report", "/report"):
                if not prof:
                    return self.json({"error": "profile is required"})
                r = aws_ops.client_report(store, workers, prof, float(q.get("days") or 7), ops_helpers(store, workers, cfg))
                if path == "/report":
                    return self.send(200, aws_ops.report_html(r), "text/html; charset=utf-8")
                return self.json({"report": r, "markdown": aws_ops.report_markdown(r)})
            self.send(404, "not found", "text/plain")

        def infra(self, path, q):
            now = int(time.time() * 1000)
            prof = q.get("profile") or None
            views = infra_views(store, workers, prof)
            if path == "/api/infra/status":
                return self.json([{"profile": w.profile, "region": w.region, "scanned_at": snap.get("at"),
                                   "scanning": bool(w.infra and w.infra.scanning), "errors": snap.get("errors", {}),
                                   "counts": {k: len(snap.get(k) or []) for k in
                                              ("functions", "layers", "secrets", "schedules", "apis", "alarms")}}
                                  for w, snap, _ in views])
            if path == "/api/infra/rescan":
                for w, _, _ in views:
                    if w.infra:
                        w.infra.wake.set()
                return self.json({"ok": True})
            if path == "/api/infra/schedules":
                return self.json([r for w, snap, st in views
                                  for r in tag(aws_infra.schedule_health(snap, st, now, w.covered_from), w)])
            if path == "/api/infra/functions":
                rows = [r for w, snap, st in views for r in tag(aws_infra.function_health(snap, st, now), w)]
                if q.get("function"):
                    rows = [r for r in rows if r["name"] == q["function"]]
                return self.json(rows)
            if path == "/api/infra/layers":
                return self.json([r for w, snap, _ in views for r in tag(aws_infra.layers_report(snap, store), w)])
            if path == "/api/infra/secrets":
                out = []
                for w, snap, _ in views:
                    auth = [p for p in partner_health(store, {"hours": 48, "profile": w.profile}, cfg["partner_services"],
                                                      cfg.get("partner_function_hints"))
                            if p["problem"] in ("auth", "permission")]
                    out += tag(aws_infra.secrets_report(snap, now, auth), w)
                return self.json(out)
            if path == "/api/infra/apis":
                return self.json({"apis": [r for w, snap, _ in views for r in tag(aws_infra.api_report(snap), w)],
                                  "alarms": [dict(a, profile=w.profile, region=w.region) for w, snap, _ in views
                                             for a in snap.get("alarms", [])]})
            if path == "/api/infra/cost":
                out = []
                for w, snap, st in views:
                    fh = aws_infra.function_health(snap, st, now)
                    out.append({"profile": w.profile, "region": w.region,
                                "cost_24h": round(sum(f["cost_24h"] for f in fh), 4),
                                "cost_30d": round(sum(f["cost_30d"] for f in fh), 2),
                                "top": sorted(({"name": f["name"], "cost_30d": f["cost_30d"], "invocations_24h": f["invocations_24h"],
                                                "memory": f["memory"], "avg_ms": f["avg_ms"]} for f in fh),
                                              key=lambda x: -x["cost_30d"])[:10]})
                out.sort(key=lambda r: -r["cost_30d"])
                return self.json(out)
            if path == "/api/digest":
                dg = build_digest(store, workers, cfg, prof)
                return self.json({"digest": dg, "text": digest_text(dg)})
            self.send(404, "not found", "text/plain")

        def context_get(self, path, q):
            if not CONTEXT:
                return self.json({"error": "context archive not loaded"})
            c = CONTEXT
            if path == "/api/context/status":
                return self.json(c.status())
            if path == "/api/context/unsorted":
                return self.json({"items": c.unsorted(int(q.get("limit") or 50)), "clients": c.clients()})
            if path == "/api/context/move":
                return self.json(c.move(q.get("id", ""), q.get("client", ""), q.get("learn", "1") != "0"))
            if path == "/api/context/purge":
                return self.json(c.purge(q.get("client", ""), q.get("confirm", "")))
            if path == "/api/context/file":
                return self.json(c.read_file(q.get("client", ""), q.get("name", ""), int(q.get("max_chars") or 20000)))
            if path == "/api/context/run":
                if c.busy:
                    return self.json({"error": "already running: " + c.progress})
                hours = float(q["hours"]) if q.get("hours") else None
                threading.Thread(target=c.run_now, args=(hours,), daemon=True).start()
                return self.json({"started": True})
            if path == "/api/context/status_rebuild":
                client = q.get("client", "")
                if client not in c.clients():
                    return self.json({"error": f"unknown client {client!r}"})
                threading.Thread(target=c.rebuild_status, args=(client,), daemon=True).start()
                return self.json({"started": True})
            if path == "/api/context/ask":
                client, question = q.get("client", ""), q.get("question", "").strip()
                if client not in c.clients():
                    return self.json({"error": f"unknown client {client!r}; known: {', '.join(c.clients())}"})
                if q.get("refresh") and not c.busy:
                    c.run_now()
                docs, meta = c.ask_docs(client, question)
                if not docs:
                    return self.json({"error": f"nothing archived for {client} yet", **meta})
                if not LLM.ready:
                    return self.json({"error": "model not available", **meta})
                instr = (f"Client: {client}. Answer from these archived client emails and meetings (archive as of "
                         f"{meta['as_of']}). Cite the file name after every fact and give dates. If the answer is not "
                         f"in them, say so plainly. Short.\n\n{question or 'Current status, open asks and next steps.'}")
                return self.json({"id": AIJOBS.start_docs(instr, docs, "read"), **meta})
            return self.send(404, "not found", "text/plain")

        def tasks_get(self, path, q):
            if not TASKS:
                return self.json({"error": "tasks.db is not open"})
            try:
                if path == "/api/tasks":
                    items = TASKS.list(q.get("status", ""), q.get("client", ""), q.get("q", ""),
                                       float(q.get("done_days") or 7), int(q.get("limit") or 500))
                    return self.json({"items": items, "open_total": sum(c["open"] for c in TASKS.counts().values())})
                if path == "/api/tasks/counts":
                    return self.json(TASKS.counts())
                if path == "/api/tasks/ready":               # carries a PR or a draft = waiting on you
                    return self.json({"items": TASKS.ready(q.get("client", "")),
                                      "pr_close": PRCLOSE.last if PRCLOSE else None})
                if path == "/api/tasks/prclose/run":
                    return self.json(PRCLOSE.scan() if PRCLOSE else {"error": "PR close not loaded"})
                if path == "/api/tasks/clients":
                    return self.json(TASKS.clients())
                if path == "/api/tasks/get":
                    return self.json(TASKS.get(q.get("id") or 0) or {"error": "not found"})
                if path == "/api/tasks/delete":
                    return self.json({"deleted": TASKS.delete(q.get("id") or 0)})
                if path == "/api/tasks/updates/run":         # weekly client update drafts, now
                    if not UPDATES or UPDATES.busy:
                        return self.json({"started": False})
                    threading.Thread(target=UPDATES.make, daemon=True).start()
                    return self.json({"started": True})
                if path == "/api/tasks/intake":
                    return self.json(INTAKE.status() if INTAKE else {"error": "intake not loaded"})
                if path == "/api/tasks/intake/run":          # in the background; poll /api/tasks/intake
                    if not INTAKE:
                        return self.json({"error": "intake not loaded"})
                    if INTAKE.busy:
                        return self.json({"started": False, "error": "already running"})
                    day = aws_intake.dt.date.fromisoformat(q["day"]) if q.get("day") else None
                    threading.Thread(target=INTAKE.run_day, args=(day,), daemon=True).start()
                    return self.json({"started": True})
            except (ValueError, TypeError) as ex:
                return self.json({"error": str(ex)})
            return self.send(404, "not found", "text/plain")

        def tasks_post(self, path, body):
            if not TASKS:
                return self.json({"error": "tasks.db is not open"})
            try:
                if path == "/api/tasks/add":
                    items = body.get("items") if isinstance(body.get("items"), list) else [body]
                    return self.json(TASKS.add(items))
                if path == "/api/tasks/update":
                    return self.json(TASKS.update(body.get("id"), {k: v for k, v in body.items() if k != "id"}))
            except (ValueError, TypeError) as ex:
                return self.json({"error": str(ex)})
            return self.send(404, "not found", "text/plain")

        def personal_get(self, path, q):
            if not PERSONAL:
                return self.json({"error": "personal.db is not open"})
            try:
                if path == "/api/personal":
                    return self.json({"items": PERSONAL.list(q.get("status", ""), q.get("q", ""),
                                                             float(q.get("done_days") or 7), int(q.get("limit") or 500)),
                                      "counts": PERSONAL.counts(),
                                      "researcher": PRESEARCH.status() if PRESEARCH else {}})
                if path == "/api/personal/counts":
                    return self.json(PERSONAL.counts())
                if path == "/api/personal/get":
                    return self.json(PERSONAL.get(q.get("id") or 0) or {"error": "not found"})
                if path == "/api/personal/delete":
                    return self.json({"deleted": PERSONAL.delete(q.get("id") or 0)})
                if path == "/api/personal/research":       # research this task again now
                    r = PERSONAL.update(q.get("id") or 0, {"research": True})
                    if PRESEARCH:
                        PRESEARCH.wake.set()
                    return self.json(r)
            except (ValueError, TypeError) as ex:
                return self.json({"error": str(ex)})
            return self.send(404, "not found", "text/plain")

        def personal_post(self, path, body):
            if not PERSONAL:
                return self.json({"error": "personal.db is not open"})
            try:
                if path == "/api/personal/add":
                    items = body.get("items") if isinstance(body.get("items"), list) else [body]
                    r = PERSONAL.add(items)
                elif path == "/api/personal/update":
                    r = PERSONAL.update(body.get("id"), {k: v for k, v in body.items() if k != "id"})
                else:
                    return self.send(404, "not found", "text/plain")
                if PRESEARCH:
                    PRESEARCH.wake.set()
                return self.json(r)
            except (ValueError, TypeError) as ex:
                return self.json({"error": str(ex)})

        def do_POST(self):
            u = urlparse(self.path)
            if u.path not in ("/api/ai/read", "/api/ai/prompt", "/api/ai/filemap", "/api/ai/filemap_known",
                              "/api/ai/research", "/api/ai/review", "/api/tasks/add", "/api/tasks/update",
                              "/api/personal/add", "/api/personal/update", "/api/claude_plan/push",
                              "/api/drafts/create", "/api/drafts/check", "/api/drafts/update"):
                return self.send(404, "not found", "text/plain")
            n = int(self.headers.get("Content-Length") or 0)
            if n > 12_000_000:
                return self.send(413, "too large", "text/plain")
            try:
                body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            except ValueError:
                return self.send(400, "bad json", "text/plain")
            if u.path.startswith("/api/drafts/"):
                if not DRAFTS or not isinstance(body, dict):
                    return self.json({"error": "drafts not loaded"})
                if u.path == "/api/drafts/create":
                    if not body.get("client") or not (body.get("intent") or body.get("text")):
                        return self.json({"error": "client and intent (or text) are required"})
                    return self.json({"id": DRAFTS.create(str(body["client"]), str(body.get("channel") or "email"),
                                                          str(body.get("intent") or ""), str(body.get("to") or ""),
                                                          str(body.get("cc") or ""), str(body.get("subject") or ""),
                                                          str(body.get("thread_id") or ""), str(body.get("text") or ""),
                                                          str(body.get("source") or "manual"))})
                if u.path == "/api/drafts/check":
                    return self.json({"id": DRAFTS.start_check(str(body.get("client") or ""), str(body.get("text") or ""))})
                return self.json(DRAFTS.update(int(body.get("id") or 0), body.get("status"), body.get("body")))
            if u.path == "/api/claude_plan/push":
                if not PLAN or not isinstance(body, dict):
                    return self.json({"error": "claude plan not loaded"})
                return self.json({"ok": True, "added": PLAN.add_rows(body.get("rows") or [], str(body.get("host") or "?")[:60])})
            if u.path.startswith("/api/tasks/"):
                return self.tasks_post(u.path, body if isinstance(body, dict) else {"items": body})
            if u.path.startswith("/api/personal/"):
                return self.personal_post(u.path, body if isinstance(body, dict) else {"items": body})
            if u.path == "/api/ai/filemap_known":
                return self.json(AIJOBS.filemap_known(body.get("files") or []))
            if not LLM.ready:
                return self.json({"error": "Local model not available: " + LLM.state["detail"]})
            if u.path == "/api/ai/research":
                q = str(body.get("question") or "").strip()
                if not q:
                    return self.json({"error": "No question."})
                return self.json({"id": aws_research.start(AIJOBS, LLM, aws_research.api_key(cfg), q,
                                                           str(body.get("depth") or "normal"))})
            if u.path == "/api/ai/review":
                diff = str(body.get("diff") or "")
                if not diff.strip() or not QUALITY:
                    return self.json({"error": "No diff." if QUALITY else "quality checks not loaded"})
                return self.json({"id": QUALITY.start_review(diff, str(body.get("intent") or ""),
                                                             str(body.get("repo") or ""), str(body.get("files") or ""))})
            if u.path == "/api/ai/prompt":
                tpl = str(body.get("template") or "")
                if tpl not in aws_local.TEMPLATES:
                    return self.json({"error": f"unknown template {tpl}"})
                text = str(body.get("text") or "")
                if tpl == "ask":                     # the model needs the time to judge "since the deploy"
                    text = f"Now: {time.strftime('%Y-%m-%d %H:%M')} (tower local time)\n\n" + text
                return self.json({"id": AIJOBS.start_prompt(tpl, text, str(body.get("question") or ""))})
            if u.path == "/api/ai/filemap":
                files = [f for f in (body.get("files") or []) if isinstance(f, dict)]
                return self.json({"id": AIJOBS.start_filemap(files), "files": len(files)})
            docs = [{"name": str(d.get("name") or "text")[:300], "text": str(d.get("text") or "")}
                    for d in (body.get("docs") or []) if isinstance(d, dict)]
            if not docs:
                return self.json({"error": "Nothing to read."})
            jid = AIJOBS.start_docs(str(body.get("question") or ""), docs, str(body.get("kind") or "read")[:20])
            return self.json({"id": jid, "parts": (AIJOBS.get(jid) or {}).get("parts", 1),
                              "chars": sum(len(d["text"]) for d in docs)})

        def do_GET(self):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query, keep_blank_values=True).items()}
            stamp = time.strftime("%Y%m%d-%H%M")
            if PREFS:
                if u.path == "/api/prefs":
                    return self.json({"profiles": PREFS.listing({w.profile for w in workers}),
                                      "wake_hours": PREFS.wake_hours, "priorities": list(aws_prefs.PRIORITIES)})
                if u.path == "/api/prefs/set":
                    try:
                        PREFS.set_priority(q["profile"], q.get("priority", "normal"))
                    except (KeyError, ValueError) as ex:
                        return self.json({"error": str(ex)})
                    _clients_cache["at"] = 0
                    if HEALTH:
                        HEALTH.event("info", "settings", "priority", f"{q['profile']} -> {q.get('priority')}")
                    return self.json({"ok": True})
                if u.path == "/api/prefs/wake":
                    was = PREFS.wake(q.get("profile", ""), q.get("hours") or None)
                    _clients_cache["at"] = 0
                    return self.json({"was_asleep": was, "priority": PREFS.priority(q.get("profile", "")),
                                      "wake_hours": PREFS.wake_hours})
                if q.get("profile") and PREFS.asleep(q["profile"]):
                    PREFS.wake(q["profile"])           # opening an on-demand project wakes it
                    _clients_cache["at"] = 0
                elif not q.get("profile") and u.path in ("/api/summary", "/api/events", "/api/volume", "/api/partners"):
                    asleep = PREFS.asleep_profiles()
                    if asleep:
                        q["not_profiles"] = ",".join(asleep)
            if u.path == "/":
                return self.send(200, PAGE, "text/html; charset=utf-8")
            if u.path == "/api/tasks" or u.path.startswith("/api/tasks/"):
                return self.tasks_get(u.path, q)
            if u.path == "/api/personal" or u.path.startswith("/api/personal/"):
                return self.personal_get(u.path, q)
            if u.path == "/api/events":
                evs, total = store.list_events(q, int(q.get("limit") or 500))
                return self.json({"events": evs, "total": total})
            if u.path == "/api/new":
                return self.json(store.new_since(int(q.get("since") or 0),
                                                 [l for l in q.get("notify", "error").split(",") if l]))
            if u.path == "/api/status":
                return self.json(store.get_status())
            if u.path == "/api/ai/brief":
                if not BRIEF:
                    return self.json({"error": "brief not loaded"})
                if q.get("refresh") and not BRIEF.busy:
                    threading.Thread(target=BRIEF.make, daemon=True).start()
                    return self.json({"started": True, **BRIEF.latest(), "busy": True})
                return self.json(BRIEF.latest())
            if u.path.startswith("/api/context/"):
                return self.context_get(u.path, q)
            if u.path.startswith("/api/waiting"):
                return self.json(WAITING.api(u.path, q) if WAITING else {"error": "waiting tracker not loaded"})
            if u.path.startswith("/api/reports"):
                return self.json(REPORTS.api(u.path, q) if REPORTS else {"error": "report runner not loaded"})
            if u.path.startswith("/api/repocheck"):
                return self.json(REPOCHECK.api(u.path, q) if REPOCHECK else {"error": "repo checks not loaded"})
            if u.path.startswith("/api/repos/"):
                if not REPOS:
                    return self.json({"error": "repo tracker not loaded"})
                return self.json(REPOS.api(u.path, q))
            if u.path.startswith("/api/drafts"):
                if not DRAFTS:
                    return self.json({"error": "drafts not loaded"})
                if u.path == "/api/drafts":
                    return self.json({"items": DRAFTS.list(q.get("status", ""), q.get("client", ""), int(q.get("limit") or 50)),
                                      "counts": DRAFTS.counts(), "gmail": DRAFTS.gmail_can_draft(),
                                      "clients": CONTEXT.clients() if CONTEXT else []})
                if u.path == "/api/drafts/get":
                    return self.json(DRAFTS._row(int(q.get("id") or 0)) or {"error": "no such draft"})
                if u.path == "/api/drafts/job":
                    return self.json(DRAFTS.jobs.get(q.get("id", "")) or {"error": "unknown job"})
                if u.path == "/api/drafts/voice":
                    if q.get("rebuild"):
                        threading.Thread(target=DRAFTS.build_voice, daemon=True).start()
                        return self.json({"started": True})
                    return self.json({"text": DRAFTS.voice_text() if os.path.exists(DRAFTS.voice_path()) else "",
                                      "error": CONTEXT.meta("voice_error") or ""})
                if u.path == "/api/drafts/set":
                    return self.json(DRAFTS.update(int(q.get("id") or 0), q.get("status")))
                return self.send(404, "not found", "text/plain")
            if u.path == "/api/claude_plan/mark":
                if not PLAN:
                    return self.json({"error": "claude plan not loaded"})
                try:
                    r = PLAN.mark(q.get("pct"), q.get("reset_weekday"), q.get("reset_hour"))
                except ValueError as ex:
                    return self.json({"error": str(ex)})
                HEALTH._snap = None
                return self.json(r)
            if u.path == "/api/health/compact":      # dashboard_status: ~15 lines instead of the full health text
                snap = HEALTH.snapshot(LLM, TRIAGE, DRAIN, cfg["keep_hours"])
                try:
                    with open(os.path.join(HERE, "last_deploy.json"), encoding="utf-8") as f:
                        ld = json.load(f)
                    import subprocess
                    head = subprocess.run(["git", "log", "-1", "--format=%h %cd", "--date=format:%m-%d %H:%M"],
                                          cwd=HERE, capture_output=True, text=True, timeout=10).stdout.strip()
                    dep = f"{head} (deployed {ld.get('at', '?')})"
                except Exception as ex:
                    dep = f"unknown ({type(ex).__name__})"
                extras = []
                if QUALITY:
                    try:
                        extras.append(QUALITY.eval_text(1).splitlines()[0])
                        vr = QUALITY.verdicts(24)
                        bad = [f"{r['profile']} {r['function']} {r['verdict']}" for r in vr if r["verdict"] in ("worse", "new errors")]
                        extras.append(f"DEPLOY VERDICTS 24h: {len(vr)}" + (f", need a look: {'; '.join(bad[:4])}" if bad else ", none bad"))
                    except Exception as ex:
                        extras.append(f"QUALITY: {type(ex).__name__}")
                for nm, mod in (("WAITING", WAITING), ("REPO CHECKS", REPOCHECK), ("REPORTS", REPORTS)):
                    try:
                        extras.append(f"{nm}: {(mod.short() if mod else '') or 'nothing flagged'}"[:240])
                    except Exception as ex:
                        extras.append(f"{nm}: {type(ex).__name__}")
                return self.send(200, aws_health.compact_report(snap, dep, extras), "text/plain; charset=utf-8")
            if u.path in ("/api/health", "/api/health/text"):
                snap = HEALTH.snapshot(LLM, TRIAGE, DRAIN, cfg["keep_hours"], force=bool(q.get("force")))
                if u.path.endswith("/text"):
                    txt = aws_health.text_report(snap)
                    for nm, mod in (("REPO CHECKS", REPOCHECK), ("REPORTS", REPORTS), ("WAITING", WAITING)):
                        try:
                            line = mod.short() if mod else ""
                            txt += f"\n{nm}: {line or 'nothing flagged'}" + (f" (last error: {mod.last_error})" if mod and mod.last_error else "")
                        except Exception as ex:
                            txt += f"\n{nm}: couldn't compute ({type(ex).__name__})"
                    if QUALITY:
                        try:
                            txt += "\n" + QUALITY.text()
                        except Exception as ex:
                            txt += f"\nQUALITY: couldn't compute ({type(ex).__name__}: {ex})"
                    return self.send(200, txt, "text/plain; charset=utf-8")
                return self.json(snap)
            if u.path == "/api/summary":
                return self.json(store.annotate(store.summary(q), q.get("profile")))
            if u.path.startswith("/api/infra/") or u.path.startswith("/api/digest"):
                return self.infra(u.path, q)
            if u.path.startswith("/api/quality/"):
                if not QUALITY:
                    return self.json({"error": "quality checks not loaded"})
                return self.json(QUALITY.api(u.path, q))
            if u.path.startswith("/api/ai/"):
                return self.ai(u.path, q)
            if u.path.startswith(("/api/ops/", "/report")):
                return self.ops(u.path, q)
            if u.path == "/api/mute":
                store.set_mute(q["etype"], q.get("sig", ""), q.get("profile", ""),
                               "fixed" if q.get("status") == "fixed" else "muted", q.get("note", ""))
                return self.json({"ok": True})
            if u.path == "/api/unmute":
                return self.json({"removed": store.unmute(q["etype"], q.get("sig", ""), q.get("profile", ""))})
            if u.path == "/api/mutes":
                return self.json(store.list_mutes())
            if u.path == "/api/partners":
                return self.json(partner_health(store, q, cfg["partner_services"], cfg.get("partner_function_hints")))
            if u.path == "/api/sfn_input":
                arn, prof, region = q.get("execution_arn"), q.get("profile"), q.get("region")
                if q.get("id"):
                    ev, _ = store.context(q["id"], 0, 0, 1)
                    if not ev or not ev["group"].startswith("stepfunctions:"):
                        return self.json({"error": "That isn't a Step Functions execution entry."})
                    arn, prof, region = ev["stream"], ev["profile"], ev["region"]
                w = next((w for w in workers if w.profile == prof and (not region or w.region == region)
                          and w.sfn and w.sfn.client), None)
                if not (arn and w):
                    return self.json({"error": "Need an execution_arn and the profile it belongs to."})
                try:
                    return self.json(sfn_run_input(w.sfn.client, arn))
                except Exception as ex:
                    return self.json({"error": str(ex).splitlines()[0][:300]})
            if u.path == "/api/context":
                ev, lines = store.context(q.get("id", ""), int(float(q.get("before") or 2) * 60000),
                                          int(float(q.get("after") or 1) * 60000))
                return self.json({"event": ev, "lines": lines})
            if u.path == "/api/deploys":
                since = int((time.time() - float(q.get("hours") or 168) * 3600) * 1000)
                win = float(q.get("window_hours") or 24)
                out = []
                for d in store.list_deploys(q.get("profile"), since, q.get("function")):
                    imp = deploy_impact(store, d, win)
                    imp.pop("patterns")
                    w = next((w for w in workers if w.profile == d["profile"] and w.region == d["region"]), None)
                    imp["before_loaded"] = bool(w and w.covered_from <= d["deployed_at"] - win * 3_600_000)
                    if not imp["before_loaded"]:
                        hourly = deploy_impact_hourly(store, d, win)
                        if hourly:
                            imp = {**imp, **hourly, "before_loaded": True}
                    out.append(imp)
                return self.json(out)
            if u.path == "/api/deploy_impact":
                rows = store.list_deploys(q.get("profile"), 0, q.get("function"))
                if q.get("deployed_at"):
                    v = str(q["deployed_at"]).strip()   # epoch ms, or "YYYY-MM-DD HH:MM[:SS]" (tower local time)
                    try:
                        cut = int(float(v)) if re.fullmatch(r"\d+(\.\d+)?", v) else int(time.mktime(time.strptime(
                            v[:19], "%Y-%m-%d %H:%M:%S" if len(v) >= 19 else "%Y-%m-%d %H:%M")) * 1000)
                    except ValueError:
                        return self.json({"error": f"deployed_at must be epoch ms or 'YYYY-MM-DD HH:MM:SS', got {v!r}"})
                    rows = [r for r in rows if r["deployed_at"] <= cut + 60_000] or rows
                if not rows:
                    return self.json({"error": "No deploys recorded for that function (yet)."})
                if len({(r["profile"], r["region"]) for r in rows}) > 1 and not q.get("profile"):
                    return self.json({"matches": sorted({r["profile"] for r in rows})})
                d, win = rows[0], float(q.get("window_hours") or 24)
                w = next((w for w in workers if w.profile == d["profile"] and w.region == d["region"]), None)
                need = d["deployed_at"] - win * 3_600_000
                loading = bool(w and w.covered_from > need)
                if loading:
                    w.request_history((time.time() * 1000 - need) / 3_600_000 + 0.1)
                imp = deploy_impact(store, d, win)
                imp["history_loading"] = loading
                imp["previous"] = [r for r in rows[1:6]]
                return self.json(imp)
            if u.path == "/api/volume":
                return self.json(store.volume(q))
            if u.path == "/api/backfill":
                hours = float(q.get("hours") or 0)
                for w in workers:
                    w.request_history(hours)
                return self.json({"ok": True})
            if u.path == "/export/events.csv":
                return self.send(200, events_csv(store.all_events(q)), "text/csv; charset=utf-8",
                                 f"aws-logs-{stamp}.csv")
            if u.path == "/export/summary.csv":
                return self.send(200, summary_csv(store.summary(q)), "text/csv; charset=utf-8",
                                 f"aws-log-patterns-{stamp}.csv")
            if u.path == "/export/volume.csv":
                return self.send(200, volume_csv(store.volume(q)), "text/csv; charset=utf-8",
                                 f"aws-log-volume-{stamp}.csv")
            if u.path == "/export/events.json":
                return self.send(200, json.dumps(store.all_events(q), indent=1),
                                 "application/json", f"aws-logs-{stamp}.json")
            self.send(404, "not found", "text/plain")

    return H


PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><title>AWS Error Feed</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#0f1115;--panel:#171a21;--line:#262b36;--fg:#e6e8ee;--mute:#8a91a3;--acc:#4dabf7;
--err:#ff6b6b;--tb:#ffa94d;--to:#b197fc;--crit:#ff3b6b;--ok:#51cf66;--sus:#fcc419;--warn:#ffd8a8;--info:#5c677d;--plat:#3b4252;--mark:rgba(252,196,25,.35)}
@media (prefers-color-scheme:light){:root{--bg:#f6f7f9;--panel:#fff;--line:#e3e6ec;--fg:#1b1f29;--mute:#667085;--acc:#1c7ed6;--sus:#f08c00;--warn:#e8590c;--info:#adb5bd;--plat:#dee2e6;--mark:rgba(250,176,5,.35)}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 system-ui,sans-serif}
header{position:sticky;top:0;z-index:2;background:var(--panel);border-bottom:1px solid var(--line);padding:10px 16px}
h1{font-size:16px;margin:0 8px 0 0;display:inline}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}.row+.row{margin-top:8px}
input,select,button,textarea{font:inherit;background:var(--bg);color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:5px 9px}
button{cursor:pointer}label{font-size:13px;color:var(--mute);display:flex;gap:4px;align-items:center}
.tabs{display:flex;gap:4px;flex-wrap:wrap}.tabs button.on{border-color:var(--acc);color:var(--acc)}
.tabs .n{font-size:11px;opacity:.75;margin-left:4px}
#status{margin-top:8px;display:flex;gap:6px;flex-wrap:wrap}
.chip{font-size:12px;padding:2px 8px;border-radius:99px;border:1px solid var(--line);color:var(--mute)}
.chip.bad{border-color:var(--err);color:var(--err)}.chip.good b{color:var(--ok)}
.chip.filter{border-color:var(--acc);color:var(--acc);cursor:pointer}
#hist{display:none;margin-top:8px;font-size:12px;color:var(--mute)}
#hist .track{display:inline-block;width:160px;height:6px;border-radius:3px;background:var(--line);vertical-align:middle;margin:0 8px;overflow:hidden}
#hist .fill{height:100%;background:var(--acc);width:0}
main{padding:12px 16px;max-width:1300px;margin:0 auto}
.help{color:var(--mute);font-size:13px;margin:0 0 10px}
.ev{background:var(--panel);border:1px solid var(--line);border-left:4px solid var(--err);border-radius:8px;margin-bottom:6px;padding:7px 12px}
.ev.traceback{border-left-color:var(--tb)}.ev.timeout{border-left-color:var(--to)}.ev.critical{border-left-color:var(--crit)}
.ev.suspect{border-left-color:var(--sus)}.ev.warning{border-left-color:var(--warn)}.ev.info{border-left-color:var(--info)}.ev.platform{border-left-color:var(--plat);opacity:.8}
.ev.new{animation:flash 2s}@keyframes flash{from{background:rgba(255,107,107,.18)}}
.meta{display:flex;gap:10px;flex-wrap:wrap;font-size:12px;color:var(--mute)}
.meta b{color:var(--fg)}.meta a{color:inherit}
.etype{font-weight:600;color:var(--fg)}.lvl{text-transform:uppercase;font-size:11px;letter-spacing:.04em}
.why{color:var(--sus)}
.first{margin-top:3px;font-family:ui-monospace,Menlo,monospace;font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;cursor:pointer}
mark{background:var(--mark);color:inherit;border-radius:2px}
pre{display:none;margin:6px 0 0;white-space:pre-wrap;word-break:break-word;font-size:12px;max-height:500px;overflow:auto;background:var(--bg);padding:8px;border-radius:6px}
.ev.open pre{display:block}.ev.open .first{white-space:normal}
.empty{color:var(--mute);text-align:center;padding:40px}
table{width:100%;border-collapse:collapse;background:var(--panel);border:1px solid var(--line);border-radius:8px;overflow:hidden}
th,td{text-align:left;padding:7px 10px;border-bottom:1px solid var(--line);vertical-align:top;font-size:13px}
th{font-size:12px;color:var(--mute);font-weight:600;cursor:pointer;user-select:none;white-space:nowrap}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
td.sig{font-family:ui-monospace,Menlo,monospace;font-size:12px;word-break:break-word}
td.small{font-size:12px;color:var(--mute)}
tr.click:hover{background:var(--bg);cursor:pointer}
.bar{display:inline-block;height:6px;border-radius:3px;background:var(--err);margin-right:6px;vertical-align:middle}
.stack{display:flex;height:8px;border-radius:4px;overflow:hidden;min-width:120px;background:var(--line)}
.stack span{display:block;height:100%}
.totals{display:flex;gap:16px;margin-bottom:10px;color:var(--mute);font-size:13px;flex-wrap:wrap}.totals b{color:var(--fg);font-size:16px}
.view{display:none}.view.on{display:block}
@media (max-width:760px){
 header{position:static;padding:8px 10px}
 .tabs{flex-wrap:nowrap;overflow-x:auto;-webkit-overflow-scrolling:touch;padding-bottom:4px}
 .tabs button{flex:0 0 auto}
 #export,#pause,#notif,label[for],.row label{display:none}
 #q{width:100%;flex:1 1 100%}
 #status .chip{display:none}#status .chip.bad,#status #stToggle{display:inline-block}
 main{padding:8px 10px}.help{display:none}
 .cards{grid-template-columns:1fr}
 table{display:block;overflow-x:auto}
 .meta{gap:6px}.first{white-space:normal}
}
.badge{display:inline-block;font-size:10px;font-weight:700;letter-spacing:.04em;padding:1px 6px;border-radius:4px;margin:2px 4px 0 0;vertical-align:middle}
.b-new{background:var(--acc);color:#fff}.b-spike{background:var(--sus);color:#000}.b-reg{background:var(--err);color:#fff}
.b-muted,.b-fixed{border:1px solid var(--line);color:var(--mute)}
.act{font-size:11px;color:var(--mute);cursor:pointer;text-decoration:underline;margin-right:8px;background:none;border:0;padding:0}
.act:hover{color:var(--acc)}
#regress{display:none;margin-top:8px;padding:6px 10px;border:1px solid var(--err);border-radius:6px;font-size:13px;color:var(--err)}
#regress a{color:inherit;cursor:pointer;text-decoration:underline}
.inputbox{margin-top:8px;font-size:12px}.inputbox h4{margin:8px 0 2px;font-size:12px;color:var(--mute)}
.inputbox pre{display:block;max-height:300px}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:12px}
.cc{background:var(--panel);border:1px solid var(--line);border-top:4px solid var(--ok);border-radius:10px;padding:12px 14px}
.cc.red{border-top-color:var(--err)}.cc.amber{border-top-color:var(--sus)}
.cc h3{margin:0;font-size:16px;display:flex;justify-content:space-between;align-items:center;cursor:pointer}
.pill{font-size:11px;font-weight:700;padding:2px 8px;border-radius:99px;color:#fff;background:var(--ok);text-transform:uppercase}
.pill.red{background:var(--err)}.pill.amber{background:var(--sus);color:#000}
.kv{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin:10px 0}.kv div{font-size:11px;color:var(--mute)}.kv b{display:block;font-size:15px;color:var(--fg)}
.up{color:var(--err)}.down{color:var(--ok)}
.cc ul{margin:6px 0 0 16px;padding:0;font-size:12.5px}.cc .foot{margin-top:8px;font-size:12px;color:var(--mute);display:flex;gap:10px;flex-wrap:wrap}
.cc .foot a{color:var(--acc);cursor:pointer}
.cc .foot select.prio{font-size:11px;padding:1px 4px;margin-left:auto}
.cc.high{box-shadow:0 0 0 1px var(--acc) inset}
#clientSleep{margin-top:12px;font-size:13px;color:var(--mute)}#clientSleep .sl{display:inline-flex;gap:6px;align-items:center;border:1px solid var(--line);border-radius:8px;padding:4px 8px;margin:3px 6px 3px 0;background:var(--panel)}
#clientSleep a{color:var(--acc);cursor:pointer}#clientSleep select{font-size:11px;padding:1px 4px}
.note{font-size:12px;color:var(--acc);font-style:italic;margin-top:2px}
.win{width:100%;border:0;margin:10px 0 2px;background:none}.win th,.win td{border:0;padding:2px 4px;font-size:12px}
.win th{color:var(--mute);font-weight:500;cursor:default}.win td{text-align:right;font-variant-numeric:tabular-nums}
.win td b{font-size:15px;color:var(--fg)}.win td .chg{display:block;font-size:10.5px;color:var(--mute)}
.win td .chg.up{color:var(--err)}.win td .chg.down{color:var(--ok)}
.ai{font-size:12px;margin-top:3px;padding:3px 8px;border-radius:6px;background:rgba(77,171,247,.10);border-left:3px solid var(--acc)}
.lbls{margin-top:3px;font-size:11.5px;color:var(--mute)}.lbls .lb{font-size:11px;color:var(--mute);cursor:pointer;text-decoration:underline;background:none;border:0;padding:0;margin:0 0 0 8px}.lbls .lb:hover{color:var(--acc)}
.vchk{font-size:11px;color:var(--ok);margin-left:6px}.vdis{font-size:11px;color:var(--warn);margin-left:6px}
.ai b{text-transform:uppercase;font-size:10.5px;letter-spacing:.04em}.ai .v-actionable{color:var(--err)}.ai .v-noise{color:var(--ok)}
.ai .v-external{color:var(--sus)}.ai .v-unclear{color:var(--mute)}
.aibox{margin-top:8px;padding:8px 10px;border-radius:6px;background:rgba(77,171,247,.08);font-size:13px;white-space:pre-wrap}
.deps{margin:8px 0 0;font-size:12px}.deps div{display:flex;gap:6px;align-items:baseline;padding:2px 0;border-top:1px dashed var(--line)}
.deps .fn{flex:1;font-family:ui-monospace,Menlo,monospace;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.run-lines{display:none}.run-lines.on{display:table-row}.run-lines td{background:var(--bg)}
.tl{border-left:2px solid var(--line);margin-left:6px;padding-left:12px}.tl .ev{margin-bottom:4px}
</style></head><body>
<header>
 <div class="row">
  <h1>AWS Error Feed</h1>
  <div class="tabs">
   <button data-v="clients" class="on">Clients</button>
   <button data-v="tasks">Tasks<span class="n" id="n-tasks"></span></button>
   <button data-v="personal">Personal<span class="n" id="n-personal"></span></button>
   <button data-v="drafts">Drafts<span class="n" id="n-drafts"></span></button>
   <button data-v="errors">Errors<span class="n" id="n-error"></span></button>
   <button data-v="suspect">Hidden errors?<span class="n" id="n-suspect"></span></button>
   <button data-v="all">All logs<span class="n" id="n-all"></span></button>
   <button data-v="patterns">Patterns</button>
   <button data-v="volume">Volume</button>
   <button data-v="deploys">Deploys</button>
   <button data-v="partners">Partner APIs</button>
   <button data-v="runs">Runs</button>
   <button data-v="trace">Trace a record</button>
   <button data-v="schedules">Schedules<span class="n" id="n-sched"></span></button>
   <button data-v="inventory">Inventory</button>
   <button data-v="apis">APIs &amp; alarms</button>
   <button data-v="digest">Digest</button>
   <button data-v="health">Health<span class="n" id="n-health"></span></button>
  </div>
 </div>
 <div class="row">
  <select id="fProfile"><option value="">All profiles</option></select>
  <select id="fHours" title="The last 24 hours are always on hand. Older ranges are pulled from AWS when you pick them and cleared again 24 hours later.">
   <option value="1">Last hour</option><option value="24" selected>Last 24 hours</option>
   <option value="168">Last 7 days</option><option value="720">Last month</option>
   <option value="1440">Last 2 months</option><option value="2160">Last 3 months</option>
   <option value="4320">Last 6 months</option><option value="8760">Last 12 months</option>
   <option value="">Everything loaded right now</option></select>
  <select id="fLevel" title="Which log levels to show">
   <option value="error,suspect,warning,info">All levels (no Lambda START/END/REPORT)</option>
   <option value="">All levels incl. Lambda platform lines</option>
   <option value="error,suspect">Errors + hidden errors</option>
   <option value="error">Errors</option><option value="suspect">Hidden errors?</option>
   <option value="warning">Warnings</option><option value="info">Info</option><option value="platform">Lambda platform (REPORT)</option></select>
  <input id="q" placeholder="Search…" size="22">
  <button id="pause">Pause</button>
  <button id="notif">Enable notifications</button>
  <label><input type="checkbox" id="notifySus"> also notify hidden errors</label>
  <label title="Muted patterns, and lines from before a pattern was marked fixed, are hidden unless this is ticked"><input type="checkbox" id="showMuted"> show muted</label>
  <select id="export"><option value="">Export…</option><option value="events.csv">This view's log lines (CSV)</option><option value="events.json">This view's log lines (JSON)</option><option value="summary.csv">Patterns (CSV)</option><option value="volume.csv">Volume per log group (CSV)</option></select>
  <span id="count" class="chip"></span>
  <span id="chips"></span>
 </div>
 <div id="regress"></div>
 <div id="hist"></div>
 <div id="status"></div>
 <div id="aiStatus" class="small" style="margin-top:6px"></div>
 <div id="aiPick" class="small row" style="margin-top:4px;gap:6px"></div>
</header>
<main>
 <div id="v-clients" class="view on">
  <p class="help">Status of every client at a glance: <b style="color:var(--err)">red</b> = something is broken (jobs not running, regressions, alarms, server errors, syncs that did nothing), <b style="color:var(--sus)">amber</b> = worth a look, <b style="color:var(--ok)">green</b> = all quiet. Click a client to open its errors; "report" opens a printable health report.</p>
  <div id="clientBrief"></div><div id="clientRepos"></div><div id="clientWaiting"></div><div id="clientReports"></div><div id="clientCards" class="cards"></div><div id="clientSleep"></div></div>
 <div id="v-tasks" class="view">
  <p class="help">Your tasks and follow-ups, kept on the tower in <b>tasks.db</b> (separate from the 24h error cache; never cleaned up, never synced anywhere). Add them by hand, with "+ task" on a pattern, or ask Claude: <i>"look at my task list and my emails from the last 2 days and add the new tasks"</i>. From emails only the request, the reason and any links are stored. Click a row for details.</p>
  <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:8px">
   <select id="tStatus"><option value="">Not done + done in the last 7 days</option><option value="open,in_progress,waiting">Not done</option><option value="open">Open</option><option value="in_progress">In progress</option><option value="waiting">Waiting</option><option value="done">Done</option><option value="proposed">Proposed</option><option value="dismissed">Dismissed</option><option value="all">All</option></select>
   <select id="tClient"><option value="">All clients</option></select>
   <input id="tQ" placeholder="search…" style="min-width:140px">
   <button id="tAddBtn">+ Add task</button>
  </div>
  <div id="tIntake" class="small" style="margin:0 0 8px"></div><div id="tProposed"></div>
  <form id="tForm" class="ev info" style="display:none;padding:10px 14px;margin-bottom:10px">
   <b id="tFormH">New task</b>
   <div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:8px;margin:8px 0">
    <input name="title" placeholder="Title (short)" required style="grid-column:1/-1">
    <input name="client" placeholder="Client" list="tClients"><input name="requester" placeholder="Requested by">
    <select name="priority"><option value="high">high</option><option value="normal">normal</option><option value="low">low</option></select>
    <input name="due" type="date">
    <textarea name="request" rows="2" placeholder="Request: what they're asking for" style="grid-column:1/-1"></textarea>
    <textarea name="reason" rows="2" placeholder="Why: the reason behind it" style="grid-column:1/-1"></textarea>
    <textarea name="links" rows="1" placeholder="Links (one per line)" style="grid-column:1/-1"></textarea>
    <textarea name="notes" rows="1" placeholder="Notes" style="grid-column:1/-1"></textarea>
   </div>
   <button type="submit">Save</button> <button type="button" id="tCancel">Cancel</button> <span id="tFormErr" class="up small"></span>
  </form><datalist id="tClients"></datalist>
  <div id="tBody"></div></div>
 <div id="v-drafts" class="view">
  <p class="help">Client message <b>drafts</b>. Each one is checked against the client's archived emails and meetings first: questions they already answered are removed (or turned into a short confirmation), conflicts with what they said are flagged here, and only real gaps stay as questions. Email drafts also go to <b>Gmail drafts</b> (never sent); Slack drafts are copied from here.</p>
  <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:8px;align-items:center">
   <select id="dStatus"><option value="ready,working,error">Open</option><option value="sent">Sent</option><option value="dismissed">Dismissed</option><option value="">All</option></select>
   <button id="dNew">+ New draft / check</button>
   <span id="dState" class="small" style="color:var(--mute)"></span>
  </div>
  <div id="dForm" class="ev info" style="display:none;padding:10px 14px;margin-bottom:10px">
   <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:6px"><select id="dClient"></select><select id="dChan"><option value="email">Email (Gmail draft)</option><option value="slack">Slack (copy)</option></select><input id="dTo" placeholder="to (optional)"><input id="dThread" placeholder="Gmail thread id to reply to (optional)"></div>
   <textarea id="dIntent" rows="4" style="width:100%;font:inherit" placeholder="What to say (draft), or paste questions / a feature plan and press 'check history only'"></textarea>
   <div style="margin-top:6px"><button id="dGo">write draft</button> <button id="dCheck">check history only</button> <span id="dMsg" class="small"></span></div>
  </div>
  <div id="dBody"></div>
 </div>
 <div id="v-personal" class="view">
  <p class="help">Your <b>personal</b> to-dos, kept apart from work tasks in <b>personal.db</b> on the tower (never synced). Add one here or tell Claude <i>"add X to my personal tasks"</i>. The tower's Ollama model researches each task in the background (web search + pages) and writes <b>What to do next</b>; open tasks are re-checked weekly. Click a row for findings and sources.</p>
  <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:8px;align-items:center">
   <select id="pStatus"><option value="">Not done + done in the last 7 days</option><option value="open,in_progress,waiting">Not done</option><option value="open">Open</option><option value="in_progress">In progress</option><option value="waiting">Waiting</option><option value="done">Done</option><option value="all">All</option></select>
   <input id="pQ" placeholder="search…" style="min-width:140px">
   <button id="pAddBtn">+ Add personal task</button>
   <span id="pState" class="small" style="color:var(--mute)"></span>
  </div>
  <form id="pForm" class="ev info" style="display:none;padding:10px 14px;margin-bottom:10px">
   <b id="pFormH">New personal task</b>
   <div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:8px;margin:8px 0">
    <input name="title" placeholder="Title (e.g. Renew passport)" required style="grid-column:1/-1">
    <input name="category" placeholder="Category (home, health, travel…)">
    <select name="priority"><option value="high">high</option><option value="normal">normal</option><option value="low">low</option></select>
    <input name="due" type="date">
    <label class="small"><input type="checkbox" name="research" checked> research it</label>
    <textarea name="details" rows="2" placeholder="Details: what you need, constraints, budget, location…" style="grid-column:1/-1"></textarea>
    <textarea name="notes" rows="1" placeholder="Notes" style="grid-column:1/-1"></textarea>
   </div>
   <button type="submit">Save</button> <button type="button" id="pCancel">Cancel</button> <span id="pFormErr" class="up small"></span>
  </form>
  <div id="pBody"></div></div>
 <div id="v-runs" class="view">
  <p class="help">Each Lambda run as one row: when it ran, how long, records processed, errors and outcome. Click a run to see everything it logged. Above: functions that ran but processed nothing / far less than usual, or went quiet.</p>
  <div id="nothingBox"></div>
  <div class="row" style="margin:8px 0"><select id="runGroup" style="min-width:320px"></select><label><input type="checkbox" id="runProblems"> only runs with problems</label></div>
  <table><thead><tr><th>Ended</th><th class="num">Duration</th><th class="num">Records</th><th class="num">Errors</th><th class="num">Hidden</th><th class="num">Memory</th><th>Outcome</th><th>First problem</th></tr></thead><tbody id="runBody"></tbody></table></div>
 <div id="v-trace" class="view">
  <p class="help">Find every log line, Lambda run and Step Functions execution that mentions an ID (HubSpot deal, NetSuite record, email…). Searches CloudWatch directly for that ID, so it can go back weeks without loading all logs. Use the profile picker to search one client (faster).</p>
  <div class="row" style="margin-bottom:10px"><input id="trTerm" placeholder="Record ID, e.g. 991 or jane@acme.com" size="34">
   <select id="trDays"><option value="1">last day</option><option value="7" selected>last 7 days</option><option value="14">last 14 days</option><option value="30">last 30 days</option></select>
   <label><input type="checkbox" id="trSfn" checked> include Step Functions inputs</label><button id="trGo">Trace</button><button id="trSum" class="act">🤖 summarize the trace</button><span id="trStatus" class="small"></span></div>
  <div id="trBody"></div></div>
 <div id="v-feed" class="view">
  <p class="help" id="feedHelp"></p>
  <div id="feed"></div><div id="empty" class="empty">Nothing here for this range yet.</div></div>
 <div id="v-patterns" class="view">
  <p class="help">Similar log lines grouped together (ids, numbers and timestamps ignored). <b>NEW</b> = first seen in the last 24h; <b>SPIKE</b> = 24h count well above the previous 7-day daily average; <b>REGRESSION</b> = marked fixed but back. <i>mute</i> hides known noise, <i>fixed</i> hides it until it comes back. Click a row to see those lines.</p>
  <div class="row" style="margin-bottom:8px"><select id="pFilter"><option value="">All patterns</option><option value="newspike">New &amp; spiking only</option><option value="reg">Regressions only</option></select><span id="baseNote" class="small" style="color:var(--mute)"></span></div>
  <div class="totals" id="totals"></div><table><thead><tr>
  <th data-k="count" class="num">Count</th><th data-k="etype">Type</th><th data-k="sig">Message (normalized)</th>
  <th data-k="profiles">Profiles</th><th data-k="log_groups">Log groups</th>
  <th data-k="first_seen">First seen</th><th data-k="last_seen">Last seen</th></tr></thead>
  <tbody id="sumBody"></tbody></table></div>
 <div id="v-deploys" class="view">
  <p class="help">Each Lambda deploy (code change) or settings change, with errors + hidden errors in equal windows before and after it — per invocation when Lambda REPORT lines are available. Click a row to see that function's logs since the deploy. Add <code>git &lt;commit&gt;</code> to a function's description to show its version.</p>
  <div class="row" style="margin-bottom:10px"><label>Compare windows of <select id="dWin"><option value="1">1 hour</option><option value="6">6 hours</option><option value="24" selected>24 hours</option><option value="72">3 days</option></select></label></div>
  <div id="depVerdicts"></div>
  <table><thead><tr><th>Deployed</th><th>Profile</th><th>Function</th><th>Change</th><th class="num">Calls before → after</th><th class="num">Errors+hidden before → after</th><th class="num">Rate change</th><th>Patterns</th><th>Verdict</th></tr></thead>
  <tbody id="depBody"></tbody></table></div>
 <div id="v-schedules" class="view">
  <p class="help">Every EventBridge schedule / scheduled rule, when it should have run in the last 24h (or since logs were loaded) and whether its Lambda or state machine actually ran. Catches jobs that stop silently — they never log an error. <span id="infraNote"></span></p>
  <table><thead><tr><th>Status</th><th>Profile</th><th>Schedule</th><th>Runs</th><th>Target</th><th class="num">Expected</th><th class="num">Ran</th><th>Last run</th><th>Next run</th><th>Details</th></tr></thead>
  <tbody id="schBody"></tbody></table></div>
 <div id="v-inventory" class="view">
  <p class="help">Each client's Lambdas with runtime support status, layers, timeout / memory headroom (from the last 24h of runs), throttles and estimated Lambda cost; then layers (with the packages inside each version) and secrets (metadata only — values are never read). <button class="act" id="rescan">re-scan now</button></p>
  <div class="row" style="margin-bottom:8px"><select id="invView"><option value="functions">Functions</option><option value="layers">Layers &amp; packages</option><option value="secrets">Secrets</option><option value="cost">Cost by client</option></select>
   <label><input type="checkbox" id="invFlagged"> only ones needing attention</label></div>
  <div id="invBody"></div></div>
 <div id="v-apis" class="view">
  <p class="help">API Gateway (REST and HTTP APIs) over the last 24h: requests, 4xx, 5xx and p99 latency per stage, with the Lambda behind each route — a 5xx on a webhook endpoint usually means that event was lost. Below: CloudWatch alarms that are firing.</p>
  <div id="apiBody"></div></div>
 <div id="v-digest" class="view">
  <p class="help">What needs attention today, per client: broken schedules, regressions, new / spiking errors, deploy results, partner API problems, alarms, API 5xx, functions near limits and the upgrade backlog. Ask Claude for the same with "give me today's digest".</p>
  <div id="digBody"></div></div>
 <div id="v-health" class="view">
  <p class="help">Is the tower setup working? Local-model speed, queue, GPU fit, triage quality, cache, token savings, connector tools, Drain3 shadow grouping and the dashboard's own error log, with a "what to improve next" list built from them. The daily table shows which settings were active each day, so you can compare before / after a change. Ask Claude with more_tools("system_health").</p>
  <div id="hlPicker" class="ev info" style="padding:10px 14px;margin-bottom:6px"></div>
  <div id="hlBody"></div></div>
 <div id="v-partners" class="view">
  <p class="help">API problems with partner services across all clients, from error and hidden-error lines: <b>auth</b> (401, expired token), <b>permission</b> (403, missing scopes), <b>rate limit</b> (429), <b>server error</b> (5xx) and <b>timeout</b>. A red flag means the same problem hit several clients in the last hour — usually the partner's side or a shared credential, not your code. Click a row for the lines.</p>
  <table><thead><tr><th>Service</th><th>Problem</th><th class="num">Lines</th><th class="num">Last hour</th><th>Clients</th><th>Functions</th><th>Last seen</th><th>Example</th></tr></thead>
  <tbody id="partBody"></tbody></table></div>
 <div id="v-volume" class="view">
  <p class="help">What's coming through each log group in the selected range. Click a row to see its logs. Plain info lines are kept for the last 8 hours (info_keep_hours); errors, hidden errors, warnings and platform lines for 24.</p>
  <div class="totals" id="vtotals"></div><table><thead><tr>
  <th>Profile</th><th>Log group</th><th class="num">Total</th><th>Mix</th><th class="num">Errors</th><th class="num">Hidden?</th>
  <th class="num">Warn</th><th class="num">Info</th><th class="num">Platform</th><th>Last line</th></tr></thead>
  <tbody id="volBody"></tbody></table></div>
</main>
<script>
let seq=0, paused=false, tab='errors', sigFilter=null, grpFilter=null, sumRows=[], sortKey='count', sortDir=-1, busy=false, lastHeavy=0;
const openIds=new Set(), knownProfiles=new Set();
const $=id=>document.getElementById(id);
const getJ=async u=>(await fetch(u)).json();
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const enc=s=>encodeURIComponent(encodeURIComponent(s)).replace(/%/g,'$');
const css=v=>getComputedStyle(document.documentElement).getPropertyValue(v);
const consoleUrl=e=>e.group.startsWith('stepfunctions:')?`https://${e.region}.console.aws.amazon.com/states/home?region=${e.region}#/v2/executions/details/${encodeURIComponent(e.stream)}`:`https://${e.region}.console.aws.amazon.com/cloudwatch/home?region=${e.region}#logsV2:log-groups/log-group/${enc(e.group)}/log-events/${enc(e.stream)}`;
const firstLine=m=>{const l=m.split('\n').map(x=>x.trim()).filter(Boolean);
  const tb=l.findIndex(x=>/^\w*(Error|Exception)\b/.test(x)); return (tb>=0?l[tb]:l[0])||m};
const ago=ms=>{const s=(Date.now()-ms)/1000;return s<90?Math.round(s)+'s ago':s<5400?Math.round(s/60)+'m ago':s<129600?Math.round(s/3600)+'h ago':Math.round(s/86400)+'d ago'};
const day=ms=>new Date(ms).toLocaleDateString(undefined,{month:'short',day:'numeric',year:'numeric'});
const store={get:k=>{try{return localStorage.getItem(k)}catch(e){return null}},set:(k,v)=>{try{localStorage.setItem(k,v)}catch(e){}}};
const HELP={errors:'Lines logged as errors: ERROR / CRITICAL / FATAL, tracebacks, Lambda crashes and timeouts.',
  suspect:'Lines that were NOT logged as an error but look like one — e.g. a try/except that print()s “failed to…”, “could not…”, an exception name, or a 4xx/5xx status. Highlighted words show why each line was flagged.',
  all:'Every log line coming through. Use the level picker to narrow it down.'};
const levelFor=()=>tab==='errors'?'error':tab==='suspect'?'suspect':$('fLevel').value;
const params=(withSig=true)=>{const p=new URLSearchParams();
  for(const [k,id] of [['profile','fProfile'],['hours','fHours'],['q','q']]) if($(id).value)p.set(k,$(id).value);
  const lv=levelFor(); if(lv)p.set('level',lv);
  if(grpFilter)p.set('grp',grpFilter);
  if(withSig&&sigFilter){p.set('etype',sigFilter.etype);p.set('sig',sigFilter.sig)}
  if(!$('showMuted').checked)p.set('hide_muted','1');
  return p};
async function mute(etype,sig,profile,status){
  const p=new URLSearchParams({etype,sig,profile:profile||'',status}); await getJ('/api/mute?'+p); refresh(null,true); loadRegress();}
async function unmute(etype,sig,profile){
  await getJ('/api/unmute?'+new URLSearchParams({etype,sig,profile:profile||''})); refresh(null,true); loadRegress();}
let regTick=0;
async function loadRegress(){
  try{ const ms=await getJ('/api/mutes'), reg=ms.filter(m=>m.regression), el=$('regress');
    if(!reg.length){el.style.display='none';return}
    el.style.display='block';
    el.innerHTML='<b>Regression:</b> '+reg.slice(0,4).map((m,i)=>`<a data-i="${i}">${esc(m.etype)}: ${esc((m.sig||'').slice(0,60))}</a>${m.profile?' ('+esc(m.profile)+')':''} — back ${m.since_count}× since marked fixed ${ago(m.at)}`).join(' · ')+(reg.length>4?` · +${reg.length-4} more`:'');
    el.querySelectorAll('a').forEach(a=>a.onclick=()=>{const m=reg[a.dataset.i]; if(m.profile)$('fProfile').value=m.profile; setSig({etype:m.etype,sig:m.sig}); show('errors')});
  }catch(e){}
}
async function showInput(e,box){
  box.innerHTML='<div class="small">Loading run input from AWS…</div>';
  const r=await getJ('/api/sfn_input?id='+encodeURIComponent(e.id));
  if(r.error){box.innerHTML=`<div class="small">${esc(r.error)}</div>`;return}
  box.innerHTML=`<h4>Run input</h4><pre>${esc(r.run_input||'(none)')}</pre>`+r.failures.map(f=>`<h4>Failed in ${esc(f.state)} — ${esc(f.error||f.event)}${f.lambda?' · called '+esc(f.lambda):''}</h4>`+
    (f.lambda_payload?`<div class="small">Payload sent to the Lambda/task:</div><pre>${esc(f.lambda_payload)}</pre>`:'')+
    (f.state_input?`<div class="small">State input:</div><pre>${esc(f.state_input)}</pre>`:'')).join('');
}
function highlight(text,hint){
  let h=esc(text); if(!hint)return h;
  const words=hint.split(', ').map(w=>w.replace(/^HTTP /,'')).filter(Boolean).map(w=>w.replace(/[.*+?^${}()|[\]\\]/g,'\\$&'));
  return words.length?h.replace(new RegExp('('+words.join('|')+')','gi'),'<mark>$1</mark>'):h;
}
function headline(e){
  if(e.group.startsWith('stepfunctions:')){const L=e.message.split('\n'), d=L.find(x=>/^(Cause: |- )/.test(x)&&!/\(none given\)/.test(x))||L.find(x=>x.startsWith('Error: '));
    return L[0]+(d?'  —  '+d.replace(/^(Cause: |- )/,''):'')}
  return e.level==='error'?firstLine(e.message):e.message.split('\n')[0];
}
function card(e,isNew){
  const d=document.createElement('div'); d.className=`ev ${e.level==='error'?e.kind:e.level}${isNew?' new':''}${openIds.has(e.id)?' open':''}`;
  d.innerHTML=`<div class="meta"><span>${new Date(e.ts).toLocaleString()}</span>
   <b>${esc(e.profile)}</b><span>${esc(e.account)} · ${esc(e.region)}</span>
   <span>${esc(e.group)}</span><span class="lvl">${esc(e.level)}</span>${e.level==='error'||e.level==='suspect'?`<span class="etype">${esc(e.etype)}</span>`:''}
   ${e.hint?`<span class="why">flagged: ${esc(e.hint)}</span>`:''}
   <a href="${consoleUrl(e)}" target="_blank">open in console ↗</a></div>
   ${e.regression?'<span class="badge b-reg">REGRESSION</span>':''}${noteFor(e,e.profile)?`<div class="note">📝 ${esc(noteFor(e,e.profile).note)}</div>`:''}${aiLine(AITRIAGE[e.etype+'|'+e.sig+'|'+e.profile])}
   <div class="first">${highlight(headline(e),e.hint)}</div><pre>${highlight(e.message,e.hint)}</pre>
   ${e.level==='error'||e.level==='suspect'?`<div><button class="act" data-a="mute" title="Hide this pattern for ${esc(e.profile)}">mute</button><button class="act" data-a="fixed" title="Hide until it happens again (then it's flagged as a regression)">mark fixed</button><button class="act" data-a="note">note</button>${/File "|\sat .*:\d+:\d+/.test(e.message)?'<button class="act" data-a="code">open code</button>':''}${e.group.startsWith('stepfunctions:')?'<button class="act" data-a="input">show run input</button>':''}</div><div class="inputbox"></div>`:''}`;
  d.querySelector('.first').onclick=()=>{d.classList.toggle('open'); d.classList.contains('open')?openIds.add(e.id):openIds.delete(e.id)};
  d.querySelectorAll('.act').forEach(b=>b.onclick=ev=>{ev.stopPropagation();
    if(b.dataset.a==='input')return showInput(e,d.querySelector('.inputbox'));
    if(b.dataset.a==='code')return showCode(e,d.querySelector('.inputbox'));
    if(b.dataset.a==='note')return editNote(e.etype,e.sig,e.profile);
    mute(e.etype,e.sig,e.profile,b.dataset.a)});
  return d;
}
async function loadFeed(newIds){
  const p=params(); p.set('limit','500');
  const r=await getJ('/api/events?'+p), f=$('feed'); f.innerHTML='';
  r.events.forEach(e=>f.appendChild(card(e,newIds&&newIds.has(e.id))));
  $('empty').style.display=r.events.length?'none':'block';
  $('count').textContent=r.total>r.events.length?`newest ${r.events.length} of ${r.total} matching`:`${r.total} matching`;
}
function renderSummary(){
  let rows=[...sumRows]; const pf=$('pFilter').value;
  if(pf==='newspike')rows=rows.filter(g=>g.is_new||g.is_spike); else if(pf==='reg')rows=rows.filter(g=>g.regression);
  const bh=sumRows.length?sumRows[0].baseline_hours:0;
  $('baseNote').textContent=bh<48?` Baseline still building (${bh}h of history so far) — NEW needs 2 days, SPIKE compares with the previous week.`:'';
  const val=(g,k)=>k==='profiles'||k==='log_groups'?Object.keys(g[k]).length:g[k];
  rows.sort((a,b)=>{const x=val(a,sortKey),y=val(b,sortKey);return (x>y?1:x<y?-1:0)*sortDir});
  const max=Math.max(1,...rows.map(g=>g.count)), total=rows.reduce((s,g)=>s+g.count,0);
  $('totals').innerHTML=`<span><b>${total}</b> lines</span><span><b>${rows.length}</b> distinct patterns</span><span><b>${new Set(rows.map(g=>g.etype)).size}</b> types</span>`;
  $('count').textContent=`${total} matching`;
  const list=o=>Object.entries(o).slice(0,4).map(([k,n])=>`${esc(k)} <span style="opacity:.6">(${n})</span>`).join('<br>')+(Object.keys(o).length>4?`<br>+${Object.keys(o).length-4} more`:'');
  const col={error:'--err',suspect:'--sus',warning:'--warn',info:'--info',platform:'--plat'};
  $('sumBody').innerHTML=rows.map(g=>`<tr class="click" data-i="${sumRows.indexOf(g)}">
    <td class="num"><span class="bar" style="width:${Math.max(3,60*g.count/max)}px;background:var(${col[g.level]||'--err'})"></span>${g.count}</td>
    <td>${g.regression?'<span class="badge b-reg">REGRESSION</span>':''}${g.is_new?'<span class="badge b-new">NEW</span>':''}${g.is_spike?`<span class="badge b-spike">SPIKE ×${g.spike_ratio}</span>`:''}${g.mute&&!g.regression?`<span class="badge b-${g.mute}">${g.mute.toUpperCase()}</span>`:''}${g.likely_format?`<span class="badge" style="background:var(--line)" title="Appears in ${g.likely_format}% of this function's runs: either its normal output, or a chronic issue that happens every run (still worth fixing). Add a note saying which; mute it only if it's normal output.">EVERY RUN</span>`:''}<br>
      <b>${esc(g.etype)}</b><br><span class="small" style="color:var(--mute)">${esc(g.level)}${g.hint?` · ${esc(g.hint)}`:''}</span>
      ${g.note?`<div class="note">📝 ${esc(g.note)}${g.ignore_below?` (ignore under ${g.ignore_below}/day)`:''}</div>`:''}${aiLine(g.ai)}
      <div>${g.mute?`<button class="act" data-a="unmute">unmute</button>`:'<button class="act" data-a="muted">mute</button><button class="act" data-a="fixed">mark fixed</button>'}<button class="act" data-a="note">note</button><button class="act" data-a="task">+ task</button></div></td>
    <td class="sig" title="${esc(g.sample)}">${highlight(g.sig||'—',g.hint)}</td>
    <td class="small">${list(g.profiles)}</td><td class="small">${list(g.log_groups)}</td>
    <td class="small">${new Date(g.first_seen).toLocaleString()}</td>
    <td class="small">${new Date(g.last_seen).toLocaleString()}<br>${ago(g.last_seen)}</td></tr>`).join('')
    || `<tr><td colspan="7" class="empty">Nothing in this range.</td></tr>`;
  document.querySelectorAll('#sumBody tr.click').forEach(tr=>{tr.onclick=()=>{const g=sumRows[tr.dataset.i];
    setSig({etype:g.etype,sig:g.sig}); show(g.level==='error'?'errors':g.level==='suspect'?'suspect':'all')};
    tr.querySelectorAll('.act').forEach(b=>b.onclick=ev=>{ev.stopPropagation(); const g=sumRows[tr.dataset.i], prof=$('fProfile').value;
      if(b.dataset.a==='task')return patternTask(g,prof,b);
      b.dataset.a==='note'?editNote(g.etype,g.sig,prof):b.dataset.a==='unmute'?unmute(g.etype,g.sig,prof):mute(g.etype,g.sig,prof,b.dataset.a)})});
}
async function loadVolume(){
  const p=params(false); p.delete('level');
  const rows=await getJ('/api/volume?'+p), lv=['error','suspect','warning','info','platform'];
  const col={error:'--err',suspect:'--sus',warning:'--warn',info:'--info',platform:'--plat'};
  const tot=k=>rows.reduce((s,g)=>s+g[k],0);
  $('vtotals').innerHTML=`<span><b>${tot('total')}</b> lines</span><span><b>${rows.length}</b> log groups</span><span><b>${tot('error')}</b> errors</span><span><b>${tot('suspect')}</b> hidden errors?</span>`;
  $('count').textContent=`${rows.length} log groups`;
  $('volBody').innerHTML=rows.map((g,i)=>`<tr class="click" data-g="${esc(g.group)}" data-p="${esc(g.profile)}">
    <td>${esc(g.profile)}</td><td class="sig">${esc(g.group)}</td><td class="num"><b>${g.total}</b></td>
    <td><div class="stack">${lv.map(l=>g[l]?`<span title="${l}: ${g[l]}" style="width:${100*g[l]/g.total}%;background:var(${col[l]})"></span>`:'').join('')}</div></td>
    ${lv.map(l=>`<td class="num">${g[l]||''}</td>`).join('')}<td class="small">${ago(g.last)}</td></tr>`).join('')
    || `<tr><td colspan="10" class="empty">Nothing in this range.</td></tr>`;
  document.querySelectorAll('#volBody tr.click').forEach(tr=>tr.onclick=()=>{$('fProfile').value=tr.dataset.p; setGrp(tr.dataset.g); show('all')});
}
async function counts(){
  const p=params(false); p.delete('level'); p.set('limit','0');
  const n=async lv=>{const q=new URLSearchParams(p); if(lv)q.set('level',lv); return (await getJ('/api/events?'+q)).total};
  const [e,s,a]=await Promise.all([n('error'),n('suspect'),n('error,suspect,warning,info')]);
  $('n-error').textContent=e; $('n-suspect').textContent=s; $('n-all').textContent=a;
}
async function refresh(newIds,force){
  if(busy)return; busy=true;
  try{
    const HEAVY={tasks:loadTasks,personal:loadPersonal,drafts:loadDrafts,clients:loadClients,runs:loadRuns,trace:pollTrace,volume:loadVolume,deploys:loadDeploys,partners:loadPartners,schedules:loadSchedules,inventory:loadInventory,apis:loadApis,digest:loadDigest,health:loadHealth};
    if(tab==='patterns'||HEAVY[tab]){
      if(force||Date.now()-lastHeavy>30000){ lastHeavy=Date.now();
        tab==='patterns'?(sumRows=await getJ('/api/summary?'+params(false)),renderSummary()):await HEAVY[tab](); }
    } else await loadFeed(newIds);
    await counts();
  }catch(e){} busy=false;
}
const VERDICT={fixed:['--ok','fixed'],better:['--ok','better'],clean:['--ok','clean'],'no change':['--mute','no change'],
  'too early':['--mute','too early'],worse:['--err','worse'],'new errors':['--err','new errors']};
async function loadVerdicts(){try{
  const r=await getJ('/api/quality/verdicts?hours=48'), rows=(r.rows||[]).filter(x=>x.pushed);
  $('depVerdicts').innerHTML=rows.length?`<details class="ev ${rows.some(x=>['worse','new errors'].includes(x.verdict))?'error':'info'}" style="padding:8px 12px;margin-bottom:10px"><summary><b>Verdicts pushed to you (48h)</b> — ${rows.length} check(s) 6h / 24h after deploys; also in today's Gmail draft "Deploy verdicts"</summary><ul style="margin:6px 0 0 18px;padding:0;font-size:13px">${rows.map(x=>{const v=VERDICT[x.verdict]||['--mute',x.verdict];
    return `<li>${ago(x.at)} · <b>${esc(x.profile)}</b> ${esc(x.function)} · ${x.window_h}h after ${new Date(x.deployed_at).toLocaleString()}: <b style="color:var(${v[0]})">${esc(x.verdict)}</b> · errors+hidden ${x.bad_before} → ${x.bad_after}, calls ${x.calls_before} → ${x.calls_after}${x.detail?` · <span class="small">${esc(x.detail)}</span>`:''}</li>`}).join('')}</ul></details>`:'';
}catch(e){}}
async function loadDeploys(){
  loadVerdicts();
  const p=new URLSearchParams(); if($('fProfile').value)p.set('profile',$('fProfile').value);
  p.set('hours',$('fHours').value||'8760'); p.set('window_hours',$('dWin').value);
  const rows=await getJ('/api/deploys?'+p);
  $('count').textContent=`${rows.length} deploys`;
  const fmt=(x,per)=>per==='invocation'?(100*x).toFixed(1)+'%':x.toFixed(1)+'/h';
  $('depBody').innerHTML=rows.map((r,i)=>{const d=r.deploy, v=VERDICT[r.verdict]||['--mute',r.verdict];
    const ch=r.rate_before?Math.round(100*(r.rate_after-r.rate_before)/r.rate_before):null;
    return `<tr class="click" data-i="${i}">
    <td class="small">${new Date(d.deployed_at).toLocaleString()}<br>${ago(d.deployed_at)}</td><td>${esc(d.profile)}</td>
    <td class="sig">${esc(d.function)}</td><td class="small">${esc(d.kind)}${d.label?`<br><b style="color:var(--fg)">${esc(d.label)}</b>`:''}</td>
    <td class="num">${r.before.invocations} → ${r.after.invocations}</td>
    <td class="num">${r.before.error+r.before.suspect} → ${r.after.error+r.after.suspect}${r.before_loaded?'':'<br><span class="small" title="Older history not loaded; pick a longer range or ask Claude to check this deploy">before not loaded</span>'}</td>
    <td class="num small">${fmt(r.rate_before,r.rate_per)} → ${fmt(r.rate_after,r.rate_per)}${ch===null?'':`<br>${ch>0?'+':''}${ch}%`}</td>
    <td class="small">${r.new_patterns?`<span style="color:var(--err)">${r.new_patterns} new</span> `:''}${r.gone_patterns?`<span style="color:var(--ok)">${r.gone_patterns} gone</span>`:''}</td>
    <td><span class="chip" style="border-color:var(${v[0]});color:var(${v[0]})">${v[1]}</span><br><span class="small">${r.after_hours<r.window_hours?r.after_hours.toFixed(1)+'h after so far':''}</span></td></tr>`}).join('')
    || `<tr><td colspan="9" class="empty">No deploys recorded in this range yet. Deploys are detected from now on (plus each function's latest one).</td></tr>`;
  document.querySelectorAll('#depBody tr.click').forEach(tr=>tr.onclick=()=>{const d=rows[tr.dataset.i].deploy;
    $('fProfile').value=d.profile; setGrp(d.log_group); show('all')});
}
const SCHED={'not running':'--err','missed runs':'--err','target missing':'--err','last run failed':'--sus','disabled':'--mute','not enough data':'--mute','not checked':'--mute',ok:'--ok'};
const when=ms=>ms?new Date(ms).toLocaleString(undefined,{month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'}):'—';
const until=ms=>{if(!ms)return'';const s=(ms-Date.now())/1000;return s<5400?'in '+Math.round(s/60)+'m':s<129600?'in '+Math.round(s/3600)+'h':'in '+Math.round(s/86400)+'d'};
async function infraNote(){
  const st=await getJ('/api/infra/status'+($('fProfile').value?'?profile='+encodeURIComponent($('fProfile').value):''));
  const pend=st.filter(x=>!x.scanned_at).length, errs=st.flatMap(x=>Object.entries(x.errors).map(([k,v])=>`${x.profile}: ${k} (${v})`));
  return (pend?`<b>Scanning ${pend} account(s)…</b> `:'')+(errs.length?`<span title="${esc(errs.join('\n'))}" style="color:var(--sus)">${errs.length} sections unavailable (hover)</span>`:'');
}
async function loadSchedules(){
  const p=new URLSearchParams(); if($('fProfile').value)p.set('profile',$('fProfile').value);
  const [rows,note]=await Promise.all([getJ('/api/infra/schedules?'+p),infraNote()]); $('infraNote').innerHTML=note;
  const bad=rows.filter(r=>['not running','missed runs','target missing','last run failed'].includes(r.status)).length;
  $('n-sched').textContent=bad||''; $('count').textContent=`${rows.length} schedules, ${bad} with problems`;
  $('schBody').innerHTML=rows.map((r,i)=>`<tr class="click" data-i="${i}"><td><span class="chip" style="border-color:var(${SCHED[r.status]||'--mute'});color:var(${SCHED[r.status]||'--mute'})">${esc(r.status)}</span></td>
    <td>${esc(r.profile)}</td><td class="sig">${esc(r.name)}<br><span class="small">${r.source==='rule'?'EventBridge rule':'Scheduler'}${r.dlq?' · DLQ':''}</span></td>
    <td class="small">${esc(r.expression)}${r.tz&&r.tz!=='UTC'?'<br>'+esc(r.tz):''}</td><td class="sig small">${esc(r.function||r.state_machine||r.target||'')}</td>
    <td class="num">${r.expected??'—'}</td><td class="num">${r.actual??'—'}</td><td class="small">${when(r.last_run)}${r.last_run_status?'<br>'+esc(r.last_run_status):''}</td>
    <td class="small">${when(r.next_run)}<br>${until(r.next_run)}</td><td class="small">${esc(r.detail)}${r.missed&&r.missed.length?'<br>missed: '+r.missed.slice(-3).map(when).join(', '):''}</td></tr>`).join('')
    ||`<tr><td colspan="10" class="empty">No schedules found yet (the first scan takes a minute after start).</td></tr>`;
  document.querySelectorAll('#schBody tr.click').forEach(tr=>tr.onclick=()=>{const r=rows[tr.dataset.i]; if(!r.function&&!r.state_machine)return;
    $('fProfile').value=r.profile; setGrp(r.function?'/aws/lambda/'+r.function:'stepfunctions:'+r.state_machine); show('all')});
}
async function loadInventory(){
  const v=$('invView').value, only=$('invFlagged').checked, p=new URLSearchParams(); if($('fProfile').value)p.set('profile',$('fProfile').value);
  const RS={deprecated:'--err',soon:'--sus',ok:'--ok',unknown:'--mute',container:'--mute'};
  if(v==='functions'){
    let rows=await getJ('/api/infra/functions?'+p); if(only)rows=rows.filter(r=>r.flags.length);
    $('count').textContent=`${rows.length} functions`;
    $('invBody').innerHTML=`<table><thead><tr><th>Profile</th><th>Function</th><th>Runtime</th><th>Layers</th><th class="num">Runs 24h</th><th class="num">Avg / max</th><th class="num">Timeout used</th><th class="num">Memory used</th><th class="num">Est. $/30d</th><th>Needs attention</th></tr></thead><tbody>`+
      rows.map((r,i)=>`<tr class="click" data-i="${i}"><td>${esc(r.profile)}</td><td class="sig">${esc(r.name)}${r.secrets.length?`<br><span class="small">secrets: ${esc(r.secrets.join(', '))}</span>`:''}</td>
      <td title="${esc(r.runtime_text)}"><span style="color:var(${RS[r.runtime_status]})">${esc(r.runtime||'?')}</span><br><span class="small">${esc(r.runtime_text)}</span></td>
      <td class="small">${r.layers.map(l=>esc(l.split(':').slice(-2).join(':'))).join('<br>')||'—'}</td><td class="num">${r.invocations_24h}${r.from_logs?'':'<br><span class="small">metrics</span>'}</td>
      <td class="num small">${r.avg_ms??'—'} / ${r.max_ms??'—'} ms</td><td class="num">${r.timeout_pct??'—'}${r.timeout_pct!=null?'%':''}<br><span class="small">of ${r.timeout}s</span></td>
      <td class="num">${r.mem_pct??'—'}${r.mem_pct!=null?'%':''}<br><span class="small">${r.mem_used_mb??'—'} of ${r.memory} MB</span></td><td class="num">${r.cost_30d}</td>
      <td class="small" style="color:var(--err)">${r.flags.map(esc).join('<br>')}${r.outdated_layers.length?'<br><span style="color:var(--mute)">'+esc(r.outdated_layers.join(', '))+'</span>':''}</td></tr>`).join('')+'</tbody></table>';
    document.querySelectorAll('#invBody tr.click').forEach(tr=>tr.onclick=()=>{const r=rows[tr.dataset.i]; $('fProfile').value=r.profile; setGrp(r.log_group); show('all')});
  } else if(v==='layers'){
    let rows=await getJ('/api/infra/layers?'+p); if(only)rows=rows.filter(r=>r.outdated);
    $('count').textContent=`${rows.length} layer versions in use`;
    $('invBody').innerHTML=`<table><thead><tr><th>Profile</th><th>Layer</th><th>Version</th><th>Used by</th><th>Packages</th></tr></thead><tbody>`+
      rows.map(r=>`<tr><td>${esc(r.profile)}</td><td class="sig">${esc(r.layer)}</td><td>${r.version}${r.outdated?` <span class="badge b-spike">latest ${r.latest}</span>`:''}</td>
      <td class="small">${r.functions.map(esc).join('<br>')}</td><td class="small sig">${Object.entries(r.packages).map(([k,v])=>esc(k)+' '+esc(v)).join(', ')||esc(r.note||'—')}</td></tr>`).join('')+'</tbody></table>';
  } else if(v==='secrets'){
    let rows=await getJ('/api/infra/secrets?'+p); if(only)rows=rows.filter(r=>r.flags.length);
    $('count').textContent=`${rows.length} secrets`;
    $('invBody').innerHTML=`<table><thead><tr><th>Profile</th><th>Secret</th><th>Last changed</th><th>Last read</th><th>Rotation</th><th>Used by</th><th>Notes</th></tr></thead><tbody>`+
      rows.map(r=>`<tr><td>${esc(r.profile)}</td><td class="sig">${esc(r.name)}</td><td class="small">${when(r.last_changed)}<br>${r.last_changed?ago(r.last_changed):''}</td>
      <td class="small">${r.last_accessed?new Date(r.last_accessed).toLocaleDateString():'—'}</td><td class="small">${r.rotation?'on'+(r.next_rotation?' · next '+new Date(r.next_rotation).toLocaleDateString():''):'off'}</td>
      <td class="small">${r.functions.map(esc).join('<br>')||'<span style="color:var(--mute)">not found in env vars</span>'}</td>
      <td class="small" style="color:var(--err)">${r.flags.map(esc).join('<br>')}${r.related.length?'<br>'+r.related.map(esc).join('<br>'):''}</td></tr>`).join('')+'</tbody></table>';
  } else {
    const rows=await getJ('/api/infra/cost?'+p); const tot=rows.reduce((s,r)=>s+r.cost_30d,0);
    $('count').textContent=`~$${tot.toFixed(2)} / 30 days`;
    $('invBody').innerHTML=`<p class="small">Estimate from the last 24h of Lambda runs (billed duration × memory + requests, list prices, no free tier) × 30. Lambda compute only.</p><table><thead><tr><th>Profile</th><th class="num">Est. $/30d</th><th>Most expensive functions</th></tr></thead><tbody>`+
      rows.map(r=>`<tr><td>${esc(r.profile)}</td><td class="num"><b>${r.cost_30d.toFixed(2)}</b></td><td class="small">${r.top.filter(t=>t.cost_30d>0).slice(0,5).map(t=>`${esc(t.name)} $${t.cost_30d} (${t.invocations_24h} runs/day, ${t.memory} MB, avg ${t.avg_ms} ms)`).join('<br>')||'—'}</td></tr>`).join('')+'</tbody></table>';
  }
}
async function loadApis(){
  const p=new URLSearchParams(); if($('fProfile').value)p.set('profile',$('fProfile').value);
  const r=await getJ('/api/infra/apis?'+p); const firing=r.alarms.filter(a=>a.state==='ALARM');
  $('count').textContent=`${r.apis.length} API stages, ${firing.length} alarms firing`;
  $('apiBody').innerHTML=`<table><thead><tr><th>Profile</th><th>API</th><th>Stage</th><th class="num">Requests</th><th class="num">4xx</th><th class="num">5xx</th><th class="num">p99</th><th>Routes → Lambda</th><th>Flags</th></tr></thead><tbody>`+
    r.apis.map(a=>`<tr><td>${esc(a.profile)}</td><td class="sig">${esc(a.api)}<br><span class="small">${esc(a.kind)}</span></td><td>${esc(a.stage)}</td><td class="num">${a.requests}</td><td class="num">${a.e4}</td>
    <td class="num" style="${a.e5?'color:var(--err);font-weight:700':''}">${a.e5}</td><td class="num">${a.p99_ms!=null?a.p99_ms+' ms':'—'}</td>
    <td class="small sig">${a.routes.slice(0,6).map(x=>esc(x.route)+(x.function?' → '+esc(x.function):'')).join('<br>')}${a.routes.length>6?`<br>+${a.routes.length-6} more`:''}</td><td class="small" style="color:var(--err)">${a.flags.map(esc).join('<br>')}</td></tr>`).join('')
    +(r.apis.length?'':'<tr><td colspan="9" class="empty">No API Gateway APIs found.</td></tr>')+`</tbody></table>
    <h3 style="font-size:14px;margin:18px 0 8px">CloudWatch alarms (${firing.length} firing of ${r.alarms.length})</h3><table><thead><tr><th>State</th><th>Profile</th><th>Alarm</th><th>Metric</th><th>Since</th><th>Reason</th></tr></thead><tbody>`+
    r.alarms.sort((a,b)=>(a.state==='ALARM'?0:1)-(b.state==='ALARM'?0:1)).slice(0,200).map(a=>`<tr><td><span class="chip" style="${a.state==='ALARM'?'border-color:var(--err);color:var(--err)':''}">${esc(a.state)}</span></td><td>${esc(a.profile)}</td><td class="sig">${esc(a.name)}</td><td class="small">${esc(a.metric)} ${esc(Object.values(a.dims).join(' '))}</td><td class="small">${when(a.since)}</td><td class="small">${esc(a.reason)}</td></tr>`).join('')
    +(r.alarms.length?'':'<tr><td colspan="6" class="empty">No CloudWatch alarms.</td></tr>')+'</tbody></table>';
}
async function loadDigest(){
  const p=new URLSearchParams(); if($('fProfile').value)p.set('profile',$('fProfile').value);
  const r=await getJ('/api/digest?'+p); $('count').textContent=`${r.digest.filter(d=>!d.ok).length} clients need attention`;
  $('digBody').innerHTML=r.digest.map(d=>`<div class="ev ${d.ok?'info':'error'}" style="padding:10px 14px"><div class="meta"><b style="font-size:14px">${esc(d.profile)}</b><span>${d.errors_24h} errors · ${d.hidden_24h} hidden errors · ~$${d.cost_24h} Lambda (24h)</span>${d.ok?'<span style="color:var(--ok)">all quiet</span>':''}</div>`+
    d.sections.map(s=>`<div style="margin-top:6px"><b class="small" style="color:var(--fg)">${esc(s.title)}</b><ul style="margin:2px 0 0 18px;padding:0;font-size:13px">${s.items.map(i=>`<li>${esc(i)}</li>`).join('')}</ul></div>`).join('')+'</div>').join('')
    +`<p class="small"><button class="act" id="copyDig">copy as text</button></p>`;
  $('copyDig').onclick=()=>navigator.clipboard.writeText(r.text);
}
async function loadPicker(){
  let m; try{m=await getJ('/api/ai/models')}catch(e){return}
  const box=$('hlPicker'), pulls=Object.entries(m.pulls||{}).map(([n,p])=>`${esc(n)}: ${p.error?'<span style="color:var(--err)">failed — '+esc(p.error)+'</span>':p.done?'<span style="color:var(--ok)">downloaded</span>':esc(p.status)+' '+p.pct+'%'}`).join(' · ');
  if(!box.dataset.built||box.dataset.sig!==m.installed.map(x=>x.name).join(',')+'|'+m.current){
    box.dataset.built=1; box.dataset.sig=m.installed.map(x=>x.name).join(',')+'|'+m.current;
    box.innerHTML=`<div class="row"><b>Local model</b>
      <select id="mpModel">${m.installed.map(x=>`<option value="${esc(x.name)}"${x.name===m.current?' selected':''}>${esc(x.name)} · ${x.size_gb} GB${x.params?' · '+esc(x.params):''}</option>`).join('')||'<option>Ollama not reachable</option>'}</select>
      <label>context <select id="mpCtx">${m.contexts.map(c=>`<option value="${c}"${c===m.num_ctx?' selected':''}>${c/1024}k</option>`).join('')}</select></label>
      <button id="mpGo">Switch</button><span id="mpMsg" class="small"></span></div>
      <div class="row small" style="color:var(--mute)">In use: <b style="color:var(--fg)">${esc(m.current)}</b> (context ${m.num_ctx}, set in ${esc(m.source)}). Both models stay installed; switching takes 10–30 s to load. Compare them in the day-by-day table below.</div>
      <div class="row"><input id="mpPull" placeholder="model to download, e.g. qwen3:30b-a3b" style="min-width:260px"><button id="mpPullGo">Download</button><span id="mpPulls" class="small"></span></div>`;
    $('mpGo').onclick=async()=>{$('mpMsg').textContent='switching…';const r=await getJ('/api/ai/model?'+new URLSearchParams({name:$('mpModel').value,num_ctx:$('mpCtx').value}));$('mpMsg').textContent=r.error||r.message;box.dataset.sig='';setTimeout(()=>{window._hlForce=true;refresh(null,true)},3000)};
    $('mpPullGo').onclick=async()=>{const n=$('mpPull').value.trim();if(!n)return;const r=await getJ('/api/ai/pull?name='+encodeURIComponent(n));$('mpPulls').textContent=r.error||r.message};
  }
  if(pulls&&$('mpPulls'))$('mpPulls').innerHTML=pulls;
}
async function loadHealth(){
  loadPicker();
  const s=await getJ('/api/health'+(window._hlForce?'?force=1':'')); window._hlForce=false;
  const f=(v,suf='')=>v==null||v===''?'—':v+suf, k=n=>n>=1000?(n/1000).toFixed(n>=10000?0:1)+'k':String(n||0);
  const SEV={bad:'--err',warn:'--sus',info:'--acc',ok:'--ok'};
  const todo=s.recommendations.filter(r=>r.sev==='bad'||r.sev==='warn').length;
  $('count').textContent=todo?`${todo} thing(s) to improve`:'all within targets'; $('n-health').textContent=todo||'';
  const m=s.model, rt=m.runtime||{}, q=m.queue||{};
  const sec=(t,body)=>`<h3 style="font-size:14px;margin:18px 0 6px">${t}</h3>`+body;
  const tbl=(head,rows)=>`<div style="overflow-x:auto"><table><thead><tr>${head.map(h=>`<th${h.startsWith('#')?' class="num"':''}>${esc(h.replace(/^#/,''))}</th>`).join('')}</tr></thead><tbody>${rows.join('')||`<tr><td colspan="${head.length}" class="empty" style="padding:12px">nothing yet</td></tr>`}</tbody></table></div>`;
  const bar=(p,c)=>p==null?'—':`<span style="display:inline-block;width:60px;height:6px;background:var(--line);border-radius:3px;vertical-align:middle;margin-right:6px"><span style="display:block;height:100%;width:${Math.max(0,Math.min(100,p))}%;background:var(${c||'--acc'});border-radius:3px"></span></span>${p}%`;
  let h=sec('What to improve next',s.recommendations.map(r=>`<div class="ev" style="border-left-color:var(${SEV[r.sev]});padding:7px 12px"><div class="meta"><b style="color:var(${SEV[r.sev]})">${esc(r.sev.toUpperCase())}</b><span>${esc(r.area)}</span></div><div>${esc(r.title)}</div>${r.fix?`<div class="small" style="color:var(--mute)">→ ${esc(r.fix)}</div>`:''}</div>`).join(''));
  const lo=(rt.loaded||[]).map(x=>`${esc(x.name)}: <b style="color:var(${x.gpu_pct>=98?'--ok':'--err'})">${f(x.gpu_pct,'%')} on GPU</b> (${x.vram_gb}/${x.size_gb} GB), context ${f(x.context)}`).join('<br>')||'nothing loaded right now';
  h+=sec('Tower / local model',`<div class="ev info" style="padding:8px 12px"><div><b>${esc(m.name)}</b> — ${m.ready?'<span style="color:var(--ok)">ready</span>':esc(m.detail)} · Ollama ${esc(rt.version||'?')} · num_ctx ${m.num_ctx} · parallel ${m.parallel} · queue: ${q.running||0} running, ${q.waiting_claude||0} waiting (Claude), ${q.waiting_triage||0} waiting (triage)</div><div class="small">${lo}</div></div>`);
  h+=tbl(['Window','#Calls','#Failed','#Avg / p95','#Tok/s out','#Tok/s in','#Wait p95 Claude / triage','#Input cut','#Answer cut','#Bad JSON','#Reloads'],['1h','24h','7d'].map(w=>{const a=s.llm[w]||{};return a.calls?`<tr><td>${w}</td><td class="num">${a.calls}</td><td class="num">${a.error_pct}%</td><td class="num">${a.avg_s}s / ${a.p95_s}s</td><td class="num">${f(a.gen_tps)}</td><td class="num">${f(a.prompt_tps)}</td><td class="num">${a.wait_p95_s}s / ${a.wait_bg_p95_s}s</td><td class="num">${a.truncated_pct}%</td><td class="num">${a.cut_off_pct}%</td><td class="num">${a.json_fail_pct}%</td><td class="num">${a.reloads}</td></tr>`:`<tr><td>${w}</td><td colspan="10" class="small">no calls</td></tr>`}));
  const cp=s.claude_plan;
  if(cp){const e=cp.estimate||{}, w=cp.week, pv=$('cpPct')?$('cpPct').value:'', pd=$('cpDay')?+$('cpDay').value:(cp.reset_weekday==null?-1:cp.reset_weekday), ph=$('cpHour')?+$('cpHour').value:cp.reset_hour, DN=['Mon','Tue','Wed','Thu','Fri','Sat','Sun'];
    const usd=v=>'$'+(v||0).toFixed(2), mt=n=>n>=1e6?(n/1e6).toFixed(1)+'M':k(n);
    const est=e.pct_now!=null?`<div style="margin-top:4px">Estimated <b style="color:var(${e.pct_now>=80?'--err':e.pct_now>=60?'--sus':'--ok'})">${e.pct_now}%</b> used now ${bar(Math.min(100,Math.round(e.pct_now)),e.pct_now>=80?'--err':'--acc')} · you entered ${e.mark_pct}% at ${when(e.mark_at)} · pace ~${e.rate_pct_per_day}%/day${e.pct_at_reset!=null?` · ~<b>${e.pct_at_reset}%</b> by the reset`:''}${e.hits_100_at&&(!cp.reset_at||e.hits_100_at<cp.reset_at)?` · <b style="color:var(--err)">runs out ${when(e.hits_100_at)}</b>`:''}</div>`
      :`<div class="small" style="margin-top:4px">${esc(e.note||'Enter the % from claude.ai → Settings → Usage to see an estimate and when you\'d hit 100%.')}</div>`;
    h+=sec('Claude plan (all models)',`<div class="ev info" style="padding:8px 12px">
      <div>Plan % now (claude.ai → Settings → Usage, weekly "all models"): <input id="cpPct" type="number" min="0" max="100" step="1" value="${esc(pv)}" style="width:64px">
      · weekly reset <select id="cpDay"><option value="-1">not set (rolling 7 days)</option>${DN.map((d,i)=>`<option value="${i}"${pd===i?' selected':''}>${d}</option>`).join('')}</select>
      <select id="cpHour">${[...Array(24).keys()].map(x=>`<option value="${x}"${ph===x?' selected':''}>${String(x).padStart(2,'0')}:00</option>`).join('')}</select>
      <button class="act" id="cpSave">save</button> <span id="cpMsg" class="small"></span></div>
      <div style="margin-top:6px">${cp.reset_at?`Week ${when(cp.week_start)} → reset ${when(cp.reset_at)}`:'Last 7 days'}: <b>${w.msgs}</b> replies · <b>${mt(w.tokens)}</b> tokens (${mt(w.cr)} re-read, ${mt(w.cw)} written to cache, ${mt(w.inp)} new in, ${mt(w.out)} out) · <b>~${usd(w.usd)}</b> API-equivalent · today ~${usd(cp.today.usd)} · sub-agents ${cp.subagents_pct}%</div>${est}
      <div class="small" style="color:var(--mute);margin-top:4px">${esc(cp.note)} Computers: ${Object.entries(cp.hosts||{}).map(([h2,t2])=>`${esc(h2)} (last ${when(t2)})`).join(', ')||'none yet'}.${cp.last_error?' Error: '+esc(cp.last_error):''}</div></div>`)
      +tbl(['Model','#Replies','#Tokens','#Re-read','#Out','#API-eq. $','#Share'],cp.by_model.map(x=>`<tr><td>${esc(x.name)}</td><td class="num">${x.msgs}</td><td class="num">${mt(x.tokens)}</td><td class="num">${mt(x.cr)}</td><td class="num">${mt(x.out)}</td><td class="num">${usd(x.usd)}</td><td class="num">${bar(x.share_pct)}</td></tr>`))
      +tbl(['Biggest sessions this week','Where','Models','#Replies','#Avg context','#API-eq. $','#Share','Active'],cp.sessions.map(x=>`<tr><td>${esc(x.project)} <span class="small" style="color:var(--mute)">${esc(x.session)}</span></td><td class="small">${esc(x.source)} · ${esc(x.host)}</td><td class="small">${esc(x.models.join(', '))}</td><td class="num">${x.msgs}</td><td class="num">${mt(x.avg_context)}</td><td class="num">${usd(x.usd)}</td><td class="num">${bar(x.share_pct,x.share_pct>=25?'--sus':'--acc')}</td><td class="small">${when(x.first)} → ${when(x.last)}</td></tr>`))
      +tbl(['Where','#Replies','#Tokens','#API-eq. $','#Share'],cp.by_source.map(x=>`<tr><td>${esc(x.name)}</td><td class="num">${x.msgs}</td><td class="num">${mt(x.tokens)}</td><td class="num">${usd(x.usd)}</td><td class="num">${bar(x.share_pct)}</td></tr>`))
      +tbl(['Project','#Replies','#Tokens','#API-eq. $','#Share'],cp.by_project.map(x=>`<tr><td>${esc(x.name)}</td><td class="num">${x.msgs}</td><td class="num">${mt(x.tokens)}</td><td class="num">${usd(x.usd)}</td><td class="num">${bar(x.share_pct)}</td></tr>`))
      +tbl(['Day','#Replies','#Tokens','#Re-read','#API-eq. $','By model'],cp.days.slice().reverse().map(d=>`<tr><td>${esc(d.day)}</td><td class="num">${d.msgs}</td><td class="num">${mt(d.tokens)}</td><td class="num">${mt(d.cr)}</td><td class="num">${usd(d.usd)}</td><td class="small">${Object.entries(d.by_model).map(([m2,v])=>`${esc(m2)} ${usd(v)}`).join(' · ')}</td></tr>`));}
  try{const cx=await getJ('/api/context/status'), cu=await getJ('/api/context/unsorted?limit=30');
    if(!cx.error){const lr=cx.last_run||{};
      h+=sec('Client context archive (mail + meetings)',`<div class="ev info" style="padding:8px 12px"><div>${cx.enabled?'On':'<b>Off</b> (needs intake on)'} · ${cx.busy?'<b>running</b> '+esc(cx.progress||''):'idle'} · backfill ${cx.backfill_done?'done ('+esc(cx.backfill_done)+' days)':'not done yet'} · last run ${lr.at?when(lr.at)+` (${lr.emails} threads, ${lr.meetings} meetings)`:'—'} · ${cx.rules} matching rules <button class="act" id="cxRun">run now</button></div>
        <div class="small" style="color:var(--mute);margin-top:4px">Files: &lt;client repo&gt;\\_context (git-ignored) under ${esc(cx.root)}. Claude asks the tower (project_context) instead of reading them.${cx.last_error?' <span style="color:var(--err)">Error: '+esc(cx.last_error)+'</span>':''}</div></div>`)
      +tbl(['Client','#Email threads','#Meetings','Newest','Brief'],(cx.clients||[]).map(x=>`<tr><td>${esc(x.client)}</td><td class="num">${x.emails}</td><td class="num">${x.meetings}</td><td class="small">${when(x.newest)}</td><td class="small">${x.client==='(unsorted)'?'—':(x.summary_stale?'<span style="color:var(--sus)">stale: '+esc(x.summary_stale)+'</span>':'ok')}</td></tr>`))
      +((cu.items||[]).length?`<p class="small" style="margin-top:8px"><b>Unsorted</b> — pick the client and move; it learns the sender's domain (or address, for gmail.com etc.) for next time.</p>`
        +tbl(['When','Kind','Subject','People','Why unsorted','Move to'],cu.items.map(x=>`<tr><td class="small">${when(x.last)}</td><td>${esc(x.kind)}</td><td>${esc(x.subject)}</td><td class="small">${esc((x.people||'').slice(0,120))}</td><td class="small">${esc(x.why)}</td><td><select class="cxSel" data-id="${esc(x.id)}"><option value="">—</option>${(cu.clients||[]).map(c=>`<option>${esc(c)}</option>`).join('')}</select> <button class="act cxMove" data-id="${esc(x.id)}">move</button></td></tr>`)):'');}}catch(e){}
  const ov=s.overview||[], cl=s.claude;
  if(ov.length) h+=sec('AI usage overview',tbl(['Who','#Calls today','#Tokens today','#Tokens 7d','#Est. $ today','#Est. $ 7d'],ov.map(o=>`<tr><td>${esc(o.who)}</td><td class="num">${o.calls_today}</td><td class="num">${k(o.today)}</td><td class="num">${k(o.d7)}</td><td class="num">${o.usd_today==null?'—':'$'+o.usd_today.toFixed(3)}</td><td class="num">${o.usd_7d==null?'—':'$'+o.usd_7d.toFixed(3)}</td></tr>`))+`<p class="small" style="color:var(--mute)">Local = free (your GPU). Cloud $ = estimate from Ollama prices. Claude = tokens the connector sent to Claude (no $ — plan usage isn't available by API).</p>`);
  if(cl){h+=sec('Claude usage (via the connector)',`<div class="ev info" style="padding:8px 12px"><div>Today <b>${cl.today.calls}</b> calls · <b>~${k(cl.today.tokens)}</b> tokens · 7d ${cl.d7.calls} calls · ~${k(cl.d7.tokens)} tokens (avg ~${k(cl.d7.avg_tokens)}/call) · 14d ~${k(cl.d14.tokens)}</div><div class="small" style="color:var(--mute);margin-top:4px">${esc(cl.note)}</div></div>`)
    +tbl(['Tool (7d)','#Calls','#Tokens to Claude','#Share','#Avg tokens/call','#Avg time','#Errors'],(cl.by_tool||[]).map(x=>`<tr><td>${esc(x.tool)}</td><td class="num">${x.calls}</td><td class="num">~${k(x.tokens)}</td><td class="num">${bar(x.share_pct,x.share_pct>40?'--sus':'--acc')}</td><td class="num">~${k(x.avg_tokens)}</td><td class="num">${x.avg_s}s</td><td class="num">${x.errors}</td></tr>`))
    +tbl(['Day','#Calls','#Tokens to Claude','#Avg/call','#Errors'],(cl.daily||[]).map(d=>`<tr><td>${d.day}</td><td class="num">${d.calls}</td><td class="num">~${k(d.tokens)}</td><td class="num">~${k(d.avg_tokens)}</td><td class="num">${d.errors}</td></tr>`));}
  const c=s.cloud||{};
  if(c.enabled){const T=c.today,C=c.cycle,usd=v=>'$'+(v||0).toFixed(v>=1?2:3),L=c.live||{},a=c.calls_24h||{};
    h+=sec(`Cloud model (Ollama Pro) — ${esc(c.model)}`,`<div class="ev info" style="padding:8px 12px"><div>Billing cycle ${esc(c.cycle_start)} → ${esc(c.cycle_end)} (day ${Math.floor(c.days_elapsed)} of ${c.cycle_days}) · <b>${usd(C.usd)}</b> of $${c.credit_usd.toFixed(0)} credit used ${bar(c.credit_used_pct,c.credit_used_pct>=80?'--err':c.credit_used_pct>=50?'--sus':'--ok')} · heading for <b>${usd(c.projected_usd)}</b></div><div class="small" style="margin-top:4px">Today: ${T.calls} calls · ${k(T.tok_in)} tokens in / ${k(T.tok_out)} out · ${usd(T.usd)} · daily cap ${bar(c.cap_used_pct,c.cap_used_pct>=80?'--sus':'--ok')} · 24h: avg ${f(a.avg_s,'s')} / p95 ${f(a.p95_s,'s')} · fallbacks to local ${c.fallbacks_24h} (${c.fallback_pct_24h}%) · cloud share ${c.cloud_share_pct_24h}% of model calls · queue ${(L.queue||{}).running||0} running${L.last_error?` · <span style="color:var(--sus)">last error: ${esc(L.last_error)}</span>`:''}</div><div class="small" style="color:var(--mute);margin-top:4px">$ are estimates from the dashboard's own calls × ollama.com prices; other Ollama use (CLI, other apps) only shows at ollama.com/settings.</div></div>`)
      +tbl(['Kind (7d)','#Calls','#Errors','#Tokens in / out','#Tokens per call','#Avg time','#Est. $'],(c.by_kind||[]).map(x=>`<tr><td>${esc(x.kind)}</td><td class="num">${x.calls}</td><td class="num">${x.errors}</td><td class="num">${k(x.tok_in)} / ${k(x.tok_out)}</td><td class="num">${k(x.tok_per_call)}</td><td class="num">${x.avg_s}s</td><td class="num">${usd(x.usd)}</td></tr>`))
      +tbl(['Day','#Calls','#Errors','#Tokens in','#Tokens out','#Est. $'],(c.daily||[]).map(d=>`<tr><td>${d.day}</td><td class="num">${d.calls}</td><td class="num">${d.errors}</td><td class="num">${k(d.tok_in)}</td><td class="num">${k(d.tok_out)}</td><td class="num">${usd(d.usd)}</td></tr>`));
  } else h+=sec('Cloud model (Ollama Pro)','<p class="small">Off — set cloud_llm.enabled in config.json to send deep work (fix briefs, reads, summaries) to the cloud.</p>');
  h+=sec('Model comparison (7 days) — keep the one with fewer "unclear" answers if its speed is acceptable',tbl(['Model','#Calls','#Tok/s out','#Tok/s in','#Avg / p95','#Claude wait p95','#Triaged','#Unclear','#Claims not backed','#On GPU'],(s.by_model||[]).map(m=>`<tr><td>${esc(m.model)}${m.in_use?' <span class="chip" style="color:var(--ok);border-color:var(--ok)">in use</span>':''}</td><td class="num">${m.calls||0}</td><td class="num">${f(m.gen_tps)}</td><td class="num">${f(m.prompt_tps)}</td><td class="num">${m.calls?m.avg_s+'s / '+m.p95_s+'s':'—'}</td><td class="num">${m.calls?m.wait_p95_s+'s':'—'}</td><td class="num">${m.triaged}</td><td class="num">${m.triaged?m.unclear_pct+'%':'—'}</td><td class="num">${m.triaged?m.downgraded_pct+'%':'—'}</td><td class="num">${f(m.gpu_pct,'%')}</td></tr>`)));
  h+=sec('By kind (24h)',tbl(['Kind','#Calls','#Failed','#Avg / p95','#Tok/s out','#Tokens in / out','#Input cut','#Answer cut'],s.by_kind.map(a=>`<tr><td>${esc(a.kind)}</td><td class="num">${a.calls}</td><td class="num">${a.error_pct}%</td><td class="num">${a.avg_s}s / ${a.p95_s}s</td><td class="num">${f(a.gen_tps)}</td><td class="num">${k(a.tokens_in)} / ${k(a.tokens_out)}</td><td class="num">${a.truncated_pct}%</td><td class="num">${a.cut_off_pct}%</td></tr>`)));
  const t24=s.triage['24h'], t7=s.triage['7d'];
  const vs=t=>Object.entries(t.verdicts).map(([v,n])=>`${esc(v)} ${n}`).join(' · ')||'—';
  h+=sec('Triage quality',tbl(['Window','#Triaged','Verdicts','#Unclear','#Claims not backed by lines','#Quote not found'],[['today',t24],['7d',t7]].map(([w,t])=>`<tr><td>${w}</td><td class="num">${t.triaged}</td><td class="small">${vs(t)}</td><td class="num">${bar(t.unclear_pct,t.unclear_pct>40?'--sus':'--ok')}</td><td class="num">${t.downgraded_pct}%</td><td class="num">${t.evidence_dropped_pct}%</td></tr>`))
    +`<p class="small">Backlog: <b>${f(s.triage.backlog)}</b> patterns waiting · ${s.triage.done_session} triaged since start${s.triage.last_error?` · <span style="color:var(--sus)">${esc(s.triage.last_error)}</span>`:''} · Cache: today ${s.cache['24h'].hit_pct}% hits (${s.cache['24h'].hits}/${s.cache['24h'].hits+s.cache['24h'].misses}), 7d ${s.cache['7d'].hit_pct}%</p>`);
  h+=sec('Day by day (compare before / after a settings change)',tbl(['Day','#Model calls','#Failed','#Tok/s','#p95','#Claude wait p95','#Input cut','#Triaged','#Unclear','#Cache hits','#Tower read','#Claude got','#Saved','Settings that day'],s.daily.slice().reverse().filter(d=>d.calls||d.claude_received||d.triaged||d.tower_read).map(d=>`<tr><td style="white-space:nowrap">${d.day}</td><td class="num">${d.calls}</td><td class="num">${f(d.error_pct,'%')}</td><td class="num">${f(d.gen_tps)}</td><td class="num">${f(d.p95_s,'s')}</td><td class="num">${f(d.wait_p95_s,'s')}</td><td class="num">${f(d.truncated_pct,'%')}</td><td class="num">${d.triaged}</td><td class="num">${d.triaged?d.unclear_pct+'%':'—'}</td><td class="num">${d.cache_hit_pct}%</td><td class="num">${k(d.tower_read)}</td><td class="num">${k(d.claude_received)}</td><td class="num">${d.saved_pct==null?'—':bar(d.saved_pct,'--ok')}</td><td class="small">${esc(d.settings)}</td></tr>`)));
  h+=sec('Claude connector tools',tbl(['Tool','Window','#Calls','#Avg / p95 time','#Avg tokens to Claude','#Max','#Errors','Last error'],s.tools.sort((a,b)=>b.calls*b.avg_chars-a.calls*a.avg_chars).map(t=>`<tr><td>${esc(t.tool)}</td><td>${t.window}</td><td class="num">${t.calls}</td><td class="num">${(t.avg_ms/1000).toFixed(1)}s / ${(t.p95_ms/1000).toFixed(1)}s</td><td class="num">~${k(Math.round(t.avg_chars/4))}</td><td class="num">~${k(Math.round(t.max_chars/4))}</td><td class="num" style="${t.errors?'color:var(--err)':''}">${t.errors}</td><td class="small">${esc(t.last_error||'')}</td></tr>`))
    +`<p class="small">7 days: tower read ~${k(s.savings.local_read)} tokens · Claude received ~${k(s.savings.claude_received)} from ${s.savings.claude_calls} calls · ~${s.savings.saved_pct}% of the reading done on the tower. Time and errors are recorded once the connector is restarted with this version.</p>`);
  const d=s.drain||{};
  const on=d.mode==='on';
  h+=sec(on?'Drain3 grouping (on)':'Drain3 shadow grouping',!d.available?`<p class="small">${esc(d.error||'off')}</p>`:
    (on?`<p class="small">Patterns are Drain3 templates. Last 24h: <b>${d.patterns}</b> raw patterns shown as <b>${d.drain_clusters}</b> (−${d.reduction_pct}%) · ${d.renamed} renamed at start. ${d.avg_us!=null?`Cost ~${d.avg_us} µs per new pattern.`:''} Different error types and HTTP codes (429 vs 500) are never merged. Undo: set grouping.drain3 to "shadow" (new lines group the old way).</p>`
    :`<p class="small">Last 24h: today's grouping has <b>${d.patterns}</b> patterns (errors, hidden errors, warnings); Drain3 would make <b>${d.drain_clusters}</b> (−${d.reduction_pct}%). ${d.avg_us!=null?`Cost ~${d.avg_us} µs per new pattern.`:''} ${d.seeded?'':'(still loading the last 24h…)'} Nothing in the feed changes — this only measures.</p>`)
    +tbl(['Profile','#Patterns','#Drain3 clusters','#Fewer'],(d.per_profile||[]).slice(0,20).map(x=>`<tr><td>${esc(x.profile)}</td><td class="num">${x.patterns}</td><td class="num">${x.clusters}</td><td class="num">${x.reduction_pct}%</td></tr>`))
    +`<p class="small" style="margin-top:8px"><b>${on?'Merged patterns':'Merge candidates'}</b> — ${on?'raw patterns now shown as one.':'patterns Drain3 sees as one. If these really are the same problem, switching grouping is worth it; if they\'re different problems, it isn\'t.'}</p>`
    +tbl(['Profile','#Patterns','#Lines','Drain3 template','Today\'s patterns'],(d.merge_candidates||[]).map(x=>`<tr><td>${esc(x.profile)}</td><td class="num">${x.patterns}</td><td class="num">${x.lines}</td><td class="sig">${esc(x.template)}</td><td class="small">${x.examples.map(esc).join('<br>')}</td></tr>`)));
  const LV={error:'--err',warning:'--sus',info:'--mute'};
  h+=sec(`System log <span class="small" style="font-weight:400">(24h: ${s.events_24h.error||0} errors, ${s.events_24h.warning||0} warnings${s.db_mb!=null?` · errors.db ${s.db_mb} MB`:''}) <button class="act" id="hlRefresh">refresh now</button></span>`,
    tbl(['Last seen','Level','Source','What','#Times','Message'],s.events.map(e=>`<tr><td class="small">${when(e.last_at)}</td><td><span class="chip" style="border-color:var(${LV[e.level]||'--mute'});color:var(${LV[e.level]||'--mute'})">${esc(e.level)}</span></td><td>${esc(e.source)}</td><td class="small">${esc(e.kind)}</td><td class="num">${e.n}</td><td class="small" style="white-space:pre-wrap;word-break:break-word">${esc(e.message.slice(0,600))}</td></tr>`)));
  $('hlBody').innerHTML=h;
  $('hlRefresh').onclick=()=>{window._hlForce=true;refresh(null,true)};
  if($('cxRun'))$('cxRun').onclick=async()=>{const r=await getJ('/api/context/run');$('cxRun').textContent=r.error||'started';};
  document.querySelectorAll('.cxMove').forEach(btn=>btn.onclick=async()=>{const sel=document.querySelector(`.cxSel[data-id="${btn.dataset.id}"]`);if(!sel||!sel.value)return;btn.textContent='moving…';const r=await getJ('/api/context/move?'+new URLSearchParams({id:btn.dataset.id,client:sel.value}));btn.textContent=r.error?'error':'moved';if(r.error){btn.title=r.error;sel.title=r.error;}window._hlForce=true;setTimeout(()=>refresh(null,true),300)});
  if($('cpSave'))$('cpSave').onclick=async()=>{const r=await getJ('/api/claude_plan/mark?'+new URLSearchParams({pct:$('cpPct').value,reset_weekday:$('cpDay').value,reset_hour:$('cpHour').value}));$('cpMsg').textContent=r.error||'saved';if(!r.error){$('cpPct').value='';window._hlForce=true;setTimeout(()=>refresh(null,true),300)}};
}
function chg(cur,prev){
  if(prev==null)return '<span class="chg">—</span>';
  if(!prev&&!cur)return '<span class="chg">same</span>';
  if(!prev)return `<span class="chg up">new (was 0)</span>`;
  const p=Math.round(100*(cur-prev)/prev); const cls=p>=20&&cur-prev>2?'up':p<=-20&&prev-cur>2?'down':'';
  return `<span class="chg ${cls}" title="previous period: ${prev}">${p>0?'▲ +':p<0?'▼ ':''}${p}% vs ${prev}</span>`;
}
function winTable(w){
  if(!w)return '';
  const cols=['1h','6h','24h'];
  return `<table class="win"><tr><th></th>${cols.map(k=>`<th style="text-align:right">last ${k}</th>`).join('')}</tr>
   <tr><th>Errors</th>${cols.map(k=>`<td><b>${w[k].errors}</b>${chg(w[k].errors,w[k].prev_errors)}</td>`).join('')}</tr>
   <tr><th>Hidden</th>${cols.map(k=>`<td><b>${w[k].hidden}</b>${chg(w[k].hidden,w[k].prev_hidden)}</td>`).join('')}</tr></table>`;
}
function depList(ds){
  if(!ds||!ds.length)return '';
  const V={fixed:'--ok',better:'--ok',clean:'--ok','no change':'--mute','too early':'--mute','before not loaded':'--mute',worse:'--err','new errors':'--err'};
  const r=(x,per)=>per==='invocation'?(100*x).toFixed(1)+'%/run':x.toFixed(1)+'/h';
  return `<div class="deps"><div style="border:0;color:var(--mute)">Deploys in the last 24h (errors+hidden, ${ds[0].window_hours}h before vs after)</div>`+ds.map(d=>`<div title="${esc(d.label||'')}"><span class="fn">${esc(d.function)}</span><span class="small">${ago(d.at)}</span>
    <span class="small">${d.before_loaded?`${r(d.rate_before,d.rate_per)} → ${r(d.rate_after,d.rate_per)}`:''}</span>
    <span style="color:var(${V[d.verdict]||'--mute'});font-weight:600">${esc(d.verdict)}</span></div>`).join('')+'</div>';
}
const PRIO_OPTS=[['high','★ Priority'],['normal','Normal'],['on_demand','On demand']];
const prioSel=(p,cur)=>`<select class="prio" data-p="${esc(p)}" title="Priority: starred projects come first everywhere and are triaged first; on-demand projects aren't loaded until you open them">${PRIO_OPTS.map(([v,l])=>`<option value="${v}"${v===cur?' selected':''}>${l}</option>`).join('')}</select>`;
let PRIO={};
async function loadPrefs(){try{const r=await getJ('/api/prefs');PRIO={};r.profiles.forEach(x=>PRIO[x.profile]=x);updateProfiles(true)}catch(e){}}
function bindPrio(root){root.querySelectorAll('select.prio').forEach(sel=>{sel.onclick=e=>e.stopPropagation();sel.onchange=async()=>{await getJ('/api/prefs/set?'+new URLSearchParams({profile:sel.dataset.p,priority:sel.value}));await loadPrefs();refresh(null,true)}})}
// ---------------------------------------------------------------- tasks (tasks.db)
let taskRows=[], taskOpen=new Set(), taskEdit=null, taskClient=null, tqTimer=null;
const TST={open:'open',in_progress:'in progress',waiting:'waiting',done:'done',proposed:'proposed',dismissed:'dismissed'};
async function loadIntake(){
  const [st,pr]=await Promise.all([getJ('/api/tasks/intake').catch(()=>({})),getJ('/api/tasks?status=proposed').catch(()=>({items:[]}))]);
  const last=(st.runs||[])[0], warn=[];
  if(st.enabled===false)warn.push('off (set intake.enabled in config.json)');
  if(st.enabled&&!st.gmail)warn.push('Gmail not signed in');
  if(st.enabled&&!st.fireflies)warn.push('no Fireflies key');
  $('tIntake').innerHTML=`📬 <b>Daily intake</b> ${st.run_at?'at '+esc(st.run_at):''} — `+(st.busy?'running now…':last?`last: ${esc(last.day)} → ${last.emails} emails, ${last.meetings} meetings, <b>${last.added}</b> proposed${last.error?` <span style="color:var(--err)">(${esc(last.error)})</span>`:''}`:'not run yet')
    +(warn.length?` · <span style="color:var(--sus)">${esc(warn.join(', '))}</span>`:'')+` · <a id="tIntakeRun">run now</a> · <a id="tUpdRun" title="Draft this week's client update emails (starred clients) as proposed tasks">draft weekly client updates</a>`;
  $('tUpdRun').onclick=async()=>{$('tUpdRun').textContent='drafting… (1-2 min)';await getJ('/api/tasks/updates/run');setTimeout(loadTasks,60000)};
  $('tIntakeRun').onclick=async()=>{$('tIntakeRun').textContent='starting…';await getJ('/api/tasks/intake/run');setTimeout(loadTasks,4000)};
  if(st.busy)setTimeout(loadTasks,8000);
  const items=pr.items||[];
  $('tProposed').innerHTML=items.length?`<div class="ev info" style="padding:8px 12px;margin-bottom:10px"><b>Proposed (${items.length}) - from mail, meetings and weekly updates</b> <button class="act" id="tAccAll">accept all</button>
    ${items.map(t=>`<div style="border-top:1px solid var(--line);padding:6px 0" data-pid="${t.id}"><button class="act" data-pa="open">accept</button><button class="act" data-pa="dismissed">dismiss</button>
     <b>${esc(t.title)}</b>${t.client?` · ${esc(t.client)}`:''}${t.due?` · due ${esc(t.due)}`:''}${t.priority==='high'?' · <span style="color:var(--err)">high</span>':''} <span class="small" style="color:var(--mute)">${esc(t.source||'')}${t.requester?' from '+esc(t.requester):''}</span>
     <div class="small">${esc(t.request||'')}${t.reason?` <i>— ${esc(t.reason)}</i>`:''}${(t.links||[]).map(l=>` <a href="${esc(l)}" target="_blank" rel="noopener">open ↗</a>`).join('')}</div>${t.notes?`<details class="small"><summary>draft</summary><div style="white-space:pre-wrap">${esc(t.notes)}</div><button class="act" data-copy="${t.id}">copy draft</button></details>`:''}</div>`).join('')}</div>`:'';
  $('tProposed').querySelectorAll('[data-copy]').forEach(b=>b.onclick=()=>{const t=items.find(x=>x.id==b.dataset.copy);navigator.clipboard.writeText((t.notes||'').replace(/^Draft[^\n]*\n/,''));b.textContent='copied ✓'});
  $('tProposed').querySelectorAll('[data-pa]').forEach(b=>b.onclick=async()=>{await postJ('/api/tasks/update',{id:+b.closest('[data-pid]').dataset.pid,status:b.dataset.pa});loadTasks()});
  const aa=$('tAccAll'); if(aa)aa.onclick=async()=>{for(const t of items)await postJ('/api/tasks/update',{id:t.id,status:'open'});loadTasks()};
}
const postJ=async(u,b)=>(await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)})).json();
const todayStr=()=>new Date().toLocaleDateString('sv');
const tSel=(k,v,opts,lab)=>`<select class="tsel" data-k="${k}" style="font-size:12px;padding:1px 4px">${opts.map(o=>`<option value="${o}"${o===v?' selected':''}>${esc(lab?lab[o]:o)}</option>`).join('')}</select>`;
const tDetail=t=>`<div style="padding:6px 4px;font-size:13px;line-height:1.5">${t.request?`<div style="white-space:pre-wrap"><b>Request:</b> ${esc(t.request)}</div>`:''}${t.reason?`<div style="white-space:pre-wrap"><b>Why:</b> ${esc(t.reason)}</div>`:''}${(t.links||[]).length?`<div><b>Links:</b> ${t.links.map(l=>`<a href="${esc(l)}" target="_blank" rel="noopener">${esc(l.length>70?l.slice(0,70)+'…':l)}</a>`).join(' · ')}</div>`:''}${t.notes?`<div style="white-space:pre-wrap"><b>Notes:</b> ${esc(t.notes)}</div>`:''}${t.error_ref?`<div class="small">Error pattern: ${esc(t.error_ref)}</div>`:''}<div class="small" style="color:var(--mute)">#${t.id} · ${esc(t.source||'manual')} · added ${ago(t.created)}${t.done_at?' · done '+ago(t.done_at):''}</div></div>`;
async function loadTasks(){
  loadIntake();
  const cur=taskClient!=null?taskClient:$('tClient').value; taskClient=null;
  const p=new URLSearchParams({status:$('tStatus').value,client:cur,q:$('tQ').value.trim()});
  const [r,cl]=await Promise.all([getJ('/api/tasks?'+p),getJ('/api/tasks/clients')]);
  if(r.error){$('tBody').innerHTML=`<div class="empty">${esc(r.error)}</div>`;return}
  taskRows=r.items;
  const names=[...new Set([...cl,...[...$('fProfile').options].map(o=>o.value).filter(Boolean),...(cur?[cur]:[])])].sort();
  $('tClient').innerHTML='<option value="">All clients</option>'+names.map(n=>`<option${n===cur?' selected':''}>${esc(n)}</option>`).join('');
  $('tClients').innerHTML=names.map(n=>`<option value="${esc(n)}">`).join('');
  const td=todayStr(), nd=taskRows.filter(t=>t.status!=='done'), od=nd.filter(t=>t.due&&t.due<td).length;
  $('count').textContent=`${nd.length} not done${od?` · ${od} overdue`:''}`; $('n-tasks').textContent=r.open_total||'';
  $('tBody').innerHTML=taskRows.length?`<div style="overflow-x:auto"><table><thead><tr><th>Task</th><th>Client</th><th>Due</th><th>Priority</th><th>Status</th><th>Updated</th><th></th></tr></thead><tbody>${taskRows.map(t=>{
    const over=t.status!=='done'&&t.due&&t.due<td;
    return `<tr class="click" data-id="${t.id}" style="${t.status==='done'?'opacity:.55':''}"><td>${t.priority==='high'?'<span style="color:var(--err)">● </span>':''}<b>${esc(t.title)}</b>${t.requester?`<div class="small" style="color:var(--mute)">from ${esc(t.requester)}</div>`:''}</td>
    <td>${esc(t.client||'—')}</td><td style="white-space:nowrap${over?';color:var(--err)':''}">${esc(t.due||'—')}${over?' overdue':''}</td>
    <td>${tSel('priority',t.priority,['high','normal','low'])}</td><td>${tSel('status',t.status,Object.keys(TST),TST)}</td>
    <td class="small" style="white-space:nowrap">${ago(t.updated)}</td>
    <td style="white-space:nowrap"><button class="act" data-a="edit">edit</button><button class="act" data-a="del">delete</button></td></tr>
    <tr class="run-lines${taskOpen.has(t.id)?' on':''}" data-for="${t.id}"><td colspan="7">${tDetail(t)}</td></tr>`}).join('')}</tbody></table></div>`
    :'<div class="empty">No tasks here. Add one with "+ Add task", or ask Claude: "look at my emails from the last 2 days and add the tasks to the dashboard".</div>';
  $('tBody').querySelectorAll('tr.click').forEach(tr=>{const id=+tr.dataset.id;
    tr.onclick=e=>{if(e.target.closest('select,button,a'))return; taskOpen.has(id)?taskOpen.delete(id):taskOpen.add(id); $('tBody').querySelector(`tr[data-for="${id}"]`).classList.toggle('on')};
    tr.querySelectorAll('select.tsel').forEach(s=>s.onchange=async()=>{await postJ('/api/tasks/update',{id,[s.dataset.k]:s.value}); loadTasks()});
    tr.querySelectorAll('.act').forEach(b=>b.onclick=async e=>{e.stopPropagation();
      if(b.dataset.a==='edit')return taskForm(taskRows.find(t=>t.id===id));
      if(b.textContent!=='sure?'){b.textContent='sure?';setTimeout(()=>b.textContent='delete',3000);return}
      await getJ('/api/tasks/delete?id='+id); loadTasks()})});
}
function taskForm(t){
  taskEdit=t||null; const f=$('tForm'); f.style.display=''; $('tFormErr').textContent='';
  const v=t||{priority:'normal',client:$('tClient').value||$('fProfile').value||''};
  ['title','client','requester','due','request','reason','notes'].forEach(k=>f.elements[k].value=v[k]||'');
  f.elements.priority.value=v.priority||'normal'; f.elements.links.value=(v.links||[]).join('\n');
  $('tFormH').textContent=t?`Edit task #${t.id}`:'New task'; f.elements.title.focus();
}
async function patternTask(g,prof,b){
  const client=prof||Object.keys(g.profiles||{})[0]||'';
  const r=await postJ('/api/tasks/add',{items:[{title:`Fix ${g.etype}${client?' in '+client:''}`.slice(0,120),
    request:(g.sig||'').slice(0,600), reason:(g.ai&&(g.ai.summary||g.ai.cause))||`${g.count} line(s) in the selected range`,
    client, source:'error', error_ref:`${g.etype} | ${g.sig}`.slice(0,500)}]});
  b.textContent=r.error?'failed':(r.added||[]).length?'task added ✓':'already a task';
}
$('tStatus').onchange=()=>loadTasks(); $('tClient').onchange=()=>loadTasks();
$('tQ').oninput=()=>{clearTimeout(tqTimer); tqTimer=setTimeout(loadTasks,300)};
$('tAddBtn').onclick=()=>taskForm(null);
$('tCancel').onclick=()=>{$('tForm').style.display='none'; taskEdit=null};
$('tForm').onsubmit=async e=>{e.preventDefault(); const f=e.target, b={};
  ['title','client','requester','due','request','reason','notes','priority'].forEach(k=>b[k]=f.elements[k].value.trim());
  b.links=f.elements.links.value.split(/\s+/).filter(Boolean);
  const r=taskEdit?await postJ('/api/tasks/update',{id:taskEdit.id,...b}):await postJ('/api/tasks/add',{items:[{...b,source:'manual'}]});
  if(r.error||(r.errors||[]).length){$('tFormErr').textContent=r.error||r.errors.join('; ');return}
  f.style.display='none'; taskEdit=null; loadTasks()};
// ---------------------------------------------------------------- personal tasks (personal.db + Ollama researcher)
let pRows=[], pOpen=new Set(), pEdit=null, pqTimer=null, pPoll=null;
const RST={queued:'⏳ queued',running:'🔎 researching…',done:'✓ researched',error:'⚠ failed',off:'— off'};
const pSteps=t=>t.next_steps?`<div style="white-space:pre-wrap;font-size:12.5px;line-height:1.45;max-width:560px">${esc(t.next_steps)}</div>`:`<span class="small" style="color:var(--mute)">${t.research_status==='off'?'research off':t.research_status==='error'?'research failed':'researching soon…'}</span>`;
const pDetail=t=>`<div style="padding:6px 4px;font-size:13px;line-height:1.5">${t.details?`<div style="white-space:pre-wrap"><b>Details:</b> ${esc(t.details)}</div>`:''}${t.notes?`<div style="white-space:pre-wrap"><b>Notes:</b> ${esc(t.notes)}</div>`:''}${t.findings?`<div style="white-space:pre-wrap;margin-top:6px"><b>Findings:</b>\n${esc(t.findings)}</div>`:''}${(t.sources||[]).length?`<div style="margin-top:6px"><b>Sources:</b><ol style="margin:2px 0 0 18px;padding:0">${t.sources.map(x=>`<li><a href="${esc(x.url)}" target="_blank" rel="noopener">${esc(x.title)}</a></li>`).join('')}</ol></div>`:''}${(t.queries||[]).length?`<div class="small" style="color:var(--mute)">searched: ${esc(t.queries.join(' · '))}</div>`:''}${t.research_error?`<div class="small" style="color:var(--err)">${esc(t.research_error)}</div>`:''}<div class="small" style="color:var(--mute)">#${t.id} · added ${ago(t.created)}${t.researched_at?' · researched '+ago(t.researched_at)+(t.research_model?' by '+esc(t.research_model):''):''}${t.done_at?' · done '+ago(t.done_at):''}</div></div>`;
let dPoll=null;
async function loadDrafts(){
  const r=await getJ('/api/drafts?'+new URLSearchParams({status:$('dStatus').value}));
  if(r.error){$('dBody').innerHTML=`<div class="empty">${esc(r.error)}</div>`;return}
  const c=r.counts||{}; $('n-drafts').textContent=c.ready||'';
  if(!$('dClient').options.length)$('dClient').innerHTML=(r.clients||[]).map(x=>`<option>${esc(x)}</option>`).join('');
  $('dState').innerHTML=r.gmail?'Email drafts are also saved to Gmail drafts (never sent).':'<span style="color:var(--sus)">Gmail drafts need permission: set GMAIL_SIGN_IN = True in deploy_tower.py once. Email drafts stay here meanwhile.</span>';
  const rep=x=>{const p=x.report||{};if(p.error||p.note&&!(p.answered||[]).length&&!(p.gaps||[]).length)return `<div class="small" style="color:var(--mute)">${esc(p.error||p.note||'')}</div>`;
    const li=(arr,f)=>(arr||[]).map(f).join('');
    return `<details style="margin:6px 0"><summary class="small"><b style="color:var(--ok)">${(p.answered||[]).length} already answered</b> · <b style="color:var(--err)">${(p.conflicts||[]).length} conflict</b> · <b>${(p.gaps||[]).length} real gap(s)</b>${(p.new||[]).length?` · ${p.new.length} new (our plans)`:''}${(p.unverified||[]).length?` · ${p.unverified.length} unverified`:''} — history as of ${esc(p.as_of||'?')}</summary>
      <div class="small" style="margin-top:4px">${li(p.conflicts,a=>`<div style="color:var(--err)">⚠ ${esc(a.item)} → history: ${esc(a.answer)} <i>[${esc(a.file)}${a.date?' · '+esc(a.date):''}]</i><br>&nbsp;&nbsp;“${esc(a.quote)}”</div>`)}
      ${li(p.answered,a=>`<div>✓ ${esc(a.item)} → ${esc(a.answer)} <i>[${esc(a.file)}${a.date?' · '+esc(a.date):''}]</i><br>&nbsp;&nbsp;“${esc(a.quote)}”</div>`)}
      ${li(p.gaps,g=>`<div>? ${esc(g)}</div>`)}${li(p.new,g=>`<div style="color:var(--mute)">+ new: ${esc(g)}</div>`)}${li(p.unverified,a=>`<div style="color:var(--mute)">(not verified - kept as a gap) ${esc(a.item)}</div>`)}</div></details>`};
  $('dBody').innerHTML=(r.items||[]).map(x=>`<div class="ev info" style="padding:8px 12px;margin-bottom:8px" data-id="${x.id}">
    <div class="meta"><b>#${x.id} ${esc(x.client||'')}</b><span class="chip">${x.channel==='slack'?'Slack - copy from here':'Email'+(x.gmail_draft_id?' - in Gmail drafts':'')}</span><span>${esc(x.source||'')}</span><span>${esc(x.status)}</span><span>${when(x.created)}</span></div>
    <div class="small" style="color:var(--mute)">${esc((x.subject?x.subject+' — ':'')+(x.intent||'').slice(0,300))}</div>
    ${x.status==='working'?'<div class="small">writing + checking history…</div>':rep(x)}
    ${x.error?`<div class="small" style="color:var(--sus)">${esc(x.error)}</div>`:''}
    ${x.status==='working'?'':`<textarea class="dTxt" rows="${Math.min(16,Math.max(5,(x.body||'').split('\n').length+1))}" style="width:100%;font:inherit">${esc(x.body||'')}</textarea>
    <div style="margin-top:4px"><button class="act" data-a="copy">copy</button><button class="act" data-a="save">save edits${x.gmail_draft_id?' (+ Gmail)':''}</button>${x.gmail_draft_id?'<a class="act" target="_blank" href="https://mail.google.com/mail/u/0/#drafts">open Gmail drafts</a>':''}<button class="act" data-a="sent">mark sent</button><button class="act" data-a="dismissed">dismiss</button></div>`}
  </div>`).join('')||'<div class="empty">No drafts. They appear here from the daily intake (replies), from Claude (draft_message), or from "New draft".</div>';
  $('dBody').querySelectorAll('button.act').forEach(b=>b.onclick=async()=>{const card=b.closest('[data-id]'),id=+card.dataset.id,t=card.querySelector('.dTxt');
    if(b.dataset.a==='copy'){try{await navigator.clipboard.writeText(t.value);b.textContent='copied ✓'}catch(e){t.select();document.execCommand('copy');b.textContent='copied ✓'}return}
    if(b.dataset.a==='save'){b.textContent='saving…';await postJ('/api/drafts/update',{id,body:t.value});b.textContent='saved ✓';return}
    await getJ('/api/drafts/set?'+new URLSearchParams({id,status:b.dataset.a}));loadDrafts()});
  clearTimeout(dPoll); if(tab==='drafts'&&(r.items||[]).some(x=>x.status==='working'))dPoll=setTimeout(loadDrafts,5000);
}
$('dStatus').onchange=()=>loadDrafts();
$('dNew').onclick=()=>{$('dForm').style.display=$('dForm').style.display==='none'?'':'none'};
$('dGo').onclick=async()=>{const b={client:$('dClient').value,channel:$('dChan').value,intent:$('dIntent').value.trim(),thread_id:$('dThread').value.trim(),to:$('dTo').value.trim()};
  if(!b.intent)return; $('dMsg').textContent='started…'; const r=await postJ('/api/drafts/create',b); $('dMsg').textContent=r.error||`draft #${r.id} is being written + checked`; $('dIntent').value=''; loadDrafts()};
$('dCheck').onclick=async()=>{const text=$('dIntent').value.trim(); if(!text)return; $('dMsg').textContent='checking history…';
  const r=await postJ('/api/drafts/check',{client:$('dClient').value,text}); if(r.error){$('dMsg').textContent=r.error;return}
  for(let i=0;i<60;i++){await new Promise(s=>setTimeout(s,2000)); const j=await getJ('/api/drafts/job?id='+r.id); if(j.status!=='running'){const p=j.result||{};
    $('dMsg').innerHTML=j.error?esc(j.error):`<b>${(p.answered||[]).length} already answered</b>, ${(p.conflicts||[]).length} conflict, ${(p.gaps||[]).length} real gap(s):<br>`+[...(p.conflicts||[]).map(a=>'⚠ '+esc(a.item)+' → '+esc(a.answer)+' ['+esc(a.file)+']'),...(p.answered||[]).map(a=>'✓ '+esc(a.item)+' → '+esc(a.answer)+' ['+esc(a.file)+']'),...(p.gaps||[]).map(g=>'? '+esc(g))].join('<br>');return}}};
async function loadPersonal(){
  const p=new URLSearchParams({status:$('pStatus').value,q:$('pQ').value.trim()});
  const r=await getJ('/api/personal?'+p);
  if(r.error){$('pBody').innerHTML=`<div class="empty">${esc(r.error)}</div>`;return}
  pRows=r.items; const c=r.counts||{}, rs=r.researcher||{}, td=todayStr();
  $('n-personal').textContent=c.open||'';
  $('pState').innerHTML=(rs.has_key===false?'<span style="color:var(--sus)">no Ollama API key (config.json research.api_key) - next steps from the model only</span> · ':'')+(rs.busy?`researching #${rs.current}: ${esc(rs.stage||'')}`:c.researching?`${c.researching} waiting for research`:'researcher idle')+(rs.last_error?` · <span title="${esc(rs.last_error)}" style="color:var(--err)">last error</span>`:'');
  $('count').textContent=`${c.open||0} not done${c.overdue?` · ${c.overdue} overdue`:''}`;
  $('pBody').innerHTML=pRows.length?`<div style="overflow-x:auto"><table><thead><tr><th>Task</th><th>What to do next</th><th>Due</th><th>Priority</th><th>Status</th><th>Research</th><th></th></tr></thead><tbody>${pRows.map(t=>{
    const over=t.status!=='done'&&t.due&&t.due<td;
    return `<tr class="click" data-id="${t.id}" style="vertical-align:top;${t.status==='done'?'opacity:.55':''}"><td>${t.priority==='high'?'<span style="color:var(--err)">● </span>':''}<b>${esc(t.title)}</b>${t.category?`<div class="small" style="color:var(--mute)">${esc(t.category)}</div>`:''}</td>
    <td>${pSteps(t)}</td><td style="white-space:nowrap${over?';color:var(--err)':''}">${esc(t.due||'—')}${over?' overdue':''}</td>
    <td>${tSel('priority',t.priority,['high','normal','low'])}</td><td>${tSel('status',t.status,['open','in_progress','waiting','done'],TST)}</td>
    <td class="small" style="white-space:nowrap">${RST[t.research_status]||esc(t.research_status||'')}${t.researched_at?'<br>'+ago(t.researched_at):''}</td>
    <td style="white-space:nowrap"><button class="act" data-a="again" title="Research this again now">research again</button><button class="act" data-a="edit">edit</button><button class="act" data-a="del">delete</button></td></tr>
    <tr class="run-lines${pOpen.has(t.id)?' on':''}" data-for="${t.id}"><td colspan="7">${pDetail(t)}</td></tr>`}).join('')}</tbody></table></div>`
    :'<div class="empty">No personal tasks yet. Add one with "+ Add personal task", or tell Claude: "add renew my passport to my personal tasks".</div>';
  $('pBody').querySelectorAll('tr.click').forEach(tr=>{const id=+tr.dataset.id;
    tr.onclick=e=>{if(e.target.closest('select,button,a'))return; pOpen.has(id)?pOpen.delete(id):pOpen.add(id); $('pBody').querySelector(`tr[data-for="${id}"]`).classList.toggle('on')};
    tr.querySelectorAll('select.tsel').forEach(s=>s.onchange=async()=>{await postJ('/api/personal/update',{id,[s.dataset.k]:s.value}); loadPersonal()});
    tr.querySelectorAll('.act').forEach(b=>b.onclick=async e=>{e.stopPropagation();
      if(b.dataset.a==='edit')return personalForm(pRows.find(t=>t.id===id));
      if(b.dataset.a==='again'){b.textContent='queued ✓';await getJ('/api/personal/research?id='+id);return loadPersonal()}
      if(b.textContent!=='sure?'){b.textContent='sure?';setTimeout(()=>b.textContent='delete',3000);return}
      await getJ('/api/personal/delete?id='+id); loadPersonal()})});
  clearTimeout(pPoll); if(tab==='personal'&&(rs.busy||c.researching))pPoll=setTimeout(loadPersonal,10000);
}
function personalForm(t){
  pEdit=t||null; const f=$('pForm'); f.style.display=''; $('pFormErr').textContent='';
  const v=t||{priority:'normal'};
  ['title','category','due','details','notes'].forEach(k=>f.elements[k].value=v[k]||'');
  f.elements.priority.value=v.priority||'normal'; f.elements.research.checked=!t||t.research_status!=='off';
  $('pFormH').textContent=t?`Edit personal task #${t.id}`:'New personal task'; f.elements.title.focus();
}
$('pStatus').onchange=()=>loadPersonal();
$('pQ').oninput=()=>{clearTimeout(pqTimer); pqTimer=setTimeout(loadPersonal,300)};
$('pAddBtn').onclick=()=>personalForm(null);
$('pCancel').onclick=()=>{$('pForm').style.display='none'; pEdit=null};
$('pForm').onsubmit=async e=>{e.preventDefault(); const f=e.target, b={};
  ['title','category','due','details','notes','priority'].forEach(k=>b[k]=f.elements[k].value.trim());
  const res=f.elements.research.checked;
  if(pEdit){ if(res!==(pEdit.research_status!=='off'))b.research=res; }else b.research=res;
  const r=pEdit?await postJ('/api/personal/update',{id:pEdit.id,...b}):await postJ('/api/personal/add',{items:[b]});
  if(r.error||(r.errors||[]).length){$('pFormErr').textContent=r.error||r.errors.join('; ');return}
  f.style.display='none'; pEdit=null; loadPersonal()};
let BRIEF_OPEN=null;
async function loadBrief(refresh){
  const b=await getJ('/api/ai/brief'+(refresh?'?refresh=1':'')).catch(()=>({}));
  if(b.error){$('clientBrief').innerHTML='';return}
  $('clientBrief').innerHTML=`<details id="briefBox" class="ev info" style="padding:8px 12px;margin-bottom:10px"${(BRIEF_OPEN??!!b.text)?' open':''}><summary><b>☀ Morning brief</b> <span class="small" style="color:var(--mute)">${b.busy?'writing…':b.at?ago(b.at)+(b.error?' - failed: '+esc(b.error):''):'not written yet (daily at 10:20)'}</span> <a id="briefRefresh">${b.busy?'':'rewrite now'}</a></summary>
    <div style="white-space:pre-wrap;font-size:13px;line-height:1.5;margin-top:6px">${esc(b.text||'')}</div></details>`;
  const r=$('briefRefresh'); if(r)r.onclick=e=>{e.preventDefault();loadBrief(true)};
  $('briefBox').ontoggle=()=>{BRIEF_OPEN=$('briefBox').open};
  if(b.busy)setTimeout(()=>loadBrief(false),8000);
}
async function loadWaiting(refresh){try{
  const r=await getJ('/api/waiting'+(refresh?'?refresh=1':'')), em=r.items||[], ts=r.tasks||[];
  if(!em.length&&!ts.length){$('clientWaiting').innerHTML='';return}
  const open=$('clientWaiting').querySelector('details')?.open, late=em.filter(x=>x.business_days>=3).length;
  $('clientWaiting').innerHTML=`<details class="ev ${late?'suspect':'info'}" style="padding:8px 12px;margin-bottom:10px"${open?' open':''}><summary><b>Waiting on others</b> — ${em.length} email(s)${late?` (${late} past 3 business days: nudge drafted)`:''}, ${ts.length} waiting task(s) <span class="small" style="color:var(--mute)">· <a id="waitRefresh">rescan</a></span></summary>
   <table style="margin-top:6px"><tbody>${em.map(x=>`<tr><td class="small" style="white-space:nowrap">${x.business_days} bd</td><td><b>${esc(x.client||'-')}</b> <span class="chip">${esc(x.kind)}</span> ${esc(x.who||'')}: ${esc(x.what||x.subject)}<br><span class="small"><a href="${esc(x.gmail)}" target="_blank">${esc(x.subject)} ↗</a>${x.draft_id&&x.nudged_last===x.last?` · nudge draft #${x.draft_id}`:''} · <a data-wig="${esc(x.key)}">not waiting</a></span></td></tr>`).join('')}
   ${ts.map(t=>`<tr><td class="small">${t.business_days} bd</td><td>task #${t.id} <b>${esc(t.client||'-')}</b>: ${esc(t.title)}</td></tr>`).join('')}</tbody></table></details>`;
  $('waitRefresh').onclick=ev=>{ev.preventDefault();ev.stopPropagation();loadWaiting(true)};
  $('clientWaiting').querySelectorAll('a[data-wig]').forEach(a=>a.onclick=async()=>{await getJ('/api/waiting/ignore?key='+encodeURIComponent(a.dataset.wig));loadWaiting()});
}catch(e){}}
async function loadReports(){try{
  const r=await getJ('/api/reports'), rows=r.rows||[];
  if(!rows.length){$('clientReports').innerHTML='';return}
  const bad=rows.filter(x=>['changed','failed'].includes(x.status)), open=$('clientReports').querySelector('details')?.open;
  $('clientReports').innerHTML=`<details class="ev ${rows.some(x=>x.status==='failed')?'error':bad.length?'suspect':'info'}" style="padding:8px 12px;margin-bottom:10px"${open?' open':''}><summary><b>Scheduled reports</b> — ${rows.length} registered, ${bad.length} changed / failed on the last run</summary>
   <table style="margin-top:6px"><tbody>${rows.map(x=>`<tr><td style="white-space:nowrap"><b>${esc(x.repo)}</b> / ${esc(x.name)}<br><span class="small">${esc(x.schedule)}${x.at?' · '+ago(x.at):''}</span></td><td><span class="chip">${esc(x.status)}</span>${x.status==='changed'?` <span class="small">+${x.added} / -${x.removed}</span>`:''}${x.error||x.manifest_error?`<div class="small" style="color:var(--err)">${esc(x.error||x.manifest_error)}</div>`:''}${x.delta?`<div class="small" style="white-space:pre-wrap">${esc(x.delta)}</div>`:''} <a class="small" data-rout="${esc(x.repo)}|${esc(x.name)}">output</a><pre class="small" style="display:none;max-height:360px;overflow:auto"></pre></td></tr>`).join('')}</tbody></table></details>`;
  $('clientReports').querySelectorAll('a[data-rout]').forEach(a=>a.onclick=async()=>{const [repo,name]=a.dataset.rout.split('|'), pre=a.nextElementSibling;
    if(pre.style.display==='block'){pre.style.display='none';return}
    const o=await getJ('/api/reports/output?'+new URLSearchParams({repo,name})); pre.textContent=o.error||o.text; pre.style.display='block'});
}catch(e){}}
async function loadUndeployed(refresh){try{
  const r=await getJ('/api/repos/undeployed'+(refresh?'?refresh=1':'')), rows=r.rows||[], age=t=>t?ago(t*1000):'?';
  if(!rows.length){$('clientRepos').innerHTML='';return}
  const open=$('clientRepos').querySelector('details')?.open;
  $('clientRepos').innerHTML=`<details class="ev suspect" style="padding:8px 12px;margin-bottom:10px"${open?' open':''}><summary><b>Not deployed yet</b> — ${rows.length} repo(s) with work that isn't on the deploy branch <span class="small" style="color:var(--mute)">(scanned ${r.at?age(r.at):'—'}${r.busy?', rescanning…':''}${(r.stale||[]).length?`; ${r.stale.length} stale repo(s) hidden: ${esc(r.stale.join(', '))}`:''}) · <a id="undRefresh">rescan</a></span></summary>
   <table style="margin-top:6px"><tbody>${rows.map(x=>`<tr><td style="white-space:nowrap"><b>${esc(x.repo)}</b><br><span class="small">on ${esc(x.branch||'?')}</span></td><td class="small">${[
     ...x.unpushed.map(u=>`${u.n} commit(s) on <b>${esc(u.branch)}</b> not pushed (oldest ${age(u.oldest)})`),
     ...x.unmerged.map(u=>`<b>${esc(u.branch)}</b>: ${u.n} commit(s) ahead of ${esc(x.deploy_ref||'main')} — ${u.where==='pushed'?'pushed, not merged':'local only'} (last ${age(u.last)})`),
     x.dirty?`${x.dirty} uncommitted file(s)${x.dirty_oldest?` (oldest change ${age(x.dirty_oldest)})`:''}: ${esc(x.dirty_files.join(', '))}${x.dirty>x.dirty_files.length?' …':''}`:'',
     x.fetch_error?`<span style="color:var(--mute)">fetch failed: ${esc(x.fetch_error)}</span>`:'',
     x.error?`<span style="color:var(--err)">scan error: ${esc(x.error)}</span>`:''].filter(Boolean).join('<br>')}</td></tr>`).join('')}</tbody></table></details>`;
  const a=$('undRefresh'); if(a)a.onclick=ev=>{ev.preventDefault();ev.stopPropagation();loadUndeployed(true)};
}catch(e){}}
async function loadClients(){
  const all=await getJ('/api/ops/clients'); loadPrefs(); loadBrief(false); loadUndeployed(); loadWaiting(); loadReports();
  const tc=await getJ('/api/tasks/counts').catch(()=>({})); $('n-tasks').textContent=Object.values(tc).reduce((s,x)=>s+x.open,0)||'';
  getJ('/api/personal/counts').then(pc=>$('n-personal').textContent=pc.open||'').catch(()=>{});
  getJ('/api/drafts?status=ready&limit=1').then(dc=>$('n-drafts').textContent=(dc.counts||{}).ready||'').catch(()=>{});
  const tlink=p=>{const x=tc[p];return x?`<a data-tasks="${esc(p)}"${x.overdue?' style="color:var(--err)"':''}>${x.open} task${x.open>1?'s':''}${x.overdue?` (${x.overdue} overdue)`:''}</a>`:''};
  const cards=all.filter(c=>!c.asleep), sleeping=all.filter(c=>c.asleep);
  const red=cards.filter(c=>c.status==='red').length, amb=cards.filter(c=>c.status==='amber').length;
  $('count').textContent=`${red} red · ${amb} amber · ${cards.length-red-amb} green`;
  const tr=(a,b)=>b==null?'':a>b*1.2&&a-b>2?`<span class="up">▲</span>`:a<b*0.8&&b-a>2?`<span class="down">▼</span>`:'';
  $('clientCards').innerHTML=cards.map((c,i)=>`<div class="cc ${c.status} ${c.priority==='high'?'high':''}"><h3 data-i="${i}"><span style="opacity:.55;font-weight:400;margin-right:6px">#${i+1}</span><span>${c.priority==='high'?'<span style="color:var(--acc)">★ </span>':''}${esc(c.profile)}</span><span class="pill ${c.status}">${c.status==='red'?'needs attention':c.status==='amber'?'watch':'healthy'}</span></h3>
    ${winTable(c.windows)}
    <div class="kv"><div>Runs 24h<b>${c.runs_24h}${c.failed_runs_24h?` <span class="up" style="font-size:12px">${c.failed_runs_24h} failed</span>`:''}</b></div>
     <div>Records 24h<b>${c.records_24h||'—'}${c.records_usual?` <span class="small" style="color:var(--mute)">/ ~${c.records_usual}</span>`:''}</b></div>
     <div>Schedules<b>${c.sched_total?`${c.sched_ok}/${c.sched_total} ok`:'—'}</b></div></div>
    ${depList(c.recent_deploys)}
    ${(()=>{const n=c.reasons.length-(c.info||0), main=c.reasons.slice(0,n), inf=c.reasons.slice(n);
      return (main.length?`<ul>${main.slice(0,6).map(r=>`<li>${esc(r)}</li>`).join('')}${main.length>6?`<li>+${main.length-6} more</li>`:''}</ul>`:'<div class="small" style="color:var(--ok)">Nothing needs attention.</div>')
       +inf.map(r=>`<div class="small" style="color:var(--mute)">${esc(r)}</div>`).join('')})()}
    <div class="foot"><span>~$${c.cost_30d}/30d</span>${c.last_deploy&&!(c.recent_deploys||[]).length?`<span>Last deploy: ${esc(c.last_deploy.function)} ${ago(c.last_deploy.at)}</span>`:''}
     <a data-go="errors" data-p="${esc(c.profile)}">errors</a><a data-go="runs" data-p="${esc(c.profile)}">runs</a><a data-go="schedules" data-p="${esc(c.profile)}">schedules</a>
     <a href="/report?profile=${encodeURIComponent(c.profile)}&days=7" target="_blank">weekly report ↗</a>${tlink(c.profile)}${prioSel(c.profile,c.priority)}</div></div>`).join('')
    ||'<div class="empty">Loading clients… (first scan takes about a minute)</div>';
  $('clientSleep').innerHTML=sleeping.length?`<b>On demand</b> — not loaded until you open one (stays loaded ${esc(String((await getJ('/api/prefs')).wake_hours))}h): `+sleeping.map(c=>`<span class="sl">${esc(c.profile)} <a data-wake="${esc(c.profile)}">load ▸</a>${prioSel(c.profile,'on_demand')}</span>`).join(''):'';
  $('clientSleep').querySelectorAll('a[data-wake]').forEach(a=>a.onclick=async()=>{a.textContent='loading…';await getJ('/api/prefs/wake?profile='+encodeURIComponent(a.dataset.wake));refresh(null,true)});
  bindPrio($('clientCards')); bindPrio($('clientSleep'));
  document.querySelectorAll('#clientCards h3').forEach(h=>h.onclick=()=>{$('fProfile').value=cards[h.dataset.i].profile; show('errors')});
  document.querySelectorAll('#clientCards a[data-tasks]').forEach(a=>a.onclick=()=>{taskClient=a.dataset.tasks; show('tasks')});
  document.querySelectorAll('#clientCards a[data-go]').forEach(a=>a.onclick=()=>{$('fProfile').value=a.dataset.p; show(a.dataset.go)});
}
let runGroups=[];
async function loadRuns(){
  const pf=$('fProfile').value, p=new URLSearchParams(); if(pf)p.set('profile',pf);
  const [groups,nothing]=await Promise.all([getJ('/api/ops/groups?'+p),getJ('/api/ops/nothing?'+p)]);
  $('nothingBox').innerHTML=nothing.length?`<div class="ev suspect" style="padding:8px 12px"><b>Possibly did nothing / went quiet</b><ul style="margin:4px 0 0 18px;padding:0;font-size:13px">${nothing.map(d=>`<li><b>${esc(d.profile)}</b> · ${esc(d.group)} — ${esc(d.kind)}: ${esc(d.detail)}</li>`).join('')}</ul></div>`:'';
  const cur=$('runGroup').value; runGroups=groups;
  $('runGroup').innerHTML=groups.map((g,i)=>`<option value="${i}">${esc(g.profile)} · ${esc(g.function||g.group)}</option>`).join('')||'<option>No Lambda runs loaded yet</option>';
  if(cur&&groups[cur])$('runGroup').value=cur;
  const g=groups[$('runGroup').value]; if(!g){$('runBody').innerHTML='';return}
  let runs=await getJ('/api/ops/runs?'+new URLSearchParams({profile:g.profile,region:g.region,grp:g.group,hours:$('fHours').value||24}));
  if($('runProblems').checked)runs=runs.filter(r=>r.outcome!=='ok');
  $('count').textContent=`${runs.length} runs`;
  const OC={ok:'--ok',timeout:'--err',failed:'--err','hidden errors':'--sus','no records':'--sus'};
  $('runBody').innerHTML=runs.slice(0,400).map((r,i)=>`<tr class="click" data-i="${i}"><td class="small">${new Date(r.end).toLocaleString()}${r.cold_start?' <span class="badge b-muted">cold</span>':''}</td>
    <td class="num">${(r.duration_ms/1000).toFixed(1)}s</td><td class="num">${r.records??'—'}</td><td class="num">${r.errors||''}</td><td class="num">${r.hidden||''}</td>
    <td class="num small">${r.mem_used}/${r.memory} MB</td><td><span class="chip" style="border-color:var(${OC[r.outcome]});color:var(${OC[r.outcome]})">${esc(r.outcome)}</span></td>
    <td class="small sig">${r.first_problem?esc(r.first_problem.line.slice(0,160)):''}</td></tr><tr class="run-lines" id="rl${i}"><td colspan="8"></td></tr>`).join('')
    ||'<tr><td colspan="8" class="empty">No runs in this range.</td></tr>';
  document.querySelectorAll('#runBody tr.click').forEach(tr=>tr.onclick=async()=>{const r=runs[tr.dataset.i], row=$('rl'+tr.dataset.i);
    if(row.classList.toggle('on')&&!row.dataset.loaded){row.dataset.loaded=1;
      const full=await getJ('/api/ops/run?'+new URLSearchParams({profile:g.profile,region:g.region,grp:g.group,request_id:r.request_id}));
      row.firstElementChild.innerHTML=`<div class="small">Request ${esc(r.request_id)} · stream ${esc(r.stream)} · <button class="act" id="sum${tr.dataset.i}">🤖 summarize this run</button></div><div id="sumbox${tr.dataset.i}"></div><pre style="display:block;max-height:420px">${(full.lines_list||[]).map(l=>esc(new Date(l.ts).toLocaleTimeString()+'  ['+l.level+']  '+l.message)).join('\n')||'(no lines captured for this run)'}</pre>`;
      $('sum'+tr.dataset.i).onclick=ev=>{ev.stopPropagation(); aiSummarize({kind:'run',profile:g.profile,region:g.region,grp:g.group,request_id:r.request_id},$('sumbox'+tr.dataset.i))}}});
}
let trJob=null,trTimer=null;
async function startTrace(){
  const term=$('trTerm').value.trim(); if(!term)return;
  const p=new URLSearchParams({term,days:$('trDays').value,sfn:$('trSfn').checked?'1':'0'}); if($('fProfile').value)p.set('profile',$('fProfile').value);
  trJob=(await getJ('/api/ops/trace/start?'+p)).id; $('trBody').innerHTML=''; pollTrace();
}
async function pollTrace(){
  clearTimeout(trTimer); if(!trJob)return;
  const j=await getJ('/api/ops/trace?id='+trJob);
  $('trStatus').textContent=j.status==='running'?`searching… ${j.accounts_done}/${j.accounts} accounts, ${j.groups_searched} log groups, ${j.hits.length} lines found`:
    `done — ${j.hits.length} lines in ${j.timeline.length} runs, ${j.sfn.length} Step Functions executions`;
  $('count').textContent=`${j.hits.length} lines`;
  const sf=j.sfn.length?`<h4 style="margin:6px 0">Step Functions executions with “${esc(j.term)}” in their ${'input/output'}</h4><table><tbody>${j.sfn.map(e=>`<tr><td class="small">${when(e.start)}</td><td>${esc(e.profile)}</td><td class="sig">${esc(e.state_machine)} / ${esc(e.execution)}</td><td><span class="chip" style="${e.status==='SUCCEEDED'?'':'border-color:var(--err);color:var(--err)'}">${esc(e.status)}</span></td><td><a target="_blank" href="https://${e.region}.console.aws.amazon.com/states/home?region=${e.region}#/v2/executions/details/${encodeURIComponent(e.arn)}">open ↗</a></td></tr>`).join('')}</tbody></table>`:'';
  $('trBody').innerHTML=sf+(j.timeline.length?`<h4 style="margin:12px 0 6px">Timeline (oldest first)</h4>`:'')+j.timeline.map(g=>`<div style="margin-bottom:10px"><div class="meta"><b>${when(g.start)}</b><span>${esc(g.profile)}</span><span class="sig">${esc(g.group)}</span><span class="lvl" style="color:var(${g.outcome==='error'?'--err':g.outcome==='ok'?'--ok':'--sus'})">${esc(g.outcome)}</span><span>${g.lines.length} line(s)</span></div>
    <div class="tl">${g.lines.map(l=>`<div class="ev ${l.level==='error'?'error':l.level}" style="padding:4px 10px"><span class="small">${new Date(l.ts).toLocaleTimeString()} · ${esc(l.level)}${l.source==='cloudwatch'?' · from CloudWatch':''}</span><div class="sig" style="font-size:12px;white-space:pre-wrap">${highlight(l.message.slice(0,1200),j.term)}</div></div>`).join('')}</div></div>`).join('')
    +(j.partial.length||j.errors.length?`<p class="small" style="color:var(--sus)">${esc([...j.partial,...j.errors].slice(0,8).join(' · '))}</p>`:'');
  if(j.status==='running')trTimer=setTimeout(pollTrace,2000);
}
let NOTES={}, AITRIAGE={};
async function loadTriage(){try{AITRIAGE=await getJ('/api/ai/triage_map')}catch(e){}}
async function loadNotes(){try{(await getJ('/api/ops/notes')).forEach(n=>NOTES[n.etype+'|'+n.sig+'|'+n.profile]=n)}catch(e){}}
const noteFor=(e,p)=>NOTES[e.etype+'|'+e.sig+'|'+(p||'')]||NOTES[e.etype+'|'+e.sig+'|'];
async function editNote(etype,sig,profile){
  const cur=NOTES[etype+'|'+sig+'|'+(profile||'')]||{}; const note=prompt('Note for this error pattern (shown here and to Claude). Leave empty to remove.',cur.note||'');
  if(note===null)return; const th=prompt('Ignore when fewer than N per day? (optional number)',cur.ignore_below||'');
  await getJ('/api/ops/note?'+new URLSearchParams({etype,sig,profile:profile||'',note,ignore_below:th||''})); NOTES={}; await loadNotes(); refresh(null,true);
}
async function showCode(e,box){
  box.innerHTML='<div class="small">Looking up the code…</div>';
  const r=await getJ('/api/ops/code?id='+encodeURIComponent(e.id));
  if(r.error){box.innerHTML=`<div class="small">${esc(r.error)}</div>`;return}
  if(!r.mapped){box.innerHTML=`<div class="small">Couldn't find the repo folder for <b>${esc(r.function||e.group)}</b>. Add it to repos.json next to the dashboard: {"${esc(r.function||'function-name')}": "C:\\path\\to\\its\\folder"}</div>`;return}
  const own=r.frames.filter(f=>f.path);
  box.innerHTML=`<div class="small">Repo: ${esc(r.mapped.repo)} (${esc(r.mapped.how)})</div>`+(own.length?own.map(f=>`<h4>${esc(f.path)} line ${f.line}${f.func?' in '+esc(f.func):''} — <a href="${f.vscode}">open in VS Code</a>${f.github?` · <a href="${f.github}" target="_blank">GitHub ↗</a>`:''}</h4><pre>${esc(f.snippet||'')}</pre>`).join(''):'<div class="small">No stack-trace lines from your own code in this error.</div>');
}
async function loadPartners(){
  const p=params(false); p.delete('level'); p.delete('hide_muted');
  const rows=await getJ('/api/partners?'+p);
  $('count').textContent=`${rows.length} partner problems`;
  const list=o=>Object.entries(o).slice(0,3).map(([k,n])=>`${esc(k)} <span style="opacity:.6">(${n})</span>`).join('<br>')+(Object.keys(o).length>3?`<br>+${Object.keys(o).length-3} more`:'');
  $('partBody').innerHTML=rows.map((r,i)=>`<tr class="click" data-i="${i}">
    <td><b>${esc(r.service)}</b>${r.several_clients_now?'<br><span class="badge b-reg">SEVERAL CLIENTS NOW</span>':''}</td><td>${esc(r.problem)}</td>
    <td class="num">${r.count}</td><td class="num">${r.last_hour||''}</td><td class="small">${list(r.profiles)}</td><td class="small">${list(r.functions)}</td>
    <td class="small">${ago(r.last)}</td><td class="sig" title="${esc(r.sample)}">${esc(r.sample.split('\n')[0].slice(0,140))}</td></tr>`).join('')
    || `<tr><td colspan="8" class="empty">No partner API problems in this range.</td></tr>`;
  document.querySelectorAll('#partBody tr.click').forEach(tr=>tr.onclick=()=>{const r=rows[tr.dataset.i];
    const prof=Object.keys(r.profiles); if(prof.length===1)$('fProfile').value=prof[0];
    const fn=Object.keys(r.functions); if(fn.length===1)setGrp(fn[0]);
    $('fLevel').value='error,suspect'; $('fLevel').dataset.touched=1; show('all')});
}
function renderChips(){
  const c=[]; if(sigFilter)c.push(`<span class="chip filter" data-x="sig">${esc(sigFilter.etype)}: ${esc((sigFilter.sig||'').slice(0,50))} ✕</span>`);
  if(grpFilter)c.push(`<span class="chip filter" data-x="grp">${esc(grpFilter)} ✕</span>`);
  $('chips').innerHTML=c.join(' ');
  document.querySelectorAll('#chips .filter').forEach(el=>el.onclick=()=>{el.dataset.x==='sig'?sigFilter=null:grpFilter=null;renderChips();refresh(null,true)});
}
function setSig(s){sigFilter=s;renderChips()}
function setGrp(g){grpFilter=g;renderChips()}
function show(v){
  tab=v; document.querySelectorAll('.tabs button').forEach(b=>b.classList.toggle('on',b.dataset.v===v));
  const feed=['errors','suspect','all'].includes(v);
  $('v-feed').classList.toggle('on',feed); $('v-patterns').classList.toggle('on',v==='patterns'); $('v-volume').classList.toggle('on',v==='volume'); $('v-deploys').classList.toggle('on',v==='deploys'); $('v-partners').classList.toggle('on',v==='partners');
  ['schedules','inventory','apis','digest','health','clients','tasks','personal','drafts','runs','trace'].forEach(x=>$('v-'+x).classList.toggle('on',v===x));
  $('fLevel').style.display=(v==='all'||v==='patterns')?'':'none';
  if(v==='patterns'&&!$('fLevel').dataset.touched)$('fLevel').value='error,suspect';
  if(v==='all'&&!$('fLevel').dataset.touched)$('fLevel').value='error,suspect,warning,info';
  if(feed)$('feedHelp').textContent=HELP[v];
  refresh(null,true);
}
function notify(evs){
  if(!("Notification" in window)||Notification.permission!=="granted"||!evs.length)return;
  if(evs.length>3){new Notification(`${evs.length} new AWS errors`,{body:[...new Set(evs.map(e=>`${e.profile}: ${e.etype}`))].slice(0,6).join('\n')});return;}
  evs.forEach(e=>new Notification(`[${e.profile}] ${e.regression?'REGRESSION: ':e.level==='suspect'?'Hidden error? ':''}${e.etype}`,{body:(e.group.split('/').pop()+' — '+firstLine(e.message)).slice(0,200),tag:e.id}));
}
async function tick(){
  if(paused)return;
  try{
    const lv=$('notifySus').checked?'error,suspect':'error';
    const r=await getJ(`/api/new?since=${seq}&notify=${lv}`), first=seq===0; seq=r.seq;
    if(first||!r.changed)return;
    notify(r.live);
    if(r.live.length){document.title=`(${r.live.length}) AWS Error Feed`; setTimeout(()=>document.title='AWS Error Feed',8000);}
    refresh(new Set(r.live.map(e=>e.id)));
  }catch(e){}
}
function updateProfiles(force){
  const sel=$('fProfile'), cur=sel.value;
  const rk=p=>({high:0,normal:1,on_demand:2})[(PRIO[p]||{}).priority||'normal'];
  const profs=[...knownProfiles].sort((a,b)=>rk(a)-rk(b)||a.localeCompare(b));
  if(!force&&sel.options.length===profs.length+1)return;
  const lab=p=>{const x=PRIO[p]||{};return (x.priority==='high'?'★ ':'')+p+(x.priority==='on_demand'?(x.asleep?' (on demand, not loaded)':' (on demand)'):'')};
  sel.innerHTML='<option value="">All profiles</option>'+profs.map(p=>`<option value="${esc(p)}">${esc(lab(p))}</option>`).join(''); sel.value=cur;
}
async function headerPicker(){
  let m; try{m=await getJ('/api/ai/models')}catch(e){return}
  const box=$('aiPick'); if(!box||!m.installed.length)return;
  const sig=m.installed.map(x=>x.name).join(',')+'|'+m.current+'|'+m.num_ctx;
  if(box.dataset.sig===sig||box.contains(document.activeElement))return;
  box.dataset.sig=sig;
  box.innerHTML=`<span style="color:var(--mute)">🔁 Model:</span>
    <select id="hpModel" style="font-size:12px;padding:2px 6px">${m.installed.map(x=>`<option value="${esc(x.name)}"${x.name===m.current?' selected':''}>${esc(x.name)} · ${x.size_gb} GB</option>`).join('')}</select>
    <select id="hpCtx" style="font-size:12px;padding:2px 6px" title="Context: how much text the model reads at once. Smaller leaves more of the GPU for the model itself.">${m.contexts.map(c=>`<option value="${c}"${c===m.num_ctx?' selected':''}>${c/1024}k ctx</option>`).join('')}</select>
    <button id="hpGo" style="font-size:12px;padding:2px 8px">Switch</button><span id="hpMsg" style="color:var(--mute)"></span>`;
  $('hpGo').onclick=async()=>{$('hpMsg').textContent='switching…';const r=await getJ('/api/ai/model?'+new URLSearchParams({name:$('hpModel').value,num_ctx:$('hpCtx').value}));$('hpMsg').textContent=r.error||r.message;box.dataset.sig='';setTimeout(()=>{aiStatus();$('hpMsg').textContent=''},15000)};
}
async function aiStatus(){
  headerPicker();
  try{ const a=await getJ('/api/ai/status');
    $('aiStatus').innerHTML=a.ok?`🤖 Local model <b>${esc(a.model)}</b> ready · ${a.triaged} patterns triaged this session${a.working_on?` · now: ${esc(a.working_on)}`:''}${a.queue&&(a.queue.waiting_claude+a.queue.waiting_triage)?` · queue ${a.queue.waiting_claude+a.queue.waiting_triage}`:''}${a.backlog?` · backlog ${a.backlog}`:''}${a.last_call&&a.last_call.gen_tps?` · ${a.last_call.gen_tps} tok/s`:''}${a.gpu&&a.gpu.gpu_pct!=null?` · <span style="color:var(${a.gpu.gpu_pct>=98?'--ok':'--err'})">GPU ${a.gpu.gpu_pct}%</span>`:''}${a.last_error?` · <span style="color:var(--sus)">${esc(a.last_error)}</span>`:''}`
      :`<span style="color:var(--mute)">🤖 Local model off — ${esc(a.detail)}</span>`;
    if(a.cloud&&a.cloud.enabled){const c=a.cloud;$('aiStatus').innerHTML+=` · <span title="Deep work (fix briefs, reads, summaries) goes to the cloud model; triage stays on the tower. Details: Health tab.">☁ <b>${esc(c.model)}</b> ${c.calls||0} calls / ${((c.tokens||0)/1000).toFixed(1)}k tokens today${c.fallbacks?` · <span style="color:var(--sus)">${c.fallbacks} fell back to local</span>`:''}</span>`}
    AI_OK=a.ok; }catch(e){}
  try{ const s=(await getJ('/api/ai/savings?days=1')).total, k=n=>n>=1000?(n/1000).toFixed(n>=10000?0:1)+'k':String(n);
    if(s.local_read||s.claude_received) $('aiStatus').innerHTML+=` · <span title="Estimated tokens (characters ÷ 4). Tower read = log text the local model read instead of Claude. Claude received = everything the connector sent to Claude today.">💰 Today: tower read <b>~${k(s.local_read)}</b> tokens · Claude received <b>~${k(s.claude_received)}</b> · <b>~${s.saved_pct}%</b> saved</span>`;
  }catch(e){}
}
let AI_OK=false;
const LABEL_TXT={actionable:'real issue',noise:'noise',external:'partner / their data',unclear:'not sure'};
function aiLine(t){
  if(!t)return '';
  const ver=t.verified==='confirmed'?' <span class="vchk" title="a second cloud check agreed">✓ double-checked</span>'
    :t.verified==='disputed'?` <span class="vdis" title="${esc(t.note||'')}">first said ${esc(t.first_verdict)}, second check disagreed</span>`:'';
  return `<div class="ai">🤖 <b class="v-${esc(t.verdict)}">${esc(t.verdict)}</b> · ${esc(t.category)} — ${esc(t.summary)}${t.next_step?`<br><span class="small">Next: ${esc(t.next_step)}</span>`:''}<span class="small" style="opacity:.6"> (${Math.round((t.confidence||0)*100)}%, ${esc(t.model)})</span>${ver}${labelBtns(t)}</div>`;
}
function labelBtns(t){
  if(!t.etype)return '';
  const d=`data-e="${esc(t.etype)}" data-s="${esc(t.sig)}" data-p="${esc(t.profile)}"`;
  if(t.label)return `<div class="lbls">✓ You said: <b>${esc(LABEL_TXT[t.label]||t.label)}</b> <button class="lb" ${d} data-l="clear" onclick="labelTri(event,this)">undo</button></div>`;
  return `<div class="lbls">Was it? ${['actionable','noise','external'].map(l=>`<button class="lb" ${d} data-l="${l}" onclick="labelTri(event,this)">${LABEL_TXT[l]}</button>`).join('')}</div>`;
}
async function labelTri(ev,b){
  ev.stopPropagation(); const box=b.closest('.lbls'); const l=b.dataset.l;
  box.style.opacity=.5;
  const r=await getJ('/api/quality/label?'+new URLSearchParams({etype:b.dataset.e,sig:b.dataset.s,profile:b.dataset.p,label:l}));
  box.style.opacity=1;
  if(r.error){box.insertAdjacentHTML('beforeend',` <span class="small">${esc(r.error)}</span>`);return}
  const k=b.dataset.e+'|'+b.dataset.s+'|'+b.dataset.p, t=AITRIAGE[k]||{etype:b.dataset.e,sig:b.dataset.s,profile:b.dataset.p};
  t.label=l==='clear'?null:l; AITRIAGE[k]=t;
  (sumRows||[]).forEach(g=>{if(g.ai&&g.ai.etype===t.etype&&g.ai.sig===t.sig&&g.ai.profile===t.profile)g.ai.label=t.label});
  box.outerHTML=labelBtns(t);
}
async function aiSummarize(params,box){
  if(!AI_OK){box.innerHTML='<div class="small">Local model is off (see the 🤖 line at the top).</div>';return}
  box.innerHTML='<div class="aibox">🤖 Reading the lines on your machine… (can take up to a minute)</div>';
  const r=await getJ('/api/ai/summarize?'+new URLSearchParams(params));
  if(r.error){box.innerHTML=`<div class="small">${esc(r.error)}</div>`;return}
  const poll=async()=>{const j=await getJ('/api/ai/job?id='+r.id);
    if(j.status==='running')return setTimeout(poll,2500);
    box.innerHTML=`<div class="aibox">🤖 ${esc(j.answer||j.error||'')}</div>`};
  poll();
}
let aiTick=0;
// Account chips: collapsed to one summary line by default (problems still always show)
let ST_OPEN=false; try{ST_OPEN=localStorage.getItem('statusOpen')==='1'}catch(e){}
let LAST_ST=null;
function renderStatus(chips, vals){
  LAST_ST=[chips,vals];
  const bad=vals.filter(v=>!v.ok&&(v.error||'starting…')!=='starting…').length,
        connecting=vals.filter(v=>!v.ok&&(v.error||'starting…')==='starting…').length,
        ok=vals.filter(v=>v.ok).length, loading=vals.filter(v=>v.ok&&v.backfilling).length;
  const sum=`<span class="chip filter" id="stToggle" title="${ST_OPEN?'Hide':'Show'} the account list">${ST_OPEN?'▾':'▸'} Accounts: <b style="color:var(--ok)">${ok} connected</b>`+
    `${loading?` · ${loading} loading history`:''}${connecting?` · ${connecting} connecting`:''}`+
    `${bad?` · <b style="color:var(--err)">${bad} problem${bad>1?'s':''}</b>`:''}</span>`;
  // collapsed: only the accounts that need attention stay visible
  const shown=ST_OPEN?chips:chips.filter(c=>c.includes('chip bad'));
  $('status').innerHTML=sum+shown.join('');
}
document.addEventListener('click',e=>{
  if(e.target.closest&&e.target.closest('#stToggle')){
    ST_OPEN=!ST_OPEN; try{localStorage.setItem('statusOpen',ST_OPEN?'1':'0')}catch(_){}
    if(LAST_ST)renderStatus(...LAST_ST);
  }
});
async function status(){
  if(regTick++%3===0)loadRegress();
  if(aiTick++%6===0)aiStatus();
  try{
    const s=await getJ('/api/status'), now=Date.now(), vals=Object.values(s);
    vals.forEach(v=>v.profile&&knownProfiles.add(v.profile)); updateProfiles();
    const chips=Object.entries(s).map(([k,v])=>{
      if(!v.ok && (v.error||'starting…')==='starting…') return `<span class="chip" title="first pull in progress">◌ ${esc(k)} — connecting…</span>`;
      if(!v.ok) return `<span class="chip bad" title="${esc(v.error||'starting…')}">● ${esc(k)} — ${esc((v.error||'starting…').slice(0,90))}</span>`;
      const pct=v.backfilling?Math.round(100*(now-v.covered_from)/Math.max(1,now-v.target)):100;
      return `<span class="chip good" title="${v.groups} log groups · history loaded back to ${day(v.covered_from)}${v.sampled?` · ${v.sampled} times a log group was too busy to pull every line (errors still pulled)`:''}"><b>●</b> ${esc(k)} (${esc(v.account||'?')}) · ${v.groups} groups${v.state_machines?` · ${v.state_machines} state machines`:''}${v.lambdas?` · ${v.lambdas} lambdas`:''}${v.lambda_error?` · <span style="color:var(--sus)" title="${esc(v.lambda_error)}">deploys: ${/AccessDenied/.test(v.lambda_error)?'no permission':'error'}</span>`:''}${v.sfn_error?` · <span style="color:var(--sus)" title="${esc(v.sfn_error)}">step functions: ${/AccessDenied/.test(v.sfn_error)?'no permission':'error'}</span>`:''}${v.backfilling?` · loading ${pct}%`:''}${v.sampled?' · sampled':''}</span>`});
    renderStatus(chips, vals);
    const h=$('fHours').value, el=$('hist'), ok=vals.filter(v=>v.ok&&v.covered_from);
    if(h&&ok.length){
      const want=now-h*3600e3, oldest=Math.max(...ok.map(v=>v.covered_from));
      const done=ok.filter(v=>v.covered_from<=want+60e3).length;
      if(done<ok.length){
        const pct=Math.round(100*ok.reduce((s,v)=>s+Math.min(1,(now-v.covered_from)/(now-want)),0)/ok.length);
        el.style.display='block';
        el.innerHTML=`Loading history for this range<span class="track"><span class="fill" style="width:${pct}%"></span></span>${pct}% · ${done}/${ok.length} accounts done · all accounts loaded back to ${day(oldest)}`;
      } else el.style.display='none';
    } else el.style.display='none';
  }catch(e){}
}
function onRange(){ const h=$('fHours').value;
  if(h&&!['deploys','schedules','inventory','apis','digest','health','clients','tasks','trace'].includes(tab)) fetch('/api/backfill?hours='+h);   // these views don't need old logs
  refresh(null,true); status(); }
let qt; $('q').oninput=()=>{clearTimeout(qt);qt=setTimeout(()=>refresh(null,true),300)};
$('fHours').onchange=onRange; $('runGroup').onchange=()=>refresh(null,true); $('runProblems').onchange=()=>refresh(null,true);
$('trGo').onclick=startTrace; $('trSum').onclick=()=>{if(trJob)aiSummarize({kind:'trace',id:trJob},$('trBody').insertBefore(document.createElement('div'),$('trBody').firstChild))};
loadTriage(); setInterval(loadTriage,60000); $('trTerm').onkeydown=e=>{if(e.key==='Enter')startTrace()}; loadNotes(); $('invView').onchange=()=>refresh(null,true); $('invFlagged').onchange=()=>refresh(null,true);
$('rescan').onclick=async()=>{await getJ('/api/infra/rescan'+($('fProfile').value?'?profile='+encodeURIComponent($('fProfile').value):'')); $('rescan').textContent='scanning… (about a minute)'}; $('showMuted').onchange=()=>refresh(null,true); $('pFilter').onchange=renderSummary; $('dWin').onchange=()=>refresh(null,true); $('fProfile').onchange=()=>refresh(null,true);
$('fLevel').onchange=()=>{$('fLevel').dataset.touched=1;refresh(null,true)};
document.querySelectorAll('.tabs button').forEach(b=>b.onclick=()=>show(b.dataset.v));
document.querySelectorAll('#v-patterns th[data-k]').forEach(th=>th.onclick=()=>{const k=th.dataset.k;sortDir=sortKey===k?-sortDir:-1;sortKey=k;renderSummary()});
$('export').onchange=e=>{const f=e.target.value; if(!f)return; e.target.value='';
  const p=params(f.startsWith('events')); if(f==='summary.csv'&&!['patterns','all'].includes(tab))p.set('level',levelFor());
  location.href='/export/'+f+'?'+p};
$('pause').onclick=()=>{paused=!paused;$('pause').textContent=paused?'Resume':'Pause'};
$('notif').onclick=()=>Notification.requestPermission().then(p=>$('notif').textContent=p==='granted'?'Notifications on':'Notifications blocked');
if(window.Notification&&Notification.permission==='granted')$('notif').textContent='Notifications on';
$('notifySus').checked=store.get('notifySus')==='1'; $('notifySus').onchange=e=>store.set('notifySus',e.target.checked?'1':'0');
// deep links, e.g. /?tab=suspect&profile=anew&hours=168&q=timeout&grp=/aws/lambda/x
(()=>{const u=new URLSearchParams(location.search);
  if(u.get('profile')){knownProfiles.add(u.get('profile'));updateProfiles();$('fProfile').value=u.get('profile')}
  if(u.has('hours')){const h=u.get('hours'); if(![...$('fHours').options].some(o=>o.value===h)){const o=document.createElement('option');o.value=h;o.textContent=`Last ${h} hours`;$('fHours').insertBefore(o,$('fHours').lastElementChild)} $('fHours').value=h}
  if(u.get('q'))$('q').value=u.get('q');
  if(u.get('level')){const sel=$('fLevel'); if(![...sel.options].some(o=>o.value===u.get('level'))){const o=document.createElement('option');o.value=u.get('level');o.textContent=u.get('level');sel.appendChild(o)} sel.value=u.get('level'); sel.dataset.touched=1}
  if(u.get('grp'))grpFilter=u.get('grp');
  if(u.get('etype'))sigFilter={etype:u.get('etype'),sig:u.get('sig')||''};
  loadPrefs(); renderChips(); show(['errors','suspect','all','patterns','volume','deploys','partners','schedules','inventory','apis','digest','health','clients','tasks','runs','trace'].includes(u.get('tab'))?u.get('tab'):'clients');
  if(u.get('trace')){$('trTerm').value=u.get('trace'); show('trace'); startTrace()}})();
onRange(); tick(); setInterval(tick,5000); setInterval(status,5000);
</script></body></html>"""


# --------------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--config", help="path to config.json (optional)")
    ap.add_argument("--port", type=int)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--log", help="write output to this file (for running in the background with pythonw)")
    ap.add_argument("--list-profiles", action="store_true",
                    help="print the profiles/regions this app will watch, then exit")
    args = ap.parse_args()
    if args.log or sys.stdout is None:          # pythonw has no console
        f = open(args.log or os.path.join(HERE, "dashboard.log"), "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = f
        print(f"\n=== started {time.strftime('%Y-%m-%d %H:%M:%S')} ===")

    cfg = load_config(args.config)
    if args.port:
        cfg["port"] = args.port

    if args.list_profiles:
        print("python :", sys.executable)
        print("boto3  :", boto3.__version__)
        print("config :", os.environ.get("AWS_CONFIG_FILE", os.path.expanduser("~/.aws/config")))
        print("creds  :", os.environ.get("AWS_SHARED_CREDENTIALS_FILE",
                                         os.path.expanduser("~/.aws/credentials")))
        found = boto3.Session().available_profiles
        print(f"profiles found ({len(found)}):", ", ".join(found))
        for p, r in build_workers(cfg, None):
            print(f"  will watch {p}/{r}")
        return

    db = cfg["db_file"] if os.path.isabs(cfg["db_file"]) else os.path.join(HERE, cfg["db_file"])
    reset_old_db(db)
    slim_db(db, cfg)
    store = Store(db, cfg)
    aws_ops.init_db(store)
    aws_local.init_db(store)
    aws_quality.init_db(store)
    global LLM, AIJOBS, TRIAGE
    LLM = aws_local.LocalLLM(cfg)
    LLM.meter = lambda kind, i, o: aws_local.record_usage(store, "local", kind, i, o)
    AIJOBS = aws_local.Jobs(LLM, store)
    global HEALTH, DRAIN, PREFS, PICKER
    HEALTH = aws_health.Health(store, cfg, db)
    global PLAN
    PLAN = aws_claude_plan.Plan(store, HERE)
    PLAN.start(log=lambda m: HEALTH.event("warning", "claude_plan", "scan", m))
    HEALTH.plan = PLAN
    PREFS = aws_prefs.Prefs(store, cfg)
    global TASKS
    TASKS = aws_tasks.open_db(HERE, cfg)
    print(f"Tasks: {TASKS.path}")
    global PERSONAL, PRESEARCH
    PERSONAL = aws_personal.open_db(HERE, cfg)
    PRESEARCH = aws_personal.Researcher(PERSONAL, LLM, lambda: aws_research.api_key(cfg), HEALTH.event)
    PRESEARCH.start()
    print(f"Personal tasks: {PERSONAL.path} (researcher on, {LLM.model_for(aws_personal.MODEL_KIND)})")
    global INTAKE
    INTAKE = aws_intake.Intake(LLM, TASKS, cfg, HERE, lambda: sorted({w.profile for w in workers}))
    INTAKE.start()
    global CONTEXT
    CONTEXT = aws_context.Archive(LLM, cfg, HERE, lambda: sorted({w.profile for w in workers}), print, HEALTH.event)
    CONTEXT.start()
    global DRAFTS
    DRAFTS = aws_drafts.Drafts(LLM, CONTEXT, HERE, HEALTH.event, TASKS)
    INTAKE.drafts = DRAFTS
    CONTEXT.on_mail, CONTEXT.on_meeting, CONTEXT.after_run = DRAFTS.on_mail, DRAFTS.on_meeting, DRAFTS.maybe_rebuild_voice

    def status_inputs(client):          # what STATUS.md needs from the dashboard
        out = ["OPEN TASKS:"]
        for t in TASKS.list(status="open,in_progress,waiting,proposed", client=client, limit=40):
            out.append(f"- #{t['id']} [{t['status']}{'|due ' + t['due'] if t.get('due') else ''}] {t['title']}"
                       + (" (READY: PR/draft)" if t.get("pr_url") or t.get("draft") else ""))
        out.append("DEPLOYS (14 days):")
        for d in store.list_deploys(client, int(time.time() * 1000) - 14 * 86_400_000, None, 12):
            out.append(f"- {time.strftime('%m-%d %H:%M', time.localtime(d['deployed_at'] / 1000))} {d['function']} ({d.get('kind', '')})")
        out.append("DRAFTS WAITING:")
        out += [f"- #{x['id']} {x['channel']}: {(x.get('subject') or x.get('intent') or '')[:80]}" for x in DRAFTS.list("ready", client, 10)]
        return "\n".join(out)
    CONTEXT.status_inputs = status_inputs
    global REPOS
    REPOS = aws_repos.Undeployed(CONTEXT.root, print, HEALTH.event)
    REPOS.start()
    CONTEXT.repo_state = REPOS.text
    global WAITING, REPORTS, REPOCHECK
    WAITING = aws_waiting.Waiting(LLM, CONTEXT, DRAFTS, TASKS, HEALTH.event)
    WAITING.start()
    REPORTS = aws_reports.Reports(LLM, CONTEXT.root, CONTEXT.db, CONTEXT.lock, HEALTH.event)
    REPORTS.start()
    REPOCHECK = aws_repocheck.RepoCheck(CONTEXT.root, HERE, CONTEXT.db, CONTEXT.lock, store, HEALTH.event)
    REPOCHECK.start()
    print(f"Drafts: on (Gmail drafts {'allowed' if DRAFTS.gmail_can_draft() else 'need GMAIL_SIGN_IN again'})")
    print(f"Client context archive: {'on' if CONTEXT.enabled else 'off'} -> {CONTEXT.root}")
    global PRCLOSE
    PRCLOSE = aws_prclose.PRClose(TASKS, os.path.dirname(os.path.dirname(HERE)), print)
    PRCLOSE.start()
    global BRIEF
    BRIEF = aws_brief.Brief(LLM, TASKS, lambda: brief_context(store, workers, cfg), *aws_local.TEMPLATES["brief"])
    BRIEF.start()
    global UPDATES
    UPDATES = aws_updates.WeeklyUpdates(
        LLM, TASKS,
        lambda prof: aws_ops.report_markdown(aws_ops.client_report(store, workers, prof, 7, ops_helpers(store, workers, cfg))),
        lambda which: sorted(p for p in {w.profile for w in workers}
                             if not (PREFS and PREFS.asleep(p))
                             and (which == "all" or (PREFS and PREFS.priority(p) == "high"))))
    UPDATES.start()
    print("Daily intake:", f"on, {INTAKE.run_at} (Gmail {'signed in' if INTAKE.status()['gmail'] else 'NOT signed in'}, "
          f"Fireflies {'key set' if INTAKE.ff_key else 'NO key'})" if INTAKE.enabled else "off (intake.enabled in config.json)")
    PICKER = aws_local_picker = aws_prefs.ModelPicker(LLM, PREFS, HEALTH)
    if aws_local_picker.source == "dashboard":
        print(f"Local model picked in the dashboard: {LLM.model} (num_ctx {LLM.num_ctx})")
    aws_local.HOOKS.update(event=HEALTH.event, count=HEALTH.count, llm_call=HEALTH.llm_call)
    threading.excepthook = HEALTH.thread_hook
    store.on_status = HEALTH.status_change
    DRAIN = aws_health.DrainShadow(cfg)
    if DRAIN.active:            # Drain3 templates are the patterns: rename what's stored, then group live
        DRAIN.migrate(store, store.remap_sig, int(time.time() * 1000) - cfg["keep_hours"] * 3_600_000)
        store.regroup = DRAIN.resolve
    else:                       # shadow: only measure
        store.on_rows = DRAIN.feed_rows
        threading.Thread(target=DRAIN.seed, args=(store, int(time.time() * 1000) - cfg["keep_hours"] * 3_600_000),
                         daemon=True, name="drain3-seed").start()
    lc = cfg.get("local_llm") or {}
    HEALTH.event("info", "settings", "start",
                 f"model={LLM.model} num_ctx={LLM.num_ctx} parallel={LLM.gate.slots} "
                 f"max_input_chars={LLM.max_input_chars} triage_per_cycle={lc.get('triage_per_cycle', 6)} "
                 f"triage_every_minutes={lc.get('triage_every_minutes', 5)} drain3={DRAIN.mode}"
                 f"{'' if DRAIN.available else ' (not installed)'}"
                 + (f" ollama[{cfg['tuning_note']}]" if cfg.get("tuning_note") else ""))
    global CODE, EXTRA_RX
    EXTRA_RX[:] = [re.compile(x, re.I) for x in cfg["record_count_patterns"]]
    store.keep_info = lambda m: aws_ops.extract_count(m, EXTRA_RX) is not None   # run record counts need these lines
    root = cfg["repos_root"] or os.path.dirname(HERE)
    rf = cfg["repos_file"] if os.path.isabs(cfg["repos_file"]) else os.path.join(HERE, cfg["repos_file"])
    CODE = aws_ops.CodeIndex(root, rf)

    workers = build_workers(cfg, store)
    if not workers:
        sys.exit("No AWS profiles found. Check ~/.aws/config and ~/.aws/credentials.")

    # On Windows, SO_REUSEADDR lets a second copy silently share the port with an old one,
    # so the browser may keep talking to the stale process. Refuse instead.
    ThreadingHTTPServer.allow_reuse_address = os.name != "nt"
    try:
        server = ThreadingHTTPServer(("127.0.0.1", cfg["port"]), make_handler(store, workers, cfg))
    except OSError:
        sys.exit(f"Port {cfg['port']} is already in use - is another copy of the feed still running? "
                 f"Stop it (Ctrl+C in its window) or use --port.")

    def pruner():
        """Drop lines from accounts no longer watched and hand freed space back to the disk."""
        keys = [w.key for w in workers]
        n = 0
        while True:
            time.sleep(300 if n else 60)      # first pass a minute after start, then every 5 minutes
            now = int(time.time() * 1000)
            # first pass: everything loaded (fills the hours a restart missed), then the last 3h
            since = now - (cfg["keep_hours"] if n == 0 else 3) * 3_600_000
            store.rollup(since, now)          # keep the hourly baseline current
            try:
                aws_ops.rollup_runs(store, workers, since, now, EXTRA_RX)
            except Exception as ex:
                print("run rollup failed:", ex)
                HEALTH.event("error", "rollup", "runs", f"{type(ex).__name__}: {ex}")
            n += 1
            skipped, store.info_skipped = store.info_skipped, 0
            if skipped:
                HEALTH.count("store:info_repeats_skipped", skipped)
            DRAIN.prune(now - cfg["keep_hours"] * 3_600_000)
            if n % 288 == 0:
                HEALTH.prune()
            if n % 3 == 0:
                store.delete_orphans(now - cfg["keep_hours"] * 3_600_000, keys)
                store.prune_baseline(cfg["baseline_days"])
                store.shrink()
    threading.Thread(target=pruner, daemon=True).start()
    TRIAGE = aws_local.Triage(LLM, store, workers, cfg, lambda eid: store.context(eid, 120_000, 30_000))
    TRIAGE.prefs = PREFS

    def on_wake(prof):
        for w in workers:
            if w.profile == prof and w.infra:
                w.infra.wake.set()             # rescan infrastructure right away
        HEALTH.event("info", "settings", "wake", f"{prof} opened - loading it (awake {PREFS.wake_hours:g}h)")
    PREFS.on_wake = on_wake
    TRIAGE.start()
    global QUALITY
    QUALITY = aws_quality.Quality(LLM, store, TASKS, cfg, HERE, AIJOBS,
                                  lambda d, win: deploy_check(store, workers, d, win), HEALTH.event)
    QUALITY.drafts = DRAFTS
    QUALITY.start()
    st = LLM.check(force=True)
    print("Local model:", st["detail"])
    if not st["ok"] and LLM.enabled:
        def wait_local():
            # Ollama often starts at logon a little after the dashboard: say when it's there
            t0 = time.time()
            while time.time() - t0 < OLLAMA_WAIT_S:
                time.sleep(10)
                s = LLM.check(force=True)
                if s["ok"]:
                    print(f"Local model: {s['detail']} (after {time.time() - t0:.0f}s)", flush=True)
                    return
            print(f"Local model: still not ready after {OLLAMA_WAIT_S}s - {LLM.check(force=True)['detail']}", flush=True)
            HEALTH.event("warning", "local_model", "start", f"Ollama not ready {OLLAMA_WAIT_S}s after start")
        threading.Thread(target=wait_local, daemon=True).start()

    print(f"Watching {len(workers)} profile/region pair(s):")
    for w in workers:
        print(f"  - {w.key}")
        if cfg["infra_scan"]:
            w.infra = aws_infra.InfraScanner(w.profile, w.region, cfg, store)
            w.infra.asleep = (lambda p: (lambda: PREFS.asleep(p)))(w.profile)
            w.infra.start()
        store.set_status(w.key, ok=False, profile=w.profile, region=w.region, error="starting…")
        w.start()

    url = f"http://127.0.0.1:{cfg['port']}"
    print(f"Feed: {url}   (Ctrl+C to stop)")
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
