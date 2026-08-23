from __future__ import annotations

import os
from pathlib import Path

import pytest


os.environ.setdefault("CLIPROXY_MANAGEMENT_KEY", "test-management-secret")
os.environ.setdefault("ADMIN_PASSWORD", "test-admin-secret")
os.environ.setdefault(
    "SESSION_SECRET", "test-session-secret-with-at-least-32-characters"
)


@pytest.fixture
def required_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLIPROXY_MANAGEMENT_KEY", "management-secret")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin-secret")
    monkeypatch.setenv(
        "SESSION_SECRET", "session-secret-with-at-least-32-characters"
    )


@pytest.fixture
def required_settings(required_env: None):
    from app.config import Settings

    return Settings(_env_file=None)


@pytest.fixture
def sqlite_settings(required_settings, tmp_path: Path):
    return required_settings.model_copy(
        update={"database_url": f"sqlite:///{tmp_path / 'usage.db'}"}
    )
