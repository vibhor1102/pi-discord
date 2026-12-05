from __future__ import annotations

import base64
from dataclasses import replace
from datetime import timedelta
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

from pi_bridge.config import PiBridgeConfig
from pi_bridge.discord_client import PiDiscordBot, build_pi_intents
from pi_bridge.mcp_server import PiMcpServer
from pi_bridge.runtime import create_standalone_app, is_cohost_env_enabled, maybe_attach_cohosted_bridge
from pi_bridge.storage import MuteRule, RateLimitRule, SqliteBridgeStore, utc_now
from pi_bridge.webhook import WebhookDeliveryClient, is_public_ip, validate_callback_url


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
        channel.guild = SimpleNamespace(id=111)

        # 1) Direct mention
        msg_mention = SimpleNamespace(
            id=1001,
            channel=channel,
            guild=channel.guild,
            author=SimpleNamespace(id=42, bot=False, __str__=lambda self: "alice#0001"),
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

        # 2) Reply to bot message WITH PING SUPPRESSED (mentions=[], reference.resolved=None -> fetch_message)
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
        channel.guild = SimpleNamespace(id=111)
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

        # Role outside PI_MANAGEABLE_ROLE_IDS must still be rejected
        role_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {
                    "name": "discord_manage_member_role",
                    "arguments": {
                        "guild_id": "111",
                        "user_id": "42",
                        "role_id": "999",
                        "action": "add",
                    },
                },
            },
        )
        role_data = await role_resp.json()
        self.assertTrue(role_data["result"]["isError"])
        self.assertIn("PI_MANAGEABLE_ROLE_IDS", role_data["result"]["content"][0]["text"])

        # Privileged role (e.g. manage_roles) must be rejected even if listed in PI_MANAGEABLE_ROLE_IDS
        priv_role = SimpleNamespace(
            id=555,
            managed=False,
            is_default=lambda: False,
            permissions=SimpleNamespace(
                administrator=False,
                manage_guild=False,
                manage_roles=True,
                manage_webhooks=False,
                ban_members=False,
                kick_members=False,
            ),
        )
        guild = SimpleNamespace(id=111, get_role=lambda rid: priv_role if rid == 555 else None)
        self.bot.get_guild = MagicMock(return_value=guild)
        priv_resp = await self.client.post(
            "/mcp",
            headers=self._auth_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 14,
                "method": "tools/call",
                "params": {
                    "name": "discord_manage_member_role",
                    "arguments": {
                        "guild_id": "111",
                        "user_id": "42",
                        "role_id": "555",
                        "action": "add",
                    },
                },
            },
        )
        priv_data = await priv_resp.json()
        self.assertTrue(priv_data["result"]["isError"])
        self.assertIn("elevated", priv_data["result"]["content"][0]["text"])

    async def test_cross_channel_reply_reference_blocked(self) -> None:
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 222
        channel.guild = SimpleNamespace(id=111)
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

    async def test_cohost_missing_token_fails_isolated(self) -> None:
        app = web.Application()
        with patch.dict(os.environ, {"PI_BRIDGE_COHOST": "true"}, clear=True):
            runtime = await maybe_attach_cohosted_bridge(app)
            self.assertIsNone(runtime)


if __name__ == "__main__":
    unittest.main()
