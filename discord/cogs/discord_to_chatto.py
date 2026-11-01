"""Forwards inbound Discord messages into their linked Chatto room via the engine.

Inbound messages are registered with the engine, which handles the Chatto
posting. This keeps the plugin architecture consistent — the plugin doesn't
bypass the engine for outbound operations.

Edits are mirrored using the persistent message link table: a Discord message
the bridge forwarded into Chatto can be edited afterwards, and the change is
pushed back through `ChattoClient.update_message()`.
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
            remote_message_id=str(message.id),
        )

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        """Push a Discord-side edit back into the Chatto message it came from."""
        # Never react to the bridge's own webhook messages.
        if before.author.bot or before.webhook_id is not None:
            return
        if self._is_own_output(before):
            return
        if before.guild is None or before.guild.id != self.bot.guild_id:
            return
        # Discord also fires on_message_edit for embed unfurls, where the text
        # is unchanged. Only mirror real content changes.
        if before.content == after.content:
            return

        link = self.bot.bridge_map.get_chatto_message_id(
            "discord", before.channel.id, str(before.id)
        )
        if link is None:
            log.debug("no chatto link for edited discord message %s", before.id)
            return
        room_id, chatto_message_id = link

        # Reproduce the same "**author**: text" shape the original post used,
        # otherwise the prefix would be lost on every edit.
        body = f"**{after.author.display_name}**: {after.content or ''}"

        try:
            await self.bot.engine.call_chatto(
                lambda c: c.update_message(room_id, chatto_message_id, body=body)
            )
            log.info(
                "mirrored discord edit of %s into chatto message %s/%s",
                before.id,
                room_id,
                chatto_message_id,
            )
        except Exception:
            log.exception(
                "failed to update chatto message %s/%s from discord edit",
                room_id,
                chatto_message_id,
            )

async def setup(bot: ChattoBridgeBot) -> None:
    await bot.add_cog(DiscordToChatto(bot))
