"""Forwards Discord messages into their linked Chatto room via the engine.

Inbound messages are registered with the engine, which handles the Chatto
posting. This keeps the plugin architecture consistent — the plugin doesn't
bypass the engine for outbound operations.
"""

from __future__ import annotations

import logging

from chatto_bridge.discord.bot import ChattoBridgeBot

import discord
from discord.ext import commands

log = logging.getLogger(__name__)

SETTING_KEY = "forward_bots"

class DiscordToChatto(commands.Cog):
    def __init__(self, bot: ChattoBridgeBot) -> None:
        self.bot = bot

    def _forward_bots_enabled(self) -> bool:
        return self.bot.bridge_map.get_setting(SETTING_KEY, "off") == "on"

    def _is_own_output(self, message: discord.Message) -> bool:
        """True for messages the bridge itself wrote into Discord.

        Our own bot user and the webhooks we manage (which carry our
        Chatto->Discord forwards) must not loop back into Chatto.
        """
        if self.bot.user and message.author.id == self.bot.user.id:
            return True
        if message.webhook_id is None:
            return False
        cog = self.bot.get_cog("ChattoToDiscord")
        if cog is None:
            return False
        known = getattr(cog, "_webhooks", {})
        return any(w.id == message.webhook_id for w in known.values())

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        # The bridge's own output is always suppressed (loop protection);
        # foreign apps and webhooks are mirrored only when the
        # /bridge forward_bots toggle is enabled.
        if self._is_own_output(message):
            return
        if (message.author.bot or message.webhook_id is not None) and not (
            self._forward_bots_enabled()
        ):
            return
        if message.guild is None or message.guild.id != self.bot.guild_id:
            return

        self.bot.engine.register_inbound(
            "discord",
            message.channel.id,
            message.content or "",
            message.author.display_name,
        )

async def setup(bot: ChattoBridgeBot) -> None:
    await bot.add_cog(DiscordToChatto(bot))
