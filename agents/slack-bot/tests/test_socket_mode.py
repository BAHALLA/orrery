"""Socket Mode stores sessions where the webhook app does."""

from __future__ import annotations

import pytest
from pydantic import SecretStr

from slack_bot import socket_mode


class _Stop(Exception):
    """Ends ``main()`` once the session store has been chosen."""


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
async def test_session_store_url(monkeypatch, database_url, slack_db_url, expected):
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
