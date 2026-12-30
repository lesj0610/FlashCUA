"""Offline CPU-only tests for live/flashcua_cli.py and root ./flashcua entrypoint."""
import http.server
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "live"))
import flashcua_cli as cli


class _MockModelsServer:
    """Tiny stdlib HTTP server mimicking /v1/models for offline probe tests."""

    def __init__(self, *, api_key="", models=None, bad_json=False, raw_body=None, redirect_to=None):
        self.api_key = api_key
        self.models = models or [
            {"id": "Mistral-5-Nano", "object": "model", "max_model_len": 1048576},
            {"id": "Other-VLM", "object": "model", "max_model_len": 65536},
        ]
        self.bad_json = bad_json
        self.raw_body = raw_body
        self.redirect_to = redirect_to
        self.seen_auth: list[str] = []
        self._server = None
        self._thread = None

    def start(self) -> str:
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                auth = self.headers.get("Authorization", "")
                outer.seen_auth.append(auth)
                if outer.redirect_to:
                    self.send_response(302)
                    self.send_header("Location", outer.redirect_to)
                    self.end_headers()
                    return
                if self.path != "/v1/models":
                    self.send_response(404)
                    self.end_headers()
                    return
                if outer.api_key and auth != f"Bearer {outer.api_key}":
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":"unauthorized"}')
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                if outer.raw_body is not None:
                    self.wfile.write(outer.raw_body)
                elif outer.bad_json:
                    self.wfile.write(b"{not-json")
                else:
                    body = json.dumps({"object": "list", "data": outer.models}).encode("utf-8")
                    self.wfile.write(body)

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return f"http://127.0.0.1:{port}/v1"

    def stop(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


class OpenAICLIUnitTests(unittest.TestCase):
    def test_config_roundtrip_validation_and_0600_permissions(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "nested" / "openai.json"
            cfg, existed = cli.load_config(cfg_path)
            self.assertFalse(existed)
            self.assertEqual(cfg["max_image_edge"], 1920)

            cfg["base_url"] = "http://127.0.0.1:9090"
            cfg["api_key"] = "super-secret-token"
            cfg["max_image_edge"] = 0
            cfg["live_port"] = 9100
            saved = cli.save_config(cfg_path, cfg)
            self.assertEqual(saved["base_url"], "http://127.0.0.1:9090/v1")

            loaded, existed2 = cli.load_config(cfg_path)
            self.assertTrue(existed2)
            self.assertEqual(loaded["api_key"], "super-secret-token")
            self.assertEqual(loaded["max_image_edge"], 0)
            self.assertEqual(loaded["live_port"], 9100)

            if sys.platform != "win32":
                mode = stat.S_IMODE(cfg_path.stat().st_mode)
                self.assertEqual(mode, 0o600)
                nested_mode = stat.S_IMODE(cfg_path.parent.stat().st_mode)
                self.assertEqual(nested_mode, 0o700)

                # Existing parent directory permissions must NOT be altered when writing config
                existing_dir = Path(td) / "shared_0755"
                existing_dir.mkdir(mode=0o755)
                os.chmod(existing_dir, 0o755)
                existing_cfg = existing_dir / "openai.json"
                cli.save_config(existing_cfg, cfg)
                self.assertEqual(stat.S_IMODE(existing_dir.stat().st_mode), 0o755)
                self.assertEqual(stat.S_IMODE(existing_cfg.stat().st_mode), 0o600)

            # Invalid config values fail fast
            for bad in (
                {"live_port": 70000},
                {"max_image_edge": -1},
                {"image_quality": 0},
                {"image_format": "bmp"},
                {"profile": "bogus"},
                {"reasoning_effort": "turbo"},
                {"live_options": ["not-a-dict"]},
                {"base_url": "not-a-url"},
            ):
                with self.assertRaises(ValueError, msg=f"expected ValueError for {bad}"):
                    cli.validate_config(bad)

    def test_probe_server_and_credential_redaction(self):
        srv = _MockModelsServer(api_key="my-secret-key")
        url = srv.start()
        try:
            # Valid auth
            ok = cli.probe_server({"base_url": url, "api_key": "my-secret-key"})
            self.assertTrue(ok["ok"])
            self.assertEqual([m["id"] for m in ok["models"]], ["Mistral-5-Nano", "Other-VLM"])

            # Wrong auth
            unauth = cli.probe_server({"base_url": url, "api_key": "wrong"})
            self.assertFalse(unauth["ok"])
            self.assertEqual(unauth["status"], 401)
            self.assertNotIn("wrong", unauth["error"])

            # Bad JSON
            srv.bad_json = True
            bad = cli.probe_server({"base_url": url, "api_key": "my-secret-key"})
            self.assertFalse(bad["ok"])
            self.assertIn("invalid JSON", bad["error"])

            # Non-object JSON schemas ([] / null / {"data": 5}) fail cleanly without raising
            for raw_body in (b"[]", b"null", b'{"data": 5}'):
                srv.bad_json = False
                srv.raw_body = raw_body
                weird = cli.probe_server({"base_url": url, "api_key": "my-secret-key"})
                self.assertFalse(weird["ok"])
            srv.raw_body = None

            # Cross-origin 302 redirect must NOT forward Authorization to the second server
            sink = _MockModelsServer()
            sink_url = sink.start()
            redir = _MockModelsServer(redirect_to=sink_url + "/models")
            redir_url = redir.start()
            try:
                res = cli.probe_server({"base_url": redir_url, "api_key": "leaked-bearer-secret"})
                self.assertFalse(res["ok"])
                self.assertEqual(res["status"], 302)
                self.assertIn("redirects disabled", res["error"])
                self.assertEqual(sink.seen_auth, [])
            finally:
                redir.stop()
                sink.stop()

            # URL with embedded credentials + closed port never leaks credentials
            cred_url = "http://alice:top-secret-pw@127.0.0.1:1/v1"
            down = cli.probe_server({"base_url": cred_url, "api_key": ""}, timeout=1.0)
            self.assertFalse(down["ok"])
            self.assertNotIn("top-secret-pw", down["error"])
            self.assertNotIn("alice:", down["error"])
            self.assertIn("http://127.0.0.1:1", down["error"])

            # Combining URL userinfo and api_key is rejected cleanly without leaking either
            combo = cli.probe_server({"base_url": cred_url, "api_key": "my-secret-key"})
            self.assertFalse(combo["ok"])
            self.assertNotIn("top-secret-pw", combo["error"])
            self.assertNotIn("my-secret-key", combo["error"])
        finally:
            srv.stop()

    def test_interactive_commands_model_picker_key_guard_and_wizard(self):
        srv = _MockModelsServer(api_key="tok-123456")
        url = srv.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg_path = Path(td) / "openai.json"
                run_dir = Path(td) / "run"
                outputs: list[str] = []
                answers = iter(
                    [
                        "2",  # /model picks 2nd model ("Other-VLM")
                        "2",  # /bind picks 2nd candidate ("10.0.0.5")
                        # /init wizard inputs (including invalid port/edge to verify no crash)
                        url,
                        "1",  # model #1 ("Mistral-5-Nano")
                        "1",  # bind #1 ("127.0.0.1")
                        "not-a-port",
                        "-5",
                        str(Path(td) / "custom_venv"),  # virtualenv path
                    ]
                )
                secrets_in = iter(["tok-123456", ""])

                app = cli.InteractiveCLI(
                    cfg_path,
                    input_fn=lambda _p: next(answers),
                    secret_fn=lambda _p: next(secrets_in),
                    output_fn=outputs.append,
                    bind_candidates_fn=lambda: [("127.0.0.1", "localhost"), ("10.0.0.5", "LAN")],
                )
                app.cfg["run_dir"] = str(run_dir)

                # /url updates and normalizes
                self.assertTrue(app.handle_line(f"/url {url.removesuffix('/v1')}"))
                self.assertEqual(app.cfg["base_url"], url)

                # Passing API key inline as an argument is refused
                self.assertTrue(app.handle_line("/key plain-secret-arg"))
                self.assertEqual(app.cfg["api_key"], "")
                self.assertTrue(any("Refused" in line for line in outputs))

                # Hidden /key prompt saves secret without printing it
                self.assertTrue(app.handle_line("/key"))
                self.assertEqual(app.cfg["api_key"], "tok-123456")

                # /model interactive picker selects model #2 from live mock /v1/models
                self.assertTrue(app.handle_line("/model"))
                self.assertEqual(app.cfg["model"], "Other-VLM")

                # /bind interactive picker selects candidate #2
                self.assertTrue(app.handle_line("/bind"))
                self.assertEqual(app.cfg["live_bind"], "10.0.0.5")

                # /port, /edge 0, /effort, /profile, /format, /quality, /options
                self.assertTrue(app.handle_line("/port 9123"))
                self.assertTrue(app.handle_line("/edge 0"))
                self.assertTrue(app.handle_line("/effort off"))
                self.assertTrue(app.handle_line("/profile mistral"))
                self.assertTrue(app.handle_line("/format png"))
                self.assertTrue(app.handle_line("/quality 90"))
                self.assertTrue(app.handle_line('/options {"dump": false}'))
                self.assertEqual(app.cfg["live_port"], 9123)
                self.assertEqual(app.cfg["max_image_edge"], 0)
                self.assertEqual(app.cfg["reasoning_effort"], "off")
                self.assertEqual(app.cfg["image_format"], "png")
                self.assertEqual(app.cfg["image_quality"], 90)
                self.assertEqual(app.cfg["live_options"], {"dump": False})

                # /test succeeds against mock server
                self.assertTrue(app._cmd_test())

                # /status and /client mask secrets by default
                outputs.clear()
                app.handle_line("/status")
                app.handle_line("/client")
                joined = "\n".join(outputs)
                self.assertNotIn("tok-123456", joined)
                self.assertNotIn("3456", joined)
                self.assertIn("set (10 chars)", joined)
                self.assertIn("0 (original resolution)", joined)

                # /client --show-key displays LIVE_KEY when explicitly requested
                _, live_key = app.manager.ensure_live_key(app.cfg)
                self.assertNotIn(live_key, joined)
                outputs.clear()
                app.handle_line("/client --show-key")
                self.assertIn(live_key, "\n".join(outputs))

                # /init wizard handles bad port/edge gracefully and restores model #1 + saves venv_dir
                self.assertTrue(app.handle_line("/init"))
                self.assertEqual(app.cfg["model"], "Mistral-5-Nano")
                self.assertEqual(app.cfg["live_port"], 9123)
                self.assertEqual(app.cfg["max_image_edge"], 0)
                self.assertEqual(app.cfg["venv_dir"], str(Path(td) / "custom_venv"))

                # /venv updates venv_dir and ServerManager.resolved_venv_dir honors config > env > default
                custom_venv2 = Path(td) / "central_venv"
                self.assertTrue(app.handle_line(f"/venv {custom_venv2}"))
                self.assertEqual(app.cfg["venv_dir"], str(custom_venv2))
                self.assertEqual(app.manager.resolved_venv_dir(app.cfg), custom_venv2)
                py_stub = cli.venv_python_path(custom_venv2)
                py_stub.parent.mkdir(parents=True, exist_ok=True)
                py_stub.write_text("#!/bin/sh\n", encoding="utf-8")
                self.assertEqual(app.manager.python_bin(app.cfg), py_stub)

                # /key clear removes secret
                self.assertTrue(app.handle_line("/key clear"))
                self.assertEqual(app.cfg["api_key"], "")

                # /url with empty Enter preserves existing path prefix (does not truncate to safe_url)
                custom_url = "https://gw.example.com/openai/v1"
                app.cfg["base_url"] = custom_url
                app.input_fn = lambda _p: ""
                self.assertTrue(app.handle_line("/url"))
                self.assertEqual(app.cfg["base_url"], custom_url)

                # /quit returns False
                self.assertFalse(app.handle_line("/quit"))
        finally:
            srv.stop()

    def test_server_manager_start_dirty_restart_logs_and_stop(self):
        with tempfile.TemporaryDirectory() as td:
            fake_root = Path(td)
            live_dir = fake_root / "live"
            live_dir.mkdir(parents=True)
            target_dir = fake_root / ".target" / "release"
            target_dir.mkdir(parents=True)
            lib_name = "livenet.dll" if sys.platform == "win32" else "liblivenet.so"
            fake_lib = target_dir / lib_name

            # Fake server.py that verifies env, writes ready, logs, and waits for SIGTERM
            (live_dir / "server.py").write_text(
                "\n".join(
                    [
                        "import os, signal, sys, time",
                        "from pathlib import Path",
                        "run = Path(sys.argv[1])",
                        "assert os.environ['LIVE_ENGINE'] == 'openai'",
                        "assert os.environ['OPENAI_MODEL'] == 'Mistral-5-Nano'",
                        "print('fake relay booted', flush=True)",
                        "(run / 'ready').write_text('0', encoding='utf-8')",
                        "stop = False",
                        "def h(_s, _f):",
                        "    global stop; stop = True",
                        "signal.signal(signal.SIGTERM, h)",
                        "while not stop: time.sleep(0.05)",
                    ]
                ),
                encoding="utf-8",
            )

            mgr = cli.ServerManager(root=fake_root)
            cfg_path = fake_root / "openai.json"
            cfg = cli.validate_config(
                {
                    "base_url": "http://127.0.0.1:8000/v1",
                    "model": "Mistral-5-Nano",
                    "live_bind": "127.0.0.1",
                    "live_port": 9444,
                    "run_dir": str(fake_root / "runs"),
                }
            )
            cli.save_config(cfg_path, cfg)

            # Missing transport library returns actionable /setup hint
            ok_missing, msg_missing = mgr.start(cfg, ready_timeout=2.0)
            self.assertFalse(ok_missing)
            self.assertIn("/setup", msg_missing)

            # Create fake transport library and start
            fake_lib.write_bytes(b"stub")
            outputs: list[str] = []
            app = cli.InteractiveCLI(cfg_path, manager=mgr, output_fn=outputs.append)
            try:
                self.assertTrue(app.handle_line("/start"))
                self.assertTrue(mgr.is_running())
                ep_file = fake_root / "runs" / "endpoint"
                self.assertEqual(ep_file.read_text(encoding="utf-8").strip(), "127.0.0.1:9444")
                self.assertIn("fake relay booted", mgr.tail_logs(10))

                # Editing config while running marks dirty and prompts /restart
                outputs.clear()
                self.assertTrue(app.handle_line("/edge 1280"))
                self.assertTrue(app.dirty)
                self.assertTrue(any("/restart" in line for line in outputs))

                # /restart within the same second uses a fresh run directory (no stale ready reuse)
                first_run = mgr.run_path
                self.assertTrue(app.handle_line("/restart"))
                self.assertFalse(app.dirty)
                self.assertTrue(mgr.is_running())
                self.assertNotEqual(mgr.run_path, first_run)

                # /stop terminates process and removes endpoint file
                self.assertTrue(app.handle_line("/stop"))
                self.assertFalse(mgr.is_running())
                self.assertFalse(ep_file.exists())

                # Interrupting start() while waiting for ready cleans up child process (no orphan)
                (live_dir / "server.py").write_text(
                    "import signal, time\nsignal.signal(signal.SIGTERM, lambda *_: exit(0))\nwhile True: time.sleep(0.05)\n",
                    encoding="utf-8",
                )
                orig_sleep = cli.time.sleep
                calls = 0

                def interrupt_sleep(_s):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        raise KeyboardInterrupt

                cli.time.sleep = interrupt_sleep
                try:
                    with self.assertRaises(KeyboardInterrupt):
                        mgr.start(cfg, ready_timeout=5.0)
                finally:
                    cli.time.sleep = orig_sleep
                self.assertFalse(mgr.is_running())
                self.assertIsNone(mgr.proc)
            finally:
                if mgr.is_running():
                    mgr.stop()

    def test_flashcua_cli_runs_with_stdlib_only_root_launcher_and_pyproject(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "cfg.json"
            for script in (ROOT / "flashcua", ROOT / "live" / "flashcua_cli.py"):
                proc = subprocess.run(
                    [sys.executable, "-B", str(script), "--config", str(cfg_path), "--status"],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertIn("FlashCUA Interactive Control", proc.stdout)
                self.assertIn("STOPPED", proc.stdout)
        subprocess.run(["bash", "-n", str(ROOT / "live" / "openai.sh")], check=True)
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(pyproject["project"]["name"], "flashcua")
        self.assertEqual(pyproject["project"]["scripts"]["flashcua"], "flashcua_cli:main")
        self.assertEqual(cli.resolve_root(), ROOT)

    def test_relative_venv_path_resolves_consistently_and_windows_honors_flashcua_venv(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            repo_dir = Path(td) / "repo"
            other_dir = Path(td) / "other"
            (repo_dir / "live").mkdir(parents=True)
            other_dir.mkdir(parents=True)
            cfg_path = Path(td) / "cfg.json"
            mgr = cli.ServerManager(root=repo_dir)
            app = cli.InteractiveCLI(cfg_path, manager=mgr, output_fn=lambda _s: None)

            captured_env = {}

            def fake_run(cmd, cwd=None, env=None, **kwargs):
                captured_env.update(env or {})
                return subprocess.CompletedProcess(cmd, 0)

            old_cwd = Path.cwd()
            try:
                os.chdir(other_dir)
                with patch.object(cli.subprocess, "run", side_effect=fake_run):
                    self.assertTrue(app.handle_line("/setup rel_env"))
                expected = (other_dir / "rel_env").resolve()
                self.assertEqual(Path(app.cfg["venv_dir"]), expected)
                self.assertEqual(Path(captured_env["FLASHCUA_VENV"]), expected)
                self.assertEqual(mgr.resolved_venv_dir(app.cfg), expected)

                # Relative venv_dir written manually into config resolves against repo_dir consistently
                app.cfg["venv_dir"] = "manual_rel"
                self.assertEqual(mgr.resolved_venv_dir(app.cfg), (repo_dir / "manual_rel").resolve())
            finally:
                os.chdir(old_cwd)

            # live/windows.py honors FLASHCUA_VENV and defaults to ROOT/.venv when unset
            win_src = (ROOT / "live" / "windows.py").read_text(encoding="utf-8")
            self.assertIn('os.getenv("FLASHCUA_VENV"', win_src)
            custom_win_venv = str(Path(td) / "win_venv")
            code = (
                f"import importlib.util, sys; from pathlib import Path; "
                f"spec = importlib.util.spec_from_file_location('w_test', {str(ROOT / 'live' / 'windows.py')!r}); "
                f"m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
                f"print(m.VENV); print(m.PYTHON)"
            )
            env_set = {**os.environ, "FLASHCUA_VENV": custom_win_venv}
            p1 = subprocess.run([sys.executable, "-B", "-c", code], env=env_set, capture_output=True, text=True, check=True)
            lines1 = p1.stdout.strip().splitlines()
            self.assertEqual(Path(lines1[0]), Path(custom_win_venv).resolve())
            self.assertEqual(Path(lines1[1]), Path(custom_win_venv).resolve() / "Scripts" / "python.exe")

            env_unset = {k: v for k, v in os.environ.items() if k != "FLASHCUA_VENV"}
            p2 = subprocess.run([sys.executable, "-B", "-c", code], env=env_unset, capture_output=True, text=True, check=True)
            lines2 = p2.stdout.strip().splitlines()
            self.assertEqual(Path(lines2[0]), (ROOT / ".venv").resolve())

    @unittest.skipIf(sys.platform == "win32", "POSIX SIGTERM subprocess test")
    def test_interactive_loop_sigterm_stops_relay_during_and_after_ready(self):
        import signal
        import time

        for mode in ("after_ready", "during_ready"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                fake_root = Path(td)
                live_dir = fake_root / "live"
                live_dir.mkdir(parents=True)
                target_dir = fake_root / ".target" / "release"
                target_dir.mkdir(parents=True)
                (target_dir / "liblivenet.so").write_bytes(b"stub")
                pid_file = fake_root / "relay.pid"

                server_lines = [
                    "import os, signal, sys, time",
                    "from pathlib import Path",
                    "run = Path(sys.argv[1])",
                    f"Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')",
                    "stop = False",
                    "def _h(_s, _f): global stop; stop = True",
                    "signal.signal(signal.SIGTERM, _h)",
                ]
                if mode == "after_ready":
                    server_lines.append("(run / 'ready').write_text('0', encoding='utf-8')")
                server_lines.append("while not stop: time.sleep(0.05)")
                (live_dir / "server.py").write_text("\n".join(server_lines) + "\n", encoding="utf-8")

                cfg_path = fake_root / "openai.json"
                runs_dir = fake_root / "runs"
                cli.save_config(
                    cfg_path,
                    {
                        "base_url": "http://127.0.0.1:8000/v1",
                        "model": "Mistral-5-Nano",
                        "live_bind": "127.0.0.1",
                        "live_port": 9455,
                        "run_dir": str(runs_dir),
                    },
                )

                driver = (
                    f"import sys; from pathlib import Path; "
                    f"sys.path.insert(0, {str(ROOT / 'live')!r}); "
                    f"import flashcua_cli as m; "
                    f"app = m.InteractiveCLI(Path({str(cfg_path)!r}), manager=m.ServerManager(root=Path({str(fake_root)!r}))); "
                    f"raise SystemExit(app.loop())"
                )
                proc = subprocess.Popen(
                    [sys.executable, "-B", "-c", driver],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                )
                relay_pid = None
                try:
                    assert proc.stdin is not None
                    proc.stdin.write("/start\n")
                    proc.stdin.flush()
                    deadline = time.monotonic() + 5.0
                    ep_file = runs_dir / "endpoint"
                    while time.monotonic() < deadline:
                        if pid_file.exists():
                            relay_pid = int(pid_file.read_text(encoding="utf-8").strip())
                            if mode == "during_ready" or ep_file.exists():
                                break
                        time.sleep(0.05)
                    self.assertIsNotNone(relay_pid, f"fake relay never booted ({mode})")
                    if mode == "after_ready":
                        self.assertTrue(ep_file.exists())

                    proc.send_signal(signal.SIGTERM)
                    rc = proc.wait(timeout=5.0)
                    self.assertEqual(rc, 0)

                    # Child relay must be terminated (no orphan left behind)
                    dead = False
                    end_wait = time.monotonic() + 3.0
                    while time.monotonic() < end_wait:
                        try:
                            os.kill(relay_pid, 0)
                        except ProcessLookupError:
                            dead = True
                            break
                        time.sleep(0.05)
                    self.assertTrue(dead, f"orphan relay pid {relay_pid} survived SIGTERM ({mode})")
                    self.assertFalse(ep_file.exists())
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=2.0)
                    if proc.stdin is not None:
                        proc.stdin.close()
                    if proc.stdout is not None:
                        proc.stdout.close()
                    if relay_pid is not None:
                        try:
                            os.kill(relay_pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass


if __name__ == "__main__":
    unittest.main()
