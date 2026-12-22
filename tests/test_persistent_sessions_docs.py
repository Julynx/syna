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


def test_privacy_faq_uses_provider_choice_and_female_pronouns():
    readme = (ROOT / "docs" / "README.md").read_text(encoding="utf-8")
    website = (ROOT / "website" / "index.html").read_text(encoding="utf-8")
    setup_copy = (ROOT / "webui" / "js" / "setup.js").read_text(encoding="utf-8")
    technical = (ROOT / "docs" / "technical_description.md").read_text(
        encoding="utf-8"
    )
    for text in (readme, website):
        assert "provider you choose" in text
        assert "run her locally through Ollama" in text
        assert "entire chat are deleted" not in text
    assert "to run it:" not in readme
    assert "sandboxed pod: it researches" not in setup_copy
    assert "adds only its own gates" not in technical


def main():
    run_suite(
        [
            test_optional_history_claim_is_gone_from_readme_and_website,
            test_privacy_faq_uses_provider_choice_and_female_pronouns,
        ]
    )


if __name__ == "__main__":
    main()
