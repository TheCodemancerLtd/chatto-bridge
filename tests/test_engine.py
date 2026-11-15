"""Tests for the engine's Chatto session handling."""

from __future__ import annotations

import logging
from unittest import mock

import pytest
from chattolib import ChattoAuthError

from chatto_bridge.engine import BridgeEngine


@pytest.fixture
def engine() -> BridgeEngine:
    config = mock.Mock()
    config.chatto_bot_key = "cht_BK_test"
    config.chatto_base_url = "https://chatto.example"
    config.bridge_map = None
    config.plugins = []
    with mock.patch("chatto_bridge.engine.BridgeMap"):
        return BridgeEngine(config)


async def test_start_uses_bot_key_as_bearer_token(engine: BridgeEngine) -> None:
    with mock.patch("chatto_bridge.engine.ChattoClient") as client_cls:
        await engine.start()

    client_cls.assert_called_once_with(token="cht_BK_test", base_url="https://chatto.example")
    assert engine.chatto_ready
    assert engine.chatto is client_cls.return_value


async def test_call_chatto_runs_op_against_client(engine: BridgeEngine) -> None:
    client = mock.Mock()
    client.list_rooms = mock.AsyncMock(return_value=["room"])
    engine._chatto = client

    assert await engine.call_chatto(lambda c: c.list_rooms()) == ["room"]


async def test_call_chatto_reraises_auth_failure_with_error_log(
    engine: BridgeEngine, caplog: pytest.LogCaptureFixture
) -> None:
    client = mock.Mock()
    client.me = mock.AsyncMock(side_effect=ChattoAuthError("nope"))
    engine._chatto = client

    with caplog.at_level(logging.ERROR, logger="chatto_bridge.engine"):
        with pytest.raises(ChattoAuthError):
            await engine.call_chatto(lambda c: c.me())

    assert any("CHATTO_BOT_KEY" in rec.getMessage() for rec in caplog.records)


def test_chatto_property_before_start_raises(engine: BridgeEngine) -> None:
    with pytest.raises(RuntimeError):
        _ = engine.chatto
