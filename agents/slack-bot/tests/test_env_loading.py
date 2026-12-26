"""The bot's ``.env`` files are loaded before anything reads a setting."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from dotenv import load_dotenv

from slack_bot.config import SlackBotConfig, load_bot_env


@pytest.mark.parametrize("module", ["slack_bot.app", "slack_bot.socket_mode"])
def test_confirmation_backend_in_dotenv_is_read_at_import(tmp_path: Path, module: str):
    # An unknown backend is refused, so the import fails only if the file was read.
    (tmp_path / ".env").write_text("ORRERY_CONFIRMATION_BACKEND=not-a-backend\n")
    env = {k: v for k, v in os.environ.items() if k != "ORRERY_CONFIRMATION_BACKEND"}

    result = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode != 0
    assert "Unknown confirmation backend 'not-a-backend'" in result.stderr


@pytest.mark.parametrize(
    "admins",
    ["SLACK_ADMIN_USERS=", "SLACK_ADMIN_USERS", "slack_admin_users=", "slack_admin_users=U_BOT"],
)
def test_root_file_never_overrides_the_bot_file(tmp_path: Path, monkeypatch, admins: str):
    (tmp_path / ".env").write_text(f"GOOGLE_API_KEY=\n{admins}\n")
    root_env = tmp_path / "root.env"
    root_env.write_text("GOOGLE_API_KEY=root-key\nSLACK_ADMIN_USERS=U_ROOT\n")
    monkeypatch.chdir(tmp_path)
    names = ("GOOGLE_API_KEY", "SLACK_ADMIN_USERS", "slack_admin_users")
    clean = {k: v for k, v in os.environ.items() if k not in names}

    with (
        patch.dict(os.environ, clean, clear=True),
        patch("orrery_core.agent.base.load_dotenv", lambda: load_dotenv(root_env)),
    ):
        load_bot_env()

        # An unfilled template line doesn't hide the shared key...
        assert os.environ["GOOGLE_API_KEY"] == "root-key"
        # ...but whatever the bot's own file says about admins stands.
        assert SlackBotConfig().resolve_role("U_ROOT") == "viewer"


def test_environment_then_bot_file_then_root_file(tmp_path: Path, monkeypatch):
    bot_dir = tmp_path / "bot"
    bot_dir.mkdir()
    (bot_dir / ".env").write_text("SLACK_ADMIN_USERS=U_BOT\nSLACK_RATE_LIMIT=1/minute\n")
    # .env.example ships blank SLACK_* lines: they must not erase the bot's own.
    root_env = tmp_path / "root.env"
    root_env.write_text(
        "SLACK_ADMIN_USERS=\nSLACK_RATE_LIMIT=2/minute\nORRERY_CONFIRMATION_BACKEND=postgres\n"
    )
    monkeypatch.chdir(bot_dir)
    names = ("SLACK_ADMIN_USERS", "SLACK_RATE_LIMIT", "ORRERY_CONFIRMATION_BACKEND")
    clean = {k: v for k, v in os.environ.items() if k not in names}

    with (
        patch.dict(os.environ, {**clean, "SLACK_RATE_LIMIT": "3/minute"}, clear=True),
        patch("orrery_core.agent.base.load_dotenv", lambda: load_dotenv(root_env)),
    ):
        load_bot_env()
        config = SlackBotConfig()

        assert config.slack_rate_limit == "3/minute"
        assert config.resolve_role("U_BOT") == "admin"
        assert os.environ["ORRERY_CONFIRMATION_BACKEND"] == "postgres"
