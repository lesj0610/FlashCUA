"""Authenticated HTTP/JSON control API for FlashCUA.

Allows local or remote orchestrators (such as the native Hermes Agent plugin)
to delegate high-level GUI tasks to the running FlashCUA.exe panel without
spawning duplicate processes or losing visual feedback / physical-input safety.

Network-agnostic by design: defaults to 127.0.0.1 loopback with an automatic
256-bit Bearer token written to %APPDATA%\\FlashCUA\\control.json (or
~/.config/flashcua/control.json) for zero-config same-PC discovery, and can
optionally bind to any interface IP (LAN, WireGuard, Tailscale, VPN, public,
or 0.0.0.0) and port configured by the user.
"""

from __future__ import annotations

import base64
import ctypes as C
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import sys
import threading
import time


DEFAULT_BIND = "127.0.0.1"
DEFAULT_PORT = 9010
MAX_BODY_BYTES = 65536


def config_dir() -> Path:
    appdata = os.getenv("APPDATA")
    if appdata:
        return Path(appdata) / "FlashCUA"
    return Path.home() / ".config" / "flashcua"


def control_config_path() -> Path:
    return config_dir() / "control_config.json"


def control_discovery_path() -> Path:
    return config_dir() / "control.json"


def install_record_path() -> Path:
    return config_dir() / "install.json"


def record_installed_executable(exe_path: str | Path | None = None) -> None:
    """Record the frozen FlashCUA.exe path so same-PC Hermes can auto-launch it."""
    target = Path(exe_path) if exe_path else (Path(sys.executable) if getattr(sys, "frozen", False) else None)
    if target is None or not target.is_file():
        return
    try:
        _write_private_json(install_record_path(), {
            "exe": str(target.resolve()),
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })
    except OSError:
        pass


def _write_private_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    raw = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    try:
        if os.name == "posix":
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(raw)
        else:
            tmp.write_text(raw, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _dpapi_protect(plain: str) -> str:
    if not plain or sys.platform != "win32":
        return ""
    from ctypes import wintypes as W

    class _DataBlob(C.Structure):
        _fields_ = [("cbData", W.DWORD), ("pbData", C.POINTER(C.c_byte))]

    raw = plain.encode("utf-8")
    crypt32 = C.WinDLL("crypt32", use_last_error=True)
    kernel32 = C.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptProtectData.argtypes = [
        C.POINTER(_DataBlob), W.LPCWSTR, C.c_void_p,
        C.c_void_p, C.c_void_p, W.DWORD, C.POINTER(_DataBlob),
    ]
    crypt32.CryptProtectData.restype = W.BOOL
    kernel32.LocalFree.argtypes = [C.c_void_p]
    kernel32.LocalFree.restype = C.c_void_p
    buf = (C.c_byte * len(raw)).from_buffer_copy(raw)
    in_blob = _DataBlob(len(raw), buf)
    out_blob = _DataBlob()
    if not crypt32.CryptProtectData(C.byref(in_blob), None, None, None, None, 0x01, C.byref(out_blob)):
        return ""
    try:
        return base64.b64encode(C.string_at(out_blob.pbData, out_blob.cbData)).decode("ascii")
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(b64_text: str) -> str:
    if not b64_text or sys.platform != "win32":
        return ""
    from ctypes import wintypes as W

    try:
        raw = base64.b64decode(b64_text.strip())
    except Exception:
        return ""
    if not raw:
        return ""

    class _DataBlob(C.Structure):
        _fields_ = [("cbData", W.DWORD), ("pbData", C.POINTER(C.c_byte))]

    crypt32 = C.WinDLL("crypt32", use_last_error=True)
    kernel32 = C.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptUnprotectData.argtypes = [
        C.POINTER(_DataBlob), C.c_void_p, C.c_void_p,
        C.c_void_p, C.c_void_p, W.DWORD, C.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = W.BOOL
    kernel32.LocalFree.argtypes = [C.c_void_p]
    kernel32.LocalFree.restype = C.c_void_p
    buf = (C.c_byte * len(raw)).from_buffer_copy(raw)
    in_blob = _DataBlob(len(raw), buf)
    out_blob = _DataBlob()
    if not crypt32.CryptUnprotectData(C.byref(in_blob), None, None, None, None, 0x01, C.byref(out_blob)):
        return ""
    try:
        return C.string_at(out_blob.pbData, out_blob.cbData).decode("utf-8", errors="strict")
    except Exception:
        return ""
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def validate_bind_host(bind: str) -> str:
    """Validate an IPv4/IPv6 address or 'localhost'; fall back to 127.0.0.1."""
    raw = str(bind or "").strip()
    if not raw or raw.lower() == "localhost":
        return DEFAULT_BIND
    try:
        ipaddress.ip_address(raw)
        return raw
    except ValueError:
        return DEFAULT_BIND


def validate_port(port, default: int = DEFAULT_PORT) -> int:
    try:
        p = int(port)
        if 1 <= p <= 65535:
            return p
    except (TypeError, ValueError):
        pass
    return default


def load_or_create_control_config(*, rotate_token: bool = False) -> dict:
    """Load persistent control API settings; generate a 256-bit Bearer token on first run."""
    path = control_config_path()
    data = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            data = {}

    enabled = bool(data.get("enabled", True))
    bind = validate_bind_host(data.get("bind", DEFAULT_BIND))
    port = validate_port(data.get("port", DEFAULT_PORT))

    token = ""
    if not rotate_token:
        if sys.platform == "win32" and data.get("token_dpapi"):
            token = _dpapi_unprotect(str(data["token_dpapi"]))
        if not token and data.get("token"):
            token = str(data["token"]).strip()

    dirty = rotate_token or not token or not path.is_file()
    if not token:
        token = secrets.token_hex(32)

    if dirty:
        save_control_config(enabled=enabled, bind=bind, port=port, token=token)

    return {"enabled": enabled, "bind": bind, "port": port, "token": token}


def save_control_config(*, enabled: bool, bind: str, port: int, token: str) -> dict:
    bind = validate_bind_host(bind)
    port = validate_port(port)
    token = str(token or "").strip() or secrets.token_hex(32)
    stored: dict = {"enabled": bool(enabled), "bind": bind, "port": port}
    if sys.platform == "win32":
        enc = _dpapi_protect(token)
        if enc:
            stored["token_dpapi"] = enc
        else:
            stored["token"] = token
    else:
        stored["token"] = token
    _write_private_json(control_config_path(), stored)
    return {"enabled": bool(enabled), "bind": bind, "port": port, "token": token}


def format_url(host: str, port: int) -> str:
    if ":" in host and not host.startswith("["):
        return f"http://[{host}]:{port}"
    return f"http://{host}:{port}"


def local_connect_url(bind: str, port: int) -> str:
    if bind in ("0.0.0.0", "::"):
        return format_url("127.0.0.1", port)
    return format_url(bind, port)


class _DualStackHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class ControlServer:
    """Thread-safe local/remote HTTP control bridge for a running FlashCUA panel."""

    def __init__(self, *, on_status, on_run, on_stop, on_job=None, discovery_path: Path | None = None):
        self._on_status = on_status
        self._on_run = on_run
        self._on_stop = on_stop
        self._on_job = on_job
        self._discovery_path = discovery_path or control_discovery_path()
        self._lock = threading.Lock()
        self._httpd: _DualStackHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.enabled = False
        self.bind = DEFAULT_BIND
        self.port = 0
        self.token = ""
        self.url = ""
        self.last_error = ""

    def start(self, *, enabled: bool = True, bind: str = DEFAULT_BIND, port: int = DEFAULT_PORT,
              token: str = "") -> bool:
        with self._lock:
            self._stop_locked()
            self.enabled = bool(enabled)
            self.bind = validate_bind_host(bind)
            self.token = str(token or "").strip() or secrets.token_hex(32)
            self.last_error = ""
            if not self.enabled:
                self.port = 0
                self.url = ""
                return True

            req_port = validate_port(port)
            handler_cls = self._make_handler()
            family = socket.AF_INET6 if ":" in self.bind else socket.AF_INET

            class _Server(_DualStackHTTPServer):
                address_family = family

            try:
                httpd = _Server((self.bind, req_port), handler_cls)
            except OSError as exc:
                if self.bind in ("127.0.0.1", "::1") and req_port != 0:
                    try:
                        httpd = _Server((self.bind, 0), handler_cls)
                    except OSError as exc2:
                        self.last_error = str(exc2)
                        return False
                else:
                    self.last_error = str(exc)
                    return False

            self._httpd = httpd
            self.port = int(httpd.server_address[1])
            self.url = local_connect_url(self.bind, self.port)
            self._write_discovery_locked()
            self._thread = threading.Thread(target=httpd.serve_forever, name="FlashCUA control API", daemon=True)
            self._thread.start()
            return True

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()

    def info(self) -> dict:
        with self._lock:
            return {
                "enabled": self.enabled,
                "running": self._httpd is not None,
                "bind": self.bind,
                "port": self.port,
                "url": self.url,
                "token": self.token,
                "error": self.last_error,
            }

    def _stop_locked(self) -> None:
        httpd, self._httpd = self._httpd, None
        thread, self._thread = self._thread, None
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        self._remove_discovery_locked()

    def _write_discovery_locked(self) -> None:
        try:
            _write_private_json(self._discovery_path, {
                "url": self.url,
                "bind": self.bind,
                "port": self.port,
                "token": self.token,
                "pid": os.getpid(),
                "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            })
        except OSError:
            pass

    def _remove_discovery_locked(self) -> None:
        try:
            if self._discovery_path.is_file():
                data = json.loads(self._discovery_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("pid") == os.getpid():
                    self._discovery_path.unlink(missing_ok=True)
        except Exception:
            pass

    def _make_handler(self):
        server_ref = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):  # noqa: A002
                return

            def _send_json(self, code: int, payload: dict) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)

            def _check_auth(self) -> bool:
                header = self.headers.get("Authorization", "")
                if not header.startswith("Bearer "):
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return False
                got = header[7:].strip()
                if not got or not hmac.compare_digest(got, server_ref.token):
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return False
                return True

            def _read_json(self):
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "invalid Content-Length"})
                    return None
                if length < 0 or length > MAX_BODY_BYTES:
                    self._send_json(413, {"ok": False, "error": "request body too large"})
                    return None
                if length == 0:
                    return {}
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw.decode("utf-8"))
                except Exception:
                    self._send_json(400, {"ok": False, "error": "invalid JSON"})
                    return None
                if not isinstance(body, dict):
                    self._send_json(400, {"ok": False, "error": "JSON object required"})
                    return None
                return body

            def do_GET(self):  # noqa: N802
                if not self._check_auth():
                    return
                path, _, query = self.path.partition("?")
                if path == "/v1/status":
                    try:
                        status = server_ref._on_status()
                        self._send_json(200, {"ok": True, **status})
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "error": str(exc)})
                    return
                if path.startswith("/v1/jobs/") and server_ref._on_job is not None:
                    job_id = path[len("/v1/jobs/"):].strip("/")
                    wait_s = 0.0
                    for part in query.split("&"):
                        if part.startswith("wait_s="):
                            try:
                                wait_s = max(0.0, min(30.0, float(part.split("=", 1)[1])))
                            except ValueError:
                                wait_s = 0.0
                    try:
                        code, payload = server_ref._on_job(job_id, wait_s)
                        self._send_json(code, payload)
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "error": str(exc)})
                    return
                self._send_json(404, {"ok": False, "error": "not found"})

            def do_POST(self):  # noqa: N802
                if not self._check_auth():
                    return
                path = self.path.split("?", 1)[0]
                body = self._read_json()
                if body is None:
                    return
                if path == "/v1/stop":
                    try:
                        res = server_ref._on_stop()
                        self._send_json(200, {"ok": True, **(res or {})})
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "error": str(exc)})
                    return
                if path == "/v1/run":
                    task = str(body.get("task") or "").strip()
                    if not task:
                        self._send_json(400, {"ok": False, "error": "task is required"})
                        return
                    try:
                        code, payload = server_ref._on_run(body)
                        self._send_json(code, payload)
                    except Exception as exc:
                        self._send_json(500, {"ok": False, "error": str(exc)})
                    return
                self._send_json(404, {"ok": False, "error": "not found"})

        return _Handler
