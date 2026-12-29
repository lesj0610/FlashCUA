"""Tests for the official native Hermes Agent plugin (hermes_plugin/flashcua)."""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "live"))
import control_api


def _load_plugin_module():
    path = ROOT / "hermes_plugin" / "flashcua" / "__init__.py"
    spec = importlib.util.spec_from_file_location("flashcua_hermes_plugin", path)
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


def test_plugin_auto_discovers_local_control_json_and_runs_tools(monkeypatch, tmp_path):
    mod = _load_plugin_module()
    discovery = tmp_path / "control.json"
    srv = control_api.ControlServer(
        on_status=lambda: {"busy": False, "relay": "127.0.0.1:9000", "screens": ["Screen 1"], "selected_screen": 1},
        on_run=lambda b: (200, {"ok": True, "status": "done", "text": "clicked " + b["task"], "elapsed_s": 0.2}),
        on_stop=lambda: {"status": "stopping"},
        discovery_path=discovery,
    )
    assert srv.start(enabled=True, bind="127.0.0.1", port=0, token="local-auto-token")
    try:
        monkeypatch.delenv("FLASHCUA_CONTROL_URL", raising=False)
        monkeypatch.delenv("FLASHCUA_CONTROL_TOKEN", raising=False)
        ctx = _FakeCtx({"control_file": str(discovery)})
        mod.register(ctx)

        assert set(ctx.tools.keys()) == {"flashcua_run", "flashcua_status", "flashcua_stop"}
        assert "flashcua" in ctx.cli

        st = json.loads(ctx.tools["flashcua_status"]["handler"]({}))
        assert st["ok"] is True and st["busy"] is False and st["endpoint"] == srv.url

        run_res = json.loads(ctx.tools["flashcua_run"]["handler"]({"task": "save file", "timeout": 45}))
        assert run_res["ok"] is True and run_res["text"] == "clicked save file"

        stop_res = json.loads(ctx.tools["flashcua_stop"]["handler"]({}))
        assert stop_res["ok"] is True and stop_res["status"] == "stopping"
    finally:
        srv.stop()


def test_plugin_remote_config_and_cli_connect_reset(monkeypatch, tmp_path):
    mod = _load_plugin_module()
    discovery = tmp_path / "control.json"
    srv = control_api.ControlServer(
        on_status=lambda: {"busy": False, "relay": "remote:9000", "screens": ["Screen 1", "Screen 2"], "selected_screen": 1},
        on_run=lambda b: (200, {"ok": True, "status": "done", "text": "ok", "elapsed_s": 0.1}),
        on_stop=lambda: {"status": "stopping"},
        discovery_path=discovery,
    )
    assert srv.start(enabled=True, bind="127.0.0.1", port=0, token="remote-secret")
    try:
        ctx = _FakeCtx({})
        mod.register(ctx)

        parser = argparse.ArgumentParser()
        ctx.cli["flashcua"]["setup_fn"](parser)

        # CLI connect saves arbitrary remote URL + token and verifies live status.
        ns = parser.parse_args(["connect", srv.url, "--token", "remote-secret"])
        rc = ctx.cli["flashcua"]["handler_fn"](ns)
        assert rc == 0
        assert ctx.config["url"] == srv.url
        assert ctx.config["token"] == "remote-secret"

        # CLI reset clears remote URL/token cleanly.
        ns_reset = parser.parse_args(["reset"])
        assert ctx.cli["flashcua"]["handler_fn"](ns_reset) == 0
        assert ctx.config["url"] == ""
        assert ctx.config["token"] == ""
    finally:
        srv.stop()


def test_plugin_chunked_long_poll_survives_running_202(tmp_path):
    mod = _load_plugin_module()
    discovery = tmp_path / "control.json"
    polls = {"count": 0}

    def on_run(_body):
        return 202, {"ok": True, "job_id": "job-42", "status": "running", "elapsed_s": 0.1}

    def on_job(job_id, _wait_s):
        assert job_id == "job-42"
        polls["count"] += 1
        if polls["count"] < 2:
            return 202, {"ok": True, "job_id": job_id, "status": "running", "elapsed_s": 0.3}
        return 200, {"ok": True, "job_id": job_id, "status": "done", "text": "finished long task", "elapsed_s": 0.6}

    srv = control_api.ControlServer(
        on_status=lambda: {"busy": True},
        on_run=on_run,
        on_stop=lambda: {"status": "stopping"},
        on_job=on_job,
        discovery_path=discovery,
    )
    assert srv.start(enabled=True, bind="127.0.0.1", port=0, token="poll-secret")
    try:
        ctx = _FakeCtx({"url": srv.url, "token": "poll-secret"})
        mod.register(ctx)
        res = json.loads(ctx.tools["flashcua_run"]["handler"]({"task": "multi-step work", "timeout": 30}))
        assert res["ok"] is True
        assert res["status"] == "done"
        assert res["text"] == "finished long task"
        assert polls["count"] == 2
    finally:
        srv.stop()


def test_plugin_bom_json_plaintext_public_block_and_scoped_timeout_stop(monkeypatch, tmp_path):
    mod = _load_plugin_module()

    # 1. UTF-8 BOM written by Windows PowerShell 5.1 Set-Content -Encoding utf8 must parse cleanly.
    bom_ctrl = tmp_path / "control.json"
    bom_ctrl.write_bytes(b"\xef\xbb\xbf" + json.dumps({"url": "http://127.0.0.1:9010", "token": "bom-tok"}).encode("utf-8"))
    url, tok = mod._read_control_file(bom_ctrl)
    assert url == "http://127.0.0.1:9010" and tok == "bom-tok"

    # 2. Plaintext HTTP is allowed ONLY for localhost or explicit numeric private/VPN IPs;
    # DNS names and public IPs over plaintext HTTP are refused (must use https://).
    for allowed in (
        "http://localhost:9010",
        "http://127.0.0.1:9010",
        "http://192.168.1.20:9010",
        "http://100.64.0.10:9010",
        "https://cua.example.com",
    ):
        assert mod._validate_url(allowed) == allowed
    for blocked in (
        "http://203.0.113.10:9010",
        "http://8.8.8.8:9010",
        "http://cua.example.com:9010",
        "http://mybox.local:9010",
        "http://mybox.ts.net:9010",
        "http://mybox:9010",
        "ftp://127.0.0.1:9010",
    ):
        try:
            mod._validate_url(blocked)
            raise AssertionError(f"Expected ValueError for {blocked}")
        except ValueError:
            pass

    # 3. Ambient HTTP_PROXY must be bypassed so loopback/VPN Bearer tokens never leak to a proxy.
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading

    proxy_hits = []

    class _DummyProxy(BaseHTTPRequestHandler):
        def log_message(self, *a):
            return
        def do_GET(self):
            proxy_hits.append((self.path, self.headers.get("Authorization")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok": false, "error": "proxy intercepted"}')

    proxy_srv = HTTPServer(("127.0.0.1", 0), _DummyProxy)
    proxy_thread = threading.Thread(target=proxy_srv.serve_forever, daemon=True)
    proxy_thread.start()
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy_srv.server_address[1]}")
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy_srv.server_address[1]}")

    # 4. Also verify 307 redirect blocking, non-object JSON [1,2,3], and oversized response rejection.
    redir_target_hits = []

    class _EdgeServer(BaseHTTPRequestHandler):
        def log_message(self, *a):
            return
        def do_GET(self):
            if self.path == "/v1/redir":
                self.send_response(307)
                self.send_header("Location", f"http://127.0.0.1:{edge_srv.server_address[1]}/v1/secret-sink")
                self.end_headers()
            elif self.path == "/v1/secret-sink":
                redir_target_hits.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok": true}')
            elif self.path == "/v1/list":
                body = b"[1, 2, 3]"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/v1/huge":
                body = b'{"ok":true,"pad":"' + (b"a" * (mod._MAX_RESPONSE_BYTES + 100)) + b'"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                body = b'{"ok": true, "busy": false}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

    edge_srv = HTTPServer(("127.0.0.1", 0), _EdgeServer)
    edge_thread = threading.Thread(target=edge_srv.serve_forever, daemon=True)
    edge_thread.start()
    edge_url = f"http://127.0.0.1:{edge_srv.server_address[1]}"
    try:
        ok_res = mod._api_request(edge_url, "SECRET-TOK", "GET", "/v1/status", timeout=5.0)
        assert ok_res.get("ok") is True
        assert proxy_hits == []

        redir_res = mod._api_request(edge_url, "SECRET-TOK", "GET", "/v1/redir", timeout=5.0)
        assert redir_res.get("ok") is False and redir_target_hits == []

        list_res = mod._api_request(edge_url, "SECRET-TOK", "GET", "/v1/list", timeout=5.0)
        assert list_res.get("ok") is False and "non-object" in list_res.get("error", "")

        huge_res = mod._api_request(edge_url, "SECRET-TOK", "GET", "/v1/huge", timeout=5.0)
        assert huge_res.get("ok") is False and "size limit" in huge_res.get("error", "")
    finally:
        proxy_srv.shutdown()
        proxy_srv.server_close()
        edge_srv.shutdown()
        edge_srv.server_close()

    # 5. Poll timeout sends job_id-scoped /v1/stop so newer tasks cannot be interrupted.
    stop_calls = []
    srv = control_api.ControlServer(
        on_status=lambda: {"busy": True},
        on_run=lambda _b: (202, {"ok": True, "job_id": "job-timeout-99", "status": "running", "elapsed_s": 0.1}),
        on_stop=lambda job_id=None: (stop_calls.append(job_id), {"status": "stopping", "job_id": job_id})[1],
        on_job=lambda jid, _w: (202, {"ok": True, "job_id": jid, "status": "running", "elapsed_s": 1.0}),
        discovery_path=tmp_path / "disc.json",
    )
    assert srv.start(enabled=True, bind="127.0.0.1", port=0, token="timeout-tok")
    try:
        ctx = _FakeCtx({"url": srv.url, "token": "timeout-tok"})
        mod.register(ctx)
        # Force deadline immediately expired on first poll check.
        ticks = iter([0.0, 1000.0, 1000.0])
        monkeypatch.setattr(mod.time, "monotonic", lambda: next(ticks, 1000.0))
        res = json.loads(ctx.tools["flashcua_run"]["handler"]({"task": "slow task", "timeout": 15}))
        assert res["ok"] is False and res["status"] == "timeout" and res["job_id"] == "job-timeout-99"
        assert stop_calls == ["job-timeout-99"]
    finally:
        srv.stop()
