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

Discord attachments are forwarded as real Chatto attachments: each attachment
is downloaded (within a size cap), staged in a temp file, and handed to the
engine, which uploads it via `ChattoClient.upload_attachment()` and includes
the resulting asset IDs in `post_message(attachment_asset_ids=...)`. The
engine owns the temp files from that point and deletes them after upload.
"""

from __future__ import annotations

import logging
import os
import re
import tempfile

from chatto_bridge.discord.bot import ChattoBridgeBot

import discord
from discord.ext import commands

log = logging.getLogger(__name__)

SETTING_KEY = "forward_bots"

# The mention the Discord client pins at the front of a reply's content,
# e.g. "<@494419246999142401> some text" (optionally with a `!` discriminator).
_REPLY_PING_RE = re.compile(r"^<@!?(\d+)>\s*")

# Attachments above this size are skipped (bytes). Discord's own non-Nitro
# upload limit is 25 MiB; staying at 20 MiB keeps uploads comfortable on a
# small host and avoids pointless buffering of huge files.
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_ATTACHMENTS_PER_MESSAGE = 10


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

    async def _stage_attachments(self, message: discord.Message) -> list[tuple[str, str, str]]:
        """Download message attachments into temp files for the engine to upload.

        Returns a list of (file_path, filename, content_type) tuples. The
        engine deletes the temp files after uploading them. Oversized or
        undownloadable attachments are skipped with a log line and a note
        appended to the body by the caller.
        """
        staged: list[tuple[str, str, str]] = []
        skipped_notes: list[str] = []

        for att in message.attachments[:MAX_ATTACHMENTS_PER_MESSAGE]:
            if att.size > MAX_ATTACHMENT_BYTES:
                log.warning(
                    "attachment %s (%s) is %d bytes, above the %d byte cap; skipping",
                    att.id,
                    att.filename,
                    att.size,
                    MAX_ATTACHMENT_BYTES,
                )
                skipped_notes.append(f"[attachment: {att.filename} — too large to forward]")
                continue
            try:
                data = await att.read()
            except Exception:
                log.exception("failed to download attachment %s (%s)", att.id, att.filename)
                skipped_notes.append(f"[attachment: {att.filename} — download failed]")
                continue

            suffix = os.path.splitext(att.filename)[1] or ".bin"
            tmp = tempfile.NamedTemporaryFile(
                prefix="bridge-attach-", suffix=suffix, delete=False
            )
            try:
                tmp.write(data)
            finally:
                tmp.close()
            staged.append((tmp.name, att.filename, att.content_type or ""))
            log.info(
                "staged attachment %s (%s, %d bytes) at %s",
                att.id,
                att.filename,
                att.size,
                tmp.name,
            )

        extra = message.attachments[MAX_ATTACHMENTS_PER_MESSAGE:]
        if extra:
            skipped_notes.append(
                f"[attachments: {len(extra)} more omitted — per-message limit]"
            )

        if skipped_notes:
            staged.append(("", "\n".join(skipped_notes), ""))
        return staged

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

        attachments: list[tuple[str, str, str]] = []
        if message.attachments:
            attachments = await self._stage_attachments(message)
            # A body that is only skipped-attachment notes would otherwise
            # post as the author prefix with nothing else; ensure a base body.
            if not content and attachments:
                content = "(attachment)"

        self.bot.engine.register_inbound(
            "discord",
            message.channel.id,
            content,
            message.author.display_name,
            remote_message_id=str(message.id),
            in_reply_to=in_reply_to,
            attachments=attachments,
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
