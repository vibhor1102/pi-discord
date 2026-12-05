from __future__ import annotations

import asyncio
import logging
import os

from aiohttp import web

from .config import PiBridgeConfig
from .discord_client import PiDiscordBot
from .mcp_server import PiMcpServer
from .storage import BridgeStore, PostgresBridgeStore, SqliteBridgeStore
from .webhook import WebhookDeliveryClient

LOGGER = logging.getLogger(__name__)


def build_store(config: PiBridgeConfig) -> BridgeStore:
    if config.database_url:
        return PostgresBridgeStore(config.database_url)
    return SqliteBridgeStore(config.state_path)


class BridgeRuntime:
    """Lifecycle manager for the isolated Pi Discord MCP bridge."""

    def __init__(self, config: PiBridgeConfig, *, store: BridgeStore | None = None) -> None:
        self.config = config
        self.store: BridgeStore = store or build_store(config)
        self.webhook_client = WebhookDeliveryClient(
            allow_insecure_local=config.allow_insecure_local_callbacks,
        )
        self.bot: PiDiscordBot | None = None
        self.mcp_server = PiMcpServer(
            config,
            self.store,
            self.webhook_client,
            discord_ready_fn=lambda: bool(self.bot is not None and self.bot.is_ready()),
        )
        self.bot = PiDiscordBot(config, self.mcp_server)
        self._bot_task: asyncio.Task[None] | None = None

    async def start_store(self) -> None:
        await self.store.connect()

    def start_discord_background(self) -> asyncio.Task[None]:
        if self._bot_task is not None and not self._bot_task.done():
            return self._bot_task

        async def _run_bot() -> None:
            assert self.bot is not None
            try:
                await self.bot.start(self.config.discord_token)
            except asyncio.CancelledError:
                raise
            except Exception:
                # Independent failure lifecycle: never crash PAK when cohosted.
                LOGGER.exception("Pi bridge Discord client exited with an error.")

        self._bot_task = asyncio.create_task(_run_bot(), name="pi-bridge-discord")
        return self._bot_task

    async def close(self) -> None:
        if self._bot_task is not None and not self._bot_task.done():
            self._bot_task.cancel()
            await asyncio.gather(self._bot_task, return_exceptions=True)
        if self.bot is not None and not self.bot.is_closed():
            await self.bot.close()
        await self.webhook_client.close()
        await self.store.close()


def create_standalone_app(runtime: BridgeRuntime) -> web.Application:
    app = web.Application()
    runtime.mcp_server.register_routes(app, prefix="")
    return app


async def run_standalone() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = PiBridgeConfig.from_env()
    runtime = BridgeRuntime(config)
    await runtime.start_store()

    app = create_standalone_app(runtime)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host=config.host, port=config.port)
    await site.start()
    LOGGER.info("Pi MCP bridge listening on http://%s:%d/mcp", config.host, config.port)

    bot_task = runtime.start_discord_background()
    try:
        await bot_task
    finally:
        await runtime.close()
        await runner.cleanup()


def is_cohost_env_enabled() -> bool:
    raw = os.getenv("PI_BRIDGE_COHOST", "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


async def maybe_attach_cohosted_bridge(app: web.Application) -> BridgeRuntime | None:
    """Opt-in Render single-PORT cohosting. Disabled by default; isolated failure lifecycle."""
    if not is_cohost_env_enabled():
        return None
    try:
        config = PiBridgeConfig.from_env(load_dotenv=False)
        runtime = BridgeRuntime(config)
        await runtime.start_store()
        runtime.mcp_server.register_routes(app, prefix=config.cohost_prefix)
        runtime.start_discord_background()
        LOGGER.info("Pi MCP bridge cohosted at prefix %s", config.cohost_prefix)
        return runtime
    except Exception:
        LOGGER.exception("Failed to start opt-in Pi MCP bridge; continuing PAK-Originals without it.")
        return None
