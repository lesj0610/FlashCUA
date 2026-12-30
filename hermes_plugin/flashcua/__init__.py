"""Official native Hermes Agent plugin for FlashCUA desktop control.

Registers three tools (flashcua_run, flashcua_status, flashcua_stop) and a
`hermes flashcua` CLI command via Hermes's standard PluginContext API.
Uses Python stdlib only — zero external dependencies, zero core modifications,
and zero assumptions about VPN/network topology (works identically on localhost,
LAN, WireGuard, Tailscale, SSH tunnels, or HTTPS reverse proxies).
"""

from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


_MAX_RESPONSE_BYTES = 262144
_LONG_POLL_SEC = 25
_ALLOWED_PLAINTEXT_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so Bearer tokens are never forwarded to another origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"Redirect blocked ({code})", headers, fp)


def _default_control_file() -> Path:
    appdata = os.getenv("APPDATA", "").strip()
    if appdata:
        return Path(appdata) / "FlashCUA" / "control.json"
    return Path.home() / ".config" / "flashcua" / "control.json"


def _default_install_file() -> Path:
    return _default_control_file().with_name("install.json")


def _try_auto_launch_local(ctx, ctrl_path: Path) -> tuple[str, str]:
    """On Windows, auto-launch installed FlashCUA.exe if same-PC local discovery failed."""
    if sys.platform != "win32":
        return "", ""
    if not bool(ctx.get_config("auto_launch", True)):
        return "", ""
    inst_path = _default_install_file()
    try:
        if not inst_path.is_file():
            return "", ""
        data = json.loads(inst_path.read_text(encoding="utf-8-sig"))
        exe = Path(str((data or {}).get("exe") or "").strip())
        if not exe.is_file():
            return "", ""
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen([str(exe)], cwd=str(exe.parent), creationflags=flags, close_fds=True)
    except Exception:
        return "", ""
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        url, token = _read_control_file(ctrl_path)
        if url:
            probe = _api_request(url, token, "GET", "/v1/status", timeout=2.0)
            if probe.get("ok"):
                return url, token
        time.sleep(0.35)
    return "", ""


def _read_control_file(path: Path) -> tuple[str, str]:
    try:
        if not path.is_file():
            return "", ""
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            return "", ""
        return str(data.get("url") or "").strip().rstrip("/"), str(data.get("token") or "").strip()
    except Exception:
        return "", ""


def _resolve_endpoint(ctx) -> tuple[str, str, str]:
    """Return (base_url, token, source_label).

    Priority:
      1. Explicit plugin config (url + token) for any remote host/LAN/VPN/HTTPS endpoint.
      2. Environment variables (FLASHCUA_CONTROL_URL + FLASHCUA_CONTROL_TOKEN).
      3. Automatic same-machine discovery via FlashCUA's control.json.
    """
    cfg_url = str(ctx.get_config("url", "") or "").strip().rstrip("/")
    cfg_token = str(ctx.get_config("token", "") or "").strip()
    if cfg_url:
        return cfg_url, cfg_token, "config"

    env_url = os.getenv("FLASHCUA_CONTROL_URL", "").strip().rstrip("/")
    env_token = os.getenv("FLASHCUA_CONTROL_TOKEN", "").strip()
    if env_url:
        return env_url, env_token, "env"

    custom_file = str(ctx.get_config("control_file", "") or "").strip()
    ctrl_path = Path(custom_file).expanduser() if custom_file else _default_control_file()
    file_url, file_token = _read_control_file(ctrl_path)
    if file_url:
        return file_url, file_token, f"local:{ctrl_path}"
    return "", "", f"missing:{ctrl_path}"


def _default_timeout(ctx) -> int:
    try:
        val = int(ctx.get_config("default_timeout", 300) or 300)
        return max(15, min(3600, val))
    except (TypeError, ValueError):
        return 300


def _is_private_or_local_host(host: str) -> bool:
    """Allow plaintext HTTP only to 'localhost' or explicit numeric loopback/private/VPN IPs.

    DNS names over plaintext HTTP are rejected to prevent split-DNS / misconfigured DNS
    from routing Bearer tokens to a public IP; use https:// for hostnames.
    """
    h = (host or "").strip().lower().rstrip(".")
    if not h:
        return False
    if h == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    return any(ip in net for net in _ALLOWED_PLAINTEXT_NETS if ip.version == net.version)


def _validate_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"FlashCUA control URL must start with http:// or https:// (got {url!r})")
    if scheme == "http" and not _is_private_or_local_host(parsed.hostname):
        raise ValueError(
            f"Refusing plaintext HTTP to non-private host {parsed.hostname!r}. "
            "Use https:// (TLS reverse proxy) for hostnames/public IPs, or a numeric private LAN/VPN/WireGuard/Tailscale IP."
        )
    return url.strip().rstrip("/")


def _api_request(base_url: str, token: str, method: str, path: str,
                 payload: dict | None = None, timeout: float = 10.0) -> dict:
    base = _validate_url(base_url)
    url = base + path
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    # Bypass HTTP_PROXY/system proxy so local/VPN Bearer tokens are never sent to an ambient proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(_MAX_RESPONSE_BYTES + 1)
            if len(raw) > _MAX_RESPONSE_BYTES:
                return {"ok": False, "error": "FlashCUA response exceeded size limit"}
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                return {"ok": False, "error": "Unexpected non-object JSON response from FlashCUA"}
            return parsed
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read(_MAX_RESPONSE_BYTES)
        except Exception:
            pass
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            parsed = {}
        if isinstance(parsed, dict) and parsed:
            parsed.setdefault("ok", False)
            parsed.setdefault("http_status", exc.code)
            return parsed
        return {"ok": False, "http_status": exc.code, "error": f"HTTP {exc.code}: {exc.reason}"}
    except urllib.error.URLError as exc:
        return {"ok": False, "error": f"Cannot reach FlashCUA at {base}: {exc.reason}"}
    except TimeoutError:
        return {"ok": False, "status": "timeout", "error": f"FlashCUA request timed out after {timeout:.0f}s"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _not_configured_error(source: str) -> str:
    return json.dumps({
        "ok": False,
        "error": (
            "FlashCUA is not reachable. On the same PC, launch FlashCUA.exe first "
            f"(expected {source}). For a remote PC over LAN/VPN/WireGuard/Tailscale/HTTPS, "
            "run: hermes flashcua connect http://<host>:<port> --token <token>"
        ),
    }, ensure_ascii=False)


FLASHCUA_RUN_SCHEMA = {
    "name": "flashcua_run",
    "description": (
        "Delegate a desktop GUI task to a connected FlashCUA live agent (real-time 10 FPS visual "
        "control on the user's desktop). Use this for native desktop apps, browsers, spreadsheets, "
        "or visual UI workflows that cannot be done purely through CLI/file tools. Describe the "
        "concrete end goal clearly in one instruction; FlashCUA executes multi-step clicks/typing "
        "autonomously and returns the final result. When multiple PCs are connected to a FlashCUA "
        "hub, call flashcua_status first to see PC names and pass 'device'."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "task": {
                "type": "string",
                "description": "Clear natural-language goal for the desktop GUI task.",
            },
            "device": {
                "type": "string",
                "description": (
                    "Optional target PC name, hostname, or device_id when multiple PCs are connected "
                    "to a FlashCUA hub. Omit when only one PC is connected."
                ),
            },
            "display": {
                "type": "integer",
                "description": "Optional 1-based monitor index. Omit to use FlashCUA's configured/auto monitor.",
            },
            "timeout": {
                "type": "number",
                "description": "Optional timeout in seconds (15..3600). Defaults to plugin default_timeout.",
            },
        },
        "required": ["task"],
    },
}

FLASHCUA_STATUS_SCHEMA = {
    "name": "flashcua_status",
    "description": (
        "Check whether FlashCUA is running and reachable, list all connected desktop PCs "
        "(name, hostname, device_id, busy state, monitors) in multi-PC hub mode, and see "
        "whether a GUI task is currently active."
    ),
    "parameters": {
        "type": "object",
        "properties": {},
    },
}

FLASHCUA_STOP_SCHEMA = {
    "name": "flashcua_stop",
    "description": "Immediately stop/interrupt any currently running FlashCUA desktop GUI task.",
    "parameters": {
        "type": "object",
        "properties": {
            "device": {
                "type": "string",
                "description": "Optional target PC name, hostname, or device_id to stop in multi-PC hub mode.",
            },
        },
    },
}


def register(ctx) -> None:
    def _handle_run(args, **_kw) -> str:
        task = str((args or {}).get("task") or "").strip()
        if not task:
            return json.dumps({"ok": False, "error": "task is required"}, ensure_ascii=False)
        url, token, source = _resolve_endpoint(ctx)
        if not url and source.startswith("missing:"):
            launched_url, launched_tok = _try_auto_launch_local(ctx, Path(source[len("missing:"):]))
            if launched_url:
                url, token, source = launched_url, launched_tok, "auto_launched"
        if not url:
            return _not_configured_error(source)
        timeout = _default_timeout(ctx)
        if (args or {}).get("timeout") is not None:
            try:
                timeout = max(15, min(3600, int(float(args["timeout"]))))
            except (TypeError, ValueError):
                pass
        payload = {"task": task, "timeout": timeout, "wait_s": _LONG_POLL_SEC}
        if (args or {}).get("device") is not None:
            dev = str(args["device"]).strip()
            if dev:
                payload["device"] = dev
        if (args or {}).get("display") is not None:
            try:
                payload["display"] = int(args["display"])
            except (TypeError, ValueError):
                pass
        deadline = time.monotonic() + timeout + 10.0
        res = _api_request(url, token, "POST", "/v1/run", payload=payload, timeout=_LONG_POLL_SEC + 25.0)
        # Handle stale control.json from a previously exited FlashCUA.exe on the same Windows PC.
        if (not res.get("ok") and source.startswith("local:")
                and str(res.get("error", "")).startswith("Cannot reach FlashCUA")):
            launched_url, launched_tok = _try_auto_launch_local(ctx, Path(source[len("local:"):]))
            if launched_url:
                url, token, source = launched_url, launched_tok, "auto_launched"
                res = _api_request(url, token, "POST", "/v1/run", payload=payload, timeout=_LONG_POLL_SEC + 25.0)
        # Chunked long-poll loop survives reverse-proxy / NAT / firewall 30-60s idle timeouts.
        while res.get("status") == "running" and res.get("job_id"):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _api_request(url, token, "POST", "/v1/stop", payload={"job_id": res.get("job_id")}, timeout=5.0)
                return json.dumps({
                    "ok": False,
                    "job_id": res.get("job_id"),
                    "status": "timeout",
                    "error": f"FlashCUA task timed out after {timeout}s",
                }, ensure_ascii=False)
            poll_wait = min(_LONG_POLL_SEC, max(1.0, remaining))
            res = _api_request(
                url, token, "GET",
                f"/v1/jobs/{res['job_id']}?wait_s={poll_wait:.1f}",
                timeout=poll_wait + 10.0,
            )
        return json.dumps(res, ensure_ascii=False)

    def _handle_status(_args=None, **_kw) -> str:
        url, token, source = _resolve_endpoint(ctx)
        if not url:
            return _not_configured_error(source)
        res = _api_request(url, token, "GET", "/v1/status", timeout=5.0)
        res.setdefault("endpoint", url)
        res.setdefault("source", source)
        return json.dumps(res, ensure_ascii=False)

    def _handle_stop(args=None, **_kw) -> str:
        url, token, source = _resolve_endpoint(ctx)
        if not url:
            return _not_configured_error(source)
        payload = {}
        if isinstance(args, dict) and args.get("device") is not None:
            dev = str(args["device"]).strip()
            if dev:
                payload["device"] = dev
        res = _api_request(url, token, "POST", "/v1/stop", payload=payload, timeout=5.0)
        return json.dumps(res, ensure_ascii=False)

    ctx.register_tool(
        name="flashcua_run",
        toolset="flashcua",
        schema=FLASHCUA_RUN_SCHEMA,
        handler=_handle_run,
        description="Execute a GUI task on the connected desktop via FlashCUA.",
        emoji="⚡",
    )
    ctx.register_tool(
        name="flashcua_status",
        toolset="flashcua",
        schema=FLASHCUA_STATUS_SCHEMA,
        handler=_handle_status,
        description="Check FlashCUA connection status and available screens.",
        emoji="🖥️",
    )
    ctx.register_tool(
        name="flashcua_stop",
        toolset="flashcua",
        schema=FLASHCUA_STOP_SCHEMA,
        handler=_handle_stop,
        description="Stop the active FlashCUA desktop task.",
        emoji="⏹️",
    )

    def _setup_cli(parser) -> None:
        sub = parser.add_subparsers(dest="flashcua_cmd")
        sub.add_parser("status", help="Show FlashCUA control endpoint and live status")
        sub.add_parser("devices", help="List desktop PCs connected to the FlashCUA hub")

        conn = sub.add_parser("connect", help="Configure a remote FlashCUA control URL and Bearer token")
        conn.add_argument("url", help="Control API base URL (e.g. http://192.168.1.50:9010 or https://host)")
        conn.add_argument("--token", required=True, help="Bearer token from FlashCUA Agent Integration settings")

        sub.add_parser("reset", help="Clear remote URL/token and return to automatic local discovery")

    def _handle_cli(parsed) -> int:
        cmd = getattr(parsed, "flashcua_cmd", None) or "status"
        if cmd == "devices":
            url, token, source = _resolve_endpoint(ctx)
            if not url:
                print(f"FlashCUA not configured or not running ({source}).")
                return 1
            res = _api_request(url, token, "GET", "/v1/devices", timeout=5.0)
            if not res.get("ok") and res.get("http_status") == 404:
                res = _api_request(url, token, "GET", "/v1/status", timeout=5.0)
            print(json.dumps({"endpoint": url, "source": source, **res}, indent=2, ensure_ascii=False))
            return 0 if res.get("ok") else 1
        if cmd == "connect":
            try:
                clean_url = _validate_url(parsed.url.strip())
            except ValueError as exc:
                print(f"Error: {exc}")
                return 1
            tok = parsed.token.strip()
            if not tok:
                print("Error: --token must not be empty")
                return 1
            res = _api_request(clean_url, tok, "GET", "/v1/status", timeout=5.0)
            ctx.set_config("url", clean_url)
            ctx.set_config("token", tok)
            if res.get("ok"):
                print(f"Connected to FlashCUA at {clean_url} (busy={res.get('busy')}, screens={len(res.get('screens') or [])})")
                return 0
            print(f"Saved {clean_url}, but live probe returned: {res.get('error', res)}")
            return 1
        if cmd == "reset":
            ctx.set_config("url", "")
            ctx.set_config("token", "")
            print("Cleared remote FlashCUA settings. Local auto-discovery via control.json is active.")
            return 0
        url, token, source = _resolve_endpoint(ctx)
        if not url:
            print(f"FlashCUA not configured or not running ({source}).")
            print("  Same PC: launch FlashCUA.exe")
            print("  Remote PC: hermes flashcua connect http://<host>:<port> --token <token>")
            return 1
        res = _api_request(url, token, "GET", "/v1/status", timeout=5.0)
        print(json.dumps({"endpoint": url, "source": source, **res}, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    ctx.register_cli_command(
        name="flashcua",
        help="Manage FlashCUA desktop agent connection (status / devices / connect / reset)",
        setup_fn=_setup_cli,
        handler_fn=_handle_cli,
    )
