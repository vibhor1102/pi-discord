"""Compatibility entrypoint preserving `python -m host` for Render dashboards."""

from pi.host.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())
