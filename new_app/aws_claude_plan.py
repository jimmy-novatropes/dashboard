"""
Claude plan usage (all models) for the Health tab.

Claude's plan limits (Pro / Max / Team) have no API. What we can count: Claude Code and Cowork (desktop)
write every reply's token usage to session logs on each computer (~/.claude/projects/**/*.jsonl and the
Claude app's local session folders). This module reads them:
  - on the tower: the dashboard scans the tower's logs every SCAN_EVERY_S;
  - on the laptop: the connector (mcp_server.py) scans the laptop's logs and pushes the rows to the tower.
Messages are deduplicated by message id, so scanning the same log twice never counts twice.

Not on disk, so not counted: claude.ai chats (web / phone / desktop chat) and cloud sessions. To bridge that,
type the "%" from claude.ai -> Settings -> Usage into the Health tab now and then ("Plan %"): the dashboard
works out what 1% is worth and projects when you hit 100%.

Weighting: plan limits follow compute, not raw tokens - a re-read (cache read) is far cheaper than new
output, and Opus costs more than Sonnet. So usage is weighted with API list prices (PRICES below) and shown
as "API-equivalent $". You don't pay this; it's only a fair yardstick across models and token kinds.
"""
import datetime
import glob
import json
import os
import socket
import threading
import time

# ------------------------------------------------------------------ settings
LOG_ROOTS = [                         # folders searched (recursively) for session logs (*.jsonl)
    "~/.claude/projects",                                  # Claude Code (CLI, IDE, claude_panes)
    "~/.claude-alt/projects",                              # Claude Code, second-account profile (CLAUDE_CONFIG_DIR)
    "$APPDATA/Claude/local-agent-mode-sessions",          # Cowork (desktop app) local sessions
    "$APPDATA/Claude/claude-code-sessions",               # Claude Code inside the desktop app
    "~/Library/Application Support/Claude/local-agent-mode-sessions",   # (Mac)
]
SKIP_DIRS = {"Cache", "Code Cache", "GPUCache", "IndexedDB", "Local Storage", "blob_storage", "node_modules",
             "vm_bundles", "Crashpad", "logs", "Session Storage", "Service Worker", "shared_proto_db", ".git"}
SCAN_EVERY_S = 300                    # how often the logs are re-read (only new bytes are read)
KEEP_DAYS = 60                        # rows kept in errors.db
FIRST_SCAN_DAYS = 14                  # first scan: only files changed in the last N days
PUSH_BATCH = 1000                     # laptop -> tower rows per request
PRICES = {                            # $ per 1M tokens (input, output) - API list prices, used only as weights
    "opus": (5.0, 25.0), "sonnet": (3.0, 15.0), "haiku": (1.0, 5.0), "fable": (5.0, 25.0)}
DEFAULT_PRICE = (3.0, 15.0)
CACHE_WRITE_X = 1.25                  # cache write = 1.25 x input price
CACHE_READ_X = 0.10                   # cache read (re-reading the conversation) = 0.1 x input price
DEFAULT_RESET_WEEKDAY = None          # 0=Monday..6=Sunday; None = rolling 7 days until set on the Health tab
DEFAULT_RESET_HOUR = 0
WARN_PCT = 80                         # estimated plan % above this = warning
RATE_HOURS = 24                       # projection uses the usage rate of the last N hours
BIG_SESSION_SHARE_PCT = 25            # one session above this share of the week = "start fresh" hint
OPUS_SHARE_PCT = 70                   # Opus above this share of the week = "use Sonnet for routine work" hint
STATE_NAME = "claude_plan_state_{role}.json"   # read positions per log file (git-ignored)

DAY_MS = 86_400_000


def _now_ms():
    return int(time.time() * 1000)


def _price(model):
    m = (model or "").lower()
    return next((p for k, p in PRICES.items() if k in m), DEFAULT_PRICE)


def weight_usd(model, inp, out, cw, cr):
    pi, po = _price(model)
    return (inp * pi + cw * pi * CACHE_WRITE_X + cr * pi * CACHE_READ_X + out * po) / 1e6


def family(model):
    m = (model or "").lower()
    return next((k.capitalize() for k in PRICES if k in m), model or "?")


# ================================================================== reading the logs (tower + laptop)
def _roots():
    out = []
    for r in LOG_ROOTS:
        p = os.path.expanduser(os.path.expandvars(r))
        if "%" in p or "$" in p or not os.path.isdir(p):
            continue
        out.append(os.path.normpath(p))
    return out


def _source(path):
    p = path.replace("\\", "/").lower()
    if "local-agent-mode-sessions" in p:
        return "Cowork (desktop)"
    if "claude-code-sessions" in p:
        return "Claude Code (desktop app)"
    return "Claude Code"


def _ts(s):
    try:
        return int(datetime.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp() * 1000)
    except (ValueError, TypeError):
        return 0


def parse_line(line, path, host):
    """One JSONL line -> usage row, or None. Only Claude models count (claude_on_ollama runs are skipped)."""
    if '"usage"' not in line:
        return None
    try:
        d = json.loads(line)
    except ValueError:
        return None
    m = d.get("message") if isinstance(d, dict) else None
    if not isinstance(m, dict) or not isinstance(m.get("usage"), dict):
        return None
    model = str(m.get("model") or "")
    if not model.lower().startswith("claude"):
        return None                              # "<synthetic>", Ollama models, ...
    u = m["usage"]
    inp, out = int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0)
    cw, cr = int(u.get("cache_creation_input_tokens") or 0), int(u.get("cache_read_input_tokens") or 0)
    if not (inp or out or cw or cr):
        return None
    at = _ts(d.get("timestamp"))
    if not at:
        return None
    mid = m.get("id") or d.get("uuid") or f"{path}:{at}"
    cwd = d.get("cwd") or ""
    project = os.path.basename(cwd.replace("\\", "/").rstrip("/")) if cwd else os.path.basename(os.path.dirname(path))
    return {"key": f"{mid}:{d.get('requestId') or ''}", "host": host, "at": at, "model": model,
            "project": project[:120], "session": str(d.get("sessionId") or os.path.splitext(os.path.basename(path))[0])[:64],
            "source": _source(path), "sidechain": 1 if d.get("isSidechain") else 0,
            "inp": inp, "out": out, "cw": cw, "cr": cr, "usd": round(weight_usd(model, inp, out, cw, cr), 6)}


class Scanner:
    """Reads only the new bytes of each session log since the last scan (positions kept in a state file)."""

    def __init__(self, state_dir, role, host=None):
        self.path = os.path.join(state_dir, STATE_NAME.format(role=role))
        self.host = host or socket.gethostname()
        self.lock = threading.Lock()
        try:
            self.pos = json.load(open(self.path, encoding="utf-8"))
        except (OSError, ValueError):
            self.pos = {}
        self.last_scan, self.last_error, self.files = 0, None, 0

    def _files(self):
        cut = time.time() - FIRST_SCAN_DAYS * 86400
        for root in _roots():
            for dp, dns, fns in os.walk(root):
                dns[:] = [d for d in dns if d not in SKIP_DIRS]
                for fn in fns:
                    if fn.endswith(".jsonl"):
                        f = os.path.join(dp, fn)
                        try:
                            st = os.stat(f)
                        except OSError:
                            continue
                        if f in self.pos or st.st_mtime >= cut:
                            yield f, st.st_size

    def scan(self):
        """-> (rows, new_positions). Call commit(new_positions) once the rows are stored."""
        rows, newpos, n = [], {}, 0
        min_at = _now_ms() - KEEP_DAYS * DAY_MS
        for f, size in self._files():
            n += 1
            start = self.pos.get(f, 0)
            if size < start:                     # file was rewritten: read it again (dedupe keeps it right)
                start = 0
            if size == start:
                continue
            try:
                with open(f, "rb") as fh:
                    fh.seek(start)
                    data = fh.read(size - start)
            except OSError:
                continue
            end = data.rfind(b"\n")
            if end < 0:
                continue                         # no complete line yet
            for line in data[:end].decode("utf-8", "replace").splitlines():
                r = parse_line(line, f, self.host)
                if r and r["at"] >= min_at:
                    rows.append(r)
            newpos[f] = start + end + 1
        self.files = n
        return rows, newpos

    def commit(self, newpos):
        with self.lock:
            self.pos.update(newpos)
            live = {f for f in self.pos if os.path.exists(f)}
            self.pos = {f: p for f, p in self.pos.items() if f in live}
            tmp = self.path + ".tmp"
            try:
                json.dump(self.pos, open(tmp, "w", encoding="utf-8"))
                os.replace(tmp, self.path)
            except OSError as ex:
                self.last_error = f"state file: {ex}"
        self.last_scan = _now_ms()


def start_pusher(state_dir, post, log=lambda *a: None):
    """Laptop side (mcp_server.py): scan this computer's logs and post them to the dashboard.
    post(path, payload) -> dict. Positions only advance after the dashboard accepted the rows."""
    sc = Scanner(state_dir, "connector")

    def loop():
        time.sleep(20)
        while True:
            try:
                rows, newpos = sc.scan()
                ok = True
                for i in range(0, len(rows), PUSH_BATCH):
                    r = post("/api/claude_plan/push", {"host": sc.host, "rows": rows[i:i + PUSH_BATCH]})
                    if not isinstance(r, dict) or r.get("error"):
                        ok = False
                        break
                if ok:
                    if not rows:
                        post("/api/claude_plan/push", {"host": sc.host, "rows": []})   # "still alive"
                    sc.commit(newpos)
            except Exception as ex:
                log(f"claude plan pusher: {type(ex).__name__}: {ex}")
            time.sleep(SCAN_EVERY_S)
    threading.Thread(target=loop, daemon=True, name="claude-plan-push").start()
    return sc


# ================================================================== store + stats (dashboard on the tower)
class Plan:
    def __init__(self, store, state_dir):
        self.store = store
        self.scanner = Scanner(state_dir, "dashboard")
        with store.lock:
            store.db.executescript("""
                CREATE TABLE IF NOT EXISTS claude_plan_msgs(key TEXT PRIMARY KEY, host TEXT, at INTEGER, model TEXT,
                    project TEXT, session TEXT, source TEXT, sidechain INTEGER,
                    inp INTEGER, out INTEGER, cw INTEGER, cr INTEGER, usd REAL);
                CREATE INDEX IF NOT EXISTS ix_cpm_at ON claude_plan_msgs(at);
                CREATE TABLE IF NOT EXISTS claude_plan_marks(at INTEGER, pct REAL);
                CREATE TABLE IF NOT EXISTS claude_plan_meta(k TEXT PRIMARY KEY, v TEXT);
            """)
            store.db.commit()
        self.last_error = None

    # ---- writes
    def add_rows(self, rows, host=None):
        cols = ("key", "host", "at", "model", "project", "session", "source", "sidechain", "inp", "out", "cw", "cr", "usd")
        vals = []
        for r in rows or []:
            if not isinstance(r, dict) or not r.get("key") or not r.get("at"):
                continue
            vals.append(tuple(r.get(c) if c != "host" else (r.get("host") or host) for c in cols))
        with self.store.lock:
            if vals:
                self.store.db.executemany(
                    f"INSERT INTO claude_plan_msgs({','.join(cols)}) VALUES({','.join('?' * len(cols))}) "
                    "ON CONFLICT(key) DO UPDATE SET out=MAX(out, excluded.out), inp=MAX(inp, excluded.inp), "
                    "cw=MAX(cw, excluded.cw), cr=MAX(cr, excluded.cr), usd=MAX(usd, excluded.usd)", vals)
            if host:
                self.store.db.execute("INSERT OR REPLACE INTO claude_plan_meta(k, v) VALUES(?, ?)",
                                      (f"seen:{host}", str(_now_ms())))
            self.store.db.commit()
        return len(vals)

    def set_meta(self, k, v):
        with self.store.lock:
            self.store.db.execute("INSERT OR REPLACE INTO claude_plan_meta(k, v) VALUES(?, ?)", (k, str(v)))
            self.store.db.commit()

    def meta(self):
        with self.store.lock:
            return dict(self.store.db.execute("SELECT k, v FROM claude_plan_meta").fetchall())

    def mark(self, pct=None, reset_weekday=None, reset_hour=None):
        if reset_weekday not in (None, ""):
            self.set_meta("reset_weekday", "" if str(reset_weekday) == "-1" else int(reset_weekday) % 7)
        if reset_hour not in (None, ""):
            self.set_meta("reset_hour", max(0, min(23, int(reset_hour))))
        if pct not in (None, ""):
            p = float(pct)
            if not 0 <= p <= 100:
                raise ValueError("Plan % must be 0-100")
            with self.store.lock:
                self.store.db.execute("INSERT INTO claude_plan_marks(at, pct) VALUES(?, ?)", (_now_ms(), p))
                self.store.db.commit()
        return {"ok": True}

    def prune(self):
        cut = _now_ms() - KEEP_DAYS * DAY_MS
        with self.store.lock:
            self.store.db.execute("DELETE FROM claude_plan_msgs WHERE at < ?", (cut,))
            self.store.db.execute("DELETE FROM claude_plan_marks WHERE at < ?", (cut,))
            self.store.db.commit()

    def start(self, log=lambda *a: None):
        def loop():
            n = 0
            while True:
                try:
                    rows, newpos = self.scanner.scan()
                    self.add_rows(rows, self.scanner.host)
                    self.scanner.commit(newpos)
                    if n % 288 == 0:
                        self.prune()
                    self.last_error = None
                except Exception as ex:
                    self.last_error = f"{type(ex).__name__}: {ex}"
                    log(self.last_error)
                n += 1
                time.sleep(SCAN_EVERY_S)
        threading.Thread(target=loop, daemon=True, name="claude-plan-scan").start()

    # ---- stats
    def week_start(self, now, meta):
        wd, hr = meta.get("reset_weekday", ""), meta.get("reset_hour", "")
        wd = DEFAULT_RESET_WEEKDAY if wd == "" else int(wd)
        hr = DEFAULT_RESET_HOUR if hr == "" else int(hr)
        if wd is None:
            return now - 7 * DAY_MS, None, hr
        lt = time.localtime(now / 1000)
        days_back = (lt.tm_wday - wd) % 7
        base = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday - days_back, hr, 0, 0, 0, 0, -1)) * 1000
        if base > now:
            base = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday - days_back - 7, hr, 0, 0, 0, 0, -1)) * 1000
        return int(base), wd, hr

    def stats(self, now=None):
        now = now or _now_ms()
        meta = self.meta()
        start, wd, hr = self.week_start(now, meta)
        reset_at = start + 7 * DAY_MS if wd is not None else None
        with self.store.lock:
            cur = self.store.db.execute(
                "SELECT host, at, model, project, session, source, sidechain, inp, out, cw, cr, usd "
                "FROM claude_plan_msgs WHERE at >= ?", (min(start, now - 7 * DAY_MS),))
            cols = [c[0] for c in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            marks = self.store.db.execute("SELECT at, pct FROM claude_plan_marks WHERE at >= ? ORDER BY at",
                                          (start,)).fetchall()
        week = [r for r in rows if r["at"] >= start]

        def tot(rs):
            t = {"msgs": len(rs), "inp": 0, "out": 0, "cw": 0, "cr": 0, "usd": 0.0}
            for r in rs:
                for k in ("inp", "out", "cw", "cr", "usd"):
                    t[k] += r[k] or 0
            t["tokens"] = t["inp"] + t["out"] + t["cw"] + t["cr"]
            t["usd"] = round(t["usd"], 2)
            return t

        def group(rs, key, total):
            g = {}
            for r in rs:
                g.setdefault(key(r), []).append(r)
            return sorted(({"name": k, **tot(v), "share_pct": round(100 * sum(x["usd"] for x in v) / total, 1)}
                           for k, v in g.items()), key=lambda x: -x["usd"])

        wt = tot(week)
        total = max(1e-9, sum(r["usd"] for r in week))
        midnight = time.mktime(time.localtime(now / 1000)[:3] + (0, 0, 0, 0, 0, -1)) * 1000
        sessions = []
        for s in group(week, lambda r: (r["session"], r["project"], r["host"], r["source"]), total)[:8]:
            rs = [r for r in week if r["session"] == s["name"][0]]
            sessions.append({**s, "name": None, "session": s["name"][0][:8], "project": s["name"][1],
                             "host": s["name"][2], "source": s["name"][3],
                             "first": min(r["at"] for r in rs), "last": max(r["at"] for r in rs),
                             "avg_context": (s["inp"] + s["cw"] + s["cr"]) // max(1, s["msgs"]),
                             "models": sorted({family(r["model"]) for r in rs})})
        days = []
        for i in range(7, -1, -1):
            d0 = time.mktime(time.localtime((now - i * DAY_MS) / 1000)[:3] + (0, 0, 0, 0, 0, -1)) * 1000
            rs = [r for r in rows if d0 <= r["at"] < d0 + DAY_MS]
            if rs or i == 0:
                days.append({"day": time.strftime("%a %m-%d", time.localtime(d0 / 1000)), **tot(rs),
                             "by_model": {g["name"]: g["usd"] for g in group(rs, lambda r: family(r["model"]), 1)}})

        # calibration with the % typed from claude.ai
        est = None
        if marks:
            m_at, m_pct = marks[-1]
            usd_at_mark = sum(r["usd"] for r in week if r["at"] <= m_at)
            rate_rows = [r for r in rows if r["at"] >= now - RATE_HOURS * 3_600_000]
            rate_per_h = sum(r["usd"] for r in rate_rows) / RATE_HOURS
            est = {"mark_at": m_at, "mark_pct": m_pct, "usd_at_mark": round(usd_at_mark, 2)}
            if m_pct >= 1 and usd_at_mark > 0:
                per_pct = usd_at_mark / m_pct
                now_pct = m_pct + (wt["usd"] - usd_at_mark) / per_pct
                est.update(usd_per_pct=round(per_pct, 3), pct_now=round(now_pct, 1),
                           rate_pct_per_day=round(24 * rate_per_h / per_pct, 1))
                if rate_per_h > 0 and now_pct < 100:
                    est["hits_100_at"] = int(now + (100 - now_pct) * per_pct / rate_per_h * 3_600_000)
                elif now_pct >= 100:
                    est["hits_100_at"] = now
                if reset_at:
                    left_h = max(0.0, (reset_at - now) / 3_600_000)
                    est["pct_at_reset"] = round(now_pct + left_h * rate_per_h / per_pct, 1)
            else:
                est["note"] = "Enter a % of 1 or more after some usage this week to calibrate."
        hosts = {k[5:]: int(v) for k, v in meta.items() if k.startswith("seen:")}
        return {"week_start": start, "reset_at": reset_at, "reset_weekday": wd, "reset_hour": hr,
                "week": wt, "today": tot([r for r in rows if r["at"] >= midnight]),
                "by_model": group(week, lambda r: family(r["model"]), total),
                "by_source": group(week, lambda r: f"{r['source']} · {r['host']}", total),
                "by_project": group(week, lambda r: r["project"], total)[:8],
                "subagents_pct": round(100 * sum(r["usd"] for r in week if r["sidechain"]) / total, 1) if week else 0,
                "sessions": sessions, "days": days, "estimate": est, "marks": [{"at": a, "pct": p} for a, p in marks[-5:]],
                "hosts": hosts, "last_error": self.last_error or self.scanner.last_error,
                "note": "From Claude Code / Cowork (desktop) session logs on the tower and the laptop. claude.ai chats "
                        "and cloud sessions aren't on disk - the Plan % you enter covers them. Weighted with API list "
                        "prices (re-reads at 10%) = a yardstick, not a bill."}


def recommendations(p, add):
    """Adds "what to improve next" lines for the Claude plan. p = Plan.stats()."""
    if not p:
        return
    est, wk = p.get("estimate") or {}, p.get("week") or {}
    if not wk.get("msgs"):
        add("info", "Claude plan", "No Claude Code / Cowork session logs counted yet.",
            "Restart Claude on the laptop (the connector sends the laptop's logs); the tower's are read by the dashboard.")
        return
    if est.get("pct_now") is not None:
        when = lambda ms: time.strftime("%a %H:%M", time.localtime(ms / 1000))
        hit, reset = est.get("hits_100_at"), p.get("reset_at")
        if hit and (not reset or hit < reset):
            add("bad" if est["pct_now"] >= WARN_PCT else "warn", "Claude plan",
                f"At the last {RATE_HOURS}h pace the weekly limit runs out {when(hit)}"
                + (f", before the reset {when(reset)}" if reset else "") + f" (now ~{est['pct_now']}%).",
                "Sonnet for routine work, fresh sessions instead of long ones, claude_on_ollama.py for the rest.")
        elif est["pct_now"] >= WARN_PCT:
            add("warn", "Claude plan", f"About {est['pct_now']}% of the weekly limit used.",
                "Keep heavy work for after the reset; claude_on_ollama.py has no Claude limit.")
        else:
            add("ok", "Claude plan", f"~{est['pct_now']}% of the weekly limit used"
                + (f", ~{est['pct_at_reset']}% by the reset at this pace." if est.get("pct_at_reset") is not None else "."))
    else:
        add("info", "Claude plan", "Plan % not entered this week, so no projection.",
            "Type the % from claude.ai -> Settings -> Usage into 'Claude plan (all models)' on this tab.")
    if not p.get("reset_at"):
        add("info", "Claude plan", "Weekly reset day not set - the week is a rolling 7 days.",
            "Set the reset day/hour (shown on claude.ai -> Settings -> Usage) next to Plan %.")
    big = (p.get("sessions") or [None])[0]
    if big and big["share_pct"] >= BIG_SESSION_SHARE_PCT:
        add("info", "Claude plan", f"One session ({big['project']}, {big['source']}, {big['session']}) is "
            f"{big['share_pct']}% of this week; each reply re-reads ~{big['avg_context'] // 1000}k tokens.",
            "Start a new session per task (or /compact); long sessions get more expensive with every turn.")
    opus = next((m for m in p.get("by_model") or [] if m["name"] == "Opus"), None)
    if opus and opus["share_pct"] >= OPUS_SHARE_PCT:
        add("info", "Claude plan", f"Opus is {opus['share_pct']}% of this week's usage.",
            "Use Sonnet for routine edits / questions; keep Opus for hard problems.")


def text_line(p):
    if not p:
        return "CLAUDE PLAN: not loaded"
    wk, est = p["week"], p.get("estimate") or {}
    s = (f"CLAUDE PLAN (all models, session logs): week {wk['msgs']} replies, {wk['tokens'] / 1e6:.1f}M tokens "
         f"({wk['cr'] / 1e6:.1f}M re-read), ~${wk['usd']} API-equivalent; today ~${p['today']['usd']}")
    if est.get("pct_now") is not None:
        s += f"; est. {est['pct_now']}% used (you entered {est['mark_pct']}%)"
        if est.get("pct_at_reset") is not None:
            s += f", ~{est['pct_at_reset']}% by the reset"
    s += "\n  models: " + ", ".join(f"{m['name']} {m['share_pct']}%" for m in p["by_model"])
    s += "\n  top sessions: " + "; ".join(f"{x['project']} ({x['source']}, {x['host']}) {x['share_pct']}% avg ctx "
                                         f"{x['avg_context'] // 1000}k" for x in p["sessions"][:3])
    return s
