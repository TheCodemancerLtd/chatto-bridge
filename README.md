# chatto-bridge

**Unofficial** Discord ↔ [Chatto](https://chat.chatto.run) bridge bot. Built on
[discord.py](https://discordpy.readthedocs.io/) (cog system) and
[chattolib](https://pypi.org/project/chattolib/).

> **This is a fork** of [TheCodemancerLtd/chatto-bridge](https://github.com/TheCodemancerLtd/chatto-bridge),
> adapted to work against recent Chatto versions (tested with
> `v0.5.0-beta.15`). See [Fork changes](#fork-changes) for details.

The bridge is intended to run co-located with the Chatto server so it can
speak directly to Chatto's NATS event bus for the Chatto → Discord direction.
The Discord → Chatto direction goes through Chatto's public ConnectRPC API
using a bot user account (chattolib's `ChattoClient`) — publishing raw
protobuf into NATS is not supported by Chatto and would bypass RBAC,
mentions, link previews, and asset binding.

Note: since Chatto v0.5 encrypts message bodies per-user, the Chatto →
Discord direction does not read message text from NATS. The NATS event only
signals *that* a message was posted; the bridge then fetches the decrypted
message through the ConnectRPC API as the bot account
(`ChattoClient.get_message`).

## Install (Docker, recommended)

Build the image, pinning `CHATTO_REF` to your running Chatto version:

```bash
docker build -t chatto-bridge --build-arg CHATTO_REF=v0.5.0-beta.15 .
```

`CHATTO_REF` selects the Chatto git ref the protobuf bindings are generated
from — keep it in sync with your Chatto server so event schemas match.

Minimal `docker-compose.yml` snippet (place the bridge in the same compose
project as Chatto so service-name DNS resolves):

```yaml
services:
  chatto-bridge:
    build:
      context: ./chatto-bridge
      args:
        CHATTO_REF: v0.5.0-beta.15
    depends_on:
      - chatto
    restart: unless-stopped
    env_file: ./chatto-bridge/.env
    volumes:
      - bridge-data:/app

volumes:
  bridge-data:
```

The `bridge-data` volume persists `chatto-bridge.db` (the room ↔ channel
mappings created with `/bridge link`) across rebuilds.

## Install (from source)

Requires `protoc` (Protocol Buffers compiler) and `jq` on PATH.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# Generate protobuf bindings for NATS event decoding:
bash scripts/generate_pb.sh
```

`scripts/generate_pb.sh` fetches the full proto tree from
[`chattocorp/chatto`](https://github.com/chattocorp/chatto) at `CHATTO_REF`
(default `main`), pulls the `buf/validate` dependency on demand, and runs
`protoc` with the well-known-types include path.

## Configure

Copy `.env.example` to `.env` and fill in credentials:

```bash
cp .env.example .env
```

Required env vars:

| Var | What |
|---|---|
| `DISCORD_BOT_TOKEN` | Bot token from the Discord developer portal |
| `DISCORD_GUILD_ID` | The guild (server) this bridge attaches to |
| `CHATTO_BASE_URL` | e.g. `https://chat.chatto.run`; in Docker Compose use the internal service URL, e.g. `http://chatto:4000` |
| `CHATTO_BOT_KEY` | Bot key (`cht_BK_...`) for the Chatto bot account, used directly as a bearer token |
| `NATS_URL` | e.g. `nats://localhost:4222`; in Docker Compose use `nats://nats:4222` (Chatto's `CHATTO_NATS_CLIENT_URL` rewritten with the service name) |
| `NATS_AUTH_TOKEN` | optional; matches the `--auth=${NATS_TOKEN}` flag on Chatto's NATS container |
| `BRIDGE_MAP` | optional JSON `{"<chatto_room_id>": <discord_channel_id>, ...}`; if unset, manage links via `/bridge link` instead |

Tip: leave `BRIDGE_MAP` unset and use the Discord slash commands — the env
var always overrides the persisted database, which makes interactive
linking appear broken while it is set.

## Run

```bash
chatto-bridge
# or
python -m chatto_bridge.discord
```

Runtime bridge map changes (`/bridge link`) are persisted to
`chatto-bridge.db` in the working directory and survive restart.
The `BRIDGE_MAP` env var always takes precedence over the persisted file.

The `/bridge link` command supports interactive room discovery:
- `/bridge link` — browse and select a Chatto room
- `/bridge link <search>` — filter rooms by name
- `/bridge link <ulid>` or `/bridge link <url>` — direct link

Commands are registered guild-scoped for `DISCORD_GUILD_ID` and require the
"Manage Server" permission to invoke. If they do not appear after inviting
the bot, hard-refresh your Discord client and verify the invite includes the
`applications.commands` scope.

## Chatto NATS subjects consumed

The bridge subscribes to Chatto's **plain NATS republish subject**
`live.evt.room.>` (mirror of the JetStream `EVT` stream), so no durable
JetStream consumer state has to be maintained. Payloads are the
`chatto.core.evt.v1.Event` protobuf envelope Chatto uses internally.

See [`docs/nats.md`](docs/nats.md) for the current list of relevant
event tokens (`message_posted`, `message_edited`, `reaction_added`, …).

## Fork changes

Relative to upstream, this fork fixes compatibility with recent Chatto
versions (tested against `v0.5.0-beta.15`) and Python 3.12:

- **Proto namespace**: Chatto restructured protos from `chatto.core.v1` to
  `chatto.core.evt.v1`. `scripts/generate_pb.sh` now fetches the full
  recursive proto tree (surviving directory reshuffles) and pulls the
  `buf/validate` + well-known-type dependencies.
- **Python 3.12**: `importlib.metadata.entry_points()` no longer returns a
  dict; the plugin loader uses `.select(group=...)`.
- **Import shadowing**: the `discord/` source tree is remapped to
  `chatto_bridge.discord` at install time, so intra-package imports use the
  installed name, and `ChattoBridgeBot` is imported at runtime, not just
  under `TYPE_CHECKING`.
- **Namespace collision**: chattolib ships its own generated `chatto`
  package; the bridge merges its `_pb/chatto` tree into the existing
  package's `__path__` so `chatto.core.evt.v1` resolves at runtime.
- **Encrypted message bodies**: Chatto v0.5 reserves the `body` field on
  `message_posted` (text travels per-user-encrypted in a separate
  `message_body` event), so the Chatto → Discord direction now fetches the
  decrypted message through the ConnectRPC API via `ChattoClient.get_message`
  instead of reading the NATS payload. Author display names resolve through
  `batch_get_users`; echoes of the bridge's own posts are suppressed.
- **Docker**: adds a multi-stage `Dockerfile` (non-root runtime, pinned
  `CHATTO_REF` build arg) and a compose service definition.

## Layout

Sources are organised by chat platform, with shared (chatto-side) code at
the repo root. Setuptools remaps the on-disk `discord/` and `slack/`
directories into subpackages of `chatto_bridge` so that the `discord/`
folder does not shadow the pypi `discord.py` package at import time —
see `[tool.setuptools.package-dir]` in `pyproject.toml`.

```
/
├── chatto_bridge/            # shared, imported as `chatto_bridge`
│   ├── events.py             # RoomEvent, subject parser, protobuf decoder
│   └── _pb/                  # generated chatto.core.evt.v1 bindings (gitignored)
├── discord/                  # imported as `chatto_bridge.discord`
│   ├── __main__.py           # entrypoint (also the `chatto-bridge` script)
│   ├── bot.py                # commands.Bot subclass; loads cogs
│   ├── config.py             # env → typed config
│   ├── mapping.py            # room ↔ discord channel map
│   └── cogs/
│       ├── nats_listener.py       # subscribe live.evt.room.>, dispatch to bot
│       ├── chatto_to_discord.py   # forward chatto events to discord webhooks
│       ├── discord_to_chatto.py   # forward discord messages via chattolib
│       └── admin.py               # /bridge link|unlink|list slash commands
├── slack/                    # imported as `chatto_bridge.slack` (placeholder)
├── proto/                    # vendored chatto.core.evt.v1 protos (gitignored)
├── scripts/generate_pb.sh    # fetches protos + runs protoc
├── docs/nats.md              # subjects consumed + write-path rationale
├── tests/
└── pyproject.toml
```

## License

- chatto-bridge's own code is licensed under **MPL-2.0** (Mozilla Public
  License 2.0) — a weak, file-level copyleft. You can use, distribute, and
  embed chatto-bridge in commercial or proprietary software; modifications
  to the bridge's own files must be released under MPL-2.0.
- Any vendored Chatto protobuf sources under `proto/chatto/**` and their
  generated bindings are **Apache-2.0**, matching upstream
  [`chattocorp/chatto`](https://github.com/chattocorp/chatto).

See [LICENSING.md](LICENSING.md) for the full picture and
[REUSE.toml](REUSE.toml) for the machine-readable licence map.
