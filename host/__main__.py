from __future__ import annotations

import asyncio
import logging
import os
import signal

from aiohttp import web

from .app import HostManager
from .config import HostConfig

LOGGER = logging.getLogger(__name__)


async def run_host() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = HostConfig.from_env()
    manager = HostManager(config, base_env=os.environ)
    await manager.start()

    app = manager.create_web_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host=config.bind_host, port=config.port)
    await site.start()
    LOGGER.info("discord-bots host listening on %s:%d", config.bind_host, config.port)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        await stop_event.wait()
    finally:
        LOGGER.info("Shutting down discord-bots host...")
        await manager.close()
        await runner.cleanup()


def main() -> None:
    try:
        asyncio.run(run_host())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
