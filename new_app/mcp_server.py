#!/usr/bin/env python3
"""
MCP server for the AWS Error Feed: lets Claude (Claude Code, Claude Desktop) ask the running
dashboard what's failing across your AWS accounts, read the surrounding log lines, and hand
you a link to the same view in the dashboard.

    pip install mcp

Claude Code (available in every repo):
    claude mcp add aws-error-feed -s user -- python "C:\\path\\to\\dashboard\\mcp_server.py"

Claude Desktop: add to claude_desktop_config.json
    "mcpServers": {"aws-error-feed": {"command": "python",
                   "args": ["C:\\\\path\\\\to\\\\dashboard\\\\mcp_server.py"]}}

It talks to the dashboard at http://127.0.0.1:8766, and starts it in the background if it isn't
running (AWS_ERROR_FEED_AUTOSTART=0 disables that). Read-only: it never changes anything in AWS.

Several machines (e.g. tower runs the dashboard + local model, laptop runs Claude + repos):
  AWS_ERROR_FEED_URL   = "https://tower.your-tailnet.ts.net,http://127.0.0.1:8766"
                         tried in order; a local (127.0.0.1) entry is started automatically when
                         nothing earlier in the list answers - so the laptop still works when the
                         tower is off.
  AWS_ERROR_FEED_REPOS = "C:\\path\\to\\your\\repos"   (optional) look up stack-trace code in THIS
                         machine's repo copies, so file paths / VS Code links point at the laptop.
"""
import json
import uuid
import re
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    from mcp.server.mcpserver import MCPServer as Server      # mcp >= 2
except ImportError:
    from mcp.server.fastmcp import FastMCP as Server           # mcp 1.x

HERE = os.path.dirname(os.path.abspath(__file__))
URLS = [u.strip().rstrip("/") for u in os.environ.get("AWS_ERROR_FEED_URL", "http://127.0.0.1:8766").split(",")
        if u.strip()] or ["http://127.0.0.1:8766"]
BASE = URLS[0]
AUTOSTART = os.environ.get("AWS_ERROR_FEED_AUTOSTART", "1") != "0"
# Default: the folder that holds the dashboard repo (e.g. ...\Openflow Repos), so local_run / file
# reads work on every client repo without setting the env var.
REPOS = os.environ.get("AWS_ERROR_FEED_REPOS") or os.path.dirname(os.path.dirname(HERE))
# documents the tower's model may read (contracts, PDFs, specs, exports): drop them here, or set the env var
DOCS = os.environ.get("AWS_ERROR_FEED_DOCS") or os.path.join(os.path.expanduser("~"), "Documents", "Tower Inbox")
try:
    os.makedirs(DOCS, exist_ok=True)
except OSError:
    pass
_active = {"url": None, "at": 0.0}
MAX_OUT = 40_000          # keep tool results a sensible size for the conversation
LINES_SUMMARY_MIN_CHARS = 4000   # get_log_lines brief: longer than this (~1k tokens) -> the tower's model summarizes
LINES_SUMMARY_READ = 200         # lines the model reads for that summary (cloud model; local if the cloud is off)
LINES_SUMMARY_WAIT = 90          # seconds to wait for the summary, else the folded lines are returned
DIGEST_MIN_CHARS = 6000          # list_error_patterns / investigate / clients_status: longer than this -> the tower's
                                 # cloud model condenses it before it reaches Claude (raw=True skips it)
DIGEST_WAIT = 90                 # seconds to wait for that digest, else the full output is returned
PATTERNS_BRIEF_TOP = 6           # list_error_patterns brief: full entries for the top N, one line each for the rest
PATTERNS_BRIEF_EXAMPLES = 3      # ...with an example only for the top N
ASK_WAIT = 150                   # ask_tower / morning_brief: seconds to wait for the tower's model
ASK_CONTEXT_CHARS = 150_000      # dashboard data the tower's model reads per question (~37k tokens, not Claude's)
BRIEF_MAX_AGE_HOURS = 8          # morning_brief rewrites a brief older than this first
RESEARCH_WAIT = 240              # research: seconds to wait for the tower's report
CODE_CHANGE_CHARS = 120_000      # code_change: file text the tower's model reads per change
CODE_CHANGE_WAIT = 180           # code_change: seconds to wait for the draft
REVIEW_WAIT = 120                # code_change / review_change: seconds to wait for the cloud review of the diff
FALLBACK_MAX_CHARS = 12_000      # no digest available -> cut long results to this (~3k tokens), raw=True for all
LOCAL_OLLAMA_URL = os.environ.get("AWS_ERROR_FEED_OLLAMA", "http://127.0.0.1:11434")  # used if the tower's model fails
LOCAL_OLLAMA_MODELS = ["qwen2.5-coder", "qwen3", "llama3"]   # first installed one wins
LOCAL_OLLAMA_WAIT = 90           # seconds
LOCAL_OLLAMA_READ = 48_000       # chars of tool output the local model reads
PATTERNS_BRIEF_LIMIT = 12        # list_error_patterns brief: one line per pattern, at most this many
TASKS_TITLE_CHARS = 100          # tasks_list brief: title shortened to this many characters
TASKS_FULL_MAX = 25              # tasks_list detail="full": whole entries for the first N (not-done first; limit= raises it)
TASKS_LIST_PROPOSED = False      # tasks_list default: list "proposed" (intake inbox) items one by one; False = only count them
TASKS_REPEAT_MIN = 30           # tasks_list called again with the same args within this many minutes and nothing changed
                                # -> one line ("unchanged since ..."); fresh=True forces the full list
MORE_TOOLS_DESC_CHARS = 45       # more_tools() list: description characters per tool (args="help" = full description)
REPO_MAP_ENTRIES = 100           # repo_map without focus: files listed (max_entries= raises it)
REPO_MAP_SYMS = 6                # repo_map: function names shown per file
REPO_MAP_PURPOSE_CHARS = 100     # repo_map: characters of each file's one-line purpose

INSTRUCTIONS = """\
Read-only access to the user's AWS Error Feed dashboard on their tower: CloudWatch Logs + Step Functions
across all client AWS accounts (one AWS CLI profile per client). The tower runs its own model (cloud
gpt-oss when on), so let it do the reading:

- "How are things / what needs attention today?" -> morning_brief() (written each morning by the tower).
- Any question about a client, function, error, run, deploy or task -> ask_tower(question, profile,
  function). The tower gathers status, patterns, examples, preceding lines, code and runs, and answers
  with evidence ids. Prefer it to chaining investigate / get_log_lines / get_line_context; use those
  (and fix_brief) to verify, when ask_tower says data is missing, or right before editing code.
- Client emails / meetings (what did X ask, what was agreed, status with a client) -> project_context(client,
  question): the tower reads that client's archived mail + meeting transcripts and answers with file names.
  Never read a repo's _context folder yourself; context_file(client, name) for exact wording.
- Before asking a client questions, drafting to a client, or starting a new feature for one -> history_check(
  client, text): only REAL GAPS go to the client. Client messages -> draft_message (Gmail draft / Drafts tab, never sent).
- Web research needing several pages (comparing tools / vendors, docs, pricing, how-tos, recent changes)
  -> research(question): the tower searches, reads the pages and returns a cited report. Use your own
  web search only for one quick fact or to check a claim from the report.
- Documents (contracts, PDFs, Word / Excel / PowerPoint, specs, exports): local_read(path, question) - the tower
  reads them and answers with page / section references. Files dropped in the "Tower Inbox" folder (Documents)
  are allowed; pass just the file name.
- Code: find_code(query, repo) instead of opening files to search; local_read(path, question) instead of
  reading big files; code_change(instruction, files) - the tower writes the change, you review only the
  diff, then apply it with apply_id; local_run for tests. Tower output can be wrong - review every diff.

Levels: error = logged as an error (tracebacks, crashes/timeouts, failed executions). suspect = "hidden
error": not logged as an error but looks like one (try/except print, 4xx/5xx, Step Functions run saved by
Retry/Catch). Chronic = seen nearly every day / every run (known, ongoing). Lines tagged triage come from
the tower's model - use them to prioritise, verify before acting. Team notes on patterns ("NOTE from the
team") must be respected. Only mute or mark fixed when the user asks.
After a deploy: did_my_fix_work(function, profile) (minutes after a deploy = too early, offer to check later).
Tasks live in the dashboard (tasks.db): tasks_list, then more_tools tasks_add / tasks_update; store only request, reason, links.
"proposed" tasks come from the daily mail/meeting intake and wait for the user's accept.
PERSONAL tasks (separate list, personal.db): "add X to my personal tasks" -> personal_add. Don't research them
yourself - the tower's Ollama model does it in the background and fills "next steps"; personal_list shows them.
Everything else (schedules, inventory, deploys, partner APIs, runs, trace_record, notes, mutes, reports,
history, outline / get_symbol / repo_map / local_git, system_health, usage_savings) -> more_tools().
Always include the dashboard link from the tool output. Only the last 24 hours are loaded by default;
load_history (more_tools) for older ranges.
"""

mcp = Server("aws-error-feed", instructions=INSTRUCTIONS)


# --------------------------------------------------------------------------- helpers

class FeedDown(Exception):
    pass


def _start_dashboard():
    script = os.path.join(HERE, "aws_error_feed.py")
    if not os.path.exists(script):
        return False
    kw = dict(cwd=HERE, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
              stderr=subprocess.DEVNULL, close_fds=True)
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x00000200   # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    subprocess.Popen([sys.executable, script, "--no-browser"], **kw)
    return True


def _is_local(u):
    return urllib.parse.urlparse(u).hostname in ("127.0.0.1", "localhost", "::1")


def _reachable(u, timeout=3):
    try:
        urllib.request.urlopen(f"{u}/api/status", timeout=timeout).read()
        return True
    except Exception:
        return False


def base():
    """First dashboard in AWS_ERROR_FEED_URL that answers (re-checked every 60 s); if none does,
    start the local copy (when one is listed and autostart is on)."""
    global BASE
    if _active["url"] and time.time() - _active["at"] < 60:
        return _active["url"]
    for u in URLS:
        if _reachable(u):
            _active.update(url=u, at=time.time())
            BASE = u
            return u
    for u in URLS:
        if _is_local(u) and AUTOSTART and _start_dashboard():
            for _ in range(30):
                time.sleep(0.5)
                if _reachable(u, 2):
                    _active.update(url=u, at=time.time())
                    BASE = u
                    return u
    raise FeedDown("No AWS Error Feed dashboard is reachable (tried: " + ", ".join(URLS) + "). "
                   f"Start it with `python aws_error_feed.py` in {HERE} or check the tower / Tailscale.")


_NOTES = []          # notes for the current tool answer (e.g. "this on-demand project was asleep")
_AWAKE = {}          # profile -> time we last made sure it's awake


def _wake(profile):
    """On-demand projects aren't loaded until opened: wake it and say so if it was asleep."""
    if not profile or time.time() - _AWAKE.get(profile, 0) < 60:
        return
    _AWAKE[profile] = time.time()
    try:
        with urllib.request.urlopen(f"{base()}/api/prefs/wake?" + urllib.parse.urlencode({"profile": profile}),
                                    timeout=10) as r:
            w = json.loads(r.read().decode("utf-8"))
        if w.get("was_asleep"):
            _NOTES.append(f"NOTE: {profile} is an on-demand project and was asleep; it's loading the last 24h "
                          f"now (a few minutes), so this answer may be incomplete - ask again shortly.")
    except Exception:
        pass


def api(path, **params):
    if params.get("profile") and not path.startswith("/api/prefs"):
        _wake(params["profile"])
    q = urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
    for attempt in range(2):
        url = f"{base()}{path}?{q}"
        try:
            with urllib.request.urlopen(url, timeout=40) as r:
                return json.loads(r.read().decode("utf-8"))
        except TimeoutError:
            raise FeedDown(
                f"The dashboard at {BASE} is running but didn't answer within 40 s - it's probably "
                f"busy (e.g. an old version with a very large errors.db, or a big history load). "
                f"Restart it with `python aws_error_feed.py` in {HERE}.") from None
        except (urllib.error.URLError, ConnectionError) as ex:
            if isinstance(getattr(ex, "reason", None), TimeoutError):
                raise FeedDown(f"The dashboard at {BASE} didn't answer within 40 s - restart it.") from None
            if attempt == 0:
                _active["at"] = 0                       # that dashboard went away: pick again
                continue
            raise FeedDown(
                f"The AWS Error Feed dashboard isn't reachable at {BASE} ({ex}). Start it with "
                f"`python aws_error_feed.py` in {HERE}.") from None


def api_post(path, payload, timeout=60):
    data = json.dumps(payload).encode("utf-8")
    for attempt in range(2):
        req = urllib.request.Request(f"{base()}{path}", data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except (urllib.error.URLError, ConnectionError) as ex:
            if attempt == 0 and not isinstance(getattr(ex, "reason", None), TimeoutError):
                _active["at"] = 0
                continue
            raise FeedDown(f"The dashboard at {base()} didn't accept the request ({ex}).") from None


_code_index = {}


def local_code(r):
    """Re-resolve stack-trace frames against THIS machine's repos (AWS_ERROR_FEED_REPOS)."""
    if not REPOS or not r.get("function") or not r.get("message"):
        return r
    try:
        sys.path.insert(0, HERE)
        import aws_ops
        ci = _code_index.get("ci") or aws_ops.CodeIndex(REPOS, os.path.join(HERE, "repos.json"))
        _code_index["ci"] = ci
        ci.build([r["function"]])
        if ci.map.get(r["function"]):
            return {**r, "mapped": ci.map[r["function"]], "frames": ci.locate(r["function"], r["message"]),
                    "local": True}
    except Exception:
        pass
    return r


def link(**params):
    q = urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
    return f"{BASE}/" + (f"?{q}" if q else "")


def t(ms):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ms / 1000)) if ms else "?"


def cap(text, n):
    return text if len(text) <= n else text[:n] + f"\n… [{len(text) - n} more chars]"


def short(text, n):
    """One-line cut: text up to n characters, ending in … when shortened."""
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def chronic(g):
    """In (nearly) every run of its function and not new / spiking / regressed: normal output or a
    known, ongoing issue - listed compactly so it doesn't crowd out real changes."""
    return bool(g.get("likely_format")) and not (g.get("is_new") or g.get("is_spike") or g.get("regression"))


def flags(g, brief=False):
    f = []
    if g.get("regression"):
        f.append("REGRESSION (was marked fixed)")
    if g.get("is_new"):
        f.append("NEW in last 24h")
    if g.get("is_spike"):
        f.append(f"SPIKE x{g.get('spike_ratio')} vs 7-day avg")
    if g.get("mute") and not g.get("regression"):
        f.append(g["mute"].upper())
    if g.get("below_threshold"):
        f.append(f"below your ignore threshold of {g.get('ignore_below')}/day")
    if g.get("likely_format"):
        f.append(f"IN {g['likely_format']}% OF RUNS: normal output or a chronic issue")
    out = (" [" + ", ".join(f) + "]") if f else ""
    if g.get("note"):
        out += f"\n    NOTE from the team: {g['note']}"
    a = g.get("ai")
    if a and brief:
        out += (f"\n    tower triage ({round(100 * (a.get('confidence') or 0))}%, unverified): {a['verdict']} / "
                f"{a['category']} - {cap(a.get('summary') or '', 180)}")
    elif a:
        out += (f"\n    LOCAL-MODEL TRIAGE ({a.get('model')}, {round(100 * (a.get('confidence') or 0))}% sure, unverified): "
                f"{a['verdict']} / {a['category']} - {a['summary']}"
                + (f" Cause: {a['likely_cause']}" if a.get("likely_cause") else "")
                + (f" Next: {a['next_step']}" if a.get("next_step") else "")
                + (f" Evidence: \"{a['evidence']}\"" if a.get("evidence") else "")
                + (f" ({a['note']})" if a.get("note") else ""))
    return out


_NUM = __import__("re").compile(r"\d+")


def _problem_text(msg, width=1200):
    """A problem line for Claude: whole if short; a long traceback keeps its start and its end
    (where the exception is)."""
    if len(msg) <= width:
        return msg
    head = min(300, width // 3)
    return msg[:head] + f"\n   … [{len(msg) - width} chars] …\n" + msg[-(width - head):]


def _brief_lines(lines, max_lines=80):
    """Collapse repeated lines (same text apart from numbers); a problem line that already appeared
    earlier in the run is counted on its first occurrence instead of repeated; keep problem lines
    with the lines just before them."""
    rows, last_key, seen = [], None, {}
    for l in lines:
        key = (l["level"], _NUM.sub("#", l["message"][:200]))
        if key == last_key:
            rows[-1]["n"] += 1
            continue
        if l["level"] in ("error", "suspect") and key in seen:
            seen[key]["n"] += 1
            seen[key]["last"] = l["ts"]
            continue                      # (last_key unchanged: lines around it still fold together)
        last_key = key
        rows.append({"l": l, "n": 1})
        if l["level"] in ("error", "suspect"):
            seen[key] = rows[-1]
    def fmt(r):
        l = r["l"]
        msg = _problem_text(l["message"]) if l["level"] in ("error", "suspect") else cap(l["message"], 300)
        more = ""
        if r["n"] > 1:
            more = f"  (×{r['n']} similar" + (f", last at {t(r['last'])[11:]}" if r.get("last") else "") + ")"
        return f"{t(l['ts'])[11:]} [{l['level']}] {msg}{more}"
    if len(rows) <= max_lines:
        return [fmt(r) for r in rows]
    keep = set(range(10)) | set(range(len(rows) - 10, len(rows)))
    for i, r in enumerate(rows):
        if r["l"]["level"] in ("error", "suspect"):
            keep |= set(range(max(0, i - 3), i + 1))
    out, prev = [], -1
    for i in sorted(keep):
        if i - prev > 1:
            out.append(f"   … {i - prev - 1} line(s) omitted (detail=\"full\" shows all)")
        out.append(fmt(rows[i]))
        prev = i
    return out


def top(d, n=4):
    items = list(d.items())
    s = ", ".join(f"{k} ({v})" for k, v in items[:n])
    return s + (f", +{len(items) - n} more" if len(items) > n else "")


def finish(lines):
    notes = list(dict.fromkeys(_NOTES))
    _NOTES.clear()
    return cap("\n".join(notes + list(lines)), MAX_OUT)


def _prefs():
    try:
        return {x["profile"]: x for x in api("/api/prefs")["profiles"]}
    except Exception:
        return {}


def _star(p, prefs):
    return ("★ " if (prefs.get(p) or {}).get("priority") == "high" else "") + p


def _report_usage(tool, chars, ms=0, err=None):
    """Tell the dashboard how much this tool sent to Claude, how long it took and whether it failed
    (savings counter + Health tab). Never blocks."""
    def go():
        try:
            q = {"tool": tool, "chars": chars, "ms": int(ms)}
            if err:
                q["err"] = str(err)[:300]
            u = f"{base()}/api/ai/claude_usage?" + urllib.parse.urlencode(q)
            urllib.request.urlopen(u, timeout=5).read()
        except Exception:
            pass
    import threading
    threading.Thread(target=go, daemon=True).start()


def guard(fn):
    """Turn 'dashboard not running' into a readable answer instead of a tool crash,
    and count what each tool hands to Claude."""
    import functools

    @functools.wraps(fn)
    def wrap(*a, **kw):
        name = fn.__name__
        if name == "more_tools":
            name = f"more_tools:{kw.get('name') or (a[0] if a else '') or 'list'}"
        t0 = time.time()
        try:
            out = fn(*a, **kw)
        except FeedDown as ex:
            return str(ex)
        except Exception as ex:
            _report_usage(name, 0, 1000 * (time.time() - t0), f"{type(ex).__name__}: {ex}")
            raise
        if isinstance(out, str):
            _report_usage(name, len(out), 1000 * (time.time() - t0))
        return out
    return wrap


def _digest(text, what):
    """The tower's model (cloud when on) condenses a long tool result; None if it can't right now."""
    try:
        r = api_post("/api/ai/prompt", {"template": "digest", "text": text, "question": f"Tool: {what}"})
        if r.get("error"):
            return None
        j = _wait_job(r["id"], DIGEST_WAIT)
        if j.get("status") == "running" or j.get("error") or not j.get("answer"):
            return None
        return j["answer"]
    except Exception:
        return None


def _ollama_digest(text, what):
    """Fallback when the tower's model can't digest: call local Ollama directly. None if unavailable."""
    try:
        with urllib.request.urlopen(f"{LOCAL_OLLAMA_URL}/api/tags", timeout=3) as r:
            names = [m["name"] for m in json.load(r).get("models", [])]
        model = next((n for pref in LOCAL_OLLAMA_MODELS for n in names if n.startswith(pref)), names[0] if names else None)
        if not model:
            return None
        prompt = (f"Condense this output of the tool '{what}' for a developer. Keep every event_id, file:line, "
                  f"function name, count and exact error message. Short bullets.\n\n{text[:LOCAL_OLLAMA_READ]}")
        req = urllib.request.Request(f"{LOCAL_OLLAMA_URL}/api/generate",
                                     data=json.dumps({"model": model, "prompt": prompt, "stream": False}).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=LOCAL_OLLAMA_WAIT) as r:
            return (json.load(r).get("response") or "").strip() or None
    except Exception:
        return None


def _shrink(out, what):
    """Long output with no tower digest: local Ollama digest, else a hard cut. Keeps the first line."""
    first = out.split("\n", 1)[0]
    d = _ollama_digest(out, what)
    if d:
        return finish([first, f"Local-model digest of ~{len(out) // 4:,} tokens of {what} output "
                              f"(verify key facts; everything: same call with raw=True):", d])
    return cap(out, FALLBACK_MAX_CHARS) + "\n(Cut: no model available to summarize. raw=True returns everything.)"


def digested(what):
    """Results longer than DIGEST_MIN_CHARS are condensed by the tower's cloud model before they reach
    Claude. raw=True (or the model being unavailable) returns the full output."""
    import functools

    def deco(fn):
        @functools.wraps(fn)
        def wrap(*a, **kw):
            out = fn(*a, **kw)
            if kw.get("raw") or not isinstance(out, str) or len(out) <= DIGEST_MIN_CHARS:
                return out
            d = _digest(out, what)
            if not d:
                return _shrink(out, what)
            first = out.split("\n", 1)[0]
            return finish([first, f"Cloud-model digest of ~{len(out) // 4:,} tokens of {what} output "
                                  f"(verify key facts; everything: same call with raw=True):", d])
        return wrap
    return deco


# Tool profile: "core" (default) exposes the everyday tools + more_tools (which reaches all the others),
# so every message carries far fewer tool definitions. AWS_ERROR_FEED_TOOLS=all exposes everything.
TOOLS_MODE = os.environ.get("AWS_ERROR_FEED_TOOLS", "core").strip().lower()
CORE = {"morning_brief", "ask_tower", "research", "code_change", "clients_status", "investigate", "fix_brief",
        "list_error_patterns", "get_log_lines", "get_line_context", "find_code", "local_read", "local_run",
        "tasks_list", "review_change", "dashboard_status", "personal_add", "personal_list", "new_repo", "project_context", "history_check", "draft_message", "client_status"}       # the rest (tasks_add, tasks_update, outline, ...): more_tools()
CORE |= {x.strip() for x in os.environ.get("AWS_ERROR_FEED_EXTRA_TOOLS", "").split(",") if x.strip()}
REGISTRY, EXPOSED = {}, set()


# Tools that change something (files, tasks, notes, mutes, settings) or run commands. Every other tool only
# reads, and is marked read-only so Claude can group them and you can set "Always allow" once for all of them.
WRITE_TOOLS = {"new_repo", "code_change", "local_draft_change", "local_run", "more_tools", "tasks_add", "tasks_update",
               "personal_add", "personal_update", "context_move", "context_purge", "context_run", "draft_message",
               "add_note", "mute_pattern", "unmute_pattern", "switch_model", "project_priority",
               "rescan_infrastructure", "load_history", "triage_feedback", "triage_eval", "sweep_bug_class", "scaffold_add",
               "reports", "repo_checks"}


def tool():
    def deco(f):
        REGISTRY[f.__name__] = f
        if TOOLS_MODE == "all" or f.__name__ in CORE:
            EXPOSED.add(f.__name__)
            try:
                from mcp.types import ToolAnnotations
                ro = f.__name__ not in WRITE_TOOLS
                return mcp.tool(annotations=ToolAnnotations(readOnlyHint=ro, destructiveHint=False, idempotentHint=ro,
                                                            openWorldHint=f.__name__ == "research"))(f)
            except Exception:               # older mcp package without annotations
                return mcp.tool()(f)
        return f
    return deco


def ensure_range(hours):
    """If an older range is asked for, ask the dashboard to pull it and say how far it got."""
    if not hours or float(hours) <= 24:
        return ""
    api("/api/backfill", hours=hours)
    st = api("/api/status")
    want = time.time() * 1000 - float(hours) * 3_600_000
    behind = [k for k, v in st.items() if v.get("ok") and (v.get("covered_from") or 0) > want + 60_000]
    if behind:
        return (f"NOTE: history for the last {hours}h is still being pulled from AWS for "
                f"{len(behind)} account(s) ({', '.join(behind[:6])}); results may be incomplete. "
                f"Call dashboard_status to see progress.\n")
    return ""


# --------------------------------------------------------------------------- tools

@tool()
@guard
def dashboard_status() -> str:
    """Which AWS accounts/regions the dashboard watches, whether each is connected (expired
    logins show here), how many log groups / state machines it sees, and how far back history
    is loaded."""
    st = api("/api/status")
    now = time.time() * 1000
    out = [f"Dashboard: {link()}"]
    for k, v in sorted(st.items()):
        if not v.get("ok"):
            out.append(f"- {k}: NOT CONNECTED — {v.get('error')}")
            continue
        extra = []
        if v.get("state_machines"):
            extra.append(f"{v['state_machines']} state machines")
        if v.get("sfn_error"):
            extra.append(f"step functions problem: {v['sfn_error']}")
        if v.get("backfilling"):
            pct = 100 * (now - v["covered_from"]) / max(1, now - v["target"])
            extra.append(f"loading history {pct:.0f}%")
        if v.get("sampled"):
            extra.append("some busy log groups sampled")
        out.append(f"- {k} (account {v.get('account')}): {v.get('groups')} log groups, history "
                   f"loaded back to {t(v.get('covered_from'))}" + (f"; {'; '.join(extra)}" if extra else ""))
    return finish(out)


@tool()
@guard
def error_overview(hours: float = 24, profile: str = "") -> str:
    """Start here. Per AWS profile (client/project): how many errors and hidden errors in the last
    `hours`, and the top recurring problems. Leave profile empty for all accounts."""
    note = ensure_range(hours)
    pats = api("/api/summary", hours=hours, profile=profile, level="error,suspect", hide_muted=1)
    by = {}
    for g in pats:
        for prof, n in g["profiles"].items():
            b = by.setdefault(prof, {"error": 0, "suspect": 0, "pats": []})
            b[g["level"] if g["level"] in ("error", "suspect") else "error"] += n
            b["pats"].append((n, g))
    vol = api("/api/volume", hours=hours, profile=profile)
    lines_per = {}
    for v in vol:
        lines_per[v["profile"]] = lines_per.get(v["profile"], 0) + v["total"]
    out = [note + f"Last {hours}h — dashboard: {link(tab='patterns', hours=int(hours), profile=profile, level='error,suspect')}"]
    hot = [g for g in pats if (g.get("regression") or g.get("is_new") or g.get("is_spike")) and not g.get("below_threshold")]
    if hot:
        out.append("\n## Needs attention first (regressions / new / spiking)")
        for g in hot[:10]:
            out.append(f"- {g['etype']}: {g['sig'][:120]}{flags(g, brief=True)} — {g['count']}× in {top(g['profiles'], 3)}")
    if pats and pats[0].get("baseline_hours", 999) < 48:
        out.append(f"(Baseline for NEW/SPIKE is still building: {pats[0]['baseline_hours']}h of history.)")
    if not by:
        out.append("No errors or hidden errors in this range.")
    prefs = _prefs()
    rk = lambda p: {"high": 0, "normal": 1, "on_demand": 2}.get((prefs.get(p) or {}).get("priority"), 1)
    for prof, b in sorted(by.items(), key=lambda x: (rk(x[0]), -(x[1]["error"] * 3 + x[1]["suspect"]))):
        out.append(f"\n## {_star(prof, prefs)}: {b['error']} errors, {b['suspect']} hidden errors "
                   f"({lines_per.get(prof, 0)} log lines total)")
        pats_sorted = sorted(b["pats"], key=lambda x: -x[0])
        live = [x for x in pats_sorted if not chronic(x[1])]
        chron = [x for x in pats_sorted if chronic(x[1])]
        for n, g in live[:3]:
            out.append(f"- [{g['level']}] {g['etype']}: {g['sig'][:110]} — {n}× in "
                       f"{top(g['log_groups'], 2)}; last {t(g['last_seen'])}{flags(g, brief=True)}")
        if len(live) > 3:
            out.append(f"- +{len(live) - 3} more pattern(s) ({sum(n for n, _ in live[3:])} lines)")
        if chron:
            out.append(f"- chronic (in nearly every run, unchanged): " + "; ".join(
                f"{g['etype']}: {g['sig'][:70]} ({n}×)" for n, g in chron[:3])
                + (f"; +{len(chron) - 3} more" if len(chron) > 3 else ""))
    quiet = sorted(set(lines_per) - set(by))
    if quiet:
        out.append(f"\nNo errors: {', '.join(quiet)}")
    asleep = sorted(p for p, x in prefs.items() if x.get("asleep"))
    if asleep and not profile:
        out.append(f"On demand, not loaded: {', '.join(asleep)} (pass profile=<name> to load one).")
    out.append("\nMuted patterns and ones marked fixed are hidden (list_muted shows them).")
    return finish(out)


@tool()
@guard
@digested("list_error_patterns")
def list_error_patterns(hours: float = 24, profile: str = "", level: str = "error,suspect",
                        log_group_prefix: str = "", search: str = "", limit: int = 12,
                        only_new_or_spiking: bool = False, include_muted: bool = False,
                        detail: str = "brief", raw: bool = False) -> str:
    """Recurring problems grouped by type+message, tagged NEW / SPIKE / REGRESSION / CHRONIC.
    detail="brief" (default): one line per pattern (type, count, tags, message, where, triage verdict).
    detail="normal": + examples and trends for the top ones; "full": everything. level: comma list.
    Long results are condensed by the tower's cloud model; raw=True returns everything."""
    note = ensure_range(hours)
    rows = api("/api/summary", hours=hours, profile=profile, level=level,
               grp_prefix=log_group_prefix, q=search, hide_muted="" if include_muted else 1)
    if only_new_or_spiking:
        rows = [g for g in rows if g.get("is_new") or g.get("is_spike") or g.get("regression")]
    rows = rows[: max(1, min(limit, 100))]
    out = [note + f"{len(rows)} patterns, last {hours}h — dashboard: "
           f"{link(tab='patterns', hours=int(hours), profile=profile, level=level, q=search)}"]
    if detail == "brief":
        out.append("One line each - details: same call with detail=\"normal\"; lines: get_log_lines(error_type, "
                   "signature); a question about them: ask_tower.")
        for i, g in enumerate(rows[:PATTERNS_BRIEF_LIMIT], 1):
            tags = [x for x, on in (("REGRESSION", g.get("regression")), ("NEW", g.get("is_new")),
                                    ("SPIKE", g.get("is_spike")), ("CHRONIC", chronic(g))) if on]
            a = g.get("ai") or {}
            out.append(f"{i}. [{g['level']}] {g['etype']} {g['count']}x{' ' + '/'.join(tags) if tags else ''} | "
                       f"{g['sig'][:300]}{'…' if len(g['sig']) > 300 else ''} | {top(g['log_groups'], 1)}" + (f" | triage: {a.get('verdict')}" if a.get("verdict") else ""))
        if len(rows) > PATTERNS_BRIEF_LIMIT:
            out.append(f"(+{len(rows) - PATTERNS_BRIEF_LIMIT} more)")
        return finish(out)
    if detail != "full":
        out.append("Lines for a pattern: get_log_lines(error_type=<type>, signature=<message>); "
                   "deeper: investigate / fix_brief.")
        chron = [g for g in rows if chronic(g)]
        rest = []
        for i, g in enumerate([g for g in rows if not chronic(g)], 1):
            if i > PATTERNS_BRIEF_TOP:
                rest.append(f"- {i}. [{g['level']}] {g['etype']} — {g['count']}×{flags(g, brief=True)}: {g['sig'][:140]}")
                continue
            same_sample = g["sample"].strip()[:300] == g["sig"].strip()[:300] or i > PATTERNS_BRIEF_EXAMPLES
            grp = top(g["log_groups"], 2)
            out += [f"\n### {i}. [{g['level']}] {g['etype']} — {g['count']}×{flags(g, brief=True)}",
                    f"message: {g['sig']}",
                    *([f"flagged because: {g['hint']}"] if g.get("hint") else []),
                    f"where: {top(g['profiles'], 3)} | {grp} | {t(g['first_seen'])[5:16]} → {t(g['last_seen'])[5:16]}"
                    + (f" | {g['last24']}/24h vs {g['prev7_daily_avg']}/day before" if g.get("last24") is not None else ""),
                    *([] if same_sample else ["example:", "```", _problem_text(g["sample"], 500), "```"])]
        if rest:
            out.append("\n### More (one line each; detail=\"full\" for all details):")
            out += rest
        if chron:
            out.append(f"\n### Chronic — in nearly every run of their function, not new or spiking "
                       f"(normal output or a known, ongoing issue; investigate / fix_brief for detail):")
            for g in chron:
                a = g.get("ai") or {}
                out.append(f"- [{g['level']}] {g['etype']}: {g['sig'][:160]} — {g['count']}× in {top(g['log_groups'], 1)}"
                           + (f" | tower: {a.get('verdict')}/{a.get('category')}" if a else "")
                           + (f" | note: {g['note'][:80]}" if g.get("note") else ""))
        return finish(out)
    for i, g in enumerate(rows, 1):
        out += [f"\n### {i}. [{g['level']}] {g['etype']} — {g['count']}×{flags(g)}",
                f"message: {g['sig']}",
                *([f"flagged because: {g['hint']}"] if g.get("hint") else []),
                f"profiles: {top(g['profiles'])}",
                f"log groups: {top(g['log_groups'])}",
                f"first {t(g['first_seen'])}, last {t(g['last_seen'])}",
                *([f"trend: {g['last24']} in last 24h vs {g['prev7_daily_avg']}/day over the previous week"]
                  if g.get("last24") is not None else []),
                f"lines: get_log_lines(error_type={json.dumps(g['etype'])}, signature={json.dumps(g['sig'])}, hours={hours})",
                *([f"dashboard: {link(tab='errors' if g['level'] == 'error' else 'suspect' if g['level'] == 'suspect' else 'all', hours=int(hours), etype=g['etype'], sig=g['sig'])}"]
                  if detail == "full" else []),
                "latest example:", "```", cap(g["sample"], 1500 if detail == "full" else 600), "```"]
    return finish(out)


@tool()
@guard
def get_log_lines(hours: float = 24, profile: str = "", level: str = "", log_group: str = "",
                  log_group_prefix: str = "", search: str = "", error_type: str = "",
                  signature: str = "", limit: int = 30, detail: str = "brief", raw: bool = False) -> str:
    """Log lines (newest first) with event ids for get_line_context. Filter by profile, level (comma
    list), exact log_group or prefix, free-text search, or a pattern (error_type + signature from
    list_error_patterns). Short results come back as lines; long ones (any detail) are read by the
    tower's cloud model and come back as a summary + key event ids. detail="brief"/"lines": repeats
    folded (×N), long messages shortened; "full": whole messages, account and stream. raw=True: never
    summarize (only to check exact lines before editing)."""
    note = ensure_range(hours)
    r = api("/api/events", hours=hours, profile=profile, level=level, grp=log_group,
            grp_prefix=log_group_prefix, q=search, etype=error_type,
            sig=signature if error_type else "", limit=max(1, min(limit, 200)))
    head = [note + f"Showing {len(r['events'])} of {r['total']} matching lines — dashboard: "
            f"{link(tab='all', hours=int(hours), profile=profile, level=level or 'error,suspect,warning,info', grp=log_group, q=search, etype=error_type, sig=signature if error_type else '')}"]
    out = list(head)
    if detail == "full":
        budget = MAX_OUT // max(1, len(r["events"]))
        for e in r["events"]:
            out += [f"\n--- {t(e['ts'])} | {e['profile']} ({e['account']}, {e['region']}) | {e['group']} | "
                    f"{e['level']}{' ' + e['etype'] if e['level'] in ('error', 'suspect') else ''}"
                    + (f" | flagged: {e['hint']}" if e.get("hint") else ""),
                    f"event_id: {e['id']}   stream: {e['stream']}",
                    cap(e["message"], min(4000, max(500, budget)))]
    else:
        groups = {}
        for e in r["events"]:                      # newest first: later ones in a group are older
            key = (e["profile"], e["group"], e["level"], e.get("etype"), _NUM.sub("#", e["message"][:300]))
            g = groups.get(key)
            if g:
                g["n"] += 1
                g["oldest"] = e["ts"]
            else:
                groups[key] = {"e": e, "n": 1, "oldest": e["ts"]}
        for g in groups.values():
            e = g["e"]
            prob = e["level"] in ("error", "suspect")
            out += [f"\n--- {t(e['ts'])} | {e['profile']} | {e['group']} | {e['level']}"
                    + (f" {e['etype']}" if prob else "") + (f" | flagged: {e['hint']}" if e.get("hint") else "")
                    + (f" | ×{g['n']} (oldest {t(g['oldest'])[11:]})" if g["n"] > 1 else ""),
                    f"event_id: {e['id']}",
                    _problem_text(e["message"], 1500) if prob else cap(e["message"], 400)]
        if len(groups) < len(r["events"]):
            out.append(f"\n({len(r['events'])} lines folded into {len(groups)}; detail=\"full\" shows each line whole)")
    if not raw and len("\n".join(out)) > LINES_SUMMARY_MIN_CHARS:
        s = _summarize_lines(hours, profile, level, log_group, log_group_prefix, search, error_type, signature, limit)
        if s:
            return finish(head + s)
        return _shrink(finish(out), "get_log_lines")
    return finish(out)


def _summarize_lines(hours, profile, level, log_group, log_group_prefix, search, error_type, signature, limit):
    """get_log_lines, long result: the tower's model (cloud when on) reads the lines instead of Claude."""
    try:
        r = api("/api/ai/summarize", kind="lines", profile=profile, level=level, grp=log_group,
                grp_prefix=log_group_prefix, q=search, etype=error_type, sig=signature if error_type else "",
                hours=hours, limit=max(limit, LINES_SUMMARY_READ),
                question="Summarize these log lines for a developer: what is failing or unusual, how often, "
                         "which functions / records / partner APIs, and the exact key error messages. Short bullets.")
        if r.get("error"):
            return None
        j = _wait_job(r["id"], LINES_SUMMARY_WAIT)
        if j.get("status") == "running" or j.get("error") or not j.get("answer"):
            return None
    except Exception:
        return None
    who = "Cloud-model" if r.get("cloud") else "Local-model"
    ids = r.get("event_ids") or []
    return [f"{who} summary of {r['lines']} lines ({r.get('model', '?')}; verify key facts):", j["answer"],
            *([f"\nKey error lines, newest first (event_id for get_line_context / locate_code): {', '.join(ids)}"]
              if ids else []),
            "Exact lines: get_line_context(event_id), or this call with raw=True (detail=\"full\" for whole messages)."]

@tool()
@guard
def get_line_context(event_id: str, minutes_before: float = 2, minutes_after: float = 1) -> str:
    """What the same log stream (same Lambda container / task) printed around one line — the
    best way to see the inputs and steps that led to an error. event_id comes from get_log_lines."""
    r = api("/api/context", id=event_id, before=minutes_before, after=minutes_after)
    if not r.get("event"):
        return "That event isn't loaded (it may be older than the 24-hour cache). Re-run get_log_lines."
    e = r["event"]
    out = [f"{e['profile']} | {e['group']} | stream {e['stream']} — {len(r['lines'])} lines from "
           f"{minutes_before} min before to {minutes_after} min after {t(e['ts'])}"]
    for x in r["lines"]:
        mark = ">>> " if x["id"] == event_id else "    "
        msg = x["message"] if x["id"] == event_id else cap(x["message"], 1500)
        out.append(f"{mark}{t(x['ts'])} [{x['level']}] {msg}")
    return finish(out)


@tool()
@guard
def log_group_volume(hours: float = 24, profile: str = "", limit: int = 25) -> str:
    """What's coming through each log group / state machine: total lines and the mix of
    errors, hidden errors, warnings, info and Lambda platform lines, plus when it last logged."""
    note = ensure_range(hours)
    rows = api("/api/volume", hours=hours, profile=profile)
    out = [note + f"{len(rows)} log groups, last {hours}h — dashboard: {link(tab='volume', hours=int(hours), profile=profile)}"]
    show = rows if limit <= 0 else rows[:limit]
    for v in show:
        out.append(f"- {v['profile']} | {v['group']}: {v['total']} lines (errors {v['error']}, hidden "
                   f"{v['suspect']}, warn {v['warning']}, info {v['info']}, platform {v['platform']}); "
                   f"last {t(v['last'])[5:16]}")
    rest = rows[len(show):]
    if rest:
        problem = [v for v in rest if v["error"] or v["suspect"]]
        out.append(f"+{len(rest)} quieter groups ({sum(v['total'] for v in rest)} lines; "
                   f"{sum(v['error'] for v in rest)} errors, {sum(v['suspect'] for v in rest)} hidden)"
                   + (": with problems - " + ", ".join(f"{v['profile']}|{v['group'].split('/')[-1]} "
                                                       f"(e{v['error']}/h{v['suspect']})" for v in problem[:15])
                      if problem else "") + ". limit=0 lists all.")
    return finish(out)


@tool()
@guard
def load_history(hours: float) -> str:
    """Ask the dashboard to pull an older range (e.g. 168 = 7 days, 720 = 30 days) from AWS.
    It loads in the background; other tools then cover that range. Pulled history is kept 24h."""
    api("/api/backfill", hours=hours)
    return ensure_range(hours) or f"The last {hours}h are already loaded."


@tool()
@guard
def whats_new(profile: str = "") -> str:
    """What changed recently: error patterns first seen in the last 24h, patterns spiking well
    above their usual daily rate, and patterns that were marked fixed but came back."""
    rows = api("/api/summary", hours=24, profile=profile, level="error,suspect", hide_muted=1)
    reg = [m for m in api("/api/mutes") if m.get("regression") and (not profile or m["profile"] in ("", profile))]
    out = [f"Last 24h{' for ' + profile if profile else ''} — dashboard: {link(tab='patterns', hours=24, profile=profile, level='error,suspect')}"]
    if rows and rows[0].get("baseline_hours", 999) < 48:
        out.append(f"Note: baseline still building ({rows[0]['baseline_hours']}h of history), so NEW/SPIKE are provisional.")
    if reg:
        out.append("\n## Regressions (marked fixed, came back)")
        out += [f"- {m['etype']}: {m['sig'][:140]} ({m['profile'] or 'all profiles'}) — {m['since_count']}× since "
                f"marked fixed {t(m['at'])}; last {t(m['last_seen'])}" for m in reg]
    for key, title in (("is_new", "New (first seen in the last 24h)"), ("is_spike", "Spiking")):
        sel = [g for g in rows if g.get(key)]
        if sel:
            out.append(f"\n## {title}")
            for g in sel[:20]:
                out.append(f"- [{g['level']}] {g['etype']}: {g['sig'][:140]} — {g['count']}× in {top(g['profiles'], 3)}, "
                           f"{top(g['log_groups'], 2)}" + (f"; {g['last24']} today vs {g['prev7_daily_avg']}/day before"
                                                           if key == "is_spike" else f"; first seen {t(g['first_seen'])}"))
    if len(out) == 1 or (len(out) == 2 and out[1].startswith("Note")):
        out.append("Nothing new, spiking or regressed in the last 24h.")
    return finish(out)


@tool()
@guard
def mute_pattern(error_type: str, signature: str, profile: str = "", status: str = "muted",
                 note: str = "") -> str:
    """Hide a known pattern from the feed, overviews and pop-ups. status="muted" hides it for good
    (known noise); status="fixed" hides what happened so far and flags it as a REGRESSION if it
    ever comes back. error_type + signature come from list_error_patterns. profile="" = all accounts.
    Only do this when the user asks to mute or confirms something is fixed."""
    api("/api/mute", etype=error_type, sig=signature, profile=profile,
        status="fixed" if status == "fixed" else "muted", note=note)
    return (f"{'Marked fixed' if status == 'fixed' else 'Muted'}: {error_type}: {signature[:120]} "
            f"({profile or 'all profiles'}).")


@tool()
@guard
def unmute_pattern(error_type: str, signature: str, profile: str = "") -> str:
    """Undo mute_pattern for a pattern."""
    r = api("/api/unmute", etype=error_type, sig=signature, profile=profile)
    return "Unmuted." if r.get("removed") else "No matching mute found (check profile)."


@tool()
@guard
def list_muted() -> str:
    """Patterns that are muted or marked fixed, when, and whether any fixed ones came back."""
    ms = api("/api/mutes")
    if not ms:
        return "Nothing is muted or marked fixed."
    return finish([f"- {m['status'].upper()}{' → REGRESSION' if m['regression'] else ''} | {m['etype']}: "
                   f"{m['sig'][:120]} | {m['profile'] or 'all profiles'} | since {t(m['at'])}"
                   + (f" | seen {m['since_count']}× since, last {t(m['last_seen'])}" if m['since_count'] else "")
                   + (f" | note: {m['note']}" if m.get("note") else "") for m in ms])


@tool()
@guard
def partner_api_health(hours: float = 24, profile: str = "") -> str:
    """API problems with partner services (HubSpot, NetSuite, Epicor, QuickBooks, ...) across all
    clients: auth (401 / expired token), permission (403), rate limit (429), server error (5xx),
    timeout. Flags problems hitting several clients in the last hour - usually the partner's side
    or a shared credential rather than one repo's code."""
    note = ensure_range(hours)
    rows = api("/api/partners", hours=hours, profile=profile)
    out = [note + f"Partner API problems, last {hours}h — dashboard: {link(tab='partners', hours=int(hours), profile=profile)}"]
    if not rows:
        out.append("None found.")
    for r in rows[:40]:
        out.append(f"- {r['service']} | {r['problem']}{' | SEVERAL CLIENTS IN LAST HOUR' if r['several_clients_now'] else ''}"
                   f" | {r['count']} lines ({r['last_hour']} in last hour) | clients: {top(r['profiles'], 4)} | "
                   f"functions: {top(r['functions'], 3)} | last {t(r['last'])}\n  example: "
                   + cap(r["sample"], 400).replace("\n", " "))
    return finish(out)


@tool()
@guard
def get_step_function_input(event_id: str = "", execution_arn: str = "", profile: str = "") -> str:
    """The data a failed (or retried) Step Functions run was working on: the run's input, and for
    each failed state its input and the exact payload sent to the Lambda/task. Use it to write a
    local test that reproduces the failure before fixing it. Pass event_id of a stepfunctions:...
    line from get_log_lines, or execution_arn + profile. The data can contain customer records:
    use it locally, and anonymise anything that goes into a committed test fixture."""
    r = api("/api/sfn_input", id=event_id, execution_arn=execution_arn, profile=profile)
    if r.get("error"):
        return r["error"]
    out = [f"Execution: {r['execution_arn']}", "\n## Run input", "```json", r.get("run_input") or "(none)", "```"]
    for f in r["failures"]:
        out.append(f"\n## Failed in state '{f['state']}' — {f['error'] or f['event']}"
                   + (f" (called {f['lambda']})" if f.get("lambda") else ""))
        if f.get("cause"):
            out.append("Cause: " + cap(f["cause"], 1500))
        if f.get("lambda_payload"):
            out += ["Payload sent to the Lambda/task:", "```json", f["lambda_payload"], "```"]
        if f.get("state_input") and f.get("state_input") != f.get("lambda_payload"):
            out += ["State input:", "```json", f["state_input"], "```"]
    if not r["failures"]:
        out.append("\n(No failed states in this run's history.)")
    return finish(out)


def _scan_note(profile=""):
    st = api("/api/infra/status", profile=profile)
    pend = [x["profile"] for x in st if not x["scanned_at"]]
    errs = [f"{x['profile']}: {k} ({v})" for x in st for k, v in x["errors"].items()]
    out = ""
    if pend:
        out += f"NOTE: infrastructure scan still running for {', '.join(pend)}; results incomplete.\n"
    if errs:
        out += "Unavailable (usually a missing read permission): " + "; ".join(errs[:12]) + "\n"
    return out


def _when(ms):
    return t(ms) if ms else "-"


@tool()
@guard
def schedules_health(profile: str = "", only_problems: bool = False) -> str:
    """EventBridge schedules / scheduled rules vs what actually ran: for each schedule its
    expression, target Lambda or state machine, expected vs actual runs in the last 24h, missed
    run times, last run (and whether it timed out / failed) and next run. Catches jobs that stopped
    silently (disabled schedule, missing target, never triggered) - those never log an error."""
    rows = api("/api/infra/schedules", profile=profile)
    bad = [r for r in rows if r["status"] in ("not running", "missed runs", "target missing", "last run failed")]
    out = [_scan_note(profile) + f"{len(rows)} schedules, {len(bad)} with problems — dashboard: {link(tab='schedules', profile=profile)}"]
    for r in (bad if only_problems else rows):
        out.append(f"- [{r['status'].upper()}] {r['profile']} | {r['name']} ({r['source']}) | {r['expression']}"
                   f"{' ' + r['tz'] if r.get('tz') not in (None, 'UTC') else ''} -> {r['function'] or r['state_machine'] or r['target']}"
                   f" | expected {r['expected']}, ran {r['actual']} | last run {_when(r['last_run'])}"
                   f"{' (' + r['last_run_status'] + ')' if r.get('last_run_status') else ''} | next {_when(r['next_run'])}"
                   + (f" | {r['detail']}" if r['detail'] else "")
                   + (f" | missed at: {', '.join(_when(m) for m in r['missed'][-5:])}" if r['missed'] else ""))
    return finish(out)


@tool()
@guard
def inventory(profile: str = "", function: str = "", only_flagged: bool = False) -> str:
    """Lambda inventory for a client (or one function): runtime + support status, layers (and
    whether a newer layer version exists), secrets it uses, timeout and memory headroom from the
    last 24h of runs, throttles, cold starts and estimated monthly cost."""
    rows = api("/api/infra/functions", profile=profile, function=function)
    if only_flagged:
        rows = [r for r in rows if r["flags"]]
    out = [_scan_note(profile) + f"{len(rows)} functions — dashboard: {link(tab='inventory', profile=profile)}"]
    for r in rows[:120]:
        out.append(f"- {r['profile']} | {r['name']} | {r['runtime'] or '?'} ({r['runtime_text']}) | timeout {r['timeout']}s"
                   f" (max run {r['max_ms'] or '-'} ms = {r['timeout_pct'] if r['timeout_pct'] is not None else '-'}%) | memory {r['memory']} MB"
                   f" (max used {r['mem_used_mb'] or '-'} MB) | {r['invocations_24h']} runs/24h | ~${r['cost_30d']}/30d"
                   + (f" | layers: {', '.join(l.split(':', 6)[-1] for l in r['layers'])}" if r['layers'] else "")
                   + (f" | secrets: {', '.join(r['secrets'])}" if r['secrets'] else "")
                   + (f" | NEEDS ATTENTION: {'; '.join(r['flags'])}" if r['flags'] else "")
                   + (f" ({', '.join(r['outdated_layers'])})" if r['outdated_layers'] else ""))
    return finish(out)


@tool()
@guard
def upgrade_checklist(profile: str = "") -> str:
    """What to upgrade, per client: functions on deprecated or soon-deprecated Lambda runtimes
    (with AWS's dates), functions on an older layer version than the latest, and the package
    versions inside each layer version in use (to compare clients / spot old libraries)."""
    fns = api("/api/infra/functions", profile=profile)
    lays = api("/api/infra/layers", profile=profile)
    out = [_scan_note(profile) + f"Upgrade checklist — dashboard: {link(tab='inventory', profile=profile)}"]
    rt = [f for f in fns if f["runtime_status"] in ("deprecated", "soon")]
    out.append(f"\n## Runtimes ({len(rt)} functions)")
    out += [f"- {f['profile']} | {f['name']}: {f['runtime']} - {f['runtime_text']}" for f in rt] or ["- all on supported runtimes"]
    old = [l for l in lays if l["outdated"]]
    out.append(f"\n## Outdated layer versions ({len(old)})")
    out += [f"- {l['profile']} | {l['layer']}:{l['version']} (latest {l['latest']}) used by {', '.join(l['functions'])}" for l in old] \
        or ["- none (or layer versions couldn't be read)"]
    out.append("\n## Packages per layer version in use")
    for l in lays:
        pk = ", ".join(f"{k} {v}" for k, v in sorted(l["packages"].items())) or (l.get("note") or "-")
        out.append(f"- {l['profile']} | {l['layer']}:{l['version']}: {cap(pk, 1200)}")
    return finish(out)


@tool()
@guard
def apis_and_alarms(profile: str = "") -> str:
    """API Gateway health for the last 24h (requests, 4xx, 5xx, p99 latency per stage, and which
    Lambda handles each route - 5xx on a webhook endpoint usually means lost events) plus
    CloudWatch alarms that are currently firing."""
    r = api("/api/infra/apis", profile=profile)
    out = [_scan_note(profile) + f"Dashboard: {link(tab='apis', profile=profile)}", "\n## API Gateway (24h)"]
    for a in r["apis"]:
        out.append(f"- {a['profile']} | {a['api']} ({a['kind']}) stage {a['stage']}: {a['requests']} requests, {a['e4']} 4xx, "
                   f"{a['e5']} 5xx, p99 {a['p99_ms'] or '-'} ms" + (f" | {'; '.join(a['flags'])}" if a['flags'] else "")
                   + " | routes: " + ", ".join(f"{x['route']}{' -> ' + x['function'] if x['function'] else ''}" for x in a["routes"][:8]))
    if not r["apis"]:
        out.append("- none found")
    firing = [a for a in r["alarms"] if a["state"] == "ALARM"]
    out.append(f"\n## Alarms firing ({len(firing)} of {len(r['alarms'])})")
    out += [f"- {a['profile']} | {a['name']} ({a['metric']}) since {_when(a['since'])}: {a['reason'][:200]}" for a in firing] or ["- none"]
    return finish(out)


@tool()
@guard
def secrets_overview(profile: str = "") -> str:
    """Secrets Manager metadata (never the values): last changed / rotated / read, which Lambdas
    use each secret, and flags - changed in the last 48h, not read in 30+ days, rotation overdue,
    and 'possibly related' when auth errors (401/403) started soon after a secret changed."""
    rows = api("/api/infra/secrets", profile=profile)
    out = [_scan_note(profile) + f"{len(rows)} secrets — dashboard: {link(tab='inventory', profile=profile)}"]
    for r in rows:
        out.append(f"- {r['profile']} | {r['name']} | changed {_when(r['last_changed'])} | rotated {_when(r['last_rotated'])} | "
                   f"read {_when(r['last_accessed'])} | rotation {'on' if r['rotation'] else 'off'} | used by "
                   f"{', '.join(r['functions']) or 'not found in env vars'}"
                   + (f" | {'; '.join(r['flags'])}" if r['flags'] else "") + (f" | {'; '.join(r['related'])}" if r['related'] else ""))
    return finish(out)


@tool()
@guard
def cost_estimate(profile: str = "") -> str:
    """Estimated Lambda compute cost per client for 30 days, from the last 24h of runs (billed
    duration x memory + requests at list price, no free tier), and the most expensive functions."""
    rows = api("/api/infra/cost", profile=profile)
    out = [f"Estimated Lambda cost (30 days, from last 24h of runs) — dashboard: {link(tab='inventory', profile=profile)}"]
    for r in rows:
        out.append(f"- {r['profile']}: ~${r['cost_30d']:.2f} | top: " + ", ".join(
            f"{x['name']} ${x['cost_30d']} ({x['invocations_24h']}/day, {x['memory']} MB, avg {x['avg_ms']} ms)"
            for x in r["top"][:4] if x["cost_30d"] > 0))
    return finish(out)


@tool()
@guard
def daily_digest(profile: str = "") -> str:
    """Per-client summary of what needs attention today: broken schedules, regressions, new and
    spiking errors, deploy results, partner API problems, firing alarms, API 5xx, functions near
    their limits and the upgrade backlog. Good as a morning check or a summary to post."""
    r = api("/api/digest", profile=profile)
    return finish([_scan_note(profile) + r["text"], f"\nDashboard: {link(tab='digest', profile=profile)}"])


@tool()
@guard
def rescan_infrastructure(profile: str = "") -> str:
    """Re-read schedules, functions, layers, secrets metadata, APIs and alarms now (normally every
    15 minutes) - e.g. right after deploying or changing a schedule. Takes about a minute."""
    api("/api/infra/rescan", profile=profile)
    return "Re-scan started; results update in about a minute."


def _find_group(function, profile):
    rows = api("/api/ops/groups", profile=profile, hours=72)
    m = [r for r in rows if r["function"] == function or r["group"] == function or (r["function"] or "").endswith(function)]
    return m


@tool()
@guard
@digested("clients_status")
def clients_status(raw: bool = False) -> str:
    """Red/amber/green status per client with reasons, error counts (1h/6h/24h) and recent deploys.
    Start here for "how are my clients?". Long results are condensed by the tower's cloud model
    (problems first); raw=True returns everything."""
    cards = api("/api/ops/clients")
    out = [f"Dashboard: {link(tab='clients')} (★ = priority project)"]
    asleep = [c["profile"] for c in cards if c.get("asleep")]
    for c in [c for c in cards if not c.get("asleep")]:
        trend = lambda a, b: "" if b is None else (" (up from %d)" % b if a > b * 1.2 and a - b > 2 else
                                                   " (down from %d)" % b if a < b * 0.8 and b - a > 2 else "")
        out.append(f"\n## {'★ ' if c.get('priority') == 'high' else ''}{c['profile']}: {c['status'].upper()}"
                   + (" (on demand)" if c.get("priority") == "on_demand" else ""))
        out.append(f"errors 24h {c['errors_24h']}{trend(c['errors_24h'], c['errors_prev'])}, hidden {c['hidden_24h']}, "
                   f"runs {c['runs_24h']} ({c['failed_runs_24h']} failed), records {c['records_24h']}"
                   + (f" (usually ~{c['records_usual']}/day)" if c.get("records_usual") else "")
                   + f", schedules {c['sched_ok']}/{c['sched_total']} ok, ~${c['cost_30d']}/30d"
                   + (f", last deploy {c['last_deploy']['function']} {t(c['last_deploy']['at'])}: {c['last_deploy']['verdict']}"
                      if c.get("last_deploy") else ""))
        w = c.get("windows") or {}
        if w:
            def pc(cur, prev):
                if prev is None:
                    return ""
                return f" (prev {prev})"
            out.append("errors / hidden: " + " | ".join(
                f"last {k}: {w[k]['errors']}{pc(w[k]['errors'], w[k]['prev_errors'])} / {w[k]['hidden']}"
                f"{pc(w[k]['hidden'], w[k]['prev_hidden'])}" for k in ("1h", "6h", "24h")))
        for d in c.get("recent_deploys") or []:
            rate = (lambda x: f"{100 * x:.1f}%/run" if d["rate_per"] == "invocation" else f"{x:.1f}/h")
            out.append(f"  deploy {d['function']} {t(d['at'])}: {d['verdict']}"
                       + (f" (errors+hidden {rate(d['rate_before'])} -> {rate(d['rate_after'])}, "
                          f"{d['window_hours']}h before vs {d['after_hours']}h after)" if d["before_loaded"] else ""))
        out += [f"- {r}" for r in c["reasons"][:10]]
    if asleep:
        out.append(f"\nOn demand, not loaded: {', '.join(asleep)} (ask about one with profile=<name> to load it).")
    return finish(out)


@tool()
@guard
def trace_record(record_id: str = "", profile: str = "", days: float = 7, include_step_functions: bool = True,
                 job_id: str = "") -> str:
    """Follow one record (HubSpot deal id, NetSuite id, email, order number...) through the
    integrations: every log line, Lambda run and Step Functions execution (input/output) mentioning
    it, as a timeline. Searches CloudWatch directly for just that ID up to `days` back. Narrow with
    profile when you know the client - much faster. Takes 10s to a few minutes; if it's still
    running, call again with the returned job_id."""
    if not job_id:
        if not record_id.strip():
            return "Give a record_id (or a job_id from an earlier call)."
        job_id = api("/api/ops/trace/start", term=record_id.strip(), profile=profile, days=days,
                     sfn=1 if include_step_functions else 0)["id"]
    j = {}
    for _ in range(30):
        j = api("/api/ops/trace", id=job_id)
        if j.get("status") != "running":
            break
        time.sleep(1)
    if j.get("error"):
        return j["error"]
    out = [f"Trace of \"{j['term']}\" over {j['days']:g} days — {j['status'].upper()}: {len(j['hits'])} lines in "
           f"{len(j['timeline'])} runs, {len(j['sfn'])} Step Functions executions. job_id={job_id}",
           f"Dashboard: {link(tab='trace', trace=j['term'], profile=profile)}"]
    if j["status"] == "running":
        out.append(f"Still searching ({j['accounts_done']}/{j['accounts']} accounts, {j['groups_searched']} log groups). "
                   f"Call trace_record(job_id=\"{job_id}\") again for the rest.")
    for e in j["sfn"]:
        out.append(f"- STEP FUNCTIONS {t(e['start'])} | {e['profile']} | {e['state_machine']}/{e['execution']} | {e['status']}"
                   f" | id in {'input' if e['in_input'] else 'output'} | {e['arn']}")
    for g in j["timeline"]:
        out.append(f"\n### {t(g['start'])} | {g['profile']} | {g['group']} | {g['outcome']} | stream {g['stream']}")
        for l in g["lines"][:15]:
            out.append(f"  {t(l['ts'])} [{l['level']}] {cap(l['message'], 600)}  (event_id: {l['id']})")
        if len(g["lines"]) > 15:
            out.append(f"  ... {len(g['lines']) - 15} more lines")
    if j.get("partial") or j.get("errors"):
        out.append("\nNotes: " + "; ".join((j.get("partial") or []) + (j.get("errors") or []))[:1500])
    return finish(out)


@tool()
@guard
def list_runs(function: str, profile: str = "", hours: float = 24, only_problems: bool = False,
              limit: int = 30, detail: str = "brief") -> str:
    """A Lambda's individual runs (newest first): end time, duration, records processed, errors,
    hidden errors, memory, outcome (ok / failed / timeout / hidden errors / no records) and the first
    problem line. detail="brief" (default) folds runs of consecutive clean OK runs into one line;
    detail="full" lists every run (up to `limit`). Use get_run to read one run's log."""
    m = _find_group(function, profile)
    if not m:
        return f"No Lambda runs loaded for '{function}'{' in ' + profile if profile else ''} (check the name / profile)."
    if len(m) > 1 and not profile:
        return "That function exists in several accounts: " + ", ".join(sorted({x['profile'] for x in m})) + ". Pass profile."
    g = m[0]
    runs = api("/api/ops/runs", profile=g["profile"], region=g["region"], grp=g["group"], hours=hours)
    if only_problems:
        runs = [r for r in runs if r["outcome"] != "ok"]
    out = [f"{g['profile']} | {g['group']}: {len(runs)} runs in {hours:g}h — dashboard: {link(tab='runs', profile=g['profile'])}"]
    shown, ok_run = 0, []

    def flush_ok():
        if not ok_run:
            return
        if len(ok_run) == 1 or detail == "full":
            for x in ok_run:
                out.append(f"- {t(x['end'])} | {x['duration_ms'] / 1000:.1f}s | records {x['records'] if x['records'] is not None else '-'} | OK | request_id {x['request_id']}")
        else:
            recs = [x["records"] for x in ok_run if x["records"] is not None]
            out.append(f"- {len(ok_run)} OK runs {t(ok_run[-1]['end'])} → {t(ok_run[0]['end'])}, "
                       f"avg {sum(x['duration_ms'] for x in ok_run) / len(ok_run) / 1000:.1f}s"
                       + (f", records {min(recs)}–{max(recs)}" if recs else "") + " (no problems)")
        ok_run.clear()
    same = []

    def pkey(r):
        fp = (r.get("first_problem") or {}).get("line") or ""
        return (r["outcome"], _NUM.sub("#", fp[:160]))

    def flush_same():
        if not same:
            return
        if len(same) > 2:
            x = same[0]
            errs = sum(y["errors"] for y in same)
            hid = sum(y["hidden"] for y in same)
            out.append(f"- {len(same)} more {x['outcome'].upper()} runs {t(same[-1]['end'])[5:16]} → {t(same[0]['end'])[5:16]} "
                       f"with the same first problem (errors {errs}, hidden {hid} in total; "
                       f"request_ids {same[-1]['request_id']} … {same[0]['request_id']})")
        else:
            for x in same:
                out.append(f"- {t(x['end'])} | {x['duration_ms'] / 1000:.1f}s | records {x['records'] if x['records'] is not None else '-'} | "
                           f"errors {x['errors']} hidden {x['hidden']} | {x['outcome'].upper()} | request_id {x['request_id']} (same problem as above)")
        same.clear()
    last_key = None
    for r in runs[: max(1, min(limit, 300))]:
        if detail != "full" and r["outcome"] == "ok" and not r.get("first_problem") and not r["errors"] and not r["hidden"]:
            flush_same()
            last_key = None
            ok_run.append(r)
            continue
        flush_ok()
        if detail != "full" and last_key is not None and pkey(r) == last_key:
            same.append(r)
            continue
        flush_same()
        last_key = pkey(r)
        out.append(f"- {t(r['end'])} | {r['duration_ms'] / 1000:.1f}s | records {r['records'] if r['records'] is not None else '-'} | "
                   f"errors {r['errors']} hidden {r['hidden']} | {r['mem_used']}/{r['memory']} MB | {r['outcome'].upper()}"
                   f"{' (cold start)' if r['cold_start'] else ''} | request_id {r['request_id']}"
                   + (f"\n    first problem: {r['first_problem']['line'][:250]}" if r.get("first_problem") else ""))
    flush_ok()
    flush_same()
    if len(runs) > limit:
        out.append(f"(+{len(runs) - limit} older runs; raise limit to see them)")
    return finish(out)


@tool()
@guard
def get_run(function: str, request_id: str, profile: str = "", detail: str = "brief") -> str:
    """What one Lambda run logged, in order (request_id from list_runs) - the clearest way to read
    what happened inside a single failing or empty run. detail="brief" (default) collapses repeated
    lines and keeps every error / hidden-error line with what came just before it; detail="full"
    returns every line. For a summary instead, use summarize_logs."""
    m = _find_group(function, profile)
    if not m:
        return f"No Lambda runs loaded for '{function}'."
    g = m[0]
    r = api("/api/ops/run", profile=g["profile"], region=g["region"], grp=g["group"], request_id=request_id)
    if not r:
        return "Run not found in the loaded logs (it may be older than the 24-hour cache)."
    out = [f"{g['profile']} | {g['group']} | request {request_id} | ended {t(r['end'])} | {r['duration_ms'] / 1000:.1f}s | "
           f"{r['outcome'].upper()} | records {r['records']} | {r['mem_used']}/{r['memory']} MB | stream {r['stream']}"]
    lines = r.get("lines_list", [])
    if detail == "full":
        for l in lines:
            out.append(f"{t(l['ts'])} [{l['level']}] {cap(l['message'], 2500)}")
        return finish(out)
    out += _brief_lines(lines)
    return finish(out)


@tool()
@guard
def did_nothing_check(profile: str = "") -> str:
    """Syncs that ran without erroring but processed 0 records or far fewer than usual (from lines
    like "Processed 25 deals"), and log groups that suddenly went quiet or silent compared with the
    previous week (usually the source system stopped sending data)."""
    rows = api("/api/ops/nothing", profile=profile)
    out = [f"{len(rows)} findings — dashboard: {link(tab='runs', profile=profile)}"]
    out += [f"- {d['profile']} | {d['group']} | {d['kind'].upper()}: {d['detail']}" for d in rows] or ["- nothing suspicious"]
    return finish(out)


@tool()
@guard
def locate_code(event_id: str) -> str:
    """For an error line (event_id from get_log_lines), the files and lines in YOUR repos from its
    stack trace: local path, VS Code link, GitHub link and the surrounding code. Functions are
    matched to repo folders automatically (repos.json next to the dashboard can override)."""
    r = local_code(api("/api/ops/code", id=event_id))
    if r.get("error"):
        return r["error"]
    if not r.get("mapped"):
        return (f"No repo folder found for function '{r.get('function')}'. Add it to repos.json next to the dashboard: "
                f'{{"{r.get("function")}": "C:\\path\\to\\its\\folder"}}')
    out = [f"Function {r['function']} -> repo {r['mapped']['repo']} ({r['mapped']['how']})"]
    own = [f for f in r["frames"] if f.get("path")]
    for f in own:
        out += [f"\n{f['path']}:{f['line']} in {f['func'] or '?'}" + (f"  ({f['github']})" if f.get("github") else ""),
                "```", f.get("snippet") or "", "```"]
    if not own:
        ev = api("/api/context", id=event_id, before=0, after=0)
        msg = next((x["message"] for x in ev.get("lines", []) if x.get("id") == event_id), "") or r.get("message", "")
        sites = find_print_site(msg, r["mapped"].get("dir"))
        if sites:
            out.append("No stack trace - the code that printed this line is most likely:")
            for s in sites:
                out += [f"\n{s['path']}:{s['line']}", "```", s["snippet"], "```"]
        else:
            out.append("No stack-trace frames from your own code in this line (library-only or no traceback).")
    return finish(out)


@tool()
@guard
def add_note(error_type: str, signature: str, note: str, profile: str = "", ignore_below_per_day: int = 0) -> str:
    """Attach a team note to an error pattern ("known HubSpot rate limit, retry handles it") - shown
    in the dashboard and in every tool output for that pattern. ignore_below_per_day > 0 keeps it out
    of the 'needs attention' lists while it stays under that daily count. Empty note removes it.
    Only add notes when the user asks."""
    api("/api/ops/note", etype=error_type, sig=signature, profile=profile, note=note,
        ignore_below=ignore_below_per_day or "")
    return "Note saved." if note or ignore_below_per_day else "Note removed."


@tool()
@guard
def client_report(profile: str, days: float = 7, tower_summary: bool = True) -> str:
    """Client-facing health report for one client over `days`: Lambda and workflow success rates
    (from CloudWatch metrics), records processed, errors vs the previous period, issues resolved,
    open items, scheduled-job problems, changes deployed, third-party service issues and recommended
    maintenance. Returned as markdown - offer to turn it into a doc. Printable version via the link.
    tower_summary (default on) adds a short client-friendly summary written by the tower's model."""
    r = api("/api/ops/report", profile=profile, days=days)
    if r.get("error"):
        return r["error"]
    out = [r["markdown"], f"\nPrintable / PDF: {base()}/report?profile={urllib.parse.quote(profile)}&days={days:g}"]
    if tower_summary:
        jid, ans, err = _tower_job("narrative", r["markdown"], seconds=60)
        out.insert(0, f"**Summary** (drafted by the tower's model - review): {ans.strip()}\n" if ans else
                   f"(No local summary: {err or 'still being written, try again shortly'})\n")
    return finish(out)


def _wait_job(jid, seconds=45):
    j = {}
    for _ in range(int(seconds / 1.5)):
        j = api("/api/ai/job", id=jid)
        if j.get("status") != "running":
            return j
        time.sleep(1.5)
    return j


@tool()
@guard
def summarize_logs(question: str = "", profile: str = "", level: str = "", log_group: str = "",
                   log_group_prefix: str = "", search: str = "", error_type: str = "", signature: str = "",
                   hours: float = 24, limit: int = 300, job_id: str = "") -> str:
    """The LOCAL model reads up to `limit` matching log lines and returns a short summary / answer to
    `question` - prefer over get_log_lines for the gist. Poll with job_id if still working."""
    if not job_id:
        r = api("/api/ai/summarize", kind="lines", question=question, profile=profile, level=level, grp=log_group,
                grp_prefix=log_group_prefix, q=search, etype=error_type, sig=signature if error_type else "",
                hours=hours, limit=max(10, min(limit, 800)))
        if r.get("error"):
            return r["error"] + " (Use get_log_lines instead.)"
        job_id, n, ids = r["id"], r["lines"], r.get("event_ids") or []
        who = ("Cloud-model" if r.get("cloud") else "Local-model") + (f" ({r['model']})" if r.get("model") else "")
    else:
        n, ids, who = None, [], "Tower-model"
    j = _wait_job(job_id)
    if j.get("status") == "running":
        return f"The local model is still reading. Call summarize_logs(job_id=\"{job_id}\") again in ~30s."
    if j.get("error"):
        return f"Local model failed: {j['error']}. Use get_log_lines instead."
    return finish([f"{who} summary{f' of {n} lines' if n else ''} (verify key facts):", j.get("answer") or "",
                   *([f"\nKey error lines (event_id for get_line_context / locate_code): {', '.join(ids)}"] if ids else [])])


# ============================================================================ the tower answers
_prof_cache = {"at": 0.0, "names": []}


def _raw(name):
    import inspect
    return inspect.unwrap(REGISTRY[name])      # past guard and digested: internal calls get the full output


def _profiles():
    if time.time() - _prof_cache["at"] > 600:
        _prof_cache.update(at=time.time(), names=[c["profile"] for c in api("/api/ops/clients")])
    return _prof_cache["names"]


def _guess_profile(text):
    low = text.lower()
    for p in sorted(_profiles(), key=len, reverse=True):
        if re.search(r"(?<![a-z0-9])" + re.escape(p.lower()) + r"(?![a-z0-9])", low) or \
                ("_" in p and p.lower().replace("_", " ") in low):
            return p
    return ""


def _client_section(text, profile):
    for part in text.split("\n## "):
        head = part.split("\n", 1)[0]
        if re.search(r"(?<![\w])" + re.escape(profile) + r":", head):
            return "## " + part
    return text


CTX_WAIT = 150                   # project_context: seconds to wait for the tower's answer


@tool()
@guard
def project_context(client: str, question: str = "", refresh: bool = False, job_id: str = "") -> str:
    """Ask about a client's emails and meetings: the tower's model reads that client's archive (every mail thread and
    meeting transcript, kept in the repo's git-ignored _context folder, plus a running SUMMARY.md) and returns a short
    answer citing file names and dates. Use this instead of Gmail / Fireflies tools for client history.
    refresh=True archives the latest mail first (slower). Exact wording: more_tools("context_file")."""
    if job_id:
        j = _wait_job(job_id, CTX_WAIT)
        meta = {}
    else:
        r = api("/api/context/ask", client=client, question=question, refresh=1 if refresh else "")
        if r.get("error"):
            return r["error"]
        meta = r
        j = _wait_job(r["id"], CTX_WAIT)
    if j.get("status") == "running":
        return f"Still reading - call project_context(client={client!r}, job_id={j.get('id') or meta.get('id')!r})."
    if j.get("error") or not j.get("answer"):
        return f"The tower couldn't answer: {j.get('error') or 'no answer'}"
    head = (f"{client} archive as of {meta.get('as_of')} ({meta.get('items')} items; read: "
            f"{', '.join(meta.get('files', [])[:8])}{'…' if len(meta.get('files', [])) > 8 else ''})" if meta else client)
    stale = f"\n(Client brief may be stale: {meta['stale']})" if meta.get("stale") else ""
    return finish([head + stale, j["answer"],
                   "Tower's model summary - check the cited file (more_tools('context_file')) before acting on a date or commitment."])


@tool()
@guard
def context_status() -> str:
    """Client mail + meeting archive: per client counts and newest item, unsorted count, backfill, last run, errors."""
    s = api("/api/context/status")
    if s.get("error"):
        return s["error"]
    lr = s.get("last_run") or {}
    out = [f"Archive {'on' if s['enabled'] else 'off'}{' - running: ' + s['progress'] if s['busy'] else ''}; backfill "
           f"{'done' if s.get('backfill_done') else 'not done'}; last run {t(lr.get('at'))} "
           f"({lr.get('emails', 0)} threads, {lr.get('meetings', 0)} meetings); {s['rules']} rules"
           + (f"; error: {s['last_error']}" if s.get("last_error") else "")
           + (f"; {s['skipped_threads']} Gmail thread(s) unreadable, e.g. {s['skipped_last'][-1]}" if s.get("skipped_threads") else "")]
    for c in s["clients"]:
        out.append(f"- {c['client']}: {c['emails']} threads, {c['meetings']} meetings, newest {t(c['newest'])}"
                   + (f", brief stale ({c['summary_stale']})" if c.get("summary_stale") else ""))
    return finish(out)


@tool()
@guard
def context_unsorted(limit: int = 20) -> str:
    """Archived mail / meetings that couldn't be matched to exactly one client (id, subject, people, why)."""
    r = api("/api/context/unsorted", limit=limit)
    rows = [f"- {x['id']} | {t(x['last'])} | {x['kind']} | {x['subject'][:80]} | {x['people'][:100]} | {x['why']}"
            for x in r.get("items", [])]
    return finish([f"{len(rows)} unsorted (move: more_tools('context_move', ...)); clients: {', '.join(r.get('clients', []))}"] + rows)


@tool()
@guard
def context_move(id: str, client: str, learn: bool = True) -> str:
    """File an archived item under a client (moves the file, rebuilds the brief). learn=True also teaches a rule
    (the sender's domain, or the address for gmail.com etc.) so the same people are filed automatically."""
    r = api("/api/context/move", id=id, client=client, learn=1 if learn else 0)
    return r.get("error") or f"Moved to {client}" + (f"; learned: {', '.join(r['learned'])}" if r.get("learned") else "")


@tool()
@guard
def context_file(client: str, name: str, max_chars: int = 12000) -> str:
    """One archived file (exact wording): name = a file name from project_context's answer, or SUMMARY.md."""
    r = api("/api/context/file", client=client, name=name, max_chars=max_chars)
    if r.get("error"):
        return r["error"]
    return r["text"] + (f"\n… cut at {max_chars} of {r['chars']} chars (raise max_chars)" if r.get("cut") else "")


@tool()
@guard
def client_status(client: str, refresh: bool = False) -> str:
    """The client's one-page STATUS.md (what they asked / we owe, waiting on them, built but not deployed, deploy
    problems, next step) - rebuilt daily by the tower from mail, meetings, tasks, deploys and the repo. Read this
    first in any client chat instead of re-reading old docs. refresh=True rebuilds it now (~1 min)."""
    if refresh:
        r = api("/api/context/status_rebuild", client=client)
        return r.get("error") or "Rebuilding on the tower - call client_status(client) again in a minute."
    r = api("/api/context/file", client=client, name="STATUS.md", max_chars=8000)
    return r.get("error") and f"{r['error']} - try client_status(client, refresh=True)" or r["text"]


@tool()
@guard
def context_purge(client: str, confirm: str = "") -> str:
    """Delete one client's whole archive (mail, meetings, attachments, brief, learned rules). confirm = the client name."""
    r = api("/api/context/purge", client=client, confirm=confirm)
    return r.get("error") or f"Deleted {r['deleted_items']} archived items for {client}. {r.get('note', '')}"


@tool()
@guard
def context_run(hours: float = 0) -> str:
    """Archive new mail + meetings now (default: since the last run; hours= to look further back)."""
    r = api("/api/context/run", hours=hours or "")
    return r.get("error") or "Started - check context_status in a minute."


DRAFT_WAIT = 150                 # history_check / draft_message: seconds to wait for the tower


@tool()
@guard
def history_check(client: str, text: str, job_id: str = "") -> str:
    """BEFORE asking a client anything, drafting to them, or starting a new feature for them: checks the questions,
    assumptions and plans in `text` against everything the client already said (archived emails + meetings).
    Returns ALREADY ANSWERED (file + exact quote), CONFLICTS with history, and the REAL GAPS - only ask about those."""
    if not job_id:
        r = api_post("/api/drafts/check", {"client": client, "text": text})
        if r.get("error"):
            return r["error"]
        job_id = r["id"]
    j = {}
    for _ in range(int(DRAFT_WAIT / 2)):
        j = api("/api/drafts/job", id=job_id)
        if j.get("status") != "running":
            break
        time.sleep(2)
    if j.get("status") == "running":
        return f"Still checking - call history_check(client={client!r}, text='', job_id={job_id!r})."
    if j.get("error"):
        return f"History check failed: {j['error']}"
    p = j.get("result") or {}
    if p.get("error"):
        return p["error"]
    out = [f"{client}: {p.get('items', 0)} items checked against history as of {p.get('as_of')} "
           f"({len(p.get('answered', []))} answered, {len(p.get('conflicts', []))} conflicts, {len(p.get('gaps', []))} real gaps)"
           + (f" - {p['note']}" if p.get("note") else "")]
    for a in p.get("conflicts", []):
        out.append(f"CONFLICT: {a['item']} -> history: {a['answer']} [{a['file']}{' ' + a['date'] if a.get('date') else ''}] \"{a['quote']}\"")
    for a in p.get("answered", []):
        out.append(f"ANSWERED: {a['item']} -> {a['answer']} [{a['file']}{' ' + a['date'] if a.get('date') else ''}] \"{a['quote']}\"")
    for g in p.get("gaps", []):
        out.append(f"GAP: {g}")
    for g in p.get("new", []):
        out.append(f"NEW (our plan, not discussed before): {g}")
    out.append("Answers are quoted word for word from the archive (unverifiable claims were kept as gaps).")
    return finish(out)


@tool()
@guard
def draft_message(client: str, intent: str = "", channel: str = "email", to: str = "", cc: str = "", subject: str = "",
                  thread_id: str = "", text: str = "") -> str:
    """Draft a client message on the tower, in the user's own tone (his past emails to that client), history-checked:
    questions the client already answered are removed, conflicts are flagged, only real gaps are asked. channel="email"
    -> also a Gmail draft (never sent; thread_id = Gmail thread to reply in); "slack" -> Drafts tab to copy.
    Give `intent` (what to say) or your own `text` to check and polish. Never sends anything."""
    r = api_post("/api/drafts/create", {"client": client, "intent": intent, "channel": channel, "to": to, "cc": cc,
                                         "subject": subject, "thread_id": thread_id, "text": text, "source": "claude"})
    if r.get("error"):
        return r["error"]
    did, d = r["id"], {}
    for _ in range(int(DRAFT_WAIT / 3)):
        d = api("/api/drafts/get", id=did)
        if d.get("status") != "working":
            break
        time.sleep(3)
    if d.get("status") == "working":
        return f"Draft #{did} is still being written - it will appear on the Drafts tab ({link(tab='drafts')})."
    if d.get("status") == "error":
        return f"Draft #{did} failed: {d.get('error')}"
    p = d.get("report") or {}
    where = ("Gmail drafts + " if d.get("gmail_draft_id") else "") + "Drafts tab"
    out = [f"Draft #{did} ({d['channel']}, {where}) - history: {len(p.get('answered', []))} already answered (removed), "
           f"{len(p.get('conflicts', []))} conflicts, {len(p.get('gaps', []))} real gaps" + (f". Note: {d['error']}" if d.get("error") else "")]
    for a in p.get("conflicts", []):
        out.append(f"CONFLICT for the user: {a['item']} -> history: {a['answer']} [{a['file']}]")
    out += ["", d.get("body") or ""]
    return finish(out)


@tool()
@guard
def waiting_on(client: str = "", refresh: bool = False) -> str:
    """Who owes the user something: emails where he wrote last asking for a review / answer / access, vendor
    tickets, and tasks in status waiting - with business days waited. After 3 business days the tower drafts a
    nudge (Gmail draft, never sent)."""
    r = api("/api/waiting", client=client, as_text=1, refresh=1 if refresh else "")
    return r.get("error") or r.get("text") or "No data yet."


@tool()
@guard
def reports(client: str = "", name: str = "", run: bool = False, candidates: bool = False) -> str:
    """Scheduled read-only reports per client repo (registered in <repo>/tools/reports.json): latest status and what
    changed since the previous run. name= shows that report's latest output; run=True runs it now; candidates=True
    lists scripts that look like checks but aren't registered."""
    if candidates:
        r = api("/api/reports/candidates", client=client)
        c = r.get("candidates") or {}
        return r.get("error") or ("\n".join(f"{k}: {', '.join(v)}" for k, v in c.items()) or "No candidate scripts found.")
    if name and run:
        r = api("/api/reports/run", repo=client, name=name)
        return r.get("error") or "Running on the tower - call reports(client, name) in a minute."
    if name:
        r = api("/api/reports/output", repo=client, name=name)
        return r.get("error") or r["text"] + ("\n… cut" if r.get("cut") else "")
    r = api("/api/reports", client=client, as_text=1)
    return r.get("error") or r.get("text") or "No data yet."


@tool()
@guard
def repo_checks(kind: str = "all", client: str = "", run: bool = False, detail: str = "summary") -> str:
    """Weekly repo checks: kind = secrets (masked secret sweep of existing files), hygiene (big .git, .gitignore,
    tracked junk / data, duplicate copies), drift (sandbox vs prod copies, new differences only), stepfunctions
    (Task states without Retry / Catch / failure alert), all. run=True re-runs secrets / hygiene / drift now.
    detail="summary" (default) = counts per repo + keys to rotate; detail="full" = every finding (narrow with kind/client).
    kind='drift_accept', client=<pair name> accepts the current differences of that pair as the new baseline."""
    r = api("/api/repocheck", kind=kind, client=client, run=1 if run else "", detail=detail)
    return r.get("error") or r.get("text") or "No data yet."


@tool()
@guard
def not_deployed(client: str = "", refresh: bool = False) -> str:
    """Work that hasn't reached the deploy branch, per client repo (tower scan every 30 min): commits not pushed,
    branches ahead of main (pushed or local only), uncommitted files. client="" = every repo with something pending."""
    r = api("/api/repos/undeployed", client=client, as_text=1, refresh=1 if refresh else "")
    return r.get("error") or r.get("text") or "No data yet."


@tool()
@guard
def voice_profile(rebuild: bool = False) -> str:
    """The style guide the tower drafts with (how the user writes, built from his sent mail + his edits to drafts).
    rebuild=True rebuilds it now (it also rebuilds weekly and after every 8 edits)."""
    r = api("/api/drafts/voice", rebuild=1 if rebuild else "")
    if r.get("started"):
        return "Rebuilding on the tower - call voice_profile() again in a minute."
    return r.get("text") or f"No voice profile yet. {r.get('error') or 'It is built once the archive has 10+ of your sent emails.'}"


@tool()
@guard
def drafts_list(status: str = "ready", client: str = "") -> str:
    """Drafts waiting on the dashboard (id, client, channel, subject, history check counts)."""
    r = api("/api/drafts", status=status, client=client, limit=30)
    rows = []
    for d in r.get("items", []):
        p = d.get("report") or {}
        rows.append(f"#{d['id']} {d['status']} | {d['client']} | {d['channel']}{' (Gmail)' if d.get('gmail_draft_id') else ''} | "
                    f"{(d.get('subject') or d.get('intent') or '')[:70]} | {len(p.get('answered', []))} answered, "
                    f"{len(p.get('conflicts', []))} conflicts, {len(p.get('gaps', []))} gaps")
    return finish([f"{len(rows)} drafts ({status or 'all'}) - {link(tab='drafts')}"] + rows)


@tool()
@guard
def ask_tower(question: str, profile: str = "", function: str = "", hours: float = 24, job_id: str = "") -> str:
    """Ask the tower anything about the clients, errors, runs, deploys or tasks ("what's wrong with
    stellaromics?", "why does hs-to-ns-prod fail?", "what changed since yesterday?"). The tower gathers the
    dashboard data (status, patterns, latest examples, lines before them, code, runs, deploys, tasks) and
    its model answers in ~300 words with evidence ids. profile / function are guessed from the question
    if empty. Prefer this to chaining investigate / get_log_lines / get_line_context."""
    if job_id:
        j = _wait_job(job_id, ASK_WAIT)
        if j.get("status") == "running":
            return f"Still thinking - call ask_tower(question=..., job_id=\"{job_id}\") again shortly."
        return finish(["Tower answer (verify before acting):", j.get("answer") or j.get("error") or ""])
    prof = profile or _guess_profile(question)
    fn = function
    if prof and not fn:
        try:
            names = sorted({g["function"] for g in api("/api/ops/groups", profile=prof, hours=hours) if g.get("function")},
                           key=len, reverse=True)
            fn = next((n for n in names if n.lower() in question.lower()), "")
        except Exception:
            fn = ""
    parts = []

    def add(title, call):
        try:
            parts.append((title, call() or ""))
        except Exception as ex:
            parts.append((title, f"(couldn't get this: {type(ex).__name__}: {ex})"))
    if prof:
        add("client status", lambda: _client_section(_raw("clients_status")(), prof))
        add("investigation", lambda: _raw("investigate")(prof, fn, "", "", hours))
        add("error patterns", lambda: _raw("list_error_patterns")(hours=hours, profile=prof, limit=15, detail="full"))
        if fn:
            add(f"log lines of {fn}", lambda: _raw("get_log_lines")(hours=hours, profile=prof, log_group_prefix=f"/aws/lambda/{fn}",
                                                                     level="error,suspect,warning", limit=100, detail="lines", raw=True))
        add("deploys", lambda: _raw("list_deploys")(profile=prof, hours=72))
        add("tasks", lambda: _raw("tasks_list")(client=prof, detail="full"))
    else:
        add("all clients", lambda: _raw("clients_status")())
        add("morning brief", lambda: api("/api/ai/brief").get("text") or "")
        if re.search(r"tower|model|cloud|token|usage|health|ollama|dashboard|gpu", question, re.I):
            add("system health", lambda: _raw("system_health")())
    text = "\n\n".join(f"===== {t_} =====\n{x}" for t_, x in parts)[:ASK_CONTEXT_CHARS]
    r = api_post("/api/ai/prompt", {"template": "ask", "text": text, "question": f"Question: {question}"})
    if r.get("error"):
        return f"The tower couldn't answer ({r['error']}). Use investigate(profile=...) instead."
    j = _wait_job(r["id"], ASK_WAIT)
    if j.get("status") == "running":
        return f"The tower is still thinking - call ask_tower(question=..., job_id=\"{r['id']}\") in ~30s."
    if j.get("error") or not j.get("answer"):
        return f"The tower couldn't answer ({j.get('error') or 'empty answer'}). Use investigate(profile=...) instead."
    return finish([f"Tower answer for {prof or 'all clients'}{' / ' + fn if fn else ''} (read: {', '.join(t_ for t_, _ in parts)}; "
                   f"~{len(text) // 4:,} tokens read on the tower) — dashboard: "
                   f"{link(tab='errors' if prof else 'clients', profile=prof, hours=int(hours))}",
                   j["answer"], "(Verify before acting: investigate / get_log_lines / get_line_context with the same profile.)"])


@tool()
@guard
def research(question: str, depth: str = "normal", job_id: str = "") -> str:
    """Web research done on the tower: its model plans searches, reads the pages (Ollama web search +
    fetch) and returns a short report with numbered sources. Use for anything needing several pages
    (comparing tools / vendors, docs, pricing, how-tos, recent changes). depth: quick | normal | deep.
    Takes 30 s - 3 min; poll with job_id."""
    if not job_id:
        r = api_post("/api/ai/research", {"question": question, "depth": depth})
        if r.get("error"):
            return f"The tower can't research right now ({r['error']}) - use your own web search."
        job_id = r["id"]
    j = _wait_job(job_id, RESEARCH_WAIT)
    if j.get("status") == "running":
        return (f"Still researching ({j.get('stage', '')}) - call research(question=..., job_id=\"{job_id}\") "
                f"again in ~30s.")
    if j.get("error") or not j.get("answer"):
        return f"The tower's research failed ({j.get('error') or 'empty'}) - use your own web search."
    return finish([f"Tower research report (searched: {'; '.join(j.get('queries') or [])}). Verify key facts "
                   f"against the sources before relying on them:", j["answer"]])


_pending_changes = {}


def _apply_blocks(texts, answer):
    """texts {rel: text} + the model's SEARCH/REPLACE blocks -> ({rel: new text}, problems)."""
    new, problems = dict(texts), []
    blocks = _re.findall(r"FILE:[ \t]*([^\n]+)\n<<<<<<< SEARCH\n(.*?)\n?=======\n(.*?)\n?>>>>>>> REPLACE", answer, _re.S)
    if not blocks:
        problems.append("no edit blocks in the answer")
    for n, (f, s, r) in enumerate(blocks, 1):
        f = f.strip().strip("`")
        key = f if f in new else next((k for k in new if k.endswith(f) or f.endswith(k)), None)
        if not key:
            problems.append(f"block {n}: unknown file {f}")
            continue
        if not s.strip():
            problems.append(f"block {n}: empty SEARCH")
            continue
        t = new[key]
        if t.count(s) == 1:
            new[key] = t.replace(s, r)
            continue
        # tolerate trailing-space differences: match line by line
        tl, sl = t.split("\n"), [x.rstrip() for x in s.split("\n")]
        hits = [i for i in range(len(tl) - len(sl) + 1) if [x.rstrip() for x in tl[i:i + len(sl)]] == sl]
        if len(hits) == 1:
            i = hits[0]
            new[key] = "\n".join(tl[:i] + r.split("\n") + tl[i + len(sl):])
        else:
            problems.append(f"block {n} ({key}): SEARCH text found {t.count(s) or len(hits)} times, needs exactly 1")
    return new, problems


@tool()
@guard
def code_change(instruction: str, files: str, apply_id: str = "", job_id: str = "") -> str:
    """The tower's model writes a code change across one or more files and you get ONLY the diff - you
    don't read the files. files: comma list of paths (relative to the repos folder, or absolute); use
    find_code / fix_brief first to know which. Review the diff, then call again with apply_id=<id> to
    write exactly that diff (Python is syntax-checked; refused if a file changed meanwhile). Write
    tricky logic yourself."""
    if apply_id:
        p = _pending_changes.pop(apply_id, None)
        if not p:
            return "Unknown or already used apply_id - draft it again."
        for real, (raw, txt, crlf) in p["files"].items():
            if open(real, "rb").read() != raw:
                return f"{real} changed since the draft - nothing written; draft it again."
        for real, (raw, txt, crlf) in p["files"].items():
            with open(real, "wb") as fh:
                fh.write((txt.replace("\n", "\r\n") if crlf else txt).encode("utf-8"))
        return f"Applied to {len(p['files'])} file(s): " + ", ".join(p["files"]) + ". Run the tests (local_run)."
    reals = {}
    for f in [x.strip() for x in files.split(",") if x.strip()]:
        try:
            real = _resolve(f)
        except ValueError as ex:
            return str(ex)
        if not os.path.isfile(real) or DENY.search(os.path.basename(real)):
            return f"Not a file I can change: {f}"
        root = next((r for r in _roots() if real.startswith(r + os.sep)), os.path.dirname(real))
        reals[os.path.relpath(real, root).replace(os.sep, "/")] = real
    if not reals:
        return "Give files=\"path1, path2\"."
    raws = {rel: open(real, "rb").read() for rel, real in reals.items()}
    texts = {rel: b.decode("utf-8", errors="replace").replace("\r\n", "\n") for rel, b in raws.items()}
    blob = "\n\n".join(f"===== FILE: {rel} =====\n{t}" for rel, t in texts.items())
    if len(blob) > CODE_CHANGE_CHARS:
        return f"Those files are {len(blob):,} chars (limit {CODE_CHANGE_CHARS:,}) - pass fewer files."
    if job_id:
        j = _wait_job(job_id, seconds=CODE_CHANGE_WAIT)
        jid, ans, err = (job_id, None, None) if j.get("status") == "running" else (None, j.get("answer"), j.get("error"))
    else:
        jid, ans, err = _tower_job("patch", blob, f"Instruction: {instruction}", seconds=CODE_CHANGE_WAIT)
    if err:
        return f"The tower couldn't draft it ({err}) - make this change yourself."
    if ans is None:
        return f"Still drafting - call code_change(instruction=..., files=..., job_id=\"{jid}\") again shortly."
    if ans.strip().startswith("CANNOT:"):
        return "The tower declined: " + ans.strip()[:400] + " - make this change yourself."
    new, problems = _apply_blocks(texts, ans)
    if problems:
        return "The tower's draft couldn't be applied cleanly (" + "; ".join(problems)[:600] + \
            "). Try a narrower instruction or fewer files, or make the change yourself."
    diff, bad = [], []
    for rel, t in texts.items():
        if new[rel] == t:
            continue
        diff += list(_difflib.unified_diff(t.split("\n"), new[rel].split("\n"), f"a/{rel}", f"b/{rel}", n=2, lineterm=""))
        if rel.endswith(".py"):
            try:
                compile(new[rel], rel, "exec")
            except SyntaxError as ex:
                bad.append(f"{rel} line {ex.lineno}: {ex.msg}")
    if not diff:
        return "The tower's draft changes nothing."
    note = next((l for l in ans.splitlines() if l.startswith("NOTE:")), "")
    if bad:
        return finish(["Draft has a syntax error (" + "; ".join(bad) + ") - not saved. Diff:", "```diff", *diff, "```"])
    aid = uuid.uuid4().hex[:8]
    _pending_changes[aid] = {"files": {reals[rel]: (raws[rel], new[rel], b"\r\n" in raws[rel])
                                       for rel in texts if new[rel] != texts[rel]}, "at": time.time()}
    review = _review_diff("\n".join(diff), instruction, "", ",".join(reals))
    return finish([f"Tower draft ({len(diff)} diff lines) - check it and the review below, then "
                   f"code_change(instruction=..., files=..., apply_id=\"{aid}\") writes exactly this:",
                   "```diff", *diff, "```", note, "", review])


def _review_diff(diff, intent="", repo="", files="", job_id=""):
    """Cloud review of a diff (finders + verifier votes, risk tier, how to revert) -> text."""
    try:
        if not job_id:
            r = api_post("/api/ai/review", {"diff": diff, "intent": intent, "repo": repo, "files": files})
            if r.get("error"):
                return f"Review: not available ({r['error']})."
            job_id = r["id"]
        j = _wait_job(job_id, REVIEW_WAIT)
    except Exception as ex:
        return f"Review: not available ({type(ex).__name__})."
    if j.get("status") == "running":
        return f"Review still running - review_change(job_id=\"{job_id}\") in ~30s."
    if j.get("error") or not j.get("answer"):
        return f"Review failed ({j.get('error') or 'empty'})."
    return "Review: " + j["answer"]


@tool()
@guard
def review_change(repo: str = "", intent: str = "", base: str = "", path: str = "", job_id: str = "") -> str:
    """Cloud code review of the uncommitted changes in a repo (or base="main" / a commit range like
    "main...branch"): several finder passes + verifier votes, only confirmed findings labeled Important /
    Nit / Pre-existing with file:line, a risk tier (low / medium / high) and how to revert. Run it before
    committing or deploying any change you or the tower wrote. intent = what the change should do."""
    if job_id:
        return finish([_review_diff("", job_id=job_id)])
    try:
        real = _resolve(repo)
    except ValueError as ex:
        return str(ex)
    if base and not _REF_OK.match(base):
        return f"'{base}' doesn't look like a git ref."
    cmd = ["git", "diff", "--patch", "--unified=3"] + ([base] if base else ["HEAD"]) + (["--", path] if path else [])
    try:
        r = subprocess.run(cmd, cwd=real, capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as ex:
        return f"git failed: {ex}"
    if r.returncode != 0:
        return "git error: " + r.stderr.decode("utf-8", errors="replace")[:500]
    diff = r.stdout.decode("utf-8", errors="replace")
    if not diff.strip():
        return "No changes to review (git diff is empty; new files must be `git add`-ed to show up)."
    files = ",".join(_re.findall(r"^\+\+\+ b/(.+)$", diff, _re.M))
    return finish([f"{repo or real}: {diff.count(chr(10))} diff lines in {files.count(',') + 1} file(s).",
                   _review_diff(diff, intent, os.path.basename(real), files)])


@tool()
@guard
def quality_report(days: float = 30) -> str:
    """How good the tower's judgement is: triage outcomes (was "actionable" right - muted / task / fixed /
    ignored), verifier results, the latest eval score, diff reviews, bug-class sweeps and bad-deploy alerts."""
    r = api("/api/quality/text")
    return finish([r.get("text") or r.get("error") or "?"])


@tool()
@guard
def triage_feedback(profile: str, error_type: str, signature: str, label: str, note: str = "") -> str:
    """Tell the tower what a pattern really was: label = actionable | noise | external | unclear (or clear).
    It scores the triage against it and it joins the eval set. error_type + signature from list_error_patterns."""
    r = api("/api/quality/label", profile=profile, etype=error_type, sig=signature, label=label, note=note)
    return r.get("error") or f"Saved: {profile} {error_type} = {label}."


@tool()
@guard
def triage_eval(target: str = "cloud", verify: bool = True, job_id: str = "") -> str:
    """Re-run the triage on every labeled pattern (your labels + muted = noise, tasks / fixes = actionable)
    and score it: accuracy, false alarms, misses. target = "cloud" or "local" (compare models before switching).
    Runs weekly by itself; takes a few minutes."""
    if not job_id:
        r = api("/api/quality/eval", target=target, verify="1" if verify else "0")
        if r.get("error"):
            return r["error"]
        job_id = r["id"]
    j = _wait_job(job_id, 150)
    if j.get("status") == "running":
        return f"Eval still running - triage_eval(job_id=\"{job_id}\") in a minute."
    return finish([j.get("answer") or j.get("error") or "?"])


@tool()
@guard
def sweep_bug_class(profile: str, error_type: str, signature: str = "", job_id: str = "") -> str:
    """After fixing an error pattern: the tower names its bug class, searches every repo on the tower for the
    same weakness and checks each hit with the cloud model -> file:line list of likely repeats. Also runs
    nightly for recently fixed / confirmed patterns (see sweep_results)."""
    if not job_id:
        r = api("/api/quality/sweep", profile=profile, etype=error_type, sig=signature)
        if r.get("error"):
            return r["error"]
        job_id = r["id"]
    j = _wait_job(job_id, 150)
    if j.get("status") == "running":
        return f"Sweep still running - sweep_bug_class(profile=..., error_type=..., job_id=\"{job_id}\") in a minute."
    return finish([j.get("answer") or j.get("error") or "?"])


@tool()
@guard
def sweep_results(n: int = 5) -> str:
    """The latest bug-class sweeps (nightly + on demand): bug class and the file:line places with the same weakness."""
    r = api("/api/quality/sweeps", n=n)
    return finish([r.get("text") or r.get("error") or "?"])


@tool()
@guard
def morning_brief(refresh: bool = False) -> str:
    """Start here for "how are my clients / what needs attention today?": a short status of every client
    (needs action / watch / quiet / tasks) written by the tower each morning. refresh=True rewrites it now."""
    b = api("/api/ai/brief")
    if b.get("error"):
        return _raw("clients_status")()
    stale = not b.get("at") or time.time() * 1000 - b["at"] > BRIEF_MAX_AGE_HOURS * 3_600_000
    if refresh or stale or b.get("busy"):
        if not b.get("busy"):
            api("/api/ai/brief", refresh=1)
        t0 = time.time()
        while time.time() - t0 < ASK_WAIT:
            time.sleep(3)
            b = api("/api/ai/brief")
            if not b.get("busy"):
                break
    if not b.get("text"):
        return "The tower couldn't write the brief" + (f" ({b['error']})" if b.get("error") else "") + \
            ":\n\n" + _raw("clients_status")()
    return finish([f"Morning brief, written {t(b['at'])} by the tower — dashboard: {link(tab='clients')}", b["text"]])


@tool()
@guard
@digested("investigate")
def investigate(profile: str, function: str = "", error_type: str = "", signature: str = "", hours: float = 24,
                raw: bool = False) -> str:
    """Broad look at a client (optionally one function / error): top patterns with notes and triage,
    latest example, preceding lines, code location and run outcomes. Long results are condensed by the
    tower's cloud model (event ids and file:line kept); raw=True returns everything."""
    prefix = f"/aws/lambda/{function}" if function and not function.startswith("/") else function
    rows = api("/api/summary", hours=hours, profile=profile, level="error,suspect", hide_muted=1,
               grp_prefix=prefix or "", etype=error_type, sig=signature if error_type else "")
    out = [f"Investigation: {profile}{' / ' + function if function else ''}, last {hours:g}h — "
           f"dashboard: {link(tab='patterns', profile=profile, hours=int(hours))}"]
    if not rows:
        out.append("No errors or hidden errors (muted / fixed patterns excluded).")
    for i, g in enumerate(rows[:3], 1):
        out.append(f"\n## {i}. [{g['level']}] {g['etype']}: {g['sig'][:160]} — {g['count']}x{flags(g)}")
        out.append(f"log groups: {top(g['log_groups'], 3)} | first {t(g['first_seen'])}, last {t(g['last_seen'])}")
        if i > 2:
            continue
        ev = api("/api/events", profile=profile, etype=g["etype"], sig=g["sig"], hours=hours, limit=1)["events"]
        if not ev:
            continue
        e = ev[0]
        out += [f"latest ({t(e['ts'])}, event_id {e['id']}):", "```", cap(e["message"], 2000), "```"]
        ctx = api("/api/context", id=e["id"], before=2, after=0.5)
        before = [x for x in ctx.get("lines", []) if x["id"] != e["id"]][-12:]
        if before:
            out.append("logged just before:")
            out += [f"  {t(x['ts'])} [{x['level']}] {cap(x['message'], 300)}" for x in before]
        code = local_code(api("/api/ops/code", id=e["id"]))
        own = [f for f in code.get("frames", []) if f.get("path")]
        if own:
            f = own[-1]
            out += [f"code: {f['path']}:{f['line']}", "```", f.get("snippet") or "", "```"]
    groups = api("/api/ops/groups", profile=profile, hours=hours)
    if function:
        groups = [g for g in groups if g["function"] == function]
    elif rows:
        top_groups = list(rows[0]["log_groups"])[:1]
        groups = [g for g in groups if g["group"] in top_groups]
    for g in groups[:1]:
        runs = api("/api/ops/runs", profile=g["profile"], region=g["region"], grp=g["group"], hours=hours)
        if runs:
            from collections import Counter
            oc = Counter(r["outcome"] for r in runs)
            out.append(f"\nruns of {g['function']} ({hours:g}h): {len(runs)} total - " + ", ".join(f"{k} {v}" for k, v in oc.most_common())
                       + f"; latest {t(runs[0]['end'])} {runs[0]['outcome']}, records {runs[0]['records']}")
    return finish(out)


def _rate(x, per):
    return f"{100 * x:.1f}% of invocations" if per == "invocation" else f"{x:.1f}/hour"


@tool()
@guard
def list_deploys(profile: str = "", hours: float = 168, window_hours: float = 24) -> str:
    """Recent Lambda deploys (code changes) and settings changes, newest first, each with a quick
    before/after verdict (fixed / better / no change / worse / new errors / too early).
    A deploy is detected when the function's code fingerprint changes; the version comes from
    'git <sha>' in the function description or a GIT_SHA/VERSION env var if set."""
    rows = api("/api/deploys", profile=profile, hours=hours, window_hours=window_hours)
    out = [f"{len(rows)} deploys in the last {hours}h (comparing {window_hours}h before vs after) — "
           f"dashboard: {link(tab='deploys', hours=int(hours), profile=profile)}"]
    for r in rows:
        d = r["deploy"]
        out.append(
            f"- {t(d['deployed_at'])} | {d['profile']} | {d['function']} | {d['kind']}"
            + (f" {d['label']}" if d.get("label") else "")
            + f" | {r['verdict'].upper()} | errors+hidden {r['before']['error'] + r['before']['suspect']}"
            f" → {r['after']['error'] + r['after']['suspect']} ({_rate(r['rate_before'], r['rate_per'])} → "
            f"{_rate(r['rate_after'], r['rate_per'])}), {r['new_patterns']} new / {r['gone_patterns']} gone patterns"
            + ("" if r.get("before_loaded") else " [before-window not loaded; use did_my_fix_work]"))
    if not rows:
        out.append("No deploys recorded in this range. Deploys are recorded from when tracking started "
                   "(plus each function's most recent deploy).")
    return finish(out)


@tool()
@guard
def did_my_fix_work(function: str, profile: str = "", window_hours: float = 24,
                    deployed_at: str = "") -> str:
    """After a deploy: compares errors before/after the latest deploy of `function` and says whether
    the fix worked (or if it's too early)."""
    r = api("/api/deploy_impact", function=function, profile=profile, window_hours=window_hours,
            deployed_at=deployed_at)
    if r.get("error"):
        return r["error"]
    if r.get("matches"):
        return f"'{function}' exists in several accounts: {', '.join(r['matches'])}. Call again with profile=."
    d, b, a = r["deploy"], r["before"], r["after"]
    out = []
    if r.get("history_loading"):
        out.append("NOTE: the before-deploy window is still being pulled from AWS; re-run in a minute "
                   "for complete numbers.")
    out += [f"## {d['function']} ({d['profile']}, {d['region']}) — {r['verdict'].upper()}",
            f"Deploy: {d['kind']} change at {t(d['deployed_at'])}"
            + (f", version {d['label']}" if d.get("label") else "") + f", runtime {d.get('runtime') or '?'}",
            f"Windows: {r['window_hours']}h before vs {r['after_hours']}h after so far",
            f"Invocations: {b['invocations']} → {a['invocations']}",
            f"Errors: {b['error']} → {a['error']} | hidden errors: {b['suspect']} → {a['suspect']} | "
            f"warnings: {b['warning']} → {a['warning']}",
            f"Error rate: {_rate(r['rate_before'], r['rate_per'])} → {_rate(r['rate_after'], r['rate_per'])}",
            f"Dashboard: {link(tab='all', profile=d['profile'], grp=d['log_group'], hours=max(1, int(r['window_hours'] * 2)), level='error,suspect')}"]
    for status, title in (("new", "NEW since the deploy"), ("still", "Still happening"), ("gone", "Gone since the deploy")):
        rows = [p for p in r["patterns"] if p["status"] == status]
        if rows:
            out.append(f"\n### {title} ({len(rows)})")
            for p in rows[:15]:
                out.append(f"- [{p['level']}] {p['etype']}: {p['sig'][:160]} — {p['before']} → {p['after']}")
                if status != "gone":
                    out.append("  example: " + cap(p["sample"], 600).replace("\n", "\n  "))
    if r.get("previous"):
        out.append("\nEarlier deploys: " + "; ".join(
            f"{t(x['deployed_at'])} {x['kind']}{' ' + x['label'] if x.get('label') else ''}"
            for x in r["previous"]))
    return finish(out)


# --------------------------------------------------------------------------- local reading (code, docs, git)
import fnmatch
import re as _re

SKIP_DIRS = {"_context", "_context_unsorted", "_context_clients", "graphify-out", "_graphify", ".git", "node_modules", "venv", ".venv", "env", "__pycache__", ".idea", ".vscode", "dist", "build",
             ".serverless", "site-packages", ".pytest_cache", ".mypy_cache", "archive", "coverage", ".next"}
# never sent anywhere: secrets, keys, credentials, local databases
DENY = _re.compile(r"(^\.env|secret|credential|password|\.pem$|\.key$|\.pfx$|\.p12$|id_rsa|\.db$|\.sqlite|"
                   r"\.db-wal$|\.db-shm$|\.aws)", _re.I)
TEXT_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".json", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".md", ".txt",
            ".csv", ".tsv", ".sql", ".sh", ".ps1", ".bat", ".html", ".css", ".xml", ".asl", ".graphql", ".java",
            ".cs", ".go", ".rb", ".php", ".r", ".ipynb", ".tf", ".hcl", ".env.example", ".log", ""}
MAX_FILE = 400_000
MAX_TOTAL = 4_000_000


def _roots():
    roots = [r for r in (REPOS or "").split(";") + (DOCS or "").split(";") if r.strip()]
    roots.append(os.path.dirname(HERE))                   # the dashboard repo itself
    return [os.path.realpath(r.strip()) for r in roots]


def _resolve(path):
    """A path inside the allowed folders (your repos root and the dashboard), absolute or relative."""
    p = path.strip().strip('"')
    cands = [p] if os.path.isabs(p) else [os.path.join(r, p) for r in _roots()]
    for c in cands:
        real = os.path.realpath(c)
        if any(real == r or real.startswith(r + os.sep) for r in _roots()) and os.path.exists(real):
            return real
    raise ValueError(f"'{path}' isn't inside the allowed folders ({'; '.join(_roots())}). "
                     f"Set AWS_ERROR_FEED_REPOS to your repos folder (several: separate with ;).")


DOC_EXT = {".pdf", ".docx", ".xlsx", ".pptx"}
MAX_DOC_CHARS = 1_500_000        # text taken from one PDF / Office file


def _doc_text(path):
    """Text of a PDF / Word / Excel / PowerPoint file -> (text, reason if empty)."""
    import zipfile
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext == ".pdf":
            try:
                from pypdf import PdfReader
            except ImportError:
                return "", "PDF reader missing: pip install pypdf"
            pages = PdfReader(path).pages
            text = "\n\n".join(f"[page {i}]\n{p.extract_text() or ''}" for i, p in enumerate(pages, 1))
            return (text[:MAX_DOC_CHARS], "") if text.strip() else ("", "no text layer (scanned PDF)")
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            strip = lambda x: _re.sub(r"<[^>]+>", "", x)
            if ext == ".docx":
                xml = z.read("word/document.xml").decode("utf-8", "replace")
                text = "\n".join(strip(p) for p in _re.findall(r"<w:p[ >].*?</w:p>", xml, _re.S))
            elif ext == ".pptx":
                slides = sorted((n for n in names if _re.match(r"ppt/slides/slide\d+\.xml$", n)),
                                key=lambda n: int(_re.search(r"(\d+)", n.rsplit("/", 1)[1]).group(1)))
                text = "\n\n".join(f"[slide {i}] " + " ".join(_re.findall(r"<a:t>([^<]*)</a:t>", z.read(n).decode("utf-8", "replace")))
                                     for i, n in enumerate(slides, 1))
            else:
                ss = []
                if "xl/sharedStrings.xml" in names:
                    ss = [strip(x) for x in _re.findall(r"<si>(.*?)</si>", z.read("xl/sharedStrings.xml").decode("utf-8", "replace"), _re.S)]
                rows = []
                for n in sorted(x for x in names if _re.match(r"xl/worksheets/sheet\d+\.xml$", x)):
                    rows.append(f"[{n.rsplit('/', 1)[1]}]")
                    for row in _re.findall(r"<row[^>]*>(.*?)</row>", z.read(n).decode("utf-8", "replace"), _re.S):
                        cells = []
                        for attrs, body in _re.findall(r"<c([^>]*)>(.*?)</c>", row, _re.S):
                            v = _re.search(r"<v>(.*?)</v>", body) or _re.search(r"<t[^>]*>(.*?)</t>", body)
                            v = v.group(1) if v else ""
                            cells.append(ss[int(v)] if 't="s"' in attrs and v.isdigit() and int(v) < len(ss) else v)
                        rows.append("\t".join(cells))
                text = "\n".join(rows)
        import html as _html
        text = _html.unescape(text)
        return (text[:MAX_DOC_CHARS], "") if text.strip() else ("", "no text found")
    except Exception as ex:
        return "", f"couldn't read: {type(ex).__name__}"


def _is_text(path):
    try:
        with open(path, "rb") as f:
            return b"\0" not in f.read(4096)
    except OSError:
        return False


def _collect(path, include, max_files):
    docs, skipped, total = [], [], 0
    base_dir = path if os.path.isdir(path) else os.path.dirname(path)
    files = [path] if os.path.isfile(path) else []
    if os.path.isdir(path):
        for dp, dns, fns in os.walk(path):
            dns[:] = sorted(d for d in dns if d not in SKIP_DIRS and not d.startswith("."))
            for fn in sorted(fns):
                files.append(os.path.join(dp, fn))
    pats = [x.strip() for x in include.split(",") if x.strip()]
    for f in files:
        rel = os.path.relpath(f, base_dir).replace("\\", "/")
        name = os.path.basename(f)
        if pats and not any(fnmatch.fnmatch(name, x) or fnmatch.fnmatch(rel, x) for x in pats):
            continue
        if DENY.search(name):
            skipped.append(f"{rel} (looks like secrets/credentials - never sent)")
            continue
        ext = os.path.splitext(name)[1].lower()
        if ext in DOC_EXT:
            text, why = _doc_text(f)
            if not text:
                skipped.append(f"{rel} ({why})")
                continue
            if len(docs) >= max_files or total + len(text) > MAX_TOTAL:
                skipped.append(f"{rel} (limit reached)")
                continue
            docs.append({"name": rel, "text": text})
            total += len(text)
            continue
        if ext not in TEXT_EXT or not _is_text(f):
            continue
        size = os.path.getsize(f)
        if size > MAX_FILE:
            skipped.append(f"{rel} (too big: {size // 1000} KB)")
            continue
        if len(docs) >= max_files or total + size > MAX_TOTAL:
            skipped.append(f"{rel} (limit reached)")
            continue
        try:
            text = open(f, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        docs.append({"name": rel, "text": text})
        total += len(text)
    return docs, skipped


def _read_job(docs, question, kind, header, skipped=(), job_id=""):
    if not job_id:
        r = api_post("/api/ai/read", {"question": question, "docs": docs, "kind": kind})
        if r.get("error"):
            return r["error"]
        job_id = r["id"]
        header += f" ({r.get('chars', 0) // 1000}k chars, {r.get('parts', 1)} part(s))"
    j = _wait_job(job_id, seconds=50)
    if j.get("status") == "running":
        prog = f" ({j.get('done_parts')}/{j.get('parts')} parts read)" if j.get("parts", 1) > 1 else ""
        return (f"The local model is still reading{prog}. Call {kind == 'git' and 'local_git' or 'local_read'}"
                f"(job_id=\"{job_id}\") again in ~30s.")
    if j.get("error"):
        return f"Local model failed: {j['error']}. Read the files directly instead."
    out = [header + " - local-model summary, verify before editing:", j.get("answer") or ""]
    if skipped:
        out.append("Skipped: " + "; ".join(list(skipped)[:12]) + (f" (+{len(skipped) - 12} more)" if len(skipped) > 12 else ""))
    return finish(out)


@tool()
@guard
def local_read(path: str = "", question: str = "", include: str = "", max_files: int = 60, job_id: str = "") -> str:
    """The tower's model reads a file or folder - code in the repos, or documents (PDF, Word, Excel,
    PowerPoint, text) e.g. dropped in the "Tower Inbox" folder (pass the file name) - and returns a summary
    with file:line / page refs or an answer to `question`. include="*.py" filters. Secrets are never sent.
    Poll with job_id."""
    if job_id:
        return _read_job(None, question, "read", "Read", job_id=job_id)
    try:
        real = _resolve(path)
    except ValueError as ex:
        return str(ex)
    docs, skipped = _collect(real, include, max(1, min(max_files, 200)))
    if not docs:
        return f"No readable text files found at {real}" + (f" (skipped: {'; '.join(skipped[:5])})" if skipped else ".")
    return _read_job(docs, question, "read", f"Read {len(docs)} file(s) from {real}", skipped)


_REF_OK = _re.compile(r"^[\w./~^@{}:+-]{1,100}$")


@tool()
@guard
def local_git(repo: str = "", what: str = "log", ref: str = "", n: int = 30, path: str = "", question: str = "",
              job_id: str = "") -> str:
    """The LOCAL model summarises git history or changes: what="log" (last n commits), "diff"
    (uncommitted or ref like main...branch) or "show" (one commit). Read-only."""
    if job_id:
        return _read_job(None, question, "git", "Git", job_id=job_id)
    try:
        real = _resolve(repo)
    except ValueError as ex:
        return str(ex)
    if ref and not _REF_OK.match(ref):
        return f"'{ref}' doesn't look like a git ref."
    n = max(1, min(int(n or 30), 300))
    if what == "log":
        cmd = ["git", "log", f"-n{n}", "--stat", "--date=short", "--format=commit %h  %ad  %an%n    %s%n"]
        cmd += [ref] if ref else []
    elif what == "diff":
        cmd = ["git", "diff", "--stat", "--patch"] + ([ref] if ref else ["HEAD"])
    elif what == "show":
        if not ref:
            return "show needs a commit: ref=\"<hash>\""
        cmd = ["git", "show", "--stat", "--patch", ref]
    else:
        return 'what must be "log", "diff" or "show".'
    if path:
        cmd += ["--", path]
    try:
        r = subprocess.run(cmd, cwd=real, capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as ex:
        return f"git failed: {ex}"
    text = r.stdout.decode("utf-8", errors="replace")
    if r.returncode != 0:
        return "git error: " + r.stderr.decode("utf-8", errors="replace")[:500]
    if not text.strip():
        return "Nothing to show (no commits / no changes)."
    if len(text) > MAX_TOTAL:
        text = text[:MAX_TOTAL] + "\n... (cut)"
    title = f"git {what} {ref}".strip() + (f" -- {path}" if path else "")
    return _read_job([{"name": title, "text": text}], question, "git", f"{title} in {real}")


# --------------------------------------------------------------------------- find code (no model)
import difflib as _difflib
import hashlib as _hashlib
import shlex as _shlex

CODE_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".json", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".md", ".sql",
            ".sh", ".ps1", ".bat", ".html", ".css", ".xml", ".asl", ".graphql", ".java", ".cs", ".go", ".rb",
            ".php", ".tf", ".hcl"}
DATA_EXT = {".csv", ".tsv", ".xlsx", ".xls", ".log", ".txt", ".parquet", ".zip", ".pdf", ".png", ".jpg"}
STOP = set("the a an and or of to in on for is are was be by with from at as it this that where what how which "
           "does do set get when who why find code line lines file files function functions".split())
DECL = _re.compile(r"^\s*(?:async\s+)?(?:def|class|function|export\s+(?:default\s+)?(?:function|class|const)|const\s+\w+\s*=\s*(?:async\s*)?\(|"
                   r"[\w-]+:\s*$|CREATE\s+(?:TABLE|VIEW|FUNCTION))", _re.I)


def _code_files(root, include="", limit=4000):
    pats = [x.strip() for x in include.split(",") if x.strip()]
    files = [root] if os.path.isfile(root) else []
    if os.path.isdir(root):
        for dp, dns, fns in os.walk(root):
            dns[:] = sorted(d for d in dns if d not in SKIP_DIRS and not d.startswith("."))
            for fn in sorted(fns):
                files.append(os.path.join(dp, fn))
                if len(files) > limit:
                    break
    out = []
    base_dir = root if os.path.isdir(root) else os.path.dirname(root)
    for f in files:
        name, rel = os.path.basename(f), os.path.relpath(f, base_dir).replace("\\", "/")
        if DENY.search(name):
            continue
        if pats and not any(fnmatch.fnmatch(name, x) or fnmatch.fnmatch(rel, x) for x in pats):
            continue
        if not pats and os.path.splitext(name)[1].lower() not in CODE_EXT:
            continue
        try:
            if os.path.getsize(f) > MAX_FILE:
                continue
        except OSError:
            continue
        out.append((f, rel))
    return out


def _top_roots():
    rs = sorted({r for r in _roots() if os.path.isdir(r)}, key=len)
    return [r for i, r in enumerate(rs) if not any(r.startswith(o + os.sep) for o in rs[:i])]


@tool()
@guard
def find_code(query: str, repo: str = "", include: str = "", max_results: int = 30, context: int = 1) -> str:
    """Search the repos on the laptop (no model, instant): returns only the best-matching lines with
    file:line. query = words or /regex/; repo narrows it; include="*.py" filters."""
    try:
        root = _resolve(repo) if repo else None
    except ValueError as ex:
        return str(ex)
    roots = [root] if root else _top_roots()
    q = query.strip()
    rx = _re.compile(q[1:-1], _re.I) if len(q) > 2 and q.startswith("/") and q.endswith("/") else None
    terms = [] if rx else [w for w in _re.findall(r"[A-Za-z_][A-Za-z0-9_.-]{2,}", q.lower()) if w not in STOP]
    if not rx and not terms:
        return "Give at least one word of 3+ letters (or a /regex/)."
    phrase = q.lower() if not rx and " " in q else None
    hits, scanned = [], 0
    for r in roots:
        for f, rel in _code_files(r, include):
            scanned += 1
            try:
                lines = open(f, encoding="utf-8", errors="replace").read().splitlines()
            except OSError:
                continue
            shown_rel = os.path.relpath(f, r if os.path.isdir(r) else os.path.dirname(r)).replace("\\", "/")
            fname = rel.lower()
            for i, line in enumerate(lines):
                low = line.lower()
                if rx:
                    if not rx.search(line):
                        continue
                    score = 2 + (3 if DECL.match(line) else 0)
                else:
                    n = sum(1 for w in terms if w in low)
                    if not n or n < (len(terms) + 1) // 2:
                        continue
                    score = 2 * n + (3 if DECL.match(line) else 0) + (5 if phrase and phrase in low else 0) \
                        + sum(1 for w in terms if w in fname)
                hits.append((score, shown_rel, i, lines))
    if not hits:
        return f"No matches for {query!r} in {scanned} file(s)" + (f" under {root}" if root else "") + "."
    hits.sort(key=lambda h: (-h[0], h[1], h[2]))
    top_hits = hits[: max(1, min(max_results, 100))]
    by_file = {}
    for s, rel, i, lines in top_hits:
        by_file.setdefault(rel, []).append((i, lines))
    out = [f"{len(hits)} matching line(s) in {scanned} file(s){' under ' + root if root else ''}; best {len(top_hits)}:"]
    ctx = max(0, min(context, 3))
    for rel, items in by_file.items():
        out.append(f"\n{rel}")
        done = set()
        for i, lines in sorted(items, key=lambda x: x[0]):
            for j in range(max(0, i - ctx), min(len(lines), i + ctx + 1)):
                if j in done:
                    continue
                done.add(j)
                mark = ">" if j == i else " "
                out.append(f"{mark}{j + 1:>5}| {lines[j][:200]}")
    out.append("\nOpen only the lines you need; local_read(path, question) explains a file without reading it all.")
    return finish(out)


# --------------------------------------------------------------------------- repo map (cached)
_SYM = {
    ".py": _re.compile(r"^(?:async\s+)?(?:def|class)\s+(\w+)", _re.M),
    ".js": _re.compile(r"^(?:export\s+)?(?:async\s+)?(?:function\s+(\w+)|const\s+(\w+)\s*=\s*(?:async\s*)?\()", _re.M),
    ".ts": _re.compile(r"^(?:export\s+)?(?:async\s+)?(?:function\s+(\w+)|const\s+(\w+)\s*=\s*(?:async\s*)?\(|class\s+(\w+))", _re.M),
}
_map_jobs = {}


def _symbols(text, ext):
    rx = _SYM.get(ext) or (_SYM[".js"] if ext in (".jsx", ".tsx") else None)
    if not rx:
        return []
    out = []
    for m in rx.finditer(text):
        name = next((g for g in m.groups() if g), None) if m.groups() else m.group(1)
        if name and not name.startswith("_") and name not in out:
            out.append(name)
    return out


@tool()
@guard
def repo_map(repo: str, focus: str = "", budget: int = 0, describe: bool = True, max_entries: int = 0) -> str:
    """Repo layout: files, line counts, functions and a cached one-line purpose each. focus="words"
    returns only the most relevant files (and their callers) within `budget` tokens. Without focus the first
    max_entries files are listed (default 100; raise it or map a sub-folder for more)."""
    max_entries = max_entries or REPO_MAP_ENTRIES
    try:
        root = _resolve(repo)
    except ValueError as ex:
        return str(ex)
    files = _code_files(root, "")
    info, data_counts = [], {}
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in SKIP_DIRS and not d.startswith(".")]
        for fn in fns:
            ext = os.path.splitext(fn)[1].lower()
            if ext in DATA_EXT:
                d = os.path.relpath(dp, root).replace("\\", "/")
                data_counts.setdefault(d, {}).setdefault(ext, 0)
                data_counts[d][ext] += 1
    for f, rel in files[:1500]:
        try:
            text = open(f, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        ext = os.path.splitext(f)[1].lower()
        info.append({"name": rel, "sha": _hashlib.sha1(text.encode("utf-8", "replace")).hexdigest(),
                     "lines": text.count("\n") + 1, "syms": _symbols(text, ext), "text": text})
    purposes, note = {}, ""
    if describe and info:
        try:
            purposes = api_post("/api/ai/filemap_known", {"files": [{"name": i["name"], "sha": i["sha"]} for i in info]})
        except FeedDown:
            purposes = {}
        missing = [i for i in info if i["name"] not in purposes and i["name"].endswith(
            (".py", ".js", ".ts", ".tsx", ".jsx", ".sql", ".yml", ".yaml", ".asl", ".json")) and i["lines"] > 3]
        job = _map_jobs.get(root)
        if job:
            try:
                j = api("/api/ai/job", id=job)
                purposes.update({k: v for k, v in (j.get("purposes") or {}).items()})
                if j.get("status") == "running":
                    note = f"(The tower is describing files: {j.get('done_parts')}/{j.get('parts')} done - call again later for the rest.)"
                else:
                    _map_jobs.pop(root, None)
            except FeedDown:
                pass
        missing = [i for i in missing if i["name"] not in purposes]
        if missing and root not in _map_jobs:
            batch = [{"name": i["name"], "sha": i["sha"], "text": i["text"][:60000]} for i in missing[:400]]
            try:
                r = api_post("/api/ai/filemap", {"files": batch})
                if r.get("id"):
                    _map_jobs[root] = r["id"]
                    note = f"(Started describing {len(batch)} file(s) on the tower - purposes appear on later calls.)"
                elif r.get("error"):
                    note = f"(No purposes: {r['error']})"
            except FeedDown as ex:
                note = f"(No purposes: {ex})"
    if focus:
        return finish(_focused_map(root, info, purposes, focus, budget or 1500, note))
    by_dir = {}
    for i in info:
        d = os.path.dirname(i["name"]) or "."
        by_dir.setdefault(d, []).append(i)
    out = [f"Repo map: {root} — {len(info)} code/config files" + (f" {note}" if note else "")]
    shown = 0
    for d in sorted(by_dir):
        items = by_dir[d]
        dc = data_counts.get(d if d != "." else ".", {})
        extra = f"  + data: " + ", ".join(f"{n} {e}" for e, n in sorted(dc.items())) if dc else ""
        out.append(f"\n{d}/  ({len(items)} files){extra}")
        if shown >= max_entries:
            out.append("   (files not listed - raise max_entries or map a sub-folder)")
            continue
        for i in sorted(items, key=lambda x: x["name"]):
            shown += 1
            syms = (" · " + ", ".join(i["syms"][:REPO_MAP_SYMS]) + ("…" if len(i["syms"]) > REPO_MAP_SYMS else "")) if i["syms"] else ""
            p = purposes.get(i["name"])
            p = short(p, REPO_MAP_PURPOSE_CHARS) if p else p
            out.append(f"  {os.path.basename(i['name'])} ({i['lines']})" + (f" — {p}" if p else "") + syms)
    other = {d: c for d, c in data_counts.items() if d not in by_dir and d != "."}
    if other:
        out.append("\nData-only folders: " + "; ".join(f"{d}/ ({sum(c.values())} files)" for d, c in sorted(other.items())[:20]))
    return finish(out)


def _focused_map(root, info, purposes, focus, budget, note):
    terms = [w for w in _re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", focus.lower()) if w not in STOP]
    if not terms:
        return ["Give focus words of 3+ letters."]
    score = {}
    for i in info:
        low, name, p = i["text"].lower(), i["name"].lower(), (purposes.get(i["name"]) or "").lower()
        syms = [s.lower() for s in i["syms"]]
        score[i["name"]] = sum(3 * (w in name) + 2 * (w in p) + 2 * any(w in s for s in syms)
                               + min(3.0, low.count(w) / 5) for w in terms)
    relevant = [i for i in info if score[i["name"]] > 0]
    relevant.sort(key=lambda i: -score[i["name"]])
    defs = {}
    for i in relevant[:40]:
        for s in i["syms"]:
            if len(s) >= 6:
                defs.setdefault(s, i["name"])
    bonus = {}
    for i in info:                       # files that use what the relevant files define
        for s, owner in defs.items():
            if owner != i["name"] and s in i["text"]:
                bonus[i["name"]] = bonus.get(i["name"], 0) + 0.3 * score[owner]
                bonus[owner] = bonus.get(owner, 0) + 0.1 * score[owner]
    total = lambda i: score[i["name"]] + bonus.get(i["name"], 0)
    ranked = sorted([i for i in info if total(i) > 0], key=lambda i: -total(i))
    out = [f"Repo map for {focus!r} in {root} — most relevant first (~{budget} tokens; {len(info)} files in repo)"
           + (f" {note}" if note else "")]
    size, limit = len(out[0]), budget * 4
    for i in ranked:
        syms = (" · " + ", ".join(i["syms"][:10]) + ("…" if len(i["syms"]) > 10 else "")) if i["syms"] else ""
        p = purposes.get(i["name"])
        line = f"  {i['name']} ({i['lines']})" + (f" — {p}" if p else "") + syms
        if size + len(line) > limit:
            out.append(f"  … {len(ranked) - len(out) + 1} more relevant file(s) - raise budget to see them")
            break
        out.append(line)
        size += len(line)
    if len(out) == 1:
        out.append("No files match that focus - try other words, or call repo_map without focus.")
    out.append("Next: outline(file) for signatures, get_symbol(name) for one function.")
    return out


# --------------------------------------------------------------------------- fix brief
def _tower_job(template, text, question="", seconds=50):
    """(job_id if still running, answer, error)"""
    r = api_post("/api/ai/prompt", {"template": template, "text": text, "question": question})
    if r.get("error"):
        return None, None, r["error"]
    j = _wait_job(r["id"], seconds=seconds)
    if j.get("status") == "running":
        return r["id"], None, None
    if j.get("error"):
        return None, None, j["error"]
    return None, j.get("answer") or "", None


@tool()
@guard
@digested("fix_brief")
def fix_brief(profile: str, function: str = "", error_type: str = "", signature: str = "", hours: float = 24,
              job_id: str = "", raw: bool = False) -> str:
    """Everything to fix ONE error in one call: pattern, triage, latest example, preceding logs, the
    failing code (or the print that wrote it), recent runs + a local diagnosis (verify it). Poll
    with job_id."""
    if job_id:
        j = _wait_job(job_id, seconds=50)
        if j.get("status") == "running":
            return f"Still writing the diagnosis - call fix_brief(profile=\"{profile}\", job_id=\"{job_id}\") again shortly."
        return finish(["TOWER DIAGNOSIS (local model - verify before editing):", j.get("answer") or j.get("error") or ""])
    prefix = f"/aws/lambda/{function}" if function and not function.startswith("/") else function
    rows = api("/api/summary", hours=hours, profile=profile, level="error,suspect", hide_muted=1,
               grp_prefix=prefix or "", etype=error_type, sig=signature if error_type else "")
    if not rows:
        return f"No errors or hidden errors for {profile}{' / ' + function if function else ''} in {hours:g}h."
    g = rows[0]
    b = [f"FIX BRIEF: {profile} — [{g['level']}] {g['etype']}: {g['sig'][:200]} — {g['count']}x in {hours:g}h{flags(g)}",
         f"log groups: {top(g['log_groups'], 3)} | first {t(g['first_seen'])}, last {t(g['last_seen'])}"]
    ev = api("/api/events", profile=profile, etype=g["etype"], sig=g["sig"], hours=hours, limit=1)["events"]
    if ev:
        e = ev[0]
        b += [f"\nlatest ({t(e['ts'])}, event_id {e['id']}):", cap(e["message"], 1800)]
        ctx = api("/api/context", id=e["id"], before=2, after=0.5)
        before, seen_msg = [], set()
        for x in reversed([x for x in ctx.get("lines", []) if x["id"] != e["id"]]):
            if x["message"] in seen_msg:
                continue
            seen_msg.add(x["message"])
            before.insert(0, x)
            if len(before) >= 8:
                break
        if before:
            b.append("\nlogged just before:")
            b += [f"  {t(x['ts'])} [{x['level']}] {cap(x['message'], 220)}" for x in before]
        code = local_code(api("/api/ops/code", id=e["id"]))
        own = [f for f in code.get("frames", []) if f.get("path")]
        if own:
            f = own[-1]
            b += [f"\ncode: {f['path']}:{f['line']}", f.get("snippet") or ""]
        elif code.get("mapped"):
            sites = find_print_site(e["message"], code["mapped"].get("dir"))
            if sites:
                s0 = sites[0]
                b += [f"\ncode that printed this line: {s0['path']}:{s0['line']}", s0["snippet"]]
                b += [f"(also possible: {x['path']}:{x['line']})" for x in sites[1:2]]
            else:
                b.append(f"\nrepo folder: {code['mapped'].get('dir')} (no stack frame and no matching print found - use find_code)")
        if str(e.get("group", "")).startswith("stepfunctions:"):
            b.append("(Step Functions failure: get_step_function_input gives the exact input to reproduce it.)")
    groups = [x for x in api("/api/ops/groups", profile=profile, hours=hours) if x["group"] in list(g["log_groups"])[:1]]
    for grp in groups[:1]:
        runs = api("/api/ops/runs", profile=grp["profile"], region=grp["region"], grp=grp["group"], hours=hours)
        if runs:
            from collections import Counter
            oc = Counter(r["outcome"] for r in runs)
            b.append(f"\nruns of {grp['function']}: {len(runs)} - " + ", ".join(f"{k} {v}" for k, v in oc.most_common())
                     + f"; latest {t(runs[0]['end'])} {runs[0]['outcome']}")
    brief = "\n".join(b)
    try:
        jid, ans, err = _tower_job("fix", brief)
    except FeedDown as ex:
        jid, ans, err = None, None, str(ex)
    tail = (["\nTOWER DIAGNOSIS (local model - verify before editing):", ans] if ans else
            [f"\n(No local diagnosis: {err})"] if err else
            [f"\n(The tower is still writing a diagnosis: fix_brief(profile=\"{profile}\", job_id=\"{jid}\").)"])
    return finish([brief, *tail])


# --------------------------------------------------------------------------- run tests / checks
_SAFE_CMDS = [["pytest"], ["python", "-m", "pytest"], ["python", "-m", "py_compile"], ["python", "-m", "unittest"],
              ["py", "-m", "pytest"], ["py", "-m", "py_compile"], ["python3", "-m", "pytest"],
              ["npm", "test"], ["npm", "run", "test"], ["npm", "run", "lint"], ["node", "--test"],
              ["git", "status"], ["serverless", "print"], ["sls", "print"]]
_BAD_CHARS = _re.compile(r"[;&|<>`$\n\r]")


# Known-failing test baseline: local_run remembers which tests already failed per repo + command and reports only
# NEW failures (fixed ones drop out of the baseline, so they count as new if they break again).
TEST_BASELINE_FILE = os.path.join(HERE, "test_baseline.json")    # git-ignored, one per machine
TEST_CMDS = [["pytest"], ["python", "-m", "pytest"], ["py", "-m", "pytest"], ["python3", "-m", "pytest"],
             ["python", "-m", "unittest"], ["npm", "test"], ["npm", "run", "test"], ["node", "--test"]]
_FAIL_RX = [_re.compile(r"^(?:FAILED|ERROR) (\S+::.+?|\S+\.py)(?: - .*)?$"),           # pytest short summary
            _re.compile(r"^(\S+::\S+) (?:FAILED|ERROR)\b"),                             # pytest -v
            _re.compile(r"^(?:FAIL|ERROR): (\S+ \([\w.]+\))"),                           # unittest
            _re.compile(r"^not ok \d+ - (.+?)\s*(?:#.*)?$"),                             # node --test / TAP
            _re.compile(r"^\s*[✕×] (.+?)(?: \(\d+ ?ms\))?$")]                           # jest


def _is_test_cmd(argv):
    return any(argv[:len(p)] == p for p in TEST_CMDS) or (len(argv) >= 2 and argv[0] in ("python", "python3", "py")
                                                         and argv[1] not in ("-m",))


def _failed_tests(text):
    out = set()
    for line in text.splitlines():
        line = line.rstrip()
        for rx in _FAIL_RX:
            m = rx.match(line)
            if m:
                out.add(m.group(1).strip()[:300])
                break
    return out


def _baseline(real, argv, text, code, mode):
    """Compare this run's failures with the saved baseline. Returns (note lines, new failures, quiet) - quiet = only
    known failures, so the long output can be skipped. mode: '' (auto), 'save' (reset to this run), 'off'."""
    if mode == "off" or not _is_test_cmd(argv):
        return [], None, False
    fails = _failed_tests(text)
    if code and not fails:
        return ["(Baseline: couldn't read test names from this output - nothing compared.)"], None, False
    try:
        base = json.load(open(TEST_BASELINE_FILE, encoding="utf-8"))
    except (OSError, ValueError):
        base = {}
    key = os.path.normcase(os.path.abspath(real)) + " | " + " ".join(argv)
    day = time.strftime("%Y-%m-%d")
    entry = base.get(key)

    def save(f, since):
        base[key] = {"fails": sorted(f), "since": since, "last_run": day}
        try:
            with open(TEST_BASELINE_FILE, "w", encoding="utf-8") as fh:
                json.dump(base, fh, indent=1)
        except OSError:
            pass
    if mode == "save" or entry is None:
        save(fails, day)
        why = "Baseline saved" if mode == "save" else "First run of this command here: baseline saved"
        return [f"{why}: {len(fails)} failing test(s) now count as known" + (" - " + ", ".join(sorted(fails)[:15]) if fails else "")
                + ". Later runs report only NEW failures (local_run(..., baseline='save') resets it, 'off' shows all)."], \
            set(fails), False
    known = set(entry.get("fails") or [])
    new, fixed, still = fails - known, known - fails, fails & known
    save(known - fixed, entry.get("since") or day)
    note = [f"Baseline (known failures since {entry.get('since')}): {len(still)} known still failing (ignore), "
            f"{len(new)} NEW, {len(fixed)} fixed (dropped from the baseline)."]
    if new:
        note.append("NEW failures: " + "; ".join(sorted(new)[:25]))
    if fixed:
        note.append("Fixed: " + "; ".join(sorted(fixed)[:15]))
    return note, new, not new


def _allowed(argv):
    if any(argv[:len(p)] == p for p in _SAFE_CMDS):
        return True
    # python <test script> e.g. python local_tests/run_tests.py
    return len(argv) >= 2 and argv[0] in ("python", "python3", "py") and _re.search(r"(^|[/\\])(test|tests|local_tests)[/\\]|(^|[/\\])test_\w+\.py$|_tests?\.py$|run_tests\.py$", argv[1]) is not None


@tool()
@guard
def local_run(command: str, repo: str, timeout_s: int = 600, job_id: str = "", baseline: str = "") -> str:
    """Run a safe check on the laptop (pytest, python -m pytest/unittest/py_compile, python <test
    script>, npm test/lint, node --test, git status, serverless print) and get only the result and
    failures. No shell operators. Test runs are compared with a saved baseline of known failures per
    repo + command and only NEW failures are reported (first run saves it). baseline='save' resets it
    to this run (after you fix or accept failures), baseline='off' shows everything."""
    if job_id:
        j = _wait_job(job_id, seconds=50)
        if j.get("status") == "running":
            return f"Still summarising - call local_run(command=..., repo=..., job_id=\"{job_id}\") again shortly."
        return finish(["Summary of the output (local model):", j.get("answer") or j.get("error") or ""])
    if _BAD_CHARS.search(command):
        return "Not allowed: no shell operators (; & | < > ` $)."
    try:
        argv = _shlex.split(command, posix=(os.name != "nt"))
        real = _resolve(repo)
    except ValueError as ex:
        return str(ex)
    if not argv or not _allowed(argv):
        return "Not an allowed command. Allowed: " + "; ".join(" ".join(p) for p in _SAFE_CMDS) + "; python <test script>."
    t0 = time.time()
    try:
        r = subprocess.run(argv, cwd=real if os.path.isdir(real) else os.path.dirname(real), capture_output=True,
                           timeout=max(10, min(timeout_s, 1800)), stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        return f"'{argv[0]}' isn't installed / on PATH on this machine."
    except subprocess.TimeoutExpired:
        return f"Timed out after {timeout_s}s."
    text = (r.stdout + b"\n" + r.stderr).decode("utf-8", errors="replace").strip()
    head = f"`{command}` in {real}: exit code {r.returncode} ({time.time() - t0:.0f}s, {len(text.splitlines())} lines of output)"
    note, new, quiet = _baseline(real, argv, text, r.returncode, (baseline or "").strip().lower())
    if quiet:                       # only known failures: no need to read the output
        tail = [l for l in text.splitlines() if _re.search(r"\d+ (passed|failed)|Ran \d+ tests?|^# (pass|fail) \d+|^Tests?:", l)][-2:]
        return finish([head, *note, "No new failures.", *tail])
    if len(text) <= 3000:
        return finish([head, *note, "```", text, "```"])
    keylines = [l for l in text.splitlines() if _re.search(r"FAILED|ERROR|Error|Traceback|assert|passed|failed", l)][-25:]
    if new:                         # keep the key lines about new failures (and the totals), drop known ones
        keylines = [l for l in text.splitlines() if any(n in l for n in new) or _re.search(r"\d+ (passed|failed)", l)][-25:] or keylines
    try:
        jid, ans, err = _tower_job("run", text[-60000:], f"Command: {command} (exit code {r.returncode})")
    except FeedDown:
        jid, ans, err = None, None, "tower unreachable"
    out = [head, *note]
    if ans:
        out += ["Summary (local model):", ans]
    elif jid:
        out.append(f"(Summary still being written: local_run(command=..., repo=..., job_id=\"{jid}\").)")
    out += ["Key lines:", "```", *[l[:300] for l in keylines], "```"]
    return finish(out)


# --------------------------------------------------------------------------- drafts by the tower
@tool()
@guard
def draft_commit_message(repo: str) -> str:
    """The tower's local model writes a commit message for the staged changes (or, if nothing is
    staged, all uncommitted changes). Only drafts text - never commits."""
    try:
        real = _resolve(repo)
    except ValueError as ex:
        return str(ex)
    def git(*a):
        return subprocess.run(["git", *a], cwd=real, capture_output=True, timeout=60).stdout.decode("utf-8", "replace")
    diff = git("diff", "--cached", "--stat", "--patch")
    which = "staged"
    if not diff.strip():
        diff, which = git("diff", "HEAD", "--stat", "--patch"), "uncommitted"
    if not diff.strip():
        return "No changes to describe."
    jid, ans, err = _tower_job("commit", diff[:200000], seconds=60)
    if err:
        return f"The local model couldn't write it: {err}"
    if not ans:
        return f"The tower is still writing it - try again in a moment."
    return finish([f"Draft commit message for the {which} changes (local model - review it):", "```", ans.strip(), "```"])


@tool()
@guard
def local_draft_change(path: str, start_line: int, end_line: int, instruction: str, apply: bool = False,
                       job_id: str = "") -> str:
    """The LOCAL model writes a small edit (<=150 lines) for path lines start_line-end_line from
    `instruction` and returns a diff; the same call with apply=True writes it (syntax-checked).
    Review first; write complex logic yourself."""
    try:
        real = _resolve(path)
    except ValueError as ex:
        return str(ex)
    if not os.path.isfile(real) or DENY.search(os.path.basename(real)):
        return "Not a file I can edit."
    raw = open(real, "rb").read()
    crlf = b"\r\n" in raw
    text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
    lines = text.split("\n")
    s, e = max(1, int(start_line)), min(len(lines), int(end_line))
    if e < s or e - s > 150:
        return "Give a range of 1-150 lines (start_line <= end_line)."
    lo, hi = max(1, s - 40), min(len(lines), e + 40)
    excerpt = "\n".join((">>> " if s <= i <= e else "    ") + f"{i:>5}| {lines[i - 1]}" for i in range(lo, hi + 1))
    prompt = (f"File: {os.path.basename(real)}\nInstruction for lines {s}-{e} (marked >>>): {instruction}\n"
              f"Return the new text for lines {s}-{e} only.\n\n{excerpt}")
    if job_id:
        j = _wait_job(job_id, seconds=60)
        jid, ans, err = (job_id, None, None) if j.get("status") == "running" else (None, j.get("answer"), j.get("error"))
    else:
        jid, ans, err = _tower_job("edit", prompt, seconds=90)
    if err:
        return f"The local model couldn't draft it ({err}) - make this change yourself."
    if ans is None:
        return (f"The tower is still writing it - call local_draft_change(... same arguments ..., job_id=\"{jid}\") again shortly.")
    new = _re.sub(r"^\s*```[\w-]*\n", "", ans.rstrip())
    new = _re.sub(r"\n```\s*$", "", new).strip("\n")
    if new.strip().startswith("CANNOT:"):
        return "The local model declined: " + new.strip() + " - make this change yourself."
    new_lines = [l.rstrip() for l in new.split("\n")]
    # models sometimes drop the block's indentation: shift it back to where the original lines were
    ind = lambda l: len(l) - len(l.lstrip(" \t"))
    orig = [l for l in lines[s - 1:e] if l.strip()]
    newnb = [l for l in new_lines if l.strip()]
    if orig and newnb:
        want, got = ind(orig[0]), min(ind(l) for l in newnb)
        if got < want:
            pad = orig[0][:want - got] if orig[0][:want - got].strip() == "" else " " * (want - got)
            new_lines = [(pad + l) if l.strip() else l for l in new_lines]
    updated = lines[:s - 1] + new_lines + lines[e:]
    rel = os.path.basename(real)
    diff = list(_difflib.unified_diff(lines, updated, f"a/{rel}", f"b/{rel}", n=2, lineterm=""))
    if not diff:
        return "The local model returned the same code - nothing to change."
    src = "\n".join(updated)
    if real.endswith(".py"):
        try:
            compile(src, real, "exec")
        except SyntaxError as ex:
            return finish([f"Draft has a syntax error (line {ex.lineno}: {ex.msg}) - not applied. Diff:", "```diff", *diff, "```"])
    if apply:
        if open(real, "rb").read() != raw:
            return "The file changed while drafting - run it again."
        with open(real, "wb") as f:
            f.write((src.replace("\n", "\r\n") if crlf else src).encode("utf-8"))
        return finish([f"Applied to {real} (local-model draft - review and test):", "```diff", *diff, "```"])
    return finish([f"Draft change for {real} lines {s}-{e} (local model - review; same call with apply=True writes it):",
                   "```diff", *diff, "```"])


# --------------------------------------------------------------------------- symbol-level code access
import ast as _ast


def _py_symbols(text):
    """[(qualified name, kind, start, end, signature, doc first line)] for a Python file."""
    try:
        tree = _ast.parse(text)
    except SyntaxError:
        return []
    out = []

    def walk(nodes, prefix=""):
        for n in nodes:
            if isinstance(n, (_ast.FunctionDef, _ast.AsyncFunctionDef, _ast.ClassDef)):
                name = prefix + n.name
                start = min([n.lineno] + [d.lineno for d in getattr(n, "decorator_list", [])])
                end = getattr(n, "end_lineno", n.lineno)
                if isinstance(n, _ast.ClassDef):
                    sig = f"class {n.name}"
                    kind = "class"
                else:
                    try:
                        args = _ast.unparse(n.args)
                    except Exception:
                        args = "..."
                    ret = ""
                    if n.returns is not None:
                        try:
                            ret = " -> " + _ast.unparse(n.returns)
                        except Exception:
                            pass
                    sig = f"{'async ' if isinstance(n, _ast.AsyncFunctionDef) else ''}def {n.name}({args}){ret}"
                    kind = "method" if prefix else "function"
                doc = (_ast.get_docstring(n) or "").strip().splitlines()
                out.append((name, kind, start, end, sig, doc[0][:120] if doc else ""))
                if isinstance(n, _ast.ClassDef):
                    walk(n.body, name + ".")
    walk(tree.body)
    return out


_JS_DEF = _re.compile(r"^(\s*)(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function\s+(\w+)|class\s+(\w+)|"
                      r"(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s*)?(?:\([^)]*\)|\w+)\s*=>)")


def _other_symbols(text):
    """Rough outline for JS/TS/other files: definition lines; a block ends where the next one at the same
    indentation (or less) starts."""
    lines = text.split("\n")
    found = []
    for i, l in enumerate(lines):
        m = _JS_DEF.match(l)
        if m:
            name = next(g for g in m.groups()[1:] if g)
            found.append((name, len(m.group(1)), i + 1, l.strip()[:160]))
    out = []
    for k, (name, ind, start, sig) in enumerate(found):
        end = len(lines)
        for name2, ind2, start2, _ in found[k + 1:]:
            if ind2 <= ind:
                end = start2 - 1
                break
        out.append((name, "function", start, end, sig, ""))
    return out


def _symbols_of(path, text):
    return _py_symbols(text) if path.endswith(".py") else _other_symbols(text)


@tool()
@guard
def outline(path: str) -> str:
    """Signatures of every class / function / method in a file (or every code file in a folder), with
    line ranges and the first docstring line - without the bodies. Much cheaper than reading the
    file; then use get_symbol for the one you need."""
    try:
        real = _resolve(path)
    except ValueError as ex:
        return str(ex)
    files = [(real, os.path.basename(real))] if os.path.isfile(real) else _code_files(real, "*.py,*.js,*.ts,*.jsx,*.tsx")[:80]
    out = []
    for f, rel in files:
        try:
            text = open(f, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        syms = _symbols_of(f, text)
        out.append(f"\n{rel} ({text.count(chr(10)) + 1} lines)")
        for name, kind, s, e, sig, doc in syms:
            depth = name.count(".")
            out.append(f"{'  ' * (depth + 1)}{s}-{e}: {sig}" + (f"  # {doc}" if doc else ""))
        if not syms:
            out.append("  (no functions/classes found)")
    return finish(out or ["No code files found."])


@tool()
@guard
def get_symbol(name: str, repo: str = "", file: str = "", max_matches: int = 3) -> str:
    """Exact source of ONE function/class/method (e.g. "send_batch_upsert" or "Client.patch") with line
    numbers, instead of reading the file. repo/file narrow the search."""
    try:
        roots = [_resolve(file)] if file else ([_resolve(repo)] if repo else _top_roots())
    except ValueError as ex:
        return str(ex)
    want = name.strip()
    matches = []
    for r in roots:
        for f, rel in _code_files(r, "*.py,*.js,*.ts,*.jsx,*.tsx"):
            try:
                text = open(f, encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            if want.split(".")[-1] not in text:
                continue
            for qn, kind, s, e, sig, doc in _symbols_of(f, text):
                if qn == want or qn.split(".")[-1] == want or (("." in want) and qn.endswith(want)):
                    matches.append((f, rel, s, e, text))
    if not matches:
        return f"No function/class named {name!r} found" + (f" under {repo or file}" if (repo or file) else "") + \
            ". Try find_code for a text search."
    seen, uniq = set(), []
    for m in matches:                      # identical copies (shared helper per Lambda) count once
        body = "\n".join(m[4].split("\n")[m[2] - 1:m[3]])
        h = _hashlib.sha1(body.encode()).hexdigest()
        uniq.append((m, h in seen))
        seen.add(h)
    out = []
    if len(matches) > 1:
        out.append(f"{len(matches)} definitions of {name!r}:")
        for (f, rel, s, e, _), dup in uniq[:20]:
            out.append(f"  {f}:{s}-{e}" + ("  (identical copy)" if dup else ""))
    shown = 0
    for (f, rel, s, e, text), dup in uniq:
        if dup or shown >= max(1, min(max_matches, 5)):
            continue
        lines = text.split("\n")
        if e - s > 400:
            e = s + 400
        out += [f"\n{f}:{s}-{e}", "```", *[f"{i:>5}| {lines[i - 1]}" for i in range(s, e + 1)], "```"]
        shown += 1
    return finish(out)


# --------------------------------------------------------------------------- where a print() came from
def _message_fragments(message):
    """The fixed parts of a log line (what the code literally wrote), longest first."""
    first = message.strip().splitlines()[0] if message.strip() else ""
    parts = _re.split(r"\{.*?\}|'[^']*'|\"[^\"]*\"|\b\d[\d.,:-]*\b|\b[0-9a-f]{8,}\b", first)
    frags = []
    for p in parts:
        p = p.strip(" ,;|")
        for seg in _re.split(r"\s*[,;|]\s*", p):
            seg = seg.strip()
            if len(_re.sub(r"[^A-Za-z]", "", seg)) >= 4:
                frags.append(seg)
    return sorted(set(frags), key=len, reverse=True)[:8]


def find_print_site(message, folder, limit=3):
    """Lines in `folder` whose string literals contain the fixed parts of `message` (for errors that
    come from print/log statements rather than a stack trace)."""
    frags = _message_fragments(message)
    if not frags or not folder or not os.path.isdir(folder):
        return []
    hits = []
    for f, rel in _code_files(folder, "*.py,*.js,*.ts"):
        try:
            lines = open(f, encoding="utf-8", errors="replace").read().split("\n")
        except OSError:
            continue
        for i, l in enumerate(lines):
            if "print" not in l and "log" not in l and '"' not in l and "'" not in l:
                continue
            window = " ".join(lines[i:i + 3])
            n = sum(1 for fr in frags if fr in window)
            if n:
                hits.append((n, f, i + 1, lines))
    hits.sort(key=lambda h: -h[0])
    out, used = [], set()
    for n, f, ln, lines in hits:
        if (f, ln // 5) in used or n < max(1, min(2, len(frags))):
            continue
        used.add((f, ln // 5))
        s, e = max(1, ln - 4), min(len(lines), ln + 6)
        out.append({"path": f, "line": ln, "score": n,
                    "snippet": "\n".join(f"{i:>5}| {lines[i - 1]}" for i in range(s, e + 1))})
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------- new client repo
NEW_REPO_ROOT = os.environ.get("NEW_REPO_ROOT") or ((REPOS or "").split(";")[0].strip()) \
    or os.path.join(os.path.expanduser("~"), "Documents", "Openflow Repos")
NEW_REPO_SCRIPT = os.environ.get("NEW_REPO_SCRIPT") or os.path.join(NEW_REPO_ROOT, "new-repo.ps1")
NEW_REPO_TIMEOUT_S = 180


@tool()
@guard
def new_repo(name: str) -> str:
    """Create a new private client repo on GitHub from the general_assets template and clone it into the
    Openflow Repos folder on the laptop (runs new-repo.ps1 with the laptop's gh login). name: e.g. acme_corp."""
    name = (name or "").strip().lower().replace(" ", "_")
    if not _re.fullmatch(r"[a-z0-9_\-]{2,80}", name):
        return "Invalid name: use lowercase letters, numbers, _ or -."
    if not os.path.isfile(NEW_REPO_SCRIPT):
        return f"Script not found: {NEW_REPO_SCRIPT} (set NEW_REPO_SCRIPT)."
    argv = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", NEW_REPO_SCRIPT, "-Name", name]
    try:
        r = subprocess.run(argv, cwd=NEW_REPO_ROOT, capture_output=True, timeout=NEW_REPO_TIMEOUT_S,
                           stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        return "PowerShell not found on this machine."
    except subprocess.TimeoutExpired:
        return f"Timed out after {NEW_REPO_TIMEOUT_S}s - check GitHub and the folder before retrying."
    text = (r.stdout + b"\n" + r.stderr).decode("utf-8", errors="replace").strip()
    status = "OK" if r.returncode == 0 else f"FAILED (exit {r.returncode})"
    extra = ""
    if r.returncode == 0 and os.path.isdir(os.path.join(NEW_REPO_ROOT, name)):
        extra = "\n" + _scaffold(os.path.join(NEW_REPO_ROOT, name), name)
    return f"new_repo {name}: {status}\n{text[-3000:]}{extra}"


SCAFFOLD_DIR = os.path.join(os.path.dirname(HERE), "scaffold")   # scaffold v2 files (dashboard repo)


def _scaffold(repo_dir, client):
    """Copy scaffold v2 into a repo: only files that don't exist yet (never overwrites), .gitignore lines appended
    when missing. Nothing is committed."""
    if not os.path.isdir(SCAFFOLD_DIR):
        return f"(scaffold folder not found: {SCAFFOLD_DIR})"
    added, skipped = [], []
    for base, dirs, files in os.walk(SCAFFOLD_DIR):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for f in files:
            src = os.path.join(base, f)
            rel = os.path.relpath(src, SCAFFOLD_DIR)
            if rel == "gitignore.add":
                continue
            dst = os.path.join(repo_dir, rel)
            if os.path.exists(dst):
                skipped.append(rel)
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            t = open(src, encoding="utf-8").read().replace("{client}", client)
            with open(dst, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(t)
            added.append(rel.replace("\\", "/"))
    gi_add = os.path.join(SCAFFOLD_DIR, "gitignore.add")
    if os.path.exists(gi_add):
        gi = os.path.join(repo_dir, ".gitignore")
        have = open(gi, encoding="utf-8", errors="ignore").read() if os.path.exists(gi) else ""
        lines = [l for l in open(gi_add, encoding="utf-8").read().splitlines()
                 if l.strip() and not l.startswith("#") and l.strip() not in have.splitlines()]
        if lines:
            with open(gi, "a", encoding="utf-8") as fh:
                fh.write(("" if have.endswith("\n") or not have else "\n") + "# added by scaffold v2\n" + "\n".join(lines) + "\n")
            added.append(".gitignore (+" + ", ".join(lines) + ")")
    return ("Scaffold v2 added (not committed - review, then commit): " + (", ".join(added) or "nothing new")
            + (f". Already there, left alone: {', '.join(skipped)}" if skipped else ""))


@tool()
@guard
def scaffold_add(repo: str) -> str:
    """Add scaffold v2 to an existing client repo: CLAUDE.md, tools/one_off_template.py (dry run / backup / apply /
    verify), tools/report_template.py + tools/reports.json, tests/ starter, .gitignore lines. Never overwrites a
    file; nothing is committed."""
    try:
        real = _resolve(repo)
    except ValueError as ex:
        return str(ex)
    if not os.path.isdir(os.path.join(real, ".git")):
        return f"{real} is not a repo folder."
    return _scaffold(real, os.path.basename(real.rstrip("\\/")))


# --------------------------------------------------------------------------- core tool set + the rest on demand
_MORE_TOOLS_LIST = ""     # the catalogue is fixed for the life of the connector process
@mcp.tool()
@guard
def more_tools(name: str = "", args: str = "{}") -> str:
    """Every other aws-error-feed tool (infrastructure, schedules, deploys, partner APIs, notes, mutes,
    reports, runs, history, system_health, project_priority, switch_model...). Call with no name for the
    list (once per chat - it doesn't change), then more_tools(name, args=JSON); args="help" = full description."""
    import inspect
    global _MORE_TOOLS_LIST
    if not name and _MORE_TOOLS_LIST:
        return _MORE_TOOLS_LIST
    if not name:
        rows = []
        for n, f in sorted(REGISTRY.items()):
            if n in EXPOSED:
                continue
            sig = ",".join(p for p in inspect.signature(f).parameters)
            d = " ".join((f.__doc__ or "").split())
            d = d[:MORE_TOOLS_DESC_CHARS].rsplit(" ", 1)[0] + "…" if len(d) > MORE_TOOLS_DESC_CHARS else d
            rows.append(f"{n}({sig}): {d}")
        _MORE_TOOLS_LIST = ("more_tools(name=\"<tool>\", args='{\"param\": value}'); args=\"help\" = full description.\n"
                            + "\n".join(rows))
        return _MORE_TOOLS_LIST
    f = REGISTRY.get(name)
    if not f:
        return f"Unknown tool {name!r}. Call more_tools() for the list."
    if (args or "").strip().lower() == "help":
        return f"{name}{inspect.signature(f)}\n{inspect.cleandoc(f.__doc__ or '')}"
    try:
        kw = json.loads(args or "{}")
    except ValueError as ex:
        return f"args must be JSON: {ex}"
    try:
        return getattr(f, "__wrapped__", f)(**kw)
    except TypeError as ex:
        return f"Wrong arguments for {name}: {ex}. Signature: {name}{inspect.signature(f)}"


# ============================================================================ tasks (tasks.db on the tower)
def _task_line(it, today):
    over = it["status"] != "done" and it.get("due") and it["due"] < today
    head = (f"#{it['id']} [{it['status']}{'|' + it['priority'] if it['priority'] != 'normal' else ''}"
            f"{'|due ' + it['due'] if it.get('due') else ''}{' OVERDUE' if over else ''}] "
            f"{(it.get('client') or '-')} · {it['title']}" + (f" — from {it['requester']}" if it.get("requester") else ""))
    if it["status"] == "done":
        return [head]
    rows = [head]
    if it.get("pr_url"):
        rows.append("   READY - PR: " + it["pr_url"])
    elif it.get("draft"):
        rows.append("   READY - draft: " + cap(it["draft"].replace("\n", " "), 220))
    if it.get("request") and it["request"] != it["title"]:
        rows.append("   request: " + cap(it["request"].replace("\n", " "), 220))
    if it.get("reason"):
        rows.append("   why: " + cap(it["reason"].replace("\n", " "), 180))
    if it.get("links"):
        rows.append("   links: " + " ".join(it["links"][:3]) + (f" +{len(it['links']) - 3}" if len(it["links"]) > 3 else ""))
    if it.get("external_id"):
        rows.append(f"   ref: {it['external_id']}")
    return rows


@tool()
@guard
def tasks_list(status: str = "", client: str = "", search: str = "", done_days: float = 7,
               detail: str = "brief", limit: int = 0, fresh: bool = False) -> str:
    """The user's task list kept in the dashboard (tasks.db, local only). Default: everything not done
    + items done in the last done_days. status: open | in_progress | waiting | done | proposed (from the daily
    mail/meeting intake, waiting for accept) | dismissed | all (comma list ok) | ready (only tasks that carry a
    PR or a draft = what actually waits on the user).
    detail="brief" (default): one line per task (id, status, priority, due, client, title), done items only
    counted unless status asks for them; proposed items only counted unless status/client/search asks for them.
    detail="full": + request, reason, links, ref for the first `limit` tasks (default 25; narrow with client/search).
    Call this before tasks_add (e.g. when turning recent emails into tasks) to see what is already tracked.
    Same call again within 30 min with nothing changed -> "unchanged" one-liner (fresh=True for the full list)."""
    out = _tasks_list(status, client, search, done_days, detail, limit)
    key = (status, client, search, done_days, detail, limit)
    h = hash(out.split("\n", 1)[-1])                # ignore the header (counts are in the body too)
    prev = _TASKS_SEEN.get(key)
    now = time.time()
    if not fresh and prev and prev[0] == h and now - prev[1] < TASKS_REPEAT_MIN * 60:
        return (f"Unchanged since {time.strftime('%H:%M', time.localtime(prev[1]))} ({out.splitlines()[0]}). "
                "Use the list you already have; fresh=True to print it again.")
    _TASKS_SEEN[key] = (h, now)
    return out


_TASKS_SEEN = {}      # (args) -> (hash of the answer, when it was last printed in full)


def _tasks_list(status, client, search, done_days, detail, limit):
    if status == "ready":
        r = api("/api/tasks/ready", client=client)
        if r.get("error"):
            return r["error"]
        today = time.strftime("%Y-%m-%d")
        out = [f"{len(r['items'])} ready for you (carry a PR or a draft)"]
        for it in r["items"]:
            out += _task_line(it, today)
        return finish(out)
    r = api("/api/tasks", status=status, client=client, q=search, done_days=done_days)
    if r.get("error"):
        return r["error"]
    today = time.strftime("%Y-%m-%d")
    items = r["items"]
    out = [f"{len([i for i in items if i['status'] != 'done'])} not done, {len([i for i in items if i['status'] == 'done'])} done "
           f"(shown) — dashboard: {link(tab='tasks')}"]
    if detail == "full":
        n_full = limit or TASKS_FULL_MAX
        items = sorted(items, key=lambda i: i["status"] == "done")       # not-done first
        for it in items[:n_full]:
            out += _task_line(it, today)
        if len(items) > n_full:
            out.append(f"({len(items) - n_full} more not shown - limit={len(items)}, or narrow with status=/client=/search=.)")
        return finish(out if items else out + ["No tasks match."])
    show_done = "done" in status or "all" in status
    show_prop = TASKS_LIST_PROPOSED or bool(status or client or search)
    done = [i for i in items if i["status"] == "done"]
    prop = [i for i in items if i["status"] == "proposed"]
    for it in items:
        if (it["status"] != "done" or show_done) and (it["status"] != "proposed" or show_prop):
            line = _task_line(dict(it, title=short(it["title"], TASKS_TITLE_CHARS)), today)[0]
            out.append(line)
    if prop and not show_prop:
        out.append(f"({len(prop)} proposed from the intake, waiting for accept - status=\"proposed\" lists them.)")
    if done and not show_done:
        out.append(f"({len(done)} done in the last {done_days:g} days - status=\"done\" lists them.)")
    out.append("Request / reason / links per task: detail=\"full\" (add search= or client= to narrow).")
    return finish(out if items else out + ["No tasks match."])


@tool()
@guard
def tasks_add(items: list[dict]) -> str:
    """Add tasks to the user's task list in the dashboard (tasks.db on the tower; local only, never synced).
    Each item: title (short, imperative), request (what the person is asking for), reason (why they need it),
    links (list of URLs from the source, if any), client, requester (person's name), source ("email" |
    "meeting" | "error" | "manual"), external_id (e.g. the Gmail thread id: prevents duplicates),
    priority (high|normal|low), due (YYYY-MM-DD), notes.
    From emails store ONLY the request, the reason and links - never the email body or other content.
    An item matching an existing one (same external_id, or same open title + client) updates it instead of
    adding a duplicate; its status / priority / due are kept. Call tasks_list first."""
    r = api_post("/api/tasks/add", {"items": items})
    if r.get("error"):
        return r["error"]
    out = []
    if r["added"]:
        out.append("Added " + ", ".join(f"#{i}" for i in r["added"]))
    if r["updated"]:
        out.append("Updated (already tracked) " + ", ".join(f"#{i}" for i in r["updated"]))
    if r["unchanged"]:
        out.append("Already tracked, nothing new: " + ", ".join(f"#{i}" for i in r["unchanged"]))
    out += [f"Error: {e}" for e in r["errors"]]
    return "\n".join(out or ["Nothing to add."]) + f"\nDashboard: {link(tab='tasks')}"


@tool()
@guard
def tasks_update(id: int, status: str = "", priority: str = "", due: str = "", title: str = "",
                 request: str = "", reason: str = "", client: str = "", notes: str = "",
                 links: list[str] | None = None, pr_url: str = "", draft: str = "") -> str:
    """Change one task: status (open | in_progress | waiting | done), priority (high|normal|low),
    due (YYYY-MM-DD, or "none" to clear), title, request, reason, client, notes (replaces the notes),
    links (replaces the list), pr_url (the fix's pull request) or draft (finished text / exact command).
    A task with pr_url or draft counts as READY for the user; put "Fixes: TASK-<id>" in the PR so merging
    it closes the task. Only the fields you pass change."""
    f = {k: v for k, v in dict(status=status, priority=priority, due=due, title=title, request=request,
                              reason=reason, client=client, notes=notes, pr_url=pr_url, draft=draft).items() if v}
    if f.get("due", "").lower() == "none":
        f["due"] = ""
    if links is not None:
        f["links"] = links
    if not f:
        return "Nothing to change - pass at least one field."
    r = api_post("/api/tasks/update", {"id": id, **f})
    if r.get("error"):
        return r["error"]
    return "\n".join(_task_line(r, time.strftime("%Y-%m-%d")))


# ============================================================================ personal tasks (personal.db on the tower)
PERSONAL_STEP_CHARS = 160        # personal_list brief: characters of "next steps" shown per task


def _personal_line(it, today, steps=PERSONAL_STEP_CHARS):
    over = it["status"] != "done" and it.get("due") and it["due"] < today
    head = (f"#{it['id']} [{it['status']}{'|' + it['priority'] if it['priority'] != 'normal' else ''}"
            f"{'|due ' + it['due'] if it.get('due') else ''}{' OVERDUE' if over else ''}] {it['title']}"
            f" (research: {it.get('research_status')})")
    ns = (it.get("next_steps") or "").replace("\n", " ")
    return head + (f"\n   next: {ns[:steps]}{'…' if len(ns) > steps else ''}" if ns and steps and it["status"] != "done" else "")


@tool()
@guard
def personal_add(title: str, details: str = "", due: str = "", priority: str = "", category: str = "",
                 research: bool = True) -> str:
    """Add a task to the user's PERSONAL task list (separate from work tasks; personal.db on the tower).
    title: short, imperative. details: what they need / constraints / budget / location. due: YYYY-MM-DD.
    priority: high|normal|low. The tower's Ollama model researches it in the background (web search) and
    writes "next steps" - do NOT research it yourself. research=False for plain reminders."""
    it = {k: v for k, v in dict(title=title, details=details, due=due, priority=priority, category=category).items() if v}
    it["research"] = bool(research)
    r = api_post("/api/personal/add", {"items": [it]})
    if r.get("error"):
        return r["error"]
    if r["errors"]:
        return "Error: " + "; ".join(r["errors"])
    if r["added"]:
        return (f"Added personal task #{r['added'][0]}" + (" - the tower is researching it; next steps will appear in "
                f"the Personal tab" if research else "") + f". {link(tab='personal')}")
    return f"Already on the list as #{r['updated'][0]} (details updated, research queued). {link(tab='personal')}"


@tool()
@guard
def personal_list(status: str = "", search: str = "", id: int = 0) -> str:
    """The user's PERSONAL task list with the tower's researched "next steps". Default: not done + done in
    the last 7 days, one line each + the start of the next steps. status: open|in_progress|waiting|done|all.
    id=N: that task in full (next steps, findings, sources)."""
    today = time.strftime("%Y-%m-%d")
    if id:
        it = api("/api/personal/get", id=id)
        if it.get("error"):
            return f"No personal task #{id}."
        out = [_personal_line(it, today, 0)]
        for k, lab in (("details", "Details"), ("notes", "Notes"), ("next_steps", "Next steps"), ("findings", "Findings")):
            if it.get(k):
                out.append(f"{lab}:\n{it[k]}")
        if it.get("sources"):
            out.append("Sources:\n" + "\n".join(f"[{i}] {x['title']} - {x['url']}" for i, x in enumerate(it["sources"], 1)))
        if it.get("research_error"):
            out.append("Research error: " + it["research_error"])
        return "\n".join(out)
    r = api("/api/personal", status=status, q=search)
    if r.get("error"):
        return r["error"]
    items, c = r["items"], r.get("counts") or {}
    out = [f"{c.get('open', 0)} personal tasks not done ({c.get('researching', 0)} being researched) - {link(tab='personal')}"]
    out += [_personal_line(i, today) for i in items] or ["No personal tasks match."]
    out.append("Full next steps / findings / sources: personal_list(id=N). Changes: more_tools personal_update.")
    return "\n".join(out)


@tool()
@guard
def personal_update(id: int, status: str = "", priority: str = "", due: str = "", title: str = "",
                    details: str = "", notes: str = "", category: str = "", research_again: bool = False) -> str:
    """Change one personal task: status (open|in_progress|waiting|done), priority, due (YYYY-MM-DD or "none"),
    title, details, notes, category. Changing title/details or research_again=True re-runs the tower's research."""
    f = {k: v for k, v in dict(status=status, priority=priority, due=due, title=title, details=details,
                              notes=notes, category=category).items() if v}
    if f.get("due", "").lower() == "none":
        f["due"] = ""
    if research_again:
        f["research"] = True
    if not f:
        return "Nothing to change - pass at least one field."
    r = api_post("/api/personal/update", {"id": id, **f})
    if r.get("error"):
        return r["error"]
    return _personal_line(r, time.strftime("%Y-%m-%d"))


@tool()
@guard
def usage_savings(days: int = 7) -> str:
    """How much reading the local model (on the user's tower) did instead of Claude, per day:
    tokens it read, tokens it passed on, and everything this connector returned to Claude.
    Use when the user asks whether the local model is saving Claude usage."""
    r = api("/api/ai/savings", days=days)
    k = lambda n: f"{n / 1000:.1f}k" if n >= 1000 else str(n)
    tot = r["total"]
    out = [f"Savings, last {days} day(s) (tokens estimated as characters / {r['chars_per_token']}):",
           f"TOTAL: local model read ~{k(tot['local_read'])} tokens of logs/code ({tot['summaries']} summaries/reads, "
           f"{tot['triaged']} triaged patterns) and passed on ~{k(tot['local_wrote'])}; Claude received "
           f"~{k(tot['claude_received'])} from {tot['claude_calls']} tool calls -> ~{tot['saved_pct']}% of the "
           f"log reading happened locally (~{k(tot['avoided'])} tokens avoided)."]
    for d in r["days"]:
        tools = ", ".join(f"{t} ~{k(v)}" for t, v in d["tools"].items())
        out.append(f"- {d['day']}: local read ~{k(d['local_read'])}, Claude received ~{k(d['claude_received'])} "
                   f"({d['claude_calls']} calls), ~{d['saved_pct']}% saved" + (f". Biggest: {tools}" if tools else ""))
    out.append("Background triage counts as avoided only if Claude would otherwise have read those lines; "
               "summaries are a direct saving. Claude's own reasoning and code work aren't included.")
    return finish(out)


@tool()
@guard
def project_priority(profile: str = "", priority: str = "") -> str:
    """List or set project priority. priority: high (starred: first everywhere, triaged first),
    normal, or on_demand (not loaded/polled until someone opens it, then loaded for a couple of hours).
    No arguments = list all."""
    if profile and priority:
        r = api("/api/prefs/set", profile=profile, priority=priority)
        if r.get("error"):
            return r["error"]
    r = api("/api/prefs")
    out = [("Updated. " if profile and priority else "") + f"Project priority (on-demand stays loaded "
           f"{r['wake_hours']:g}h after it's opened):"]
    for x in r["profiles"]:
        st = ""
        if x["priority"] == "on_demand":
            st = " - asleep" if x["asleep"] else f" - loaded, {x['awake_minutes_left']} min left"
        out.append(f"- {_star(x['profile'], {x['profile']: x})}: {x['priority']}{st}")
    return finish(out)


@tool()
@guard
def switch_model(name: str = "", num_ctx: int = 0, download: bool = False) -> str:
    """The tower's local model: no arguments = list installed models and the one in use; name = switch to
    it (no restart; optional num_ctx e.g. 8192/16384); download=True = download that model first
    (runs in the background, check again with no arguments)."""
    if name and download:
        r = api("/api/ai/pull", name=name)
        return r.get("error") or r.get("message")
    if name:
        r = api("/api/ai/model", name=name, num_ctx=num_ctx or None)
        return r.get("error") or r.get("message")
    m = api("/api/ai/models")
    out = [f"In use: {m['current']} (context {m['num_ctx']}, set in {m['source']})" + (f" - {m['error']}" if m.get("error") else ""),
           "Installed: " + ", ".join(f"{x['name']} ({x['size_gb']} GB)" for x in m["installed"])]
    for n, p in (m.get("pulls") or {}).items():
        out.append(f"Download {n}: " + (f"failed - {p['error']}" if p.get("error") else "done" if p.get("done") else f"{p['status']} {p['pct']}%"))
    out.append("Compare models with system_health (day-by-day table records which model each day used).")
    return finish(out)


@tool()
@guard
def dashboard_status() -> str:
    """"Dashboard status" in ~15 lines: deploy commit / time, model + cloud cost, connector tokens 7d, warnings,
    triage eval, deploy verdicts, waiting / repo-check / report one-liners. system_health (more_tools) = full detail."""
    try:
        with urllib.request.urlopen(f"{base()}/api/health/compact", timeout=40) as r:
            return finish([r.read().decode("utf-8")])
    except urllib.error.HTTPError as ex:
        return f"Compact status not on the tower yet (HTTP {ex.code}) - deploy, or use system_health via more_tools."


@tool()
@guard
def system_health() -> str:
    """Is the tower / local-model setup working? What to improve next, model speed (tokens/s, p95),
    queue waits, GPU fit, inputs cut by the context, triage quality (unclear / unbacked claims),
    cache hits, token savings per day with the settings active that day, Drain3 shadow grouping
    and the dashboard's own recent errors. Use when the user asks whether the setup/optimisations work."""
    try:
        with urllib.request.urlopen(f"{base()}/api/health/text", timeout=40) as r:
            return finish([r.read().decode("utf-8")])
    except urllib.error.HTTPError as ex:
        return f"The dashboard doesn't have the Health page yet (HTTP {ex.code}) - pull and restart it on the tower."


CLAUDE_PLAN_PUSH = os.environ.get("AWS_ERROR_FEED_PLAN_PUSH", "1") != "0"   # send this computer's Claude session-log
                                                                             # usage to the dashboard (Health -> Claude plan)

if __name__ == "__main__":
    if CLAUDE_PLAN_PUSH:
        try:
            sys.path.insert(0, HERE)
            import aws_claude_plan
            aws_claude_plan.start_pusher(HERE, api_post)
        except Exception:
            pass
    mcp.run()
