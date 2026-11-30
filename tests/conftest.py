"""Every test runs as on a computer with kol-sheet beside the butler (the K-id sheet), whatever this computer has;
the colleague tests say "sheet.source": "kol-mail" themselves."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import conf  # noqa: E402


@pytest.fixture(autouse=True)
def windows_rules(monkeypatch):
    """The tests were written for Windows (stand-in programs named .exe with no x bit, the Windows environment for
    children): they run by its rules on any computer. What differs on a Mac is tested on its own in test_mac.py, and
    for real on a Mac by the GitHub workflow."""
    monkeypatch.setattr(conf, "WINDOWS", True)


@pytest.fixture(autouse=True)
def kol_sheet_here(tmp_path_factory, monkeypatch):
    fake = tmp_path_factory.mktemp("kol-sheet") / "kol.py"
    fake.write_text("# stands in for kol-sheet\\kol.py: never run\n", encoding="utf-8")
    monkeypatch.setattr(conf, "KOL_PY", fake)
