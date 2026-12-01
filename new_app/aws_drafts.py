"""
Client message drafts with a history check.

Every draft (email or Slack) is checked against what the client already told you - their archived emails and
meeting transcripts (aws_context) - before you see it:
  1. the tower's model lists the draft's questions, assumptions and planned items;
  2. it searches the client's archive and SUMMARY.md for each one;
  3. each item becomes: ANSWERED (with the file + an exact quote), CONFLICT (history says something different) or
     GAP (nothing found). A claimed answer whose quote can't be found word-for-word in the archive counts as a GAP.
  4. answered questions are dropped from the draft (or turned into a short confirmation with the date the client said
     it); only real gaps stay as questions; conflicts are flagged to you, not sent to the client.
Email drafts go to Gmail drafts (never sent - needs the Gmail "create drafts" permission: GMAIL_SIGN_IN once in
deploy_tower.py); Slack drafts stay on the dashboard's Drafts tab to copy. Every draft is also on the Drafts tab.
history_check() alone is what Claude calls before asking a client anything or starting a new feature.
"""
import base64
import email.utils
import json
import os
import re
import threading
import time
import uuid
from email.mime.text import MIMEText

import aws_intake

# ------------------------------------------------------------------ settings
MODEL_KIND = "draft"                 # someone is waiting -> cloud model
CHECK_MAX_ITEMS = 15                 # questions / assumptions checked per draft
CHECK_FILES = 10                     # archive files searched per check (besides SUMMARY.md)
SNIPPET_WINDOW = 500                 # characters around each keyword hit
FILE_SNIPPET_CHARS = 3000            # per file
CHECK_INPUT_CHARS = 45_000           # all snippets together
EXAMPLES = 3                         # your own past emails to this client, used for tone
EXAMPLE_CHARS = 1200
THREAD_CHARS = 8000                  # the thread being answered
COMPOSE_SCOPE = "https://www.googleapis.com/auth/gmail.compose"
GMAIL_DRAFTS = True                  # False = email drafts stay on the dashboard only
NOTE_SOURCES = ("deploy_verdicts",)  # notes to the user (not client mail): never used to learn his voice
KEEP_DAYS = 60                       # drafts marked sent / dismissed are deleted after this

STOP = set("the and for with that this from have what when will would could should about your our you are was were "
           "can not but any all has had its it's they them their there here into also just like need needs please "
           "thanks thank hi hello let know".split())


def _now_ms():
    return int(time.time() * 1000)


def _norm(s):
    return re.sub(r"\s+", " ", s or "").strip().lower()


def _json(ans):
    if isinstance(ans, dict):
        return ans
    m = re.search(r"\{.*\}", ans or "", re.S)
    try:
        return json.loads(m.group(0)) if m else {}
    except ValueError:
        return {}


class Drafts:
    def __init__(self, llm, archive, here, event=lambda *a: None, tasks=None):
        self.llm, self.archive, self.here, self.event, self.tasks = llm, archive, here, event, tasks
        self.db, self.lock = archive.db, archive.lock
        with self.lock:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS drafts(id INTEGER PRIMARY KEY AUTOINCREMENT, created INTEGER, updated INTEGER,
                    client TEXT, channel TEXT, to_addr TEXT, cc TEXT, subject TEXT, thread_id TEXT, intent TEXT,
                    original TEXT, body TEXT, report TEXT, status TEXT, gmail_draft_id TEXT, source TEXT, ref TEXT,
                    error TEXT);""")
            self.db.commit()
        self.jobs = {}

    # ---------------------------------------------------------------- small helpers
    def _q(self, sql, p=()):
        with self.lock:
            cur = self.db.execute(sql, p)
            self.db.commit()
            return cur

    def _row(self, did):
        cur = self._q("SELECT * FROM drafts WHERE id=?", (did,))
        r = cur.fetchone()
        if not r:
            return None
        d = dict(zip([c[0] for c in cur.description], r))
        d["report"] = json.loads(d["report"] or "{}")
        return d

    def _set(self, did, **kw):
        kw["updated"] = _now_ms()
        if "report" in kw and not isinstance(kw["report"], str):
            kw["report"] = json.dumps(kw["report"])
        self._q(f"UPDATE drafts SET {', '.join(k + '=?' for k in kw)} WHERE id=?", (*kw.values(), did))

    def gmail_can_draft(self):
        try:
            tok = json.load(open(os.path.join(self.here, aws_intake.GMAIL_TOKEN_FILE), encoding="utf-8"))
            sc = tok.get("scopes") or tok.get("scope") or []
            return COMPOSE_SCOPE in (sc if isinstance(sc, list) else sc.split())
        except (OSError, ValueError):
            return False

    # ---------------------------------------------------------------- archive search
    def _files(self, client):
        with self.archive.lock:
            return self.archive.db.execute("SELECT kind, path, last, subject FROM items WHERE client=? ORDER BY last DESC",
                                           (client,)).fetchall()

    @staticmethod
    def _words(text):
        return [w for w in dict.fromkeys(re.findall(r"[a-z0-9][a-z0-9_.-]{2,}", text.lower())) if w not in STOP]

    def evidence(self, client, text):
        """Snippets of the client's archive that mention the words in text -> [(file name, snippet)], newest first."""
        words = self._words(text)[:60]
        scored = []
        for i, (kind, path, last, subj) in enumerate(self._files(client)):
            try:
                body = open(path, encoding="utf-8").read()
            except OSError:
                continue
            low = body.lower()
            score = sum(min(4, low.count(w)) for w in words) + max(0, 2 - i * 0.05)
            if score > 2:
                scored.append((score, path, body, low))
        scored.sort(key=lambda x: -x[0])
        out, total = [], 0
        sp = os.path.join(self.archive.client_dir(client), "SUMMARY.md")
        if os.path.exists(sp):
            s = open(sp, encoding="utf-8").read()[:6000]
            out.append(("SUMMARY.md", s))
            total += len(s)
        for _, path, body, low in scored[:CHECK_FILES]:
            spans = []
            for w in words:
                for m in re.finditer(re.escape(w), low):
                    spans.append((max(0, m.start() - SNIPPET_WINDOW // 2), m.end() + SNIPPET_WINDOW // 2))
                    if len(spans) > 40:
                        break
            spans.sort()
            merged = []
            for a, b in spans:
                if merged and a <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
                else:
                    merged.append((a, b))
            head = body.split("---\n", 2)[1][:400] if body.startswith("---") else ""
            snip = head + "\n...\n" + "\n...\n".join(body[a:b] for a, b in merged)
            snip = snip[:FILE_SNIPPET_CHARS]
            if total + len(snip) > CHECK_INPUT_CHARS:
                break
            out.append((os.path.basename(path), snip))
            total += len(snip)
        return out

    # ---------------------------------------------------------------- the history check
    def history_check(self, client, text):
        """-> {"answered": [...], "conflicts": [...], "gaps": [...], "items": n, "files": [...], "as_of": ...}"""
        known = self.archive.clients()
        if client not in known:
            return {"error": f"unknown client {client!r}", "answered": [], "conflicts": [], "gaps": []}
        ex = _json(self.llm.chat(
            "List what this message or plan asks the client, assumes about the client's setup or wishes, or plans to "
            f"build. Max {CHECK_MAX_ITEMS} short items, each self-contained. JSON "
            '{"items":[{"kind":"question|assumption|plan","text":"..."}]}',
            text[:12000], as_json=True, max_tokens=2500, kind=MODEL_KIND))
        items = [i for i in (ex.get("items") or []) if isinstance(i, dict) and str(i.get("text") or "").strip()][:CHECK_MAX_ITEMS]
        files = self._files(client)
        as_of = time.strftime("%Y-%m-%d", time.localtime(files[0][2] / 1000)) if files else None
        if not items:
            return {"answered": [], "conflicts": [], "gaps": [], "items": 0, "files": [], "as_of": as_of}
        ev = self.evidence(client, text + "\n" + "\n".join(i["text"] for i in items))
        if not ev:
            return {"answered": [], "conflicts": [], "gaps": [i["text"] for i in items], "items": len(items),
                    "files": [], "as_of": as_of, "note": "nothing archived for this client yet - every item is a gap"}
        block = "\n\n".join(f"=== FILE {n} ===\n{s}" for n, s in ev)
        listing = "\n".join(f"[{k}] ({i.get('kind')}) {i['text']}" for k, i in enumerate(items, 1))
        res = _json(self.llm.chat(
            "You check a draft against what a client already said in emails and meetings (the FILES). For each ITEM: "
            "ANSWERED = the files already answer or settle it; CONFLICT = the files say something different from the item; "
            "GAP = the files don't settle it. Only use the files. For ANSWERED / CONFLICT give the file name, the answer in "
            "one sentence, the date if shown, and a quote copied WORD FOR WORD from the file (max 200 characters). "
            'JSON {"results":[{"n":1,"status":"answered|conflict|gap","answer":"","file":"","date":"","quote":""}]}',
            f"ITEMS:\n{listing}\n\nFILES:\n{block}", as_json=True, max_tokens=4000, kind=MODEL_KIND))
        texts = {n: _norm(s) for n, s in ev}
        out = {"answered": [], "conflicts": [], "gaps": [], "new": [], "unverified": [], "items": len(items),
               "files": [n for n, _ in ev], "as_of": as_of}
        seen = set()
        for r in res.get("results") or []:
            try:
                n = int(r.get("n"))
                it = items[n - 1]
            except (TypeError, ValueError, IndexError):
                continue
            seen.add(n)
            st = str(r.get("status") or "gap").lower()
            q = _norm(r.get("quote"))
            src = str(r.get("file") or "")
            ok = bool(q) and len(q) >= 12 and (q in texts.get(src, "") or any(q in t for t in texts.values()))
            rec = {"item": it["text"], "kind": it.get("kind"), "answer": str(r.get("answer") or "")[:400],
                   "file": src, "date": str(r.get("date") or ""), "quote": str(r.get("quote") or "")[:240]}
            plan = it.get("kind") == "plan"                     # our own plans/next steps: "new", not a question
            if st in ("answered", "conflict") and ok:
                out["answered" if st == "answered" else "conflicts"].append(rec)
            elif st in ("answered", "conflict"):
                out["unverified"].append(rec)                   # claimed, but the quote isn't in the archive
                out["new" if plan else "gaps"].append(it["text"])
            else:
                out["new" if plan else "gaps"].append(it["text"])
        for k, i in enumerate(items, 1):
            if k not in seen:
                out["new" if i.get("kind") == "plan" else "gaps"].append(i["text"])
        return out

    def start_check(self, client, text):
        jid = uuid.uuid4().hex[:10]
        self.jobs[jid] = {"id": jid, "status": "running", "started": time.time()}

        def work():
            try:
                self.jobs[jid].update(status="done", result=self.history_check(client, text))
            except Exception as ex:
                self.jobs[jid].update(status="error", error=f"{type(ex).__name__}: {ex}"[:300])
        threading.Thread(target=work, daemon=True).start()
        return jid

    # ---------------------------------------------------------------- drafting
    def _thread_text(self, thread_id):
        if not thread_id:
            return ""
        with self.archive.lock:
            r = self.archive.db.execute("SELECT path FROM items WHERE id=?", (f"gmail-thread:{thread_id}",)).fetchone()
        try:
            return open(r[0], encoding="utf-8").read()[-THREAD_CHARS:] if r else ""
        except OSError:
            return ""

    def _examples(self, client, text):
        """Your own past messages to this client (or anyone, if none), closest in wording first."""
        own = self.archive.owner
        words = self._words(text)[:40]
        cands = []
        rows = [r for r in self._files(client) if r[0] == "email"][:150]
        for kind, path, last, subj in rows:
            try:
                body = open(path, encoding="utf-8").read()
            except OSError:
                continue
            for part in re.split(r"\n## ", body)[1:]:
                head, _, msg = part.partition("\n")
                if own and own in head.lower().split("| to:")[0]:
                    msg = msg.strip()
                    if 80 < len(msg):
                        low = msg.lower()
                        cands.append((sum(1 for w in words if w in low), msg[:EXAMPLE_CHARS]))
        cands.sort(key=lambda x: -x[0])
        return [m for _, m in cands[:EXAMPLES]]

    def _write(self, d, ctx_thread, examples, summary):
        chan = "a Slack message (short, no greeting line, no sign-off)" if d["channel"] == "slack" else "an email body (no subject line)"
        return self.llm.chat(
            f"You write {chan} for the user (an integration consultant) to his client '{d['client']}'. Write it the way "
            "he writes - follow HIS STYLE GUIDE and copy the tone, length, greeting and sign-off of HIS PAST MESSAGES. "
            "Use the client brief and the thread for facts; never invent dates, numbers or status. Ask a question only "
            "if the facts don't answer it. Plain text, ready to paste.\n\nHIS STYLE GUIDE:\n" + (self.voice_text() or "(not built yet)"),
            f"WHAT TO SAY:\n{d['intent']}\n\nCLIENT BRIEF:\n{summary[:5000]}\n\nTHREAD BEING ANSWERED:\n{ctx_thread or '(new message)'}"
            "\n\nHIS PAST MESSAGES:\n" + "\n---\n".join(examples or ["(none archived yet)"]),
            max_tokens=3000, kind=MODEL_KIND)

    def _revise(self, d, draft, rep, examples):
        notes = []
        for a in rep["answered"]:
            notes.append(f"- ALREADY ANSWERED by the client ({a['date'] or a['file']}): {a['item']} -> {a['answer']}")
        for c in rep["conflicts"]:
            notes.append(f"- CONFLICTS with history ({c['date'] or c['file']}): {c['item']} -> history says: {c['answer']}")
        return self.llm.chat(
            "Revise this draft. Remove every question the client already answered; where it helps, replace it with one "
            "short confirmation of what they told us (\"As you mentioned on <date>, ...\"). For conflicts, do NOT argue "
            "in the message: write the draft consistent with what the client said and keep only the real open questions. "
            "Keep the writer's tone, length and sign-off (style guide below). Return only the revised message.\n\n"
            "STYLE GUIDE:\n" + (self.voice_text() or "(not built yet)"),
            f"DRAFT:\n{draft}\n\nFINDINGS:\n" + "\n".join(notes) + "\n\nREAL OPEN QUESTIONS (keep these):\n"
            + "\n".join(f"- {g}" for g in rep["gaps"]) + "\n\nHIS PAST MESSAGES (tone):\n" + "\n---\n".join(examples[:2]),
            max_tokens=3000, kind=MODEL_KIND)

    def create(self, client, channel="email", intent="", to="", cc="", subject="", thread_id="", text="",
               source="manual", ref=""):
        channel = "slack" if str(channel).lower().startswith("slack") else "email"
        cur = self._q("INSERT INTO drafts(created, updated, client, channel, to_addr, cc, subject, thread_id, intent, "
                      "original, body, report, status, source, ref) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (_now_ms(), _now_ms(), client, channel, to, cc, subject, thread_id, intent[:4000], text, "", "{}",
                       "working", source, ref))
        did = cur.lastrowid
        threading.Thread(target=self._work, args=(did,), daemon=True, name=f"draft-{did}").start()
        return did

    def _work(self, did):
        d = self._row(did)
        try:
            thread = self._thread_text(d["thread_id"])
            summ = ""
            if d["client"] in self.archive.clients():
                sp = os.path.join(self.archive.client_dir(d["client"]), "SUMMARY.md")
                summ = open(sp, encoding="utf-8").read() if os.path.exists(sp) else ""
            examples = self._examples(d["client"], (d["intent"] or "") + " " + (d["original"] or ""))
            draft = (d["original"] or "").strip() or str(self._write(d, thread, examples, summ)).strip()
            rep = self.history_check(d["client"], draft) if d["client"] in self.archive.clients() else \
                {"answered": [], "conflicts": [], "gaps": [], "note": "no client set - history not checked"}
            body = draft
            if rep.get("answered") or rep.get("conflicts"):
                body = str(self._revise(d, draft, rep, examples)).strip() or draft
            self._set(did, original=draft, body=body, report=rep, status="ready")
            if d["channel"] == "email" and GMAIL_DRAFTS:
                self.to_gmail(did)
        except Exception as ex:
            self._set(did, status="error", error=f"{type(ex).__name__}: {ex}"[:500])
            self.event("warning", "drafts", "draft", f"draft {did}: {type(ex).__name__}: {ex}"[:300])

    # ---------------------------------------------------------------- Gmail (drafts only - never sends)
    def to_gmail(self, did):
        d = self._row(did)
        if not self.gmail_can_draft():
            self._set(did, error="Gmail drafts need the 'create drafts' permission: set GMAIL_SIGN_IN = True in "
                                 "deploy_tower.py once and allow it. The draft is on the Drafts tab meanwhile.")
            return None
        sess = aws_intake.gmail_session(self.here)
        to, cc, subject, headers = d["to_addr"], d["cc"], d["subject"], {}
        if d["thread_id"]:
            r = sess.get(f"{aws_intake.GMAIL_API}/threads/{d['thread_id']}",
                         params={"format": "metadata", "metadataHeaders": ["Message-ID", "Subject", "From", "To", "Cc", "Reply-To"]},
                         timeout=60)
            r.raise_for_status()
            msgs = r.json().get("messages") or []
            if msgs:
                last = msgs[-1]
                h = {x["name"].lower(): x["value"] for x in last.get("payload", {}).get("headers", [])}
                own = self.archive.owner
                if not to:
                    frm = h.get("reply-to") or h.get("from", "")
                    to = frm if own not in frm.lower() else h.get("to", "")
                if not cc and h.get("cc"):
                    cc = ", ".join(a for a in h["cc"].split(",") if own not in a.lower())
                subject = subject or h.get("subject", "")
                if subject and not subject.lower().startswith("re:"):
                    subject = "Re: " + subject
                if h.get("message-id"):
                    headers = {"In-Reply-To": h["message-id"], "References": h["message-id"]}
        msg = MIMEText(d["body"], "plain", "utf-8")
        if to:
            msg["To"] = to
        if cc:
            msg["Cc"] = cc
        msg["Subject"] = subject or (d["intent"] or "")[:80]
        msg["Date"] = email.utils.formatdate(localtime=True)
        for k, v in headers.items():
            msg[k] = v
        payload = {"message": {"raw": base64.urlsafe_b64encode(msg.as_bytes()).decode()}}
        if d["thread_id"]:
            payload["message"]["threadId"] = d["thread_id"]
        if d["gmail_draft_id"]:
            r = sess.put(f"{aws_intake.GMAIL_API}/drafts/{d['gmail_draft_id']}", json=payload, timeout=60)
        else:
            r = sess.post(f"{aws_intake.GMAIL_API}/drafts", json=payload, timeout=60)
        r.raise_for_status()
        gid = r.json().get("id")
        self._set(did, gmail_draft_id=gid, to_addr=to, cc=cc, subject=msg["Subject"], error="")
        return gid

    def note_to_self(self, subject, body, source, ref):
        """A plain note to the user (deploy verdicts...): no model, no history check. Updates the 'ready' draft with
        the same source + ref, else makes a new one; Gmail draft addressed to him - never sent."""
        own = self.archive.owner
        r = self._q("SELECT id FROM drafts WHERE source=? AND ref=? AND status='ready' ORDER BY id DESC LIMIT 1",
                    (source, ref)).fetchone()
        if r:
            did = r[0]
            self._set(did, subject=subject, body=body, original=body)
        else:
            did = self._q("INSERT INTO drafts(created, updated, client, channel, to_addr, cc, subject, thread_id, intent, "
                          "original, body, report, status, source, ref) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (_now_ms(), _now_ms(), "", "email", own, "", subject, "", subject, body, body,
                           json.dumps({"note": "note to you from the tower - not history-checked"}), "ready", source,
                           ref)).lastrowid
        if GMAIL_DRAFTS and own:
            try:
                self.to_gmail(did)
            except Exception as ex:
                if self._row(did)["gmail_draft_id"]:        # deleted / sent in Gmail meanwhile: make a new one
                    self._set(did, gmail_draft_id="")
                    try:
                        self.to_gmail(did)
                    except Exception as ex2:
                        self._set(did, error=f"Gmail: {type(ex2).__name__}: {ex2}"[:300])
                else:
                    self._set(did, error=f"Gmail: {type(ex).__name__}: {ex}"[:300])
        return did

    # ---------------------------------------------------------------- reading / updating
    def list(self, status="", client="", limit=50):
        sql, p = "SELECT id FROM drafts WHERE 1=1", []
        if status:
            sql += f" AND status IN ({','.join('?' * len(status.split(',')))})"
            p += status.split(",")
        if client:
            sql += " AND client=?"
            p.append(client)
        ids = [r[0] for r in self._q(sql + " ORDER BY id DESC LIMIT ?", (*p, limit)).fetchall()]
        return [self._row(i) for i in ids]

    def counts(self):
        return dict(self._q("SELECT status, COUNT(*) FROM drafts GROUP BY status").fetchall())

    def update(self, did, status=None, body=None):
        d = self._row(did)
        if not d:
            return {"error": f"no draft {did}"}
        kw = {}
        if status in ("ready", "sent", "dismissed"):
            kw["status"] = status
        if body is not None:
            kw["body"] = body
            self.learn_edit(did, body, "edited on the dashboard")
        if kw:
            self._set(did, **kw)
        if body is not None and d["channel"] == "email" and d["gmail_draft_id"] and GMAIL_DRAFTS:
            try:
                self.to_gmail(did)
            except Exception as ex:
                self._set(did, error=f"Gmail update failed: {type(ex).__name__}: {ex}"[:300])
        return self._row(did)

    def prune(self):
        self._q("DELETE FROM drafts WHERE status IN ('sent','dismissed') AND updated < ?", (_now_ms() - KEEP_DAYS * 86_400_000,))


# ====================================================================== voice profile + learning + meeting follow-up
VOICE_FILE = "voice.md"              # next to the dashboard (git-ignored): how the user writes, rebuilt from sent mail
VOICE_SENT_MESSAGES = 120            # newest sent messages read for the profile
VOICE_INPUT_CHARS = 60_000
VOICE_REBUILD_DAYS = 7               # rebuild weekly ...
VOICE_REBUILD_EDITS = 8              # ... or after this many new draft -> sent edits
VOICE_PROMPT_CHARS = 4000            # profile text given to each draft
OWNER_NAMES = ["Jimmy"]              # how meeting notes name the user (action items under these names become his tasks)
MEETING_FOLLOWUP_HOURS = 48          # only meetings this recent get a follow-up pack (never during the backfill)


def _owner_sent_parts(archive, limit):
    """The user's own sent messages from the archive, newest first: [(at_text, to, body)]."""
    own = archive.owner
    with archive.lock:
        rows = archive.db.execute("SELECT path FROM items WHERE kind='email' ORDER BY last DESC LIMIT 400").fetchall()
    out = []
    for (path,) in rows:
        try:
            body = open(path, encoding="utf-8").read()
        except OSError:
            continue
        for part in re.split(r"\n## ", body)[1:]:
            head, _, msg = part.partition("\n")
            frm, _, rest = head.partition("| To:")
            if own and own in frm.lower():
                msg = msg.split("\nAttachments:")[0].strip()
                if len(msg) > 80:
                    out.append((head[:16], rest.strip()[:120], msg[:1500]))
    out.sort(key=lambda x: x[0], reverse=True)
    return out[:limit]


def _install_voice(cls):
    def voice_path(self):
        return os.path.join(self.here, VOICE_FILE)

    def voice_text(self):
        try:
            return open(self.voice_path(), encoding="utf-8").read()[:VOICE_PROMPT_CHARS]
        except OSError:
            return ""

    def _edits_table(self):
        with self.lock:
            self.db.execute("CREATE TABLE IF NOT EXISTS draft_edits(id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER, "
                            "draft_id INTEGER, client TEXT, channel TEXT, drafted TEXT, sent TEXT, how TEXT)")
            self.db.commit()

    def learn_edit(self, did, sent, how):
        """Remember what the user changed between the draft and what he actually sent / saved."""
        d = self._row(did)
        if not d or not sent or _norm(sent) == _norm(d["body"]) or d.get("source") in NOTE_SOURCES:
            return False
        self._edits_table()
        if self._q("SELECT 1 FROM draft_edits WHERE draft_id=? AND how=?", (did, how)).fetchone():
            return False
        self._q("INSERT INTO draft_edits(at, draft_id, client, channel, drafted, sent, how) VALUES(?,?,?,?,?,?,?)",
                (_now_ms(), did, d["client"], d["channel"], d["body"][:4000], sent[:4000], how))
        return True

    def on_mail(self, key, client):
        """Archive saw a thread change: if it holds a reply by the user after one of our drafts for that thread,
        learn the edit and mark the draft sent."""
        tid = key.split(":", 1)[1]
        drafts = self._q("SELECT id, created FROM drafts WHERE thread_id=? AND status='ready'", (tid,)).fetchall()
        if not drafts:                                     # a new message (meeting notes...): match by subject
            with self.archive.lock:
                subj = (self.archive.db.execute("SELECT subject FROM items WHERE id=?", (key,)).fetchone() or [""])[0]
            if subj:
                drafts = self._q("SELECT id, created FROM drafts WHERE (thread_id='' OR thread_id IS NULL) AND "
                                 "status='ready' AND lower(subject)=lower(?)", (subj,)).fetchall()
                for did, _ in drafts:
                    self._set(did, thread_id=tid)
        if not drafts:
            return
        with self.archive.lock:
            r = self.archive.db.execute("SELECT path FROM items WHERE id=?", (key,)).fetchone()
        if not r:
            return
        own = self.archive.owner
        body = open(r[0], encoding="utf-8").read()
        mine = [p.partition("\n")[2].split("\nAttachments:")[0].strip()
                for p in re.split(r"\n## ", body)[1:] if own and own in p.partition("\n")[0].lower().split("| to:")[0]]
        if not mine:
            return
        for did, created in drafts:
            if self.learn_edit(did, mine[-1], "sent from Gmail"):
                self._set(did, status="sent")

    def build_voice(self):
        sent = _owner_sent_parts(self.archive, VOICE_SENT_MESSAGES)
        if len(sent) < 10:
            return {"error": f"only {len(sent)} sent messages archived yet - waiting for the backfill"}
        corpus, size = [], 0
        for at, to, msg in sent:
            piece = f"--- {at} to {to}\n{msg}\n"
            if size + len(piece) > VOICE_INPUT_CHARS:
                break
            corpus.append(piece)
            size += len(piece)
        self._edits_table()
        edits = self._q("SELECT drafted, sent FROM draft_edits ORDER BY id DESC LIMIT 25").fetchall()
        ed = "\n\n".join(f"DRAFT:\n{a[:1200]}\nWHAT HE SENT:\n{b[:1200]}" for a, b in edits)
        text = self.llm.chat(
            "Write a style guide for drafting emails and Slack messages exactly the way this person writes, from his "
            "own sent messages (and, if given, how he edited drafts before sending - those edits matter most). "
            "Sections: Overall voice; Greetings and sign-offs; Length and structure (when he uses lists/steps); "
            "By audience (client ops staff, client developers, vendors/support, his own team); How he handles "
            "delays, bad news, scope pushback and asking for things; Words and phrases he uses; Things he never does; "
            "Edits he makes to drafts. Concrete rules with short examples. Max 700 words. No names of people or clients.",
            "HIS SENT MESSAGES:\n" + "".join(corpus) + (f"\n\nHIS EDITS TO DRAFTS:\n{ed}" if ed else ""),
            max_tokens=4000, kind=MODEL_KIND)
        text = str(text).strip()
        if len(text) < 200:
            return {"error": "the model returned no profile"}
        with open(self.voice_path(), "w", encoding="utf-8") as f:
            f.write(f"# Voice profile (rebuilt {time.strftime('%Y-%m-%d %H:%M')} from {len(corpus)} sent messages"
                    f" and {len(edits)} draft edits)\n\n{text}\n")
        self.archive.set_meta("voice_built", _now_ms())
        self.archive.set_meta("voice_edits_at_build", self._q("SELECT COUNT(*) FROM draft_edits").fetchone()[0])
        return {"ok": True, "messages": len(corpus), "edits": len(edits)}

    def maybe_rebuild_voice(self):
        self._edits_table()
        built = int(self.archive.meta("voice_built", 0) or 0)
        n_edits = self._q("SELECT COUNT(*) FROM draft_edits").fetchone()[0]
        new_edits = n_edits - int(self.archive.meta("voice_edits_at_build", 0) or 0)
        if not os.path.exists(self.voice_path()) or _now_ms() - built > VOICE_REBUILD_DAYS * 86_400_000 \
                or new_edits >= VOICE_REBUILD_EDITS:
            r = self.build_voice()
            if r.get("error"):
                self.archive.set_meta("voice_error", r["error"])

    def on_meeting(self, key, client, t, people):
        """Fresh client meeting: the user's action items -> proposed tasks; notes email to the attendees -> draft."""
        at = int(t.get("date") or 0)
        if not client or _now_ms() - at > MEETING_FOLLOWUP_HOURS * 3_600_000:
            return
        if self._q("SELECT 1 FROM drafts WHERE ref=?", (key,)).fetchone():
            return
        s = t.get("summary") or {}
        ai = s.get("action_items") or ""
        ai = "\n".join(ai) if isinstance(ai, list) else str(ai)
        mine, who = [], ""
        for line in ai.splitlines():
            line = line.strip()
            m = re.match(r"^\*\*(.+?)\*\*$", line)
            if m:
                who = m.group(1)
                continue
            if line and any(n.lower() in who.lower() for n in OWNER_NAMES):
                mine.append(re.sub(r"^[-*\u2022]\s*", "", re.sub(r"\s*\(\d{1,2}:\d{2}(:\d{2})?\)\s*$", "", line)))
        title = t.get("title") or "meeting"
        day = time.strftime("%Y-%m-%d", time.localtime(at / 1000))
        if self.tasks and mine:
            self.tasks.add([{"title": m[:120], "request": f"From the {title} meeting on {day}: {m}", "client": client,
                             "source": "meeting", "status": "proposed", "priority": "normal",
                             "links": [t.get("transcript_url")] if t.get("transcript_url") else [],
                             "external_id": f"{key}#{i}"} for i, m in enumerate(mine, 1)])
        own_domains = self.archive.internal
        to = ", ".join(p for p in people if p and p.split("@")[-1] not in own_domains)
        intent = (f"Send the notes of today's '{title}' meeting ({day}) to the attendees: a short recap of what was "
                  f"decided, the action items grouped by owner (theirs and ours, with dates if given), and the next step. "
                  f"Use only the meeting summary below.\n\nSUMMARY:\n{s.get('overview') or ''}\n\nACTION ITEMS:\n{ai}")
        self.create(client, "email", intent, to=to, subject=f"Notes: {title} ({day})", source="meeting", ref=key)

    for f in (voice_path, voice_text, _edits_table, learn_edit, on_mail, build_voice, maybe_rebuild_voice, on_meeting):
        setattr(cls, f.__name__, f)


_install_voice(Drafts)
