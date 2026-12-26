"""Recover exact translation baselines from merged PRs, including squash merges.

Run on a trusted main checkout. Only read blobs from contributor revisions. Never
attribute the current English catalog to an older submission.
"""

import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from scripts.i18n_tools.evidence import collect

if __name__ == "__main__":
    collect(Path(sys.argv[1]))
