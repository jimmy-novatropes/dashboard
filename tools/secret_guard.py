"""
Secret guard: blocks a commit that stages secrets or customer data.
Used as a git pre-commit hook (tools/install_guard.py puts it in place). Bypass once, on purpose: git commit --no-verify
"""
import re
import subprocess
import sys

# ------------------------------------------------------------------ settings
BLOCK_NAMES = [r"(^|/)\.env(\.|$)", r"\.pem$", r"\.key$", r"(^|/)id_rsa", r"credential", r"secret", r"token.*\.json$",
               r"client.*\.json$", r"\.db(-shm|-wal)?$", r"\.sqlite3?$", r"\.(csv|xlsx|xls)$"]
ALLOW_NAMES = [r"(^|/)tools/secret_guard\.py$", r"\.example\.", r"create aws secrets\.py$", r"update aws secret\.py$",
               r"credentials_load\.py$"]
BLOCK_TEXT = {
    "AWS access key": r"AKIA[0-9A-Z]{16}",
    "private key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "HubSpot token": r"pat-(na|eu)1-[0-9a-f-]{30,}",
    "GitHub token": r"gh[pousr]_[A-Za-z0-9]{30,}",
    "Slack token": r"xox[abprs]-[A-Za-z0-9-]{10,}",
    "generic secret": r"(?i)(api[_-]?key|secret|password)\s*[=:]\s*['\"][^'\"\s]{12,}['\"]",
}
MAX_BYTES = 2_000_000


def staged():
    out = subprocess.run(["git", "diff", "--cached", "--name-only", "--diff-filter=ACM", "-z"],
                         capture_output=True).stdout.decode("utf-8", "replace")
    return [f for f in out.split("\0") if f]


def main():
    bad = []
    for f in staged():
        low = f.lower()
        if any(re.search(p, low) for p in ALLOW_NAMES):
            continue
        if any(re.search(p, low) for p in BLOCK_NAMES):
            bad.append(f"{f}: file type not allowed in git (secret or data)")
            continue
        blob = subprocess.run(["git", "show", f":{f}"], capture_output=True).stdout[:MAX_BYTES]
        text = blob.decode("utf-8", "ignore")
        for name, pat in BLOCK_TEXT.items():
            if re.search(pat, text):
                bad.append(f"{f}: looks like a {name}")
    if bad:
        print("secret guard: commit blocked\n  " + "\n  ".join(bad) +
              "\nUnstage with: git restore --staged <file>   (or bypass once: git commit --no-verify)")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
