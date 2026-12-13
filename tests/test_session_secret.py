"""Startup guards for ui.session_secret (RE-04)."""

import pytest

from app.main import _DEFAULT_SESSION_SECRET, load_session_secret, validate_session_secret


def test_validate_session_secret_rejects_missing_even_without_password():
    with pytest.raises(RuntimeError, match="ui.session_secret is required"):
        validate_session_secret({})
    with pytest.raises(RuntimeError, match="ui.session_secret is required"):
        validate_session_secret({"ui": {}})
    with pytest.raises(RuntimeError, match="ui.session_secret is required"):
        validate_session_secret({"ui": {"api_tokens": [{"name": "t", "token": "x", "role": "viewer"}]}})


def test_validate_session_secret_ok_with_strong_secret():
    validate_session_secret(
        {
            "ui": {
                "password": "secret",
                "session_secret": "a" * 32,
            }
        }
    )
    validate_session_secret({"ui": {"session_secret": "b" * 32}})


def test_validate_session_secret_rejects_short():
    with pytest.raises(RuntimeError, match="at least 32"):
        validate_session_secret({"ui": {"session_secret": "too-short"}})


def test_validate_session_secret_rejects_dev_placeholder():
    with pytest.raises(RuntimeError, match="placeholder"):
        validate_session_secret({"ui": {"session_secret": _DEFAULT_SESSION_SECRET}})


def test_load_session_secret_no_default_fallback():
    with pytest.raises(RuntimeError, match="ui.session_secret is required"):
        load_session_secret({"ui": {}})
    assert load_session_secret({"ui": {"session_secret": "c" * 32}}) == "c" * 32


def test_validate_session_secret_rejects_example_config_value():
    from pathlib import Path

    import yaml

    example = Path(__file__).resolve().parent.parent / "config.docker.example.yaml"
    cfg = yaml.safe_load(example.read_text(encoding="utf-8"))
    with pytest.raises(RuntimeError, match="placeholder"):
        validate_session_secret(cfg)


@pytest.mark.parametrize(
    "secret",
    [
        "CHANGE-ME-please-use-a-long-random-string-here",
        "changeme-changeme-changeme-changeme-x",
        "replace-me-with-something-long-and-random-123",
    ],
)
def test_validate_session_secret_rejects_placeholder_markers(secret):
    with pytest.raises(RuntimeError, match="placeholder"):
        validate_session_secret({"ui": {"session_secret": secret}})


def test_validate_ui_password_rejects_example_placeholder():
    from app.main import validate_ui_password

    with pytest.raises(RuntimeError, match="ui.password"):
        validate_ui_password({"ui": {"password": "change-me-dashboard"}})
    validate_ui_password({"ui": {"password": "a-real-operator-password"}})
    validate_ui_password({"ui": {}})  # token-only deployments
