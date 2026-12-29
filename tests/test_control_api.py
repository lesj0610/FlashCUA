"""Tests for live/control_api.py, live/hermes_install.py, and panel.py control bridge."""

from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import queue
import sys
import threading
import types
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "live"))

import control_api
import hermes_install


def _req(url: str, *, method: str = "GET", token: str | None = None, payload: dict | None = None):
    headers = {"Accept": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_control_server_auth_status_run_stop_and_discovery(tmp_path):
    discovery = tmp_path / "control.json"
    runs = []
    stops = []

    def on_status():
        return {"busy": False, "relay": "example.invalid:9000", "screens": ["Screen 1"], "selected_screen": 1}

    def on_run(body):
        runs.append(body)
        return 200, {"ok": True, "status": "done", "text": f"ran:{body['task']}", "elapsed_s": 0.1}

    def on_stop():
        stops.append(True)
        return {"status": "stopping"}

    srv = control_api.ControlServer(
        on_status=on_status, on_run=on_run, on_stop=on_stop, discovery_path=discovery
    )
    assert srv.start(enabled=True, bind="127.0.0.1", port=0, token="secret-token-123")
    try:
        assert discovery.is_file()
        disc = json.loads(discovery.read_text(encoding="utf-8"))
        assert disc["url"] == srv.url
        assert disc["token"] == "secret-token-123"
        assert disc["pid"] == os.getpid()

        # Unauthorized without Bearer token or with wrong token.
        code, body = _req(srv.url + "/v1/status")
        assert code == 401 and body["ok"] is False
        code, body = _req(srv.url + "/v1/status", token="wrong")
        assert code == 401 and body["ok"] is False

        # Authorized status.
        code, body = _req(srv.url + "/v1/status", token="secret-token-123")
        assert code == 200 and body["ok"] is True and body["relay"] == "example.invalid:9000"

        # Empty task rejected.
        code, body = _req(srv.url + "/v1/run", method="POST", token="secret-token-123", payload={"task": "   "})
        assert code == 400 and body["ok"] is False

        # Authorized run.
        code, body = _req(
            srv.url + "/v1/run", method="POST", token="secret-token-123",
            payload={"task": "open spreadsheet", "display": 2},
        )
        assert code == 200 and body["ok"] is True and body["text"] == "ran:open spreadsheet"
        assert runs[-1]["display"] == 2

        # Authorized stop.
        code, body = _req(srv.url + "/v1/stop", method="POST", token="secret-token-123", payload={})
        assert code == 200 and body["ok"] is True and len(stops) == 1
    finally:
        srv.stop()

    assert not discovery.exists()


def test_control_config_validate_and_rotate(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    cfg1 = control_api.load_or_create_control_config()
    assert cfg1["enabled"] is True
    assert cfg1["bind"] == "127.0.0.1"
    assert cfg1["port"] == 9010
    assert len(cfg1["token"]) == 64

    # Reload returns same token.
    cfg2 = control_api.load_or_create_control_config()
    assert cfg2["token"] == cfg1["token"]

    # Rotate issues a fresh token.
    cfg3 = control_api.load_or_create_control_config(rotate_token=True)
    assert cfg3["token"] != cfg1["token"]

    # Allow loopback, RFC1918, WireGuard/Tailscale CGNAT, link-local, ULA; block public & wildcard IPs.
    for valid_ip in ("127.0.0.1", "192.168.1.50", "10.0.0.2", "172.16.0.1", "100.64.0.1", "::1", "fd00::1"):
        assert control_api.validate_bind_host(valid_ip, strict=True) == valid_ip
    for blocked_ip in ("0.0.0.0", "::", "203.0.113.10", "8.8.8.8", "2001:4860::8888", "not-an-ip"):
        assert control_api.validate_bind_host(blocked_ip, strict=False) == "127.0.0.1"
        try:
            control_api.validate_bind_host(blocked_ip, strict=True)
            raise AssertionError(f"Expected ValueError for {blocked_ip}")
        except ValueError:
            pass

    # ControlServer.start refuses public/wildcard plaintext HTTP bind.
    srv = control_api.ControlServer(on_status=lambda: {}, on_run=lambda b: (200, {}), on_stop=lambda **kw: {})
    assert srv.start(enabled=True, bind="203.0.113.10", port=0, token="t") is False
    assert "public or wildcard" in srv.last_error
    assert srv.start(enabled=True, bind="0.0.0.0", port=0, token="t") is False


def test_control_server_rejects_malformed_run_inputs_at_http_boundary(tmp_path):
    called = []
    srv = control_api.ControlServer(
        on_status=lambda: {},
        on_run=lambda b: (called.append(b), (200, {"ok": True}))[1],
        on_stop=lambda **kw: {},
        discovery_path=tmp_path / "control.json",
    )
    assert srv.start(enabled=True, bind="127.0.0.1", port=0, token="tok-validate")
    try:
        for bad_payload in (
            {"task": "ok", "display": {"bad": 1}},
            {"task": "ok", "display": True},
            {"task": "ok", "display": 0},
            {"task": "ok", "timeout": "not-a-number"},
            {"task": "ok", "timeout": 5},
            {"task": "ok", "wait_s": 999},
            {"task": "ok", "action_delay_ms": {"x": 1}},
            {"task": "ok", "typing_ms": True},
            {"task": 12345},
        ):
            code, body = _req(srv.url + "/v1/run", method="POST", token="tok-validate", payload=bad_payload)
            assert code == 400 and body["ok"] is False, (bad_payload, code, body)
        assert called == []
    finally:
        srv.stop()


def test_install_ps1_quoting_and_no_bom_writer(tmp_path):
    import re
    ps1 = (ROOT / "install.ps1").read_text(encoding="utf-8")
    # Ensure no PowerShell 5.1 scope-colon bug like "$LASTEXITCODE:" inside interpolated strings.
    assert not re.search(r'"[^"\n]*\$[A-Za-z_][A-Za-z0-9_]*:[^"\n]*"', ps1)
    assert "Start-Process" in ps1 and "-Wait -PassThru" in ps1 and "--result-file $quotedResult" in ps1
    assert "UTF8Encoding($false)" in ps1

    # Verify --install-hermes-plugin --result-file works cleanly even when sys.stdout is None (--windowed).
    import windows
    home = tmp_path / "hermes_win"
    home.mkdir()
    res_file = tmp_path / "res.json"
    orig_stdout = sys.stdout
    try:
        sys.stdout = None
        rc = windows._run_install_hermes_plugin([
            "--install-hermes-plugin", "--if-exists",
            "--hermes-home", str(home), "--result-file", str(res_file),
        ])
    finally:
        sys.stdout = orig_stdout
    assert rc == 0
    saved = json.loads(res_file.read_text(encoding="utf-8"))
    assert saved["ok"] is True and Path(saved["target"]).is_dir()


def test_control_server_defenses_ephemeral_port_413_non_ascii_auth_and_pid_guard(tmp_path):
    discovery = tmp_path / "control.json"
    srv = control_api.ControlServer(
        on_status=lambda: {"busy": False},
        on_run=lambda b: (200, {"ok": True}),
        on_stop=lambda **kw: {},
        discovery_path=discovery,
    )
    assert srv.start(enabled=True, bind="127.0.0.1", port=0, token="ascii-secret-tok")
    try:
        # port=0 must pick an OS ephemeral port instead of colliding on 9010.
        assert srv.port > 0 and srv.port != control_api.DEFAULT_PORT

        # Non-ASCII Authorization header must return 401 cleanly (no handler TypeError).
        import socket
        with socket.create_connection(("127.0.0.1", srv.port), timeout=5) as s:
            s.sendall(
                b"GET /v1/status HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                + "Authorization: Bearer 한글토큰\r\nConnection: close\r\n\r\n".encode("utf-8")
            )
            resp = s.recv(4096).decode("utf-8", errors="replace")
        assert "401" in resp.splitlines()[0]

        # Body > 64KB must be rejected with 413.
        big_payload = {"task": "x" * (control_api.MAX_BODY_BYTES + 1024)}
        code, body = _req(srv.url + "/v1/run", method="POST", token="ascii-secret-tok", payload=big_payload)
        assert code == 413 and body["ok"] is False

        # Overwrite discovery with another PID: srv.stop() must NOT delete another process's discovery file.
        discovery.write_text(json.dumps({"url": srv.url, "token": "other", "pid": os.getpid() + 99999}), encoding="utf-8")
    finally:
        srv.stop()
    assert discovery.is_file()


def test_hermes_install_bundled_plugin(tmp_path):
    home = tmp_path / "custom_hermes"
    # --if-exists semantics: skip when home absent.
    res_skip = hermes_install.install_hermes_plugin(str(home), require_existing_home=True)
    assert res_skip["ok"] is False and not home.exists()

    # Create home and install.
    home.mkdir()
    res = hermes_install.install_hermes_plugin(str(home), require_existing_home=True)
    assert res["ok"] is True
    target = Path(res["target"])
    assert (target / "plugin.yaml").is_file()
    assert (target / "__init__.py").is_file()
    ok, found = hermes_install.is_hermes_plugin_installed(str(home))
    assert ok is True and found == target


def test_panel_api_run_and_busy_rejection(monkeypatch, tmp_path):
    fake_win = types.ModuleType("win32desk")
    fake_win.Hands = type("Hands", (), {"__init__": lambda self, *a, **kw: None})
    fake_win.monitors = lambda: [{"left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True}]
    fake_cli = types.ModuleType("cli")
    fake_cli.HERE = tmp_path
    fake_cli.Run = type("Run", (), {})
    fake_cli.display_result = lambda s: s

    monkeypatch.syspath_prepend(str(ROOT / "live"))
    monkeypatch.setitem(sys.modules, "win32desk", fake_win)
    monkeypatch.setitem(sys.modules, "cli", fake_cli)
    monkeypatch.delitem(sys.modules, "panel", raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path))

    panel = importlib.import_module("panel")
    emitted = []
    evq = queue.SimpleQueue()
    args = types.SimpleNamespace(relay="127.0.0.1:9000", display=None, typing_ms=1.0, timeout=300, frames="none", machine="win", cmd="ctrl")
    client = panel.Client(args, lambda kind, **kw: emitted.append((kind, kw)), evq, loading=False)

    # Stub say() so we can drive completion deterministically without network.
    started_tasks = []
    client.say = lambda d: started_tasks.append(d)

    out1 = {}
    t1 = threading.Thread(target=lambda: out1.update(res=client._api_run({"task": "check mail", "timeout": 30})))
    t1.start()

    kind, payload = evq.get(timeout=3)
    assert kind == "api_run"
    client.event(kind, payload)
    assert started_tasks[-1]["text"] == "check mail"
    assert any(k == "external_task" and kw["text"] == "check mail" for k, kw in emitted)

    # Second concurrent API run must be rejected with 409 busy.
    out2 = {}
    t2 = threading.Thread(target=lambda: out2.update(res=client._api_run({"task": "second task", "timeout": 30})))
    t2.start()
    kind2, payload2 = evq.get(timeout=3)
    assert kind2 == "api_run"
    client.event(kind2, payload2)
    t2.join(timeout=3)
    assert out2["res"][0] == 409 and out2["res"][1]["status"] == "busy"

    # Complete the first task via _finish_external (simulating result arrival).
    client._finish_external("done", "Opened inbox", True, serial=client.serial)
    t1.join(timeout=3)
    code, body = out1["res"]
    assert code == 200 and body["ok"] is True and body["status"] == "done" and body["text"] == "Opened inbox"
    job1_id = body["job_id"]

    # Job-scoped stop for an already-finished job_id must NOT interrupt a newer active job.
    out3 = {}
    t3 = threading.Thread(target=lambda: out3.update(res=client._api_run({"task": "new task", "timeout": 30})))
    t3.start()
    kind3, payload3 = evq.get(timeout=3)
    client.event(kind3, payload3)
    job3_id = client.active_external["job_id"]

    client._api_stop(job_id=job1_id)
    sk, sp = evq.get(timeout=3)
    assert sk == "api_stop"
    client.event(sk, sp)
    assert client.active_external is not None and client.active_external["job_id"] == job3_id

    # Job-scoped stop for the active job_id DOES interrupt it.
    client._api_stop(job_id=job3_id)
    sk2, sp2 = evq.get(timeout=3)
    client.event(sk2, sp2)
    t3.join(timeout=3)
    assert out3["res"][0] == 200 and out3["res"][1]["status"] == "interrupted"

    # 503 accept timeout must cancel queued job atomically so UI never runs it later.
    before_count = len(started_tasks)
    orig_event_cls = threading.Event

    class _InstantTimeoutEvent(orig_event_cls):
        def wait(self, timeout=None):
            return False

    monkeypatch.setattr(panel.threading, "Event", _InstantTimeoutEvent)
    code503, body503 = client._api_run({"task": "should never execute", "timeout": 30})
    monkeypatch.setattr(panel.threading, "Event", orig_event_cls)
    assert code503 == 503 and body503["ok"] is False

    late_kind, late_payload = evq.get(timeout=3)
    assert late_kind == "api_run"
    client.event(late_kind, late_payload)
    assert len(started_tasks) == before_count

    # Server timeout on an active expired job in _api_job must actually call client.finish()
    # via the UI loop before clearing active_external.
    finish_calls = []
    orig_finish = client.finish
    client.finish = lambda interrupted=True: (finish_calls.append(interrupted), orig_finish(interrupted=interrupted))[1]

    out4 = {}
    t4 = threading.Thread(target=lambda: out4.update(res=client._api_run({"task": "stuck task", "timeout": 15, "wait_s": 0})))
    t4.start()
    k4, p4 = evq.get(timeout=3)
    client.event(k4, p4)
    t4.join(timeout=3)
    assert out4["res"][0] == 202
    expired_job_id = out4["res"][1]["job_id"]
    # Expire deadline past the +5s grace window.
    client.jobs[expired_job_id]["deadline"] = panel.time.monotonic() - 10.0

    poll_out = {}
    tp = threading.Thread(target=lambda: poll_out.update(res=client._api_job(expired_job_id, wait_s=0.0)))
    tp.start()
    sk_to, sp_to = evq.get(timeout=3)
    assert sk_to == "api_stop" and sp_to.get("job_id") == expired_job_id and sp_to.get("reason") == "timeout"
    client.event(sk_to, sp_to)
    tp.join(timeout=3)
    assert poll_out["res"][0] == 504
    assert poll_out["res"][1]["status"] == "timeout"
    assert len(finish_calls) == 1 and finish_calls[0] is True
    assert client.active_external is None
