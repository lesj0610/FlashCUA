"""Tests for the reverse multi-PC control hub (live/hub.py), Hermes multi-PC plugin, and CLI wiring."""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import queue
import socket
import sys
import threading
import time
import types

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "live"))
import control_api
import flashcua_cli
import hub


def _load_plugin_module():
    path = ROOT / "hermes_plugin" / "flashcua" / "__init__.py"
    spec = importlib.util.spec_from_file_location("flashcua_hermes_plugin_hub_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeCtx:
    def __init__(self, config=None):
        self.config = dict(config or {})
        self.tools = {}
        self.cli = {}

    def get_config(self, key, default=None):
        return self.config.get(key, default)

    def set_config(self, key, value):
        self.config[key] = value

    def register_tool(self, *, name, toolset, schema, handler, **kwargs):
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler, **kwargs}

    def register_cli_command(self, *, name, help, setup_fn, handler_fn=None, **kwargs):
        self.cli[name] = {"help": help, "setup_fn": setup_fn, "handler_fn": handler_fn}


def _wait_until(pred, timeout=5.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return False


def test_parse_and_derive_hub_address():
    assert hub.parse_host_port("100.123.114.88:9000") == ("100.123.114.88", 9000)
    assert hub.parse_host_port("http://192.168.1.10:9000/") == ("192.168.1.10", 9000)
    assert hub.parse_host_port("[::1]:9000") == ("::1", 9000)
    assert hub.parse_host_port("::1:9000") is None
    assert hub.parse_host_port("hostonly") is None
    assert hub.parse_host_port("host:0") is None
    assert hub.parse_host_port("host:70000") is None

    assert hub.derive_hub_address("100.123.114.88:9000") == ("100.123.114.88", 9001)
    assert hub.derive_hub_address("100.123.114.88:65535") is None
    assert hub.derive_hub_address("100.123.114.88:9000", "off") is None
    assert hub.derive_hub_address("100.123.114.88:9000", "disabled") is None
    assert hub.derive_hub_address("100.123.114.88:9000", "10.0.0.5:9444") == ("10.0.0.5", 9444)


def test_hub_security_mutual_auth_mac_tamper_and_oversized_line(tmp_path):
    key = "super-secret-live-key-123456"
    srv = hub.HubServer(
        agent_bind="127.0.0.1",
        agent_port=0,
        live_key=key,
        api_port=0,
        api_token="hub-api-token",
        discovery_path=tmp_path / "control.json",
    )
    srv.start()
    try:
        # 1. Wrong client key must be rejected.
        bad_client = hub.HubClient(
            get_config=lambda: {
                "hub_addr": ("127.0.0.1", srv.agent_port),
                "live_key": "wrong-key",
                "device_id": "bad001",
                "device_name": "BadPC",
                "hostname": "BadPC",
                "platform": "win32",
            },
            on_status=lambda: {"busy": False, "screens": [], "selected_screen": 1, "has_session": False},
            on_run=lambda b, j, cb: (200, {"ok": True}),
            on_stop=lambda j: {"status": "stopping"},
            on_release_session=lambda: None,
            reconnect_min=0.1,
            reconnect_max=0.2,
        )
        bad_client.start()
        try:
            assert _wait_until(lambda: "unauthorized" in bad_client.state()["error"], timeout=3.0)
            assert bad_client.state()["connected"] is False
            assert srv.devices_snapshot() == []
        finally:
            bad_client.stop()

        # 2. Oversized line without newline must be dropped cleanly without hanging or crashing.
        s = socket.create_connection(("127.0.0.1", srv.agent_port), timeout=2.0)
        try:
            reader = hub._LineReader(s)
            ch = reader.recv_json(timeout=2.0)
            assert ch and ch["type"] == "challenge"
            try:
                s.sendall(b"a" * (hub.MAX_LINE_BYTES + 1024))
            except OSError:
                pass
            s.settimeout(2.0)
            try:
                assert s.recv(1024) == b""
            except (ConnectionResetError, BrokenPipeError):
                pass
        finally:
            s.close()

        # 3. Signed channel rejects tampered MAC and out-of-order / replayed sequence numbers.
        a, b = socket.socketpair()
        try:
            sk = b"k" * 32
            tx = hub._SignedChannel(a, hub._LineReader(a), sk, tx_dir="c2s", rx_dir="s2c")
            rx = hub._SignedChannel(b, hub._LineReader(b), sk, tx_dir="s2c", rx_dir="c2s")
            tx.send({"type": "ping", "ts": 1})
            assert rx.recv(timeout=2.0) == {"type": "ping", "ts": 1}

            # Replay seq=1 manually -> must raise ProtocolError
            body = hub._canonical_json({"type": "ping", "ts": 1})
            mac = hub._hmac_hex(sk, f"c2s:1:{body}".encode("utf-8"))
            hub._send_raw_json(a, {"seq": 1, "msg": {"type": "ping", "ts": 1}, "mac": mac})
            with pytest.raises(hub.ProtocolError):
                rx.recv(timeout=2.0)

            # Tampered MAC on seq=2 -> must raise ProtocolError
            hub._send_raw_json(a, {"seq": 2, "msg": {"type": "ping", "ts": 2}, "mac": "0" * 64})
            with pytest.raises(hub.ProtocolError):
                rx.recv(timeout=2.0)
        finally:
            a.close()
            b.close()

        # 4. Spoofed server with wrong LIVE_KEY must be rejected by HubClient (mutual auth).
        spoof_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        spoof_sock.bind(("127.0.0.1", 0))
        spoof_sock.listen(4)
        spoof_port = spoof_sock.getsockname()[1]
        spoof_stop = threading.Event()

        def _spoof():
            spoof_sock.settimeout(0.5)
            while not spoof_stop.is_set():
                try:
                    c, _ = spoof_sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    r = hub._LineReader(c)
                    hub._send_raw_json(c, {"type": "challenge", "protocol": 1, "nonce": "abcd1234"})
                    hello = r.recv_json(timeout=2.0)
                    if hello:
                        hub._send_raw_json(c, {
                            "type": "welcome",
                            "protocol": 1,
                            "device_id": hello["device_id"],
                            "name": hello["name"],
                            "auth": "f" * 64,
                        })
                except Exception:
                    pass
                finally:
                    c.close()

        st = threading.Thread(target=_spoof, daemon=True)
        st.start()
        hc = hub.HubClient(
            get_config=lambda: {
                "hub_addr": ("127.0.0.1", spoof_port),
                "live_key": key,
                "device_id": "good001",
                "device_name": "GoodPC",
                "hostname": "GoodPC",
                "platform": "win32",
            },
            on_status=lambda: {"busy": False, "screens": [], "selected_screen": 1, "has_session": False},
            on_run=lambda b, j, cb: (200, {"ok": True}),
            on_stop=lambda j: {"status": "stopping"},
            on_release_session=lambda: None,
            reconnect_min=0.1,
            reconnect_max=0.2,
        )
        hc.start()
        try:
            assert _wait_until(lambda: "authentication failed" in hc.state()["error"], timeout=3.0)
            assert hc.state()["connected"] is False
        finally:
            hc.stop()
            spoof_stop.set()
            spoof_sock.close()
            st.join(timeout=2.0)
    finally:
        srv.stop()


def test_hub_multi_pc_routing_session_release_stop_and_disconnect(monkeypatch, tmp_path):
    key = "multi-pc-secret-key-987654"
    discovery = tmp_path / "control.json"
    srv = hub.HubServer(
        agent_bind="127.0.0.1",
        agent_port=0,
        live_key=key,
        api_port=0,
        api_token="hub-bearer-token",
        discovery_path=discovery,
        heartbeat_interval=0.5,
        heartbeat_timeout=2.0,
    )
    srv.start()

    class _FakeDesktop:
        def __init__(self, dev_id, name, screens):
            self.dev_id = dev_id
            self.name = name
            self.screens = screens
            self.busy = False
            self.has_session = False
            self.released_count = 0
            self.stopped_jobs = []
            self.active_cb = None
            self.active_jid = None
            self.hold_gate = None
            self.client = hub.HubClient(
                get_config=lambda: {
                    "hub_addr": ("127.0.0.1", srv.agent_port),
                    "live_key": key,
                    "device_id": self.dev_id,
                    "device_name": self.name,
                    "hostname": self.name,
                    "platform": "win32",
                },
                on_status=lambda: {
                    "busy": self.busy,
                    "screens": self.screens,
                    "selected_screen": 1,
                    "has_session": self.has_session,
                },
                on_run=self._on_run,
                on_stop=self._on_stop,
                on_release_session=self._on_release,
                reconnect_min=0.1,
                reconnect_max=0.2,
            )

        def _on_run(self, payload, job_id, on_done):
            if self.busy:
                return 409, {"ok": False, "status": "busy", "error": "busy"}
            self.busy = True
            self.has_session = True
            self.active_cb = on_done
            self.active_jid = job_id
            gate = self.hold_gate

            def _worker():
                if gate is not None:
                    gate.wait(timeout=5.0)
                cb = self.active_cb
                if cb is not None and self.active_jid == job_id:
                    self.busy = False
                    self.active_cb = None
                    self.active_jid = None
                    cb({"ok": True, "job_id": job_id, "status": "done", "text": f"{self.name}: {payload['task']}"})

            threading.Thread(target=_worker, daemon=True).start()
            return 200, {"ok": True, "job_id": job_id, "status": "running"}

        def _on_stop(self, job_id):
            self.stopped_jobs.append(job_id)
            cb = self.active_cb
            jid = self.active_jid
            self.busy = False
            self.active_cb = None
            self.active_jid = None
            if cb is not None and jid is not None:
                cb({"ok": False, "job_id": jid, "status": "interrupted", "text": "Stopped via hub"})
            return {"status": "stopping"}

        def _on_release(self):
            self.released_count += 1
            self.has_session = False

    pc1 = _FakeDesktop("dev-home-01", "집PC", ["Screen 1  ·  2560 × 1440"])
    pc2 = _FakeDesktop("dev-work-02", "회사노트북", ["Screen 1  ·  1920 × 1080", "Screen 2  ·  1920 × 1080"])
    pc1.client.start()
    try:
        assert _wait_until(lambda: len(srv.devices_snapshot()) == 1, timeout=3.0)

        # Wire the REAL Hermes plugin via auto-discovered control.json!
        monkeypatch.delenv("FLASHCUA_CONTROL_URL", raising=False)
        monkeypatch.delenv("FLASHCUA_CONTROL_TOKEN", raising=False)
        mod = _load_plugin_module()
        ctx = _FakeCtx({"control_file": str(discovery)})
        mod.register(ctx)

        # 1. With 1 PC connected, omitting 'device' auto-routes to 집PC.
        r1 = json.loads(ctx.tools["flashcua_run"]["handler"]({"task": "카카오톡 열어줘"}))
        assert r1["ok"] is True
        assert r1["device"] == "집PC"
        assert r1["text"] == "집PC: 카카오톡 열어줘"
        assert pc1.has_session is True

        # 2. Connect second PC; status lists both PCs.
        pc2.client.start()
        assert _wait_until(lambda: len(srv.devices_snapshot()) == 2, timeout=3.0)

        st = json.loads(ctx.tools["flashcua_status"]["handler"]({}))
        assert st["ok"] is True
        assert st["mode"] == "hub"
        assert st["device_count"] == 2
        assert {d["name"] for d in st["devices"]} == {"집PC", "회사노트북"}

        # 3. With 2 PCs connected, omitting 'device' must refuse (400) and return device list.
        amb = json.loads(ctx.tools["flashcua_run"]["handler"]({"task": "엑셀 열어줘"}))
        assert amb["ok"] is False
        assert amb["http_status"] == 400
        assert len(amb["devices"]) == 2

        # 4. Targeting 회사노트북 releases 집PC's idle warm session first, then runs on 회사노트북!
        r2 = json.loads(ctx.tools["flashcua_run"]["handler"]({"task": "엑셀 열어줘", "device": "회사노트북"}))
        assert r2["ok"] is True
        assert r2["device"] == "회사노트북"
        assert r2["text"] == "회사노트북: 엑셀 열어줘"
        assert pc1.released_count == 1
        assert pc1.has_session is False

        # 5. While 회사노트북 is busy, 집PC gets 409 Conflict; unsolicited status_update(busy=False) cannot clear active job; stop works!
        gate = threading.Event()
        pc2.hold_gate = gate
        result_box = {}

        def _bg_run():
            result_box["res"] = json.loads(ctx.tools["flashcua_run"]["handler"]({"task": "긴 작업", "device": "회사노트북"}))

        t = threading.Thread(target=_bg_run, daemon=True)
        t.start()
        assert _wait_until(lambda: pc2.busy, timeout=3.0)

        # Unsolicited status_update(busy=False) while active_job_id is set must not clear busy.
        pc2.busy = False
        pc2.client.notify_status()
        time.sleep(0.1)
        pc2.busy = True
        conflict = json.loads(ctx.tools["flashcua_run"]["handler"]({"task": "동시 요청", "device": "집PC"}))
        assert conflict["ok"] is False
        assert conflict["http_status"] == 409

        # Stop 회사노트북 cleanly while task is blocked on gate.
        stop_res = json.loads(ctx.tools["flashcua_stop"]["handler"]({"device": "회사노트북"}))
        assert stop_res["ok"] is True
        t.join(timeout=3.0)
        assert result_box["res"]["status"] == "interrupted"
        gate.set()

        # 6. Mid-task disconnect of 회사노트북 must fail the job immediately instead of hanging.
        gate2 = threading.Event()
        pc2.hold_gate = gate2
        disc_box = {}

        def _bg_run2():
            disc_box["res"] = json.loads(ctx.tools["flashcua_run"]["handler"]({"task": "끊길 작업", "device": "회사노트북"}))

        t2 = threading.Thread(target=_bg_run2, daemon=True)
        t2.start()
        assert _wait_until(lambda: pc2.busy, timeout=3.0)
        pc2.client.stop()
        t2.join(timeout=3.0)
        assert disc_box["res"]["ok"] is False
        assert "disconnected" in disc_box["res"]["error"].lower()
        gate2.set()

        # 7. CLI `hermes flashcua devices` works cleanly.
        parser = argparse.ArgumentParser()
        ctx.cli["flashcua"]["setup_fn"](parser)
        ns = parser.parse_args(["devices"])
        assert ctx.cli["flashcua"]["handler_fn"](ns) == 0
    finally:
        pc1.client.stop()
        pc2.client.stop()
        srv.stop()
    assert not discovery.exists()


def test_flashcua_cli_hub_config_and_env(tmp_path):
    cfg_path = tmp_path / "config.json"
    mgr = flashcua_cli.ServerManager(root=ROOT)
    out = []
    cli = flashcua_cli.InteractiveCLI(cfg_path, manager=mgr, output_fn=out.append)

    assert mgr.effective_hub_port(cli.cfg) == 9001
    env = mgr.build_env(cli.cfg, "test-key")
    assert env["LIVE_HUB_PORT"] == "9001"
    assert env["LIVE_HUB_BIND"] == "127.0.0.1"
    assert env["LIVE_HUB_API_PORT"] == "9010"

    assert cli.handle_line("/hub off")
    assert cli.cfg["hub_port"] == 0
    assert mgr.effective_hub_port(cli.cfg) == 0
    assert mgr.build_env(cli.cfg, "test-key")["LIVE_HUB_PORT"] == "0"

    assert cli.handle_line("/hub 9055")
    assert cli.cfg["hub_port"] == 9055
    assert mgr.effective_hub_port(cli.cfg) == 9055

    assert cli.handle_line("/hub auto")
    assert cli.cfg["hub_port"] is None
    assert mgr.effective_hub_port(cli.cfg) == 9001


def test_panel_client_hub_callbacks_and_no_spurious_reconfigure(monkeypatch, tmp_path):
    import importlib

    fake_win = types.ModuleType("win32desk")
    fake_win.Hands = type("Hands", (), {"__init__": lambda self, *a, **kw: None})
    fake_win.monitors = lambda: [{"left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True}]
    fake_cli = types.ModuleType("cli")
    fake_cli.HERE = tmp_path
    fake_cli.Run = type("Run", (), {})
    fake_cli.endpoint = lambda a: a.relay
    monkeypatch.setitem(sys.modules, "win32desk", fake_win)
    monkeypatch.setitem(sys.modules, "cli", fake_cli)
    monkeypatch.delitem(sys.modules, "panel", raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    panel = importlib.import_module("panel")
    args = types.SimpleNamespace(
        relay="100.123.114.88:9000",
        display=None,
        timeout=300.0,
        size="1280x736",
        cmd="ctrl",
        typing_ms=1.0,
        machine="windows",
        frames="none",
    )
    emitted = []
    events = queue.SimpleQueue()
    client = panel.Client(args, lambda k, **d: emitted.append((k, d)), events, loading=False)

    reconf_calls = []
    notify_calls = []

    class _FakeHubClient:
        def reconfigure(self):
            reconf_calls.append(1)

        def notify_status(self):
            notify_calls.append(1)

        def state(self):
            return {"connected": True, "endpoint": "100.123.114.88:9001", "error": ""}

    client.hub_client = _FakeHubClient()

    # Calling apply_saved_connection with unchanged relay/key must NOT drop the hub socket.
    client.apply_saved_connection(override_relay=False)
    assert reconf_calls == []

    # Changing device_name only notifies status without dropping the socket.
    conn_file = panel.connection_config_path()
    conn_file.parent.mkdir(parents=True, exist_ok=True)
    conn_file.write_text(json.dumps({"relay": "100.123.114.88:9000", "device_name": "테스트PC"}), encoding="utf-8")
    client.apply_saved_connection(override_relay=False)
    assert client.device_name == "테스트PC"
    assert reconf_calls == []
    assert len(notify_calls) == 1

    # _hub_run queues api_run and invokes on_complete when _finish_external fires.
    done_payloads = []
    started_box = {}

    def _run_call():
        started_box["res"] = client._hub_run({"task": "메모장 열어줘", "timeout": 30}, "hub-job-1", done_payloads.append)

    t = threading.Thread(target=_run_call, daemon=True)
    t.start()
    kind, data = events.get(timeout=2.0)
    assert kind == "api_run"
    # Accept without actually launching a real QUIC session
    monkeypatch.setattr(client, "say", lambda _d: None)
    client.event(kind, data)
    t.join(timeout=2.0)
    assert started_box["res"][0] == 200
    client._finish_external("done", "완료됨", True)
    assert len(done_payloads) == 1
    assert done_payloads[0]["ok"] is True
    assert done_payloads[0]["job_id"] == "hub-job-1"
    assert done_payloads[0]["device"] == "테스트PC"
