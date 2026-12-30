"""Tests for the reverse multi-PC control hub (live/hub.py), Hermes multi-PC plugin, and CLI wiring."""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import os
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

    # Plaintext bind & client guard blocks 0.0.0.0 and public hosts.
    for blocked in ("0.0.0.0", "8.8.8.8", "example.com"):
        assert not hub.is_allowed_hub_host(blocked)
    for allowed in ("127.0.0.1", "localhost", "192.168.50.126", "100.123.114.88", "::1"):
        assert hub.is_allowed_hub_host(allowed)


def test_hub_security_mutual_auth_slowloris_public_block_and_mac(tmp_path):
    key = "super-secret-live-key-123456"

    # Server refuses 0.0.0.0 and public IP binds over plaintext TCP.
    with pytest.raises(ValueError):
        hub.HubServer(agent_bind="0.0.0.0", agent_port=0, live_key=key)
    with pytest.raises(ValueError):
        hub.HubServer(agent_bind="203.0.113.10", agent_port=0, live_key=key)

    srv = hub.HubServer(
        agent_bind="127.0.0.1",
        agent_port=0,
        live_key=key,
        api_port=0,
        api_token="hub-api-token",
        discovery_path=tmp_path / "control.json",
        handshake_timeout=0.6,
    )
    srv.start()
    try:
        # 1. Wrong client key rejected.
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
            on_release_session=lambda: True,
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

        # 2. Client refuses plaintext connection to public host.
        pub_client = hub.HubClient(
            get_config=lambda: {
                "hub_addr": ("203.0.113.10", 9001),
                "live_key": key,
                "device_id": "pub001",
                "device_name": "PubPC",
                "hostname": "PubPC",
                "platform": "win32",
            },
            on_status=lambda: {"busy": False, "screens": [], "selected_screen": 1, "has_session": False},
            on_run=lambda b, j, cb: (200, {"ok": True}),
            on_stop=lambda j: {"status": "stopping"},
            on_release_session=lambda: True,
            reconnect_min=0.1,
            reconnect_max=0.2,
        )
        pub_client.start()
        try:
            assert _wait_until(lambda: "non-private" in pub_client.state()["error"], timeout=3.0)
            assert pub_client.state()["connected"] is False
        finally:
            pub_client.stop()

        # 3. Pre-auth oversized line (> HANDSHAKE_MAX_LINE_BYTES) dropped immediately.
        s = socket.create_connection(("127.0.0.1", srv.agent_port), timeout=2.0)
        try:
            reader = hub._LineReader(s)
            ch = reader.recv_json(timeout=2.0)
            assert ch and ch["type"] == "challenge"
            try:
                s.sendall(b"a" * (hub.HANDSHAKE_MAX_LINE_BYTES + 256))
            except OSError:
                pass
            s.settimeout(2.0)
            try:
                assert s.recv(1024) == b""
            except (ConnectionResetError, BrokenPipeError):
                pass
        finally:
            s.close()

        # 4. Slowloris trickle (1 byte every 0.15s) killed at total handshake_timeout (0.6s).
        slow = socket.create_connection(("127.0.0.1", srv.agent_port), timeout=2.0)
        try:
            reader = hub._LineReader(slow)
            ch = reader.recv_json(timeout=2.0)
            assert ch and ch["type"] == "challenge"
            t0 = time.monotonic()
            closed = False
            for _ in range(12):
                time.sleep(0.15)
                try:
                    slow.sendall(b"{")
                except OSError:
                    closed = True
                    break
                slow.settimeout(0.05)
                try:
                    data = slow.recv(64)
                    if data == b"":
                        closed = True
                        break
                except socket.timeout:
                    pass
                except OSError:
                    closed = True
                    break
            assert closed
            assert time.monotonic() - t0 < 2.0
        finally:
            slow.close()

        # 5. Signed channel rejects replay, tampered MAC, and preserves seq on oversized send.
        a, b = socket.socketpair()
        try:
            sk = b"k" * 32
            tx = hub._SignedChannel(a, hub._LineReader(a), sk, tx_dir="c2s", rx_dir="s2c")
            rx = hub._SignedChannel(b, hub._LineReader(b), sk, tx_dir="s2c", rx_dir="c2s")
            tx.send({"type": "ping", "ts": 1})
            assert rx.recv(timeout=2.0) == {"type": "ping", "ts": 1}

            # Oversized outbound message must raise ProtocolError WITHOUT incrementing _tx_seq.
            with pytest.raises(hub.ProtocolError):
                tx.send({"type": "pad", "data": "x" * (hub.MAX_LINE_BYTES + 100)})
            tx.send({"type": "ping", "ts": 2})
            assert rx.recv(timeout=2.0) == {"type": "ping", "ts": 2}

            # Replay seq=2 manually -> ProtocolError
            body = hub._canonical_json({"type": "ping", "ts": 2})
            mac = hub._hmac_hex(sk, f"c2s:2:{body}".encode("utf-8"))
            hub._send_raw_json(a, {"seq": 2, "msg": {"type": "ping", "ts": 2}, "mac": mac})
            with pytest.raises(hub.ProtocolError):
                rx.recv(timeout=2.0)

            # Tampered MAC on seq=3 -> ProtocolError
            hub._send_raw_json(a, {"seq": 3, "msg": {"type": "ping", "ts": 3}, "mac": "0" * 64})
            with pytest.raises(hub.ProtocolError):
                rx.recv(timeout=2.0)
        finally:
            a.close()
            b.close()

        # 6. Spoofed server with wrong LIVE_KEY rejected by HubClient (mutual auth).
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
            on_release_session=lambda: True,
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


def test_hub_multi_pc_routing_release_failure_exact_match_stop_and_disconnect(monkeypatch, tmp_path):
    key = "multi-pc-secret-key-987654"
    discovery = tmp_path / "control.json"
    srv = hub.HubServer(
        agent_bind="127.0.0.1",
        agent_port=0,
        live_key=key,
        api_port=0,
        api_token="hub-bearer-token",
        discovery_path=discovery,
        heartbeat_interval=0.4,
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
            self.allow_release = True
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
            if not self.allow_release:
                return False
            self.has_session = False
            return True

    pc1 = _FakeDesktop("dev-home-01", "집PC", ["Screen 1  ·  2560 × 1440"])
    pc2 = _FakeDesktop("dev-work-02", "old-laptop", ["Screen 1  ·  1920 × 1080"])
    pc1.client.start()
    try:
        assert _wait_until(lambda: len(srv.devices_snapshot()) == 1, timeout=3.0)

        monkeypatch.delenv("FLASHCUA_CONTROL_URL", raising=False)
        monkeypatch.delenv("FLASHCUA_CONTROL_TOKEN", raising=False)
        mod = _load_plugin_module()
        ctx = _FakeCtx({"control_file": str(discovery)})
        mod.register(ctx)

        # 1. Single PC auto-routes when device is omitted.
        r1 = json.loads(ctx.tools["flashcua_run"]["handler"]({"task": "카카오톡 열어줘"}))
        assert r1["ok"] is True
        assert r1["device"] == "집PC"
        assert pc1.has_session is True

        # 2. Connect second PC; verify exact match only (no fuzzy match 'laptop' -> 'old-laptop').
        pc2.client.start()
        assert _wait_until(lambda: len(srv.devices_snapshot()) == 2, timeout=3.0)

        fuzzy = json.loads(ctx.tools["flashcua_run"]["handler"]({"task": "엑셀", "device": "laptop"}))
        assert fuzzy["ok"] is False
        assert fuzzy["http_status"] == 404

        # 3. Unknown device / job_id stop returns 404 (not 200 ok=True!).
        bad_stop = json.loads(ctx.tools["flashcua_stop"]["handler"]({"device": "없는PC"}))
        assert bad_stop["ok"] is False
        assert bad_stop["http_status"] == 404

        # Idle hub stop without device returns status="idle" without stopping idle PCs!
        idle_stop = json.loads(ctx.tools["flashcua_stop"]["handler"]({}))
        assert idle_stop["ok"] is True
        assert idle_stop["status"] == "idle"
        assert pc1.stopped_jobs == [] and pc2.stopped_jobs == []

        # 4. If previous PC fails to release its idle session, switching MUST fail with 409!
        pc1.allow_release = False
        blocked_switch = json.loads(ctx.tools["flashcua_run"]["handler"]({"task": "엑셀", "device": "old-laptop"}))
        assert blocked_switch["ok"] is False
        assert blocked_switch["http_status"] == 409
        assert pc2.has_session is False

        # Once pc1 allows release, switching succeeds cleanly.
        pc1.allow_release = True
        r2 = json.loads(ctx.tools["flashcua_run"]["handler"]({"task": "엑셀 열어줘", "device": "old-laptop"}))
        assert r2["ok"] is True
        assert r2["device"] == "old-laptop"
        assert pc1.has_session is False

        # 5. Mid-task disconnect fails hub job AND immediately triggers on_stop on desktop client!
        gate = threading.Event()
        pc2.hold_gate = gate
        disc_box = {}

        def _bg():
            disc_box["res"] = json.loads(ctx.tools["flashcua_run"]["handler"]({"task": "끊길 작업", "device": "old-laptop"}))

        t = threading.Thread(target=_bg, daemon=True)
        t.start()
        assert _wait_until(lambda: pc2.busy, timeout=3.0)
        before_stops = len(pc2.stopped_jobs)
        pc2.client.stop()
        t.join(timeout=3.0)
        assert disc_box["res"]["ok"] is False
        assert "disconnected" in disc_box["res"]["error"].lower()
        assert len(pc2.stopped_jobs) > before_stops
        gate.set()

        # 6. CLI `hermes flashcua devices` works cleanly.
        parser = argparse.ArgumentParser()
        ctx.cli["flashcua"]["setup_fn"](parser)
        ns = parser.parse_args(["devices"])
        assert ctx.cli["flashcua"]["handler_fn"](ns) == 0
    finally:
        pc1.client.stop()
        pc2.client.stop()
        srv.stop()
    assert not discovery.exists()


def test_hub_run_ack_timeout_preserves_job_and_job_done_ownership(tmp_path):
    key = "ack-timeout-secret-key"
    srv = hub.HubServer(
        agent_bind="127.0.0.1",
        agent_port=0,
        live_key=key,
        api_port=0,
        api_token="tok",
        discovery_path=tmp_path / "control.json",
        run_ack_timeout=0.5,
    )
    srv.start()

    # Custom fake client that sends job_done BEFORE run_ack (and delays run_ack past timeout).
    def _connect_raw(dev_id, name):
        s = socket.create_connection(("127.0.0.1", srv.agent_port), timeout=2.0)
        r = hub._LineReader(s)
        ch = r.recv_json(timeout=2.0)
        nonce_c = "11223344"
        k = key.encode("utf-8")
        hub._send_raw_json(s, {
            "type": "hello",
            "protocol": 1,
            "device_id": dev_id,
            "nonce": nonce_c,
            "auth": hub._client_auth_tag(k, ch["nonce"], nonce_c, dev_id),
        })
        w = r.recv_json(timeout=2.0)
        assert w["type"] == "welcome"
        sk = hub._derive_session_key(k, ch["nonce"], nonce_c, dev_id)
        chan = hub._SignedChannel(s, r, sk, tx_dir="c2s", rx_dir="s2c")
        chan.send({
            "type": "register",
            "name": name,
            "hostname": name,
            "platform": "win32",
            "screens": ["Screen 1"],
            "selected_screen": 1,
            "busy": False,
            "has_session": False,
        })
        return chan

    c1 = _connect_raw("dev-a", "PC-A")
    c2 = _connect_raw("dev-b", "PC-B")
    try:
        assert _wait_until(lambda: len(srv.devices_snapshot()) == 2, timeout=3.0)

        # Case A: PC-A completes and sends job_done WITHOUT sending run_ack -> must return 200 and keep job!
        res_box = {}

        def _call_a():
            res_box["a"] = srv._api_run({"task": "fast task", "device": "PC-A", "timeout": 30})

        ta = threading.Thread(target=_call_a, daemon=True)
        ta.start()
        msg_a = c1.recv(timeout=2.0)
        assert msg_a["type"] == "run"
        jid_a = msg_a["job_id"]
        # PC-B tries to forge job_done for PC-A's job -> MUST be ignored!
        c2.send({"type": "job_done", "job_id": jid_a, "payload": {"ok": True, "status": "done", "text": "FORGED"}})
        time.sleep(0.1)
        # Now PC-A sends real job_done (still no run_ack).
        c1.send({"type": "job_done", "job_id": jid_a, "payload": {"ok": True, "status": "done", "text": "REAL-A"}})
        ta.join(timeout=3.0)
        assert res_box["a"][0] == 200
        assert res_box["a"][1]["text"] == "REAL-A"
        jcode, jpay = srv._api_job(jid_a)
        assert jcode == 200 and jpay["text"] == "REAL-A"

        # Case B: PC-B never sends run_ack -> Hub sends stop(job_id) and keeps job queryable!
        def _call_b():
            res_box["b"] = srv._api_run({"task": "stuck ack", "device": "PC-B", "timeout": 30})

        tb = threading.Thread(target=_call_b, daemon=True)
        tb.start()
        msg_b = c2.recv(timeout=2.0)
        assert msg_b["type"] == "run"
        jid_b = msg_b["job_id"]
        tb.join(timeout=3.0)
        assert res_box["b"][0] == 503
        assert res_box["b"][1]["job_id"] == jid_b
        stop_msg = c2.recv(timeout=2.0)
        assert stop_msg["type"] == "stop" and stop_msg["job_id"] == jid_b
        # Job record still exists (not 404).
        jcode_b, _ = srv._api_job(jid_b)
        assert jcode_b == 202
    finally:
        c1.close()
        c2.close()
        srv.stop()


def test_flashcua_cli_hub_config_default_off_and_auto(tmp_path):
    cfg_path = tmp_path / "config.json"
    mgr = flashcua_cli.ServerManager(root=ROOT)
    out = []
    cli = flashcua_cli.InteractiveCLI(cfg_path, manager=mgr, output_fn=out.append)

    # Default for existing/new configs is off (0) so existing relays never fail on port+1 conflict.
    assert cli.cfg["hub_port"] == 0
    assert mgr.effective_hub_port(cli.cfg) == 0
    env_off = mgr.build_env(cli.cfg, "test-key")
    assert env_off["LIVE_HUB_PORT"] == "0"
    assert "LIVE_HUB_AUTO" not in env_off

    assert cli.handle_line("/hub auto")
    assert cli.cfg["hub_port"] == "auto"
    assert mgr.effective_hub_port(cli.cfg) == 9001
    env_auto = mgr.build_env(cli.cfg, "test-key")
    assert env_auto["LIVE_HUB_PORT"] == "9001"
    assert env_auto["LIVE_HUB_AUTO"] == "1"

    assert cli.handle_line("/hub 9055")
    assert cli.cfg["hub_port"] == 9055
    assert mgr.effective_hub_port(cli.cfg) == 9055
    env_exp = mgr.build_env(cli.cfg, "test-key")
    assert env_exp["LIVE_HUB_PORT"] == "9055"
    assert "LIVE_HUB_AUTO" not in env_exp

    assert cli.handle_line("/hub off")
    assert cli.cfg["hub_port"] == 0


def test_panel_client_hub_enabled_toggle_alias_change_reconnect_and_release(monkeypatch, tmp_path):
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
    monkeypatch.delenv("LIVE_KEY", raising=False)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "key").write_text("RUN_DIR_KEY", encoding="utf-8")
    (run_dir / "endpoint").write_text("100.123.114.88:9000\n", encoding="utf-8")
    monkeypatch.setenv("LIVE_RUN", str(run_dir))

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

    # 1. _hub_config reads matching run key WITHOUT mutating os.environ["LIVE_KEY"].
    cfg = client._hub_config()
    assert cfg["live_key"] == "RUN_DIR_KEY"
    assert "LIVE_KEY" not in os.environ

    # 2. Disabling control_enabled sets hub_addr=None and reconfigures hub_client.
    client.control_server = control_api.ControlServer(
        on_status=client._api_status, on_run=client._api_run, on_stop=client._api_stop,
        discovery_path=tmp_path / "ctrl.json",
    )
    client.event("control_config", {"enabled": False, "bind": "127.0.0.1", "port": 9010})
    assert client.control_enabled is False
    assert client._hub_config()["hub_addr"] is None
    assert len(reconf_calls) == 1

    # 3. device_name_changed updates alias & notifies hub WITHOUT interrupting active job!
    done_payloads = []
    started_box = {}
    monkeypatch.setattr(client, "say", lambda _d: None)

    def _run_call():
        started_box["res"] = client._hub_run({"task": "메모장", "timeout": 30}, "hub-job-1", done_payloads.append)

    t = threading.Thread(target=_run_call, daemon=True)
    t.start()
    kind, data = events.get(timeout=2.0)
    client.event(kind, data)
    t.join(timeout=2.0)
    assert started_box["res"][0] == 200
    assert client.active_external is not None

    conn_file = panel.connection_config_path()
    conn_file.parent.mkdir(parents=True, exist_ok=True)
    conn_file.write_text(json.dumps({"relay": "100.123.114.88:9000", "device_name": "새이름PC"}), encoding="utf-8")
    client.event("device_name_changed", {})
    assert client.device_name == "새이름PC"
    assert client.active_external is not None  # active job untouched!
    assert done_payloads == []

    # 4. hub_release_session returns False when busy!
    rel_state = {"event": threading.Event(), "ok": True}
    client.event("hub_release_session", rel_state)
    assert rel_state["event"].is_set() and rel_state["ok"] is False

    # 5. reconnect properly finishes active_external (no busy leak!).
    client.event("reconnect", {"relay": "100.123.114.88:9000"})
    assert client.active_external is None
    assert len(done_payloads) == 1
    assert done_payloads[0]["status"] == "interrupted"

    # 6. Direct single-PC _api_stop with mismatched device returns 404.
    code, payload = client._api_stop(device="다른PC")
    assert code == 404 and payload["ok"] is False

    # 7. Run-dir key loaded on first session must NOT trigger hub reconfigure on second session.
    assert panel.load_matching_run_key("100.123.114.88:9000") is True
    client.saved_key_loaded = True
    before_reconf = len(reconf_calls)
    client.apply_saved_connection(override_relay=False)
    assert len(reconf_calls) == before_reconf

    # 8. has_session remains True while worker thread is still alive even after self.run is cleared.
    gate = threading.Event()
    w = threading.Thread(target=lambda: gate.wait(timeout=5.0), daemon=True)
    w.start()
    try:
        client.run = None
        client.worker = w
        assert client._api_status()["has_session"] is True
    finally:
        gate.set()
        w.join(timeout=2.0)
    assert client._api_status()["has_session"] is False


def test_hub_r2_regressions_deadlock_unconfirmed_release_stop_during_switch_and_late_reject(tmp_path):
    key = "r2-regression-key"
    srv = hub.HubServer(
        agent_bind="127.0.0.1",
        agent_port=0,
        live_key=key,
        api_port=0,
        api_token="tok",
        discovery_path=tmp_path / "control.json",
        run_ack_timeout=0.35,
    )
    srv.start()

    def _connect_raw(dev_id, name, *, has_session=False):
        s = socket.create_connection(("127.0.0.1", srv.agent_port), timeout=2.0)
        r = hub._LineReader(s)
        ch = r.recv_json(timeout=2.0)
        nonce_c = "aabbccdd"
        k = key.encode("utf-8")
        hub._send_raw_json(s, {
            "type": "hello",
            "protocol": 1,
            "device_id": dev_id,
            "nonce": nonce_c,
            "auth": hub._client_auth_tag(k, ch["nonce"], nonce_c, dev_id),
        })
        w = r.recv_json(timeout=2.0)
        assert w["type"] == "welcome"
        sk = hub._derive_session_key(k, ch["nonce"], nonce_c, dev_id)
        chan = hub._SignedChannel(s, r, sk, tx_dir="c2s", rx_dir="s2c")
        chan.send({
            "type": "register",
            "name": name,
            "hostname": name,
            "platform": "win32",
            "screens": ["Screen 1"],
            "selected_screen": 1,
            "busy": False,
            "has_session": has_session,
        })
        return chan

    try:
        # 1. Deadlock regression: target disconnects while waiting for previous PC's release_ack.
        c1 = _connect_raw("d1", "PC1", has_session=True)
        c2 = _connect_raw("d2", "PC2", has_session=False)
        assert _wait_until(lambda: len(srv.devices_snapshot()) == 2, timeout=3.0)
        box1 = {}
        t1 = threading.Thread(target=lambda: box1.setdefault("r", srv._api_run({"task": "x", "device": "PC2", "timeout": 30})), daemon=True)
        t1.start()
        rel1 = c1.recv(timeout=2.0)
        assert rel1["type"] == "release_session"
        c2.close()
        assert _wait_until(lambda: len(srv.devices_snapshot()) == 1, timeout=3.0)
        c1.send({"type": "release_ack", "req_id": rel1["req_id"], "ok": True})
        t1.join(timeout=3.0)
        assert not t1.is_alive(), "Hub deadlocked on target disconnect during switch"
        assert box1["r"][0] == 503
        # Hub lock must be free (status responds immediately).
        assert srv._api_status()["device_count"] == 1
        c1.close()
        assert _wait_until(lambda: len(srv.devices_snapshot()) == 0, timeout=3.0)

        # 2. Unconfirmed release: previous PC drops hub socket without release_ack -> MUST return 409, never run PC2.
        c1 = _connect_raw("d1", "PC1", has_session=True)
        c2 = _connect_raw("d2", "PC2", has_session=False)
        assert _wait_until(lambda: len(srv.devices_snapshot()) == 2, timeout=3.0)
        box2 = {}
        t2 = threading.Thread(target=lambda: box2.setdefault("r", srv._api_run({"task": "y", "device": "PC2", "timeout": 30})), daemon=True)
        t2.start()
        rel2 = c1.recv(timeout=2.0)
        assert rel2["type"] == "release_session"
        c1.close()
        t2.join(timeout=3.0)
        assert box2["r"][0] == 409
        with pytest.raises(socket.timeout):
            c2.recv(timeout=0.2)
        c2.close()
        assert _wait_until(lambda: len(srv.devices_snapshot()) == 0, timeout=3.0)

        # 3. /v1/stop during reservation cancels cleanly before 'run' is ever dispatched to PC2.
        c1 = _connect_raw("d1", "PC1", has_session=True)
        c2 = _connect_raw("d2", "PC2", has_session=False)
        assert _wait_until(lambda: len(srv.devices_snapshot()) == 2, timeout=3.0)
        box3 = {}
        t3 = threading.Thread(target=lambda: box3.setdefault("r", srv._api_run({"task": "z", "device": "PC2", "timeout": 30})), daemon=True)
        t3.start()
        rel3 = c1.recv(timeout=2.0)
        assert rel3["type"] == "release_session"
        stop_code, stop_pay = srv._api_stop(device="PC2")
        assert stop_code == 200 and stop_pay["status"] == "stopped"
        c1.send({"type": "release_ack", "req_id": rel3["req_id"], "ok": True})
        t3.join(timeout=3.0)
        assert box3["r"][0] == 200 and box3["r"][1]["status"] == "interrupted"
        with pytest.raises(socket.timeout):
            c2.recv(timeout=0.2)

        # 4. Late non-200 run_ack after timeout clears busy so subsequent runs succeed (no permanent 409).
        box4 = {}
        t4 = threading.Thread(target=lambda: box4.setdefault("r", srv._api_run({"task": "late", "device": "PC2", "timeout": 30})), daemon=True)
        t4.start()
        run_msg = c2.recv(timeout=2.0)
        assert run_msg["type"] == "run"
        t4.join(timeout=3.0)
        assert box4["r"][0] == 503
        stop_after = c2.recv(timeout=2.0)
        assert stop_after["type"] == "stop" and stop_after["job_id"] == run_msg["job_id"]
        # Late rejection ack arrives after timeout.
        c2.send({
            "type": "run_ack",
            "req_id": run_msg["req_id"],
            "job_id": run_msg["job_id"],
            "code": 409,
            "payload": {"ok": False, "status": "busy", "error": "late reject"},
        })
        assert _wait_until(lambda: not srv._api_status()["busy"], timeout=2.0)
        jcode, jpay = srv._api_job(run_msg["job_id"])
        assert jcode == 200 and jpay["ok"] is False

        # Next run on PC1 succeeds (hub is NOT wedged in 409).
        box5 = {}
        t5 = threading.Thread(target=lambda: box5.setdefault("r", srv._api_run({"task": "after-recover", "device": "PC1", "timeout": 30})), daemon=True)
        t5.start()
        m5 = c1.recv(timeout=2.0)
        assert m5["type"] == "run"
        c1.send({"type": "run_ack", "req_id": m5["req_id"], "job_id": m5["job_id"], "code": 200, "payload": {"ok": True}})
        c1.send({"type": "job_done", "job_id": m5["job_id"], "payload": {"ok": True, "status": "done", "text": "recovered"}})
        t5.join(timeout=3.0)
        assert box5["r"][0] == 200 and box5["r"][1]["text"] == "recovered"

        # Stop on already-finished job returns 200 already_finished.
        fin_code, fin_pay = srv._api_stop(job_id=m5["job_id"])
        assert fin_code == 200 and fin_pay["status"] == "already_finished"

        c1.close()
        c2.close()
    finally:
        srv.stop()


def test_hub_r3_regressions_reserved_expiry_unreleased_retry_and_server_release(tmp_path):
    key = "r3-regression-key"

    def _connect_raw(port, dev_id, name, *, has_session=False):
        s = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        r = hub._LineReader(s)
        ch = r.recv_json(timeout=2.0)
        nonce_c = "1234abcd"
        k = key.encode("utf-8")
        hub._send_raw_json(s, {
            "type": "hello",
            "protocol": 1,
            "device_id": dev_id,
            "nonce": nonce_c,
            "auth": hub._client_auth_tag(k, ch["nonce"], nonce_c, dev_id),
        })
        w = r.recv_json(timeout=2.0)
        assert w["type"] == "welcome"
        sk = hub._derive_session_key(k, ch["nonce"], nonce_c, dev_id)
        chan = hub._SignedChannel(s, r, sk, tx_dir="c2s", rx_dir="s2c")
        chan.send({
            "type": "register",
            "name": name,
            "hostname": name,
            "platform": "win32",
            "screens": ["Screen 1"],
            "selected_screen": 1,
            "busy": False,
            "has_session": has_session,
        })
        return chan

    # Part A: Without server-side on_release_relay, disconnected PC with unconfirmed session blocks retry with 409;
    # and heartbeat expiry during reservation never dispatches stop/run.
    srv = hub.HubServer(
        agent_bind="127.0.0.1",
        agent_port=0,
        live_key=key,
        api_port=0,
        api_token="tok",
        discovery_path=tmp_path / "control_a.json",
        heartbeat_interval=0.2,
        heartbeat_timeout=5.0,
    )
    srv.start()
    try:
        c1 = _connect_raw(srv.agent_port, "d1", "PC1", has_session=True)
        c2 = _connect_raw(srv.agent_port, "d2", "PC2", has_session=False)
        assert _wait_until(lambda: len(srv.devices_snapshot()) == 2, timeout=3.0)

        # 1. Heartbeat expires reserved (undispatched) job while waiting for release_ack -> no stop/run sent to PC2!
        box = {}
        t = threading.Thread(target=lambda: box.setdefault("r", srv._api_run({"task": "exp", "device": "PC2", "timeout": 15})), daemon=True)
        t.start()
        rel = c1.recv(timeout=2.0)
        assert rel["type"] == "release_session"
        # Force job deadline into the past so heartbeat expires it before release_ack arrives.
        with srv._lock:
            for j in srv._jobs.values():
                if j["device_id"] == "d2" and not j["done"].is_set():
                    j["deadline"] = time.monotonic() - 20.0
        assert _wait_until(lambda: not srv._api_status()["busy"], timeout=2.0)
        c1.send({"type": "release_ack", "req_id": rel["req_id"], "ok": True})
        t.join(timeout=3.0)
        assert box["r"][0] == 200 and box["r"][1]["status"] == "timeout"
        # Verify PC2 received neither 'stop' nor 'run' (only possible 'ping').
        c2_non_ping = []
        deadline = time.monotonic() + 0.35
        while time.monotonic() < deadline:
            try:
                m = c2.recv(timeout=0.1)
                if m and m.get("type") != "ping":
                    c2_non_ping.append(m["type"])
            except socket.timeout:
                break
        assert c2_non_ping == []

        # 2. Mark PC1 has_session=True again, disconnect PC1 mid-release -> 1st AND 2nd retries MUST both return 409!
        c1.send({"type": "status_update", "has_session": True})
        assert _wait_until(lambda: any(d["device_id"] == "d1" and d["has_session"] for d in srv.devices_snapshot()), timeout=2.0)
        box2 = {}
        t2 = threading.Thread(target=lambda: box2.setdefault("r", srv._api_run({"task": "r1", "device": "PC2", "timeout": 15})), daemon=True)
        t2.start()
        rel2 = None
        dl2 = time.monotonic() + 2.0
        while time.monotonic() < dl2:
            m = c1.recv(timeout=0.5)
            if m and m.get("type") != "ping":
                rel2 = m
                break
        assert rel2 is not None and rel2["type"] == "release_session"
        c1.close()
        t2.join(timeout=3.0)
        assert box2["r"][0] == 409
        # Immediate retry must STILL return 409 (unconfirmed disconnected session cannot be bypassed!).
        code_retry, _ = srv._api_run({"task": "r2", "device": "PC2", "timeout": 15})
        assert code_retry == 409
        c2.close()
    finally:
        srv.stop()

    # Part B: With server-side on_release_relay callback (as wired in live/server.py),
    # server-confirmed relay teardown allows PC2 to run cleanly after PC1 drops.
    relay_closed = []
    srv_b = hub.HubServer(
        agent_bind="127.0.0.1",
        agent_port=0,
        live_key=key,
        api_port=0,
        api_token="tok",
        discovery_path=tmp_path / "control_b.json",
        on_release_relay=lambda: (relay_closed.append(1) or True),
    )
    srv_b.start()
    try:
        c1 = _connect_raw(srv_b.agent_port, "d1", "PC1", has_session=True)
        c2 = _connect_raw(srv_b.agent_port, "d2", "PC2", has_session=False)
        assert _wait_until(lambda: len(srv_b.devices_snapshot()) == 2, timeout=3.0)
        c1.close()
        assert _wait_until(lambda: len(srv_b.devices_snapshot()) == 1, timeout=3.0)
        box_b = {}
        tb = threading.Thread(target=lambda: box_b.setdefault("r", srv_b._api_run({"task": "ok", "device": "PC2", "timeout": 15})), daemon=True)
        tb.start()
        mb = c2.recv(timeout=2.0)
        assert mb["type"] == "run"
        c2.send({"type": "run_ack", "req_id": mb["req_id"], "job_id": mb["job_id"], "code": 200, "payload": {"ok": True}})
        c2.send({"type": "job_done", "job_id": mb["job_id"], "payload": {"ok": True, "status": "done", "text": "switched"}})
        tb.join(timeout=3.0)
        assert len(relay_closed) >= 1
        assert box_b["r"][0] == 200 and box_b["r"][1]["text"] == "switched"
        c2.close()
    finally:
        srv_b.stop()

    # Part C: Cancelled run + replacement run + release_ack(ok=False) MUST NEVER call on_release_relay;
    # connected device explicit ok=False MUST return 409 without calling on_release_relay;
    # target.has_session=True clears stale disconnected records without calling on_release_relay.
    callback_calls = []
    epoch_state = {"val": 1}

    def _epoch_close(expected_epoch=None):
        callback_calls.append(expected_epoch)
        return expected_epoch is None or expected_epoch == epoch_state["val"]

    srv_c = hub.HubServer(
        agent_bind="127.0.0.1",
        agent_port=0,
        live_key=key,
        api_port=0,
        api_token="tok",
        discovery_path=tmp_path / "control_c.json",
        on_release_relay=_epoch_close,
        get_relay_epoch=lambda: epoch_state["val"],
    )
    srv_c.start()
    try:
        c1 = _connect_raw(srv_c.agent_port, "d1", "PC1", has_session=True)
        c2 = _connect_raw(srv_c.agent_port, "d2", "PC2", has_session=False)
        assert _wait_until(lambda: len(srv_c.devices_snapshot()) == 2, timeout=3.0)

        # 1. Explicit release_ack(ok=False) from connected PC1 returns 409 WITHOUT calling on_release_relay.
        box_ref = {}
        t_ref = threading.Thread(target=lambda: box_ref.setdefault("r", srv_c._api_run({"task": "t", "device": "PC2", "timeout": 15})), daemon=True)
        t_ref.start()
        rel_ref = c1.recv(timeout=2.0)
        assert rel_ref["type"] == "release_session"
        c1.send({"type": "release_ack", "req_id": rel_ref["req_id"], "ok": False})
        t_ref.join(timeout=3.0)
        assert box_ref["r"][0] == 409
        assert callback_calls == []

        # 2. Cancelled PC2 run + replacement PC1 run + late release_ack(ok=False) MUST NOT call on_release_relay!
        box_first = {}
        t_first = threading.Thread(target=lambda: box_first.setdefault("r", srv_c._api_run({"task": "first", "device": "PC2", "timeout": 15})), daemon=True)
        t_first.start()
        rel_first = c1.recv(timeout=2.0)
        assert rel_first["type"] == "release_session"
        stop_c, stop_p = srv_c._api_stop(device="PC2")
        assert stop_c == 200 and stop_p["status"] == "stopped"

        # Start replacement run on PC1 (simulating epoch=2).
        epoch_state["val"] = 2
        box_sec = {}
        t_sec = threading.Thread(target=lambda: box_sec.setdefault("r", srv_c._api_run({"task": "second", "device": "PC1", "timeout": 15, "wait_s": 0.1})), daemon=True)
        t_sec.start()
        m_sec = c1.recv(timeout=2.0)
        assert m_sec["type"] == "run"
        c1.send({"type": "run_ack", "req_id": m_sec["req_id"], "job_id": m_sec["job_id"], "code": 200, "payload": {"ok": True}})
        t_sec.join(timeout=3.0)
        assert box_sec["r"][0] == 202

        # Now PC1 replies ok=False to the earlier cancelled release_session -> MUST NOT touch replacement session!
        c1.send({"type": "release_ack", "req_id": rel_first["req_id"], "ok": False})
        t_first.join(timeout=3.0)
        assert box_first["r"][0] == 200 and box_first["r"][1]["status"] == "interrupted"
        assert callback_calls == []

        c1.send({"type": "job_done", "job_id": m_sec["job_id"], "payload": {"ok": True, "status": "done", "text": "ok"}})
        assert _wait_until(lambda: not srv_c._api_status()["busy"], timeout=2.0)

        # 3. Stale disconnected PC1 + target PC2 already having has_session=True clears stale record without closing PC2!
        c2.send({"type": "status_update", "has_session": True})
        assert _wait_until(lambda: any(d["device_id"] == "d2" and d["has_session"] for d in srv_c.devices_snapshot()), timeout=2.0)
        c1.close()
        assert _wait_until(lambda: len(srv_c.devices_snapshot()) == 1, timeout=3.0)
        box_own = {}
        t_own = threading.Thread(target=lambda: box_own.setdefault("r", srv_c._api_run({"task": "own", "device": "PC2", "timeout": 15})), daemon=True)
        t_own.start()
        m_own = c2.recv(timeout=2.0)
        assert m_own["type"] == "run"
        c2.send({"type": "run_ack", "req_id": m_own["req_id"], "job_id": m_own["job_id"], "code": 200, "payload": {"ok": True}})
        c2.send({"type": "job_done", "job_id": m_own["job_id"], "payload": {"ok": True, "status": "done", "text": "kept"}})
        t_own.join(timeout=3.0)
        assert box_own["r"][0] == 200 and box_own["r"][1]["text"] == "kept"
        assert callback_calls == []
        c2.close()
    finally:
        srv_c.stop()

    # Part D: Two-phase epoch-bound begin/wait release:
    # - initial_epoch=0 followed by replacement_epoch=1 must NOT close the replacement session.
    # - per-session closed_ok=False must remain 409 on retry.
    rec_state = {"epoch": 0, "closed_epochs": [], "records": {}}

    def _begin_rel(expected_epoch: int):
        cur = rec_state["epoch"]
        if expected_epoch == 0:
            return ("ok", None) if cur == 0 else ("mismatch", None)
        rec = rec_state["records"].get(expected_epoch)
        if rec is None:
            return ("ok", None) if cur == 0 else ("mismatch", None)
        if rec["closed_ev"].is_set():
            return ("ok" if rec["closed_ok"] else "failed", None)
        if cur != expected_epoch:
            return ("mismatch", None)
        rec_state["closed_epochs"].append(expected_epoch)
        return ("wait", rec)

    def _wait_rel(rec):
        if not rec["closed_ev"].wait(timeout=1.0):
            return False
        return bool(rec["closed_ok"])

    srv_d = hub.HubServer(
        agent_bind="127.0.0.1",
        agent_port=0,
        live_key=key,
        api_port=0,
        api_token="tok",
        discovery_path=tmp_path / "control_d.json",
        get_relay_epoch=lambda: rec_state["epoch"],
        begin_release_relay=_begin_rel,
        wait_release_relay=_wait_rel,
    )
    srv_d.start()
    try:
        c1 = _connect_raw(srv_d.agent_port, "d1", "PC1", has_session=True)
        c2 = _connect_raw(srv_d.agent_port, "d2", "PC2", has_session=False)
        assert _wait_until(lambda: len(srv_d.devices_snapshot()) == 2, timeout=3.0)

        # 1. initial_epoch=0, then replacement_epoch=1 opens before PC1 drops -> MUST NOT close epoch 1 (returns 409).
        box_d1 = {}
        td1 = threading.Thread(target=lambda: box_d1.setdefault("r", srv_d._api_run({"task": "d1", "device": "PC2", "timeout": 15})), daemon=True)
        td1.start()
        rel_d1 = c1.recv(timeout=2.0)
        assert rel_d1["type"] == "release_session"
        rec_state["epoch"] = 1
        rec_state["records"][1] = {"closed_ev": threading.Event(), "closed_ok": False}
        c1.close()
        td1.join(timeout=3.0)
        assert box_d1["r"][0] == 409
        assert rec_state["closed_epochs"] == []

        # 2. Failed link.close() (closed_ok=False) on epoch 1 clears active session (epoch->0);
        #    retry MUST still query epoch 1's failed record and return 409 (not ok on epoch 0)!
        with srv_d._lock:
            srv_d._unreleased_relay_devices.clear()
        c1_retry = _connect_raw(srv_d.agent_port, "d3", "PC3", has_session=True)
        assert _wait_until(lambda: len(srv_d.devices_snapshot()) == 2, timeout=3.0)
        rec_state["epoch"] = 1
        rec_state["records"][1] = {"closed_ev": threading.Event(), "closed_ok": False}
        box_fail = {}
        t_fail = threading.Thread(target=lambda: box_fail.setdefault("r", srv_d._api_run({"task": "f1", "device": "PC2", "timeout": 15})), daemon=True)
        t_fail.start()
        rel_f = c1_retry.recv(timeout=2.0)
        assert rel_f["type"] == "release_session"
        # Simulate link.close() failing and clearing active session (epoch -> 0).
        rec_state["records"][1]["closed_ok"] = False
        rec_state["records"][1]["closed_ev"].set()
        rec_state["epoch"] = 0
        c1_retry.close()
        t_fail.join(timeout=3.0)
        assert box_fail["r"][0] == 409

        # Retry now sees active epoch=0, yet MUST still query stored failed epoch=1 -> 409!
        code_d2, _ = srv_d._api_run({"task": "d2", "device": "PC2", "timeout": 15})
        assert code_d2 == 409

        # 3. Same device_id reconnects with has_session=True on epoch 2 after epoch 1 closed ok:
        #    both epoch 1 and epoch 2 must be verified (must NOT skip epoch 2!).
        with srv_d._lock:
            srv_d._unreleased_relay_devices.clear()
        rec_state["closed_epochs"].clear()
        rec_state["epoch"] = 1
        rec_state["records"][1] = {"closed_ev": threading.Event(), "closed_ok": True}
        c_same = _connect_raw(srv_d.agent_port, "d-same", "PCSame", has_session=True)
        assert _wait_until(lambda: len(srv_d.devices_snapshot()) == 2, timeout=3.0)
        c_same.close()
        assert _wait_until(lambda: len(srv_d.devices_snapshot()) == 1, timeout=3.0)
        rec_state["records"][1]["closed_ev"].set()

        # Reconnect same device_id with active epoch=2, then disconnect without closing epoch 2!
        rec_state["epoch"] = 2
        ev2 = threading.Event()
        rec_state["records"][2] = {"closed_ev": ev2, "closed_ok": True}
        c_same2 = _connect_raw(srv_d.agent_port, "d-same", "PCSame", has_session=True)
        assert _wait_until(lambda: len(srv_d.devices_snapshot()) == 2, timeout=3.0)
        c_same2.close()
        assert _wait_until(lambda: len(srv_d.devices_snapshot()) == 1, timeout=3.0)

        # Next PC2 run must check epoch 2 too (ev2 is not set yet -> times out waiting -> 409, epoch 2 requested!).
        code_d3, _ = srv_d._api_run({"task": "d3", "device": "PC2", "timeout": 15})
        assert code_d3 == 409
        assert 2 in rec_state["closed_epochs"]
        c2.close()
    finally:
        srv_d.stop()
