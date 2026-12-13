"""Discord bot wiring — delegates to the BridgeEngine."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

if TYPE_CHECKING:
    from chattolib import ChattoClient

    from chatto_bridge.engine import BridgeEngine
    from chatto_bridge.mapping import BridgeMap

log = logging.getLogger(__name__)


class ChattoBridgeBot(commands.Bot):
    """Discord bot that delegates Chatto and bridge map access to the engine."""

    def __init__(self, engine: BridgeEngine, guild_id: int) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        super().__init__(command_prefix="!", intents=intents)
        self._engine = engine
        self.guild_id = guild_id

    @property
    def engine(self) -> BridgeEngine:
        return self._engine

    @property
    def chatto(self) -> ChattoClient:
        return self.engine.chatto

    @property
    def chatto_ready(self) -> bool:
        return self.engine.chatto_ready

    @property
    def bridge_map(self) -> BridgeMap:
        return self.engine.bridge_map

    @property
    def config(self):
        return self.engine.config

    async def setup_hook(self) -> None:
        guild = discord.Object(id=self.guild_id)
        self.tree.copy_global_to(guild=guild)
        await self.tree.sync(guild=guild)
        self.tree.on_error = self._on_app_command_error

    async def _on_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        command = getattr(interaction.command, "qualified_name", "unknown")
        log.error("app command %s failed", command, exc_info=error)
        message = f"Command failed: `{type(error).__name__}`. Check bridge logs."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            log.exception("could not report command error to the user")
