"""
"Not deployed yet" tracker: the tower checks every client repo under the repos root for work that hasn't reached
the deploy branch, and lists it per client on the Clients tab, in STATUS.md, the morning brief and the connector.

Per repo:
  - unpushed:   commits on a local branch that are on no remote branch (git rev-list <b> --not --remotes)
  - unmerged:   branches (local or on origin) with commits not on the deploy branch (origin/HEAD, else main/master);
                in repos where push to main = deploy, these are "pushed but not deployed". Only branches touched in
                the last BRANCH_DAYS.
  - uncommitted: changed / new files (git status), _context excluded
Read-only toward the repos: `git fetch` only updates remote refs (FETCH = False turns it off).
"""
import os
import re
import subprocess
import threading
import time

# ------------------------------------------------------------------ settings
EVERY_MINUTES = 30                       # re-scan all repos this often
FETCH = True                             # git fetch first (remote refs only), so "pushed" / "merged" are current
FETCH_EVERY_MINUTES = 60
FETCH_TIMEOUT_S = 60
GIT_TIMEOUT_S = 30
BRANCH_DAYS = 45                         # branches ahead of the deploy branch: only those with a commit this recent
DEPLOY_BRANCH = {}                       # repo folder -> deploy branch when it isn't origin/HEAD, e.g. {"stellaromics": "prod"}
SKIP_FOLDERS = {"dashboard", "claude outputs", "general_assets", "google_home_anylist", "hs_app_property_history"}
IGNORE_PATH_PREFIXES = ("_context/", "graphify-out/", ".idea/", "claude outputs/", ".serverless/", "node_modules/")
IGNORE_PATH_RX = (r"(^|/)(__pycache__/|\.pytest_cache/|~\$|claude outputs/|_context/|_reports/|_runs/)|\.pyc$|(^|/)\.env$"
                  r"|\.(xlsx|xls|csv|pdf|docx|zip|png|jpg)$")      # anywhere in the path; data files never count   # never count these either
CODE_EXT = (".py", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs", ".json", ".yml", ".yaml", ".sql", ".sh", ".ps1",
            ".toml", ".cfg", ".ini", ".txt", ".md")   # NEW (untracked) files count only with these; data files (xlsx, csv...) don't
MAX_FILES_SHOWN = 8
STALE_DAYS = 90                          # nothing pending changed for this long -> "stale": counted, not listed
REPO_ALIASES = {"usc": "us_compliance", "praxis": "Keap Praxis"}   # client name -> repo folder (as aws_context)


def _norm(s):
    return re.sub(r"[^a-z0-9]", "", re.sub(r"_\d+$", "", str(s).lower()))


def _age(ts):
    if not ts:
        return "?"
    d = (time.time() - ts) / 86400
    return f"{d * 24:.0f}h" if d < 1 else f"{d:.0f}d"


class Undeployed(threading.Thread):
    def __init__(self, root, log=print, event=lambda *a: None):
        super().__init__(daemon=True, name="undeployed")
        self.root, self.log, self.event = root, log, event
        self.rows, self.at, self.busy, self.last_error = [], 0.0, False, None
        self.fetched = {}                    # repo -> last fetch time
        self.lock = threading.Lock()

    # ---------------------------------------------------------------- git
    def _git(self, repo, *a, timeout=GIT_TIMEOUT_S, raw=False):
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
        r = subprocess.run(["git", "-c", "credential.interactive=never", "-C", repo, *a], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=timeout, env=env,
                           stdin=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode:
            raise RuntimeError((r.stderr or r.stdout or f"git {a[0]} failed").strip().splitlines()[-1][:200])
        return r.stdout if raw else r.stdout.strip()

    def _try(self, repo, *a, default=""):
        try:
            return self._git(repo, *a)
        except Exception:
            return default

    def repos(self):
        out = []
        try:
            names = sorted(os.listdir(self.root), key=str.lower)
        except OSError:
            return out
        for d in names:
            p = os.path.join(self.root, d)
            if d.startswith((".", "_")) or d.lower() in SKIP_FOLDERS or not os.path.isdir(os.path.join(p, ".git")):
                continue
            out.append((d, p))
        return out

    def deploy_ref(self, name, repo):
        if DEPLOY_BRANCH.get(name):
            return "origin/" + DEPLOY_BRANCH[name]
        h = self._try(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        if h:
            return h
        for b in ("origin/main", "origin/master", "main", "master"):
            if self._try(repo, "rev-parse", "--verify", "--quiet", b):
                return b
        return ""

    def scan_repo(self, name, repo):
        row = {"repo": name, "path": repo, "branch": "", "deploy_ref": "", "unpushed": [], "unmerged": [],
               "dirty": 0, "dirty_files": [], "dirty_oldest": None, "fetch_error": "", "error": ""}
        try:
            if FETCH and time.time() - self.fetched.get(name, 0) >= FETCH_EVERY_MINUTES * 60 and \
                    self._try(repo, "remote"):
                try:
                    self._git(repo, "fetch", "--quiet", "--prune", "origin", timeout=FETCH_TIMEOUT_S)
                    self.fetched[name] = time.time()
                except Exception as ex:
                    row["fetch_error"] = f"{type(ex).__name__}: {ex}"[:200]
                    self.fetched[name] = time.time()          # don't retry every scan
            row["branch"] = self._try(repo, "rev-parse", "--abbrev-ref", "HEAD")
            dref = row["deploy_ref"] = self.deploy_ref(name, repo)
            has_remote = bool(self._try(repo, "remote"))
            cutoff = time.time() - BRANCH_DAYS * 86400
            dshort = dref.split("/", 1)[-1] if dref else ""
            # local branches: unpushed commits + ahead of the deploy branch
            for line in self._try(repo, "for-each-ref", "--format=%(refname:short)|%(committerdate:unix)", "refs/heads").splitlines():
                b, _, ts = line.partition("|")
                ts = int(ts or 0)
                if has_remote:
                    times = [int(x) for x in self._try(repo, "log", "--format=%ct", b, "--not", "--remotes").split() if x.isdigit()]
                    if times:
                        row["unpushed"].append({"branch": b, "n": len(times), "oldest": min(times), "newest": max(times)})
                if dref and b != dshort and ts >= cutoff:
                    n = int(self._try(repo, "rev-list", "--count", f"{dref}..{b}", default="0") or 0)
                    if n:
                        row["unmerged"].append({"branch": b, "n": n, "last": ts, "where": "local"})
            # branches on origin not merged into the deploy branch (pushed from another machine too)
            if dref and has_remote:
                local = {u["branch"] for u in row["unmerged"]}
                for line in self._try(repo, "for-each-ref", "--format=%(refname:short)|%(committerdate:unix)",
                                      "refs/remotes/origin").splitlines():
                    b, _, ts = line.partition("|")
                    short = b.split("/", 1)[-1]
                    if short in ("HEAD", dshort) or b == "origin" or int(ts or 0) < cutoff:
                        continue
                    n = int(self._try(repo, "rev-list", "--count", f"{dref}..{b}", default="0") or 0)
                    if not n:
                        continue
                    hit = next((u for u in row["unmerged"] if u["branch"] == short), None)
                    if hit:
                        hit["where"] = "pushed"
                    elif short not in local:
                        row["unmerged"].append({"branch": short, "n": n, "last": int(ts or 0), "where": "pushed"})
            # uncommitted work
            files, new_files = [], []
            try:
                st = self._git(repo, "status", "--porcelain", "--untracked-files=all", raw=True)
            except Exception:
                st = ""
            for l in st.splitlines():
                if len(l) < 4:
                    continue
                f = l[3:].strip().strip('"').split(" -> ")[-1]
                fl = f.replace("\\", "/").lower()
                if fl.startswith(IGNORE_PATH_PREFIXES) or re.search(IGNORE_PATH_RX, fl):
                    continue
                if l[:2] == "??":
                    if fl.endswith(CODE_EXT):
                        new_files.append(f)
                else:
                    files.append(f)
            row["changed"], row["new"] = len(files), len(new_files)
            files = files + new_files
            row["dirty"], row["dirty_files"] = len(files), files[:MAX_FILES_SHOWN]
            mt = []
            for f in files[:200]:
                try:
                    mt.append(os.path.getmtime(os.path.join(repo, f)))
                except OSError:
                    pass
            row["dirty_oldest"] = min(mt) if mt else None
            row["newest"] = max([u["newest"] for u in row["unpushed"]] + [u["last"] for u in row["unmerged"]]
                                + ([max(mt)] if mt else []) or [0])
        except Exception as ex:
            row["error"] = f"{type(ex).__name__}: {ex}"[:200]
        row["pending"] = bool(row["unpushed"] or row["unmerged"] or row["dirty"])
        row["stale"] = row["pending"] and 0 < row.get("newest", 0) < time.time() - STALE_DAYS * 86400
        return row

    def scan(self):
        if self.busy:
            return self.rows
        self.busy = True
        try:
            rows = [self.scan_repo(n, p) for n, p in self.repos()]
            with self.lock:
                self.rows, self.at = rows, time.time()
            self.last_error = None
            return rows
        except Exception as ex:
            self.last_error = f"{type(ex).__name__}: {ex}"[:300]
            self.event("warning", "undeployed", "scan", self.last_error)
            return self.rows
        finally:
            self.busy = False

    def run(self):
        time.sleep(45)
        while True:
            self.scan()
            time.sleep(EVERY_MINUTES * 60)

    # ---------------------------------------------------------------- reading
    def for_client(self, client):
        """Rows for one client (client name, alias or repo folder; copies like jackie_london_2 included)."""
        c = REPO_ALIASES.get(client, client)
        n = _norm(c)
        with self.lock:
            return [r for r in self.rows if _norm(r["repo"]) == n]

    def line(self, r):
        bits = []
        for u in r["unpushed"]:
            bits.append(f"{u['n']} commit(s) on {u['branch']} not pushed (oldest {_age(u['oldest'])} ago)")
        for u in r["unmerged"]:
            bits.append(f"branch {u['branch']} {u['n']} commit(s) ahead of {r['deploy_ref'] or 'main'} "
                        f"({'pushed, not merged' if u['where'] == 'pushed' else 'local only'}, last {_age(u['last'])} ago)")
        if r["dirty"]:
            bits.append(f"{r.get('changed', 0)} changed + {r.get('new', 0)} new code file(s) uncommitted"
                        + (f", oldest change {_age(r['dirty_oldest'])} ago" if r["dirty_oldest"] else "")
                        + ": " + ", ".join(r["dirty_files"][:MAX_FILES_SHOWN]))
        if r["error"]:
            bits.append(f"(scan error: {r['error']})")
        return f"{r['repo']} [on {r['branch'] or '?'}]: " + ("; ".join(bits) if bits else "all pushed and merged")

    def text(self, client=""):
        rows = self.for_client(client) if client else [r for r in self.rows if (r["pending"] and not r.get("stale")) or r["error"]]
        if not self.at:
            return "Not-deployed tracker: first scan still running."
        stale = [r["repo"] for r in self.rows if r.get("stale")]
        head = (f"NOT DEPLOYED YET (repo scan {_age(self.at)} ago, deploy branch = origin/HEAD unless set"
                + (f"; {len(stale)} stale repo(s) not listed, untouched {STALE_DAYS}d+: {', '.join(stale)}" if stale and not client else "")
                + "):")
        if not rows:
            return head + (" no repo folder found for " + client if client else " nothing pending in any repo.")
        return "\n".join([head] + [f"- {self.line(r)}" for r in rows])

    def short(self):
        """One line for the morning brief."""
        p = [r for r in self.rows if r["pending"] and not r.get("stale")]
        if not p:
            return ""
        return "Not deployed yet: " + "; ".join(
            f"{r['repo']} (" + ", ".join(x for x in [
                f"{sum(u['n'] for u in r['unpushed'])} unpushed" if r["unpushed"] else "",
                f"{len(r['unmerged'])} branch(es) not merged" if r["unmerged"] else "",
                f"{r['dirty']} files uncommitted" if r["dirty"] else ""] if x) + ")" for r in p)

    def api(self, path, q):
        if path == "/api/repos/undeployed":
            if q.get("refresh") and not self.busy:
                threading.Thread(target=self.scan, daemon=True).start()
            with self.lock:
                rows = list(self.rows)
            if q.get("client"):
                rows = self.for_client(q["client"])
            elif not q.get("all"):
                rows = [r for r in rows if (r["pending"] and not r.get("stale")) or r["error"]]
            return {"stale": [r["repo"] for r in self.rows if r.get("stale")], "at": self.at, "busy": self.busy, "rows": rows, "error": self.last_error,
                    "text": self.text(q.get("client", "")) if q.get("as_text") else ""}
        return {"error": "unknown"}
