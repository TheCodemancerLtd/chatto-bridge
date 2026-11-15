"""In-memory bidirectional mapping between Chatto rooms and platform channels.

Supports one-to-many: one Chatto room bridges to channels on multiple
platforms.  The initial mapping is loaded from the ``BRIDGE_MAP`` env var
(parsed by ``CoreConfig``) and can be mutated at runtime.  When a database
path is provided, the map is persisted to SQLite on every mutation.

A small ``settings`` key-value store lives in the same database for
runtime-togglable options (e.g. ``forward_bots``).
Message links track which Discord messages correspond to which Chatto
messages, enabling edit propagation and reply resolution.
"""

from __future__ import annotations

import logging
import sqlite3
from threading import RLock

log = logging.getLogger(__name__)

class Persistence:
    """SQLite-backed storage for the bridge map and settings.

    Schema:
        bridges (room_id TEXT, platform TEXT, channel_id TEXT,
                 PRIMARY KEY (room_id, platform))
        settings (key TEXT PRIMARY KEY, value TEXT)
        message_links (room_id TEXT, chatto_message_id TEXT, platform TEXT,
                       channel_id TEXT, remote_message_id TEXT, created_at INTEGER,
                       PRIMARY KEY (room_id, chatto_message_id, platform))
        UNIQUE INDEX on (platform, channel_id)
    """

    def __init__(self, path: str) -> None:
        self._conn = sqlite3.connect(path)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._ensure_schema()
        self._conn.commit()

    def _ensure_schema(self) -> None:
        # Check if bridges table already exists and needs migration
        tables = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='bridges'"
        ).fetchall()

        if tables:
            # Table exists — check if it needs migration
            cursor = self._conn.execute("PRAGMA table_info(bridges)").fetchall()
            column_names = [col[1] for col in cursor]
            if "platform" not in column_names:
                log.info("migrating bridges table: adding platform column")
                # Add platform column with default
                self._conn.execute(
                    "ALTER TABLE bridges ADD COLUMN platform TEXT NOT NULL DEFAULT 'discord'"
                )
                # Rebuild table with proper constraints
                self._conn.execute(
                    "CREATE TABLE bridges_new "
                    "(room_id TEXT NOT NULL, platform TEXT NOT NULL, "
                    "channel_id TEXT NOT NULL, PRIMARY KEY (room_id, platform))"
                )
                self._conn.execute(
                    "INSERT INTO bridges_new (room_id, platform, channel_id) "
                    "SELECT room_id, platform, CAST(channel_id AS TEXT) FROM bridges"
                )
                self._conn.execute("DROP TABLE bridges")
                self._conn.execute("ALTER TABLE bridges_new RENAME TO bridges")
                self._conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS bridges_channel_unique "
                    "ON bridges (platform, channel_id)"
                )
            else:
                # Table exists with correct schema, just ensure index
                self._conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS bridges_channel_unique "
                    "ON bridges (platform, channel_id)"
                )
        else:
            # Table doesn't exist — create with new schema
            self._conn.execute(
                "CREATE TABLE bridges "
                "(room_id TEXT NOT NULL, platform TEXT NOT NULL, "
                "channel_id TEXT NOT NULL, PRIMARY KEY (room_id, platform))"
            )
            self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS bridges_channel_unique "
                "ON bridges (platform, channel_id)"
            )

        # Runtime-togglable options (e.g. the /bridge forward_bots switch).
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )

        # Message links table for edit propagation.
        # `origin` records which side authored the message: 'chatto' for
        # messages the bridge forwarded into Discord (webhook messages, which
        # the webhook may edit), or a platform name like 'discord' for messages
        # that came from that platform (real user messages, which the webhook
        # must never try to edit).
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS message_links "
            "(room_id TEXT NOT NULL, "
            "chatto_message_id TEXT NOT NULL, "
            "platform TEXT NOT NULL, "
            "channel_id TEXT NOT NULL, "
            "remote_message_id TEXT NOT NULL, "
            "created_at INTEGER NOT NULL, "
            "origin TEXT NOT NULL DEFAULT 'chatto', "
            "PRIMARY KEY (room_id, chatto_message_id, platform))"
        )
        # Migration for databases created before the origin column existed.
        cols = [
            row[1]
            for row in self._conn.execute("PRAGMA table_info(message_links)").fetchall()
        ]
        if "origin" not in cols:
            log.info("migrating message_links: adding origin column")
            self._conn.execute(
                "ALTER TABLE message_links ADD COLUMN origin TEXT NOT NULL DEFAULT 'chatto'"
            )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_remote_msg "
            "ON message_links (platform, channel_id, remote_message_id)"
        )

    def load_bridges(self) -> dict[tuple[str, str], str | int]:
        rows = self._conn.execute("SELECT room_id, platform, channel_id FROM bridges").fetchall()
        result: dict[tuple[str, str], str | int] = {}
        for room_id, platform, channel_id in rows:
            cid: str | int = int(channel_id) if _is_int(channel_id) else channel_id
            result[(room_id, platform)] = cid
        return result

    def load_settings(self) -> dict[str, str]:
        rows = self._conn.execute("SELECT key, value FROM settings").fetchall()
        return {key: value for key, value in rows}

    def set_setting(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            (key, value),
        )
        self._conn.commit()

    def upsert_bridge(self, room_id: str, platform: str, channel_id: str | int) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO bridges (room_id, platform, channel_id) VALUES (?, ?, ?)",
            (room_id, platform, str(channel_id)),
        )
        self._conn.commit()

    def delete_by_room(self, room_id: str) -> bool:
        cursor = self._conn.execute("DELETE FROM bridges WHERE room_id = ?", (room_id,))
        self._conn.commit()
        return cursor.rowcount > 0

    def delete_by_platform_channel(self, platform: str, channel_id: str | int) -> bool:
        cursor = self._conn.execute(
            "DELETE FROM bridges WHERE platform = ? AND channel_id = ?",
            (platform, str(channel_id)),
        )
        self._conn.commit()
        return cursor.rowcount > 0

    def delete_by_room_platform(self, room_id: str, platform: str) -> bool:
        cursor = self._conn.execute(
            "DELETE FROM bridges WHERE room_id = ? AND platform = ?",
            (room_id, platform),
        )
        self._conn.commit()
        return cursor.rowcount > 0

    # -- message links for edit propagation ----------------------------------

    def store_message_link(
        self,
        room_id: str,
        chatto_message_id: str,
        platform: str,
        channel_id: str | int,
        remote_message_id: str,
        origin: str = "chatto",
    ) -> None:
        """Record the platform message that corresponds to a Chatto message."""
        import time

        self._conn.execute(
            "INSERT OR REPLACE INTO message_links "
            "(room_id, chatto_message_id, platform, channel_id, "
            "remote_message_id, created_at, origin) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                room_id,
                chatto_message_id,
                platform,
                str(channel_id),
                remote_message_id,
                int(time.time()),
                origin,
            ),
        )
        self._conn.commit()

    def get_discord_message_id(
        self,
        room_id: str,
        chatto_message_id: str,
        platform: str,
    ) -> str | None:
        """Return the platform message ID for a Chatto message.

        Only rows the bridge itself authored (origin='chatto') are returned —
        those are the only messages a webhook is allowed to edit.
        """
        cursor = self._conn.execute(
            "SELECT remote_message_id FROM message_links "
            "WHERE room_id = ? AND chatto_message_id = ? AND platform = ? "
            "AND origin = 'chatto'",
            (room_id, chatto_message_id, platform),
        )
        row = cursor.fetchone()
        return row[0] if row else None

    def get_chatto_message_id(
        self,
        platform: str,
        channel_id: str | int,
        remote_message_id: str,
    ) -> tuple[str, str] | None:
        """Return (room_id, chatto_message_id) for a platform-native message.

        Only rows that originated on that platform are returned, so edits to
        webhook messages never bounce back into Chatto.
        """
        cursor = self._conn.execute(
            "SELECT room_id, chatto_message_id FROM message_links "
            "WHERE platform = ? AND channel_id = ? AND remote_message_id = ? "
            "AND origin = ?",
            (platform, str(channel_id), remote_message_id, platform),
        )
        row = cursor.fetchone()
        return (row[0], row[1]) if row else None

    def get_any_chatto_message_id(
        self,
        platform: str,
        channel_id: str | int,
        remote_message_id: str,
    ) -> tuple[str, str] | None:
        """Return (room_id, chatto_message_id) for a platform message, any origin.

        Unlike get_chatto_message_id this ignores `origin`, so a Discord
        reply can attach to both kinds of messages: webhook messages the
        bridge itself posted (origin='chatto') and real user messages the
        bridge carried into Chatto (origin='discord').
        """
        cursor = self._conn.execute(
            "SELECT room_id, chatto_message_id FROM message_links "
            "WHERE platform = ? AND channel_id = ? AND remote_message_id = ?",
            (platform, str(channel_id), remote_message_id),
        )
        row = cursor.fetchone()
        return (row[0], row[1]) if row else None

    def get_any_discord_message_id(
        self,
        room_id: str,
        chatto_message_id: str,
        platform: str,
    ) -> str | None:
        """Return the platform message ID for a Chatto message, any origin.

        Unlike get_discord_message_id this also returns links with
        origin=<platform>, i.e. real user messages the bridge carried into
        Chatto. Needed for reply propagation coming from Chatto.
        """
        cursor = self._conn.execute(
            "SELECT remote_message_id FROM message_links "
            "WHERE room_id = ? AND chatto_message_id = ? AND platform = ?",
            (room_id, chatto_message_id, platform),
        )
        row = cursor.fetchone()
        return row[0] if row else None

    def delete_old_messages(self, older_than_seconds: int = 86400 * 7) -> int:
        """Delete message links older than threshold (default: 7 days). Returns count."""
        import time
        cutoff = int(time.time()) - older_than_seconds
        cursor = self._conn.execute(
            "DELETE FROM message_links WHERE created_at < ?",
            (cutoff,),
        )
        self._conn.commit()
        return cursor.rowcount

    def close(self) -> None:
        self._conn.close()

def _is_int(value: str) -> bool:
    return value.isdigit()

class BridgeMap:
    def __init__(
        self,
        bridge_map: dict[tuple[str, str], str | int] | None = None,
        path: str | None = None,
    ) -> None:
        self._lock = RLock()
        self._persist: Persistence | None = None

        if path is not None:
            self._persist = Persistence(path)
            persisted = self._persist.load_bridges()
            if persisted:
                log.info("loaded %d bridge map entries from %s", len(persisted), path)
            settings = self._persist.load_settings()
        else:
            persisted = {}
            settings = {}

        # Env var takes precedence
        if bridge_map:
            persisted.update(bridge_map)

        self._room_platform_to_channel: dict[tuple[str, str], str | int] = persisted
        self._platform_channel_to_room: dict[tuple[str, str | int], str] = {
            (platform, channel): room for (room, platform), channel in persisted.items()
        }
        self._settings: dict[str, str] = settings

    # -- persistence --------------------------------------------------------

    def _persist_link(self, room_id: str, platform: str, channel_id: str | int) -> None:
        if self._persist is not None:
            try:
                self._persist.upsert_bridge(room_id, platform, channel_id)
            except Exception:
                log.exception(
                    "failed to persist bridge link %s/%s -> %s",
                    room_id,
                    platform,
                    channel_id,
                )

    def _persist_delete(self, platform: str, channel_id: str | int) -> None:
        if self._persist is not None:
            try:
                self._persist.delete_by_platform_channel(platform, channel_id)
            except Exception:
                log.exception(
                    "failed to persist bridge delete for %s/%s",
                    platform,
                    channel_id,
                )

    def close(self) -> None:
        if self._persist is not None:
            self._persist.close()

    # -- settings -----------------------------------------------------------

    def get_setting(self, key: str, default: str = "") -> str:
        with self._lock:
            return self._settings.get(key, default)

    def set_setting(self, key: str, value: str) -> None:
        with self._lock:
            self._settings[key] = value
            if self._persist is not None:
                try:
                    self._persist.set_setting(key, value)
                except Exception:
                    log.exception("failed to persist setting %s=%s", key, value)

    # -- message links ------------------------------------------------------

    def store_message_link(
        self,
        room_id: str,
        chatto_message_id: str,
        platform: str,
        channel_id: str | int,
        remote_message_id: str,
        origin: str = "chatto",
    ) -> None:
        """Record the platform message that corresponds to a Chatto message."""
        if self._persist is not None:
            try:
                self._persist.store_message_link(
                    room_id,
                    chatto_message_id,
                    platform,
                    channel_id,
                    remote_message_id,
                    origin,
                )
            except Exception:
                log.exception(
                    "failed to store message link %s/%s -> %s/%s",
                    room_id,
                    chatto_message_id,
                    platform,
                    channel_id,
                )

    def get_discord_message_id(
        self,
        room_id: str,
        chatto_message_id: str,
        platform: str,
    ) -> str | None:
        """Return the platform message ID for a Chatto message, if editable."""
        if self._persist is not None:
            return self._persist.get_discord_message_id(room_id, chatto_message_id, platform)
        return None

    def get_chatto_message_id(
        self,
        platform: str,
        channel_id: str | int,
        remote_message_id: str,
    ) -> tuple[str, str] | None:
        """Return (room_id, chatto_message_id) for a platform-native message."""
        if self._persist is not None:
            return self._persist.get_chatto_message_id(platform, channel_id, remote_message_id)
        return None

    def get_any_chatto_message_id(
        self,
        platform: str,
        channel_id: str | int,
        remote_message_id: str,
    ) -> tuple[str, str] | None:
        """Return (room_id, chatto_message_id) for a platform message, any origin.

        Used for reply resolution: a Discord reply may target either a
        webhook message (origin='chatto') or a real user message
        (origin='discord'); both have a Chatto counterpart to reply to.
        """
        if self._persist is not None:
            return self._persist.get_any_chatto_message_id(
                platform, channel_id, remote_message_id
            )
        return None

    def get_any_discord_message_id(
        self,
        room_id: str,
        chatto_message_id: str,
        platform: str,
    ) -> str | None:
        """Return the platform message ID for a Chatto message, any origin."""
        if self._persist is not None:
            return self._persist.get_any_discord_message_id(
                room_id, chatto_message_id, platform
            )
        return None

    # -- lookup -------------------------------------------------------------

    def channels_for_room(self, room_id: str) -> list[tuple[str, str | int]]:
        """Return all (platform, channel_id) pairs for a Chatto room."""
        with self._lock:
            return [
                (platform, channel)
                for (room, platform), channel in self._room_platform_to_channel.items()
                if room == room_id
            ]

    def room_for_channel(self, platform: str, channel_id: str | int) -> str | None:
        """Return the Chatto room for a platform channel, or None."""
        with self._lock:
            return self._platform_channel_to_room.get((platform, channel_id))

    # -- mutation -----------------------------------------------------------

    def link(self, room_id: str, platform: str, channel_id: str | int) -> None:
        with self._lock:
            # Evict any existing room for this platform+channel
            existing_room = self._platform_channel_to_room.get((platform, channel_id))
            if existing_room is not None:
                key = (existing_room, platform)
                self._room_platform_to_channel.pop(key, None)
            # Evict any existing channel for this room+platform
            existing_key = (room_id, platform)
            existing_channel = self._room_platform_to_channel.pop(existing_key, None)
            if existing_channel is not None:
                self._platform_channel_to_room.pop((platform, existing_channel), None)
            # Insert new mapping
            self._room_platform_to_channel[(room_id, platform)] = channel_id
            self._platform_channel_to_room[(platform, channel_id)] = room_id
            self._persist_link(room_id, platform, channel_id)

    def unlink(self, platform: str, channel_id: str | int) -> bool:
        with self._lock:
            room = self._platform_channel_to_room.pop((platform, channel_id), None)
            if room is None:
                return False
            self._room_platform_to_channel.pop((room, platform), None)
            self._persist_delete(platform, channel_id)
            return True

    # -- inspection ---------------------------------------------------------

    def items(self) -> list[tuple[str, str, str | int]]:
        with self._lock:
            return [
                (room, platform, channel)
                for (room, platform), channel in self._room_platform_to_channel.items()
            ]
