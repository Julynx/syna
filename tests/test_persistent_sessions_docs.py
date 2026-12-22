"""Documentation checks for the persistent-session release."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _runner import run_suite

ROOT = Path(__file__).resolve().parent.parent


def test_optional_history_claim_is_gone_from_readme_and_website():
    readme = (ROOT / "docs" / "README.md").read_text(encoding="utf-8")
    website = (ROOT / "website" / "index.html").read_text(encoding="utf-8")
    for text in (readme, website):
        lowered = text.lower()
        assert "hoarding should not be the default" not in lowered
        assert "decision to save a message is yours" not in lowered
        assert "when i closed syna, my conversation disappeared" not in lowered
        assert "why isn't there a chat history" not in lowered
        assert "why isn't\nthere a chat history" not in lowered


def main():
    run_suite([test_optional_history_claim_is_gone_from_readme_and_website])


if __name__ == "__main__":
    main()
