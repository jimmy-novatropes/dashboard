"""
Close tasks from merged pull requests. A PR whose title or body has "Fixes: TASK-12" (or "Closes: TASK-12")
closes task #12 in tasks.db when it merges - the commit that does the work also records it.
Scans every git repo in the repos folder (the dashboard's parent folder) that has a GitHub origin, with the
GitHub CLI (gh). No gh / not signed in -> logged once, nothing else happens. Read-only toward GitHub.
"""
import json
import os
import re
import subprocess
import threading
import time

# ------------------------------------------------------------------ settings
EVERY_MIN = 15               # minutes between scans
LOOKBACK = 30                # newest merged PRs read per repo per scan
GH = "gh"                    # GitHub CLI command (full path if it is not on PATH)
TAG = re.compile(r"(?i)\b(?:fixes|closes|resolves)\s*:?\s*TASK-(\d+)")
ORIGIN = re.compile(r"github\.com[:/](.+?)(?:\.git)?/?$")


def github_repos(root):
    """owner/name for every git repo directly under root."""
    out = []
    for d in sorted(os.listdir(root)):
        p = os.path.join(root, d)
        if not os.path.isdir(os.path.join(p, ".git")):
            continue
        try:
            url = subprocess.run(["git", "-C", p, "remote", "get-url", "origin"], capture_output=True,
                                 text=True, timeout=20).stdout.strip()
        except Exception:
            continue
        m = ORIGIN.search(url)
        if m:
            out.append(m.group(1).lstrip("/"))
    return out


class PRClose(threading.Thread):
    def __init__(self, tasks, root, log=print):
        super().__init__(daemon=True)
        self.tasks, self.root, self.log = tasks, root, log
        self.last = {"at": 0, "repos": 0, "closed": [], "error": None}

    def scan(self):
        closed, err = [], None
        if not os.path.isdir(self.root):
            self.last = {"at": int(time.time() * 1000), "repos": 0, "closed": [], "error": f"repos folder not found: {self.root}"}
            return self.last
        try:
            repos = github_repos(self.root)
            for repo in repos:
                r = subprocess.run([GH, "pr", "list", "--repo", repo, "--state", "merged", "--limit", str(LOOKBACK),
                                    "--json", "number,url,title,body,mergedAt"],
                                   capture_output=True, text=True, timeout=60)
                if r.returncode:
                    err = f"{repo}: {r.stderr.strip()[:200]}"
                    continue
                for pr in json.loads(r.stdout or "[]"):
                    for tid in {int(x) for x in TAG.findall(f"{pr.get('title', '')}\n{pr.get('body') or ''}")}:
                        if self.tasks.close_from_pr(tid, pr["url"], pr.get("mergedAt", "")):
                            closed.append(f"#{tid} by {pr['url']}")
            self.last = {"at": int(time.time() * 1000), "repos": len(repos), "closed": closed, "error": err}
        except FileNotFoundError:
            self.last = {"at": int(time.time() * 1000), "repos": 0, "closed": [],
                         "error": "GitHub CLI (gh) not found - install it and run: gh auth login"}
        except Exception as ex:
            self.last = {"at": int(time.time() * 1000), "repos": 0, "closed": [], "error": f"{type(ex).__name__}: {ex}"}
        if closed:
            self.log("PR close: " + "; ".join(closed))
        if self.last["error"]:
            self.log("PR close: " + self.last["error"])
        return self.last

    def run(self):
        time.sleep(180)
        while True:
            self.scan()
            time.sleep(EVERY_MIN * 60)
