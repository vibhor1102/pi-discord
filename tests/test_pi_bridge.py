from __future__ import annotations

import base64
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase, TestServer

from pi.bridge.attachments import serialize_attachment, validate_discord_cdn_url
from pi.bridge.config import DEFAULT_OWNER_USER_IDS, PiBridgeConfig
from pi.bridge.discord_client import PiDiscordBot, _is_obvious_question, build_pi_intents
from pi.bridge.mcp_server import PiMcpServer
from pi.bridge.runtime import create_standalone_app, is_cohost_env_enabled, maybe_attach_cohosted_bridge
from pi.bridge.storage import (
    DebounceConfig,
    InboundEventRule,
    MuteRule,
    PostgresBridgeStore,
    RateLimitRule,
    SqliteBridgeStore,
    SubscriptionRecord,
    canonical_json,
    compute_rule_id,
    compute_subscription_id,
    utc_now,
)
from pi.bridge.webhook import WebhookDeliveryClient, is_public_ip, validate_callback_url


def _make_whsec(seed: bytes = b"0123456789abcdef0123456789abcdef") -> str:
    return "whsec_" + base64.b64encode(seed).decode("ascii")


def _verify_std_webhook(secret: str, headers: dict[str, str], body: bytes) -> bool:
    webhook_id = headers["webhook-id"]
    timestamp = headers["webhook-timestamp"]
    sig_header = headers["webhook-signature"]
    key = base64.b64decode(secret.removeprefix("whsec_"))
    signed = f"{webhook_id}.{timestamp}.".encode("utf-8") + body
    expected = "v1," + base64.b64encode(hmac.digest(key, signed, hashlib.sha256)).decode("ascii")
    return any(hmac.compare_digest(part, expected) for part in sig_header.split())


class ConfigAndSsrfTests(unittest.TestCase):
    def test_config_ignores_pak_env_vars(self) -> None:
        env = {
            "DISCORD_TOKEN": "pak-secret-token",
            "DATABASE_URL": "postgresql://pak-only/db",
        }
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaises(RuntimeError) as ctx:
                PiBridgeConfig.from_env(load_dotenv=False)
            self.assertIn("PI_DISCORD_TOKEN", str(ctx.exception))

    def test_minimal_standalone_defaults(self) -> None:
        env = {
            "PI_DISCORD_TOKEN": "pi-token",
            "PI_MCP_AUTH_TOKEN": "pi-auth",
        }
        with patch.dict(os.environ, env, clear=True):
            cfg = PiBridgeConfig.from_env(load_dotenv=False)
            self.assertTrue(cfg.writes_enabled)
            self.assertFalse(cfg.admin_enabled)
            self.assertTrue(cfg.allow_owner_dms)
            self.assertEqual(cfg.owner_user_ids, DEFAULT_OWNER_USER_IDS)
            self.assertEqual(cfg.allowed_guild_ids, frozenset())
            self.assertEqual(cfg.allowed_channel_ids, frozenset())
            self.assertIsNone(cfg.database_url)
            self.assertIsNone(cfg.volatile_max_subscription_ttl_ms)

        with patch.dict(os.environ, {**env, "PI_HOSTED_VOLATILE_STORAGE": "1"}, clear=True):
            cfg_vol = PiBridgeConfig.from_env(load_dotenv=False)
            self.assertEqual(cfg_vol.volatile_max_subscription_ttl_ms, 15 * 60 * 1000)

        with patch.dict(
            os.environ,
            {**env, "PI_HOSTED_VOLATILE_STORAGE": "1", "PI_DATABASE_URL": "postgresql://pi"},
            clear=True,
        ):
            cfg_pg = PiBridgeConfig.from_env(load_dotenv=False)
            self.assertIsNone(cfg_pg.volatile_max_subscription_ttl_ms)

        with patch.dict(os.environ, {**env, "PI_WRITES_ENABLED": "false"}, clear=True):
            cfg_ro = PiBridgeConfig.from_env(load_dotenv=False)
            self.assertFalse(cfg_ro.writes_enabled)

    def test_cohost_default_off(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(is_cohost_env_enabled())

    def test_ssrf_ip_filter(self) -> None:
        self.assertFalse(is_public_ip("127.0.0.1"))
        self.assertFalse(is_public_ip("10.0.0.5"))
        self.assertFalse(is_public_ip("169.254.169.254"))
        self.assertFalse(is_public_ip("100.64.0.1"))
        self.assertFalse(is_public_ip("::1"))
        self.assertFalse(is_public_ip("::ffff:127.0.0.1"))
        self.assertTrue(is_public_ip("8.8.8.8"))
        self.assertTrue(is_public_ip("1.1.1.1"))

    def test_callback_url_validation(self) -> None:
        with self.assertRaises(Exception):
            validate_callback_url("http://example.com/hook", allow_insecure_local=False)
        with self.assertRaises(Exception):
            validate_callback_url("https://user:pass@example.com/hook")
        with self.assertRaises(Exception):
            validate_callback_url("https://example.com/hook#frag")
        parsed = validate_callback_url("https://example.com/hook")
        self.assertEqual(parsed.hostname, "example.com")

    def test_discord_intents_include_message_content(self) -> None:
        intents = build_pi_intents()
        self.assertTrue(intents.message_content)
        self.assertTrue(intents.guild_messages)
        self.assertTrue(intents.dm_messages)


class PiBridgeIntegrationTests(AioHTTPTestCase):
    async def get_application(self) -> web.Application:
        self.received_webhooks: list[tuple[dict[str, str], bytes]] = []
        self.fail_next_challenge = False

        async def callback_handler(request: web.Request) -> web.Response:
            raw = await request.read()
            headers = {k: v for k, v in request.headers.items()}
            self.received_webhooks.append((headers, raw))
            payload = json.loads(raw.decode("utf-8"))
            if payload.get("type") == "verification":
                if self.fail_next_challenge:
                    return web.json_response({"challenge": "wrong-value"})
                return web.json_response({"challenge": payload["challenge"]})
            return web.json_response({"ok": True})

        cb_app = web.Application()
        cb_app.router.add_post("/callback", callback_handler)
        self.cb_server = TestServer(cb_app)
        await self.cb_server.start_server()
        self.callback_url = str(self.cb_server.make_url("/callback"))

        self.store = SqliteBridgeStore(":memory:")
        await self.store.connect()

        self.config = PiBridgeConfig(
            discord_token="pi-test-token",
            mcp_auth_token="pi-mcp-secret",
            allowed_guild_ids=frozenset({111}),
            allowed_channel_ids=frozenset({222}),
            owner_user_ids=frozenset({999}),
            allow_owner_dms=True,
            writes_enabled=False,
            admin_enabled=False,
            manageable_role_ids=frozenset({555}),
            editable_channel_ids=frozenset({222}),
            allow_insecure_local_callbacks=True,
        )
        self.webhook_client = WebhookDeliveryClient(allow_insecure_local=True)
        self.mcp_server = PiMcpServer(
            self.config,
            self.store,
            self.webhook_client,
            discord_ready_fn=lambda: True,
        )
        self.bot = PiDiscordBot(self.config, self.mcp_server)
        # Attach a mock bot user via connection state for offline gateway testing
        self.bot._connection.user = SimpleNamespace(id=777, bot=True)

        app = web.Application()
        self.mcp_server.register_routes(app, prefix="")
        return app

    async def tearDownAsync(self) -> None:
        await self.webhook_client.close()
        await self.store.close()
        await self.cb_server.close()

    def _auth_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self.config.mcp_auth_token}"}
        if extra:
            headers.update(extra)
        return headers

    async def test_auth_required_on_mcp_endpoints(self) -> None:
        resp = await self.client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(resp.status, 401)
        self.assertIn("Bearer", resp.headers.get("WWW-Authenticate", ""))

        get_resp = await self.client.get("/mcp", headers={"Authorization": "Bearer wrong"})
        self.assertEqual(get_resp.status, 401)

    async def test_initialize_and_server_discover_advertise_events(self) -> None:
        init_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        )
        self.assertEqual(init_resp.status, 200)
        init_data = await init_resp.json()
        self.assertIn("events", init_data["result"]["capabilities"])
        self.assertIn("io.modelcontextprotocol/events", init_data["result"]["capabilities"]["extensions"])

        disc_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 2, "method": "server/discover"},
        )
        self.assertEqual(disc_resp.status, 200)
        disc_data = await disc_resp.json()
        self.assertEqual(disc_data["result"]["supportedVersions"], ["2026-07-28"])
        self.assertIn("events", disc_data["result"]["capabilities"])

    async def test_events_lifecycle_subscribe_verify_rotate_dispatch_unsubscribe(self) -> None:
        list_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 1, "method": "events/list"},
        )
        list_data = await list_resp.json()
        names = [e["name"] for e in list_data["result"]["events"]]
        self.assertIn("discord.message.received", names)

        # Mismatched Mcp-Name header must be rejected; omitted header must be accepted (T3 #41158)
        secret_v1 = _make_whsec(b"A" * 32)
        bad_header_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers({"Mcp-Name": "wrong.event"}),
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "events/subscribe",
                "params": {
                    "name": "discord.message.received",
                    "arguments": {"channel_id": "222"},
                    "delivery": {"mode": "webhook", "url": self.callback_url, "secret": secret_v1},
                },
            },
        )
        bad_header_data = await bad_header_resp.json()
        self.assertEqual(bad_header_data["error"]["code"], -32602)

        # Failed verification challenge returns -32015 CallbackEndpointError
        self.fail_next_challenge = True
        fail_verify_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "events/subscribe",
                "params": {
                    "name": "discord.message.received",
                    "arguments": {"channel_id": "222"},
                    "delivery": {"mode": "webhook", "url": self.callback_url, "secret": secret_v1},
                },
            },
        )
        fail_verify_data = await fail_verify_resp.json()
        self.assertEqual(fail_verify_data["error"]["code"], -32015)
        self.assertEqual(fail_verify_data["error"]["data"]["reason"], "challenge_failed")
        self.fail_next_challenge = False

        # Successful subscribe (without Mcp-Name header)
        sub_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "events/subscribe",
                "params": {
                    "name": "discord.message.received",
                    "arguments": {"channel_id": "222"},
                    "delivery": {"mode": "webhook", "url": self.callback_url, "secret": secret_v1},
                    "ttlMs": 120000,
                },
            },
        )
        sub_data = await sub_resp.json()
        sub_id = sub_data["result"]["id"]
        self.assertTrue(sub_id.startswith("sub_"))
        self.assertIsNotNone(sub_data["result"]["refreshBefore"])

        # Refresh with rotated secret -> dual signature on delivery
        secret_v2 = _make_whsec(b"B" * 32)
        refresh_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "events/subscribe",
                "params": {
                    "name": "discord.message.received",
                    "arguments": {"channel_id": "222"},
                    "delivery": {"mode": "webhook", "url": self.callback_url, "secret": secret_v2},
                },
            },
        )
        refresh_data = await refresh_resp.json()
        self.assertEqual(refresh_data["result"]["id"], sub_id)

        self.received_webhooks.clear()

        # Simulate Discord gateway mention & ping-suppressed reply
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 222
        channel.guild = SimpleNamespace(id=111, me=SimpleNamespace(id=777))
        channel.permissions_for = MagicMock(
            return_value=discord.Permissions(view_channel=True, read_message_history=True, send_messages=True)
        )

        # 1) Direct mention by configured owner (999)
        msg_mention = SimpleNamespace(
            id=1001,
            channel=channel,
            guild=channel.guild,
            author=SimpleNamespace(id=999, bot=False, __str__=lambda self: "owner#0001"),
            webhook_id=None,
            mentions=[self.bot.user],
            reference=None,
            content="<@777> status?",
            attachments=[],
            jump_url="https://discord.com/channels/111/222/1001",
        )
        await self.bot.on_message(msg_mention)
        self.assertEqual(len(self.received_webhooks), 1)
        hdrs, body = self.received_webhooks[0]
        evt = json.loads(body.decode("utf-8"))
        self.assertEqual(hdrs["webhook-id"], evt["eventId"])
        self.assertEqual(hdrs["X-MCP-Subscription-Id"], sub_id)
        self.assertTrue(_verify_std_webhook(secret_v1, hdrs, body))
        self.assertTrue(_verify_std_webhook(secret_v2, hdrs, body))
        self.assertEqual(evt["data"]["trigger_type"], "mention")

        # 2) Reply to bot message WITH PING SUPPRESSED when allowed by channel reply rule
        await self.store.upsert_inbound_rule(
            InboundEventRule(
                rule_id=compute_rule_id("allow", "222", None, "reply"),
                mode="allow",
                channel_id="222",
                author_id=None,
                event_type="reply",
            )
        )
        channel.fetch_message = AsyncMock(
            return_value=SimpleNamespace(id=900, author=SimpleNamespace(id=777))
        )
        msg_reply_no_ping = SimpleNamespace(
            id=1002,
            channel=channel,
            guild=channel.guild,
            author=SimpleNamespace(id=43, bot=False, __str__=lambda self: "bob#0002"),
            webhook_id=None,
            mentions=[],
            reference=SimpleNamespace(message_id=900, resolved=None),
            content="following up without ping",
            attachments=[],
            jump_url="https://discord.com/channels/111/222/1002",
        )
        await self.bot.on_message(msg_reply_no_ping)
        self.assertEqual(len(self.received_webhooks), 2)
        evt2 = json.loads(self.received_webhooks[1][1].decode("utf-8"))
        self.assertEqual(evt2["data"]["trigger_type"], "reply")
        self.assertEqual(evt2["data"]["reply_to_message_id"], "900")

        # 3) Bot message & ordinary chatter are ignored
        msg_bot = SimpleNamespace(
            id=1003,
            channel=channel,
            guild=channel.guild,
            author=SimpleNamespace(id=777, bot=True),
            webhook_id=None,
            mentions=[self.bot.user],
            reference=None,
            content="<@777> loop",
            attachments=[],
            jump_url="",
        )
        msg_chatter = SimpleNamespace(
            id=1004,
            channel=channel,
            guild=channel.guild,
            author=SimpleNamespace(id=44, bot=False),
            webhook_id=None,
            mentions=[],
            reference=None,
            content="just chatting",
            attachments=[],
            jump_url="",
        )
        await self.bot.on_message(msg_bot)
        await self.bot.on_message(msg_chatter)
        self.assertEqual(len(self.received_webhooks), 2)

        # Unsubscribe stops future deliveries
        unsub_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 6,
                "method": "events/unsubscribe",
                "params": {
                    "name": "discord.message.received",
                    "arguments": {"channel_id": "222"},
                    "delivery": {"mode": "webhook", "url": self.callback_url},
                },
            },
        )
        self.assertEqual((await unsub_resp.json())["result"], {})
        await self.bot.on_message(msg_mention)
        self.assertEqual(len(self.received_webhooks), 2)

    async def test_mute_and_rate_limit_seams(self) -> None:
        await self.store.set_mute_rule(
            MuteRule(
                scope_key="user:42",
                user_id="42",
                muted_until=utc_now() + timedelta(minutes=5),
                reason="self-mute",
            )
        )
        self.assertTrue(await self.store.is_muted("42", guild_id="111", channel_id="222"))

        await self.store.set_rate_limit_rule(
            RateLimitRule(scope_key="sender:43", max_events=1, window_seconds=60)
        )
        self.assertTrue(await self.store.check_and_record_rate_limit("sender:43"))
        self.assertFalse(await self.store.check_and_record_rate_limit("sender:43"))

    async def test_scoped_tools_and_write_gates(self) -> None:
        # Writes disabled by default
        send_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "discord_send_message",
                    "arguments": {"channel_id": "222", "content": "hello"},
                },
            },
        )
        send_data = await send_resp.json()
        self.assertTrue(send_data["result"]["isError"])
        self.assertIn("PI_WRITES_ENABLED=false", send_data["result"]["content"][0]["text"])

        # Out-of-scope channel blocked
        hist_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "discord_get_messages",
                    "arguments": {"channel_id": "999999"},
                },
            },
        )
        hist_data = await hist_resp.json()
        self.assertTrue(hist_data["result"]["isError"])
        self.assertIn("PI_ALLOWED_CHANNEL_IDS", hist_data["result"]["content"][0]["text"])

    async def test_writes_enabled_disables_mass_mentions_and_enforces_admin_allowlists(self) -> None:
        self.bot.config = replace(self.config, writes_enabled=True, admin_enabled=True)
        self.mcp_server.config = self.bot.config

        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 222
        channel.guild = SimpleNamespace(id=111, me=SimpleNamespace(id=777))
        channel.permissions_for = MagicMock(
            return_value=discord.Permissions(view_channel=True, read_message_history=True, send_messages=True)
        )
        sent_msg = SimpleNamespace(
            id=5001,
            channel=channel,
            guild=channel.guild,
            author=SimpleNamespace(id=777, bot=True, __str__=lambda self: "pi-bot#0001"),
            created_at=utc_now(),
            reference=None,
            content="hi @everyone",
            attachments=[],
            jump_url="https://discord.com/channels/111/222/5001",
        )
        channel.send = AsyncMock(return_value=sent_msg)
        self.bot.get_channel = MagicMock(return_value=channel)

        send_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {
                    "name": "discord_send_message",
                    "arguments": {"channel_id": "222", "content": "hi @everyone"},
                },
            },
        )
        send_data = await send_resp.json()
        self.assertFalse(send_data["result"]["isError"])
        _, kwargs = channel.send.call_args
        allowed_mentions = kwargs["allowed_mentions"]
        self.assertFalse(allowed_mentions.everyone)
        self.assertFalse(allowed_mentions.roles)
        self.assertTrue(allowed_mentions.users)

        # Update test_writes_enabled_disables_mass_mentions_and_enforces_native_role_hierarchy
        # Role at or above bot's top_role must be rejected by Discord hierarchy
        bot_top_role = SimpleNamespace(position=5, id=400, __le__=lambda self, other: self.position <= other.position)
        high_role = SimpleNamespace(
            id=555,
            name="Admin",
            position=5,
            managed=False,
            is_default=lambda: False,
            permissions=discord.Permissions(manage_roles=True),
        )
        lower_role = SimpleNamespace(
            id=556,
            name="Helper",
            position=2,
            managed=False,
            is_default=lambda: False,
            permissions=discord.Permissions(send_messages=True),
        )
        managed_role = SimpleNamespace(
            id=557,
            name="BotManaged",
            position=1,
            managed=True,
            is_default=lambda: False,
            permissions=discord.Permissions.none(),
        )
        target_member = SimpleNamespace(
            id=42,
            bot=False,
            add_roles=AsyncMock(),
            remove_roles=AsyncMock(),
        )
        guild = SimpleNamespace(
            id=111,
            owner_id=999,
            me=SimpleNamespace(
                id=777,
                top_role=bot_top_role,
                guild_permissions=discord.Permissions(manage_roles=True),
            ),
            get_role=lambda rid: {555: high_role, 556: lower_role, 557: managed_role}.get(rid),
            get_member=lambda uid: target_member if uid == 42 else None,
        )
        self.bot.get_guild = MagicMock(return_value=guild)

        # High role rejected by hierarchy
        high_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {
                    "name": "discord_manage_member_role",
                    "arguments": {"guild_id": "111", "user_id": "42", "role_id": "555", "action": "add"},
                },
            },
        )
        high_data = await high_resp.json()
        self.assertTrue(high_data["result"]["isError"])
        self.assertIn("highest role", high_data["result"]["content"][0]["text"])

        # Managed role rejected
        managed_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 14,
                "method": "tools/call",
                "params": {
                    "name": "discord_manage_member_role",
                    "arguments": {"guild_id": "111", "user_id": "42", "role_id": "557", "action": "add"},
                },
            },
        )
        self.assertTrue((await managed_resp.json())["result"]["isError"])

        # Lower role succeeds natively without PI_ADMIN_ENABLED or PI_MANAGEABLE_ROLE_IDS
        self.bot.config = replace(self.config, writes_enabled=True, admin_enabled=False, manageable_role_ids=frozenset())
        self.mcp_server.config = self.bot.config
        ok_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 15,
                "method": "tools/call",
                "params": {
                    "name": "discord_manage_member_role",
                    "arguments": {"guild_id": "111", "user_id": "42", "role_id": "556", "action": "add"},
                },
            },
        )
        self.assertFalse((await ok_resp.json())["result"]["isError"])
        target_member.add_roles.assert_awaited_once()

    async def test_cross_channel_reply_reference_blocked(self) -> None:
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 222
        channel.guild = SimpleNamespace(id=111, me=SimpleNamespace(id=777))
        channel.permissions_for = MagicMock(
            return_value=discord.Permissions(view_channel=True, read_message_history=True, send_messages=True)
        )
        channel.fetch_message = AsyncMock(
            return_value=SimpleNamespace(id=900, author=SimpleNamespace(id=777))
        )
        cross_ref_msg = SimpleNamespace(
            id=1005,
            channel=channel,
            guild=channel.guild,
            author=SimpleNamespace(id=45, bot=False),
            webhook_id=None,
            mentions=[],
            reference=SimpleNamespace(message_id=900, channel_id=999, guild_id=111, resolved=None),
            content="cross-channel forward",
            attachments=[],
            jump_url="",
        )
        await self.bot.on_message(cross_ref_msg)
        channel.fetch_message.assert_not_called()

    async def test_discord_permissions_boundary_without_allowlists(self) -> None:
        # Remove explicit allowlists and enable default writes; Discord permissions must govern access.
        self.bot.config = replace(
            self.config,
            allowed_guild_ids=frozenset(),
            allowed_channel_ids=frozenset(),
            allow_owner_dms=False,
            owner_user_ids=frozenset(),
            writes_enabled=True,
        )
        self.mcp_server.config = self.bot.config

        me = SimpleNamespace(id=777)
        guild = SimpleNamespace(id=111, name="Test Guild", me=me)

        # Channel 223: readable, but NOT sendable
        ro_channel = MagicMock(spec=discord.TextChannel)
        ro_channel.id = 223
        ro_channel.name = "announcements"
        ro_channel.type = discord.ChannelType.text
        ro_channel.topic = None
        ro_channel.position = 0
        ro_channel.category_id = None
        ro_channel.guild = guild
        ro_channel.permissions_for = MagicMock(
            return_value=discord.Permissions(view_channel=True, read_message_history=True, send_messages=False)
        )

        async def _empty_history(**_kwargs):
            if False:
                yield None

        ro_channel.history = MagicMock(return_value=_empty_history())

        # Channel 224: hidden (view_channel=False)
        hidden_channel = MagicMock(spec=discord.TextChannel)
        hidden_channel.id = 224
        hidden_channel.name = "mod-only"
        hidden_channel.type = discord.ChannelType.text
        hidden_channel.guild = guild
        hidden_channel.permissions_for = MagicMock(
            return_value=discord.Permissions(view_channel=False, read_message_history=False, send_messages=False)
        )

        # Private thread: must be excluded fail-closed
        private_thread = MagicMock(spec=discord.Thread)
        private_thread.id = 225
        private_thread.guild = guild

        guild.channels = [ro_channel, hidden_channel]
        guild.system_channel = hidden_channel
        guild.rules_channel = ro_channel
        guild.description = None
        guild.verification_level = "low"
        guild.preferred_locale = "en-US"
        guild.afk_timeout = 300

        self.bot.get_guild = MagicMock(return_value=guild)
        self.bot.get_channel = MagicMock(
            side_effect=lambda cid: {223: ro_channel, 224: hidden_channel, 225: private_thread}.get(cid)
        )

        # list_channels only returns visible text channel (223)
        list_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 20, "method": "tools/call", "params": {"name": "discord_list_channels", "arguments": {"guild_id": "111"}}},
        )
        list_payload = json.loads((await list_resp.json())["result"]["content"][0]["text"])
        self.assertEqual([c["channel_id"] for c in list_payload["channels"]], ["223"])

        # guild_settings hides inaccessible system_channel_id while keeping visible rules_channel_id
        gset_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 21, "method": "tools/call", "params": {"name": "discord_get_guild_settings", "arguments": {"guild_id": "111"}}},
        )
        gset_payload = json.loads((await gset_resp.json())["result"]["content"][0]["text"])
        self.assertIsNone(gset_payload["system_channel_id"])
        self.assertEqual(gset_payload["rules_channel_id"], "223")

        # Batch read succeeds on 223, fails on hidden 224, fails on private thread 225
        ok_read = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 22, "method": "tools/call", "params": {"name": "discord_get_messages", "arguments": {"channel_id": "223"}}},
        )
        self.assertFalse((await ok_read.json())["result"]["isError"])

        for req_id, cid in ((23, "224"), (24, "225")):
            denied = await self.client.post(
                "/mcp",
                headers=self._auth_headers(),
                json={"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": "discord_get_messages", "arguments": {"channel_id": cid}}},
            )
            self.assertTrue((await denied.json())["result"]["isError"])

        # Send fails on read-only channel 223
        send_ro = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 25, "method": "tools/call", "params": {"name": "discord_send_message", "arguments": {"channel_id": "223", "content": "hi"}}},
        )
        self.assertTrue((await send_ro.json())["result"]["isError"])

        # Events from hidden channel 224, private thread 225, and DMs (even with empty allowlists) are dropped
        self.received_webhooks.clear()
        for ch in (hidden_channel, private_thread):
            await self.bot.on_message(
                SimpleNamespace(
                    id=3001,
                    channel=ch,
                    guild=guild,
                    author=SimpleNamespace(id=42, bot=False),
                    webhook_id=None,
                    mentions=[self.bot.user],
                    reference=None,
                    content="<@777> ping",
                    attachments=[],
                    jump_url="",
                )
            )
        dm_channel = MagicMock(spec=discord.DMChannel)
        dm_channel.id = 9999
        await self.bot.on_message(
            SimpleNamespace(
                id=3002,
                channel=dm_channel,
                guild=None,
                author=SimpleNamespace(id=42, bot=False),
                webhook_id=None,
                mentions=[],
                reference=None,
                content="dm ping",
                attachments=[],
                jump_url="",
            )
        )
        self.assertEqual(len(self.received_webhooks), 0)

    async def test_hosted_volatile_caps_null_and_long_ttl_and_restores_on_repeat_subscribe(self) -> None:
        self.mcp_server.config = replace(
            self.config,
            database_url=None,
            volatile_max_subscription_ttl_ms=15 * 60 * 1000,
        )
        secret = _make_whsec()
        # 1) null ttlMs -> finite refreshBefore <= 15 minutes
        before = utc_now()
        resp_null = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 30,
                "method": "events/subscribe",
                "params": {
                    "name": "discord.message.received",
                    "arguments": {"channel_id": "222"},
                    "ttlMs": None,
                    "delivery": {"mode": "webhook", "url": self.callback_url, "secret": secret},
                },
            },
        )
        res_null = (await resp_null.json())["result"]
        sub_id = res_null["id"]
        self.assertIsNotNone(res_null["refreshBefore"])
        refresh_dt = datetime.fromisoformat(res_null["refreshBefore"].replace("Z", "+00:00"))
        self.assertLessEqual(refresh_dt, before + timedelta(minutes=15, seconds=5))
        self.assertGreater(refresh_dt, before)

        # 2) long ttlMs (24h) -> capped at 15 minutes
        resp_long = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 31,
                "method": "events/subscribe",
                "params": {
                    "name": "discord.message.received",
                    "arguments": {"channel_id": "222"},
                    "ttlMs": 24 * 60 * 60 * 1000,
                    "delivery": {"mode": "webhook", "url": self.callback_url, "secret": secret},
                },
            },
        )
        res_long = (await resp_long.json())["result"]
        refresh_long = datetime.fromisoformat(res_long["refreshBefore"].replace("Z", "+00:00"))
        self.assertLessEqual(refresh_long, utc_now() + timedelta(minutes=15, seconds=5))

        # 3) Simulate fresh volatile state (ephemeral SQLite wiped) + repeat subscribe restores same ID
        await self.store.close()
        fresh_store = SqliteBridgeStore(":memory:")
        await fresh_store.connect()
        self.store = fresh_store
        self.mcp_server.store = fresh_store

        resp_restore = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 32,
                "method": "events/subscribe",
                "params": {
                    "name": "discord.message.received",
                    "arguments": {"channel_id": "222"},
                    "ttlMs": None,
                    "delivery": {"mode": "webhook", "url": self.callback_url, "secret": secret},
                },
            },
        )
        res_restore = (await resp_restore.json())["result"]
        self.assertEqual(res_restore["id"], sub_id)
        active = await fresh_store.list_active_subscriptions("discord.message.received")
        self.assertEqual([s.id for s in active], [sub_id])

    async def test_edit_and_delete_message_permissions_and_safety(self) -> None:
        self.bot.config = replace(self.config, writes_enabled=True)
        self.mcp_server.config = self.bot.config

        guild = SimpleNamespace(id=111, me=SimpleNamespace(id=777))
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 222
        channel.guild = guild
        channel.permissions_for = MagicMock(
            return_value=discord.Permissions(
                view_channel=True, read_message_history=True, send_messages=True, manage_messages=False
            )
        )

        own_msg = SimpleNamespace(
            id=6001,
            channel=channel,
            guild=guild,
            author=SimpleNamespace(id=777, bot=True, __str__=lambda self: "pi-bot#0001"),
            created_at=utc_now(),
            reference=None,
            content="old",
            attachments=[],
            jump_url="https://discord.com/channels/111/222/6001",
            edit=AsyncMock(
                return_value=SimpleNamespace(
                    id=6001,
                    channel=channel,
                    guild=guild,
                    author=SimpleNamespace(id=777, bot=True, __str__=lambda self: "pi-bot#0001"),
                    created_at=utc_now(),
                    reference=None,
                    content="new @everyone",
                    attachments=[],
                    jump_url="https://discord.com/channels/111/222/6001",
                )
            ),
            delete=AsyncMock(),
        )
        other_msg = SimpleNamespace(
            id=6002,
            channel=channel,
            guild=guild,
            author=SimpleNamespace(id=42, bot=False, __str__=lambda self: "alice#0001"),
            created_at=utc_now(),
            reference=None,
            content="user msg",
            attachments=[],
            jump_url="https://discord.com/channels/111/222/6002",
            edit=AsyncMock(),
            delete=AsyncMock(),
        )
        channel.fetch_message = AsyncMock(
            side_effect=lambda mid: {6001: own_msg, 6002: other_msg}[mid]
        )
        self.bot.get_channel = MagicMock(return_value=channel)

        # Edit own message succeeds with mass-mention blocking
        edit_ok = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 40,
                "method": "tools/call",
                "params": {
                    "name": "discord_edit_message",
                    "arguments": {"channel_id": "222", "message_id": "6001", "content": "new @everyone"},
                },
            },
        )
        self.assertFalse((await edit_ok.json())["result"]["isError"])
        _, kwargs = own_msg.edit.call_args
        self.assertFalse(kwargs["allowed_mentions"].everyone)
        self.assertFalse(kwargs["allowed_mentions"].roles)

        # Edit another user's message rejected
        edit_other = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 41,
                "method": "tools/call",
                "params": {
                    "name": "discord_edit_message",
                    "arguments": {"channel_id": "222", "message_id": "6002", "content": "hacked"},
                },
            },
        )
        self.assertTrue((await edit_other.json())["result"]["isError"])

        # Delete own message succeeds without manage_messages
        del_own = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 42,
                "method": "tools/call",
                "params": {"name": "discord_delete_message", "arguments": {"channel_id": "222", "message_id": "6001"}},
            },
        )
        self.assertFalse((await del_own.json())["result"]["isError"])
        own_msg.delete.assert_awaited_once()

        # Delete other user's message rejected when manage_messages=False, succeeds when True
        del_other_denied = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 43,
                "method": "tools/call",
                "params": {"name": "discord_delete_message", "arguments": {"channel_id": "222", "message_id": "6002"}},
            },
        )
        self.assertTrue((await del_other_denied.json())["result"]["isError"])

        channel.permissions_for = MagicMock(
            return_value=discord.Permissions(
                view_channel=True, read_message_history=True, send_messages=True, manage_messages=True
            )
        )
        del_other_ok = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 44,
                "method": "tools/call",
                "params": {"name": "discord_delete_message", "arguments": {"channel_id": "222", "message_id": "6002"}},
            },
        )
        self.assertFalse((await del_other_ok.json())["result"]["isError"])
        other_msg.delete.assert_awaited_once()

    async def test_create_and_edit_role_with_native_permissions_and_guards(self) -> None:
        self.bot.config = replace(self.config, writes_enabled=True)
        self.mcp_server.config = self.bot.config

        bot_top = SimpleNamespace(position=10, id=400, __le__=lambda self, other: self.position <= other.position)
        existing_role = SimpleNamespace(
            id=556,
            name="Member",
            position=2,
            color=discord.Color(0x000000),
            hoist=False,
            mentionable=False,
            managed=False,
            is_default=lambda: False,
            permissions=discord.Permissions(view_channel=True, read_message_history=True),
            edit=AsyncMock(return_value=None),
        )
        created_role = SimpleNamespace(
            id=558,
            name="Raider",
            position=3,
            color=discord.Color(0x3498DB),
            hoist=True,
            mentionable=False,
            managed=False,
            permissions=discord.Permissions(send_messages=True),
        )
        guild = SimpleNamespace(
            id=111,
            owner_id=999,
            me=SimpleNamespace(
                id=777,
                top_role=bot_top,
                guild_permissions=discord.Permissions(manage_roles=True, send_messages=True, embed_links=True),
            ),
            get_role=lambda rid: existing_role if rid == 556 else None,
            create_role=AsyncMock(return_value=created_role),
        )
        self.bot.get_guild = MagicMock(return_value=guild)

        # Create role with valid flags
        cr_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 45,
                "method": "tools/call",
                "params": {
                    "name": "discord_create_role",
                    "arguments": {
                        "guild_id": "111",
                        "name": "Raider",
                        "color": "#3498db",
                        "hoist": True,
                        "permissions": {"send_messages": True},
                    },
                },
            },
        )
        self.assertFalse((await cr_resp.json())["result"]["isError"])
        guild.create_role.assert_awaited_once()

        # Unknown permission flag rejected
        bad_flag = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 46,
                "method": "tools/call",
                "params": {
                    "name": "discord_create_role",
                    "arguments": {"guild_id": "111", "name": "Bad", "permissions": {"nonexistent_perm": True}},
                },
            },
        )
        self.assertTrue((await bad_flag.json())["result"]["isError"])

        # Privilege escalation (granting ban_members when bot lacks it) rejected
        esc_flag = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 47,
                "method": "tools/call",
                "params": {
                    "name": "discord_create_role",
                    "arguments": {"guild_id": "111", "name": "Esc", "permissions": {"ban_members": True}},
                },
            },
        )
        self.assertTrue((await esc_flag.json())["result"]["isError"])

        # Edit role merges permissions while preserving existing view_channel & read_message_history
        ed_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 48,
                "method": "tools/call",
                "params": {
                    "name": "discord_edit_role",
                    "arguments": {"guild_id": "111", "role_id": "556", "permissions": {"embed_links": True}},
                },
            },
        )
        self.assertFalse((await ed_resp.json())["result"]["isError"])
        _, edit_kwargs = existing_role.edit.call_args
        merged_perms = edit_kwargs["permissions"]
        self.assertTrue(merged_perms.view_channel)
        self.assertTrue(merged_perms.read_message_history)
        self.assertTrue(merged_perms.embed_links)

    async def test_channel_category_create_edit_move_and_overwrites_plus_introspection(self) -> None:
        self.bot.config = replace(
            self.config,
            allowed_guild_ids=frozenset(),
            allowed_channel_ids=frozenset(),
            writes_enabled=True,
        )
        self.mcp_server.config = self.bot.config

        me = SimpleNamespace(
            id=777,
            guild_permissions=discord.Permissions(manage_channels=True, manage_roles=True),
        )
        cat = MagicMock(spec=discord.CategoryChannel)
        cat.id = 300
        cat.name = "Ops"
        cat.type = discord.ChannelType.category
        cat.position = 1
        cat.category_id = None

        text_ch = MagicMock(spec=discord.TextChannel)
        text_ch.id = 222
        text_ch.name = "general"
        text_ch.type = discord.ChannelType.text
        text_ch.topic = "chat"
        text_ch.position = 0
        text_ch.category_id = None
        text_ch.nsfw = False
        text_ch.slowmode_delay = 0
        text_ch.edit = AsyncMock()
        existing_overwrite = discord.PermissionOverwrite(view_channel=True)
        text_ch.overwrites_for = MagicMock(return_value=existing_overwrite)
        text_ch.set_permissions = AsyncMock()

        role_target = SimpleNamespace(id=556, name="Member")
        guild = SimpleNamespace(
            id=111,
            me=me,
            channels=[cat, text_ch],
            get_channel=lambda cid: {300: cat, 222: text_ch}.get(cid),
            get_role=lambda rid: role_target if rid == 556 else None,
            create_category=AsyncMock(return_value=cat),
            create_text_channel=AsyncMock(return_value=text_ch),
        )
        cat.guild = guild
        cat.permissions_for = MagicMock(
            return_value=discord.Permissions(view_channel=True, manage_channels=True, manage_roles=True)
        )
        text_ch.guild = guild
        text_ch.permissions_for = MagicMock(
            return_value=discord.Permissions(view_channel=True, manage_channels=True, manage_roles=True)
        )
        self.bot.get_guild = MagicMock(return_value=guild)
        self.bot.get_channel = MagicMock(side_effect=lambda cid: {300: cat, 222: text_ch}.get(cid))

        # Create category + text channel
        ccat = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 49,
                "method": "tools/call",
                "params": {"name": "discord_create_channel", "arguments": {"guild_id": "111", "name": "Ops", "kind": "category"}},
            },
        )
        self.assertFalse((await ccat.json())["result"]["isError"])
        guild.create_category.assert_awaited_once()

        # Move text channel into category
        move = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 50,
                "method": "tools/call",
                "params": {"name": "discord_edit_channel_metadata", "arguments": {"channel_id": "222", "category_id": "300"}},
            },
        )
        self.assertFalse((await move.json())["result"]["isError"])
        _, mv_kwargs = text_ch.edit.call_args
        self.assertIs(mv_kwargs["category"], cat)

        # Update channel permission overwrite preserving view_channel=True
        perm_set = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 51,
                "method": "tools/call",
                "params": {
                    "name": "discord_set_channel_permissions",
                    "arguments": {
                        "channel_id": "222",
                        "target_type": "role",
                        "target_id": "556",
                        "permissions": {"send_messages": False},
                    },
                },
            },
        )
        self.assertFalse((await perm_set.json())["result"]["isError"])
        _, ow_kwargs = text_ch.set_permissions.call_args
        self.assertTrue(ow_kwargs["overwrite"].view_channel)
        self.assertFalse(ow_kwargs["overwrite"].send_messages)

        # Introspection: all write tools have readOnlyHint=False and no channel/server/role deletion tools exist
        tools_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 52, "method": "tools/list", "params": {}},
        )
        tools = {t["name"]: t for t in (await tools_resp.json())["result"]["tools"]}
        for write_name in (
            "discord_send_message",
            "discord_edit_message",
            "discord_delete_message",
            "discord_create_role",
            "discord_edit_role",
            "discord_manage_member_role",
            "discord_create_channel",
            "discord_edit_channel_metadata",
            "discord_set_channel_permissions",
        ):
            self.assertIn(write_name, tools)
            self.assertFalse(tools[write_name]["annotations"]["readOnlyHint"])
        self.assertTrue(tools["discord_delete_message"]["annotations"]["destructiveHint"])
        for forbidden in ("discord_delete_channel", "discord_delete_category", "discord_delete_guild", "discord_delete_role"):
            self.assertNotIn(forbidden, tools)

    async def test_owner_only_defaults_dm_reply_and_nonowner_blocking(self) -> None:
        self.bot.config = replace(self.config, writes_enabled=True, allow_owner_dms=True, owner_user_ids=frozenset({999}))
        self.mcp_server.config = self.bot.config

        secret = _make_whsec()
        await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 60,
                "method": "events/subscribe",
                "params": {
                    "name": "discord.message.received",
                    "arguments": {},
                    "delivery": {"mode": "webhook", "url": self.callback_url, "secret": secret},
                },
            },
        )
        self.received_webhooks.clear()

        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 222
        channel.guild = SimpleNamespace(id=111, me=SimpleNamespace(id=777))
        channel.permissions_for = MagicMock(
            return_value=discord.Permissions(view_channel=True, read_message_history=True, send_messages=True)
        )

        # Non-owner guild mention blocked by default
        await self.bot.on_message(
            SimpleNamespace(
                id=7001,
                channel=channel,
                guild=channel.guild,
                author=SimpleNamespace(id=42, bot=False, __str__=lambda s: "stranger#0001"),
                webhook_id=None,
                mentions=[self.bot.user],
                reference=None,
                content="<@777> hi",
                attachments=[],
                jump_url="",
            )
        )
        self.assertEqual(len(self.received_webhooks), 0)

        # Owner ordinary reply (no mention, no reply rule) blocked by default
        await self.bot.on_message(
            SimpleNamespace(
                id=7002,
                channel=channel,
                guild=channel.guild,
                author=SimpleNamespace(id=999, bot=False, __str__=lambda s: "owner#0001"),
                webhook_id=None,
                mentions=[],
                reference=SimpleNamespace(
                    message_id=900,
                    resolved=SimpleNamespace(channel=channel, guild=channel.guild, author=SimpleNamespace(id=777)),
                ),
                content="ordinary reply",
                attachments=[],
                jump_url="",
            )
        )
        self.assertEqual(len(self.received_webhooks), 0)

        # Non-owner DM blocked
        dm_stranger = MagicMock(spec=discord.DMChannel)
        dm_stranger.id = 8881
        await self.bot.on_message(
            SimpleNamespace(
                id=7003,
                channel=dm_stranger,
                guild=None,
                author=SimpleNamespace(id=42, bot=False, __str__=lambda s: "stranger#0001"),
                webhook_id=None,
                mentions=[],
                reference=None,
                content="dm me",
                attachments=[],
                jump_url="",
            )
        )
        self.assertEqual(len(self.received_webhooks), 0)

        # Reply before verified owner DM fails closed
        pre_reply = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 61, "method": "tools/call", "params": {"name": "discord_reply_owner_dm", "arguments": {"content": "hi"}}},
        )
        self.assertTrue((await pre_reply.json())["result"]["isError"])

        # Owner 1:1 DM creates owner_dm event and unlocks discord_reply_owner_dm
        dm_owner = MagicMock(spec=discord.DMChannel)
        dm_owner.id = 8882
        dm_owner.send = AsyncMock(
            return_value=SimpleNamespace(
                id=7010,
                channel=dm_owner,
                guild=None,
                author=SimpleNamespace(id=777, bot=True, __str__=lambda s: "pi#0001"),
                created_at=utc_now(),
                reference=None,
                content="ack",
                attachments=[],
                jump_url="",
            )
        )
        self.bot.get_channel = MagicMock(side_effect=lambda cid: dm_owner if cid == 8882 else None)

        await self.bot.on_message(
            SimpleNamespace(
                id=7004,
                channel=dm_owner,
                guild=None,
                author=SimpleNamespace(id=999, bot=False, __str__=lambda s: "owner#0001"),
                webhook_id=None,
                mentions=[],
                reference=None,
                content="hey pi",
                attachments=[],
                jump_url="",
            )
        )
        self.assertEqual(len(self.received_webhooks), 1)
        self.assertEqual(json.loads(self.received_webhooks[0][1])["data"]["trigger_type"], "owner_dm")

        # Generic DM targeting (non-owner user_id) rejected
        bad_dm = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 62, "method": "tools/call", "params": {"name": "discord_reply_owner_dm", "arguments": {"user_id": "42", "content": "spam"}}},
        )
        self.assertTrue((await bad_dm.json())["result"]["isError"])

        # Verified owner DM reply succeeds
        ok_dm = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 63, "method": "tools/call", "params": {"name": "discord_reply_owner_dm", "arguments": {"content": "ack"}}},
        )
        self.assertFalse((await ok_dm.json())["result"]["isError"])
        dm_owner.send.assert_awaited_once()

    async def test_inbound_override_rules_expiry_mute_and_question_detection(self) -> None:
        self.assertTrue(_is_obvious_question("what time is war?"))
        self.assertTrue(_is_obvious_question("anyone around"))
        self.assertFalse(_is_obvious_question("see https://example.com?a=1"))
        self.assertFalse(_is_obvious_question("just chatting here"))

        self.bot.config = replace(self.config, allowed_guild_ids=frozenset(), allowed_channel_ids=frozenset(), owner_user_ids=frozenset({999}))
        self.mcp_server.config = self.bot.config
        await self.store.set_debounce_config(DebounceConfig(sender_cooldown_seconds=0, channel_max_per_minute=20))

        secret = _make_whsec()
        await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 70,
                "method": "events/subscribe",
                "params": {
                    "name": "discord.message.received",
                    "arguments": {},
                    "delivery": {"mode": "webhook", "url": self.callback_url, "secret": secret},
                },
            },
        )
        self.received_webhooks.clear()

        guild = SimpleNamespace(id=111, me=SimpleNamespace(id=777))
        ch1 = MagicMock(spec=discord.TextChannel)
        ch1.id = 222
        ch1.guild = guild
        ch1.permissions_for = MagicMock(return_value=discord.Permissions(view_channel=True, read_message_history=True))
        ch2 = MagicMock(spec=discord.TextChannel)
        ch2.id = 223
        ch2.guild = guild
        ch2.permissions_for = MagicMock(return_value=discord.Permissions(view_channel=True, read_message_history=True))
        self.bot.get_channel = MagicMock(side_effect=lambda cid: {222: ch1, 223: ch2}.get(cid))

        # Catch-all rule (no channel_id and no author_id) must be rejected
        catch_all = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 71, "method": "tools/call", "params": {"name": "discord_set_event_rule", "arguments": {"mode": "allow"}}},
        )
        self.assertTrue((await catch_all.json())["result"]["isError"])

        # Sender-only 7-day allow ("listen to @user as well for 7 days")
        set_sender = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 72,
                "method": "tools/call",
                "params": {"name": "discord_set_event_rule", "arguments": {"mode": "allow", "author_id": "42", "ttl_seconds": 7 * 86400}},
            },
        )
        sender_rule = json.loads((await set_sender.json())["result"]["content"][0]["text"])["rule"]
        self.assertEqual(sender_rule["event_type"], "mention")
        self.assertIsNone(sender_rule["channel_id"])

        # User 42 @mention works across both ch1 and ch2, but chatter and DMs from 42 stay blocked
        await self.bot.on_message(
            SimpleNamespace(id=8001, channel=ch1, guild=guild, author=SimpleNamespace(id=42, bot=False), webhook_id=None, mentions=[self.bot.user], reference=None, content="<@777> ping1", attachments=[], jump_url="")
        )
        await self.bot.on_message(
            SimpleNamespace(id=8002, channel=ch2, guild=guild, author=SimpleNamespace(id=42, bot=False), webhook_id=None, mentions=[self.bot.user], reference=None, content="<@777> ping2", attachments=[], jump_url="")
        )
        await self.bot.on_message(
            SimpleNamespace(id=8003, channel=ch1, guild=guild, author=SimpleNamespace(id=42, bot=False), webhook_id=None, mentions=[], reference=None, content="ordinary chatter", attachments=[], jump_url="")
        )
        self.assertEqual(len(self.received_webhooks), 2)

        # Mute rule overrides allow rule for a non-owner
        await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 73, "method": "tools/call", "params": {"name": "discord_set_event_rule", "arguments": {"mode": "mute", "author_id": "42", "event_type": "*"}}},
        )
        await self.bot.on_message(
            SimpleNamespace(id=8004, channel=ch1, guild=guild, author=SimpleNamespace(id=42, bot=False), webhook_id=None, mentions=[self.bot.user], reference=None, content="<@777> muted", attachments=[], jump_url="")
        )
        self.assertEqual(len(self.received_webhooks), 2)

        # Expired rule fails closed
        await self.store.upsert_inbound_rule(
            InboundEventRule(
                rule_id="rule_expired",
                mode="allow",
                channel_id="222",
                author_id="44",
                event_type="question",
                expires_at=utc_now() - timedelta(seconds=10),
            )
        )
        await self.bot.on_message(
            SimpleNamespace(id=8005, channel=ch1, guild=guild, author=SimpleNamespace(id=44, bot=False), webhook_id=None, mentions=[], reference=None, content="anyone here?", attachments=[], jump_url="")
        )
        self.assertEqual(len(self.received_webhooks), 2)

        # Active question rule allows obvious questions
        await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 74, "method": "tools/call", "params": {"name": "discord_set_event_rule", "arguments": {"mode": "allow", "channel_id": "222", "event_type": "question"}}},
        )
        await self.bot.on_message(
            SimpleNamespace(id=8006, channel=ch1, guild=guild, author=SimpleNamespace(id=44, bot=False), webhook_id=None, mentions=[], reference=None, content="what time is war?", attachments=[], jump_url="")
        )
        self.assertEqual(len(self.received_webhooks), 3)

    async def test_debounce_cooldown_channel_cap_and_owner_dm_isolation(self) -> None:
        cfg = await self.store.get_debounce_config()
        self.assertEqual(cfg.sender_cooldown_seconds, 30)
        self.assertEqual(cfg.channel_max_per_minute, 6)

        t0 = utc_now()
        self.assertEqual(await self.store.check_and_record_dispatch("999", "222", is_dm=False, now=t0), (True, None))
        self.assertEqual(
            await self.store.check_and_record_dispatch("999", "222", is_dm=False, now=t0 + timedelta(seconds=10)),
            (False, "sender_cooldown"),
        )
        self.assertEqual(
            await self.store.check_and_record_dispatch("999", "8882", is_dm=True, now=t0 + timedelta(seconds=10)),
            (True, None),
        )
        for idx in range(5):
            self.assertEqual(
                await self.store.check_and_record_dispatch(str(100 + idx), "222", is_dm=False, now=t0 + timedelta(seconds=idx + 1)),
                (True, None),
            )
        self.assertEqual(
            await self.store.check_and_record_dispatch("200", "222", is_dm=False, now=t0 + timedelta(seconds=20)),
            (False, "channel_rate_cap"),
        )

        set_deb = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 80, "method": "tools/call", "params": {"name": "discord_set_debounce_config", "arguments": {"sender_cooldown_seconds": 15, "channel_max_per_minute": 10}}},
        )
        self.assertFalse((await set_deb.json())["result"]["isError"])
        got_deb = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 81, "method": "tools/call", "params": {"name": "discord_get_debounce_config", "arguments": {}}},
        )
        deb_payload = json.loads((await got_deb.json())["result"]["content"][0]["text"])
        self.assertEqual(deb_payload["sender_cooldown_seconds"], 15)
        self.assertEqual(deb_payload["channel_max_per_minute"], 10)

    async def test_postgres_single_table_store_idempotency_crud_expiry_and_caching(self) -> None:
        executed_sql: list[str] = []
        state_rows: dict[tuple[str, str], dict[str, object]] = {}

        class FakeConn:
            async def execute(self, sql: str, *args: object) -> str:
                executed_sql.append(sql)
                if "CREATE SCHEMA IF NOT EXISTS pi_bridge" in sql:
                    return "CREATE TABLE"
                if "INSERT INTO pi_bridge.state" in sql:
                    if "'subscription'" in sql:
                        kind, key, payload, expires = "subscription", str(args[0]), str(args[1]), args[2]
                    elif "'verification'" in sql:
                        kind, key, payload, expires = "verification", str(args[0]), str(args[1]), args[2]
                    elif "'inbound_rule'" in sql:
                        kind, key, payload, expires = "inbound_rule", str(args[0]), str(args[1]), args[2]
                    elif "'debounce'" in sql:
                        kind, key, payload, expires = "debounce", "default", str(args[0]), None
                    elif "'owner_dm'" in sql:
                        kind, key, payload, expires = "owner_dm", str(args[0]), str(args[1]), None
                    else:
                        raise AssertionError(f"Unexpected INSERT SQL: {sql}")
                    state_rows[(kind, key)] = {
                        "record_key": key,
                        "payload_json": payload,
                        "expires_at": expires,
                    }
                    return "INSERT 0 1"
                if "DELETE FROM pi_bridge.state" in sql:
                    kind = "subscription" if "'subscription'" in sql else "inbound_rule"
                    existed = state_rows.pop((kind, str(args[0])), None) is not None
                    return "DELETE 1" if existed else "DELETE 0"
                raise AssertionError(f"Unexpected execute SQL: {sql}")

            async def fetchrow(self, sql: str, *args: object):
                executed_sql.append(sql)
                if "kind = 'subscription'" in sql:
                    return state_rows.get(("subscription", str(args[0])))
                if "kind = 'verification'" in sql:
                    return state_rows.get(("verification", str(args[0])))
                if "kind = 'debounce'" in sql:
                    return state_rows.get(("debounce", "default"))
                if "kind = 'owner_dm'" in sql:
                    return state_rows.get(("owner_dm", str(args[0])))
                raise AssertionError(f"Unexpected fetchrow SQL: {sql}")

            async def fetch(self, sql: str, *args: object):
                executed_sql.append(sql)
                if "kind = 'subscription'" in sql:
                    now = args[0]
                    return [
                        row
                        for (k, _), row in state_rows.items()
                        if k == "subscription" and (row["expires_at"] is None or row["expires_at"] > now)  # type: ignore[operator]
                    ]
                if "kind = 'inbound_rule'" in sql:
                    return [row for (k, _), row in state_rows.items() if k == "inbound_rule"]
                raise AssertionError(f"Unexpected fetch SQL: {sql}")

        class FakeAcquire:
            async def __aenter__(self) -> FakeConn:
                return FakeConn()

            async def __aexit__(self, *_args: object) -> None:
                return None

        class FakePool:
            def acquire(self) -> FakeAcquire:
                return FakeAcquire()

            async def close(self) -> None:
                return None

        create_pool_calls: list[dict[str, object]] = []

        async def fake_create_pool(dsn: str, **kwargs: object) -> FakePool:
            create_pool_calls.append({"dsn": dsn, **kwargs})
            return FakePool()

        fake_asyncpg = SimpleNamespace(create_pool=fake_create_pool)
        store = PostgresBridgeStore("postgresql://pak-shared/db")
        with patch.dict("sys.modules", {"asyncpg": fake_asyncpg}):
            await store.connect()
            await store.connect()  # idempotent second startup

        self.assertEqual(create_pool_calls[-1]["min_size"], 0)
        self.assertEqual(create_pool_calls[-1]["max_size"], 2)
        self.assertEqual(create_pool_calls[-1]["statement_cache_size"], 0)

        # Verify migration SQL only creates pi_bridge schema + pi_bridge.state table
        for ddl in executed_sql:
            self.assertNotIn("DROP", ddl.upper())
            self.assertNotIn("public.", ddl.lower())

        executed_sql.clear()

        now = utc_now()
        sub_id = compute_subscription_id(
            "pi-owner",
            "https://example.com/hook",
            "discord.message.received",
            {"channel_id": "222"},
        )
        sub = SubscriptionRecord(
            id=sub_id,
            principal="pi-owner",
            event_name="discord.message.received",
            arguments={"channel_id": "222"},
            arguments_json=canonical_json({"channel_id": "222"}),
            callback_url="https://example.com/hook",
            signing_secret=_make_whsec(),
            expires_at=now + timedelta(minutes=15),
        )
        await store.upsert_subscription(sub)
        got_sub = await store.get_subscription(sub_id)
        self.assertIsNotNone(got_sub)
        assert got_sub is not None
        self.assertEqual(got_sub.id, sub_id)
        self.assertEqual(len(await store.list_active_subscriptions("discord.message.received", now=now)), 1)
        self.assertEqual(await store.list_active_subscriptions("discord.message.received", now=now + timedelta(minutes=20)), [])

        await store.mark_callback_verified("pi-owner", "https://example.com/hook", now + timedelta(minutes=5))
        self.assertTrue(await store.is_callback_verified("pi-owner", "https://example.com/hook", now=now))
        self.assertFalse(await store.is_callback_verified("pi-owner", "https://example.com/hook", now=now + timedelta(minutes=10)))

        # Rules CRUD + expiry + in-memory cache (second read issues zero SQL)
        active_rule = InboundEventRule("rule_a", "allow", None, "42", "mention", expires_at=now + timedelta(days=7))
        expired_rule = InboundEventRule("rule_b", "allow", "222", "43", "question", expires_at=now - timedelta(seconds=5))
        await store.upsert_inbound_rule(active_rule)
        await store.upsert_inbound_rule(expired_rule)

        sql_count_before_first_read = len(executed_sql)
        rules1 = await store.list_inbound_rules(now=now)
        self.assertEqual([r.rule_id for r in rules1], ["rule_a"])
        sql_count_after_first_read = len(executed_sql)
        self.assertGreater(sql_count_after_first_read, sql_count_before_first_read)

        rules2 = await store.list_inbound_rules(now=now)
        self.assertEqual([r.rule_id for r in rules2], ["rule_a"])
        self.assertEqual(len(executed_sql), sql_count_after_first_read)  # cached!

        # Debounce config CRUD + in-memory cache
        await store.set_debounce_config(DebounceConfig(sender_cooldown_seconds=45, channel_max_per_minute=4))
        sql_before_deb = len(executed_sql)
        deb = await store.get_debounce_config()
        self.assertEqual(deb.sender_cooldown_seconds, 45)
        self.assertEqual(len(executed_sql), sql_before_deb)  # cached!

        # Verified owner DM metadata
        await store.record_verified_owner_dm("999", "8882", "7004", now=now)
        dm_state = await store.get_verified_owner_dm("999")
        self.assertIsNotNone(dm_state)
        assert dm_state is not None
        self.assertEqual(dm_state.dm_channel_id, "8882")

        self.assertTrue(await store.remove_inbound_rule("rule_a"))
        self.assertTrue(await store.delete_subscription("pi-owner", "discord.message.received", sub.arguments_json, sub.callback_url))

        # Every runtime query touched only pi_bridge.state
        for sql in executed_sql:
            self.assertIn("pi_bridge.state", sql)

        await store.close()

    async def test_search_dm_history_attachments_and_moderation(self) -> None:
        self.bot.config = replace(
            self.config,
            allowed_guild_ids=frozenset(),
            allowed_channel_ids=frozenset(),
            writes_enabled=True,
            owner_user_ids=frozenset({999}),
        )
        self.mcp_server.config = self.bot.config

        # 1) Native guild search: query serialization, 202 indexing retry, per-channel/NSFW filtering
        me = SimpleNamespace(id=777, guild_permissions=discord.Permissions(kick_members=True, ban_members=True, moderate_members=True), top_role=SimpleNamespace(position=10))
        ch_ok = MagicMock(spec=discord.TextChannel)
        ch_ok.id = 222
        ch_ok.nsfw = False
        ch_ok.permissions_for = MagicMock(return_value=discord.Permissions(view_channel=True, read_message_history=True))

        ch_nsfw = MagicMock(spec=discord.TextChannel)
        ch_nsfw.id = 223
        ch_nsfw.nsfw = True
        ch_nsfw.permissions_for = MagicMock(return_value=discord.Permissions(view_channel=True, read_message_history=True))

        ch_hidden = MagicMock(spec=discord.TextChannel)
        ch_hidden.id = 224
        ch_hidden.nsfw = False
        ch_hidden.permissions_for = MagicMock(return_value=discord.Permissions(view_channel=False, read_message_history=False))

        guild = SimpleNamespace(
            id=111,
            owner_id=999,
            me=me,
            get_channel=lambda cid: {222: ch_ok, 223: ch_nsfw, 224: ch_hidden}.get(cid),
        )
        ch_ok.guild = guild
        ch_nsfw.guild = guild
        ch_hidden.guild = guild
        self.bot.get_guild = MagicMock(return_value=guild)
        self.bot.get_channel = MagicMock(side_effect=lambda cid: {222: ch_ok, 223: ch_nsfw, 224: ch_hidden}.get(cid))

        search_calls: list[tuple[str, list[tuple[str, str]]]] = []

        async def fake_http_request(route, **kwargs):
            search_calls.append((route.path, list(kwargs.get("params") or [])))
            if len(search_calls) == 1:
                return {"code": 110000, "retry_after": 0.05}
            return {
                "total_results": 3,
                "messages": [
                    [{"id": "101", "channel_id": "222", "hit": True, "content": "hello", "timestamp": "2026-12-01T00:00:00Z", "author": {"id": "42", "username": "alice"}, "attachments": [{"id": "901", "filename": "a\n.png", "content_type": "image/png", "size": 123, "url": "https://cdn.discordapp.com/secret.png"}]}],
                    [{"id": "102", "channel_id": "223", "hit": True, "content": "nsfw", "timestamp": "2026-12-01T00:00:00Z", "author": {"id": "42", "username": "alice"}, "attachments": []}],
                    [{"id": "103", "channel_id": "224", "hit": True, "content": "secret", "timestamp": "2026-12-01T00:00:00Z", "author": {"id": "42", "username": "alice"}, "attachments": []}],
                ],
            }

        self.bot.http.request = AsyncMock(side_effect=fake_http_request)
        s_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 90,
                "method": "tools/call",
                "params": {
                    "name": "discord_search_messages",
                    "arguments": {
                        "guild_id": "111",
                        "content": "hello",
                        "author_id": ["42"],
                        "has": ["image"],
                        "min_date": "2026-12-01T00:00:00Z",
                        "limit": 25,
                    },
                },
            },
        )
        s_payload = json.loads((await s_resp.json())["result"]["content"][0]["text"])
        self.assertEqual(len(search_calls), 2)
        self.assertEqual(s_payload["returned_count"], 1)
        self.assertTrue(s_payload["partial"])
        self.assertNotIn("total_results", s_payload)  # inaccessible counts withheld
        self.assertEqual(s_payload["messages"][0]["attachments"][0]["filename"], "a.png")
        self.assertNotIn("url", s_payload["messages"][0]["attachments"][0])

        # 2) Bot-participating 1:1 DM history (owner & non-owner) + GroupChannel rejection
        dm_other = MagicMock(spec=discord.DMChannel)
        dm_other.id = 8889
        dm_other.guild = None
        dm_other.recipient = SimpleNamespace(id=42)

        async def _dm_hist(**_kwargs):
            yield SimpleNamespace(
                id=501,
                channel=dm_other,
                guild=None,
                author=SimpleNamespace(id=42, bot=False, __str__=lambda s: "alice"),
                created_at=utc_now(),
                reference=None,
                content="hi pi",
                attachments=[],
                jump_url="https://discord.com/channels/@me/8889/501",
            )

        dm_other.history = MagicMock(return_value=_dm_hist())
        self.bot.get_channel = MagicMock(side_effect=lambda cid: {222: ch_ok, 8889: dm_other}.get(cid))

        # Non-owner DM observation records participant channel for history, without firing webhook event
        self.received_webhooks.clear()
        await self.bot.on_message(
            SimpleNamespace(id=501, channel=dm_other, guild=None, author=SimpleNamespace(id=42, bot=False), webhook_id=None, mentions=[], reference=None, content="hi pi", attachments=[], jump_url="")
        )
        self.assertEqual(len(self.received_webhooks), 0)

        dm_hist_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 91, "method": "tools/call", "params": {"name": "discord_get_dm_messages", "arguments": {"user_id": "42"}}},
        )
        dm_payload = json.loads((await dm_hist_resp.json())["result"]["content"][0]["text"])
        self.assertEqual(dm_payload["participant_user_id"], "42")
        self.assertEqual(len(dm_payload["messages"]), 1)

        # GroupChannel DM rejected
        group_dm = MagicMock(spec=discord.GroupChannel)
        group_dm.id = 8890
        self.bot.get_channel = MagicMock(side_effect=lambda cid: {222: ch_ok, 8889: dm_other, 8890: group_dm}.get(cid))
        grp_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 92, "method": "tools/call", "params": {"name": "discord_get_dm_messages", "arguments": {"dm_channel_id": "8890"}}},
        )
        self.assertTrue((await grp_resp.json())["result"]["isError"])

        # 3) Attachments: CDN SSRF guard + genuine MCP image content + video metadata-only
        with self.assertRaises(ValueError):
            validate_discord_cdn_url("http://cdn.discordapp.com/a.png")
        with self.assertRaises(ValueError):
            validate_discord_cdn_url("https://evil.example.com/a.png")

        cdn_app = web.Application()
        cdn_app.router.add_get("/img.png", lambda _r: web.Response(body=b"\x89PNG\r\n\x1a\n", content_type="image/png"))
        cdn_server = TestServer(cdn_app)
        await cdn_server.start_server()
        try:
            img_url = str(cdn_server.make_url("/img.png"))
            att_img = SimpleNamespace(id=910, filename="chart.png", content_type="image/png", size=8, width=10, height=10, description="chart", duration=None, url=img_url)
            att_vid = SimpleNamespace(id=911, filename="clip.mp4", content_type="video/mp4", size=1024, width=640, height=360, description=None, duration=4.5, url=img_url)
            ch_ok.fetch_message = AsyncMock(return_value=SimpleNamespace(id=601, attachments=[att_img, att_vid]))

            # Test genuine MCP image block via open_attachment with patched CDN host validator
            with patch("pi.bridge.attachments.validate_discord_cdn_url", return_value=img_url):
                open_img = await self.client.post(
                    "/mcp",
                    headers=self._auth_headers(),
                    json={"jsonrpc": "2.0", "id": 93, "method": "tools/call", "params": {"name": "discord_open_attachment", "arguments": {"channel_id": "222", "message_id": "601", "attachment_id": "910"}}},
                )
            open_img_res = (await open_img.json())["result"]
            self.assertFalse(open_img_res["isError"])
            self.assertEqual(open_img_res["content"][1]["type"], "image")
            self.assertEqual(open_img_res["content"][1]["mimeType"], "image/png")

            open_vid = await self.client.post(
                "/mcp",
                headers=self._auth_headers(),
                json={"jsonrpc": "2.0", "id": 94, "method": "tools/call", "params": {"name": "discord_open_attachment", "arguments": {"channel_id": "222", "message_id": "601", "attachment_id": "911"}}},
            )
            vid_meta = json.loads((await open_vid.json())["result"]["content"][0]["text"])
            self.assertFalse(vid_meta["opened"])
            self.assertEqual(vid_meta["duration_seconds"], 4.5)
        finally:
            await cdn_server.close()

        # 4) Moderation tool: ban uses delete_message_seconds=0, timeout enforces duration, owner/hierarchy blocked
        target = SimpleNamespace(id=42, top_role=SimpleNamespace(position=2), kick=AsyncMock(), ban=AsyncMock(), timeout=AsyncMock())
        high_target = SimpleNamespace(id=43, top_role=SimpleNamespace(position=10), kick=AsyncMock(), ban=AsyncMock(), timeout=AsyncMock())
        guild.get_member = lambda uid: {42: target, 43: high_target}.get(uid)

        ban_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 95, "method": "tools/call", "params": {"name": "discord_moderate_member", "arguments": {"guild_id": "111", "user_id": "42", "action": "ban", "reason": "spam"}}},
        )
        self.assertFalse((await ban_resp.json())["result"]["isError"])
        target.ban.assert_awaited_once_with(reason="spam", delete_message_seconds=0)

        owner_mod = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 96, "method": "tools/call", "params": {"name": "discord_moderate_member", "arguments": {"guild_id": "111", "user_id": "999", "action": "kick"}}},
        )
        self.assertTrue((await owner_mod.json())["result"]["isError"])

        high_mod = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 97, "method": "tools/call", "params": {"name": "discord_moderate_member", "arguments": {"guild_id": "111", "user_id": "43", "action": "timeout", "duration_minutes": 10}}},
        )
        self.assertTrue((await high_mod.json())["result"]["isError"])

        to_ok = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 98, "method": "tools/call", "params": {"name": "discord_moderate_member", "arguments": {"guild_id": "111", "user_id": "42", "action": "timeout", "duration_minutes": 15}}},
        )
        self.assertFalse((await to_ok.json())["result"]["isError"])
        target.timeout.assert_awaited_once()

    async def test_pdf_isolated_extraction_fallbacks_and_scoped_search_total_results(self) -> None:
        self.bot.config = replace(
            self.config,
            allowed_guild_ids=frozenset(),
            allowed_channel_ids=frozenset(),
            writes_enabled=True,
        )
        self.mcp_server.config = self.bot.config

        # Build a minimal valid PDF with real extractable text ("Hello Pi PDF")
        def _make_pdf(stream_text: str) -> bytes:
            stream_bytes = stream_text.encode("latin1")
            objs = [
                b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
                b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
                b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj\n",
                b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
                f"5 0 obj << /Length {len(stream_bytes)} >>\nstream\n".encode("latin1") + stream_bytes + b"\nendstream\nendobj\n",
            ]
            out = bytearray(b"%PDF-1.4\n")
            offsets = []
            for obj in objs:
                offsets.append(len(out))
                out.extend(obj)
            xref_pos = len(out)
            out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("latin1"))
            for off in offsets:
                out.extend(f"{off:010d} 00000 n \n".encode("latin1"))
            out.extend(f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("latin1"))
            return bytes(out)

        text_pdf = _make_pdf("BT /F1 12 Tf 72 720 Td (Hello Pi PDF) Tj ET")
        scanned_pdf = _make_pdf("")
        bad_pdf = b"%PDF-1.4\nnot-a-valid-pdf-body"

        cdn_app = web.Application()
        cdn_app.router.add_get("/text.pdf", lambda _r: web.Response(body=text_pdf, content_type="application/pdf"))
        cdn_app.router.add_get("/scan.pdf", lambda _r: web.Response(body=scanned_pdf, content_type="application/pdf"))
        cdn_app.router.add_get("/bad.pdf", lambda _r: web.Response(body=bad_pdf, content_type="application/pdf"))
        cdn_server = TestServer(cdn_app)
        await cdn_server.start_server()

        ch = MagicMock(spec=discord.TextChannel)
        ch.id = 222
        ch.nsfw = False
        guild = SimpleNamespace(
            id=111,
            me=SimpleNamespace(id=777),
            get_channel=lambda cid: ch if cid == 222 else None,
        )
        ch.guild = guild
        ch.permissions_for = MagicMock(return_value=discord.Permissions(view_channel=True, read_message_history=True))
        self.bot.get_guild = MagicMock(return_value=guild)
        self.bot.get_channel = MagicMock(side_effect=lambda cid: ch if cid == 222 else None)

        try:
            att_text = SimpleNamespace(id=920, filename="doc.pdf", content_type="application/pdf", size=len(text_pdf), width=None, height=None, description=None, duration=None, url=str(cdn_server.make_url("/text.pdf")))
            att_scan = SimpleNamespace(id=921, filename="scan.pdf", content_type="application/pdf", size=len(scanned_pdf), width=None, height=None, description=None, duration=None, url=str(cdn_server.make_url("/scan.pdf")))
            att_bad = SimpleNamespace(id=922, filename="bad.pdf", content_type="application/pdf", size=len(bad_pdf), width=None, height=None, description=None, duration=None, url=str(cdn_server.make_url("/bad.pdf")))
            ch.fetch_message = AsyncMock(return_value=SimpleNamespace(id=602, attachments=[att_text, att_scan, att_bad]))

            with patch("pi.bridge.attachments.validate_discord_cdn_url", side_effect=lambda u: u):
                r_text = await self.client.post(
                    "/mcp",
                    headers=self._auth_headers(),
                    json={"jsonrpc": "2.0", "id": 100, "method": "tools/call", "params": {"name": "discord_open_attachment", "arguments": {"channel_id": "222", "message_id": "602", "attachment_id": "920"}}},
                )
                p_text = json.loads((await r_text.json())["result"]["content"][0]["text"])
                self.assertTrue(p_text["opened"])
                self.assertEqual(p_text["page_count"], 1)
                self.assertIn("Hello Pi PDF", p_text["text"])

                r_scan = await self.client.post(
                    "/mcp",
                    headers=self._auth_headers(),
                    json={"jsonrpc": "2.0", "id": 101, "method": "tools/call", "params": {"name": "discord_open_attachment", "arguments": {"channel_id": "222", "message_id": "602", "attachment_id": "921"}}},
                )
                p_scan = json.loads((await r_scan.json())["result"]["content"][0]["text"])
                self.assertFalse(p_scan["opened"])
                self.assertIn("scanned", p_scan["reason"].lower())

                r_bad = await self.client.post(
                    "/mcp",
                    headers=self._auth_headers(),
                    json={"jsonrpc": "2.0", "id": 102, "method": "tools/call", "params": {"name": "discord_open_attachment", "arguments": {"channel_id": "222", "message_id": "602", "attachment_id": "922"}}},
                )
                p_bad = json.loads((await r_bad.json())["result"]["content"][0]["text"])
                self.assertFalse(p_bad["opened"])
        finally:
            await cdn_server.close()

        # Unscoped search omits total_results even when omitted == 0; channel-scoped search includes it
        self.bot.http.request = AsyncMock(
            return_value={
                "total_results": 10,
                "messages": [[{"id": "101", "channel_id": "222", "hit": True, "content": "hi", "timestamp": "2026-12-01T00:00:00Z", "author": {"id": "42", "username": "alice"}, "attachments": []}]],
            }
        )
        unscoped = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 103, "method": "tools/call", "params": {"name": "discord_search_messages", "arguments": {"guild_id": "111", "content": "hi"}}},
        )
        self.assertNotIn("total_results", json.loads((await unscoped.json())["result"]["content"][0]["text"]))

        scoped = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={"jsonrpc": "2.0", "id": 104, "method": "tools/call", "params": {"name": "discord_search_messages", "arguments": {"guild_id": "111", "channel_id": "222", "content": "hi"}}},
        )
        self.assertEqual(json.loads((await scoped.json())["result"]["content"][0]["text"])["total_results"], 10)

    async def test_cohost_missing_token_fails_isolated(self) -> None:
        app = web.Application()
        with patch.dict(os.environ, {"PI_BRIDGE_COHOST": "true"}, clear=True):
            runtime = await maybe_attach_cohosted_bridge(app)
            self.assertIsNone(runtime)

    async def test_owner_bypasses_mutes_and_cooldown_with_channel_cap_and_typing_pulse(self) -> None:
        owner_id = 999
        self.bot.config = replace(self.config, owner_user_ids=frozenset({owner_id}))
        self.mcp_server.config = self.bot.config
        self.webhook_client.allow_insecure_local = True
        await self.store.upsert_inbound_rule(
            InboundEventRule(
                rule_id="mute-owner-mention",
                mode="mute",
                channel_id=None,
                author_id=str(owner_id),
                event_type="mention",
            )
        )
        await self.store.set_mute_rule(
            MuteRule(
                scope_key=f"user:{owner_id}",
                user_id=str(owner_id),
                muted_until=utc_now() + timedelta(minutes=5),
            )
        )

        received_events: list[dict[str, Any]] = []
        hook_status = 200

        async def hook_handler(request: web.Request) -> web.Response:
            if hook_status == 200:
                received_events.append(await request.json())
            return web.Response(status=hook_status, text="ok" if hook_status == 200 else "err")

        hook_app = web.Application()
        hook_app.router.add_post("/hook", hook_handler)
        hook_runner = web.AppRunner(hook_app)
        await hook_runner.setup()
        hook_site = web.TCPSite(hook_runner, host="127.0.0.1", port=0)
        await hook_site.start()
        try:
            hook_port = int(hook_site._server.sockets[0].getsockname()[1])  # type: ignore[union-attr]
            await self.store.upsert_subscription(
                SubscriptionRecord(
                    id="sub_owner_bypass",
                    principal="pi-owner",
                    event_name="discord.message.received",
                    arguments={},
                    arguments_json=canonical_json({}),
                    callback_url=f"http://127.0.0.1:{hook_port}/hook",
                    signing_secret="whsec_MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
                    previous_secret=None,
                    previous_secret_expires_at=None,
                    expires_at=None,
                )
            )

            guild = MagicMock(spec=discord.Guild)
            guild.id = 111
            guild.me = SimpleNamespace(id=777)
            channel = MagicMock(spec=discord.TextChannel)
            channel.id = 222
            channel.guild = guild
            channel.permissions_for = MagicMock(
                return_value=discord.Permissions(view_channel=True, read_message_history=True)
            )
            channel.fetch_message = AsyncMock(return_value=SimpleNamespace(author=self.bot.user))
            typing_calls = 0

            class _TypingCtx:
                async def __aenter__(self_ctx):
                    nonlocal typing_calls
                    typing_calls += 1
                    return None

                async def __aexit__(self_ctx, *_exc):
                    return False

            channel.typing = MagicMock(side_effect=lambda: _TypingCtx())

            # One reply and five mentions are delivered before the channel cap.
            for idx in range(7):
                msg = SimpleNamespace(
                    id=5000 + idx,
                    channel=channel,
                    guild=guild,
                    author=SimpleNamespace(id=owner_id, bot=False, __str__=lambda s: "vibhor"),
                    webhook_id=None,
                    mentions=[self.bot.user] if idx else [],
                    reference=None if idx else SimpleNamespace(message_id=4999, resolved=None),
                    content=f"<@777> ping {idx}" if idx else "reply without a ping",
                    attachments=[],
                    jump_url=f"https://discord.com/channels/111/222/{5000 + idx}",
                )
                await self.bot.on_message(msg)

            self.assertEqual(len(received_events), 6)
            self.assertEqual(received_events[0]["data"]["trigger_type"], "reply")
            self.assertEqual(typing_calls, 6)

            # Non-2xx delivery does not trigger typing pulse
            hook_status = 500
            ch2 = MagicMock(spec=discord.TextChannel)
            ch2.id = 223
            ch2.guild = guild
            ch2.permissions_for = channel.permissions_for
            ch2_typing = 0

            class _TypingCtx2:
                async def __aenter__(self_ctx):
                    nonlocal ch2_typing
                    ch2_typing += 1
                    return None

                async def __aexit__(self_ctx, *_exc):
                    return False

            ch2.typing = MagicMock(side_effect=lambda: _TypingCtx2())
            # Update allowed channels temporarily to include 223
            self.bot.config = replace(self.bot.config, allowed_channel_ids=frozenset({222, 223}))
            self.mcp_server.config = self.bot.config
            msg_fail = SimpleNamespace(
                id=5099,
                channel=ch2,
                guild=guild,
                author=SimpleNamespace(id=owner_id, bot=False, __str__=lambda s: "vibhor"),
                webhook_id=None,
                mentions=[self.bot.user],
                reference=None,
                content="<@777> fail hook",
                attachments=[],
                jump_url="https://discord.com/channels/111/223/5099",
            )
            await self.bot.on_message(msg_fail)
            self.assertEqual(ch2_typing, 0)
        finally:
            await hook_runner.cleanup()

    async def test_stale_owner_dm_rejected_on_bot_identity_change(self) -> None:
        self.bot.config = replace(self.config, writes_enabled=True, allow_owner_dms=True, owner_user_ids=frozenset({999}))
        self.mcp_server.config = self.bot.config

        dm_ch = MagicMock(spec=discord.DMChannel)
        dm_ch.id = 8882
        dm_ch.send = AsyncMock(
            return_value=SimpleNamespace(
                id=9001,
                channel=dm_ch,
                guild=None,
                author=SimpleNamespace(id=777, bot=True, __str__=lambda s: "Pi"),
                created_at=None,
                reference=None,
                content="ok",
                attachments=[],
                jump_url="https://discord.com/channels/@me/8882/9001",
            )
        )
        msg_dm = SimpleNamespace(
            id=8001,
            channel=dm_ch,
            guild=None,
            author=SimpleNamespace(id=999, bot=False, __str__=lambda s: "owner"),
            webhook_id=None,
            mentions=[],
            reference=None,
            content="hello",
            attachments=[],
            jump_url="https://discord.com/channels/@me/8882/8001",
        )
        await self.bot.on_message(msg_dm)
        self.bot.get_channel = MagicMock(return_value=dm_ch)

        ok_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 210,
                "method": "tools/call",
                "params": {"name": "discord_reply_owner_dm", "arguments": {"content": "hi"}},
            },
        )
        self.assertFalse((await ok_resp.json())["result"]["isError"])

        # Switch active bot user ID -> stale DM mapping for bot 777 must fail closed
        self.bot._connection.user = SimpleNamespace(id=888, bot=True)
        stale_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 211,
                "method": "tools/call",
                "params": {"name": "discord_reply_owner_dm", "arguments": {"content": "hi again"}},
            },
        )
        self.assertTrue((await stale_resp.json())["result"]["isError"])

    async def test_saved_connector_tools_member_mod_audit_threads_pins_reactions(self) -> None:
        self.bot.config = replace(self.config, writes_enabled=True, allowed_channel_ids=frozenset())
        self.mcp_server.config = self.bot.config

        guild = MagicMock(spec=discord.Guild)
        guild.id = 111
        guild.owner_id = 1
        me = MagicMock(spec=discord.Member)
        me.id = 777
        me.guild_permissions = discord.Permissions(
            view_channel=True,
            read_message_history=True,
            send_messages=True,
            send_messages_in_threads=True,
            manage_messages=True,
            manage_nicknames=True,
            ban_members=True,
            view_audit_log=True,
            add_reactions=True,
        )
        me.top_role = SimpleNamespace(position=50)
        guild.me = me
        default_role = MagicMock(spec=discord.Role)
        default_role.id = 111
        default_role.name = "@everyone"
        guild.default_role = default_role

        target_role = MagicMock(spec=discord.Role)
        target_role.id = 301
        target_role.name = "Member"
        target_role.position = 10
        target_role.is_default = MagicMock(return_value=False)

        target_member = MagicMock(spec=discord.Member)
        target_member.id = 555
        target_member.name = "alice"
        target_member.global_name = "Alice"
        target_member.display_name = "Ali"
        target_member.nick = "Ali"
        target_member.bot = False
        target_member.display_avatar = SimpleNamespace(url="https://cdn.discordapp.com/avatars/555/abc.png")
        target_member.roles = [target_role]
        target_member.joined_at = None
        target_member.timed_out_until = None
        target_member.top_role = target_role
        target_member.guild_permissions = discord.Permissions(view_channel=True, send_messages=True)
        target_member.edit = AsyncMock(return_value=SimpleNamespace(nick="NewAli"))

        guild.get_member = MagicMock(side_effect=lambda uid: target_member if uid == 555 else None)
        guild.unban = AsyncMock()
        guild.fetch_ban = AsyncMock(return_value=SimpleNamespace(reason="spam"))

        async def _audit_logs(**_kwargs):
            yield SimpleNamespace(
                id=910,
                action=discord.AuditLogAction.ban,
                user=SimpleNamespace(id=1),
                target=SimpleNamespace(id=555),
                reason="spam",
                created_at=None,
            )

        guild.audit_logs = MagicMock(return_value=_audit_logs())

        forum_ch = MagicMock(spec=discord.ForumChannel)
        forum_ch.id = 230
        forum_ch.name = "support-forum"
        forum_ch.type = discord.ChannelType.forum
        forum_ch.topic = None
        forum_ch.position = 2
        forum_ch.category_id = None
        forum_ch.guild = guild
        forum_ch.permissions_for = MagicMock(return_value=discord.Permissions(view_channel=True, read_message_history=True))

        text_ch = MagicMock(spec=discord.TextChannel)
        text_ch.id = 222
        text_ch.name = "general"
        text_ch.type = discord.ChannelType.text
        text_ch.topic = "hi"
        text_ch.nsfw = False
        text_ch.slowmode_delay = 0
        text_ch.position = 1
        text_ch.category_id = None
        text_ch.guild = guild
        text_ch.permissions_for = MagicMock(
            return_value=discord.Permissions(
                view_channel=True,
                read_message_history=True,
                send_messages=True,
                manage_messages=True,
                add_reactions=True,
            )
        )
        text_ch.overwrites = {
            guild.default_role: discord.PermissionOverwrite(send_messages=False),
            target_role: discord.PermissionOverwrite(send_messages=True),
        }

        pub_thread = MagicMock(spec=discord.Thread)
        pub_thread.id = 240
        pub_thread.name = "public-thread"
        pub_thread.parent_id = 222
        pub_thread.type = discord.ChannelType.public_thread
        pub_thread.archived = False
        pub_thread.locked = False
        pub_thread.owner_id = 555
        pub_thread.member_count = 3
        pub_thread.message_count = 5
        pub_thread.created_at = None
        pub_thread.guild = guild
        pub_thread.permissions_for = MagicMock(
            return_value=discord.Permissions(view_channel=True, read_message_history=True, send_messages_in_threads=True)
        )

        priv_thread_excluded = MagicMock(spec=discord.Thread)
        priv_thread_excluded.id = 241
        priv_thread_excluded.name = "secret-thread"
        priv_thread_excluded.parent_id = 222
        priv_thread_excluded.type = discord.ChannelType.private_thread
        priv_thread_excluded.guild = guild
        priv_thread_excluded.me = None
        priv_thread_excluded.permissions_for = MagicMock(
            return_value=discord.Permissions(view_channel=True, read_message_history=True)
        )

        guild.channels = [text_ch, forum_ch]
        guild.active_threads = AsyncMock(return_value=[pub_thread, priv_thread_excluded])

        fake_msg = MagicMock(spec=discord.Message)
        fake_msg.id = 6001
        fake_msg.channel = text_ch
        fake_msg.guild = guild
        fake_msg.author = SimpleNamespace(id=555, bot=False, __str__=lambda s: "alice")
        fake_msg.created_at = None
        fake_msg.reference = None
        fake_msg.content = "pinned note"
        fake_msg.attachments = []
        fake_msg.jump_url = "https://discord.com/channels/111/222/6001"
        fake_msg.pin = AsyncMock()
        fake_msg.unpin = AsyncMock()
        fake_msg.add_reaction = AsyncMock()
        fake_msg.remove_reaction = AsyncMock()

        async def _react_users(**_kwargs):
            yield SimpleNamespace(id=555, name="alice", bot=False)

        reaction_obj = SimpleNamespace(emoji="👍", count=1, me=True, users=MagicMock(return_value=_react_users()))
        fake_msg.reactions = [reaction_obj]

        text_ch.pins = AsyncMock(return_value=[fake_msg])
        text_ch.fetch_message = AsyncMock(return_value=fake_msg)

        self.bot.get_guild = MagicMock(return_value=guild)
        self.bot.get_channel = MagicMock(
            side_effect=lambda cid: {222: text_ch, 230: forum_ch, 240: pub_thread, 241: priv_thread_excluded}.get(cid)
        )

        async def _call(name: str, arguments: dict[str, Any], req_id: int) -> dict[str, Any]:
            resp = await self.client.post(
                "/mcp",
                headers=self._auth_headers(),
                json={"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
            )
            return await resp.json()

        # get_member
        mem_res = json.loads((await _call("discord_get_member", {"guild_id": "111", "user_id": "555"}, 301))["result"]["content"][0]["text"])
        self.assertEqual(mem_res["nick"], "Ali")
        self.assertNotIn("bio", mem_res)

        # set_nickname
        nick_res = json.loads((await _call("discord_set_nickname", {"guild_id": "111", "user_id": "555", "nickname": "NewAli"}, 302))["result"]["content"][0]["text"])
        self.assertEqual(nick_res["nickname"], "NewAli")

        # get_ban_status & unban
        ban_res = json.loads((await _call("discord_get_ban_status", {"guild_id": "111", "user_id": "555"}, 303))["result"]["content"][0]["text"])
        self.assertTrue(ban_res["banned"])
        unban_res = json.loads((await _call("discord_moderate_member", {"guild_id": "111", "user_id": "555", "action": "unban"}, 304))["result"]["content"][0]["text"])
        self.assertTrue(unban_res["ok"])
        guild.unban.assert_awaited_once()

        # explain_permissions
        perm_res = json.loads((await _call("discord_explain_permissions", {"guild_id": "111", "channel_id": "222", "user_id": "555"}, 305))["result"]["content"][0]["text"])
        self.assertIn("send_messages", perm_res["allowed_permissions"])
        self.assertEqual(len(perm_res["overwrites"]), 2)

        # get_audit_log
        audit_res = json.loads((await _call("discord_get_audit_log", {"guild_id": "111", "action": "ban", "limit": 5}, 306))["result"]["content"][0]["text"])
        self.assertEqual(audit_res["entries"][0]["target_id"], "555")

        # list_channels includes ForumChannel & list_threads excludes non-member private thread
        ch_res = json.loads((await _call("discord_list_channels", {"guild_id": "111"}, 307))["result"]["content"][0]["text"])
        self.assertEqual([c["channel_id"] for c in ch_res["channels"]], ["222", "230"])
        th_res = json.loads((await _call("discord_list_threads", {"guild_id": "111"}, 308))["result"]["content"][0]["text"])
        self.assertEqual([t["thread_id"] for t in th_res["threads"]], ["240"])

        # pins & reactions
        pins_res = json.loads((await _call("discord_list_pins", {"channel_id": "222"}, 309))["result"]["content"][0]["text"])
        self.assertEqual(pins_res["messages"][0]["message_id"], "6001")
        await _call("discord_manage_pin", {"channel_id": "222", "message_id": "6001", "action": "pin"}, 310)
        fake_msg.pin.assert_awaited_once()

        reacts_res = json.loads((await _call("discord_list_reactions", {"channel_id": "222", "message_id": "6001", "emoji": "👍"}, 311))["result"]["content"][0]["text"])
        self.assertEqual(reacts_res["users"][0]["user_id"], "555")
        await _call("discord_manage_reaction", {"channel_id": "222", "message_id": "6001", "emoji": "👍", "action": "remove_own"}, 312)
        fake_msg.remove_reaction.assert_awaited_once_with("👍", me)

        # Channel settings includes overwrites; set_channel_permissions enforces hierarchy & privilege-escalation
        ch_set = json.loads((await _call("discord_get_channel_settings", {"channel_id": "222"}, 313))["result"]["content"][0]["text"])
        self.assertEqual(len(ch_set["overwrites"]), 2)

        high_role = MagicMock(spec=discord.Role)
        high_role.id = 399
        high_role.position = 90
        guild.get_role = MagicMock(side_effect=lambda rid: high_role if rid == 399 else target_role)
        text_ch.permissions_for = MagicMock(
            return_value=discord.Permissions(
                view_channel=True,
                read_message_history=True,
                send_messages=True,
                manage_roles=True,
                manage_messages=False,
            )
        )
        hier_err = await _call(
            "discord_set_channel_permissions",
            {"channel_id": "222", "target_type": "role", "target_id": "399", "permissions": {"send_messages": True}},
            314,
        )
        self.assertTrue(hier_err["result"]["isError"])

        esc_err = await _call(
            "discord_set_channel_permissions",
            {"channel_id": "222", "target_type": "role", "target_id": "301", "permissions": {"manage_messages": True}},
            315,
        )
        self.assertTrue(esc_err["result"]["isError"])

        # Message-link history context & thread lookup
        async def _thread_hist(**_kwargs):
            yield fake_msg

        pub_thread.history = MagicMock(return_value=_thread_hist())
        pub_thread.fetch_message = AsyncMock(return_value=fake_msg)
        link_hist = json.loads(
            (await _call("discord_get_messages", {"message_link": "https://discord.com/channels/111/240/6001"}, 316))["result"]["content"][0]["text"]
        )
        self.assertEqual(link_hist["messages"][0]["message_id"], "6001")
        _, th_kw = pub_thread.history.call_args
        self.assertEqual(th_kw["around"].id, 6001)

        link_single = json.loads(
            (await _call("discord_get_message", {"message_link": "https://discord.com/channels/111/240/6001"}, 317))["result"]["content"][0]["text"]
        )
        self.assertEqual(link_single["message"]["message_id"], "6001")

        # Target validation on write tools: owner nickname, self-moderation, other-user reaction removal
        nick_owner = await _call("discord_set_nickname", {"guild_id": "111", "user_id": "1", "nickname": "Nope"}, 318)
        self.assertTrue(nick_owner["result"]["isError"])
        mod_self = await _call("discord_moderate_member", {"guild_id": "111", "user_id": "777", "action": "kick"}, 319)
        self.assertTrue(mod_self["result"]["isError"])
        react_other = await _call("discord_manage_reaction", {"channel_id": "222", "message_id": "6001", "emoji": "👍", "action": "remove"}, 320)
        self.assertTrue(react_other["result"]["isError"])

    async def test_set_channel_permissions_self_view_channel_exception_and_guards(self) -> None:
        self.bot.config = replace(
            self.config,
            writes_enabled=True,
            allowed_guild_ids=frozenset({111}),
            allowed_channel_ids=frozenset(),
        )
        self.mcp_server.config = self.bot.config

        guild = MagicMock(spec=discord.Guild)
        guild.id = 111
        guild.owner_id = 1

        bot_role = SimpleNamespace(id=300, position=50)
        bot_role_obj = MagicMock(spec=discord.Role)
        bot_role_obj.id = 300
        bot_role_obj.position = 50

        peer_role = SimpleNamespace(id=301, position=50)

        me = MagicMock(spec=discord.Member)
        me.id = 777
        me.top_role = bot_role

        peer_member = MagicMock(spec=discord.Member)
        peer_member.id = 888
        peer_member.top_role = peer_role

        guild.me = me
        guild.default_role = MagicMock(spec=discord.Role, id=111)
        guild.get_member = MagicMock(side_effect=lambda uid: {777: me, 888: peer_member}.get(uid))
        guild.get_role = MagicMock(side_effect=lambda rid: bot_role_obj if rid == 300 else None)

        visible_ch = MagicMock(spec=discord.TextChannel)
        visible_ch.id = 222
        visible_ch.guild = guild
        visible_ch.permissions_for = MagicMock(
            return_value=discord.Permissions(view_channel=True, manage_roles=True)
        )
        visible_ch.overwrites_for = MagicMock(
            side_effect=lambda _t: discord.PermissionOverwrite(send_messages=False, embed_links=True)
        )
        visible_ch.set_permissions = AsyncMock()

        hidden_ch = MagicMock(spec=discord.TextChannel)
        hidden_ch.id = 223
        hidden_ch.guild = guild
        hidden_ch.permissions_for = MagicMock(
            return_value=discord.Permissions(view_channel=False, manage_roles=True)
        )
        hidden_ch.set_permissions = AsyncMock()

        no_manage_ch = MagicMock(spec=discord.TextChannel)
        no_manage_ch.id = 224
        no_manage_ch.guild = guild
        no_manage_ch.permissions_for = MagicMock(
            return_value=discord.Permissions(view_channel=True, manage_roles=False)
        )
        no_manage_ch.set_permissions = AsyncMock()

        visible_cat = MagicMock(spec=discord.CategoryChannel)
        visible_cat.id = 225
        visible_cat.guild = guild
        visible_cat.permissions_for = MagicMock(
            return_value=discord.Permissions(view_channel=True, manage_roles=True)
        )
        visible_cat.overwrites_for = MagicMock(
            side_effect=lambda _t: discord.PermissionOverwrite(send_messages=False)
        )
        visible_cat.set_permissions = AsyncMock()

        hidden_cat = MagicMock(spec=discord.CategoryChannel)
        hidden_cat.id = 226
        hidden_cat.guild = guild
        hidden_cat.permissions_for = MagicMock(
            return_value=discord.Permissions(view_channel=False, manage_roles=True)
        )
        hidden_cat.set_permissions = AsyncMock()

        channels = {
            222: visible_ch,
            223: hidden_ch,
            224: no_manage_ch,
            225: visible_cat,
            226: hidden_cat,
        }
        self.bot.get_guild = MagicMock(return_value=guild)
        self.bot.get_channel = MagicMock(side_effect=lambda cid: channels.get(cid))

        async def _call(arguments: dict[str, Any], req_id: int) -> dict[str, Any]:
            resp = await self.client.post(
                "/mcp",
                headers=self._auth_headers(),
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {"name": "discord_set_channel_permissions", "arguments": arguments},
                },
            )
            return await resp.json()

        # 1. Self member + read_messages=True on already-visible channel succeeds and preserves unrelated bits
        ok_read = await _call(
            {
                "channel_id": "222",
                "target_type": "member",
                "target_id": "777",
                "clear": False,
                "permissions": {"read_messages": True},
            },
            401,
        )
        self.assertFalse(ok_read["result"]["isError"])
        visible_ch.set_permissions.assert_awaited_once()
        _, kw = visible_ch.set_permissions.call_args
        self.assertTrue(kw["overwrite"].view_channel)
        self.assertFalse(kw["overwrite"].send_messages)
        self.assertTrue(kw["overwrite"].embed_links)

        # 2. Self member + view_channel=True alias on already-visible category succeeds and preserves unrelated bits
        ok_cat = await _call(
            {
                "channel_id": "225",
                "target_type": "member",
                "target_id": "777",
                "permissions": {"view_channel": True},
            },
            402,
        )
        self.assertFalse(ok_cat["result"]["isError"])
        visible_cat.set_permissions.assert_awaited_once()
        _, cat_kw = visible_cat.set_permissions.call_args
        self.assertTrue(cat_kw["overwrite"].view_channel)
        self.assertFalse(cat_kw["overwrite"].send_messages)

        # 3. Rejections: invisible channel/category, missing manage_roles, clear=true, deny/none/other bits,
        # other equal-rank member, equal-rank role
        rejection_cases = [
            ({"channel_id": "223", "target_type": "member", "target_id": "777", "permissions": {"read_messages": True}}, 403),
            ({"channel_id": "226", "target_type": "member", "target_id": "777", "permissions": {"view_channel": True}}, 404),
            ({"channel_id": "224", "target_type": "member", "target_id": "777", "permissions": {"read_messages": True}}, 405),
            ({"channel_id": "222", "target_type": "member", "target_id": "777", "clear": True}, 406),
            ({"channel_id": "222", "target_type": "member", "target_id": "777", "permissions": {"read_messages": False}}, 407),
            ({"channel_id": "222", "target_type": "member", "target_id": "777", "permissions": {"view_channel": None}}, 408),
            ({"channel_id": "222", "target_type": "member", "target_id": "777", "permissions": {"read_messages": True, "send_messages": True}}, 409),
            ({"channel_id": "222", "target_type": "member", "target_id": "777", "permissions": {"send_messages": True}}, 410),
            ({"channel_id": "222", "target_type": "member", "target_id": "777", "permissions": {"read_messages": True, "view_channel": True}}, 411),
            ({"channel_id": "222", "target_type": "member", "target_id": "888", "permissions": {"read_messages": True}}, 412),
            ({"channel_id": "222", "target_type": "role", "target_id": "300", "permissions": {"read_messages": True}}, 413),
        ]
        visible_ch.set_permissions.reset_mock()
        for args, req_id in rejection_cases:
            res = await _call(args, req_id)
            self.assertTrue(res["result"]["isError"], f"Expected rejection for req_id={req_id} args={args}")
        visible_ch.set_permissions.assert_not_awaited()
        hidden_ch.set_permissions.assert_not_awaited()
        no_manage_ch.set_permissions.assert_not_awaited()
        hidden_cat.set_permissions.assert_not_awaited()

        # 4. Discord remains the authority if Discord itself returns 403 Forbidden
        visible_ch.set_permissions = AsyncMock(
            side_effect=discord.Forbidden(MagicMock(status=403), "Missing Permissions")
        )
        discord_403 = await _call(
            {
                "channel_id": "222",
                "target_type": "member",
                "target_id": "777",
                "permissions": {"read_messages": True},
            },
            414,
        )
        self.assertTrue(discord_403["result"]["isError"])


if __name__ == "__main__":
    unittest.main()
