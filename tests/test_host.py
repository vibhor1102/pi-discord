from __future__ import annotations

import asyncio
from dataclasses import replace
import os
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from host.app import HostManager
from host.config import (
    BotSpec,
    HostConfig,
    build_macrion_env,
    build_pak_env,
    build_pi_env,
    build_pi_tunnel_env,
)
from host.supervisor import BotProcessSupervisor

REPO_ROOT = Path(__file__).resolve().parents[1]
PI_BOT_ROOT = REPO_ROOT / "bots" / "pi"
if str(PI_BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(PI_BOT_ROOT))

from pi_bridge.config import PiBridgeConfig  # noqa: E402
from pi_bridge.mcp_server import PiMcpServer  # noqa: E402
from pi_bridge.storage import SqliteBridgeStore, SubscriptionRecord, canonical_json  # noqa: E402
from pi_bridge.webhook import WebhookDeliveryClient  # noqa: E402


class HostConfigAndIsolationTests(unittest.TestCase):
    def test_safe_defaults_keep_pi_disabled(self) -> None:
        cfg = HostConfig.from_env({}, load_env_file=False)
        pak = cfg.get_bot("pak")
        mac = cfg.get_bot("macrion-jr")
        pi = cfg.get_bot("pi")
        self.assertIsNotNone(pak)
        self.assertIsNotNone(mac)
        self.assertIsNotNone(pi)
        assert pak is not None and mac is not None and pi is not None
        self.assertTrue(pak.enabled)
        self.assertFalse(mac.enabled)
        self.assertFalse(pi.enabled)

    def test_pi_auto_enables_with_two_pi_credentials(self) -> None:
        # Unset ENABLE_PI + both required secrets -> enabled (no PI_DATABASE_URL needed)
        two_secrets = {
            "PI_DISCORD_TOKEN": "tok",
            "PI_MCP_AUTH_TOKEN": "auth",
        }
        self.assertTrue(HostConfig.from_env(two_secrets, load_env_file=False).get_bot("pi").enabled)  # type: ignore[union-attr]

        # Incomplete creds (missing either or blank) -> disabled
        for incomplete in (
            {"PI_DISCORD_TOKEN": "tok"},
            {"PI_MCP_AUTH_TOKEN": "auth"},
            {"PI_DISCORD_TOKEN": "tok", "PI_MCP_AUTH_TOKEN": "   "},
        ):
            self.assertFalse(HostConfig.from_env(incomplete, load_env_file=False).get_bot("pi").enabled)  # type: ignore[union-attr]

        # Explicit ENABLE_PI=false overrides even when both secrets are present
        override_env = {**two_secrets, "ENABLE_PI": "false"}
        self.assertFalse(HostConfig.from_env(override_env, load_env_file=False).get_bot("pi").enabled)  # type: ignore[union-attr]

        # Explicit ENABLE_PI=true with incomplete creds fails closed
        unsafe_env = {"ENABLE_PI": "true", "PI_DISCORD_TOKEN": "tok"}
        self.assertFalse(HostConfig.from_env(unsafe_env, load_env_file=False).get_bot("pi").enabled)  # type: ignore[union-attr]

        # Explicit ENABLE_PI=true with both secrets -> enabled
        explicit_ok = {**two_secrets, "ENABLE_PI": "true"}
        self.assertTrue(HostConfig.from_env(explicit_ok, load_env_file=False).get_bot("pi").enabled)  # type: ignore[union-attr]

    def test_macrion_auto_enables_with_scoped_or_legacy_keys_and_fails_closed(self) -> None:
        # Missing or incomplete keys (and PAK's DISCORD_TOKEN must never count) -> disabled
        for incomplete in (
            {},
            {"DISCORD_TOKEN": "pak-only", "DISCORD_GUILD_ID": "111", "DISCORD_LOG_CHANNEL_ID": "222"},
            {"MACRION_DISCORD_BOT_TOKEN": "tok", "MACRION_DISCORD_GUILD_ID": "111"},
            {"DISCORD_BOT_TOKEN": "tok", "DISCORD_GUILD_ID": "111", "DISCORD_LOG_CHANNEL_ID": "   "},
        ):
            self.assertFalse(HostConfig.from_env(incomplete, load_env_file=False).get_bot("macrion-jr").enabled)  # type: ignore[union-attr]

        # Scoped MACRION_* keys -> enabled
        scoped = {
            "MACRION_DISCORD_BOT_TOKEN": "mac-tok",
            "MACRION_DISCORD_GUILD_ID": "111",
            "MACRION_DISCORD_LOG_CHANNEL_ID": "222",
        }
        self.assertTrue(HostConfig.from_env(scoped, load_env_file=False).get_bot("macrion-jr").enabled)  # type: ignore[union-attr]

        # Legacy unprefixed keys -> enabled, and build_macrion_env maps them without PAK DISCORD_TOKEN
        legacy = {
            "DISCORD_TOKEN": "pak-tok",
            "DISCORD_BOT_TOKEN": "legacy-mac-tok",
            "DISCORD_GUILD_ID": "333",
            "DISCORD_LOG_CHANNEL_ID": "444",
        }
        self.assertTrue(HostConfig.from_env(legacy, load_env_file=False).get_bot("macrion-jr").enabled)  # type: ignore[union-attr]
        legacy_built = build_macrion_env(legacy, 18002)
        self.assertEqual(legacy_built["DISCORD_BOT_TOKEN"], "legacy-mac-tok")
        self.assertEqual(legacy_built["DISCORD_GUILD_ID"], "333")
        self.assertEqual(legacy_built["DISCORD_LOG_CHANNEL_ID"], "444")
        self.assertNotIn("DISCORD_TOKEN", legacy_built)

        # Prefixed MACRION_* takes precedence over legacy unprefixed keys
        mixed = {**legacy, "MACRION_DISCORD_BOT_TOKEN": "prefixed-mac-tok"}
        self.assertEqual(build_macrion_env(mixed, 18002)["DISCORD_BOT_TOKEN"], "prefixed-mac-tok")

        # Explicit ENABLE_MACRION_JR=false -> emergency opt-out even when all 3 keys are present
        self.assertFalse(
            HostConfig.from_env({**scoped, "ENABLE_MACRION_JR": "false"}, load_env_file=False).get_bot("macrion-jr").enabled  # type: ignore[union-attr]
        )

        # Explicit ENABLE_MACRION_JR=true with incomplete config -> fails closed
        self.assertFalse(
            HostConfig.from_env(
                {"ENABLE_MACRION_JR": "true", "DISCORD_BOT_TOKEN": "tok"},
                load_env_file=False,
            ).get_bot("macrion-jr").enabled  # type: ignore[union-attr]
        )

    def test_env_scopes_never_leak_across_bots(self) -> None:
        shared_env = {
            "PATH": "/usr/bin",
            "PAK_DISCORD_TOKEN": "pak-secret",
            "PAK_DATABASE_URL": "postgres://pak",
            "PAK_COC_TOKENS": "coc-tok",
            "MACRION_DISCORD_BOT_TOKEN": "mac-secret",
            "MACRION_DISCORD_GUILD_ID": "111",
            "MACRION_DISCORD_LOG_CHANNEL_ID": "222",
            "PI_DISCORD_TOKEN": "pi-secret",
            "PI_MCP_AUTH_TOKEN": "pi-mcp-secret",
            "PI_DATABASE_URL": "postgres://pi",
            "PI_BRIDGE_COHOST": "true",
        }

        pak_env = build_pak_env(shared_env, 18001)
        self.assertEqual(pak_env["DISCORD_TOKEN"], "pak-secret")
        self.assertEqual(pak_env["DATABASE_URL"], "postgres://pak")
        self.assertEqual(pak_env["COC_TOKENS"], "coc-tok")
        self.assertEqual(pak_env["PORT"], "18001")
        self.assertNotIn("MACRION_DISCORD_BOT_TOKEN", pak_env)
        self.assertNotIn("PI_DISCORD_TOKEN", pak_env)
        self.assertNotIn("PI_MCP_AUTH_TOKEN", pak_env)

        mac_env = build_macrion_env(shared_env, 18002)
        self.assertEqual(mac_env["DISCORD_BOT_TOKEN"], "mac-secret")
        self.assertEqual(mac_env["DISCORD_GUILD_ID"], "111")
        self.assertEqual(mac_env["DISCORD_LOG_CHANNEL_ID"], "222")
        self.assertEqual(mac_env["PORT"], "18002")
        self.assertNotIn("DISCORD_TOKEN", mac_env)
        self.assertNotIn("DATABASE_URL", mac_env)
        self.assertNotIn("PI_DISCORD_TOKEN", mac_env)

        pi_env = build_pi_env(shared_env, 18003)
        self.assertEqual(pi_env["PI_DISCORD_TOKEN"], "pi-secret")
        self.assertEqual(pi_env["PI_MCP_AUTH_TOKEN"], "pi-mcp-secret")
        self.assertEqual(pi_env["PI_BRIDGE_HOST"], "127.0.0.1")
        self.assertEqual(pi_env["PI_BRIDGE_PORT"], "18003")
        self.assertEqual(pi_env["PI_BRIDGE_COHOST"], "false")
        self.assertNotIn("PI_HOSTED_VOLATILE_STORAGE", pi_env)
        self.assertNotIn("DISCORD_TOKEN", pi_env)
        self.assertNotIn("DATABASE_URL", pi_env)
        self.assertNotIn("MACRION_DISCORD_BOT_TOKEN", pi_env)

        pi_volatile_env = build_pi_env(
            {"PI_DISCORD_TOKEN": "pi-secret", "PI_MCP_AUTH_TOKEN": "pi-mcp-secret"},
            18003,
        )
        self.assertEqual(pi_volatile_env["PI_HOSTED_VOLATILE_STORAGE"], "1")

    def test_build_pi_env_render_only_pak_dsn_fallback(self) -> None:
        base = {
            "PI_DISCORD_TOKEN": "pi-secret",
            "PI_MCP_AUTH_TOKEN": "pi-mcp-secret",
            "PAK_DATABASE_URL": "postgresql://pak-user:pass@host:5432/db",
            "DATABASE_URL": "postgresql://legacy-user:pass@host:5432/db",
        }

        # Laptop / non-Render: never share PAK DB
        local_env = build_pi_env(base, 18003)
        self.assertNotIn("PI_DATABASE_URL", local_env)
        self.assertEqual(local_env["PI_HOSTED_VOLATILE_STORAGE"], "1")

        # Render PR preview: never attach prod PAK DB
        pr_env = build_pi_env({**base, "RENDER": "true", "IS_PULL_REQUEST": "true"}, 18003)
        self.assertNotIn("PI_DATABASE_URL", pr_env)
        self.assertEqual(pr_env["PI_HOSTED_VOLATILE_STORAGE"], "1")

        # Render live: inherits PAK_DATABASE_URL (or DATABASE_URL fallback)
        render_env = build_pi_env({**base, "RENDER": "true"}, 18003)
        self.assertEqual(render_env["PI_DATABASE_URL"], "postgresql://pak-user:pass@host:5432/db")
        self.assertNotIn("PI_HOSTED_VOLATILE_STORAGE", render_env)

        legacy_render_env = build_pi_env(
            {
                "PI_DISCORD_TOKEN": "pi-secret",
                "PI_MCP_AUTH_TOKEN": "pi-mcp-secret",
                "DATABASE_URL": "postgresql://legacy-user:pass@host:5432/db",
                "RENDER": "true",
            },
            18003,
        )
        self.assertEqual(legacy_render_env["PI_DATABASE_URL"], "postgresql://legacy-user:pass@host:5432/db")

        # Explicit PI_DATABASE_URL always takes precedence
        explicit_env = build_pi_env(
            {**base, "RENDER": "true", "PI_DATABASE_URL": "postgresql://explicit-pi/db"},
            18003,
        )
        self.assertEqual(explicit_env["PI_DATABASE_URL"], "postgresql://explicit-pi/db")

    def test_pi_tunnel_config_and_env_isolation(self) -> None:
        base = {
            "PI_DISCORD_TOKEN": "pi-tok",
            "PI_MCP_AUTH_TOKEN": "pi-auth",
            "PI_TUNNEL_ID": "tunnel_123",
            "PI_TUNNEL_API_KEY": "sk-tunnel",
            "PAK_DISCORD_TOKEN": "pak-tok",
            "PAK_DATABASE_URL": "postgresql://pak/db",
            "MACRION_DISCORD_BOT_TOKEN": "mac-tok",
        }

        # Non-Render and Render PR preview never enable production tunnel
        self.assertFalse(HostConfig.from_env(base, load_env_file=False).get_bot("pi-tunnel").enabled)  # type: ignore[union-attr]
        self.assertFalse(
            HostConfig.from_env({**base, "RENDER": "true", "IS_PULL_REQUEST": "true"}, load_env_file=False).get_bot("pi-tunnel").enabled  # type: ignore[union-attr]
        )
        # Missing tunnel creds or ENABLE_PI=false -> disabled
        self.assertFalse(
            HostConfig.from_env({"RENDER": "true", "PI_DISCORD_TOKEN": "t", "PI_MCP_AUTH_TOKEN": "a"}, load_env_file=False).get_bot("pi-tunnel").enabled  # type: ignore[union-attr]
        )
        self.assertFalse(
            HostConfig.from_env({**base, "RENDER": "true", "ENABLE_PI": "false"}, load_env_file=False).get_bot("pi-tunnel").enabled  # type: ignore[union-attr]
        )

        # Render live with all creds -> enabled, targets loopback /mcp, isolated env
        cfg = HostConfig.from_env({**base, "RENDER": "true"}, load_env_file=False)
        tunnel_spec = cfg.get_bot("pi-tunnel")
        self.assertIsNotNone(tunnel_spec)
        assert tunnel_spec is not None
        self.assertTrue(tunnel_spec.enabled)
        self.assertEqual(tunnel_spec.ready_url, "http://127.0.0.1:18003/health")
        assert tunnel_spec.command is not None
        self.assertIn("url=http://127.0.0.1:18003/mcp,channel=main", tunnel_spec.command)
        self.assertNotIn("sk-tunnel", " ".join(tunnel_spec.command))
        self.assertNotIn("pi-auth", " ".join(tunnel_spec.command))

        t_env = build_pi_tunnel_env(base, 18003)
        self.assertEqual(t_env["CONTROL_PLANE_TUNNEL_ID"], "tunnel_123")
        self.assertEqual(t_env["CONTROL_PLANE_API_KEY"], "sk-tunnel")
        self.assertEqual(t_env["PI_MCP_AUTH_HEADER"], "Bearer pi-auth")
        self.assertEqual(t_env["MCP_EXTRA_HEADERS"], "Authorization: env:PI_MCP_AUTH_HEADER")
        self.assertEqual(t_env["MCP_OAUTH_DISCOVERY"], "disabled")
        self.assertEqual(t_env["HEALTH_LISTEN_ADDR"], "127.0.0.1:0")
        for forbidden in (
            "PI_DISCORD_TOKEN",
            "PAK_DISCORD_TOKEN",
            "PAK_DATABASE_URL",
            "MACRION_DISCORD_BOT_TOKEN",
            "DISCORD_TOKEN",
            "DATABASE_URL",
        ):
            self.assertNotIn(forbidden, t_env)


class HostSupervisorIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_crashing_pi_hits_bounded_restarts_without_affecting_pak(self) -> None:
        pak_spec = BotSpec(
            name="pak",
            module="bot",
            working_dir=REPO_ROOT / "bots" / "pak",
            internal_port=18101,
            enabled=True,
            env_builder=build_pak_env,
        )
        pi_spec = BotSpec(
            name="pi",
            module="pi_bridge",
            working_dir=REPO_ROOT / "bots" / "pi",
            internal_port=18103,
            enabled=True,
            env_builder=build_pi_env,
        )
        host_cfg = HostConfig(
            max_restarts=2,
            restart_window_seconds=60.0,
            initial_backoff_seconds=0.05,
            max_backoff_seconds=0.1,
            shutdown_timeout_seconds=2.0,
            bots=(pak_spec, pi_spec),
        )
        pak_sup = BotProcessSupervisor(
            pak_spec,
            host_cfg,
            base_env={},
            command_override=(sys.executable, "-c", "import time; time.sleep(30)"),
        )
        pi_sup = BotProcessSupervisor(
            pi_spec,
            host_cfg,
            base_env={},
            command_override=(sys.executable, "-c", "import sys; sys.exit(1)"),
        )

        manager = HostManager(
            host_cfg,
            base_env={},
            supervisors={"pak": pak_sup, "pi": pi_sup},
        )
        await manager.start()
        try:
            for _ in range(40):
                if pi_sup.state == "failed":
                    break
                await asyncio.sleep(0.05)

            self.assertEqual(pi_sup.state, "failed")
            self.assertEqual(pi_sup.total_restarts, 2)
            self.assertEqual(pi_sup.last_exit_code, 1)

            self.assertEqual(pak_sup.state, "running")
            self.assertEqual(pak_sup.total_restarts, 0)
            self.assertIsNotNone(pak_sup.pid)
        finally:
            await manager.close()

    async def test_pi_tunnel_waits_for_pi_health_and_isolates_failures(self) -> None:
        ready_flag = {"ok": False}

        async def pi_health(_req: web.Request) -> web.Response:
            return web.json_response({"status": "ok"}, status=200 if ready_flag["ok"] else 503)

        health_app = web.Application()
        health_app.router.add_get("/health", pi_health)
        runner = web.AppRunner(health_app)
        await runner.setup()
        site = web.TCPSite(runner, host="127.0.0.1", port=0)
        await site.start()
        assert site._server is not None
        pi_port = int(site._server.sockets[0].getsockname()[1])

        tunnel_spec = BotSpec(
            name="pi-tunnel",
            module="tunnel-client",
            working_dir=REPO_ROOT,
            internal_port=pi_port,
            enabled=True,
            env_builder=build_pi_tunnel_env,
            ready_url=f"http://127.0.0.1:{pi_port}/health",
        )
        host_cfg = HostConfig(
            max_restarts=1,
            restart_window_seconds=60.0,
            initial_backoff_seconds=0.05,
            max_backoff_seconds=0.1,
            shutdown_timeout_seconds=2.0,
            bots=(tunnel_spec,),
        )
        sup = BotProcessSupervisor(
            tunnel_spec,
            host_cfg,
            base_env={},
            command_override=(sys.executable, "-c", "import sys; sys.exit(1)"),
        )
        sup.start()
        try:
            await asyncio.sleep(0.35)
            # Still waiting for 200 -> has not spawned/failed yet
            self.assertEqual(sup.state, "starting")
            self.assertEqual(sup.total_restarts, 0)

            ready_flag["ok"] = True
            for _ in range(40):
                if sup.state == "failed":
                    break
                await asyncio.sleep(0.05)
            self.assertEqual(sup.state, "failed")
            self.assertEqual(sup.total_restarts, 1)
        finally:
            await sup.stop()
            await runner.cleanup()


class HostRoutingSmokeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self._runners: list[web.AppRunner] = []

        # 1. Mock PAK upstream
        pak_app = web.Application()
        pak_app.router.add_get("/", lambda _req: web.Response(text="PAK-Originals bot is awake."))
        pak_app.router.add_get(
            "/health",
            lambda _req: web.json_response(
                {
                    "status": "ok",
                    "discord_ready": True,
                    "database_connected": True,
                    "coc_configured": True,
                    "latency_ms": 42,
                }
            ),
        )
        pak_port = await self._start_upstream(pak_app)

        # 2. Mock Macrion Jr upstream
        mac_app = web.Application()
        mac_app.router.add_get("/healthz", lambda _req: web.json_response({"status": "ready"}))
        mac_port = await self._start_upstream(mac_app)

        # 3. Real PiMcpServer upstream (offline store, no Discord start)
        pi_cfg = PiBridgeConfig(
            discord_token="test-token",
            mcp_auth_token="super-secret-bearer",
            state_path=Path(self._tmpdir.name) / "pi.sqlite3",
        )
        self.pi_store = SqliteBridgeStore(pi_cfg.state_path)
        await self.pi_store.connect()
        self.pi_webhook = WebhookDeliveryClient()
        pi_mcp = PiMcpServer(
            pi_cfg,
            self.pi_store,
            self.pi_webhook,
            discord_ready_fn=lambda: True,
        )
        pi_app = web.Application()
        pi_mcp.register_routes(pi_app, prefix="")
        pi_port = await self._start_upstream(pi_app)

        bots = (
            BotSpec("pak", "bot", REPO_ROOT / "bots" / "pak", pak_port, True, build_pak_env),
            BotSpec("macrion-jr", "macrion_jr", REPO_ROOT / "bots" / "macrion-jr", mac_port, True, build_macrion_env),
            BotSpec("pi", "pi_bridge", REPO_ROOT / "bots" / "pi", pi_port, True, build_pi_env),
        )
        host_cfg = HostConfig(bots=bots)
        # Inert supervisors (no subprocesses spawned; upstreams are in-process)
        supervisors = {spec.name: BotProcessSupervisor(spec, host_cfg, base_env={}) for spec in bots}
        self.manager = HostManager(host_cfg, base_env={}, supervisors=supervisors)
        import aiohttp

        self.manager.client_session = aiohttp.ClientSession()
        self.client = TestClient(TestServer(self.manager.create_web_app()))
        await self.client.start_server()

    async def _start_upstream(self, app: web.Application) -> int:
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, host="127.0.0.1", port=0)
        await site.start()
        self._runners.append(runner)
        assert site._server is not None
        return int(site._server.sockets[0].getsockname()[1])

    async def asyncTearDown(self) -> None:
        await self.client.close()
        if self.manager.client_session is not None:
            await self.manager.client_session.close()
        for runner in self._runners:
            await runner.cleanup()
        await self.pi_webhook.close()
        await self.pi_store.close()
        self._tmpdir.cleanup()

    async def test_routes_preserve_pak_macrion_and_pi_auth_boundary(self) -> None:
        # PAK root and /health
        resp = await self.client.get("/")
        self.assertEqual(resp.status, 200)
        self.assertEqual(await resp.text(), "PAK-Originals bot is awake.")

        health = await self.client.get("/health")
        self.assertEqual(health.status, 200)
        hdata = await health.json()
        self.assertEqual(hdata["status"], "ok")
        self.assertTrue(hdata["discord_ready"])
        self.assertEqual(hdata["latency_ms"], 42)
        self.assertIn("pak", hdata["bots"])
        self.assertIn("macrion-jr", hdata["bots"])
        self.assertIn("pi", hdata["bots"])

        # Macrion Jr /healthz and /macrion/healthz
        for path in ("/healthz", "/macrion/healthz"):
            mresp = await self.client.get(path)
            self.assertEqual(mresp.status, 200)
            self.assertEqual(await mresp.json(), {"status": "ready"})

        # Pi /pi-mcp/mcp rejects unauthenticated calls with 401 + Bearer challenge
        unauth = await self.client.post(
            "/pi-mcp/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        self.assertEqual(unauth.status, 401)
        self.assertIn("Bearer", unauth.headers.get("WWW-Authenticate", ""))

        # Pi /pi-mcp/mcp accepts authenticated initialize
        auth = await self.client.post(
            "/pi-mcp/mcp",
            headers={"Authorization": "Bearer super-secret-bearer"},
            json={"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}},
        )
        self.assertEqual(auth.status, 200)
        adata = await auth.json()
        self.assertEqual(adata["id"], 2)
        self.assertIn("result", adata)

        # Pi /pi-mcp/health
        phealth = await self.client.get("/pi-mcp/health")
        self.assertEqual(phealth.status, 200)

        # When production pi-tunnel is enabled, raw public /pi-mcp/* routes return 404 while / and /health stay 200
        tunnel_spec = BotSpec("pi-tunnel", "tunnel-client", REPO_ROOT, 18003, True, build_pi_tunnel_env)
        self.manager.supervisors["pi-tunnel"] = BotProcessSupervisor(tunnel_spec, self.manager.config, base_env={})
        self.assertEqual((await self.client.get("/pi-mcp/health")).status, 404)
        self.assertEqual((await self.client.post("/pi-mcp/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})).status, 404)
        self.assertEqual((await self.client.get("/health")).status, 200)

    async def test_pi_two_secret_offline_startup_and_ephemeral_sqlite_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "ephemeral_pi.sqlite3"
            env = {
                "PI_DISCORD_TOKEN": "two-secret-discord-token",
                "PI_MCP_AUTH_TOKEN": "two-secret-mcp-auth",
                "PI_STATE_PATH": str(state_file),
            }
            host_cfg = HostConfig.from_env(env, load_env_file=False)
            self.assertTrue(host_cfg.get_bot("pi").enabled)  # type: ignore[union-attr]

            with patch.dict(os.environ, env, clear=True):
                pi_cfg = PiBridgeConfig.from_env(load_dotenv=False)
            self.assertIsNone(pi_cfg.database_url)
            self.assertEqual(pi_cfg.state_path, state_file)

            store = SqliteBridgeStore(pi_cfg.state_path)
            await store.connect()
            self.assertTrue(state_file.is_file())
            await store.upsert_subscription(
                SubscriptionRecord(
                    id="sub_ephemeral",
                    principal="pi-owner",
                    event_name="discord.message.received",
                    arguments={},
                    arguments_json=canonical_json({}),
                    callback_url="https://example.com/hook",
                    signing_secret="whsec_MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
                    previous_secret=None,
                    previous_secret_expires_at=None,
                    expires_at=None,
                )
            )
            self.assertEqual(len(await store.list_active_subscriptions("discord.message.received")), 1)
            await store.close()

            # Simulate ephemeral filesystem loss on Render restart/redeploy
            state_file.unlink()
            reopened = SqliteBridgeStore(pi_cfg.state_path)
            await reopened.connect()
            self.assertEqual(await reopened.list_active_subscriptions("discord.message.received"), [])
            await reopened.close()


if __name__ == "__main__":
    unittest.main()
