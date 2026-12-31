"""Configuration and fixtures for repository script tests."""

import os
import sys
from pathlib import Path

import pytest

# Isolate script tests from host packaging environments (e.g., AppImage/Flatpak/Snap IDE shells)
for _packaging_var in (
    "APPIMAGE",
    "APPDIR",
    "OWD",
    "DMM_APPIMAGE",
    "FLATPAK_ID",
    "SNAP",
    "SNAP_NAME",
):
    os.environ.pop(_packaging_var, None)

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

ROOT_DIR = SCRIPTS_DIR.parent
if str(ROOT_DIR / "src") not in sys.path:
    sys.path.insert(0, str(ROOT_DIR / "src"))


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Automatically tag all tests in scripts/tests/ with the 'scripts' marker."""
    for item in items:
        if item.path.is_relative_to(Path(__file__).parent):
            item.add_marker(pytest.mark.scripts)


@pytest.hookimpl(hookwrapper=True)
def pytest_report_teststatus(report: pytest.TestReport, config: pytest.Config):
    """Suppress individual progress dot characters when QA compact mode is active."""
    outcome = yield
    if os.environ.get("DMM_QA_COMPACT") == "1":
        res = outcome.get_result()
        if res is not None:
            category, letter, word = res
            outcome.force_result((category, "", word))
