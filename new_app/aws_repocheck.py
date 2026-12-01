"""
Repo checks across every client repo (tower, read-only toward the repos):
  14 secret sweep   - existing files (tracked + not-ignored) checked with the secret guard's rules + hard-coded AWS
                      account ids; values are masked, never stored. Tracked = already on GitHub -> rotate.
  10 hygiene        - huge .git, missing / thin .gitignore, tracked junk (pycache, .serverless, data files), big tracked
                      files, duplicate copies of one client (which one is live).
   8 drift          - sandbox vs prod copies: folders X and X_prod / X-prod in a repo (auto) + DRIFT_PAIRS. Environment
                      words, ARNs and long numbers are ignored; the first run is the baseline, later runs flag only
                      differences that are new or changed (drift_accept re-baselines).
  13 Step Functions - from the infra scan: Task states without Retry / Catch, machines whose failures alert nobody.
Weekly (secrets + hygiene, SWEEP_WEEKDAY / SWEEP_HOUR), drift nightly (DRIFT_HOUR); on demand from the connector.
"""
import difflib
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time

# ------------------------------------------------------------------ settings
SWEEP_WEEKDAY, SWEEP_HOUR = 6, 4         # secrets + hygiene: Sunday 04:xx tower time (0 = Monday)
DRIFT_HOUR = 3                           # drift: nightly 03:xx
SKIP_FOLDERS = {"dashboard", "claude outputs", "general_assets", "google_home_anylist", "hs_app_property_history"}
WALK_SKIP_DIRS = {".git", "node_modules", "venv", ".venv", "env", "__pycache__", "_context", "_reports", "graphify-out",
                  ".serverless", ".idea", ".pytest_cache", "dist", "build", "Claude outputs"}
TEXT_EXT = (".py", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs", ".json", ".yml", ".yaml", ".sql", ".sh", ".ps1", ".toml",
            ".cfg", ".ini", ".txt", ".md", ".env", ".xml", ".html", ".csv", ".properties", ".tf", ".bat", ".cmd")
MAX_FILE_BYTES = 2_000_000
EXTRA_TEXT_RULES = {
    "AWS account id in an ARN": r"arn:aws[\w-]*:[\w-]+:[\w-]*:(\d{12}):",
    "AWS account id": r"(?i)account[_-]?id['\"]?\s*[=:]\s*['\"]?(\d{12})\b",
    "NetSuite token secret": r"(?i)(token|consumer)[_-]?secret['\"]?\s*[=:]\s*['\"][0-9a-f]{40,}['\"]",
    "Stripe key": r"\b(sk|rk)_live_[0-9A-Za-z]{16,}",
    "Bearer token": r"(?i)['\"]Bearer\s+[A-Za-z0-9._-]{30,}['\"]",
}
GIT_BIG_MB = 200
TRACKED_BIG_MB = 5
RECOMMENDED_IGNORES = {".env": r"(^|/)\.env\b", "__pycache__": r"__pycache__|\*\.py\[?c", ".serverless": r"\.serverless",
                       "node_modules": r"node_modules"}
TRACKED_JUNK = re.compile(r"(^|/)(__pycache__/|\.serverless/|node_modules/|\.DS_Store$)|\.pyc$", re.I)
DRIFT_PAIRS = [("jackie_london", "jackie_london_3/jackie_london")]   # extra (a, b) folders under the repos root
DRIFT_SUFFIXES = ("_prod", "-prod")
DRIFT_EXT = (".py", ".js", ".ts", ".json", ".yml", ".yaml", ".sql", ".txt", ".asl.json")
DRIFT_NORMALIZE = [(re.compile(r"arn:aws[\w-]*:[^\s'\"]+"), "ARN"),
                   (re.compile(r"(?i)sandbox|staging|production|prod|\bdev\b|_sb\b|-sb\b|\bsb\b|_test\b|-test\b"), "ENV"),
                   (re.compile(r"\d{6,}"), "N"), (re.compile(r"https?://[^\s'\"]+"), "URL")]
SFN_SNIPPET = ('"Retry": [{"ErrorEquals": ["States.ALL"], "IntervalSeconds": 5, "MaxAttempts": 3, "BackoffRate": 2}], '
               '"Catch": [{"ErrorEquals": ["States.ALL"], "ResultPath": "$.error", "Next": "NotifyFailure"}]  + a '
               'NotifyFailure Task (arn:aws:states:::sns:publish) followed by a Fail state')


LOW_RULES = ("AWS account id in an ARN", "AWS account id")   # worth cleaning up, not a credential to rotate


def _is_key(h):
    """A real credential in a tracked file (not an account id, not just a file name)."""
    return h["tracked"] and h["line"] and h["rule"] not in LOW_RULES


def _now_ms():
    return int(time.time() * 1000)


def _mask(v):
    v = str(v)
    return (v[:4] + "…" + f"({len(v)} chars)") if len(v) > 6 else "…"


def _norm_name(s):
    return re.sub(r"[^a-z0-9]", "", re.sub(r"_\d+$", "", s.lower()))


def _load_guard(here):
    """Rules from tools/secret_guard.py (same as the pre-commit hook)."""
    p = os.path.join(os.path.dirname(here), "tools")
    rules, names, allow = {}, [], []
    try:
        sys.path.insert(0, p)
        import secret_guard as g
        rules, names, allow = dict(g.BLOCK_TEXT), list(g.BLOCK_NAMES), list(g.ALLOW_NAMES)
    except Exception:
        pass
    finally:
        if sys.path and sys.path[0] == p:
            sys.path.pop(0)
    rules.update(EXTRA_TEXT_RULES)
    return {k: re.compile(v) for k, v in rules.items()}, [re.compile(x) for x in names], [re.compile(x) for x in allow]


class RepoCheck(threading.Thread):
    def __init__(self, root, here, db, lock, store=None, event=lambda *a: None):
        super().__init__(daemon=True, name="repocheck")
        self.root, self.here, self.db, self.lock, self.store, self.event = root, here, db, lock, store, event
        with self.lock:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS repo_checks(kind TEXT PRIMARY KEY, at INTEGER, data TEXT);
                CREATE TABLE IF NOT EXISTS drift_base(pair TEXT, rel TEXT, h TEXT, at INTEGER, PRIMARY KEY(pair, rel));""")
            self.db.commit()
        self.rules, self.block_names, self.allow_names = _load_guard(here)
        self.busy, self.last_error = set(), None
        self.last = {"sweep_day": "", "drift_day": ""}

    def _q(self, sql, p=()):
        with self.lock:
            cur = self.db.execute(sql, p)
            self.db.commit()
            return cur.fetchall()

    def _save(self, kind, data):
        self._q("INSERT OR REPLACE INTO repo_checks VALUES (?,?,?)", (kind, _now_ms(), json.dumps(data)))

    def _load(self, kind):
        r = self._q("SELECT at, data FROM repo_checks WHERE kind=?", (kind,))
        return (r[0][0], json.loads(r[0][1])) if r else (0, None)

    def repos(self):
        out = []
        try:
            for d in sorted(os.listdir(self.root), key=str.lower):
                p = os.path.join(self.root, d)
                if not d.startswith((".", "_")) and d.lower() not in SKIP_FOLDERS and os.path.isdir(os.path.join(p, ".git")):
                    out.append((d, p))
        except OSError:
            pass
        return out

    def _git(self, repo, *a):
        try:
            r = subprocess.run(["git", "-C", repo, *a], capture_output=True, timeout=120, stdin=subprocess.DEVNULL,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return r.stdout.decode("utf-8", "replace")
        except Exception:
            return ""

    # ---------------------------------------------------------------- 14. secret sweep
    def sweep_repo(self, name, repo):
        tracked = set(self._git(repo, "ls-files", "-z").split("\0")) - {""}
        files = set(self._git(repo, "ls-files", "-z", "-co", "--exclude-standard").split("\0")) - {""}
        hits = []
        for rel in sorted(files):
            low = rel.lower().replace("\\", "/")
            if any(seg in WALK_SKIP_DIRS for seg in low.split("/")[:-1]):
                continue
            if any(rx.search(low) for rx in self.allow_names):
                continue
            is_tr = rel in tracked
            if any(rx.search(low) for rx in self.block_names):
                hits.append({"file": rel, "line": 0, "rule": "secret / data file " + ("tracked in git" if is_tr else "not git-ignored"),
                             "value": "", "tracked": is_tr})
                if not low.endswith((".env", ".json", ".txt", ".py", ".yml", ".yaml", ".ini", ".cfg")):
                    continue
            if not low.endswith(TEXT_EXT) and "." in os.path.basename(low):
                continue
            p = os.path.join(repo, rel)
            try:
                if os.path.getsize(p) > MAX_FILE_BYTES:
                    continue
                text = open(p, encoding="utf-8", errors="ignore").read()
            except OSError:
                continue
            for rule, rx in self.rules.items():
                for m in rx.finditer(text):
                    val = m.group(1) if rule in ("AWS account id in an ARN", "AWS account id") else m.group(0)
                    hits.append({"file": rel, "line": text.count("\n", 0, m.start()) + 1, "rule": rule,
                                 "value": _mask(val), "tracked": is_tr})
                    if len([h for h in hits if h["file"] == rel and h["rule"] == rule]) >= 3:
                        break
        return hits

    def sweep(self):
        if "sweep" in self.busy:
            return
        self.busy.add("sweep")
        try:
            secrets, hyg = {}, {}
            for name, repo in self.repos():
                try:
                    h = self.sweep_repo(name, repo)
                    if h:
                        secrets[name] = h
                    hyg[name] = self.hygiene_repo(name, repo)
                except Exception as ex:
                    hyg[name] = {"error": f"{type(ex).__name__}: {ex}"[:200]}
            hyg["_duplicates"] = self.duplicates()
            self._save("secrets", secrets)
            self._save("hygiene", hyg)
            n = sum(1 for v in secrets.values() for h in v if _is_key(h))
            if n:
                self.event("warning", "repocheck", "secrets", f"{n} key / token value(s) in tracked files "
                           f"({len([k for k, v in secrets.items() if any(_is_key(h) for h in v)])} repos) - rotate them")
        finally:
            self.busy.discard("sweep")

    # ---------------------------------------------------------------- 10. hygiene
    def hygiene_repo(self, name, repo):
        out = {"issues": []}
        gsz = 0
        for base, _, files in os.walk(os.path.join(repo, ".git")):
            for f in files:
                try:
                    gsz += os.path.getsize(os.path.join(base, f))
                except OSError:
                    pass
        out["git_mb"] = round(gsz / 1e6, 1)
        if gsz > GIT_BIG_MB * 1e6:
            out["issues"].append(f".git is {out['git_mb']} MB (big files / data committed in history?)")
        gi = os.path.join(repo, ".gitignore")
        if not os.path.exists(gi):
            out["issues"].append("no .gitignore")
        else:
            t = open(gi, encoding="utf-8", errors="ignore").read()
            miss = [k for k, rx in RECOMMENDED_IGNORES.items() if not re.search(rx, t)]
            if miss:
                out["issues"].append(".gitignore lacks " + ", ".join(miss))
        tracked = [f for f in self._git(repo, "ls-files", "-z").split("\0") if f]
        junk = [f for f in tracked if TRACKED_JUNK.search(f)]
        if junk:
            out["issues"].append(f"{len(junk)} junk file(s) tracked (e.g. {', '.join(junk[:3])})")
        data = [f for f in tracked if f.lower().endswith((".csv", ".xlsx", ".xls")) and not any(r.search(f.lower()) for r in self.allow_names)]
        if data:
            out["issues"].append(f"{len(data)} data file(s) tracked (e.g. {', '.join(data[:3])})")
        big = []
        for f in tracked:
            try:
                if os.path.getsize(os.path.join(repo, f)) > TRACKED_BIG_MB * 1e6:
                    big.append(f)
            except OSError:
                pass
        if big:
            out["issues"].append(f"{len(big)} tracked file(s) over {TRACKED_BIG_MB} MB: {', '.join(big[:3])}")
        out["remote"] = self._git(repo, "remote", "get-url", "origin").strip()
        out["last_commit"] = self._git(repo, "log", "-1", "--format=%cs %h %s").strip()[:120]
        return out

    def duplicates(self):
        groups = {}
        for name, repo in self.repos():
            groups.setdefault(_norm_name(name), []).append((name, repo))
        out = []
        for k, items in groups.items():
            if len(items) < 2:
                continue
            rows = []
            for name, repo in items:
                ts = self._git(repo, "log", "-1", "--format=%ct").strip()
                rows.append({"repo": name, "remote": self._git(repo, "remote", "get-url", "origin").strip(),
                             "last_commit": int(ts) if ts.isdigit() else 0})
            newest = max(rows, key=lambda r: r["last_commit"])
            out.append({"group": k, "copies": rows, "likely_live": newest["repo"],
                        "same_remote": len({r["remote"] for r in rows}) == 1})
        return out

    # ---------------------------------------------------------------- 8. drift
    def drift_pairs(self):
        pairs = []
        for name, repo in self.repos():
            try:
                subs = [d for d in os.listdir(repo) if os.path.isdir(os.path.join(repo, d))]
            except OSError:
                continue
            low = {d.lower(): d for d in subs}
            for d in subs:
                for suf in DRIFT_SUFFIXES:
                    if d.lower().endswith(suf) and d.lower()[: -len(suf)] in low:
                        pairs.append((f"{name}:{low[d.lower()[: -len(suf)]]}", os.path.join(repo, low[d.lower()[: -len(suf)]]),
                                      os.path.join(repo, d)))
        for a, b in DRIFT_PAIRS:
            pa, pb = os.path.join(self.root, a), os.path.join(self.root, b)
            if os.path.isdir(pa) and os.path.isdir(pb):
                pairs.append((f"{a} <> {b}", pa, pb))
        return pairs

    @staticmethod
    def _code_files(d):
        out = {}
        for base, dirs, files in os.walk(d):
            dirs[:] = [x for x in dirs if x not in WALK_SKIP_DIRS and not x.startswith("_backup")]
            for f in files:
                if f.lower().endswith(DRIFT_EXT):
                    p = os.path.join(base, f)
                    out[os.path.relpath(p, d).replace("\\", "/")] = p
        return out

    @staticmethod
    def _normlines(p):
        try:
            t = open(p, encoding="utf-8", errors="ignore").read()
        except OSError:
            return []
        for rx, rep in DRIFT_NORMALIZE:
            t = rx.sub(rep, t)
        return [l.rstrip() for l in t.splitlines() if l.strip()]

    def drift_one(self, pair, a, b, accept=False):
        fa, fb = self._code_files(a), self._code_files(b)
        diffs = {}
        for rel in sorted(set(fa) | set(fb)):
            if rel not in fb:
                diffs[rel] = ("only in " + os.path.basename(a), "only-a")
            elif rel not in fa:
                diffs[rel] = ("only in " + os.path.basename(b), "only-b")
            else:
                d = [l for l in difflib.unified_diff(self._normlines(fa[rel]), self._normlines(fb[rel]), lineterm="", n=0)
                     if l[:1] in "+-" and not l.startswith(("---", "+++"))]
                if d:
                    diffs[rel] = (f"{len(d)} line(s) differ", hashlib.sha1("\n".join(d).encode()).hexdigest())
        base = {rel: h for rel, h in self._q("SELECT rel, h FROM drift_base WHERE pair=?", (pair,))}
        first = not base
        if first or accept:
            self._q("DELETE FROM drift_base WHERE pair=?", (pair,))
            for rel, (_, h) in diffs.items():
                self._q("INSERT INTO drift_base VALUES (?,?,?,?)", (pair, rel, h, _now_ms()))
            return {"pair": pair, "a": a, "b": b, "baseline": "saved now" if first else "re-accepted", "accepted": len(diffs),
                    "new": [], "gone": []}
        new = [{"file": rel, "what": w} for rel, (w, h) in diffs.items() if base.get(rel) != h]
        gone = [rel for rel in base if rel not in diffs]
        return {"pair": pair, "a": a, "b": b, "accepted": len(base), "new": new[:40], "new_count": len(new), "gone": gone[:20]}

    def drift(self, accept_pair=""):
        if "drift" in self.busy:
            return
        self.busy.add("drift")
        try:
            res = [self.drift_one(p, a, b, accept=(accept_pair in ("*", p))) for p, a, b in self.drift_pairs()]
            self._save("drift", res)
            n = sum(r.get("new_count", 0) for r in res)
            if n:
                self.event("warning", "repocheck", "drift", f"{n} new sandbox/prod difference(s): "
                           + "; ".join(f"{r['pair']} {r['new_count']}" for r in res if r.get("new_count")))
            return res
        finally:
            self.busy.discard("drift")

    # ---------------------------------------------------------------- 13. Step Functions
    def sfn(self, client=""):
        out = []
        if not self.store:
            return out
        with self.store.lock:
            rows = self.store.db.execute("SELECT key, data FROM infra_snap").fetchall()
        for key, data in rows:
            prof = key.split("/")[0]
            if client and _norm_name(prof) != _norm_name(client):
                continue
            try:
                snap = json.loads(data)
            except ValueError:
                continue
            err = (snap.get("errors") or {}).get("stepfunctions")
            for m in snap.get("state_machines") or []:
                if m.get("error") or m.get("no_retry") or m.get("no_catch") or not m.get("catch_to_alert"):
                    out.append({"profile": prof, **m})
            if err:
                out.append({"profile": prof, "name": "(all)", "error": err})
        return out

    # ---------------------------------------------------------------- run + report
    def run(self):
        time.sleep(600)
        while True:
            try:
                lt = time.localtime()
                day = time.strftime("%Y-%m-%d", lt)
                if lt.tm_wday == SWEEP_WEEKDAY and lt.tm_hour == SWEEP_HOUR and self.last["sweep_day"] != day:
                    self.last["sweep_day"] = day
                    self.sweep()
                if lt.tm_hour == DRIFT_HOUR and self.last["drift_day"] != day:
                    self.last["drift_day"] = day
                    self.drift()
                if not self._load("secrets")[1] and "sweep" not in self.busy:     # first start: have something to show
                    self.sweep()
                if self._load("drift")[1] is None and "drift" not in self.busy:
                    self.drift()
                self.last_error = None
            except Exception as ex:
                self.last_error = f"{type(ex).__name__}: {ex}"[:300]
                self.event("warning", "repocheck", "loop", self.last_error)
            time.sleep(300)

    def text(self, kind="all", client="", detail="summary"):
        """detail="summary" (default): counts per repo + keys to rotate; "full": every finding."""
        full = detail == "full"
        n = _norm_name
        want = lambda r: not client or n(r) == n(client) or n(r).startswith(n(client))
        out = []
        if kind in ("all", "secrets"):
            at, s = self._load("secrets")
            s = {k: v for k, v in (s or {}).items() if want(k)}
            out.append(f"SECRET SWEEP ({time.strftime('%m-%d %H:%M', time.localtime(at / 1000)) if at else 'not run yet'}; "
                       "values masked; TRACKED = already in git history -> rotate it, then remove from the file):")
            for repo, hits in s.items():
                tr = [h for h in hits if h["tracked"]]
                out.append(f"- {repo}: {len(hits)} finding(s), {len(tr)} in tracked files, "
                           f"{sum(1 for h in hits if _is_key(h))} key(s) / token(s) to rotate")
                for h in (sorted(hits, key=lambda h: (not _is_key(h), not h["tracked"], h["file"]))[:8] if full else []):
                    out.append(f"    {'TRACKED ' if h['tracked'] else ''}{h['file']}{':' + str(h['line']) if h['line'] else ''} "
                               f"{h['rule']} {h['value']}")
            if at and not s:
                out.append("- nothing found")
        if kind in ("all", "hygiene"):
            at, hg = self._load("hygiene")
            out.append(f"REPO HYGIENE ({time.strftime('%m-%d %H:%M', time.localtime(at / 1000)) if at else 'not run yet'}):")
            for repo, v in (hg or {}).items():
                if repo == "_duplicates" or not want(repo):
                    continue
                if v.get("issues") or v.get("error"):
                    iss = v.get("issues") or [v.get("error")]
                    out.append(f"- {repo}: " + ("; ".join(iss) if full else f"{len(iss)} issue(s): " + "; ".join(i[:50] for i in iss[:2])
                                                + (" ..." if len(iss) > 2 else "")))
            for g in (hg or {}).get("_duplicates") or []:
                if not client or any(want(c["repo"]) for c in g["copies"]):
                    out.append(f"- DUPLICATE COPIES {', '.join(c['repo'] for c in g['copies'])}: newest commits in "
                               f"{g['likely_live']} (likely the live one); "
                               + ("no GitHub remote" if not any(c["remote"] for c in g["copies"]) else
                                  f"{'same' if g['same_remote'] else 'different'} GitHub remote(s)"))
        if kind in ("all", "drift"):
            at, dr = self._load("drift")
            out.append(f"SANDBOX <> PROD DRIFT ({time.strftime('%m-%d %H:%M', time.localtime(at / 1000)) if at else 'not run yet'}; "
                       "env words / ARNs / ids ignored; only differences new since the accepted baseline):")
            for r in dr or []:
                if client and not want(r["pair"].split(":")[0].split(" ")[0]):
                    continue
                if r.get("baseline"):
                    out.append(f"- {r['pair']}: baseline {r['baseline']} ({r['accepted']} known difference(s))")
                elif r.get("new_count") or r.get("gone"):
                    out.append(f"- {r['pair']}: {r.get('new_count', 0)} NEW / changed difference(s)"
                               + (f", {len(r['gone'])} now identical" if r.get("gone") else "") + ": "
                               + "; ".join(f"{x['file']} ({x['what']})" for x in r["new"][:10])
                               + " -> intended? repo_checks(kind='drift_accept', client=pair)")
                else:
                    out.append(f"- {r['pair']}: no new differences ({r['accepted']} known)")
        if kind in ("all", "stepfunctions"):
            sf = self.sfn(client)
            out.append("STEP FUNCTIONS without Retry / Catch / failure alert (from the infra scan):")
            if not full:
                noalert = [f"{m['profile']} {m['name']}" for m in sf if not m.get("error") and not m.get("catch_to_alert")]
                out.append(f"- {len(sf)} machine(s) flagged, {len(noalert)} with NO alert on failure: " + ", ".join(noalert[:15])
                           + ("" if sf else " (all good or not scanned)"))
            for m in (sf[:40] if full else []):
                if m.get("error"):
                    out.append(f"- {m['profile']} {m['name']}: can't read ({m['error']})")
                    continue
                out.append(f"- {m['profile']} {m['name']}: {m['tasks']} task(s); no Retry: {', '.join(m['no_retry'][:6]) or '-'}; "
                           f"no Catch: {', '.join(m['no_catch'][:6]) or '-'}; "
                           + ("failures alert via Catch" if m.get("catch_to_alert") else "NO alert on failure"))
            if sf:
                if full:
                    out.append(f"  Suggested per Task: {SFN_SNIPPET}")
            elif self.store and full:
                out.append("- all good (or not scanned yet)")
        return "\n".join(out)

    def short(self):
        bits = []
        _, s = self._load("secrets")
        tr = {k: sum(1 for h in v if _is_key(h)) for k, v in (s or {}).items()}
        tr = {k: v for k, v in tr.items() if v}
        if tr:
            bits.append("keys / tokens committed to git (rotate): " + ", ".join(f"{k} {v}" for k, v in tr.items()))
        _, dr = self._load("drift")
        nd = [f"{r['pair']} {r['new_count']}" for r in dr or [] if r.get("new_count")]
        if nd:
            bits.append("new sandbox/prod drift: " + ", ".join(nd))
        return ("Repo checks: " + "; ".join(bits)) if bits else ""

    def api(self, path, q):
        if path == "/api/repocheck":
            kind, client = q.get("kind", "all"), q.get("client", "")
            if kind == "drift_accept":
                if not client:
                    return {"error": "client = the pair name as listed (e.g. stellaromics:serverless_lambdas) or * for all"}
                threading.Thread(target=self.drift, args=(client,), daemon=True).start()
                return {"text": f"Re-baselining drift for {client} - check again in a minute."}
            if q.get("run"):
                fn = self.drift if kind == "drift" else self.sweep if kind in ("secrets", "hygiene", "all") else None
                if fn:
                    threading.Thread(target=fn, daemon=True).start()
                    return {"text": f"Running {kind} now - check again in a few minutes."}
            out = self.text(kind, client, q.get("detail") or "summary")
            if (q.get("detail") or "summary") != "full":
                out += "\n(Summary. Every finding / snippet: detail='full', narrow with kind= / client=.)"
            return {"text": out}
        return {"error": "unknown"}
