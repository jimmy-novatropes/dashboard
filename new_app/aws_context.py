"""
Client context archive: one-to-one copies of every client email thread and meeting, kept next to the code.

Where:  <repos root>\<client repo>\_context\mail\YYYY-MM\*.md      one file per Gmail thread (rewritten as it grows)
        <repos root>\<client repo>\_context\meetings\YYYY-MM\*.md  one file per Fireflies meeting: summary + full transcript
        <repos root>\<client repo>\_context\SUMMARY.md             running client summary (cloud model), cites the files
        <repos root>\_context_unsorted\...                          anything that couldn't be matched to exactly one client
Each _context folder holds a .gitignore of "*": git, ripgrep (Claude's Grep/Glob), graphify and find_code skip it,
so customer data never reaches GitHub or a Claude context by accident. Claude asks the tower (project_context)
and opens a single file only when exact wording is needed.

Matching a thread / meeting to a client (most reliable first):
  1. rules: email addresses and domains per client - config "context.clients" + what you taught it by moving items;
  2. the cloud model, only when it is sure (>= MODEL_MIN_CONFIDENCE) and names a known client;
  3. otherwise _context_unsorted (move it on the Health tab or with context_move; moving teaches a rule).
Index + rules live in context.db (git-ignored). Runs on the tower only (the laptop asks through the connector).
"""
import datetime as dt
import json
import os
import re
import shutil
import sqlite3
import threading
import time
import urllib.parse

import aws_intake

# ------------------------------------------------------------------ settings
CONTEXT_DIR = "_context"                 # folder inside each client repo
UNSORTED_DIR = "_context_unsorted"       # under the repos root
NO_REPO_DIR = "_context_clients"         # under the repos root, for clients without a repo folder
DB_NAME = "context.db"
EVERY_MINUTES = 60                       # incremental run: new mail + meetings since the last run (keeps it fresh)
OVERLAP_HOURS = 24                       # each run re-checks this much before the last one (late-arriving mail)
BACKFILL_DAYS = 180                      # first start: archive this far back once (0 = no backfill)
BACKFILL_STEP_DAYS = 7
RETENTION_DAYS = 0                       # delete archived items older than this (0 = keep forever)
GMAIL_QUERY = "-in:spam -in:trash -category:promotions -category:social -category:forums"   # sent mail included
MAX_THREADS_PER_RUN = 400
GMAIL_PACE_S = 0.3                       # pause between thread reads (Gmail per-minute quota)
GMAIL_QUOTA_WAIT_S = 65                  # quota / rate-limit refusal: wait this long, then retry (up to 3 times)
SKIP_SENDERS = aws_intake.SKIP_SENDERS
INTERNAL_DOMAINS = ["openflowdigital.com"]   # your own domains: never used to match a client
MODEL_KIND = "context"                   # background kind (cloud, back to local after a failure / near the daily cap)
MODEL_MIN_CONFIDENCE = 0.8
CLASSIFY_BATCH = 15
CLASSIFY_MAX_TOKENS = 2500              # gpt-oss spends part of this on reasoning: keep it roomy
SUMMARY_MAX_TOKENS = 3500
SUMMARY_WORDS = 450
SUMMARY_INPUT_CHARS = 60_000
SAVE_ATTACHMENTS = False                 # True = save attachments below into _context/attachments
ATTACH_EXT = (".pdf", ".docx", ".xlsx", ".csv", ".txt")
ATTACH_MAX_MB = 15
STATUS_AT = "07:30"                      # daily STATUS.md rebuild (tower local time), for clients with archived items
STATUS_WORDS = 400
REPO_ALIASES = {"usc": "us_compliance", "praxis": "Keap Praxis"}   # client name -> repo folder, when they differ
REPO_CLIENTS = True                      # also treat client repo folders without an AWS profile as clients (Praxis, BankVOD...)
SKIP_REPO_FOLDERS = {"dashboard", "claude outputs", "general_assets", "google_home_anylist", "hs_app_property_history",
                     "new-repo.ps1", "folder list.py"}
AUTO_RULE_MIN = 3                        # a domain filed to one client by the model this often (and never elsewhere) -> rule
TOWER_NOTE_SUBJECTS = ("Deploy verdicts",)   # drafts the tower writes to you: never archived as client mail
GENERIC_DOMAINS = {"gmail.com", "outlook.com", "hotmail.com", "yahoo.com", "icloud.com", "live.com", "aol.com",
                   "hubspot.com", "stripe.com", "google.com", "fireflies.ai", "thryv.com", "keap.com", "slack.com"}
ASK_MAX_FILES = 12                       # files (besides SUMMARY.md) the tower's model reads per question
ASK_FILE_CHARS = 15_000
REDACT = [                               # stored text: obvious secrets replaced by [redacted]
    r"AKIA[0-9A-Z]{16}", r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----",
    r"pat-(?:na|eu)1-[0-9a-f-]{30,}", r"gh[pousr]_[A-Za-z0-9]{30,}", r"xox[abprs]-[A-Za-z0-9-]{10,}",
    r"(?i)((?:password|passwd|pwd)\s*[:=]\s*)\S{6,}", r"(?i)(api[_ -]?key\s*[:=]\s*)\S{12,}"]   # group 1 is kept

_ADDR = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+")
_REDACT = [re.compile(p) for p in REDACT]


def redact(t):
    for p in _REDACT:
        t = p.sub(lambda m: (m.group(1) if m.re.groups else "") + "[redacted]", t)
    return t


def slug(s, n=50):
    s = re.sub(r"[^A-Za-z0-9]+", "-", s or "").strip("-").lower()
    return (s[:n].rstrip("-") or "untitled")


def _now_ms():
    return int(time.time() * 1000)


def _d(ms):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ms / 1000)) if ms else "?"


class Archive(threading.Thread):
    def __init__(self, llm, cfg, here, clients_fn, log=print, event=lambda *a: None):
        super().__init__(daemon=True, name="context-archive")
        self.llm, self.here, self.clients_fn, self.log, self.event = llm, here, clients_fn, log, event
        c = cfg.get("context") or {}
        ic = cfg.get("intake") or {}
        self.enabled = c.get("enabled", bool(ic.get("enabled")))
        self.owner = (ic.get("owner_email") or "").lower()
        self.ff_key = ic.get("fireflies_api_key") or ""
        self.root = c.get("repos_root") or os.path.dirname(os.path.dirname(here))
        self.config_clients = c.get("clients") or {}
        self.internal = set(INTERNAL_DOMAINS + c.get("internal_domains", []) +
                            ([self.owner.split("@")[1]] if "@" in self.owner else []))
        self.backfill_days = int(c.get("backfill_days", BACKFILL_DAYS))
        self.retention_days = int(c.get("retention_days", RETENTION_DAYS))
        self.lock = threading.RLock()
        self.db = sqlite3.connect(os.path.join(here, DB_NAME), check_same_thread=False)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS items(id TEXT PRIMARY KEY, kind TEXT, client TEXT, how TEXT, path TEXT,
                first INTEGER, last INTEGER, subject TEXT, people TEXT, n INTEGER, updated INTEGER);
            CREATE INDEX IF NOT EXISTS ix_items_client ON items(client);
            CREATE TABLE IF NOT EXISTS rules(pattern TEXT PRIMARY KEY, client TEXT, source TEXT, at INTEGER);
            CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);""")
        self.db.commit()
        self._seed_rules()
        self.busy, self.last_error, self.progress = False, None, ""
        self.skipped = []            # Gmail threads that couldn't be read (HTTP status + reason), newest last
        self.on_mail = None          # f(key, client) after a mail thread is archived (drafts: learn from sent replies)
        self.on_meeting = None       # f(key, client, transcript, people) after a meeting is archived (follow-up pack)
        self.after_run = None        # f() after each incremental run (drafts: voice profile upkeep)
        self.repo_state = None       # f(client) -> text from the not-deployed tracker (aws_repos)
        self.status_inputs = None    # f(client) -> text: open tasks, deploys, drafts (from the dashboard) for STATUS.md

    # ---------------------------------------------------------------- small helpers
    def _q(self, sql, p=()):
        with self.lock:
            cur = self.db.execute(sql, p)
            self.db.commit()
            return cur.fetchall()

    def meta(self, k, default=None):
        r = self._q("SELECT v FROM meta WHERE k=?", (k,))
        return r[0][0] if r else default

    def set_meta(self, k, v):
        self._q("INSERT OR REPLACE INTO meta VALUES(?,?)", (k, str(v)))

    def clients(self):
        try:
            cl = set(self.clients_fn() or [])
        except Exception:
            cl = set()
        cl |= set(self.config_clients)
        cl |= {k for k, v in REPO_ALIASES.items() if os.path.isdir(os.path.join(self.root, v))}   # e.g. praxis
        if REPO_CLIENTS:
            norm = lambda x: re.sub(r"[^a-z0-9]", "", re.sub(r"_\d+$", "", x.lower()))
            known = {norm(c) for c in cl} | {norm(v) for v in REPO_ALIASES.values()}
            try:
                for d in os.listdir(self.root):
                    if d.startswith((".", "_")) or d.lower() in SKIP_REPO_FOLDERS or not os.path.isdir(os.path.join(self.root, d)):
                        continue
                    n = norm(d)
                    if n and not any(n == k or n.startswith(k) or k.startswith(n) for k in known):
                        cl.add(d)
                        known.add(n)
            except OSError:
                pass
        return sorted(cl)

    def _seed_rules(self):
        for client, c in self.config_clients.items():
            for p in [x.lower() for x in (c.get("emails") or []) + (c.get("domains") or [])]:
                self._q("INSERT OR REPLACE INTO rules VALUES(?,?,?,?)", (p.lstrip("@"), client, "config", _now_ms()))

    def client_dir(self, client):
        if not client:
            d = os.path.join(self.root, UNSORTED_DIR)
        else:
            c = self.config_clients.get(client) or {}
            repo = c.get("repo") or REPO_ALIASES.get(client)
            if repo and not os.path.isabs(repo):
                repo = os.path.join(self.root, repo)
            if not repo:
                norm = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())
                try:
                    repo = next((os.path.join(self.root, d) for d in os.listdir(self.root)
                                 if norm(d) == norm(client) and os.path.isdir(os.path.join(self.root, d))), None)
                except OSError:
                    repo = None
            d = os.path.join(repo, CONTEXT_DIR) if repo else os.path.join(self.root, NO_REPO_DIR, client)
        os.makedirs(d, exist_ok=True)
        gi = os.path.join(d, ".gitignore")
        if not os.path.exists(gi):
            with open(gi, "w", encoding="utf-8") as f:
                f.write("# client mail + meetings: local only, never commit\n*\n")
        return d

    # ---------------------------------------------------------------- matching
    def external(self, people):
        out = []
        for a in people:
            a = a.lower()
            dom = a.split("@")[-1]
            if a == self.owner or dom in self.internal or any(s in a for s in SKIP_SENDERS):
                continue
            out.append(a)
        return sorted(set(out))

    def by_rules(self, addrs):
        rules = dict(self._q("SELECT pattern, client FROM rules"))
        hits = set()
        for a in addrs:
            c = rules.get(a) or rules.get(a.split("@")[-1])
            if c:
                hits.add(c)
        return hits

    def classify(self, items):
        """items: dicts with key, head. Returns {key: (client, how)}. Rules first, then the model when sure."""
        known = self.clients()
        out, ask = {}, []
        for it in items:
            hits = self.by_rules(it["ext"])
            if len(hits) == 1:
                out[it["key"]] = (hits.pop(), "rule")
            elif len(hits) > 1:
                out[it["key"]] = ("", "several clients: " + ", ".join(sorted(hits)))
            elif not it["ext"]:
                out[it["key"]] = ("", "internal only")
            else:
                ask.append(it)
        for i in range(0, len(ask), CLASSIFY_BATCH):
            part = ask[i:i + CLASSIFY_BATCH]
            ref = {f"I{j}": it for j, it in enumerate(part, 1)}
            text = "\n".join(f"[{k}] {it['head'][:400]} || {it['peek'][:300]}" for k, it in ref.items())
            try:
                ans = self.llm.chat(
                    "You file emails and meetings under the client company they are about. Known clients: "
                    + ", ".join(known) + '. Answer JSON {"items":[{"id":"I1","client":"<one known client or empty>",'
                    '"confidence":0.0-1.0}]}. Empty client when unsure, internal, personal or a vendor/newsletter.',
                    text, as_json=True, max_tokens=CLASSIFY_MAX_TOKENS, kind=MODEL_KIND)
                d = ans if isinstance(ans, dict) else json.loads(re.search(r"\{.*\}", ans or "", re.S).group(0))
                for r in d.get("items") or []:
                    it = ref.get(str(r.get("id", "")).strip("[] "))
                    c = next((k for k in known if k.lower() == str(r.get("client") or "").lower()), "")
                    if it and c and float(r.get("confidence") or 0) >= MODEL_MIN_CONFIDENCE:
                        out[it["key"]] = (c, f"model {float(r['confidence']):.2f}")
            except Exception as ex:
                self.last_error = f"classify: {type(ex).__name__}: {ex}"[:300]
        for it in ask:
            out.setdefault(it["key"], ("", "no rule, model unsure"))
        return out

    # ---------------------------------------------------------------- writing
    def _write(self, key, kind, client, how, first, last, subject, people, n, body, month_from):
        old = self._q("SELECT path, client FROM items WHERE id=?", (key,))
        if old and old[0][1] and old[0][1] != client and not client:
            client, how = old[0][1], "kept (filed before)"            # never un-file something already filed
        base = self.client_dir(client)
        sub = "mail" if kind == "email" else "meetings"
        name = f"{time.strftime('%Y-%m-%d', time.localtime(month_from / 1000))}_{slug(subject)}_{key.split(':')[-1][:16]}.md"
        path = os.path.join(base, sub, time.strftime("%Y-%m", time.localtime(month_from / 1000)), name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        head = (f"---\nid: {key}\nkind: {kind}\nclient: {client or '(unsorted)'} ({how})\nsubject: {subject}\n"
                f"people: {', '.join(people)[:600]}\nfirst: {_d(first)}\nlast: {_d(last)}\nparts: {n}\n"
                f"archived: {_d(_now_ms())}\n---\n\n")
        with open(path, "w", encoding="utf-8") as f:
            f.write(head + redact(body))
        if old and old[0][0] and os.path.normcase(old[0][0]) != os.path.normcase(path) and os.path.exists(old[0][0]):
            try:
                os.remove(old[0][0])                                   # moved / renamed: one copy only
            except OSError:
                pass
        self._q("INSERT OR REPLACE INTO items VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (key, kind, client, how, path, first, last, subject[:300], ", ".join(people)[:1000], n, _now_ms()))
        return client

    # ---------------------------------------------------------------- Gmail threads
    def _gmail_threads(self, sess, start, end):
        q = f"{GMAIL_QUERY} after:{start} before:{end}"
        tids, token = [], None
        while len(tids) < MAX_THREADS_PER_RUN:
            r = sess.get(aws_intake.GMAIL_API + "/threads", params={"q": q, "maxResults": 100,
                                                                     **({"pageToken": token} if token else {})}, timeout=60)
            r.raise_for_status()
            d = r.json()
            tids += [t["id"] for t in d.get("threads") or []]
            token = d.get("nextPageToken")
            if not token:
                break
        return tids[:MAX_THREADS_PER_RUN]

    def _attachments(self, sess, mid, payload, base):
        out = []

        def walk(p):
            fn, b = p.get("filename"), p.get("body") or {}
            if fn and b.get("attachmentId"):
                size = int(b.get("size") or 0)
                line = f"{fn} ({size // 1024} KB)"
                if SAVE_ATTACHMENTS and fn.lower().endswith(ATTACH_EXT) and size <= ATTACH_MAX_MB * 1_048_576:
                    try:
                        r = sess.get(f"{aws_intake.GMAIL_API}/messages/{mid}/attachments/{b['attachmentId']}", timeout=120)
                        r.raise_for_status()
                        import base64
                        data = base64.urlsafe_b64decode(r.json()["data"] + "==")
                        d = os.path.join(base, "attachments")
                        os.makedirs(d, exist_ok=True)
                        p2 = os.path.join(d, f"{mid[:10]}_{re.sub(r'[^A-Za-z0-9._-]', '_', fn)}")
                        with open(p2, "wb") as f:
                            f.write(data)
                        line += f" -> attachments/{os.path.basename(p2)}"
                    except Exception as ex:
                        line += f" (not saved: {type(ex).__name__})"
                out.append(line)
            for c in p.get("parts") or []:
                walk(c)
        walk(payload)
        return out

    def archive_mail(self, sess, start, end):
        done, items = 0, []
        retry = json.loads(self.meta("retry_threads", "[]") or "[]")[:100]   # threads refused before (quota): again
        for tid in list(dict.fromkeys(retry + self._gmail_threads(sess, start, end))):
            key = f"gmail-thread:{tid}"
            r = None
            for attempt in range(4):               # quota / rate limits: wait a minute and retry; else skip (retried next run)
                time.sleep(GMAIL_PACE_S)
                r = sess.get(f"{aws_intake.GMAIL_API}/threads/{tid}", params={"format": "full"}, timeout=60)
                low = (r.text or "").lower() if r.status_code != 200 else ""
                if r.status_code in (429, 403) and ("rate" in low or "quota" in low) and attempt < 3:
                    self.progress = (self.progress.split(" (")[0]) + " (Gmail quota: waiting a minute)"
                    time.sleep(GMAIL_QUOTA_WAIT_S)
                    continue
                break
            if r.status_code != 200:
                self.skipped.append(f"{tid}: HTTP {r.status_code} {(r.text or '')[:120]}")
                self.skipped = self.skipped[-50:]
                retry = set(json.loads(self.meta("retry_threads", "[]")))
                retry.add(tid)
                self.set_meta("retry_threads", json.dumps(sorted(retry)[-500:]))
                continue
            if self.meta("retry_threads"):
                retry = set(json.loads(self.meta("retry_threads", "[]")))
                if tid in retry:
                    retry.discard(tid)
                    self.set_meta("retry_threads", json.dumps(sorted(retry)))
            msgs = r.json().get("messages") or []
            if not msgs:
                continue
            last = max(int(m.get("internalDate") or 0) for m in msgs)
            old = self._q("SELECT last FROM items WHERE id=?", (key,))
            if old and old[0][0] and old[0][0] >= last:
                continue                                              # unchanged since archived
            parts, people, bulk = [], set(), 0
            subject = ""
            for m in msgs:
                h = {x["name"].lower(): x["value"] for x in (m.get("payload") or {}).get("headers") or []}
                subject = subject or h.get("subject", "")
                if h.get("list-unsubscribe") or h.get("precedence", "").lower() in ("bulk", "list", "junk") \
                        or h.get("auto-submitted", "no").lower() != "no":
                    bulk += 1
                for k in ("from", "to", "cc"):
                    people.update(a.lower() for a in _ADDR.findall(h.get(k, "")))
                body = aws_intake.strip_quotes(aws_intake._body(m.get("payload") or {})) or m.get("snippet", "")
                parts.append({"at": int(m.get("internalDate") or 0), "mid": m["id"],
                              "head": f"From: {h.get('from', '')} | To: {h.get('to', '')[:300]}"
                                      + (f" | Cc: {h.get('cc', '')[:200]}" if h.get("cc") else ""),
                              "body": body, "payload": m.get("payload") or {}})
            if bulk == len(msgs):
                continue                                              # newsletters / automated
            ext = self.external(people)
            if ext and all(any(s in a for s in SKIP_SENDERS) for a in ext):
                continue
            if not ext and subject.startswith(TOWER_NOTE_SUBJECTS):
                continue                                              # the tower's own notes to you (deploy verdicts)
            items.append({"key": key, "kind": "email", "subject": subject or "(no subject)", "people": sorted(people),
                          "ext": ext, "parts": parts, "first": min(p["at"] for p in parts), "last": last,
                          "head": f"EMAIL subject: {subject} | people: {', '.join(ext)[:300]}",
                          "peek": parts[-1]["body"][:300], "sess": sess})
        cls = self.classify(items)
        changed = set()
        for it in items:
            client, how = cls.get(it["key"], ("", "?"))
            base = self.client_dir(client)
            body = [f"# {it['subject']}\n\nGmail: https://mail.google.com/mail/u/0/#all/{it['key'].split(':')[1]}\n"]
            for p in sorted(it["parts"], key=lambda x: x["at"]):
                att = self._attachments(it["sess"], p["mid"], p["payload"], base)
                body.append(f"\n## {_d(p['at'])} - {p['head']}\n\n{p['body'].strip()}\n"
                            + (f"\nAttachments: {'; '.join(att)}\n" if att else ""))
            c = self._write(it["key"], "email", client, how, it["first"], it["last"], it["subject"], it["people"],
                            len(it["parts"]), "".join(body), it["first"])
            changed.add(c)
            if self.on_mail:
                try:
                    self.on_mail(it["key"], c)
                except Exception as ex:
                    self.last_error = f"on_mail: {type(ex).__name__}: {ex}"[:300]
            done += 1
        return done, changed

    # ---------------------------------------------------------------- Fireflies meetings
    FF_LIST = """query T($from: DateTime, $to: DateTime, $limit: Int, $skip: Int) {
      transcripts(fromDate: $from, toDate: $to, limit: $limit, skip: $skip) {
        id title date duration transcript_url organizer_email participants } }"""
    FF_ONE = """query T($id: String!) { transcript(id: $id) {
        id title date duration transcript_url organizer_email participants
        summary { overview action_items keywords shorthand_bullet }
        sentences { speaker_name text start_time } } }"""

    def archive_meetings(self, start, end):
        iso = lambda ts: dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        rows, skip = [], 0
        while True:
            page = aws_intake.fireflies_post(self.ff_key, self.FF_LIST, {"from": iso(start), "to": iso(end),
                                                                         "limit": 50, "skip": skip})["transcripts"] or []
            rows += page
            if len(page) < 50:
                break
            skip += 50
        items = []
        for t in rows:
            key = f"fireflies:{t['id']}"
            if self._q("SELECT 1 FROM items WHERE id=?", (key,)):
                continue                                              # meetings don't change once processed
            people = sorted({str(p).lower() for p in (t.get("participants") or [])} | {str(t.get("organizer_email") or "").lower()} - {""})
            if aws_intake.FIREFLIES_ONLY_MINE and self.owner and not any(self.owner in p for p in people):
                continue
            full = aws_intake.fireflies_post(self.ff_key, self.FF_ONE, {"id": t["id"]})["transcript"] or {}
            s = full.get("summary") or {}
            if not full.get("sentences"):
                continue                                              # not processed yet: next run
            items.append({"key": key, "full": full, "people": people, "ext": self.external(people),
                          "head": f"MEETING {t.get('title', '')} | participants: {', '.join(people)[:300]}",
                          "peek": str(s.get("overview") or "")[:300]})
        cls = self.classify(items)
        changed = set()
        for it in items:
            f, s = it["full"], it["full"].get("summary") or {}
            at = int(f.get("date") or 0)
            ai = s.get("action_items") or ""
            ai = "\n".join(ai) if isinstance(ai, list) else str(ai)
            kw = s.get("keywords") or []
            lines = [f"[{int(x.get('start_time') or 0) // 60:02d}:{int(x.get('start_time') or 0) % 60:02d}] "
                     f"{x.get('speaker_name') or '?'}: {x.get('text', '')}" for x in f.get("sentences") or []]
            body = (f"# {f.get('title', '')}\n\nFireflies: {f.get('transcript_url', '')}\n\n## Summary\n\n"
                    f"{str(s.get('overview') or '').strip()}\n\n## Action items\n\n{ai.strip()}\n\n"
                    + (f"Keywords: {', '.join(kw) if isinstance(kw, list) else kw}\n\n" if kw else "")
                    + "## Transcript\n\n" + "\n".join(lines) + "\n")
            client, how = cls.get(it["key"], ("", "?"))
            c = self._write(it["key"], "meeting", client, how, at, at, f.get("title") or "meeting",
                            it["people"], len(lines), body, at)
            changed.add(c)
            if self.on_meeting:
                try:
                    self.on_meeting(it["key"], c, f, it["people"])
                except Exception as ex:
                    self.last_error = f"on_meeting: {type(ex).__name__}: {ex}"[:300]
        return len(items), changed

    # ---------------------------------------------------------------- client summary
    def rebuild_summary(self, client):
        if not client:
            return
        d = self.client_dir(client)
        rows = self._q("SELECT kind, path, last, subject, updated FROM items WHERE client=? ORDER BY last DESC", (client,))
        if not rows:
            return
        p = os.path.join(d, "SUMMARY.md")
        prev = open(p, encoding="utf-8").read() if os.path.exists(p) else ""
        since = int(self.meta(f"summary_at:{client}", 0) or 0)
        new = [r for r in rows if r[4] > since] or rows[:10]
        chunks, size = [], 0
        for kind, path, last, subj, _ in new:
            try:
                text = open(path, encoding="utf-8").read()
            except OSError:
                continue
            if kind == "meeting":                                   # the summary part is enough for the overview
                text = text.split("## Transcript")[0]
            piece = f"### {os.path.basename(path)} ({_d(last)})\n{text[:4000]}\n"
            if size + len(piece) > SUMMARY_INPUT_CHARS:
                break
            chunks.append(piece)
            size += len(piece)
        try:
            ans = self.llm.chat(
                f"You keep a running brief about the client '{client}' for a developer/consultant. Update the brief "
                f"with the new emails and meetings. Max {SUMMARY_WORDS} words, sections: People and roles; Open asks and "
                "commitments (who, what, due date); Decisions; Current status and risks. Every bullet ends with the "
                "source file name in brackets, e.g. [2026-11-20_kickoff_ab12.md]. Drop items that are clearly done. "
                "Plain markdown, no preamble.",
                f"CURRENT BRIEF:\n{prev[-12000:] or '(none yet)'}\n\nNEW / CHANGED ITEMS:\n" + "\n".join(chunks),
                max_tokens=SUMMARY_MAX_TOKENS, kind=MODEL_KIND)
            text = ans if isinstance(ans, str) else json.dumps(ans)
            n_mail = sum(1 for r in rows if r[0] == "email")
            stamp = (f"# {client} - client brief\n\nAs of {_d(rows[0][2])} (newest item) - rebuilt {_d(_now_ms())} - "
                     f"{n_mail} email threads, {len(rows) - n_mail} meetings archived. Written by the tower's model: "
                     f"check the cited file before acting on a date or commitment.\n\n")
            body = re.sub(r"^#\s.*\n", "", text.strip(), count=1)
            with open(p, "w", encoding="utf-8") as f:
                f.write(stamp + redact(body) + "\n")
            self.set_meta(f"summary_at:{client}", _now_ms())
            self.set_meta(f"summary_stale:{client}", "")
        except Exception as ex:
            self.set_meta(f"summary_stale:{client}", f"{type(ex).__name__}: {ex}"[:200])

    # ---------------------------------------------------------------- learning rules + re-filing unsorted
    def learn_rules(self):
        """Domains the model filed to one client AUTO_RULE_MIN+ times (and never to another) become rules."""
        counts = {}
        for client, people in self._q("SELECT client, people FROM items WHERE how LIKE 'model%' AND client != ''"):
            for dom in {a.split("@")[-1] for a in self.external((people or "").split(", "))}:
                if dom not in GENERIC_DOMAINS:
                    counts.setdefault(dom, {}).setdefault(client, 0)
                    counts[dom][client] += 1
        have = dict(self._q("SELECT pattern, client FROM rules"))
        added = []
        for dom, per in counts.items():
            if len(per) == 1 and dom not in have:
                client, n = next(iter(per.items()))
                if n >= AUTO_RULE_MIN:
                    self._q("INSERT OR IGNORE INTO rules VALUES(?,?,?,?)", (dom, client, "auto", _now_ms()))
                    added.append(f"{dom}->{client}")
        return added

    def refile_unsorted(self, limit=800):
        """Try the unsorted items again (rules first, then the model) - after new clients or rules appear."""
        rows = self._q("SELECT id, kind, path, first, last, subject, people, n, how FROM items WHERE client='' "
                       "ORDER BY last DESC LIMIT ?", (limit,))
        items = []
        for key, kind, path, first, last, subj, people, n, how in rows:
            try:
                text = open(path, encoding="utf-8").read().split("---\n", 2)[-1]
            except OSError:
                continue
            ppl = (people or "").split(", ")
            items.append({"key": key, "kind": kind, "path": path, "first": first, "last": last, "subject": subj or "",
                          "people": ppl, "n": n, "ext": self.external(ppl), "text": text.lstrip("\n"),
                          "head": f"{kind.upper()} subject: {subj} | people: {', '.join(self.external(ppl))[:300]}",
                          "peek": text[:300]})
        cls = self.classify(items)
        moved = {}
        for it in items:
            client, how = cls.get(it["key"], ("", ""))
            if client:
                self._write(it["key"], it["kind"], client, how, it["first"], it["last"], it["subject"], it["people"],
                            it["n"], it["text"], it["first"])
                moved[client] = moved.get(client, 0) + 1
            else:
                self._q("UPDATE items SET how=? WHERE id=?", (how, it["key"]))
        for c in moved:
            self.rebuild_summary(c)
        return moved

    # ---------------------------------------------------------------- client STATUS.md (one living status per client)
    def _git_state(self, client):
        d = self.client_dir(client)
        repo = os.path.dirname(d) if os.path.basename(d) == CONTEXT_DIR else None
        if not repo or not os.path.isdir(os.path.join(repo, ".git")):
            return "(no repo folder found)"
        import subprocess

        def git(*a):
            try:
                return subprocess.run(["git", "-C", repo, *a], capture_output=True, text=True, timeout=30).stdout.strip()
            except Exception:
                return ""
        changed = [l for l in git("status", "--porcelain").splitlines() if not l.endswith("_context/")]
        ahead = git("rev-list", "--count", "@{u}..HEAD") or "?"
        return (f"branch {git('rev-parse', '--abbrev-ref', 'HEAD')}; {ahead} local commit(s) not pushed; "
                f"{len(changed)} changed/uncommitted file(s)" + (": " + ", ".join(l[3:] for l in changed[:8]) if changed else "")
                + "\nRecent commits:\n" + git("log", "-6", "--format=%cs %h %s"))

    def _tracker_state(self, client):
        if not self.repo_state:
            return ""
        try:
            return self.repo_state(client) or ""
        except Exception:
            return ""

    def rebuild_status(self, client):
        d = self.client_dir(client)
        sp = os.path.join(d, "SUMMARY.md")
        brief = open(sp, encoding="utf-8").read()[:8000] if os.path.exists(sp) else "(no brief yet)"
        extra = ""
        if self.status_inputs:
            try:
                extra = self.status_inputs(client) or ""
            except Exception as ex:
                extra = f"(dashboard data unavailable: {type(ex).__name__})"
        text = self.llm.chat(
            f"Write the one-page working STATUS for client '{client}' for the consultant who does the work. Max "
            f"{STATUS_WORDS} words, sections: Now (one line); Client asked / we owe (owner, due); Waiting on the client; "
            "Built but NOT deployed (from the repo state: unpushed commits, uncommitted files) vs deployed; Recent "
            "deploy problems; Open questions (only real ones); Next step. Cite brief file names in brackets where the "
            "brief does. Facts only from the inputs. Plain markdown, no preamble.",
            f"CLIENT BRIEF (from emails + meetings):\n{brief}\n\nDASHBOARD (tasks, deploys, drafts):\n{extra[:8000]}"
            f"\n\nREPO STATE:\n{self._git_state(client)}\n{self._tracker_state(client)}", max_tokens=3500, kind=MODEL_KIND)
        text = str(text).strip()
        if len(text) < 80:
            self.set_meta(f"status_error:{client}", "empty answer")
            return False
        with open(os.path.join(d, "STATUS.md"), "w", encoding="utf-8") as f:
            f.write(f"# {client} - STATUS\n\nRebuilt {_d(_now_ms())} by the tower from the client brief, tasks, deploys "
                    f"and the repo. Check the cited files before acting.\n\n" + redact(re.sub(r"^#\s.*\n", "", text, count=1)) + "\n")
        self.set_meta(f"status_at:{client}", _now_ms())
        self.set_meta(f"status_error:{client}", "")
        return True

    def rebuild_statuses(self):
        for (c,) in self._q("SELECT DISTINCT client FROM items WHERE client != ''"):
            try:
                self.rebuild_status(c)
            except Exception as ex:
                self.set_meta(f"status_error:{c}", f"{type(ex).__name__}: {ex}"[:200])
        self.set_meta("status_day", time.strftime("%Y-%m-%d"))

    # ---------------------------------------------------------------- runs
    def run_range(self, start, end, summaries=True):
        """Archive mail + meetings between two unix times; rebuild the summaries of clients that changed
        (summaries=False: only collect them - the backfill rebuilds each client once at the end)."""
        errs, changed, n_mail, n_meet = [], set(), 0, 0
        if os.path.exists(os.path.join(self.here, aws_intake.GMAIL_TOKEN_FILE)):
            try:
                n_mail, ch = self.archive_mail(aws_intake.gmail_session(self.here), start, end)
                changed |= ch
            except Exception as ex:
                errs.append(f"gmail: {type(ex).__name__}: {ex}"[:300])
        if self.ff_key:
            try:
                n_meet, ch = self.archive_meetings(start, end)
                changed |= ch
            except Exception as ex:
                errs.append(f"fireflies: {type(ex).__name__}: {ex}"[:300])
        if summaries:
            for c in sorted(x for x in changed if x):
                self.rebuild_summary(c)
        return {"emails": n_mail, "meetings": n_meet, "clients": sorted(x for x in changed if x), "errors": errs}

    def run_now(self, hours=None):
        if self.busy:
            return {"error": "already running"}
        self.busy = True
        try:
            now = int(time.time())
            last = int(self.meta("last_end", 0) or 0)
            start = now - int(hours * 3600) if hours else (last - OVERLAP_HOURS * 3600 if last else now - 86400)
            self.progress = f"archiving since {_d(start * 1000)}"
            r = self.run_range(start, now)
            if not r["errors"]:
                self.set_meta("last_end", now)
            self.set_meta("last_run", json.dumps({"at": _now_ms(), **r}))
            if self.after_run:
                try:
                    self.after_run()
                except Exception as ex:
                    self.last_error = f"after_run: {type(ex).__name__}: {ex}"[:300]
            self.last_error = "; ".join(r["errors"]) or None
            if r["errors"]:
                self.event("warning", "context", "archive", self.last_error)
            return r
        finally:
            self.busy, self.progress = False, ""

    def backfill(self, days):
        self.busy = True
        try:
            end = int(time.time())
            start = end - days * 86400
            t = int(self.meta("backfill_pos", start) or start)
            while t < end:
                t2 = min(end, t + BACKFILL_STEP_DAYS * 86400)
                self.progress = f"backfill {_d(t * 1000)[:10]} -> {_d(t2 * 1000)[:10]}"
                r = self.run_range(t, t2, summaries=False)
                pending = set(json.loads(self.meta("backfill_clients", "[]"))) | set(r["clients"])
                self.set_meta("backfill_clients", json.dumps(sorted(pending)))
                if r["errors"]:
                    self.last_error = "backfill: " + "; ".join(r["errors"])
                    return False
                t = t2
                self.set_meta("backfill_pos", t)
            for c in json.loads(self.meta("backfill_clients", "[]")):
                self.progress = f"backfill: writing the {c} brief"
                self.rebuild_summary(c)
            self.set_meta("backfill_done", days)
            self.set_meta("last_end", end)
            return True
        finally:
            self.busy, self.progress = False, ""

    def prune(self):
        if self.retention_days <= 0:
            return 0
        cut = _now_ms() - self.retention_days * 86_400_000
        rows = self._q("SELECT id, path FROM items WHERE last < ?", (cut,))
        for key, path in rows:
            try:
                os.remove(path)
            except OSError:
                pass
            self._q("DELETE FROM items WHERE id=?", (key,))
        return len(rows)

    def run(self):
        if not self.enabled:
            return
        time.sleep(150)
        while True:
            try:
                if self.backfill_days and self.meta("backfill_done") is None:
                    self.backfill(self.backfill_days)
                else:
                    self.run_now()
                if time.strftime("%H") == "03":
                    self.prune()
                if self.meta("backfill_done") is not None:
                    learned = self.learn_rules()
                    if learned or self.meta("refile_v2") is None:
                        self.progress = "re-filing unsorted mail"
                        moved = self.refile_unsorted()
                        self.set_meta("refile_v2", json.dumps({"at": _now_ms(), "moved": moved, "learned": learned}))
                        self.progress = ""
                if self.meta("backfill_done") is not None and time.strftime("%H:%M") >= STATUS_AT \
                        and self.meta("status_day") != time.strftime("%Y-%m-%d"):
                    self.rebuild_statuses()
            except Exception as ex:
                self.last_error = f"{type(ex).__name__}: {ex}"[:300]
                self.event("error", "context", "archive", self.last_error)
            time.sleep(EVERY_MINUTES * 60)

    # ---------------------------------------------------------------- reading (API / connector)
    def status(self):
        per = self._q("SELECT client, kind, COUNT(*), MAX(last) FROM items GROUP BY client, kind")
        out = {}
        for c, k, n, last in per:
            o = out.setdefault(c or "(unsorted)", {"client": c or "(unsorted)", "emails": 0, "meetings": 0, "newest": 0})
            o["emails" if k == "email" else "meetings"] += n
            o["newest"] = max(o["newest"], last or 0)
        for c in out:
            if c != "(unsorted)":
                out[c]["dir"] = self.client_dir(c)
                out[c]["summary_stale"] = self.meta(f"summary_stale:{c}") or ""
        lr = self.meta("last_run")
        return {"enabled": self.enabled, "busy": self.busy, "progress": self.progress, "last_error": self.last_error,
                "backfill_done": self.meta("backfill_done"), "last_run": json.loads(lr) if lr else None,
                "root": self.root, "clients": sorted(out.values(), key=lambda x: -x["newest"]),
                "rules": len(self._q("SELECT 1 FROM rules")), "skipped_threads": len(self.skipped),
                "skipped_last": self.skipped[-3:]}

    def unsorted(self, limit=50):
        return [{"id": r[0], "kind": r[1], "why": r[2], "last": r[3], "subject": r[4], "people": r[5]}
                for r in self._q("SELECT id, kind, how, last, subject, people FROM items WHERE client='' "
                                 "ORDER BY last DESC LIMIT ?", (limit,))]

    def move(self, key, client, learn=True):
        r = self._q("SELECT kind, path, first, last, subject, people, n FROM items WHERE id=?", (key,))
        if not r:
            return {"error": f"unknown id {key}"}
        if client not in self.clients():
            return {"error": f"unknown client {client!r}; known: {', '.join(self.clients())}"}
        kind, path, first, last, subject, people, n = r[0]
        try:
            text = open(path, encoding="utf-8").read().split("---\n", 2)[-1]
        except OSError:
            return {"error": "archived file is missing - it will be archived again on the next run"}
        self._write(key, kind, client, "moved by you", first, last, subject, people.split(", "), n, text.lstrip("\n"), first)
        learned = []
        if learn:
            for a in self.external(people.split(", ")):
                dom = a.split("@")[-1]
                generic = dom in ("gmail.com", "outlook.com", "hotmail.com", "yahoo.com", "icloud.com", "live.com")
                pat = a if generic else dom
                self._q("INSERT OR REPLACE INTO rules VALUES(?,?,?,?)", (pat, client, "moved", _now_ms()))
                learned.append(pat)
        self.rebuild_summary(client)
        return {"ok": True, "client": client, "learned": sorted(set(learned))}

    def purge(self, client, confirm):
        if not client or confirm != client:
            return {"error": "pass confirm=<the client name> to delete that client's archive"}
        d = self.client_dir(client)
        rows = self._q("SELECT id FROM items WHERE client=?", (client,))
        for sub in ("mail", "meetings", "attachments"):
            shutil.rmtree(os.path.join(d, sub), ignore_errors=True)
        try:
            os.remove(os.path.join(d, "SUMMARY.md"))
        except OSError:
            pass
        self._q("DELETE FROM items WHERE client=?", (client,))
        self._q("DELETE FROM rules WHERE client=?", (client,))
        return {"ok": True, "deleted_items": len(rows), "note": "rules for this client removed too; config rules come back on restart"}

    def read_file(self, client, name, max_chars=20000):
        rows = self._q("SELECT path FROM items WHERE client=?", (client,))
        p = next((r[0] for r in rows if os.path.basename(r[0]) == name or name in os.path.basename(r[0])), None)
        if name in ("SUMMARY.md", "STATUS.md"):
            p = os.path.join(self.client_dir(client), name)
        if not p or not os.path.exists(p):
            return {"error": f"no file {name!r} for {client}"}
        t = open(p, encoding="utf-8").read()
        return {"name": os.path.basename(p), "chars": len(t), "text": t[:max_chars],
                "cut": len(t) > max_chars}

    def ask_docs(self, client, question):
        """SUMMARY.md + the most relevant files for a question -> docs for the tower's reader, plus meta."""
        d = self.client_dir(client)
        rows = self._q("SELECT kind, path, last, subject, people FROM items WHERE client=? ORDER BY last DESC", (client,))
        words = [w for w in re.findall(r"[a-z0-9]{3,}", question.lower()) if w not in
                 ("the", "and", "for", "what", "with", "did", "does", "about", "from", "that", "this", "have", "when")]
        scored = []
        for i, (kind, path, last, subj, people) in enumerate(rows):
            try:
                text = open(path, encoding="utf-8").read()
            except OSError:
                continue
            low = text.lower()
            score = sum(3 * (w in (subj or "").lower()) + min(5, low.count(w)) for w in words) + max(0, 3 - i * 0.1)
            scored.append((score, path, text))
        scored.sort(key=lambda x: -x[0])
        docs = []
        for fn in ("STATUS.md", "SUMMARY.md"):
            sp = os.path.join(d, fn)
            if os.path.exists(sp):
                docs.append({"name": fn, "text": open(sp, encoding="utf-8").read()})
        for _, path, text in scored[:ASK_MAX_FILES]:
            docs.append({"name": os.path.basename(path), "text": text[:ASK_FILE_CHARS]})
        return docs, {"as_of": _d(rows[0][2]) if rows else None, "items": len(rows),
                      "stale": self.meta(f"summary_stale:{client}") or "", "files": [x["name"] for x in docs]}
