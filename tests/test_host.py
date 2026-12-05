from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from host.app import HostManager
from host.config import (
    BotSpec,
    HostConfig,
    build_macrion_env,
    build_pak_env,
    build_pi_env,
)
from host.supervisor import BotProcessSupervisor

REPO_ROOT = Path(__file__).resolve().parents[1]
PI_BOT_ROOT = REPO_ROOT / "bots" / "pi"
if str(PI_BOT_ROOT) not in sys.path:
    sys.path.insert(0, str(PI_BOT_ROOT))

from pi_bridge.config import PiBridgeConfig  # noqa: E402
from pi_bridge.mcp_server import PiMcpServer  # noqa: E402
from pi_bridge.storage import SqliteBridgeStore  # noqa: E402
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
        self.assertNotIn("DISCORD_TOKEN", pi_env)
        self.assertNotIn("DATABASE_URL", pi_env)
        self.assertNotIn("MACRION_DISCORD_BOT_TOKEN", pi_env)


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


if __name__ == "__main__":
    unittest.main()
