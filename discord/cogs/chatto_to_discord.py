"""Forwards decoded Chatto room events into their linked Discord channel.

The `NatsListener` cog owns the NATS subscription and dispatches
`chatto_room_event` (a `chatto_bridge.events.RoomEvent`). This cog's
listener does the routing:

    RoomEvent.room_id  ── BridgeMap ──▶  Discord channel

Chatto's `message_posted` event carries no plaintext body (the text travels in
a separately published, per-user-encrypted `MessageBodyEvent`), so this cog
fetches the decrypted message through Chatto's ConnectRPC API as the bot
account instead: `event.raw.id` ──▶ `ChattoClient.get_message()`.

Every Chatto RPC goes through `engine.call_chatto()`, which re-logs in and
retries once when the session has expired.

Message edits are tracked via a persistent link table, allowing the bridge to
update Discord messages in place rather than posting duplicates.

Replies from Chatto are rendered as a `> **author**: snippet` block quote
above the forwarded text: Discord's webhook endpoint (Execute Webhook) does
not support `message_reference`, so a native reply is not possible from a
webhook. A native reply would require posting from the bot account itself,
losing the per-user webhook identity.
"""

from __future__ import annotations

import logging

from chatto_bridge.discord.bot import ChattoBridgeBot

import discord
from chatto_bridge.events import RoomEvent
from discord.ext import commands

log = logging.getLogger(__name__)

WEBHOOK_NAME = "chatto-bridge"

_QUOTE_SNIPPET_MAX = 120

class ChattoToDiscord(commands.Cog):
    def __init__(self, bot: ChattoBridgeBot) -> None:
        self.bot = bot
        # Cache one webhook per Discord channel so we don't hit the API on
        # every forwarded message.
        self._webhooks: dict[int, discord.Webhook] = {}
        # Chatto user id of the bridge's own bot account, resolved lazily.
        # Used to avoid echoing bridged Discord messages back into Discord.
        self._self_user_id: str | None = None
        # Cache Chatto user id -> (display_name, avatar_url) so a chatty
        # author does not cost one directory RPC per forwarded message.
        self._identities: dict[str, tuple[str, str | None]] = {}

    @commands.Cog.listener()
    async def on_chatto_room_event(self, event: RoomEvent) -> None:
        entries = self.bot.bridge_map.channels_for_room(event.room_id)
        channel_id: int | None = None
        for platform, cid in entries:
            if platform == "discord" and isinstance(cid, int):
                channel_id = cid
                break
        if channel_id is None:
            return

        if event.event_type == "message_posted":
            await self._forward_message_posted(channel_id, event)
        elif event.event_type == "message_edited":
            await self._forward_message_edited(channel_id, event)
        else:
            log.debug("unhandled event_type=%s room=%s", event.event_type, event.room_id)

    async def _forward_message_posted(self, channel_id: int, event: RoomEvent) -> None:
        event_id = getattr(event.raw, "id", None)
        if not event_id:
            log.warning("message_posted without envelope id, skipping")
            return

        try:
            message = await self.bot.engine.call_chatto(
                lambda c: c.get_message(event.room_id, event_id)
            )
        except Exception:
            log.exception("failed to fetch message %s/%s via API", event.room_id, event_id)
            return

        if message is None:
            log.warning("get_message returned nothing for %s/%s", event.room_id, event_id)
            return

        if await self._is_own_message(message.actor_id):
            log.debug("skipping echo of the bridge's own message %s", event_id)
            return

        body = (message.body or "").strip()
        if not body:
            log.debug("message %s has no text body, skipping", event_id)
            return

        quote = await self._reply_quote(event.room_id, message)
        if quote:
            body = quote + "\n" + body

        webhook = await self._get_webhook(channel_id)
        if webhook is None:
            log.warning("no webhook available for channel %s", channel_id)
            return

        author_display, avatar_url = await self._identity(message.actor_id)

        try:
            send_kwargs: dict[str, object] = {
                "content": body,
                "username": author_display,
                "wait": True,
            }
            if avatar_url:
                send_kwargs["avatar_url"] = avatar_url

            sent = await webhook.send(**send_kwargs)

            # Record the link so later edits can find this message again.
            self.bot.bridge_map.store_message_link(
                event.room_id,
                message.id,
                "discord",
                channel_id,
                str(sent.id),
                origin="chatto",
            )

            log.info(
                "forwarded chatto message %s to channel %s (Discord %s)",
                event_id,
                channel_id,
                sent.id,
            )
        except discord.HTTPException:
            log.exception("failed to forward chatto message to discord")

    async def _forward_message_edited(self, channel_id: int, event: RoomEvent) -> None:
        """Mirror a Chatto edit onto the Discord message it was forwarded to."""
        # The payload's event_id is the stable message ID; the envelope id
        # changes on every event, so it must not be used here.
        message_id = getattr(event.payload, "event_id", None)
        if not message_id:
            log.warning("message_edited without payload.event_id, skipping")
            return

        discord_id = self.bot.bridge_map.get_discord_message_id(
            event.room_id, message_id, "discord"
        )
        if discord_id is None:
            # Normal for messages that originated on Discord: those are real
            # user messages, which a webhook cannot edit.
            log.debug(
                "no editable discord message for chatto edit %s/%s",
                event.room_id,
                message_id,
            )
            return

        try:
            message = await self.bot.engine.call_chatto(
                lambda c: c.get_message(event.room_id, message_id)
            )
        except Exception:
            log.exception(
                "failed to fetch edited message %s/%s via API", event.room_id, message_id
            )
            return

        if message is None:
            log.warning(
                "get_message returned nothing for edited message %s/%s",
                event.room_id,
                message_id,
            )
            return

        body = (message.body or "").strip()
        if not body:
            log.debug("edited message %s has no text body, skipping", message_id)
            return

        # Re-attach the reply quote so an edit of a reply doesn't lose it.
        quote = await self._reply_quote(event.room_id, message)
        if quote:
            body = quote + "\n" + body

        try:
            webhook = await self._get_webhook(channel_id)
            if webhook is None:
                log.warning("no webhook available for channel %s", channel_id)
                return

            # edit_message() takes no username/avatar_url: the original author
            # attribution is preserved, which is what we want.
            await webhook.edit_message(int(discord_id), content=body)
            log.info(
                "edited chatto message %s in channel %s (Discord %s)",
                message_id,
                channel_id,
                discord_id,
            )
        except discord.NotFound:
            log.info(
                "discord message %s is gone; edit for %s/%s dropped",
                discord_id,
                event.room_id,
                message_id,
            )
        except discord.HTTPException:
            log.exception("failed to edit discord message %s", discord_id)

    async def _reply_quote(self, room_id: str, message) -> str | None:
        """Render a Chatto reply as a `> **author**: snippet` Discord quote.

        Webhooks cannot create native replies (Execute Webhook has no
        `message_reference`), so replies arriving from Chatto are represented
        as a block quote above the forwarded text instead. Returns None for
        plain, non-reply messages.
        """
        in_reply_to = getattr(message, "in_reply_to", None)
        if not in_reply_to:
            return None

        try:
            replied = await self.bot.engine.call_chatto(
                lambda c: c.get_message(room_id, in_reply_to)
            )
        except Exception:
            log.debug("could not fetch reply target %s", in_reply_to, exc_info=True)
            replied = None

        if replied is None:
            log.debug("reply target %s unavailable; forwarding without context", in_reply_to)
            return "> *(reply to an unavailable message)*"

        author_display, _avatar = await self._identity(getattr(replied, "actor_id", ""))
        snippet = (getattr(replied, "body", None) or "").strip()
        if not snippet:
            return "> *(reply to an empty message)*"

        first_line = snippet.splitlines()[0]
        if len(first_line) > _QUOTE_SNIPPET_MAX:
            first_line = first_line[: _QUOTE_SNIPPET_MAX - 3] + "..."
        return f"> **{author_display}**: {first_line}"

    async def _is_own_message(self, actor_id: str) -> bool:
        """True when the actor is the bridge's own Chatto bot account."""
        if self._self_user_id is None:
            try:
                me = await self.bot.engine.call_chatto(lambda c: c.me())
                self._self_user_id = getattr(me, "id", None) or ""
            except Exception:
                log.debug("could not resolve the bridge's own chatto user id", exc_info=True)
                self._self_user_id = ""
        return bool(self._self_user_id) and actor_id == self._self_user_id

    async def _identity(self, actor_id: str) -> tuple[str, str | None]:
        """Best-effort (display_name, avatar_url) for a Chatto user id."""
        if not actor_id:
            return "chatto", None
        cached = self._identities.get(actor_id)
        if cached is not None:
            return cached
        try:
            members = await self.bot.engine.call_chatto(
                lambda c: c.batch_get_users([actor_id])
            )
        except Exception:
            log.debug("could not resolve identity for %s", actor_id, exc_info=True)
            return actor_id, None
        if not members:
            return actor_id, None

        member = members[0]
        # batch_get_users may hand back a wrapper carrying `.user`, or a User
        # directly (as `me()` does). Accept either shape.
        user = getattr(member, "user", None) or member

        display_name: str | None = None
        for attr in ("display_name", "login", "id"):
            value = getattr(user, attr, None)
            if value:
                display_name = str(value)
                break

        raw_avatar = getattr(user, "avatar_url", None)
        avatar_url = str(raw_avatar) if raw_avatar else None

        identity = (display_name or actor_id, avatar_url)
        if display_name:
            self._identities[actor_id] = identity
        return identity

    async def _get_webhook(self, channel_id: int) -> discord.Webhook | None:
        cached = self._webhooks.get(channel_id)
        if cached is not None:
            return cached
        channel = self.bot.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            return None
        for existing in await channel.webhooks():
            if existing.name != WEBHOOK_NAME:
                continue
            if existing.token:
                self._webhooks[channel_id] = existing
                return existing
            # Webhooks from channel.webhooks() can come back without their
            # token, which makes them unusable for sending. Remove it and
            # create a fresh one below, which does return a token.
            log.info("replacing tokenless webhook %s in channel %s", existing.id, channel_id)
            try:
                await existing.delete(reason="chatto-bridge: replace tokenless webhook")
            except discord.HTTPException:
                log.exception("could not delete tokenless webhook %s", existing.id)
        try:
            created = await channel.create_webhook(name=WEBHOOK_NAME)
        except discord.HTTPException:
            log.exception("could not create webhook in channel %s", channel_id)
            return None
        self._webhooks[channel_id] = created
        return created

async def setup(bot: ChattoBridgeBot) -> None:
    await bot.add_cog(ChattoToDiscord(bot))
