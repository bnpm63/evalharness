"""Tests for .env parsing and secret redaction."""

import pytest

from harness.env import get_secret, load_env_file, redact


def write_env(tmp_path, text):
    path = tmp_path / ".env"
    path.write_text(text, encoding="utf-8")
    return path


def test_missing_file_is_empty_not_an_error(tmp_path):
    assert load_env_file(tmp_path / "nope") == {}


def test_parses_simple_pairs(tmp_path):
    path = write_env(tmp_path, "A=1\nB=two\n")

    assert load_env_file(path) == {"A": "1", "B": "two"}


def test_ignores_comments_and_blank_lines(tmp_path):
    path = write_env(tmp_path, "# a comment\n\nA=1\n   \n# another\n")

    assert load_env_file(path) == {"A": "1"}


def test_strips_matching_quotes(tmp_path):
    path = write_env(tmp_path, "A=\"quoted\"\nB='single'\nC=\"mismatched'\n")

    values = load_env_file(path)

    assert values["A"] == "quoted"
    assert values["B"] == "single"
    assert values["C"] == "\"mismatched'"   # only matching pairs are stripped


def test_splits_on_the_first_equals_only(tmp_path):
    """API keys and base64 values contain '=' and must survive intact."""
    path = write_env(tmp_path, "KEY=abc=def==\n")

    assert load_env_file(path) == {"KEY": "abc=def=="}


def test_lines_without_an_equals_are_skipped(tmp_path):
    path = write_env(tmp_path, "JUST A LINE\nA=1\n")

    assert load_env_file(path) == {"A": "1"}


def test_real_environment_wins_over_the_file(tmp_path, monkeypatch):
    """A stale .env must not shadow the key CI is trying to inject."""
    path = write_env(tmp_path, "TOKEN=from-file\n")
    monkeypatch.setenv("TOKEN", "from-environment")

    assert get_secret("TOKEN", path) == "from-environment"


def test_file_is_used_when_the_environment_has_nothing(tmp_path, monkeypatch):
    path = write_env(tmp_path, "TOKEN=from-file\n")
    monkeypatch.delenv("TOKEN", raising=False)

    assert get_secret("TOKEN", path) == "from-file"


def test_missing_secret_is_none(tmp_path, monkeypatch):
    monkeypatch.delenv("ABSENT", raising=False)

    assert get_secret("ABSENT", tmp_path / ".env") is None


# --- redaction ------------------------------------------------------------------------

def test_redacts_every_occurrence():
    text = "key sk-ant-abcdefgh here and sk-ant-abcdefgh again"

    assert "sk-ant-abcdefgh" not in redact(text, "sk-ant-abcdefgh")


def test_redaction_keeps_the_rest_of_the_text():
    assert redact("before sk-ant-abcdefgh after", "sk-ant-abcdefgh") == \
        "before ***REDACTED*** after"


@pytest.mark.parametrize("secret", ["", None, "short"])
def test_short_or_empty_secrets_are_not_redacted(secret):
    """Redacting a 3-character secret would scrub ordinary words out of every log."""
    assert redact("the text is unchanged", secret) == "the text is unchanged"


def test_redacting_empty_text_is_safe():
    assert redact(None, "sk-ant-abcdefgh") == ""
