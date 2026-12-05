# Pi Discord MCP Bridge (`pi_bridge`)

Isolated private Discord MCP bridge for Pi, supporting Streamable HTTP (`initialize` and MCP 2.0 `server/discover`), scoped Discord tools, and OpenAI MCP Events webhook subscriptions.

## Isolation Guarantees

- **Separate credentials & database:** `pi_bridge` reads only `PI_*` environment variables (`PI_DISCORD_TOKEN`, `PI_MCP_AUTH_TOKEN`, `PI_DATABASE_URL`, `PI_STATE_PATH`). It never reads PAK's `DISCORD_TOKEN` or `DATABASE_URL`.
- **Safe defaults:** `PI_WRITES_ENABLED=false`, `PI_ADMIN_ENABLED=false`, `PI_ALLOW_OWNER_DMS=false`, `PI_BRIDGE_COHOST=false`.
- **No bot loops:** Ignores all bot and webhook messages; only dispatches gateway events on direct bot mentions, explicit replies to bot-authored messages (even when ping is suppressed), or allowlisted owner DMs (when `PI_ALLOW_OWNER_DMS=true`).
- **Mass mentions disabled:** `discord_send_message` forces `AllowedMentions(everyone=False, roles=False, users=True, replied_user=True)`.
- **No perpetual message storage:** Only subscription metadata, verification cache, mute rules, and rate-limit rules are persisted (`SqliteBridgeStore` locally, `PostgresBridgeStore` with `pi_bridge/migrations/001_pi_bridge.sql` when `PI_DATABASE_URL` is set).

## Discord Application Setup

1. Create a **separate** Discord application & bot for Pi in the Discord Developer Portal.
2. Under **Bot → Privileged Gateway Intents**, enable **Message Content Intent** (required by Discord API v10 to read `message.content` in guild channels for mention/reply triggers and history).
3. Invite the bot only to your target test/private server(s) with minimal permissions (View Channels, Read Message History, and optionally Send Messages / Manage Roles / Manage Channels only if enabling those tools).
4. Set `PI_DISCORD_TOKEN`, `PI_ALLOWED_GUILD_IDS`, and `PI_ALLOWED_CHANNEL_IDS` in `.env` (never commit `.env`).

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

## Render Single-PORT Cohosting (Opt-In)

Cohosting is **off by default** (`PI_BRIDGE_COHOST=false`). When enabled on Render (`PI_BRIDGE_COHOST=true`) alongside `PI_DISCORD_TOKEN` and `PI_MCP_AUTH_TOKEN`:
- Routes are mounted on PAK's single-PORT `aiohttp` server at `/pi-mcp/mcp` and `/pi-mcp/health` (configurable via `PI_BRIDGE_COHOST_PREFIX`).
- `PiDiscordBot` runs in an independent background task with isolated error handling so a Pi bridge failure does not crash PAK.
- For persistent subscriptions across Render redeploys, provision a separate Postgres database (or schema) and set `PI_DATABASE_URL` (run `pi_bridge/migrations/001_pi_bridge.sql`).

## Authentication & Render OAuth Plan

- **Implemented now:** Constant-time Bearer token authentication (`Authorization: Bearer <PI_MCP_AUTH_TOKEN>`) on all `/mcp` GET/POST endpoints, returning `401` with `WWW-Authenticate: Bearer` when missing/invalid. There are no unauthenticated admin endpoints.
- **Not yet implemented (user setup required for OAuth-only clients):** Dynamic OAuth 2.0 / OIDC authorization server endpoints (`/.well-known/oauth-authorization-server`, `/oauth/authorize`, `/oauth/token`, PKCE client registration). If your ChatGPT/plugin setup requires OAuth 2.0 rather than a static Bearer API key, place an OAuth proxy/provider (e.g., Cloudflare Access / Auth0 / custom OAuth issuer) in front of `/pi-mcp/mcp` or configure static API-key/Bearer auth in the plugin settings.

## Known Limitations

- **No replay (`cursor: null`):** Missed Discord gateway events during server restarts are not replayed.
- **Channel/Role tools require explicit allowlists:** `discord_manage_member_role` requires `PI_MANAGEABLE_ROLE_IDS` and `discord_edit_channel_metadata` requires `PI_EDITABLE_CHANNEL_IDS` (fail-closed when empty).
- **Live Discord & OpenAI Dot verification:** Tested offline with mock Discord objects and local HTTP test servers; live verification requires your private `PI_DISCORD_TOKEN` and OpenAI plugin/Dot callback.
