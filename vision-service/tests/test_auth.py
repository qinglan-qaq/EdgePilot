from __future__ import annotations

import pytest

from app.config import Settings
from app.main import create_app


def test_empty_token_rejected_in_dev_by_default():
    settings = Settings(env="dev", token="", allow_no_auth=False)
    with pytest.raises(RuntimeError, match="VISION_SERVICE_TOKEN"):
        create_app(settings)


def test_empty_token_allowed_in_dev_with_explicit_opt_in():
    settings = Settings(env="dev", token="", allow_no_auth=True)
    create_app(settings)  # 不抛即通过


def test_allow_no_auth_is_ignored_in_non_dev_env():
    settings = Settings(env="prod", token="", allow_no_auth=True)
    with pytest.raises(RuntimeError, match="VISION_SERVICE_TOKEN"):
        create_app(settings)


def test_test_env_can_run_without_token():
    settings = Settings(env="test", token="", allow_no_auth=False)
    create_app(settings)


def test_explicit_token_is_accepted_in_prod():
    settings = Settings(env="prod", token="secret-token", allow_no_auth=False)
    create_app(settings)


def test_from_env_reads_allow_no_auth(monkeypatch):
    monkeypatch.setenv("ENV", "dev")
    monkeypatch.setenv("VISION_ALLOW_NO_AUTH", "true")
    monkeypatch.setenv("VISION_SERVICE_TOKEN", "")
    settings = Settings.from_env()
    assert settings.allow_no_auth is True
    assert settings.unauthenticated_allowed is True
