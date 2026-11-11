"""Forwards inbound Discord messages into their linked Chatto room via the engine.

Inbound messages are registered with the engine, which handles the Chatto
posting. This keeps the plugin architecture consistent — the plugin doesn't
bypass the engine for outbound operations.

Edits are mirrored using the persistent message link table: a Discord message
the bridge forwarded into Chatto can be edited afterwards, and the change is
pushed back through `ChattoClient.update_message()`.

Discord replies become real Chatto replies: when the replied-to message has a
known Chatto counterpart in the link table, its ID is passed as `in_reply_to`,
and the `<@id>` ping the Discord client pins into reply content is stripped.
When the reply target is unknown (old message, never bridged), the raw mention
survives in the text — it's the only remaining context.
"""

from __future__ import annotations

import logging
import re

from chatto_bridge.discord.bot import ChattoBridgeBot

import discord
from discord.ext import commands

log = logging.getLogger(__name__)

SETTING_KEY = "forward_bots"

# The mention the Discord client pins at the front of a reply's content,
# e.g. "<@494419246999142401> some text" (optionally with a `!` discriminator).
_REPLY_PING_RE = re.compile(r"^<@!?(\d+)>\s*")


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

    def _resolve_reply_target(self, message: discord.Message) -> str | None:
        """Map a Discord reply reference to the linked Chatto message ID.

        Works for both targets: a webhook message the bridge posted
        (origin='chatto') and a real user message the bridge carried into
        Chatto (origin='discord'). Returns None when there is no reply, the
        target isn't linked, or the target lives in a different room (e.g.
        after the channel was re-linked).
        """
        ref = message.reference
        if ref is None or ref.message_id is None:
            return None

        room_id = self.bot.bridge_map.room_for_channel("discord", message.channel.id)
        if room_id is None:
            return None

        link = self.bot.bridge_map.get_any_chatto_message_id(
            "discord", message.channel.id, str(ref.message_id)
        )
        if link is None:
            # Reply target predates the link table or was never bridged;
            # fall back to plain text and keep the mention as context.
            log.debug(
                "reply target %s has no chatto link; posting without reply",
                ref.message_id,
            )
            return None
        if link[0] != room_id:
            log.debug(
                "reply target %s lives in room %s, not %s; cross-room reply dropped",
                ref.message_id,
                link[0],
                room_id,
            )
            return None
        return link[1]

    def _strip_reply_ping(self, message: discord.Message) -> str:
        """Remove the leading `<@id>` ping from reply content.

        Only called when the reply resolved to a real Chatto reply. When the
        referenced message isn't in the cache (old webhook messages often
        aren't), any leading mention is stripped anyway — the reply UI pins
        exactly one mention of the replied-to author, and leaving it in
        would render as literal `<@digits>` on the Chatto side.
        """
        content = (message.content or "").lstrip()
        m = _REPLY_PING_RE.match(content)
        if not m:
            return message.content or ""

        resolved = getattr(message.reference, "resolved_message", None) or getattr(
            message.reference, "cached_message", None
        )
        ref_author_id = None
        if resolved is not None and resolved.author is not None:
            ref_author_id = str(resolved.author.id)
        if ref_author_id is not None and m.group(1) != ref_author_id:
            # Leading mention points at someone else — typed by the user,
            # not pinned by the reply UI. Keep it.
            return message.content or ""
        return content[m.end():]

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

        in_reply_to = self._resolve_reply_target(message)
        content = message.content or ""
        if in_reply_to is not None:
            content = self._strip_reply_ping(message)

        self.bot.engine.register_inbound(
            "discord",
            message.channel.id,
            content,
            message.author.display_name,
            remote_message_id=str(message.id),
            in_reply_to=in_reply_to,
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
