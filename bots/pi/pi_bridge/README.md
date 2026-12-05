# Pi Discord MCP Bridge (`pi_bridge`)

Isolated private Discord MCP bridge for Pi, supporting Streamable HTTP (`initialize` and MCP 2.0 `server/discover`), scoped Discord tools, and OpenAI MCP Events webhook subscriptions.

## Isolation Guarantees

- **Separate Discord credentials & scoped storage:** `pi_bridge` reads only `PI_*` environment variables and never receives PAK's `DISCORD_TOKEN`. On Render live (`RENDER=true`, non-PR), `host` passes PAK's effective `PAK_DATABASE_URL` / `DATABASE_URL` to `pi` as `PI_DATABASE_URL` when no explicit `PI_DATABASE_URL` is set; the Pi process shares that Postgres credential solely to persist Pi state in its own private `pi_bridge.state` table, and its MCP tool interface provides no general DB or SQL access. Locally, `pi_bridge` uses `data/pi_bridge.sqlite3` without touching PAK's database.
- **Permission-based scope & safe defaults:** No guild/channel allowlist IDs or admin env gates are required. Discord's actual permissions and role hierarchy govern read, send, edit/delete message, role management, and channel/category management (private threads, bulk purge, and channel/category/server/role deletion are excluded). `PI_ALLOW_OWNER_DMS=false` by default, mass mentions are blocked, `PI_WRITES_ENABLED=false` remains an emergency read-only switch, and explicit legacy `PI_ALLOWED_GUILD_IDS` / `PI_ALLOWED_CHANNEL_IDS` still narrow access if configured.
- **No bot loops & owner-only inbound defaults:** Ignores all bot and webhook messages. By default, only Vibhor's configured owner account (`1230848174218940416`) creates inbound events via guild `@mentions` or 1:1 DMs (`discord_reply_owner_dm` replies only to a verified incoming 1:1 owner DM). Non-owner mentions, ordinary replies, questions, and normal chatter are blocked unless an explicit channel-scoped or sender-scoped override rule is set via `discord_set_event_rule` (with optional TTL/UTC expiry, e.g. 7 days, and `mute` precedence). Default debounce suppresses repeat wakes from the same sender/channel for 30s and caps a channel at 6 wakes/minute (owner DMs isolated; configurable via `discord_set_debounce_config`).
- **Mass mentions disabled:** `discord_send_message` forces `AllowedMentions(everyone=False, roles=False, users=True, replied_user=True)`.
- **No perpetual message storage:** Only subscription metadata, verification cache, mute rules, and rate-limit rules are persisted (`SqliteBridgeStore` locally, `PostgresBridgeStore` with `pi_bridge/migrations/001_pi_bridge.sql` when `PI_DATABASE_URL` is set).

## Discord Application Setup

1. Create a **separate** Discord application & bot for Pi in the Discord Developer Portal.
2. Under **Bot → Privileged Gateway Intents**, enable **Message Content Intent** (required by Discord API v10 to read `message.content` in guild channels for mention/reply triggers and history).
3. Invite the bot only to your target test/private server(s) with minimal permissions (View Channels, Read Message History, and Send Messages in channels where it should participate).
4. Set only `PI_DISCORD_TOKEN` and `PI_MCP_AUTH_TOKEN` in `.env` (never commit `.env`). No PostgreSQL database is required.

## Laptop Launch & OpenAI Secure MCP Tunnel (`tunnel-client`)

`pi_bridge` binds strictly to loopback (`127.0.0.1:8765`) and requires `Authorization: Bearer <PI_MCP_AUTH_TOKEN>` on `/mcp`.

The official `openai/tunnel-client` supports injecting static upstream headers for Streamable HTTP MCP targets via `MCP_EXTRA_HEADERS`, `--mcp.extra-headers`, or YAML `mcp.extra_headers` (using `env:` or `file:` secret references). This lets `tunnel-client` authenticate to `pi_bridge` on loopback while keeping `pi_bridge` off the public internet.

1. **Install `tunnel-client` (Linux / Homebrew or OpenAI Platform download):**
   ```bash
   brew install openai/tools/tunnel-client
   tunnel-client --version
   ```
   *(Alternatively, download the Linux binary from `https://platform.openai.com/settings/organization/tunnels`.)*

2. **Generate a strong Bearer token and export env vars (no secrets in git):**
   ```bash
   # In .env: set PI_DISCORD_TOKEN, PI_MCP_AUTH_TOKEN, PI_ALLOWED_GUILD_IDS, PI_ALLOWED_CHANNEL_IDS
   export CONTROL_PLANE_API_KEY="sk-..."   # Runtime API key (Tunnels Read + Use)
   export CONTROL_PLANE_TUNNEL_ID="tunnel_0123456789abcdef0123456789abcdef"
   export PI_MCP_AUTH_HEADER="Bearer <same-value-as-PI_MCP_AUTH_TOKEN>"
   export MCP_EXTRA_HEADERS="Authorization: env:PI_MCP_AUTH_HEADER"
   ```

3. **Start `pi_bridge` locally:**
   ```bash
   .venv/bin/python -m pi_bridge
   ```

4. **Initialize, verify, and run `tunnel-client`:**
   ```bash
   tunnel-client init \
     --sample sample_mcp_remote_no_auth \
     --profile pi-discord \
     --tunnel-id "$CONTROL_PLANE_TUNNEL_ID" \
     --mcp-server-url http://127.0.0.1:8765/mcp

   tunnel-client doctor --profile pi-discord --explain
   tunnel-client run --profile pi-discord
   ```

5. **ChatGPT Connector Auth Selection (`https://chatgpt.com/#settings/Connectors`):**
   - Select your Secure MCP Tunnel (`tunnel_...`).
   - Because `pi_bridge` does not implement OAuth 2.0 / Dynamic Client Registration and `tunnel-client` is configured with `sample_mcp_remote_no_auth` + `MCP_EXTRA_HEADERS`, select **No authentication** in the ChatGPT connector UI.
   - Access to the tunnel is enforced by OpenAI's private tunnel permissions (Organization Roles / Groups), and `tunnel-client` supplies the `Authorization: Bearer ...` header locally to `http://127.0.0.1:8765/mcp`.
   - **Refreshing the plugin tool list & subscription migration:** After updating or restarting `pi_bridge`, open your connector in `https://chatgpt.com/#settings/Connectors` and click **Refresh** so ChatGPT re-calls `tools/list` and loads newly added tools (`discord_search_messages`, `discord_find_member`, `discord_get_dm_messages`, `discord_open_attachment`, `discord_moderate_member`, `discord_reply_owner_dm`, `discord_list_event_rules`, `discord_set_event_rule`, `discord_remove_event_rule`, `discord_get_debounce_config`, `discord_set_debounce_config`). Existing `discord.message.received` subscriptions remain compatible (`trigger_type` also accepts `"question"` when enabled by a rule).

## Render Single-PORT Cohosting (Opt-In)

Cohosting is **off by default** (`PI_BRIDGE_COHOST=false`). When enabled on Render (`PI_BRIDGE_COHOST=true`) alongside `PI_DISCORD_TOKEN` and `PI_MCP_AUTH_TOKEN`:
- Routes are mounted on PAK's single-PORT `aiohttp` server at `/pi-mcp/mcp` and `/pi-mcp/health` (configurable via `PI_BRIDGE_COHOST_PREFIX`).
- `PiDiscordBot` runs in an independent background task with isolated error handling so a Pi bridge failure does not crash PAK.
- **Single private Postgres table on Render (`pi_bridge.state`):** `PostgresBridgeStore.connect()` idempotently creates the `pi_bridge` schema and `pi_bridge.state` table on startup (`statement_cache_size=0`, small pool, rules/debounce cached in memory) without touching PAK's `public` tables or requiring extra Postgres roles or manual SQL. Without `PI_DATABASE_URL` (laptop SQLite or Render PR previews), dynamic rules/subscriptions are best-effort on ephemeral storage and reset on restart/redeploy, failing closed to the static owner-only code default (`cursor: null`, no replay).

## Authentication & Render OAuth Plan

- **Implemented now:** Constant-time Bearer token authentication (`Authorization: Bearer <PI_MCP_AUTH_TOKEN>`) on all `/mcp` GET/POST endpoints, returning `401` with `WWW-Authenticate: Bearer` when missing/invalid. There are no unauthenticated admin endpoints.
- **Not yet implemented (user setup required for OAuth-only clients):** Dynamic OAuth 2.0 / OIDC authorization server endpoints (`/.well-known/oauth-authorization-server`, `/oauth/authorize`, `/oauth/token`, PKCE client registration). If your ChatGPT/plugin setup requires OAuth 2.0 rather than a static Bearer API key, place an OAuth proxy/provider (e.g., Cloudflare Access / Auth0 / custom OAuth issuer) in front of `/pi-mcp/mcp` or configure static API-key/Bearer auth in the plugin settings.

## Known Limitations

- **No replay (`cursor: null`):** Missed Discord gateway events during server restarts are not replayed.
- **No destructive server/channel/role deletion or bulk purge:** Only single-message deletion (`discord_delete_message`), bot-authored message editing (`discord_edit_message`), single-member moderation (`discord_moderate_member` with `delete_message_seconds=0` on bans), role creation/editing/assignment, and channel/category creation/editing/permission-overwrites are exposed, all bounded by Discord's native permissions and role hierarchy.
- **Attachment & search limits:** Attachment metadata omits signed CDN URLs in history/events; `discord_open_attachment` fetches only exact Discord CDN HTTPS hosts (`cdn.discordapp.com`, `media.discordapp.net`) without redirects, returning MCP image blocks (<=5 MiB), bounded UTF-8 text (<=512 KiB), bounded text-PDF extraction in an isolated subprocess (<=5 MiB, up to 20 pages, 32k chars), and metadata-only for video, scanned/encrypted PDFs, or oversized files. `discord_search_messages` uses Discord's native Guild Message Search (max 25/page, excludes NSFW/private threads/unaccessible channels, and omits `total_results` unless explicitly channel-scoped). Native search and ChatGPT MCP `image` transport have not been exercised live in the offline test pass.
- **Live Discord & OpenAI Dot verification:** Tested offline with mock Discord objects and local HTTP test servers; live verification requires your private `PI_DISCORD_TOKEN` and OpenAI plugin/Dot callback.
