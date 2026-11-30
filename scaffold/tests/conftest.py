# lets tests import the repo's modules (python -m pytest -q from the repo root)
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
