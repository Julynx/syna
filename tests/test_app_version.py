"""Tests for the version shown in the web UI's brand mark."""

import importlib.metadata
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from _runner import run_suite

from syna import server


def test_source_checkout_version_wins_over_stale_editable_metadata(monkeypatch):
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        (root / "src" / "syna").mkdir(parents=True)
        (root / "pyproject.toml").write_text(
            '[project]\nname = "syna-agent"\nversion = "3.0.1"\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(server, "get_project_root", lambda: root)
        monkeypatch.setattr(importlib.metadata, "version", lambda package: "2.4.4")
        assert server._app_version() == "3.0.1"


def test_installed_package_uses_distribution_metadata(monkeypatch):
    with tempfile.TemporaryDirectory() as temp:
        monkeypatch.setattr(server, "get_project_root", lambda: Path(temp))
        monkeypatch.setattr(importlib.metadata, "version", lambda package: "3.0.1")
        assert server._app_version() == "3.0.1"


def main():
    run_suite(
        [
            test_source_checkout_version_wins_over_stale_editable_metadata,
            test_installed_package_uses_distribution_metadata,
        ]
    )


if __name__ == "__main__":
    main()
