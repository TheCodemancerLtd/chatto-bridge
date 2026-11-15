"""Bridge engine — manages plugin lifecycle and message routing.

Owns the Chatto client and bridge map. Plugins register inbound messages
through `register_inbound()` and receive outbound dispatch through
`send_outbound()` on the plugin.

Every Chatto RPC goes through `call_chatto()`, the single choke point for
talking to the server. chattolib >= 0.5.0b5 is bot-only: the bot key is a
long-lived bearer token, so there is no session to refresh — an auth
failure means the key is wrong or was revoked and is surfaced as such.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.metadata
import logging
import os
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, TypeVar

from chattolib import ChattoAuthError, ChattoClient

from chatto_bridge.config import CoreConfig
from chatto_bridge.mapping import BridgeMap
from chatto_bridge.plugin import BridgePlugin

if TYPE_CHECKING:
    pass

log = logging.getLogger(__name__)

T = TypeVar("T")


class BridgeEngine:
    """Central orchestrator: Chatto client, bridge map, plugin lifecycle."""

    def __init__(self, config: CoreConfig) -> None:
        self.config = config
        self._plugins: dict[str, BridgePlugin] = {}
        self._chatto: ChattoClient | None = None
        self._chatto_ready = False
        self._bridge_map = BridgeMap(config.bridge_map, path="chatto-bridge.db")
        self._pending_tasks: set[asyncio.Task] = set()

    @property
    def chatto(self) -> ChattoClient:
        if self._chatto is None:
            raise RuntimeError("Chatto client not initialized. Call start() first.")
        return self._chatto

    @property
    def chatto_ready(self) -> bool:
        return self._chatto_ready

    @property
    def bridge_map(self) -> BridgeMap:
        return self._bridge_map

    @property
    def plugins(self) -> dict[str, BridgePlugin]:
        return self._plugins

    # -- chatto session -----------------------------------------------------

    async def call_chatto(self, op: Callable[[ChattoClient], Awaitable[T]]) -> T:
        """Run `op(client)` against Chatto.

        Usage:
            rooms = await engine.call_chatto(lambda c: c.list_rooms())

        Bot keys do not expire, so there is nothing to retry on an auth
        failure: it is logged loudly and re-raised for the caller to handle.
        """
        try:
            return await op(self.chatto)
        except ChattoAuthError:
            log.error(
                "chatto rejected the bot key at %s; check CHATTO_BOT_KEY",
                self.config.chatto_base_url,
            )
            raise

    async def start(self) -> None:
        """Initialize Chatto client and start all plugins."""
        # chattolib >= 0.5.0b5 is bot-only: the bot key is used directly as
        # a bearer token (no username/password login round-trip).
        self._chatto = ChattoClient(
            token=self.config.chatto_bot_key,
            base_url=self.config.chatto_base_url,
        )
        self._chatto_ready = True
        log.info("connected to chatto at %s", self.config.chatto_base_url)

        for plugin_name in self.config.plugins:
            plugin = self._load_plugin(plugin_name)
            if plugin is not None:
                await plugin.start(self)
                self._plugins[plugin.name] = plugin
                log.info("started plugin: %s", plugin.name)

    async def stop(self) -> None:
        """Stop all plugins and close Chatto client."""
        for name, plugin in list(self._plugins.items()):
            try:
                await plugin.stop()
                log.info("stopped plugin: %s", name)
            except Exception:
                log.exception("error stopping plugin %s", name)
        self._plugins.clear()

        if self._chatto is not None:
            try:
                await self._chatto.close()
            except Exception:
                log.exception("error closing chatto client")
            self._chatto = None
            self._chatto_ready = False

        self._bridge_map.close()

    def _load_plugin(self, name: str) -> BridgePlugin | None:
        """Load a plugin by name using entry points or direct import."""
        try:
            entry_point = None
            for ep in importlib.metadata.entry_points().select(group="chatto_bridge.plugins"):
                if ep.name == name:
                    entry_point = ep
                    break
            if entry_point is not None:
                factory = entry_point.load()
                return factory()
        except Exception:
            log.exception("failed to load plugin %s via entry point", name)

        # Fallback: try direct import from chatto_bridge.{name}.plugin
        try:
            module = importlib.import_module(f"chatto_bridge.{name}.plugin")
            cls_name = f"{name.capitalize()}Plugin"
            if hasattr(module, cls_name):
                return getattr(module, cls_name)()
        except ImportError:
            pass
        except Exception:
            log.exception("failed to load plugin %s via direct import", name)

        log.error("could not load plugin: %s", name)
        return None

    def register_inbound(
        self,
        platform: str,
        channel_id: str | int,
        content: str,
        author: str,
        remote_message_id: str | None = None,
        in_reply_to: str | None = None,
        attachments: list[tuple[str, str, str]] | None = None,
    ) -> None:
        """Register an inbound message from a platform for processing.

        `in_reply_to`, when set, is the Chatto message ID the sender replied
        to, so Chatto renders a real reply thread instead of a bare mention.

        `attachments`, when set, is a list of (file_path, filename,
        content_type) tuples pointing at staged temp files. The engine
        uploads each one as a Chatto asset before posting and DELETES the
        temp files afterwards — callers must not touch them once handed
        over. Entries with an empty file_path are treated as plain-text
        notes and appended to the body.
        """
        room_id = self._bridge_map.room_for_channel(platform, channel_id)
        if room_id is None:
            log.debug("no room mapping for %s channel %s", platform, channel_id)
            # Clean up any staged files — nothing will consume them.
            for path, _filename, _ctype in attachments or []:
                if path:
                    self._discard_temp_file(path)
            return

        body = f"**{author}**: {content}"
        task = asyncio.create_task(
            self._post_to_chatto(
                room_id,
                body,
                platform,
                channel_id,
                remote_message_id,
                in_reply_to,
                attachments,
            )
        )
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)

    def _discard_temp_file(self, path: str) -> None:
        try:
            os.unlink(path)
        except OSError:
            log.debug("could not remove temp file %s", path, exc_info=True)

    async def _upload_attachments(
        self, room_id: str, attachments: list[tuple[str, str, str]]
    ) -> tuple[list[str], list[str]]:
        """Upload staged files as Chatto assets.

        Returns (asset_ids, skipped_notes). Notes describe files that could
        not be uploaded, for appending to the body so Chatto readers see
        what didn't come across. Every temp file is deleted, uploaded or
        not.
        """
        asset_ids: list[str] = []
        notes: list[str] = []

        for file_path, filename, content_type in attachments:
            # Pure-note entries carry no file: the cog uses them to surface
            # skipped attachments (too large, download failed) in the body.
            if not file_path:
                notes.append(filename)
                continue

            # NOTE: upload_attachment returns an Asset; the ID field is
            # assumed to be `.id` — verify with:
            #   python -c "from chattolib import Asset; \
            #              print([a for a in dir(Asset) if not a.startswith('_')])"
            try:
                asset = await self.call_chatto(
                    lambda c: c.upload_attachment(
                        room_id,
                        file_path,
                        content_type=content_type or "",
                        filename=filename,
                    )
                )
                asset_id = getattr(asset, "id", None)
                if not asset_id:
                    log.warning(
                        "asset upload for %s returned no id (got %r); "
                        "passing it as a body note instead",
                        filename,
                        asset,
                    )
                    notes.append(f"[attachment: {filename} — upload gave no asset id]")
                    continue
                asset_ids.append(str(asset_id))
                log.info(
                    "uploaded attachment %s (%d bytes) as asset %s in room %s",
                    filename,
                    os.path.getsize(file_path),
                    asset_id,
                    room_id,
                )
            except Exception:
                log.exception("failed to upload attachment %s", filename)
                notes.append(f"[attachment: {filename} — upload failed]")
            finally:
                self._discard_temp_file(file_path)

        return asset_ids, notes

    async def _post_to_chatto(
        self,
        room_id: str,
        body: str,
        platform: str | None = None,
        channel_id: str | int | None = None,
        remote_message_id: str | None = None,
        in_reply_to: str | None = None,
        attachments: list[tuple[str, str, str]] | None = None,
    ) -> None:
        """Post a message to Chatto.

        When the originating platform message ID is known, the resulting Chatto
        message is recorded in the link table so later edits on that platform
        can be pushed back into Chatto. When `in_reply_to` is set, the post is
        created as a real reply to that Chatto message. Staged attachment
        files are uploaded first and passed as `attachment_asset_ids`.
        """
        asset_ids: list[str] = []
        notes: list[str] = []

        if attachments:
            asset_ids, notes = await self._upload_attachments(room_id, attachments)
            if notes:
                body = body + "\n" + "\n".join(notes)

        kwargs: dict[str, object] = {}
        if in_reply_to:
            kwargs["in_reply_to"] = in_reply_to
        if asset_ids:
            kwargs["attachment_asset_ids"] = asset_ids

        try:
            message = await self.call_chatto(
                lambda c: c.post_message(room_id=room_id, body=body, **kwargs)
            )
        except Exception:
            log.exception("failed to post to chatto room %s", room_id)
            return

        if (
            message is None
            or platform is None
            or channel_id is None
            or remote_message_id is None
        ):
            return

        self._bridge_map.store_message_link(
            room_id,
            message.id,
            platform,
            channel_id,
            remote_message_id,
            origin=platform,
        )

    async def send_outbound(
        self,
        room_id: str,
        content: str,
        author: str,
    ) -> None:
        """Dispatch a message to all platforms linked to a room."""
        targets = self._bridge_map.channels_for_room(room_id)
        for platform, channel_id in targets:
            plugin = self._plugins.get(platform)
            if plugin is None:
                log.warning("no plugin for platform %s", platform)
                continue
            try:
                await plugin.send_outbound(room_id, channel_id, content, author)
            except Exception:
                log.exception("failed to send outbound to %s channel %s", platform, channel_id)

    async def run(self) -> None:
        """Start the engine and run all plugins that provide a run loop."""
        await self.start()

        for plugin in self._plugins.values():
            await plugin.run(self)
