from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Mapping
import urllib.error
import urllib.request

from .config import HostConfig, REPO_ROOT, SAFE_BASE_ENV_KEYS


BOT_FLAG_MAP: dict[str, str] = {
    "pak": "ENABLE_PAK",
    "macrion-jr": "ENABLE_MACRION_JR",
    "pi": "ENABLE_PI",
}


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="./dev",
        description="Run enabled Pi features locally on loopback (and the Pi Test tunnel when Pi is enabled).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  ./dev                   Use .env / shell defaults\n"
            "  ./dev --only pi         Run only Pi + Pi Test tunnel\n"
            "  ./dev --only pi,pak     Run Pi (+ tunnel) and PAK\n"
            "  ./dev --no-pi           Run default bots without Pi or tunnel\n"
            "  ./dev --pi --no-pak     Force Pi on and PAK off for this run\n"
        ),
    )
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="BOT[,BOT...]",
        help="Run only the named bot(s): pak, macrion-jr, pi (repeatable or comma-separated).",
    )
    for bot_name in BOT_FLAG_MAP:
        parser.add_argument(
            f"--{bot_name}",
            dest=f"flag_{bot_name}",
            action="append_const",
            const=True,
            default=[],
            help=f"Enable {bot_name} for this run (subject to credential prerequisites).",
        )
        parser.add_argument(
            f"--no-{bot_name}",
            dest=f"flag_{bot_name}",
            action="append_const",
            const=False,
            help=f"Disable {bot_name} for this run.",
        )
    parser.add_argument(
        "--replace",
        action="store_true",
        default=False,
        help="Cleanly stop any previous ./dev instance on the same port before starting.",
    )
    parser.add_argument(
        "--timeout-minutes",
        type=float,
        default=None,
        metavar="MINUTES",
        help="Automatically shut down cleanly after MINUTES (e.g. 30).",
    )
    return parser


def parse_dev_args(argv: list[str] | None = None) -> tuple[dict[str, str], bool, float | None]:
    parser = build_arg_parser()
    ns = parser.parse_args(argv)

    if ns.timeout_minutes is not None and ns.timeout_minutes <= 0:
        parser.error("--timeout-minutes must be greater than 0.")

    explicit_flags: dict[str, bool] = {}
    for bot_name in BOT_FLAG_MAP:
        values: list[bool] = getattr(ns, f"flag_{bot_name}")
        if True in values and False in values:
            parser.error(f"Conflicting flags: cannot pass both --{bot_name} and --no-{bot_name}.")
        if values:
            explicit_flags[bot_name] = values[-1]

    if ns.only and explicit_flags:
        parser.error("Cannot combine --only with per-bot --<bot>/--no-<bot> flags.")

    overrides: dict[str, str] = {}
    if ns.only:
        selected: set[str] = set()
        for raw_item in ns.only:
            for part in raw_item.split(","):
                name = part.strip().lower()
                if not name:
                    continue
                if name not in BOT_FLAG_MAP:
                    parser.error(
                        f"Unknown bot {name!r} in --only. Valid choices: {', '.join(BOT_FLAG_MAP)}."
                    )
                selected.add(name)
        if not selected:
            parser.error("--only requires at least one bot name.")
        for bot_name, env_key in BOT_FLAG_MAP.items():
            overrides[env_key] = "true" if bot_name in selected else "false"
    else:
        for bot_name, enabled in explicit_flags.items():
            overrides[BOT_FLAG_MAP[bot_name]] = "true" if enabled else "false"

    return overrides, bool(ns.replace), ns.timeout_minutes


def parse_cli_overrides(argv: list[str] | None = None) -> dict[str, str]:
    overrides, _, _ = parse_dev_args(argv)
    return overrides


def load_env_mapping(
    dotenv_path: Path = REPO_ROOT / ".env",
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    merged = dict(os.environ if base_env is None else base_env)
    if dotenv_path.is_file():
        for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip("'\"")
            if key and key not in merged:
                merged[key] = value
    return merged


def is_port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(0.5)
    try:
        return sock.connect_ex((host, port)) == 0
    finally:
        sock.close()


def select_tunnel_profile(
    tunnel_client_bin: str,
    *,
    preferred: str = "pi-test",
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str:
    res = runner(
        [tunnel_client_bin, "profiles", "list"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(
            "Failed to list tunnel-client profiles. Run `tunnel-client profiles list` to verify your setup."
        )
    names: list[str] = []
    for line in res.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        names.append(stripped.split()[0])
    if preferred in names:
        return preferred
    if len(names) == 1:
        return names[0]
    if not names:
        raise RuntimeError(
            f"No tunnel-client profiles found. Create `{preferred}` with "
            "`tunnel-client init --sample sample_mcp_remote_no_auth --profile pi-test "
            "--tunnel-id <TUNNEL_ID> --mcp-server-url http://127.0.0.1:3000/pi-mcp/mcp`."
        )
    raise RuntimeError(
        f"Multiple tunnel-client profiles found ({', '.join(names)}), none named `{preferred}`. "
        f"Create or rename your Pi Test profile to `{preferred}`."
    )


def build_tunnel_client_env(env: Mapping[str, str]) -> dict[str, str]:
    scoped: dict[str, str] = {}
    for key in SAFE_BASE_ENV_KEYS:
        val = env.get(key)
        if val is not None:
            scoped[key] = val

    api_key = env.get("CONTROL_PLANE_API_KEY", "").strip()
    openai_key = env.get("OPENAI_API_KEY", "").strip()
    if api_key:
        scoped["CONTROL_PLANE_API_KEY"] = api_key
    elif openai_key:
        scoped["OPENAI_API_KEY"] = openai_key

    pi_auth = env.get("PI_MCP_AUTH_TOKEN", "").strip()
    scoped["PI_MCP_AUTH_HEADER"] = f"Bearer {pi_auth}"
    scoped["MCP_EXTRA_HEADERS"] = "Authorization: env:PI_MCP_AUTH_HEADER"
    scoped["MCP_OAUTH_DISCOVERY"] = "disabled"
    scoped["HEALTH_LISTEN_ADDR"] = "127.0.0.1:0"
    return scoped


def wait_for_http_ready(
    url: str,
    host_proc: Any,
    *,
    timeout_seconds: float = 15.0,
    poll_interval: float = 0.2,
    probe: Callable[[str], int] | None = None,
) -> None:
    def _default_probe(target: str) -> int:
        req = urllib.request.Request(target, method="GET")
        with urllib.request.urlopen(req, timeout=1.0) as resp:
            return int(resp.status)

    check = probe or _default_probe
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        rc = host_proc.poll()
        if rc is not None:
            raise RuntimeError(f"Host process exited prematurely (code={rc}) before {url} became ready.")
        try:
            if check(url) == 200:
                return
        except (urllib.error.URLError, OSError, ValueError):
            pass
        time.sleep(poll_interval)
    raise RuntimeError(f"Timed out after {timeout_seconds:.0f}s waiting for {url} to return HTTP 200.")


def terminate_process_group(proc: Any, *, timeout_seconds: float = 5.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = None

    try:
        if pgid is not None:
            os.killpg(pgid, signal.SIGTERM)
        else:
            proc.terminate()
    except OSError:
        return

    try:
        proc.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        try:
            if pgid is not None:
                os.killpg(pgid, signal.SIGKILL)
            else:
                proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


def _pid_file_for_port(port: int) -> Path:
    return Path(tempfile.gettempdir()) / f"pi-discord-dev-{port}.pid"


def _read_proc_cmdline(pid: int) -> str | None:
    if pid <= 0 or pid == os.getpid():
        return None
    try:
        os.kill(pid, 0)
    except OSError:
        return None
    cmdline_path = Path(f"/proc/{pid}/cmdline")
    if not cmdline_path.is_file():
        return ""
    try:
        return cmdline_path.read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="ignore")
    except OSError:
        return None


def _read_proc_environ(pid: int) -> dict[str, str]:
    env_path = Path(f"/proc/{pid}/environ")
    try:
        raw = env_path.read_bytes()
    except OSError:
        return {}
    result: dict[str, str] = {}
    for entry in raw.split(b"\x00"):
        if b"=" in entry:
            k, v = entry.split(b"=", 1)
            result[k.decode("utf-8", errors="ignore")] = v.decode("utf-8", errors="ignore")
    return result


def _is_dev_process(pid: int) -> bool:
    cmdline = _read_proc_cmdline(pid)
    if cmdline is None:
        return False
    if cmdline == "":
        return True
    return "pi.host.dev" in cmdline or "/dev" in cmdline


def _is_test_host_process(pid: int, port: int) -> bool:
    cmdline = _read_proc_cmdline(pid)
    if cmdline is None:
        return False
    if cmdline == "":
        return True
    if "pi.host" not in cmdline or "pi.host.dev" in cmdline:
        return False
    proc_env = _read_proc_environ(pid)
    if proc_env:
        if proc_env.get("PI_TEST_MODE", "").lower() != "true":
            return False
        proc_port = proc_env.get("PORT", "3000")
        if proc_port != str(port):
            return False
    return True


def _is_tunnel_process(pid: int) -> bool:
    cmdline = _read_proc_cmdline(pid)
    if cmdline is None:
        return False
    if cmdline == "":
        return True
    return "tunnel-client" in cmdline


def _read_pid_record(pid_file: Path) -> dict[str, int]:
    if not pid_file.is_file():
        return {}
    try:
        raw = pid_file.read_text(encoding="utf-8").strip()
    except OSError:
        return {}
    if not raw:
        return {}
    if raw.isdigit():
        return {"dev_pid": int(raw)}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    record: dict[str, int] = {}
    for key in ("dev_pid", "host_pid", "tunnel_pid"):
        val = data.get(key)
        if isinstance(val, int) and val > 0:
            record[key] = val
    return record


def _write_pid_record(
    pid_file: Path,
    *,
    dev_pid: int,
    host_pid: int | None = None,
    tunnel_pid: int | None = None,
) -> bool:
    payload: dict[str, int] = {"dev_pid": dev_pid}
    if host_pid and host_pid > 0:
        payload["host_pid"] = host_pid
    if tunnel_pid and tunnel_pid > 0:
        payload["tunnel_pid"] = tunnel_pid
    try:
        pid_file.write_text(json.dumps(payload), encoding="utf-8")
        return True
    except OSError:
        return False


def _find_orphaned_test_host_pids(port: int) -> list[int]:
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return []
    found: list[int] = []
    repo_str = str(REPO_ROOT.resolve())
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if not _is_test_host_process(pid, port):
            continue
        try:
            cwd = os.readlink(entry / "cwd")
        except OSError:
            continue
        if Path(cwd).resolve() == Path(repo_str):
            found.append(pid)
    return found


def _terminate_pid_group(pid: int, check_fn: Callable[[int], bool], timeout_seconds: float) -> None:
    if not check_fn(pid):
        return
    try:
        pgid = os.getpgid(pid)
    except OSError:
        pgid = None
    try:
        if pgid is not None and pgid > 0:
            os.killpg(pgid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
    except OSError:
        return

    deadline = time.monotonic() + timeout_seconds
    kill_deadline = time.monotonic() + min(6.0, timeout_seconds * 0.75)
    sent_kill = False
    while time.monotonic() < deadline:
        if not check_fn(pid):
            return
        if not sent_kill and time.monotonic() >= kill_deadline:
            try:
                if pgid is not None and pgid > 0:
                    os.killpg(pgid, signal.SIGKILL)
                else:
                    os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            sent_kill = True
        time.sleep(0.15)


def stop_previous_dev_instance(
    port: int,
    *,
    port_in_use_fn: Callable[[int, str], bool] = is_port_in_use,
    timeout_seconds: float = 8.0,
) -> None:
    """Cleanly stop any previous ./dev instance (including orphaned host/tunnel children) for `port`."""
    pid_file = _pid_file_for_port(port)
    record = _read_pid_record(pid_file)
    old_pid = record.get("dev_pid")

    if old_pid is not None and _is_dev_process(old_pid):
        try:
            os.kill(old_pid, signal.SIGTERM)
        except OSError:
            old_pid = None

        if old_pid is not None:
            deadline = time.monotonic() + timeout_seconds
            kill_deadline = time.monotonic() + min(6.0, timeout_seconds * 0.75)
            sent_kill = False
            while time.monotonic() < deadline:
                alive = _is_dev_process(old_pid)
                if not alive and not port_in_use_fn(port, "127.0.0.1"):
                    return
                if alive and not sent_kill and time.monotonic() >= kill_deadline:
                    try:
                        os.kill(old_pid, signal.SIGKILL)
                    except OSError:
                        pass
                    sent_kill = True
                time.sleep(0.15)

    tunnel_pid = record.get("tunnel_pid")
    if tunnel_pid is not None:
        _terminate_pid_group(tunnel_pid, _is_tunnel_process, timeout_seconds)

    host_pid = record.get("host_pid")
    if host_pid is not None:
        _terminate_pid_group(host_pid, lambda p: _is_test_host_process(p, port), timeout_seconds)

    if port_in_use_fn(port, "127.0.0.1"):
        for orphan_pid in _find_orphaned_test_host_pids(port):
            _terminate_pid_group(orphan_pid, lambda p: _is_test_host_process(p, port), timeout_seconds)
        deadline = time.monotonic() + min(2.0, timeout_seconds)
        while port_in_use_fn(port, "127.0.0.1") and time.monotonic() < deadline:
            time.sleep(0.1)


def run_dev(
    *,
    argv: list[str] | None = None,
    env: Mapping[str, str] | None = None,
    dotenv_path: Path = REPO_ROOT / ".env",
    python_exe: str | None = None,
    popen_fn: Callable[..., Any] = subprocess.Popen,
    port_in_use_fn: Callable[[int, str], bool] = is_port_in_use,
    which_fn: Callable[[str], str | None] = shutil.which,
    profile_selector: Callable[[str], str] = select_tunnel_profile,
    ready_waiter: Callable[[str, Any], None] = wait_for_http_ready,
) -> int:
    cli_overrides, replace_existing, timeout_minutes = parse_dev_args(argv)
    merged_env = load_env_mapping(dotenv_path=dotenv_path, base_env=env)
    merged_env.update(cli_overrides)
    merged_env["PI_TEST_MODE"] = "true"
    host_cfg = HostConfig.from_env(merged_env, load_env_file=False)
    port = host_cfg.port

    if replace_existing:
        stop_previous_dev_instance(port, port_in_use_fn=port_in_use_fn)

    if port_in_use_fn(port, "127.0.0.1"):
        print(
            f"Error: 127.0.0.1:{port} is already in use. Stop the existing process or set PORT to a free port.",
            file=sys.stderr,
        )
        return 1

    pi_enabled = host_cfg.pi_enabled
    if cli_overrides.get("ENABLE_PI") == "true" and not pi_enabled:
        print(
            "Error: Pi was requested via CLI, but PI_MCP_AUTH_TOKEN is required.",
            file=sys.stderr,
        )
        return 1
    pi_tok = merged_env.get("PI_DISCORD_TOKEN", "").strip()
    if not pi_tok:
        print(
            "Error: Pi Test (./dev) requires PI_DISCORD_TOKEN so it never uses production DISCORD_TOKEN.",
            file=sys.stderr,
        )
        return 1
    for prod_key in ("DISCORD_TOKEN", "PAK_DISCORD_TOKEN"):
        prod_val = merged_env.get(prod_key, "").strip()
        if prod_val and pi_tok == prod_val:
            print(
                f"Error: Pi Test (./dev) rejected because PI_DISCORD_TOKEN matches production {prod_key}.",
                file=sys.stderr,
            )
            return 1

    if cli_overrides.get("ENABLE_MACRION_JR") == "true" and not host_cfg.macrion_enabled:
        print(
            "Error: Macrion Jr was requested via CLI, but MACRION_TEST_GUILD_ID and MACRION_TEST_LOG_CHANNEL_ID are required in Pi Test mode (production channels are blocked).",
            file=sys.stderr,
        )
        return 1

    tunnel_client_bin: str | None = None
    profile_name: str | None = None
    if pi_enabled:
        if not (merged_env.get("CONTROL_PLANE_API_KEY", "").strip() or merged_env.get("OPENAI_API_KEY", "").strip()):
            print(
                "Error: Pi is enabled, but CONTROL_PLANE_API_KEY (or OPENAI_API_KEY) is missing in .env or shell environment.",
                file=sys.stderr,
            )
            return 1
        tunnel_client_bin = which_fn("tunnel-client")
        if not tunnel_client_bin:
            print(
                "Error: `tunnel-client` not found on PATH. Install with `brew install openai/tools/tunnel-client`.",
                file=sys.stderr,
            )
            return 1
        try:
            profile_name = profile_selector(tunnel_client_bin)
        except RuntimeError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

    if python_exe is None:
        venv_python = REPO_ROOT / ".venv" / "bin" / "python"
        python_exe = str(venv_python) if venv_python.is_file() else sys.executable

    host_env = dict(merged_env)
    host_env["HOST_BIND"] = "127.0.0.1"
    host_env["PORT"] = str(port)

    host_proc: Any = None
    tunnel_proc: Any = None
    stop_requested = False
    pid_file = _pid_file_for_port(port)
    pid_written = False

    def _handle_signal(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    old_sigint = signal.getsignal(signal.SIGINT)
    old_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    try:
        pid_written = _write_pid_record(pid_file, dev_pid=os.getpid())

        host_proc = popen_fn(
            [python_exe, "-m", "pi.host"],
            cwd=str(REPO_ROOT),
            env=host_env,
            start_new_session=True,
        )
        pid_written = _write_pid_record(
            pid_file,
            dev_pid=os.getpid(),
            host_pid=getattr(host_proc, "pid", None),
        ) or pid_written

        if pi_enabled:
            assert tunnel_client_bin is not None and profile_name is not None
            try:
                ready_waiter(f"http://127.0.0.1:{port}/pi-mcp/health", host_proc)
            except RuntimeError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 1

            if stop_requested:
                return 0

            tunnel_proc = popen_fn(
                [tunnel_client_bin, "run", "--profile", profile_name],
                cwd=str(REPO_ROOT),
                env=build_tunnel_client_env(merged_env),
                start_new_session=True,
            )
            pid_written = _write_pid_record(
                pid_file,
                dev_pid=os.getpid(),
                host_pid=getattr(host_proc, "pid", None),
                tunnel_pid=getattr(tunnel_proc, "pid", None),
            ) or pid_written

        deadline = (
            time.monotonic() + (timeout_minutes * 60.0)
            if timeout_minutes is not None
            else None
        )

        while not stop_requested:
            if deadline is not None and time.monotonic() >= deadline:
                print(
                    f"Pi Test reached {timeout_minutes:g}-minute timeout; shutting down cleanly.",
                    flush=True,
                )
                return 0
            host_rc = host_proc.poll()
            if host_rc is not None:
                return int(host_rc)
            if tunnel_proc is not None:
                tunnel_rc = tunnel_proc.poll()
                if tunnel_rc is not None:
                    print(
                        f"Error: tunnel-client exited unexpectedly (code={tunnel_rc}); shutting down.",
                        file=sys.stderr,
                    )
                    return int(tunnel_rc) if tunnel_rc != 0 else 1
            time.sleep(0.25)

        return 0
    finally:
        signal.signal(signal.SIGINT, old_sigint)
        signal.signal(signal.SIGTERM, old_sigterm)
        terminate_process_group(tunnel_proc)
        terminate_process_group(host_proc)
        if pid_written:
            try:
                if _read_pid_record(pid_file).get("dev_pid") == os.getpid():
                    pid_file.unlink()
            except OSError:
                pass


def main(argv: list[str] | None = None) -> int:
    return run_dev(argv=argv)


if __name__ == "__main__":
    raise SystemExit(main())
