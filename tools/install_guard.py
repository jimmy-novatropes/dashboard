"""Install the secret guard as the pre-commit hook of one or more repos.  Usage: python tools/install_guard.py [repo ...]
No args = this repo. Keeps an existing pre-commit hook (the guard runs first, then the old hook)."""
import os
import sys

# ------------------------------------------------------------------ settings
GUARD = os.path.abspath(os.path.join(os.path.dirname(__file__), "secret_guard.py")).replace("\\", "/")
MARK = "# secret-guard"


def install(repo):
    hooks = os.path.join(repo, ".git", "hooks")
    if not os.path.isdir(hooks):
        return f"skip {repo}: not a git repo"
    p = os.path.join(hooks, "pre-commit")
    old = open(p, encoding="utf-8").read() if os.path.exists(p) else ""
    if MARK in old:
        return f"ok   {repo}: already installed"
    body = old.split("\n", 1)[1] if old.startswith("#!") else old
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(f'#!/bin/sh\n{MARK}\npython "{GUARD}" || exit 1\n{body}')
    os.chmod(p, 0o755)
    return f"done {repo}"


if __name__ == "__main__":
    here = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    for r in sys.argv[1:] or [here]:
        print(install(os.path.abspath(r)))
