from __future__ import annotations

import os
import sys


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] in {"--test", "test"}:
        os.environ["PI_TEST_MODE"] = "true"
        from pi.host.__main__ import main as host_main

        return host_main()
    from pi.host.__main__ import main as host_main

    return host_main()


if __name__ == "__main__":
    raise SystemExit(main())
