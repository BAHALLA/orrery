"""Socket Mode stores sessions where the webhook app does."""

from __future__ import annotations

import importlib
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import SecretStr


class _Stop(Exception):
    """Ends ``main()`` once the session store has been chosen."""


@pytest.fixture
def socket_mode(monkeypatch):
    """The module, kept away from a developer's ``.env`` files and database."""
    # main() imports the agent, whose own .env would override DATABASE_URL.
    agent = SimpleNamespace(root_agent=object())
    monkeypatch.setitem(sys.modules, "orrery_assistant.agent", agent)
    # Importing the module loads .env files and creates the approval store.
    with patch.dict(os.environ, {"ORRERY_CONFIRMATION_BACKEND": "memory"}):
        module = importlib.import_module("slack_bot.socket_mode")
    return module


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("database_url", "slack_db_url", "expected"),
    [
        ("postgresql://shared/db", "", "postgresql://shared/db"),
        ("postgresql://shared/db", "postgresql://slack/db", "postgresql://shared/db"),
        ("", "postgresql://slack/db", "postgresql://slack/db"),
        ("", "", None),
    ],
)
async def test_session_store_url(socket_mode, monkeypatch, database_url, slack_db_url, expected):
    seen: list[str | None] = []

    def fake_create_session_service(db_url):
        seen.append(db_url)
        raise _Stop

    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setattr(socket_mode.config, "slack_db_url", SecretStr(slack_db_url))
    monkeypatch.setattr(socket_mode.config, "slack_app_token", SecretStr("xapp-test"))
    monkeypatch.setattr(socket_mode.config, "slack_bot_token", SecretStr("xoxb-test"))
    monkeypatch.setattr(socket_mode, "create_session_service", fake_create_session_service)

    with pytest.raises(_Stop):
        await socket_mode.main()

    assert seen == [expected]
