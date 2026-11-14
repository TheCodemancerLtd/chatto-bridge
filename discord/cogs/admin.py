"""`/bridge …` slash commands with interactive room discovery."""

from __future__ import annotations

import logging

from chatto_bridge.discord.bot import ChattoBridgeBot
from chatto_bridge.discord.cogs.room_resolver import resolve_room_id

import discord
from discord import app_commands
from discord.ext import commands

log = logging.getLogger(__name__)

_DISCOVERY_TIMEOUT = 30
_MAX_RETRIES = 3


class Admin(commands.Cog):
    bridge_group = app_commands.Group(
        name="bridge",
        description="Manage the Discord ↔ Chatto bridge.",
        #comment below to access command without manage_server permisison
        #default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot: ChattoBridgeBot) -> None:
        self.bot = bot

    @bridge_group.command(name="link", description="Link a Chatto room to this channel.")
    @app_commands.describe(room_id="Chatto room ID or room URL; omit to browse rooms")
    async def link(
        self,
        interaction: discord.Interaction,
        room_id: str | None = None,
    ) -> None:
        channel_id = interaction.channel_id or 0

        if room_id is None or not room_id.strip():
            # Browse flow: show the room picker without a search term.
            if not self.bot.chatto_ready:
                await interaction.response.send_message(
                    "Bot is still starting up. Try again in a moment.",
                    ephemeral=True,
                )
                return
            await interaction.response.send_message("Fetching rooms…", ephemeral=True)
            await self._show_room_picker(interaction, channel_id, search=None)
            return

        raw = room_id.strip()
        resolved = resolve_room_id(raw)
        if resolved is None:
            log.warning(
                "link: could not extract a room id from %r (user=%s, channel=%s)",
                raw,
                interaction.user.id,
                channel_id,
            )
            await interaction.response.send_message(
                "Could not extract room ID from that input.",
                ephemeral=True,
            )
            return

        log.info(
            "link: input %r resolved to room id %r (user=%s, channel=%s)",
            raw,
            resolved,
            interaction.user.id,
            channel_id,
        )

        if not self.bot.chatto_ready:
            await interaction.response.send_message(
                "Bot is still starting up. Try again in a moment.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message("Fetching rooms…", ephemeral=True)

        # Exact match against the room list decides: link directly on a hit,
        # otherwise fall through to the picker with the input as search term.
        exact = await self._find_room_exact(resolved)
        if exact is not None:
            self.bot.bridge_map.link(exact.id, "discord", channel_id)
            log.info(
                "link: exact match %r (%s) linked to channel %s",
                exact.name,
                exact.id,
                channel_id,
            )
            await interaction.followup.send(
                f"Linked `{exact.name}` (`{exact.id}`) ↔ <#{channel_id}>",
                ephemeral=True,
            )
            return

        log.info(
            "link: room id %r does not match any room exactly; "
            "falling back to room picker (search=%r)",
            resolved,
            resolved,
        )
        await self._show_room_picker(interaction, channel_id, search=resolved)

    async def _find_room_exact(self, room_id: str):
        """Return the room whose id equals room_id, or None.

        Case-sensitive first; if that misses, one case-insensitive pass,
        since manually typed ids easily lose capitalisation. Returns None
        on any Chatto failure (caller logs and falls back to the picker).
        """
        try:
            rooms = await self.bot.engine.call_chatto(lambda c: c.list_rooms())
        except Exception:
            log.warning(
                "link: could not fetch room list to resolve %r", room_id, exc_info=True
            )
            return None

        for entry in rooms:
            room = getattr(entry, "room", None)
            if room is not None and getattr(room, "id", None) == room_id:
                return room
        lowered = room_id.lower()
        for entry in rooms:
            room = getattr(entry, "room", None)
            if room is not None and str(getattr(room, "id", "")).lower() == lowered:
                return room
        return None

    async def _show_room_picker(
        self,
        interaction: discord.Interaction,
        channel_id: int,
        search: str | None,
    ) -> None:
        try:
            rooms = await self.bot.engine.call_chatto(lambda c: c.list_rooms())
        except Exception:
            log.exception("list_rooms failed")
            await interaction.followup.send(
                "Failed to fetch Chatto rooms. Check connectivity.",
                ephemeral=True,
            )
            return

        total = len(rooms)
        candidates = []
        for entry in rooms:
            room = getattr(entry, "room", None)
            if room is None:
                log.warning("room entry has no .room attribute: %r", entry)
                continue
            if getattr(room, "archived", False):
                continue
            if getattr(room, "kind", None) == "ROOM_KIND_DM":
                continue
            if search is not None:
                haystack = f"{getattr(room, 'name', '')} {getattr(room, 'id', '')}".lower()
                if search.lower() not in haystack:
                    continue
            candidates.append(entry)

        log.info(
            "room picker: %d returned, %d after filter (search=%r, user=%s, channel=%s)",
            total,
            len(candidates),
            search,
            interaction.user.id,
            channel_id,
        )

        if not candidates:
            log.warning(
                "room picker: nothing usable (total=%d, search=%r, channel=%s)",
                total,
                search,
                channel_id,
            )
            label = f"matching '{search}'" if search else "available"
            await interaction.followup.send(
                f"No {label} rooms found.",
                ephemeral=True,
            )
            return

        # Build numbered list
        lines = [f"{i + 1}. {r.room.name} (`{r.room.id}`)" for i, r in enumerate(candidates)]
        prompt = (
            "Chatto rooms:\n"
            + "\n".join(lines)
            + f"\n\nReply with a number (1-{len(candidates)}) to link this channel."
        )

        await interaction.followup.send(prompt, ephemeral=True)

        for _attempt in range(_MAX_RETRIES):
            try:
                reply = await self.bot.wait_for(
                    "message",
                    timeout=_DISCOVERY_TIMEOUT,
                    check=lambda m: (
                        m.author.id == interaction.user.id
                        and m.channel.id == interaction.channel.id
                        and m.content.strip()
                    ),
                )
            except TimeoutError:
                await interaction.followup.send(
                    "Timed out. Run `/bridge link` again.", ephemeral=True
                )
                return

            content = reply.content.strip()
            if not content.isdigit():
                await interaction.followup.send(
                    f"Please reply with a number (1-{len(candidates)}).",
                    ephemeral=True,
                )
                continue

            idx = int(content) - 1
            if idx < 0 or idx >= len(candidates):
                await interaction.followup.send(
                    f"Please reply with a number (1-{len(candidates)}).",
                    ephemeral=True,
                )
                continue

            chosen = candidates[idx]
            self.bot.bridge_map.link(chosen.room.id, "discord", channel_id)
            await interaction.followup.send(
                f"Linked `{chosen.room.name}` (`{chosen.room.id}`) ↔ <#{channel_id}>",
                ephemeral=True,
            )
            return

        await interaction.followup.send("Too many invalid attempts. Try again.", ephemeral=True)

    @bridge_group.command(
        name="unlink",
        description="Unlink this channel from any Chatto room.",
    )
    async def unlink(self, interaction: discord.Interaction) -> None:
        removed = self.bot.bridge_map.unlink("discord", interaction.channel_id or 0)
        if removed:
            await interaction.response.send_message(
                f"Unlinked <#{interaction.channel_id}>",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                "This channel wasn't linked to any Chatto room.",
                ephemeral=True,
            )

    @bridge_group.command(name="list", description="Show all active bridge links.")
    async def list_(self, interaction: discord.Interaction) -> None:
        entries = self.bot.bridge_map.items()
        if not entries:
            await interaction.response.send_message("No bridge links configured.", ephemeral=True)
            return
        lines = [f"- `{room}` ↔ <#{channel}>" for room, _platform, channel in entries]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @bridge_group.command(
        name="forward_bots",
        description="Toggle mirroring other apps/webhooks into Chatto.",
    )
    @app_commands.describe(
        state="Omit to show the current setting, or set true/false"
    )

    async def forward_bots(
        self,
        interaction: discord.Interaction,
        state: bool | None = None,
    ) -> None:
        if state is None:
            current = self.bot.bridge_map.get_setting("forward_bots", "off") == "on"
            await interaction.response.send_message(
                f"Forwarding other apps/webhooks is currently **{'ON' if current else 'OFF'}**.",
                ephemeral=True,
            )
            return
        self.bot.bridge_map.set_setting("forward_bots", "on" if state else "off")
        await interaction.response.send_message(
            f"Forwarding other apps/webhooks is now **{'ON' if state else 'OFF'}**.",
            ephemeral=True,
        )

async def setup(bot: ChattoBridgeBot) -> None:
    await bot.add_cog(Admin(bot))
