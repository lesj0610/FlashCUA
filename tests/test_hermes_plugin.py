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
