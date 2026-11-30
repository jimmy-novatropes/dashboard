"""
Report runner (+ nightly reconciliation / data-health checks): the tower runs each client repo's READ-ONLY report
scripts on a schedule, keeps every output, and shows only what changed since the last run.

Convention: a repo opts in with tools/reports.json - only commands listed there ever run (listing one = you confirm
it only reads):
  {"reports": [
     {"name": "sync_audit", "command": "python tools/sync_audit.py", "schedule": "daily 02:30",
      "timeout_s": 900, "output_file": "REPORT.md"},
     {"name": "data_health", "command": "python tools/data_health.py", "schedule": "weekly mon 03:00"}]}
  schedule: "hourly" | "daily HH:MM" | "weekly mon HH:MM" (tower time). output_file: a file the script writes
  (relative to the repo); without it stdout + stderr is the report. Scripts get REPORT_RUN=1 in the environment.
Outputs: <repo>\_reports\<name>\<YYYY-MM-DD_HHMM>.md (self-gitignored). Delta vs the previous run (timestamps and
durations ignored), summarised by the cloud model when something changed. Failed runs are flagged.
"""
import difflib
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time

# ------------------------------------------------------------------ settings
MANIFEST = os.path.join("tools", "reports.json")
OUT_DIR = "_reports"
CHECK_EVERY_S = 300
KEEP_RUNS = 60                       # outputs kept per report
DEFAULT_TIMEOUT_S = 900
MAX_OUTPUT_CHARS = 400_000
RUNNERS = ("python", "python3", "py", "node")      # first word of a command; nothing else runs (no shell)
VENV_PY = [os.path.join(".venv", "Scripts", "python.exe"), os.path.join("venv", "Scripts", "python.exe"),
           os.path.join(".venv", "bin", "python"), os.path.join("venv", "bin", "python")]
SKIP_FOLDERS = {"dashboard", "claude outputs"}
CANDIDATE_RX = re.compile(r"^(check_|verify_|audit_).*\.py$|(audit|report|gap|reconcil|health)[^/\\]*\.py$", re.I)
CANDIDATE_SKIP_DIRS = {".git", "node_modules", "venv", ".venv", "__pycache__", "_context", OUT_DIR, "graphify-out",
                       ".serverless", "Claude outputs", "archive"}
VOLATILE = [re.compile(p) for p in (r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?(\.\d+)?(Z|[+-]\d{2}:?\d{2})?",
                                    r"\b\d+(\.\d+)?\s?(ms|s|sec|seconds)\b", r"\b(took|elapsed|duration)[^\n]{0,30}")]
DELTA_MODEL_CHARS = 12_000
MODEL_KIND = "context"
DELTA_SYSTEM = ("You compare two runs of a read-only data check for a client integration (HubSpot / NetSuite / "
                "Stripe / ...). Given the diff (- previous, + now), say in at most 3 short bullets what changed and "
                "whether it needs action (new mismatches, orphans, failures growing). Plain text, no preamble.")
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _now_ms():
    return int(time.time() * 1000)


def _norm(text):
    out = []
    for l in text.splitlines():
        for rx in VOLATILE:
            l = rx.sub("~", l)
        out.append(l.rstrip())
    return out


def due(schedule, last_ms, now=None):
    now = now or time.time()
    lt = time.localtime(now)
    s = (schedule or "daily 02:30").lower().split()
    if s[0] == "hourly":
        return now - (last_ms or 0) / 1000 >= 3600
    hm = s[-1] if ":" in s[-1] else "02:30"
    h, m = (int(x) for x in hm.split(":"))
    slot = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, h, m, 0, 0, 0, -1))
    if s[0] == "weekly":
        wd = WEEKDAYS.index(s[1][:3]) if len(s) > 2 and s[1][:3] in WEEKDAYS else 0
        slot -= ((lt.tm_wday - wd) % 7) * 86400
    if now < slot:
        slot -= 7 * 86400 if s[0] == "weekly" else 86400
    return (last_ms or 0) / 1000 < slot


class Reports(threading.Thread):
    def __init__(self, llm, root, db, lock, event=lambda *a: None):
        super().__init__(daemon=True, name="reports")
        self.llm, self.root, self.db, self.lock, self.event = llm, root, db, lock, event
        with self.lock:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS report_runs(repo TEXT, name TEXT, at INTEGER, secs REAL, exit INTEGER,
                    status TEXT, added INTEGER, removed INTEGER, delta TEXT, path TEXT, error TEXT,
                    PRIMARY KEY(repo, name, at));""")
            self.db.commit()
        self.running, self.last_error = set(), None

    def _q(self, sql, p=()):
        with self.lock:
            cur = self.db.execute(sql, p)
            self.db.commit()
            return cur.fetchall()

    # ---------------------------------------------------------------- manifests
    def manifests(self):
        out = []
        try:
            names = sorted(os.listdir(self.root), key=str.lower)
        except OSError:
            return out
        for d in names:
            p = os.path.join(self.root, d)
            if d.startswith((".", "_")) or d.lower() in SKIP_FOLDERS:
                continue
            mf = os.path.join(p, MANIFEST)
            if not os.path.isfile(mf):
                continue
            try:
                data = json.load(open(mf, encoding="utf-8"))
                reps = data.get("reports") if isinstance(data, dict) else data
                for r in reps or []:
                    if r.get("name") and r.get("command") and not r.get("disabled"):
                        out.append({**r, "repo": d, "path": p})
            except (OSError, ValueError, AttributeError) as ex:
                out.append({"repo": d, "path": p, "name": "(tools/reports.json)", "command": "",
                            "error": f"can't read: {ex}"[:200]})
        return out

    def candidates(self, repo_dir, registered=()):
        found = []
        for base, dirs, files in os.walk(repo_dir):
            dirs[:] = [x for x in dirs if x not in CANDIDATE_SKIP_DIRS and not x.startswith(".")]
            if base[len(repo_dir):].count(os.sep) > 3:
                dirs[:] = []
            for f in files:
                if CANDIDATE_RX.search(f):
                    rel = os.path.relpath(os.path.join(base, f), repo_dir).replace("\\", "/")
                    if not any(rel in c for c in registered):
                        found.append(rel)
        return sorted(found)[:30]

    # ---------------------------------------------------------------- one run
    def _argv(self, r):
        argv = shlex.split(r["command"], posix=(os.name != "nt"))
        argv = [a.strip('"') for a in argv]
        if not argv or argv[0].lower() not in RUNNERS:
            raise ValueError(f"command must start with {' / '.join(RUNNERS)} (no shell)")
        if argv[0].lower() in ("python", "python3", "py"):
            venv = next((os.path.join(r["path"], v) for v in VENV_PY if os.path.isfile(os.path.join(r["path"], v))), None)
            argv[0] = venv or sys.executable
        if len(argv) > 1 and not argv[1].startswith("-"):
            script = os.path.realpath(os.path.join(r["path"], argv[1]))
            if not script.startswith(os.path.realpath(r["path"])):
                raise ValueError("the script must be inside the repo")
        return argv

    def run_one(self, r):
        key = (r["repo"], r["name"])
        if key in self.running:
            return None
        self.running.add(key)
        t0 = time.time()
        at = _now_ms()
        try:
            try:
                argv = self._argv(r)
            except ValueError as ex:
                self._q("INSERT OR REPLACE INTO report_runs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (r["repo"], r["name"], at, 0, -1, "failed", 0, 0, "", "", str(ex)))
                self.event("warning", "reports", f"{r['repo']}/{r['name']}", f"not run: {ex}")
                return "failed"
            env = {**os.environ, "REPORT_RUN": "1", "PYTHONIOENCODING": "utf-8"}
            ofile = os.path.join(r["path"], r["output_file"]) if r.get("output_file") else None
            before = os.path.getmtime(ofile) if ofile and os.path.exists(ofile) else 0
            err = ""
            try:
                p = subprocess.run(argv, cwd=r["path"], capture_output=True, timeout=int(r.get("timeout_s") or DEFAULT_TIMEOUT_S),
                                   env=env, stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                code, out = p.returncode, (p.stdout + b"\n" + p.stderr).decode("utf-8", "replace").strip()
            except subprocess.TimeoutExpired:
                code, out, err = -2, "", "timed out"
            except OSError as ex:
                code, out, err = -1, "", f"{type(ex).__name__}: {ex}"
            if ofile and os.path.exists(ofile) and os.path.getmtime(ofile) > before:
                body = open(ofile, encoding="utf-8", errors="replace").read()
                if code:
                    body += "\n\n--- console (exit code %d) ---\n%s" % (code, out[-5000:])
            else:
                body = out
            body = body[:MAX_OUTPUT_CHARS]
            d = os.path.join(r["path"], OUT_DIR, re.sub(r"[^\w.-]", "_", r["name"]))
            os.makedirs(d, exist_ok=True)
            gi = os.path.join(r["path"], OUT_DIR, ".gitignore")
            if not os.path.exists(gi):
                open(gi, "w", encoding="utf-8").write("# report outputs: local only, never commit\n*\n")
            path = os.path.join(d, time.strftime("%Y-%m-%d_%H%M%S", time.localtime(at / 1000)) + ".md")
            with open(path, "w", encoding="utf-8") as f:
                f.write(f"<!-- {r['repo']} / {r['name']} - {r['command']} - exit {code} - "
                        f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(at / 1000))} -->\n{body}\n")
            prev = self._q("SELECT path FROM report_runs WHERE repo=? AND name=? AND path != '' AND path != ? AND exit = 0 "
                           "ORDER BY at DESC LIMIT 1", (r["repo"], r["name"], path))
            added = removed = 0
            delta, status = "", "failed" if code or err else "first run"
            if prev and os.path.exists(prev[0][0]) and status != "failed":
                old = open(prev[0][0], encoding="utf-8", errors="replace").read().split("\n", 1)[-1]
                diff = [l for l in difflib.unified_diff(_norm(old), _norm(body), lineterm="", n=0)
                        if not l.startswith(("---", "+++", "@@"))]
                added = sum(1 for l in diff if l.startswith("+"))
                removed = sum(1 for l in diff if l.startswith("-"))
                status = "changed" if diff else "unchanged"
                if diff:
                    try:
                        delta = str(self.llm.chat(DELTA_SYSTEM, f"REPORT {r['repo']} / {r['name']}\n" + "\n".join(diff)[:DELTA_MODEL_CHARS],
                                                  max_tokens=900, kind=MODEL_KIND) or "").strip()
                    except Exception as ex:
                        delta = f"(no summary: {type(ex).__name__})"
                    if not delta:
                        delta = "\n".join(diff[:12])
            self._q("INSERT OR REPLACE INTO report_runs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (r["repo"], r["name"], at, round(time.time() - t0, 1), code, status, added, removed, delta[:3000],
                     path, err or ("" if not code else out[-500:])))
            if status in ("failed", "changed"):
                self.event("warning" if status == "failed" else "info", "reports", f"{r['repo']}/{r['name']}",
                           f"{status}{': ' + delta[:250] if delta else ''}{' ' + err if err else ''}")
            old = self._q("SELECT path FROM report_runs WHERE repo=? AND name=? ORDER BY at DESC LIMIT -1 OFFSET ?",
                          (r["repo"], r["name"], KEEP_RUNS))
            for (pp,) in old:
                try:
                    if pp:
                        os.remove(pp)
                except OSError:
                    pass
            self._q("DELETE FROM report_runs WHERE repo=? AND name=? AND at NOT IN (SELECT at FROM report_runs WHERE "
                    "repo=? AND name=? ORDER BY at DESC LIMIT ?)", (r["repo"], r["name"], r["repo"], r["name"], KEEP_RUNS))
            return status
        finally:
            self.running.discard(key)

    def tick(self):
        for r in self.manifests():
            if r.get("error"):
                continue
            last = self._q("SELECT MAX(at) FROM report_runs WHERE repo=? AND name=?", (r["repo"], r["name"]))[0][0]
            if due(r.get("schedule"), last):
                self.run_one(r)

    def run(self):
        time.sleep(180)
        while True:
            try:
                self.tick()
                self.last_error = None
            except Exception as ex:
                self.last_error = f"{type(ex).__name__}: {ex}"[:300]
                self.event("warning", "reports", "loop", self.last_error)
            time.sleep(CHECK_EVERY_S)

    # ---------------------------------------------------------------- reading
    def latest(self, client=""):
        n = lambda s: re.sub(r"[^a-z0-9]", "", str(s).lower())
        out = []
        for r in self.manifests():
            if client and n(r["repo"]) != n(client):
                continue
            row = self._q("SELECT at, secs, exit, status, added, removed, delta, path, error FROM report_runs WHERE "
                          "repo=? AND name=? ORDER BY at DESC LIMIT 1", (r["repo"], r["name"]))
            keys = ["at", "secs", "exit", "status", "added", "removed", "delta", "path", "error"]
            out.append({"repo": r["repo"], "name": r["name"], "command": r.get("command", ""),
                        "schedule": r.get("schedule", "daily 02:30"), "manifest_error": r.get("error", ""),
                        **(dict(zip(keys, row[0])) if row else {"status": "not run yet"})})
        return out

    def text(self, client=""):
        rows = self.latest(client)
        if not rows:
            return ("REPORTS: none registered" + (f" for {client}" if client else "") + f". A repo opts in with {MANIFEST} "
                    "(see aws_reports.py); reports(client, candidates=True) lists scripts that look like checks.")
        out = ["REPORTS (latest run each):"]
        for r in rows:
            when = time.strftime("%m-%d %H:%M", time.localtime(r["at"] / 1000)) if r.get("at") else "-"
            out.append(f"- {r['repo']} / {r['name']} [{r['schedule']}] {when}: {r['status']}"
                       + (f" (+{r['added']} / -{r['removed']} lines)" if r.get("status") == "changed" else "")
                       + (f" - {r['error'] or r['manifest_error']}" if r.get("error") or r.get("manifest_error") else "")
                       + (f"\n  {r['delta']}" if r.get("delta") else ""))
        return "\n".join(out)

    def short(self):
        since = _now_ms() - 26 * 3_600_000
        rows = self._q("SELECT repo, name, status, delta FROM report_runs WHERE at >= ? AND status IN ('changed','failed') "
                       "ORDER BY at DESC", (since,))
        if not rows:
            return ""
        return "Reports changed / failed since yesterday: " + "; ".join(
            f"{r}/{n} {s}" + (f" ({d.splitlines()[0][:120]})" if d else "") for r, n, s, d in rows[:8])

    def output(self, repo, name, max_chars=20000):
        row = self._q("SELECT path FROM report_runs WHERE repo=? AND name=? AND path != '' ORDER BY at DESC LIMIT 1", (repo, name))
        if not row or not os.path.exists(row[0][0]):
            return {"error": "no output yet"}
        t = open(row[0][0], encoding="utf-8", errors="replace").read()
        return {"text": t[:max_chars], "chars": len(t), "cut": len(t) > max_chars, "path": row[0][0]}

    def api(self, path, q):
        if path == "/api/reports":
            return {"rows": self.latest(q.get("client", "")), "text": self.text(q.get("client", "")) if q.get("as_text") else ""}
        if path == "/api/reports/output":
            return self.output(q.get("repo", ""), q.get("name", ""), int(q.get("max_chars") or 20000))
        if path == "/api/reports/run":
            m = [r for r in self.manifests() if r["repo"] == q.get("repo") and r["name"] == q.get("name") and not r.get("error")]
            if not m:
                return {"error": "no such registered report (repo + name from tools/reports.json)"}
            threading.Thread(target=self.run_one, args=(m[0],), daemon=True).start()
            return {"started": True}
        if path == "/api/reports/candidates":
            n = lambda s: re.sub(r"[^a-z0-9]", "", str(s).lower())
            want = q.get("client", "")
            out = {}
            for d in sorted(os.listdir(self.root), key=str.lower):
                p = os.path.join(self.root, d)
                if d.startswith((".", "_")) or d.lower() in SKIP_FOLDERS or not os.path.isdir(os.path.join(p, ".git")):
                    continue
                if want and n(d) != n(want):
                    continue
                reg = [r["command"] for r in self.manifests() if r["repo"] == d]
                c = self.candidates(p, reg)
                if c:
                    out[d] = c
            return {"candidates": out}
        return {"error": "unknown"}
