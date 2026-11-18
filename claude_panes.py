"""Claude Panes - several Claude Code sessions side by side in one window, with a microphone button.

Click play (or double-click / `python claude_panes.py`). It opens a local page with terminal panes:
  - "Ollama" panes run Claude Code on your Ollama Pro models (do NOT use your Claude limit)
  - "Claude" panes run normal Claude Code on your Claude plan
Mic: click the mic on a pane (or press F8 in it) and speak - the text is typed into that pane; press Enter to send.
Only this computer can open the page (127.0.0.1). Close this window to stop every session.
"""
import asyncio
import atexit
import json
import os
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from collections import deque

# ------------------------------------------------------------------ settings
PORT           = 8790
START_PANES    = ["ollama", "ollama"]   # panes opened at start: "ollama" and/or "claude"
MIC_LANGUAGE   = "en-US"                # e.g. "fr-FR", "es-ES"
MIC_AUTO_ENTER = False                  # True = press Enter for you after you finish speaking
APP_WINDOW     = True                   # open in its own Edge window (mic works in Edge / Chrome, not Firefox)
SCROLLBACK_KB  = 400                    # output kept per pane, so a page reload shows it again
FONT_SIZE      = 13
# Model settings (MODEL, FAST_MODEL, OLLAMA_URL, WORK_DIR...) are at the top of claude_on_ollama.py
# ----------------------------------------------------------------------------

DASH = os.path.dirname(os.path.abspath(__file__))
XTERM_DIR = os.path.join(DASH, "backup_ai", "xterm")
XTERM_FILES = {  # local copy (downloaded once) -> served to the page
    "xterm.js": "@xterm/xterm@5.5.0/lib/xterm.js",
    "xterm.css": "@xterm/xterm@5.5.0/css/xterm.css",
    "addon-fit.js": "@xterm/addon-fit@0.10.0/lib/addon-fit.js",
}
CDNS = ["https://cdn.jsdelivr.net/npm/", "https://unpkg.com/"]


def say(text):
    print(text, flush=True)


def ensure_packages():
    need = ["aiohttp"] + (["pywinpty"] if os.name == "nt" else ["ptyprocess"])
    missing = []
    for pkg in need:
        mod = {"pywinpty": "winpty"}.get(pkg, pkg)
        try:
            __import__(mod)
        except ImportError:
            missing.append(pkg)
    if missing:
        say("Installing " + ", ".join(missing) + " (once)...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet"] + missing)


def ensure_xterm():
    import urllib.request
    os.makedirs(XTERM_DIR, exist_ok=True)
    for name, path in XTERM_FILES.items():
        dest = os.path.join(XTERM_DIR, name)
        if os.path.exists(dest) and os.path.getsize(dest) > 0:
            continue
        for cdn in CDNS:
            try:
                with urllib.request.urlopen(cdn + path, timeout=20) as r:
                    data = r.read()
                with open(dest, "wb") as f:
                    f.write(data)
                break
            except Exception:
                continue
        else:
            say(f"Couldn't download {name} - the page will load it from the internet instead.")


def prepare_modes():
    """Returns {mode: (argv, env)} plus notes for modes that aren't available."""
    import claude_on_ollama as base
    modes, notes = {}, []
    claude = base.find_claude()
    if not claude:
        if input("Claude Code isn't installed. Install it now? (Y/n) ").strip().lower().startswith("n"):
            say("Install it later with: " + base.INSTALL_CLAUDE_CODE)
            sys.exit(1)
        subprocess.call(base.INSTALL_CLAUDE_CODE, shell=True)
        claude = base.find_claude()
        if not claude:
            say("Claude Code still not found - open a new window and run this again.")
            sys.exit(1)
    plain = dict(os.environ, TERM="xterm-256color", COLORTERM="truecolor")
    modes["claude"] = ([claude], plain)
    try:
        model = base.prepare_ollama(claude)
        env = dict(plain)
        env.pop("ANTHROPIC_API_KEY", None)
        env.update(base.ollama_env(model))
        modes["ollama"] = ([claude], env)
        say(f"Ollama ready - model {model} (background: {base.FAST_MODEL})")
    except Exception as e:
        notes.append(f"Ollama panes are off: {e}")
        say(notes[-1])
    return modes, notes, base.WORK


# ------------------------------------------------------------------ sessions
class Session:
    def __init__(self, mode, argv, env, cwd, loop, rows=30, cols=100):
        self.id = uuid.uuid4().hex[:8]
        self.mode = mode
        self.loop = loop
        self.clients = set()
        self.buf = deque()
        self.buf_size = 0
        self.alive = True
        self.started = time.time()
        if os.name == "nt":
            from winpty import PtyProcess
            self.proc = PtyProcess.spawn(argv, cwd=cwd, env=env, dimensions=(rows, cols))
        else:
            from ptyprocess import PtyProcessUnicode
            self.proc = PtyProcessUnicode.spawn(argv, cwd=cwd, env=env, dimensions=(rows, cols))
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        while True:
            try:
                data = self.proc.read(65536)
            except EOFError:
                break
            except Exception:
                if not self.proc.isalive():
                    break
                time.sleep(0.05)
                continue
            if data:
                self.loop.call_soon_threadsafe(self._push, data)
        self.loop.call_soon_threadsafe(self._ended)

    def _push(self, data):
        self.buf.append(data)
        self.buf_size += len(data)
        while self.buf_size > SCROLLBACK_KB * 1024 and len(self.buf) > 1:
            self.buf_size -= len(self.buf.popleft())
        for ws in list(self.clients):
            asyncio.ensure_future(_send(ws, {"t": "out", "d": data}))

    def _ended(self):
        self.alive = False
        msg = "\r\n\x1b[90m[session ended - click restart]\x1b[0m\r\n"
        self._push(msg)
        for ws in list(self.clients):
            asyncio.ensure_future(_send(ws, {"t": "exit"}))

    def write(self, text):
        if self.alive:
            self.proc.write(text)

    def resize(self, rows, cols):
        try:
            if self.alive and rows > 0 and cols > 0:
                self.proc.setwinsize(rows, cols)
        except Exception:
            pass

    def kill(self):
        try:
            if self.proc.isalive():
                self.proc.terminate(force=True)
        except Exception:
            pass

    def info(self):
        return {"id": self.id, "mode": self.mode, "alive": self.alive}


async def _send(ws, obj):
    try:
        await ws.send_str(json.dumps(obj))
    except Exception:
        pass


# ------------------------------------------------------------------ web app
def make_app(modes, notes, work, page_html):
    from aiohttp import web, WSMsgType

    sessions = {}   # id -> Session (insertion order = pane order)
    allowed = {f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"}
    atexit.register(lambda: [s.kill() for s in sessions.values()])

    def same_origin(req):
        # Blocks other web pages from driving your terminals
        return req.headers.get("Origin", f"http://127.0.0.1:{PORT}") in allowed

    def new_session(mode, old_id=None):
        argv, env = modes[mode]
        s = Session(mode, argv, env, work, asyncio.get_event_loop())
        if old_id and old_id in sessions:   # restart keeps the pane's place
            items = [(s.id, s) if k == old_id else (k, v) for k, v in sessions.items()]
            sessions[old_id].kill()
            sessions.clear()
            sessions.update(items)
        else:
            sessions[s.id] = s
        return s

    async def index(req):
        if not sessions:
            for m in START_PANES:
                if m in modes:
                    new_session(m)
        return web.Response(text=page_html, content_type="text/html")

    async def static(req):
        name = req.match_info["name"]
        if name not in XTERM_FILES:
            raise web.HTTPNotFound()
        path = os.path.join(XTERM_DIR, name)
        if os.path.exists(path):
            return web.FileResponse(path)
        raise web.HTTPFound(CDNS[0] + XTERM_FILES[name])

    async def state(req):
        return web.json_response({
            "sessions": [s.info() for s in sessions.values()],
            "modes": list(modes), "notes": notes,
            "mic_lang": MIC_LANGUAGE, "mic_enter": MIC_AUTO_ENTER, "font": FONT_SIZE,
        })

    async def api_new(req):
        if not same_origin(req):
            raise web.HTTPForbidden()
        body = await req.json()
        mode = body.get("mode", "ollama")
        if mode not in modes:
            return web.json_response({"error": f"{mode} isn't available"}, status=400)
        return web.json_response(new_session(mode, body.get("replace")).info())

    async def api_close(req):
        if not same_origin(req):
            raise web.HTTPForbidden()
        s = sessions.pop((await req.json()).get("id"), None)
        if s:
            s.kill()
        return web.json_response({"ok": True})

    async def ws_handler(req):
        if not same_origin(req):
            raise web.HTTPForbidden()
        s = sessions.get(req.match_info["sid"])
        if not s:
            raise web.HTTPNotFound()
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(req)
        if s.buf:
            await _send(ws, {"t": "out", "d": "".join(s.buf)})
        if not s.alive:
            await _send(ws, {"t": "exit"})
        s.clients.add(ws)
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                m = json.loads(msg.data)
                if m.get("t") == "in":
                    s.write(m.get("d", ""))
                elif m.get("t") == "resize":
                    s.resize(int(m.get("rows", 0)), int(m.get("cols", 0)))
        finally:
            s.clients.discard(ws)
        return ws

    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/x/{name}", static)
    app.router.add_get("/api/state", state)
    app.router.add_post("/api/new", api_new)
    app.router.add_post("/api/close", api_close)
    app.router.add_get("/ws/{sid}", ws_handler)
    return app


def open_window(url):
    if APP_WINDOW and os.name == "nt":
        subprocess.Popen(f'start "" msedge --app={url}', shell=True)   # Edge comes with Windows
    else:
        webbrowser.open(url)


def main():
    ensure_packages()
    ensure_xterm()
    modes, notes, work = prepare_modes()
    from aiohttp import web
    with open(os.path.join(DASH, "backup_ai", "claude_panes.html"), encoding="utf-8") as f:
        page = f.read()
    url = f"http://127.0.0.1:{PORT}"
    app = make_app(modes, notes, work, page)
    say(f"\nClaude Panes: {url}   (folder: {work})")
    say("Keep this window open. Close it (or Ctrl+C) to stop every session.\n")
    if os.environ.get("CLAUDE_PANES_NO_BROWSER") != "1":
        threading.Timer(1.0, open_window, args=[url]).start()
    web.run_app(app, host="127.0.0.1", port=PORT, print=None)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as e:
        say(f"\nError: {e}")
        input("Press Enter to close")
