from __future__ import annotations

import asyncio

from .runtime import run_standalone


def main() -> None:
    asyncio.run(run_standalone())


if __name__ == "__main__":
    main()
