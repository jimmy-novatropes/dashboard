"""
Waiting-on tracker: emails where the user wrote last and the other side owes something (a client review, an answer,
a vendor support ticket), plus dashboard tasks in status "waiting". After NUDGE_BUSINESS_DAYS business days without a
reply the tower drafts a short follow-up (history-checked, in the user's voice) as a Gmail draft - never sent.

Source: the client mail archive (aws_context, one file per thread). A thread counts when its last message is from the
user to someone outside, and that message asks for something (cloud model, cached per thread version). A reply from
them, or "not waiting" on the dashboard, takes it off the list.
"""
import json
import re
import threading
import time

# ------------------------------------------------------------------ settings
EVERY_MINUTES = 60
LOOKBACK_DAYS = 30                 # threads whose last message is older than this are left alone
NUDGE_BUSINESS_DAYS = 3            # Mon-Fri days without a reply before a nudge draft
NUDGE_DRAFTS = True                # False = list only, no drafts
NUDGE_DRAFTS_PER_DAY = 3
NUDGE_ONE_PER_CLIENT_DAY = True    # at most one nudge per client (or per vendor case) per day
NUDGE_VENDOR_TICKETS = False       # vendor support tickets: list only, no nudge draft
CASE_RX = re.compile(r"(?:case|ticket|request)\s*(?:#|no\.?|number)?\s*:?\s*([A-Z0-9-]{4,})", re.I)
MAX_NUDGES_PER_THREAD = 2          # after this many unanswered nudges the thread just stays on the list
VENDOR_DOMAINS = ("thryv.com", "keap.com", "stripe.com", "hubspot.com", "acap", "amazon.com", "aws.amazon.com",
                  "netsuite.com", "oracle.com", "zendesk.com", "atlassian", "gorgias.com", "pdfmonkey.io", "absorblms.com")
VENDOR_LOCALPARTS = ("support", "help", "tickets", "success", "care")
MODEL_KIND = "context"             # background: cloud model, cached per thread version
ASK_WORDS = re.compile(r"\?|\b(please|could you|can you|let me know|confirm|review|approve|test|send|share|check|"
                       r"when you get a chance|waiting|look forward|any update|feedback)\b", re.I)
CHECK_SYSTEM = (
    "You read the LAST email in a thread, written by the consultant to a client or vendor. Decide whether he is now "
    "waiting on them: a question to answer, something to review / test / approve, data, access or a file to send, a "
    "support ticket to resolve. Not waiting: thanks / FYI / he delivered something with no ask / he said he will do "
    "something himself next. Return JSON only: {\"waiting\": true|false, \"who\": \"name or company\", \"what\": \"what "
    "they owe, max 12 words\", \"kind\": \"client review\"|\"answer\"|\"access/data\"|\"vendor ticket\"|\"other\"}")


def _now_ms():
    return int(time.time() * 1000)


def business_days(since_ms, now_ms=None):
    """Whole Mon-Fri days between two times (the start day not counted)."""
    now_ms = now_ms or _now_ms()
    d0 = time.localtime(since_ms / 1000)
    t = time.mktime((d0.tm_year, d0.tm_mon, d0.tm_mday, 0, 0, 0, 0, 0, -1))
    n, end = 0, now_ms / 1000
    while True:
        t += 86400
        if t > end:
            return n
        if time.localtime(t).tm_wday < 5:
            n += 1


class Waiting(threading.Thread):
    def __init__(self, llm, archive, drafts=None, tasks=None, event=lambda *a: None):
        super().__init__(daemon=True, name="waiting")
        self.llm, self.archive, self.drafts, self.tasks, self.event = llm, archive, drafts, tasks, event
        self.db, self.lock = archive.db, archive.lock
        with self.lock:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS waiting(key TEXT PRIMARY KEY, client TEXT, subject TEXT, last INTEGER,
                    who TEXT, what TEXT, kind TEXT, waiting INTEGER, checked_last INTEGER, ignored_last INTEGER,
                    nudges INTEGER DEFAULT 0, nudged_last INTEGER, nudged_at INTEGER, draft_id INTEGER, updated INTEGER);""")
            self.db.commit()
        self.at, self.busy, self.last_error = 0.0, False, None

    def _q(self, sql, p=()):
        with self.lock:
            cur = self.db.execute(sql, p)
            self.db.commit()
            return cur.fetchall()

    # ---------------------------------------------------------------- one thread
    def _last_part(self, path):
        try:
            body = open(path, encoding="utf-8").read()
        except OSError:
            return None, None
        parts = re.split(r"\n## ", body)
        if len(parts) < 2:
            return None, None
        head, _, text = parts[-1].partition("\n")
        return head, text.split("\nAttachments:")[0].strip()

    def _vendor(self, people):
        for a in people:
            loc, _, dom = a.partition("@")
            if any(v in dom for v in VENDOR_DOMAINS) or loc in VENDOR_LOCALPARTS:
                return True
        return False

    def check_thread(self, key, client, path, subject, people, last):
        own = self.archive.owner
        head, text = self._last_part(path)
        if not head:
            return None
        frm = head.split("| To:")[0].lower()
        ext = self.archive.external([p.strip() for p in (people or "").split(",") if p.strip()])
        if not own or own not in frm or not ext:
            self._q("UPDATE waiting SET waiting=0, nudges=0, checked_last=?, updated=? WHERE key=?", (last, _now_ms(), key))
            return False                                       # they wrote last (or no one outside): not waiting
        row = self._q("SELECT checked_last, waiting FROM waiting WHERE key=?", (key,))
        if row and row[0][0] == last:
            return bool(row[0][1])                             # this version already judged
        ans = {"waiting": False}
        if ASK_WORDS.search(text or ""):
            try:
                ans = self.llm.chat(CHECK_SYSTEM, f"SUBJECT: {subject}\nTO: {head[:300]}\n\n{(text or '')[:4000]}",
                                    as_json=True, timeout=300, max_tokens=900, kind=MODEL_KIND) or {}
            except Exception as ex:
                self.last_error = f"model: {type(ex).__name__}: {ex}"[:200]
                return None                                    # try again next run
            if not isinstance(ans, dict):
                ans = {}
        kind = "vendor ticket" if self._vendor(ext) else str(ans.get("kind") or "other")
        w = 1 if ans.get("waiting") else 0
        self._q("INSERT INTO waiting(key, client, subject, last, who, what, kind, waiting, checked_last, updated) "
                "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET client=excluded.client, "
                "subject=excluded.subject, last=excluded.last, who=excluded.who, what=excluded.what, kind=excluded.kind, "
                "waiting=excluded.waiting, checked_last=excluded.checked_last, updated=excluded.updated",
                (key, client or "", subject, last, str(ans.get("who") or ", ".join(ext[:2]))[:120],
                 str(ans.get("what") or "")[:200], kind, w, last, _now_ms()))
        return bool(w)

    # ---------------------------------------------------------------- run
    def scan(self):
        if self.busy:
            return
        self.busy, self.last_error = True, None
        try:
            since = _now_ms() - LOOKBACK_DAYS * 86_400_000
            with self.lock:
                items = self.db.execute("SELECT id, client, path, subject, people, last FROM items WHERE kind='email' "
                                        "AND last >= ? ORDER BY last DESC LIMIT 600", (since,)).fetchall()
            for key, client, path, subject, people, last in items:
                try:
                    self.check_thread(key, client, path, subject, people, last)
                except Exception as ex:
                    self.last_error = f"{key}: {type(ex).__name__}: {ex}"[:200]
            self._q("UPDATE waiting SET waiting=0 WHERE last < ?", (since,))
            if NUDGE_DRAFTS and self.drafts:
                self.nudge()
            self.at = time.time()
        finally:
            self.busy = False

    @staticmethod
    def group_key(r):
        """Same client + same case number / normalized subject = one conversation (several Gmail threads)."""
        subj = r.get("subject") or ""
        m = CASE_RX.search(subj)
        norm = m.group(1).upper() if m else re.sub(r"^((re|fwd?|aw)\s*:\s*)+", "", subj.lower()).strip()[:60]
        return ((r.get("client") or r.get("who") or "").lower(), norm)

    def _thread_gone(self, tid):
        """Gmail thread deleted (404) -> True. Any other problem -> False (try the draft as before)."""
        try:
            import aws_intake
            sess = aws_intake.gmail_session(self.drafts.here)
            r = sess.get(f"{aws_intake.GMAIL_API}/threads/{tid}", params={"format": "minimal"}, timeout=30)
            return r.status_code == 404
        except Exception:
            return False

    def nudge(self):
        day0 = int(time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d")) * 1000)
        made = self._q("SELECT COUNT(*) FROM waiting WHERE nudged_at >= ?", (day0,))[0][0]
        today = self._q("SELECT client, who, subject FROM waiting WHERE nudged_at >= ?", (day0,))
        done_groups = {self.group_key({"client": c, "who": w, "subject": sj}) for c, w, sj in today}
        done_clients = {g[0] for g in done_groups if g[0]}
        with self.lock:
            newest = dict(self.db.execute("SELECT client, MAX(last) FROM items WHERE kind='email' AND client != '' "
                                          "GROUP BY client").fetchall())
        rows = self.items()
        latest_in_group = {}
        for r in rows:
            g = self.group_key(r)
            if r["last"] > latest_in_group.get(g, (0, None))[0]:
                latest_in_group[g] = (r["last"], r["key"])
        for r in sorted(rows, key=lambda x: -x["last"]):
            if made >= NUDGE_DRAFTS_PER_DAY:
                return
            if r["business_days"] < NUDGE_BUSINESS_DAYS or r["nudged_last"] == r["last"] or \
                    (r["nudges"] or 0) >= MAX_NUDGES_PER_THREAD:
                continue
            if r["kind"] == "vendor ticket" and not NUDGE_VENDOR_TICKETS:
                continue
            g = self.group_key(r)
            if g in done_groups or latest_in_group.get(g, (0, r["key"]))[1] != r["key"]:
                continue                                       # same case already nudged today / a newer thread exists
            if NUDGE_ONE_PER_CLIENT_DAY and g[0] and g[0] in done_clients:
                continue
            if r["client"] and (newest.get(r["client"]) or 0) > r["last"]:
                continue                                       # newer mail with this client since: talk is ongoing
            tid = r["key"].split(":", 1)[1]
            if self._thread_gone(tid):
                self.ignore(r["key"])
                self.event("info", "waiting", "nudge", f"thread gone in Gmail, dropped: {r['subject'][:80]}")
                continue
            intent = (f"Short, friendly follow-up in the same thread: it's been {r['business_days']} business days. "
                      f"Ask {r['who'] or 'them'} about: {r['what'] or r['subject']}. 2-4 sentences, no new asks, no blame.")
            did = self.drafts.create(r["client"] or "", "email", intent=intent, thread_id=tid, source="nudge", ref=r["key"])
            self._q("UPDATE waiting SET nudges=COALESCE(nudges,0)+1, nudged_last=?, nudged_at=?, draft_id=?, updated=? "
                    "WHERE key=?", (r["last"], _now_ms(), did, _now_ms(), r["key"]))
            self.event("info", "waiting", "nudge", f"nudge draft #{did}: {r['client'] or '-'} - {r['subject'][:80]}")
            made += 1
            done_groups.add(g)
            done_clients.add(g[0])

    def run(self):
        time.sleep(300)
        while True:
            try:
                self.scan()
            except Exception as ex:
                self.last_error = f"{type(ex).__name__}: {ex}"[:300]
                self.event("warning", "waiting", "scan", self.last_error)
            time.sleep(EVERY_MINUTES * 60)

    # ---------------------------------------------------------------- reading
    def items(self, client=""):
        sql = ("SELECT key, client, subject, last, who, what, kind, nudges, nudged_last, draft_id FROM waiting "
               "WHERE waiting=1 AND (ignored_last IS NULL OR ignored_last != last)")
        p = []
        if client:
            sql += " AND client=?"
            p.append(client)
        keys = ["key", "client", "subject", "last", "who", "what", "kind", "nudges", "nudged_last", "draft_id"]
        out = [dict(zip(keys, r)) for r in self._q(sql + " ORDER BY last", p)]
        for r in out:
            r["business_days"] = business_days(r["last"])
            r["gmail"] = "https://mail.google.com/mail/u/0/#all/" + r["key"].split(":", 1)[1]
        return out

    def waiting_tasks(self, client=""):
        if not self.tasks:
            return []
        try:
            ts = self.tasks.list(status="waiting", client=client, limit=60)
        except Exception:
            return []
        since = {}
        try:                                  # when it went to "waiting" (item_log), not the last notes edit
            with self.tasks.lock:
                for iid, at in self.tasks.db.execute(
                        "SELECT item_id, MAX(at) FROM item_log WHERE change LIKE '%status: % -> waiting%' GROUP BY item_id"):
                    since[iid] = at
        except Exception:
            pass
        out = []
        for t in ts:
            ws = since.get(t["id"]) or t.get("created") or t.get("updated") or _now_ms()
            out.append({"id": t["id"], "client": t.get("client") or "", "title": t["title"], "since": ws,
                        "business_days": business_days(ws)})
        return out

    def ignore(self, key):
        self._q("UPDATE waiting SET ignored_last=last, updated=? WHERE key=?", (_now_ms(), key))
        return {"ok": True}

    def text(self, client=""):
        em, ts = self.items(client), self.waiting_tasks(client)
        if not em and not ts:
            return "WAITING ON OTHERS: nothing" + (f" for {client}" if client else "") + "."
        out = [f"WAITING ON OTHERS (nudge draft after {NUDGE_BUSINESS_DAYS} business days):"]
        for r in em:
            out.append(f"- {r['client'] or '-'} [{r['kind']}] {r['who']}: {r['what'] or r['subject']} - "
                       f"{r['business_days']} business day(s) since your mail \"{r['subject'][:70]}\""
                       + (f"; nudge draft #{r['draft_id']}" if r.get("draft_id") and r["nudged_last"] == r["last"] else ""))
        for t in ts:
            out.append(f"- task #{t['id']} {t['client'] or '-'}: {t['title']} (waiting {t['business_days']} business day(s))")
        return "\n".join(out)

    def short(self):
        em = [r for r in self.items() if r["business_days"] >= NUDGE_BUSINESS_DAYS]
        if not em:
            return ""
        return f"Waiting on others {NUDGE_BUSINESS_DAYS}+ business days: " + "; ".join(
            f"{r['client'] or r['who']}: {(r['what'] or r['subject'])[:60]} ({r['business_days']}d)" for r in em[:10])

    def api(self, path, q):
        if path == "/api/waiting":
            if q.get("refresh") and not self.busy:
                threading.Thread(target=self.scan, daemon=True).start()
            return {"items": self.items(q.get("client", "")), "tasks": self.waiting_tasks(q.get("client", "")),
                    "at": self.at, "busy": self.busy, "error": self.last_error,
                    "text": self.text(q.get("client", "")) if q.get("as_text") else ""}
        if path == "/api/waiting/ignore":
            return self.ignore(q.get("key", ""))
        return {"error": "unknown"}
