from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from pi.host.dev import (
    build_tunnel_client_env,
    load_env_mapping,
    parse_cli_overrides,
    run_dev,
    select_tunnel_profile,
)


class _FakeProc:
    def __init__(self, pid: int, polls: list[int | None] | None = None) -> None:
        self.pid = pid
        self._polls = list(polls) if polls is not None else [None, 0]
        self.terminated = False

    def poll(self) -> int | None:
        if self._polls:
            return self._polls.pop(0)
        return 0

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.terminated = True

    def wait(self, timeout: float | None = None) -> int:
        return 0


class DevCliAndEnvTests(unittest.TestCase):
    def test_cli_overrides_and_conflicts(self) -> None:
        self.assertEqual(parse_cli_overrides([]), {})
        self.assertEqual(
            parse_cli_overrides(["--only", "pi"]),
            {"ENABLE_PAK": "false", "ENABLE_MACRION_JR": "false", "ENABLE_PI": "true"},
        )
        self.assertEqual(
            parse_cli_overrides(["--only", "pi,pak"]),
            {"ENABLE_PAK": "true", "ENABLE_MACRION_JR": "false", "ENABLE_PI": "true"},
        )
        self.assertEqual(
            parse_cli_overrides(["--only", "pi", "--only", "pak"]),
            {"ENABLE_PAK": "true", "ENABLE_MACRION_JR": "false", "ENABLE_PI": "true"},
        )
        self.assertEqual(
            parse_cli_overrides(["--pi", "--no-pak"]),
            {"ENABLE_PAK": "false", "ENABLE_PI": "true"},
        )

        for bad_argv in (
            ["--pi", "--no-pi"],
            ["--only", "pi", "--pak"],
            ["--only", "unknown-bot"],
            ["--only", " , "],
        ):
            with self.assertRaises(SystemExit) as ctx:
                parse_cli_overrides(bad_argv)
            self.assertEqual(ctx.exception.code, 2)

    def test_select_tunnel_profile(self) -> None:
        def ok_runner(cmd, **_kwargs):
            return subprocess.CompletedProcess(
                cmd, 0, stdout="other\t/tmp/other.yaml\npi-test\t/tmp/pi-test.yaml\n", stderr=""
            )

        self.assertEqual(select_tunnel_profile("tunnel-client", runner=ok_runner), "pi-test")

        def single_runner(cmd, **_kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout="my-pi\t/tmp/my-pi.yaml\n", stderr="")

        self.assertEqual(select_tunnel_profile("tunnel-client", runner=single_runner), "my-pi")

        def empty_runner(cmd, **_kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with self.assertRaises(RuntimeError):
            select_tunnel_profile("tunnel-client", runner=empty_runner)

    def test_build_tunnel_client_env_isolates_secrets(self) -> None:
        env = {
            "PATH": "/usr/bin",
            "CONTROL_PLANE_API_KEY": "cp-key",
            "PI_MCP_AUTH_TOKEN": "mcp-secret",
            "PI_DISCORD_TOKEN": "discord-secret",
            "DISCORD_TOKEN": "pak-secret",
            "DATABASE_URL": "postgres://pak",
        }
        tc_env = build_tunnel_client_env(env)
        self.assertEqual(tc_env["CONTROL_PLANE_API_KEY"], "cp-key")
        self.assertEqual(tc_env["PI_MCP_AUTH_HEADER"], "Bearer mcp-secret")
        self.assertEqual(tc_env["MCP_EXTRA_HEADERS"], "Authorization: env:PI_MCP_AUTH_HEADER")
        self.assertEqual(tc_env["MCP_OAUTH_DISCOVERY"], "disabled")
        self.assertEqual(tc_env["HEALTH_LISTEN_ADDR"], "127.0.0.1:0")
        self.assertNotIn("PI_DISCORD_TOKEN", tc_env)
        self.assertNotIn("DISCORD_TOKEN", tc_env)
        self.assertNotIn("DATABASE_URL", tc_env)

    def test_load_env_mapping_does_not_override_shell_and_never_edits_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dotenv = Path(tmp) / ".env"
            original = "PI_DISCORD_TOKEN=from-file\nPI_MCP_AUTH_TOKEN=from-file-auth\n"
            dotenv.write_text(original, encoding="utf-8")
            loaded = load_env_mapping(dotenv_path=dotenv, base_env={"PI_DISCORD_TOKEN": "from-shell"})
            self.assertEqual(loaded["PI_DISCORD_TOKEN"], "from-shell")
            self.assertEqual(loaded["PI_MCP_AUTH_TOKEN"], "from-file-auth")
            self.assertEqual(dotenv.read_text(encoding="utf-8"), original)


class DevRunnerTests(unittest.TestCase):
    def test_pi_disabled_starts_only_host_no_tunnel(self) -> None:
        spawned: list[tuple[list[str], dict[str, str]]] = []

        def fake_popen(cmd, **kwargs):
            spawned.append((list(cmd), dict(kwargs["env"])))
            return _FakeProc(1001, polls=[None, 0])

        rc = run_dev(
            argv=["--no-pi"],
            env={
                "PI_DISCORD_TOKEN": "tok",
                "PI_MCP_AUTH_TOKEN": "auth",
                "CONTROL_PLANE_API_KEY": "cp-key",
            },
            dotenv_path=Path("/nonexistent/.env"),
            popen_fn=fake_popen,
            port_in_use_fn=lambda *_: False,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(spawned), 1)
        self.assertEqual(spawned[0][0][1:], ["-m", "pi.host"])
        self.assertEqual(spawned[0][1]["HOST_BIND"], "127.0.0.1")
        self.assertEqual(spawned[0][1]["ENABLE_PI"], "false")

    def test_pi_enabled_sequences_host_ready_then_tunnel(self) -> None:
        events: list[str] = []
        spawned: list[tuple[list[str], dict[str, str]]] = []

        def fake_popen(cmd, **kwargs):
            spawned.append((list(cmd), dict(kwargs["env"])))
            if cmd[1:] == ["-m", "pi.host"]:
                events.append("spawn_host")
                return _FakeProc(1001, polls=[None, 0])
            events.append("spawn_tunnel")
            return _FakeProc(1002, polls=[None, None])

        def fake_waiter(url, _proc):
            self.assertEqual(url, "http://127.0.0.1:3000/pi-mcp/health")
            events.append("pi_ready")

        rc = run_dev(
            argv=["--only", "pi"],
            env={
                "PI_DISCORD_TOKEN": "tok",
                "PI_MCP_AUTH_TOKEN": "mcp-secret",
                "CONTROL_PLANE_API_KEY": "cp-key",
            },
            dotenv_path=Path("/nonexistent/.env"),
            popen_fn=fake_popen,
            port_in_use_fn=lambda *_: False,
            which_fn=lambda _: "/usr/local/bin/tunnel-client",
            profile_selector=lambda _: "pi-test",
            ready_waiter=fake_waiter,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(events, ["spawn_host", "pi_ready", "spawn_tunnel"])
        self.assertEqual(spawned[1][0], ["/usr/local/bin/tunnel-client", "run", "--profile", "pi-test"])
        # Secrets must not appear in CLI args
        self.assertNotIn("mcp-secret", " ".join(spawned[1][0]))
        self.assertNotIn("cp-key", " ".join(spawned[1][0]))
        self.assertEqual(spawned[1][1]["MCP_OAUTH_DISCOVERY"], "disabled")

    def test_prerequisite_failures_fail_fast_without_spawning(self) -> None:
        spawned: list[list[str]] = []

        def fake_popen(cmd, **_kwargs):
            spawned.append(list(cmd))
            return _FakeProc(1001)

        # Port collision
        self.assertEqual(
            run_dev(
                argv=[],
                env={},
                dotenv_path=Path("/nonexistent/.env"),
                popen_fn=fake_popen,
                port_in_use_fn=lambda *_: True,
            ),
            1,
        )
        # Forced --only pi without credentials
        self.assertEqual(
            run_dev(
                argv=["--only", "pi"],
                env={},
                dotenv_path=Path("/nonexistent/.env"),
                popen_fn=fake_popen,
                port_in_use_fn=lambda *_: False,
            ),
            1,
        )
        # Missing CONTROL_PLANE_API_KEY
        self.assertEqual(
            run_dev(
                argv=["--only", "pi"],
                env={"PI_DISCORD_TOKEN": "tok", "PI_MCP_AUTH_TOKEN": "auth"},
                dotenv_path=Path("/nonexistent/.env"),
                popen_fn=fake_popen,
                port_in_use_fn=lambda *_: False,
            ),
            1,
        )
        # Missing tunnel-client binary
        self.assertEqual(
            run_dev(
                argv=["--only", "pi"],
                env={
                    "PI_DISCORD_TOKEN": "tok",
                    "PI_MCP_AUTH_TOKEN": "auth",
                    "CONTROL_PLANE_API_KEY": "cp-key",
                },
                dotenv_path=Path("/nonexistent/.env"),
                popen_fn=fake_popen,
                port_in_use_fn=lambda *_: False,
                which_fn=lambda _: None,
            ),
            1,
        )
        self.assertEqual(spawned, [])

    def test_sigint_cleanly_terminates_all_owned_subprocesses(self) -> None:
        real_procs: list[subprocess.Popen[bytes]] = []

        def tracked_popen(_cmd, **kwargs):
            proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            real_procs.append(proc)
            return proc

        def send_sigint_soon():
            time.sleep(0.4)
            os.kill(os.getpid(), signal.SIGINT)

        t = threading.Thread(target=send_sigint_soon, daemon=True)
        t.start()

        rc = run_dev(
            argv=["--only", "pi"],
            env={
                "PI_DISCORD_TOKEN": "tok",
                "PI_MCP_AUTH_TOKEN": "auth",
                "CONTROL_PLANE_API_KEY": "cp-key",
            },
            dotenv_path=Path("/nonexistent/.env"),
            popen_fn=tracked_popen,
            port_in_use_fn=lambda *_: False,
            which_fn=lambda _: "/usr/local/bin/tunnel-client",
            profile_selector=lambda _: "pi-test",
            ready_waiter=lambda *_: None,
        )
        t.join(timeout=2.0)
        self.assertEqual(rc, 0)
        self.assertEqual(len(real_procs), 2)
        for proc in real_procs:
            self.assertIsNotNone(proc.poll())


if __name__ == "__main__":
    unittest.main()
