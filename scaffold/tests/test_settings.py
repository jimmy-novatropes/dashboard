# starter test: every Python file in the repo compiles. Add real tests next to it (test_<module>.py).
import os
import py_compile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKIP = {".git", "node_modules", ".serverless", "_context", "_reports", "_runs", "venv", ".venv", "__pycache__"}


def test_all_python_compiles():
    bad = []
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP]
        for f in files:
            if f.endswith(".py"):
                try:
                    py_compile.compile(os.path.join(base, f), doraise=True)
                except py_compile.PyCompileError as ex:
                    bad.append(str(ex))
    assert not bad, "\n".join(bad)
