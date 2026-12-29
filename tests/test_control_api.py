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

    # Network-agnostic bind validation accepts LAN, WireGuard, Tailscale, public, 0.0.0.0, IPv6.
    for valid_ip in ("127.0.0.1", "192.168.1.50", "10.0.0.2", "100.64.0.1", "203.0.113.10", "0.0.0.0", "::1"):
        assert control_api.validate_bind_host(valid_ip) == valid_ip
    assert control_api.validate_bind_host("not-an-ip") == "127.0.0.1"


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
