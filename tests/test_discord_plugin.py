"""Tests for the Discord plugin wiring (config loading + bot construction).

Importing the plugin pulls in ``chatto_bridge.discord.bot`` and therefore
``discord.ext.commands``. That only resolves when the pypi ``discord`` package
wins over the local ``discord/`` source folder, i.e. when the tests are run
with ``pytest`` rather than ``python -m pytest`` from the repo root.
"""

from __future__ import annotations

from unittest import mock

import pytest

pytest.importorskip(
    "discord.ext",
    reason="local discord/ folder shadows discord.py (run with `pytest`, not `python -m pytest`)",
)

from chatto_bridge.discord.plugin import COGS, DiscordPlugin  # noqa: E402


@pytest.fixture
def discord_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")
    monkeypatch.setenv("DISCORD_GUILD_ID", "42")


def test_plugin_reads_config_from_env(discord_env: None) -> None:
    plugin = DiscordPlugin()

    assert plugin.name == "discord"
    assert plugin.config.bot_token == "test-token"
    assert plugin.config.guild_id == 42
    assert plugin.bot is None


async def test_start_builds_bot_and_loads_all_cogs(discord_env: None) -> None:
    plugin = DiscordPlugin()
    engine = mock.Mock()

    with mock.patch("chatto_bridge.discord.plugin.ChattoBridgeBot") as bot_cls:
        bot_cls.return_value.load_extension = mock.AsyncMock()
        await plugin.start(engine)

    bot_cls.assert_called_once_with(engine, 42)
    loaded = [c.args[0] for c in bot_cls.return_value.load_extension.await_args_list]
    assert loaded == list(COGS)
    assert plugin.bot is bot_cls.return_value


async def test_stop_closes_and_clears_bot(discord_env: None) -> None:
    plugin = DiscordPlugin()
    bot = mock.Mock()
    bot.close = mock.AsyncMock()
    plugin._bot = bot

    await plugin.stop()

    bot.close.assert_awaited_once()
    assert plugin.bot is None
