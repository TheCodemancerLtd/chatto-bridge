"""Forwards decoded Chatto room events into their linked Discord channel.

The `NatsListener` cog owns the NATS subscription and dispatches
`chatto_room_event` (a `chatto_bridge.events.RoomEvent`). This cog's
listener does the routing:

    RoomEvent.room_id  ── BridgeMap ──▶  Discord channel

Chatto's `message_posted` event carries no plaintext body (the text travels in
a separately published, per-user-encrypted `MessageBodyEvent`), so this cog
fetches the decrypted message through Chatto's ConnectRPC API as the bot
account instead: `event.raw.id` ──▶ `ChattoClient.get_message()`.

Edits and reactions are logged but not yet mirrored — the switch statement is
the place to add them.
"""

from __future__ import annotations

import logging

from chatto_bridge.discord.bot import ChattoBridgeBot

import discord
from chatto_bridge.events import RoomEvent
from discord.ext import commands

log = logging.getLogger(__name__)

WEBHOOK_NAME = "chatto-bridge"


class ChattoToDiscord(commands.Cog):
    def __init__(self, bot: ChattoBridgeBot) -> None:
        self.bot = bot
        # Cache one webhook per Discord channel so we don't hit the API on
        # every forwarded message.
        self._webhooks: dict[int, discord.Webhook] = {}
        # Chatto user id of the bridge's own bot account, resolved lazily.
        # Used to avoid echoing bridged Discord messages back into Discord.
        self._self_user_id: str | None = None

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
        else:
            log.debug("unhandled event_type=%s room=%s", event.event_type, event.room_id)

    async def _forward_message_posted(self, channel_id: int, event: RoomEvent) -> None:
        event_id = getattr(event.raw, "id", None)
        if not event_id:
            log.warning("message_posted without envelope id, skipping")
            return

        try:
            message = await self.bot.engine.chatto.get_message(event.room_id, event_id)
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

        webhook = await self._get_webhook(channel_id)
        if webhook is None:
            log.warning("no webhook available for channel %s", channel_id)
            return

        author_display = await self._display_name(message.actor_id)

        try:
            await webhook.send(content=body, username=author_display)
            log.info("forwarded chatto message %s to channel %s", event_id, channel_id)
        except discord.HTTPException:
            log.exception("failed to forward chatto message to discord")

    async def _is_own_message(self, actor_id: str) -> bool:
        """True when the actor is the bridge's own Chatto bot account."""
        if self._self_user_id is None:
            try:
                me = await self.bot.engine.chatto.me()
                self._self_user_id = getattr(me, "id", None) or ""
            except Exception:
                log.debug("could not resolve the bridge's own chatto user id", exc_info=True)
                self._self_user_id = ""
        return bool(self._self_user_id) and actor_id == self._self_user_id

    async def _display_name(self, actor_id: str) -> str:
        """Best-effort display name for a Chatto user id."""
        if not actor_id:
            return "chatto"
        try:
            members = await self.bot.engine.chatto.batch_get_users([actor_id])
        except Exception:
            log.debug("could not resolve display name for %s", actor_id, exc_info=True)
            return actor_id
        if not members:
            return actor_id
        member = members[0]
        user = getattr(member, "user", None)
        if user is not None:
            for attr in ("display_name", "login", "id"):
                value = getattr(user, attr, None)
                if value:
                    return str(value)
        return actor_id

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
