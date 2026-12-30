#!/usr/bin/env python3
"""Interactive CLI and configuration manager for FlashCUA Live.

Runs with the Python standard library alone so users can pick a virtualenv path,
configure the server URL, model, API key, bind IP/port, and image settings,
test connectivity, and start/stop the FlashCUA Live relay interactively.
"""
from __future__ import annotations

import argparse
import atexit
import contextlib
import getpass
import json
import os
import secrets
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

try:
    import readline  # type: ignore[import-not-found]
except ImportError:
    readline = None

def resolve_root() -> Path:
    """Locate the FlashCUA checkout root (supports editable uv tool installs and FLASHCUA_ROOT)."""
    override = os.environ.get("FLASHCUA_ROOT", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    here_root = Path(__file__).resolve().parents[1]
    if (here_root / "live" / "server.py").is_file():
        return here_root
    cwd = Path.cwd()
    if (cwd / "live" / "server.py").is_file():
        return cwd
    return here_root


ROOT = resolve_root()
LIVE = ROOT / "live"
WINDOWS = sys.platform == "win32"

SUPPORTED_PROFILES = ("mistral", "qwen4", "glimmer", "inkling", "deepseek")
SUPPORTED_EFFORTS = ("low", "medium", "high", "max", "off", "none")
SUPPORTED_FORMATS = ("jpeg", "png")
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

DEFAULT_CONFIG: dict[str, Any] = {
    "base_url": "http://127.0.0.1:8000/v1",
    "model": "Mistral-5-Nano",
    "api_key": "",
    "profile": "mistral",
    "reasoning_effort": "low",
    "max_image_edge": 1920,
    "image_format": "jpeg",
    "image_quality": 85,
    "live_bind": "127.0.0.1",
    "live_port": 9000,
    "hub_port": 0,
    "hub_api_port": 9010,
    "live_options": {},
    "venv_dir": "",
    "run_dir": "",
}

COMMANDS = (
    "/status",
    "/url",
    "/model",
    "/key",
    "/bind",
    "/port",
    "/hub",
    "/devices",
    "/edge",
    "/effort",
    "/profile",
    "/format",
    "/quality",
    "/options",
    "/venv",
    "/test",
    "/setup",
    "/start",
    "/stop",
    "/restart",
    "/logs",
    "/client",
    "/init",
    "/help",
    "/quit",
)


# ---- URL and config helpers


def normalize_base_url(url: str) -> str:
    """Normalize a server base URL so /models and /chat/completions resolve cleanly."""
    clean = (url or "").strip().rstrip("/")
    if not clean:
        return ""
    if clean.endswith("/chat/completions"):
        clean = clean[: -len("/chat/completions")]
    parsed = urlsplit(clean)
    if not parsed.scheme or not parsed.hostname:
        raise ValueError("URL must include scheme and host (e.g. http://127.0.0.1:8000/v1)")
    if parsed.path in ("", "/"):
        return clean + "/v1"
    return clean


def safe_url(url: str) -> str:
    """Return scheme://host[:port] with credentials, path, query, and fragment stripped."""
    try:
        parsed = urlsplit((url or "").strip())
    except ValueError:
        return "<invalid-url>"
    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    try:
        port = f":{parsed.port}" if parsed.port else ""
    except ValueError:
        port = ""
    if parsed.scheme and host:
        return f"{parsed.scheme}://{host}{port}"
    return host or "<invalid-url>"


def has_url_userinfo(url: str) -> bool:
    try:
        parsed = urlsplit((url or "").strip())
    except ValueError:
        return False
    return bool(parsed.username or parsed.password)


def is_plaintext_non_loopback(url: str) -> bool:
    try:
        parsed = urlsplit((url or "").strip())
    except ValueError:
        return False
    return parsed.scheme == "http" and (parsed.hostname or "").lower() not in _LOOPBACK_HOSTS


def mask_secret(secret: str) -> str:
    if not secret:
        return "(unset)"
    return f"set ({len(secret)} chars)"


def default_config_path() -> Path:
    for env_name in ("FLASHCUA_CONFIG", "FLASHCUA_OPENAI_CONFIG"):
        override = os.environ.get(env_name, "").strip()
        if override:
            return Path(override).expanduser()
    if WINDOWS:
        base = os.environ.get("APPDATA")
        if base:
            return Path(base) / "flashcua" / "config.json"
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base_dir = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base_dir / "flashcua" / "config.json"


def _mkdir_private(directory: Path) -> None:
    """Create missing directories with 0700 permissions without modifying existing ones."""
    missing: list[Path] = []
    cur = directory
    while not cur.exists():
        missing.append(cur)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    for path in reversed(missing):
        if WINDOWS:
            path.mkdir(exist_ok=True)
        else:
            path.mkdir(mode=0o700, exist_ok=True)
            with _suppress_os():
                os.chmod(path, 0o700)


def _write_private_text(path: Path, text: str) -> None:
    """Atomically write a file with 0600 permissions on POSIX without altering existing parent dirs."""
    _mkdir_private(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        if not WINDOWS:
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
        if not WINDOWS:
            os.chmod(path, 0o600)
    except Exception:
        with _suppress_os():
            tmp.unlink(missing_ok=True)
        raise


class _suppress_os:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return exc_type is not None and issubclass(exc_type, OSError)


class _TerminateSignal(BaseException):
    """Raised on SIGTERM so both --serve and interactive loops stop the relay cleanly."""


@contextlib.contextmanager
def _sigterm_guard():
    if not hasattr(signal, "SIGTERM") or threading.current_thread() is not threading.main_thread():
        yield
        return
    prev = signal.getsignal(signal.SIGTERM)

    def _on_term(_sig, _frame):
        raise _TerminateSignal()

    signal.signal(signal.SIGTERM, _on_term)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, prev)


def _parse_int_field(raw: Any, name: str) -> int:
    if isinstance(raw, bool) or raw is None:
        raise ValueError(f"{name} must be an integer")
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer") from exc


def validate_config(raw: dict[str, Any]) -> dict[str, Any]:
    cfg = {**DEFAULT_CONFIG, **(raw or {})}
    cfg["base_url"] = normalize_base_url(str(cfg.get("base_url") or ""))
    if not cfg["base_url"]:
        raise ValueError("base_url cannot be empty")
    cfg["model"] = str(cfg.get("model") or "").strip()
    cfg["api_key"] = str(cfg.get("api_key") or "")
    profile = str(cfg.get("profile") or "mistral").strip()
    if profile not in SUPPORTED_PROFILES:
        raise ValueError(f"profile must be one of {', '.join(SUPPORTED_PROFILES)}")
    cfg["profile"] = profile
    effort = str(cfg.get("reasoning_effort") or "low").strip().lower()
    if effort not in SUPPORTED_EFFORTS:
        raise ValueError(f"reasoning_effort must be one of {', '.join(SUPPORTED_EFFORTS)}")
    cfg["reasoning_effort"] = effort
    edge = _parse_int_field(cfg.get("max_image_edge", 1920), "max_image_edge")
    if edge < 0:
        raise ValueError("max_image_edge must be >= 0 (0 = original resolution)")
    cfg["max_image_edge"] = edge
    fmt = str(cfg.get("image_format") or "jpeg").strip().lower()
    if fmt not in SUPPORTED_FORMATS:
        raise ValueError(f"image_format must be one of {', '.join(SUPPORTED_FORMATS)}")
    cfg["image_format"] = fmt
    quality = _parse_int_field(cfg.get("image_quality", 85), "image_quality")
    if not (1 <= quality <= 95):
        raise ValueError("image_quality must be between 1 and 95")
    cfg["image_quality"] = quality
    bind = str(cfg.get("live_bind") or "127.0.0.1").strip() or "127.0.0.1"
    cfg["live_bind"] = bind
    port = _parse_int_field(cfg.get("live_port", 9000), "live_port")
    if not (1 <= port <= 65535):
        raise ValueError("live_port must be between 1 and 65535")
    cfg["live_port"] = port
    raw_hub = cfg.get("hub_port", 0)
    if raw_hub is None or raw_hub == "":
        cfg["hub_port"] = 0
    elif isinstance(raw_hub, str) and raw_hub.strip().lower() == "auto":
        cfg["hub_port"] = "auto"
    else:
        hp = _parse_int_field(raw_hub, "hub_port")
        if not (0 <= hp <= 65535):
            raise ValueError("hub_port must be 'auto' or between 0 (disabled) and 65535")
        cfg["hub_port"] = hp
    hub_api_port = _parse_int_field(cfg.get("hub_api_port", 9010), "hub_api_port")
    if not (1 <= hub_api_port <= 65535):
        raise ValueError("hub_api_port must be between 1 and 65535")
    cfg["hub_api_port"] = hub_api_port
    opts = cfg.get("live_options", {})
    if opts is None:
        opts = {}
    if not isinstance(opts, dict):
        raise ValueError("live_options must be a JSON object")
    cfg["live_options"] = opts
    cfg["venv_dir"] = str(cfg.get("venv_dir") or "").strip()
    cfg["run_dir"] = str(cfg.get("run_dir") or "").strip()
    return cfg


def load_config(path: Path) -> tuple[dict[str, Any], bool]:
    if not path.exists():
        return dict(DEFAULT_CONFIG), False
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Config file {path} must contain a JSON object")
    return validate_config(data), True


def save_config(path: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    clean = validate_config(cfg)
    _write_private_text(path, json.dumps(clean, indent=2, ensure_ascii=False) + "\n")
    return clean


def detect_bind_candidates() -> list[tuple[str, str]]:
    """Return candidate bind IPv4 addresses (loopback, detected host/VPN IPs, all interfaces)."""
    seen: set[str] = set()
    out: list[tuple[str, str]] = []

    def add(ip: str, label: str) -> None:
        clean = ip.strip()
        if not clean or clean in seen:
            return
        seen.add(clean)
        out.append((clean, label))

    add("127.0.0.1", "localhost only")
    # Best-effort primary outbound IPv4 without sending any packets
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("192.0.2.1", 1))
            add(sock.getsockname()[0], "primary LAN")
        finally:
            sock.close()
    except OSError:
        pass
    # Detect additional local/Tailscale IPv4 addresses on POSIX
    if not WINDOWS:
        try:
            proc = subprocess.run(
                ["hostname", "-I"], capture_output=True, text=True, timeout=1.5, check=False
            )
            for token in proc.stdout.split():
                if ":" in token or token.startswith("127."):
                    continue
                label = "Tailscale" if token.startswith("100.") else "host IP"
                add(token, label)
        except (OSError, subprocess.SubprocessError):
            pass
    add("0.0.0.0", "all interfaces")
    return out


def venv_python_path(venv_dir: Path) -> Path:
    return venv_dir / ("Scripts/python.exe" if WINDOWS else "bin/python")


def resolve_venv_path(raw: str, base: Path) -> Path:
    """Resolve a user- or env-supplied virtualenv path to a single absolute path."""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = base / path
    return path.resolve()


def detect_venv_candidates(root: Path = ROOT) -> list[tuple[str, str]]:
    """Return candidate virtualenv paths (central env dir, active env, repo-local)."""
    seen: set[str] = set()
    out: list[tuple[str, str]] = []

    def add(path: Path, label: str) -> None:
        raw = str(path.expanduser())
        if not raw or raw in seen:
            return
        seen.add(raw)
        out.append((raw, label))

    for env_name, label in (("FLASHCUA_VENV", "FLASHCUA_VENV"), ("VIRTUAL_ENV", "active VIRTUAL_ENV")):
        val = os.environ.get(env_name, "").strip()
        if val:
            add(Path(val), label)
    central_uvenvs = Path.home() / ".uvenvs"
    if central_uvenvs.is_dir():
        add(central_uvenvs / "flashcua", "central ~/.uvenvs")
    add(root / ".venv", "repo-local .venv")
    return out


# ---- Server probe (stdlib only, credential-safe errors)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so Authorization headers are never forwarded across origins."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler)


def probe_server(cfg: dict[str, Any], timeout: float = 8.0) -> dict[str, Any]:
    """Query GET /models on the configured OpenAI-compatible endpoint without leaking credentials."""
    try:
        base_url = normalize_base_url(cfg.get("base_url", ""))
    except ValueError as err:
        return {"ok": False, "status": None, "latency_ms": 0.0, "models": [], "error": str(err)}
    target = safe_url(base_url)
    if not base_url:
        return {"ok": False, "status": None, "latency_ms": 0.0, "models": [], "error": "base_url is empty"}
    if has_url_userinfo(base_url) and cfg.get("api_key"):
        return {
            "ok": False,
            "status": None,
            "latency_ms": 0.0,
            "models": [],
            "error": "cannot combine URL user:pass credentials with API key; clear one of them",
        }
    headers = {"Accept": "application/json"}
    if cfg.get("api_key"):
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    req = urllib.request.Request(base_url + "/models", headers=headers, method="GET")
    t0 = time.perf_counter()
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=timeout) as resp:
            status = int(resp.status)
            raw = resp.read()
    except urllib.error.HTTPError as err:
        ms = (time.perf_counter() - t0) * 1000.0
        code = int(err.code)
        detail = " (redirects disabled)" if 300 <= code < 400 else ""
        return {
            "ok": False,
            "status": code,
            "latency_ms": ms,
            "models": [],
            "error": f"{target}/models returned HTTP {code}{detail}",
        }
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as err:
        ms = (time.perf_counter() - t0) * 1000.0
        return {
            "ok": False,
            "status": None,
            "latency_ms": ms,
            "models": [],
            "error": f"cannot reach {target}/models ({type(err).__name__})",
        }
    ms = (time.perf_counter() - t0) * 1000.0
    try:
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError as err:
        return {
            "ok": False,
            "status": status,
            "latency_ms": ms,
            "models": [],
            "error": f"invalid JSON from {target}/models ({type(err).__name__})",
        }
    if not isinstance(payload, dict):
        return {
            "ok": False,
            "status": status,
            "latency_ms": ms,
            "models": [],
            "error": f"unexpected JSON response from {target}/models",
        }
    raw_data = payload.get("data")
    if raw_data is None:
        raw_data = []
    if not isinstance(raw_data, list):
        return {
            "ok": False,
            "status": status,
            "latency_ms": ms,
            "models": [],
            "error": f"unexpected 'data' field from {target}/models",
        }
    models_out: list[dict[str, Any]] = []
    for item in raw_data:
        if isinstance(item, dict) and "id" in item:
            models_out.append(
                {
                    "id": str(item["id"]),
                    "max_model_len": item.get("max_model_len") or item.get("context_length"),
                }
            )
    return {"ok": True, "status": status, "latency_ms": ms, "models": models_out, "error": None}


# ---- Relay server lifecycle manager


class ServerManager:
    """Starts, monitors, and stops FlashCUA's live/server.py using LIVE_ENGINE=openai."""

    def __init__(self, root: Path | None = None):
        self.root = root if root is not None else resolve_root()
        self.live = self.root / "live"
        self.proc: subprocess.Popen[bytes] | None = None
        self.run_path: Path | None = None
        self.log_path: Path | None = None
        self.endpoint_file: Path | None = None
        self.endpoint: str | None = None
        self.started_at: float | None = None
        self._log_fh = None
        self._run_seq = 0

    def run_dir(self, cfg: dict[str, Any]) -> Path:
        raw = str(cfg.get("run_dir") or "").strip()
        if raw:
            return Path(raw).expanduser()
        return self.live / ".run"

    def resolved_venv_dir(self, cfg: dict[str, Any] | None = None) -> Path:
        raw = str((cfg or {}).get("venv_dir") or "").strip()
        if raw:
            return resolve_venv_path(raw, self.root)
        for env_name in ("FLASHCUA_VENV", "VIRTUAL_ENV"):
            val = os.environ.get(env_name, "").strip()
            if val:
                return resolve_venv_path(val, Path.cwd())
        return (self.root / ".venv").resolve()

    def python_bin(self, cfg: dict[str, Any] | None = None) -> Path:
        venv_py = venv_python_path(self.resolved_venv_dir(cfg))
        if venv_py.is_file():
            return venv_py
        fallback = venv_python_path(self.root / ".venv")
        return fallback if fallback.is_file() else Path(sys.executable)

    def livenet_path(self) -> Path:
        env = os.environ.get("LIVENET") or os.environ.get("LIVENET_LIB")
        if env:
            return Path(env).expanduser()
        target = Path(os.environ.get("CARGO_TARGET_DIR") or (self.root / ".target"))
        name = "livenet.dll" if WINDOWS else "liblivenet.so"
        return target / "release" / name

    def ensure_live_key(self, cfg: dict[str, Any]) -> tuple[Path, str]:
        key_file = self.run_dir(cfg) / "key"
        if key_file.exists():
            key = key_file.read_text(encoding="ascii", errors="ignore").strip()
            if key:
                return key_file, key
        key = secrets.token_hex(24)
        _write_private_text(key_file, key + "\n")
        return key_file, key

    def is_running(self) -> bool:
        if self.proc is None:
            return False
        if self.proc.poll() is not None:
            self._cleanup_handles()
            return False
        return True

    def effective_hub_port(self, cfg: dict[str, Any]) -> int:
        hp = cfg.get("hub_port", 0)
        if hp == "auto":
            lp = int(cfg["live_port"])
            return lp + 1 if lp < 65535 else 0
        if not hp:
            return 0
        return int(hp)

    def build_env(self, cfg: dict[str, Any], live_key: str) -> dict[str, str]:
        env = os.environ.copy()
        env["LIVE_ENGINE"] = "openai"
        env["LIVE_BIND"] = str(cfg["live_bind"])
        env["LIVE_PORT"] = str(cfg["live_port"])
        env["LIVE_KEY"] = live_key
        hub_port = self.effective_hub_port(cfg)
        if hub_port > 0:
            env["LIVE_HUB_BIND"] = str(cfg["live_bind"])
            env["LIVE_HUB_PORT"] = str(hub_port)
            env["LIVE_HUB_API_PORT"] = str(cfg.get("hub_api_port", 9010))
            if cfg.get("hub_port") == "auto":
                env["LIVE_HUB_AUTO"] = "1"
            else:
                env.pop("LIVE_HUB_AUTO", None)
        else:
            env["LIVE_HUB_PORT"] = "0"
            env.pop("LIVE_HUB_AUTO", None)
        env["LIVENET"] = str(self.livenet_path())
        env["OPENAI_BASE_URL"] = str(cfg["base_url"])
        env["OPENAI_MODEL"] = str(cfg["model"])
        env["OPENAI_PROFILE"] = str(cfg["profile"])
        env["OPENAI_REASONING_EFFORT"] = str(cfg["reasoning_effort"])
        env["OPENAI_MAX_IMAGE_EDGE"] = str(cfg["max_image_edge"])
        env["OPENAI_IMAGE_FORMAT"] = str(cfg["image_format"])
        env["OPENAI_IMAGE_QUALITY"] = str(cfg["image_quality"])
        if cfg.get("api_key"):
            env["OPENAI_API_KEY"] = str(cfg["api_key"])
        else:
            env.pop("OPENAI_API_KEY", None)
        return env

    def start(self, cfg: dict[str, Any], ready_timeout: float = 30.0) -> tuple[bool, str]:
        if self.is_running():
            return False, f"already running (PID {self.proc.pid}, {self.endpoint})"
        livenet = self.livenet_path()
        if not livenet.is_file():
            return False, f"missing transport library ({livenet.name}); run /setup first"
        py = self.python_bin(cfg)
        run_root = self.run_dir(cfg)
        _mkdir_private(run_root)
        _, key = self.ensure_live_key(cfg)
        self._run_seq += 1
        run = run_root / (
            f"openai-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}-{self._run_seq}-{secrets.token_hex(3)}"
        )
        _mkdir_private(run)
        ready_file = run / "ready"
        ready_file.unlink(missing_ok=True)
        if cfg.get("live_options"):
            (run / "options.json").write_text(json.dumps(cfg["live_options"]), encoding="utf-8")
        (run / "go").touch()
        log_path = run / "server.log"
        if not WINDOWS:
            fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            log_fh = os.fdopen(fd, "wb")
        else:
            log_fh = open(log_path, "wb")
        env = self.build_env(cfg, key)
        try:
            proc = subprocess.Popen(
                [str(py), "-B", "-u", str(self.live / "server.py"), str(run)],
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                env=env,
            )
        except OSError as err:
            log_fh.close()
            return False, f"failed to launch server: {type(err).__name__}: {err}"

        self.proc = proc
        self.run_path = run
        self.log_path = log_path
        self._log_fh = log_fh
        self.started_at = time.time()

        deadline = time.monotonic() + ready_timeout
        try:
            while time.monotonic() < deadline:
                if ready_file.exists():
                    endpoint = f"{cfg['live_bind']}:{cfg['live_port']}"
                    ep_file = run_root / "endpoint"
                    ep_file.write_text(endpoint + "\n", encoding="utf-8")
                    self.endpoint_file = ep_file
                    self.endpoint = endpoint
                    return True, f"started (PID {proc.pid}, listening on {endpoint})"
                if proc.poll() is not None:
                    rc = proc.returncode
                    self._cleanup_handles()
                    tail = self.tail_logs(15)
                    msg = f"server exited early (code {rc})"
                    if tail:
                        msg += "\n" + tail
                    return False, msg
                time.sleep(0.1)
        except BaseException:
            self.stop()
            raise

        self.stop()
        tail = self.tail_logs(15)
        msg = f"timed out waiting for server ready after {ready_timeout:.0f}s"
        if tail:
            msg += "\n" + tail
        return False, msg

    def stop(self) -> tuple[bool, str]:
        if self.proc is None:
            return False, "server is not running"
        proc = self.proc
        pid = proc.pid
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5.0)
        self._remove_endpoint()
        self._cleanup_handles()
        return True, f"stopped (PID {pid})"

    def _remove_endpoint(self) -> None:
        if self.endpoint_file and self.endpoint and self.endpoint_file.exists():
            try:
                if self.endpoint_file.read_text(encoding="utf-8").strip() == self.endpoint:
                    self.endpoint_file.unlink(missing_ok=True)
            except OSError:
                pass
        self.endpoint_file = None
        self.endpoint = None

    def _cleanup_handles(self) -> None:
        if self._log_fh is not None:
            with _suppress_os():
                self._log_fh.close()
            self._log_fh = None
        self.proc = None
        self.started_at = None

    def tail_logs(self, lines: int = 25, max_bytes: int = 65536) -> str:
        if not self.log_path or not self.log_path.exists():
            return ""
        try:
            with open(self.log_path, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - max_bytes), os.SEEK_SET)
                raw = fh.read()
        except OSError:
            return ""
        rows = raw.decode("utf-8", errors="replace").splitlines()
        return "\n".join(rows[-max(1, lines) :])

    def run_setup(self, cfg: dict[str, Any] | None = None) -> tuple[bool, str]:
        venv_dir = self.resolved_venv_dir(cfg)
        env = os.environ.copy()
        env["FLASHCUA_VENV"] = str(venv_dir)
        if WINDOWS:
            cmd = [sys.executable, str(self.live / "windows.py"), "setup"]
        else:
            cmd = ["bash", str(self.live / "openai.sh"), "setup"]
        proc = subprocess.run(cmd, cwd=str(self.root), env=env)
        if proc.returncode == 0:
            return True, f"setup completed (venv: {venv_dir})"
        return False, f"setup failed with exit code {proc.returncode}"


# ---- Interactive slash-command CLI


class InteractiveCLI:
    def __init__(
        self,
        config_path: Path,
        manager: ServerManager | None = None,
        *,
        input_fn: Callable[[str], str] = input,
        secret_fn: Callable[[str], str] = getpass.getpass,
        output_fn: Callable[[str], None] = print,
        probe_fn: Callable[[dict[str, Any]], dict[str, Any]] = probe_server,
        bind_candidates_fn: Callable[[], list[tuple[str, str]]] = detect_bind_candidates,
    ):
        self.config_path = config_path
        self.manager = manager or ServerManager()
        self.input_fn = input_fn
        self.secret_fn = secret_fn
        self.out = output_fn
        self.probe_fn = probe_fn
        self.bind_candidates_fn = bind_candidates_fn
        self.cfg, self.existed = load_config(config_path)
        self.dirty = False

    def _save(self) -> None:
        self.cfg = save_config(self.config_path, self.cfg)
        if self.manager.is_running():
            self.dirty = True
            self.out("Saved. Run /restart to apply changes to the running server.")
        else:
            self.out(f"Saved to {self.config_path}.")

    def print_status(self) -> None:
        running = self.manager.is_running()
        state = (
            f"RUNNING (PID {self.manager.proc.pid}, {self.manager.endpoint})"
            if running and self.manager.proc is not None
            else "STOPPED"
        )
        if running and self.dirty:
            state += " [config changed — /restart needed]"
        edge_label = (
            "0 (original resolution)"
            if self.cfg["max_image_edge"] == 0
            else f"{self.cfg['max_image_edge']} px"
        )
        venv_dir = self.manager.resolved_venv_dir(self.cfg)
        venv_state = "ready" if venv_python_path(venv_dir).is_file() else "not created (run /setup)"
        hub_port = self.manager.effective_hub_port(self.cfg)
        hub_label = (
            f"{self.cfg['live_bind']}:{hub_port} (local API 127.0.0.1:{self.cfg['hub_api_port']})"
            if hub_port > 0
            else "disabled"
        )
        rows = [
            ("Server state", state),
            ("Config file", str(self.config_path)),
            ("Virtualenv", f"{venv_dir} [{venv_state}]"),
            ("OpenAI URL", safe_url(self.cfg["base_url"])),
            ("Model", self.cfg["model"] or "(auto)"),
            ("API key", mask_secret(self.cfg["api_key"])),
            ("Profile / effort", f"{self.cfg['profile']} / {self.cfg['reasoning_effort']}"),
            (
                "Image",
                f"max_edge={edge_label}, {self.cfg['image_format']} q={self.cfg['image_quality']}",
            ),
            ("Relay listen", f"{self.cfg['live_bind']}:{self.cfg['live_port']}"),
            ("Reverse hub", hub_label),
            ("Options", json.dumps(self.cfg["live_options"], ensure_ascii=False)),
        ]
        self.out("=" * 64)
        self.out("FlashCUA Interactive Control")
        self.out("-" * 64)
        for label, value in rows:
            self.out(f"  {label:<18} {value}")
        self.out("=" * 64)
        if is_plaintext_non_loopback(self.cfg["base_url"]):
            self.out(
                f"Note: {safe_url(self.cfg['base_url'])} uses plaintext HTTP; "
                "use HTTPS or a private encrypted tunnel."
            )

    def print_help(self) -> None:
        self.out(
            "\n".join(
                [
                    "Commands (leading '/' is optional):",
                    "  /status                 Show current configuration and relay status",
                    "  /init                   Run guided setup wizard",
                    "  /url [URL]              Set OpenAI-compatible base URL",
                    "  /model [NAME]           Pick from server /v1/models or set model ID",
                    "  /key [clear]            Set API key via hidden prompt (or clear it)",
                    "  /bind [IP]              Pick or set relay bind IP (e.g. 127.0.0.1, 0.0.0.0)",
                    "  /port [PORT]            Set relay port (1..65535)",
                    "  /hub [PORT|auto|off]    Set reverse hub port for multi-PC agents (default off; auto=live_port+1)",
                    "  /devices                List desktop PCs currently connected to the reverse hub",
                    "  /edge [PX]              Set max image long edge (0 = original resolution)",
                    "  /effort [LEVEL]         Set reasoning effort (low|medium|high|max|off|none)",
                    "  /profile [NAME]         Set prompt/coordinate profile (mistral|qwen4|...)",
                    "  /format [jpeg|png]      Set screenshot encoding format",
                    "  /quality [1..95]        Set JPEG quality",
                    "  /options [JSON|clear]   Set extra LIVE_OPTIONS JSON object",
                    "  /venv [PATH]            Pick or set virtualenv directory (e.g. ~/.uvenvs/flashcua)",
                    "  /test                   Test /v1/models connectivity, auth, and latency",
                    "  /setup [VENV_PATH]      Create/update chosen virtualenv and build livenet transport",
                    "  /start | /stop | /restart  Control the FlashCUA Live relay server",
                    "  /logs [N]               Show last N lines of relay server log (default 25)",
                    "  /client [--show-key]    Show Windows/remote client connection details",
                    "  /quit                   Stop managed relay (if running) and exit",
                ]
            )
        )

    def _ask(self, prompt: str, default: str = "") -> str:
        suffix = f" [{default}]" if default else ""
        ans = self.input_fn(f"{prompt}{suffix}: ").strip()
        return ans if ans else default

    def run_wizard(self) -> None:
        self.out("\n--- FlashCUA Setup Wizard (press Enter to keep default) ---")
        draft = dict(self.cfg)
        url_in = self.input_fn(f"OpenAI base URL [{safe_url(draft['base_url'])}]: ").strip()
        if url_in:
            try:
                draft["base_url"] = normalize_base_url(url_in)
            except ValueError as err:
                self.out(f"Invalid URL ({err}); keeping previous value.")
        key_hint = "keep existing" if draft["api_key"] else "optional, Enter to skip"
        key_in = self.secret_fn(f"API key (hidden, {key_hint}): ")
        if key_in:
            draft["api_key"] = key_in

        self.out(f"Checking {safe_url(draft['base_url'])}/models ...")
        probe = self.probe_fn(draft)
        if probe["ok"] and probe["models"]:
            self.out(f"Connected ({probe['latency_ms']:.0f} ms). Available models:")
            for idx, item in enumerate(probe["models"], 1):
                ctx = f" (ctx {item['max_model_len']})" if item.get("max_model_len") else ""
                self.out(f"  {idx}) {item['id']}{ctx}")
            choice = self._ask("Select model number or enter ID", "1")
            if choice.isdigit() and 1 <= int(choice) <= len(probe["models"]):
                draft["model"] = probe["models"][int(choice) - 1]["id"]
            else:
                draft["model"] = choice
        else:
            if probe.get("error"):
                self.out(f"Probe skipped/failed: {probe['error']}")
            draft["model"] = self._ask("Model ID", draft["model"] or "Mistral-5-Nano")

        candidates = self.bind_candidates_fn()
        self.out("Relay bind IP candidates:")
        for idx, (ip, label) in enumerate(candidates, 1):
            self.out(f"  {idx}) {ip} ({label})")
        bind_in = self._ask("Bind IP or number", draft["live_bind"])
        if bind_in.isdigit() and 1 <= int(bind_in) <= len(candidates):
            draft["live_bind"] = candidates[int(bind_in) - 1][0]
        else:
            draft["live_bind"] = bind_in

        port_in = self._ask("Relay port", str(draft["live_port"]))
        try:
            port_val = int(port_in)
            if not (1 <= port_val <= 65535):
                raise ValueError("must be 1..65535")
            draft["live_port"] = port_val
        except ValueError:
            self.out(f"Invalid port {port_in!r}; keeping {draft['live_port']}.")

        edge_in = self._ask("Max image long edge px (0 = original)", str(draft["max_image_edge"]))
        try:
            edge_val = int(edge_in)
            if edge_val < 0:
                raise ValueError("must be >= 0")
            draft["max_image_edge"] = edge_val
        except ValueError:
            self.out(f"Invalid max_image_edge {edge_in!r}; keeping {draft['max_image_edge']}.")

        venv_candidates = detect_venv_candidates(self.manager.root)
        default_venv = draft["venv_dir"] or (venv_candidates[0][0] if venv_candidates else str(self.manager.root / ".venv"))
        self.out("Virtualenv path candidates:")
        for idx, (vp, label) in enumerate(venv_candidates, 1):
            self.out(f"  {idx}) {vp} ({label})")
        venv_in = self._ask("Virtualenv path or number", default_venv)
        if venv_in.isdigit() and 1 <= int(venv_in) <= len(venv_candidates):
            draft["venv_dir"] = str(resolve_venv_path(venv_candidates[int(venv_in) - 1][0], Path.cwd()))
        else:
            draft["venv_dir"] = str(resolve_venv_path(venv_in, Path.cwd()))

        try:
            self.cfg = validate_config(draft)
        except ValueError as err:
            self.out(f"Wizard validation error: {err}. Configuration unchanged.")
            return
        self._save()

    def _cmd_url(self, args: list[str]) -> None:
        if args:
            raw = args[0].strip()
        else:
            raw = self.input_fn(f"OpenAI base URL [{safe_url(self.cfg['base_url'])}]: ").strip()
            if not raw:
                self.out("URL unchanged.")
                return
        try:
            norm = normalize_base_url(raw)
        except ValueError as err:
            self.out(f"Error: {err}")
            return
        if not norm:
            self.out("Error: URL cannot be empty.")
            return
        self.cfg["base_url"] = norm
        if is_plaintext_non_loopback(norm):
            self.out(
                f"WARNING: {safe_url(norm)} uses plaintext HTTP; "
                "screenshots and API keys are unencrypted unless routed over a trusted tunnel."
            )
        self._save()

    def _cmd_model(self, args: list[str]) -> None:
        if args:
            self.cfg["model"] = args[0].strip()
            self._save()
            return
        probe = self.probe_fn(self.cfg)
        if probe["ok"] and probe["models"]:
            self.out(f"Models on {safe_url(self.cfg['base_url'])} ({probe['latency_ms']:.0f} ms):")
            for idx, item in enumerate(probe["models"], 1):
                ctx = f" (ctx {item['max_model_len']})" if item.get("max_model_len") else ""
                mark = " *" if item["id"] == self.cfg["model"] else ""
                self.out(f"  {idx}) {item['id']}{ctx}{mark}")
            choice = self._ask("Pick number or enter model ID", self.cfg["model"] or "1")
            if choice.isdigit() and 1 <= int(choice) <= len(probe["models"]):
                self.cfg["model"] = probe["models"][int(choice) - 1]["id"]
            else:
                self.cfg["model"] = choice
            self._save()
            return
        if probe.get("error"):
            self.out(f"Could not fetch model list: {probe['error']}")
        manual = self._ask("Model ID", self.cfg["model"])
        if manual:
            self.cfg["model"] = manual
            self._save()

    def _cmd_key(self, args: list[str]) -> None:
        if args == ["clear"]:
            self.cfg["api_key"] = ""
            self._save()
            return
        if args:
            self.out("Refused: do not pass API keys as command arguments (it stays in history). Run '/key' alone.")
            return
        val = self.secret_fn("Enter API key (hidden, empty cancels): ")
        if not val:
            self.out("API key unchanged. Use '/key clear' to remove it.")
            return
        self.cfg["api_key"] = val
        self._save()

    def _cmd_bind(self, args: list[str]) -> None:
        if args:
            self.cfg["live_bind"] = args[0].strip()
            self._save()
            return
        candidates = self.bind_candidates_fn()
        for idx, (ip, label) in enumerate(candidates, 1):
            mark = " *" if ip == self.cfg["live_bind"] else ""
            self.out(f"  {idx}) {ip} ({label}){mark}")
        choice = self._ask("Bind IP or number", self.cfg["live_bind"])
        if choice.isdigit() and 1 <= int(choice) <= len(candidates):
            self.cfg["live_bind"] = candidates[int(choice) - 1][0]
        else:
            self.cfg["live_bind"] = choice
        self._save()

    def _cmd_int_field(self, field: str, label: str, args: list[str], minimum: int, maximum: int | None = None) -> None:
        raw = args[0] if args else self._ask(label, str(self.cfg[field]))
        try:
            value = int(raw)
        except ValueError:
            self.out(f"Error: {field} must be an integer.")
            return
        if value < minimum or (maximum is not None and value > maximum):
            bound = f"{minimum}..{maximum}" if maximum is not None else f">= {minimum}"
            self.out(f"Error: {field} must be {bound}.")
            return
        self.cfg[field] = value
        self._save()

    def _cmd_choice_field(self, field: str, choices: tuple[str, ...], args: list[str]) -> None:
        raw = (args[0] if args else self._ask(f"{field} ({'/'.join(choices)})", str(self.cfg[field]))).strip().lower()
        if raw not in choices:
            self.out(f"Error: {field} must be one of: {', '.join(choices)}")
            return
        self.cfg[field] = raw
        self._save()

    def _cmd_options(self, args: list[str]) -> None:
        if not args:
            self.out(f"live_options = {json.dumps(self.cfg['live_options'], ensure_ascii=False)}")
            return
        if args == ["clear"]:
            self.cfg["live_options"] = {}
            self._save()
            return
        raw = " ".join(args)
        try:
            parsed = json.loads(raw)
        except ValueError as err:
            self.out(f"Error: invalid JSON ({err})")
            return
        if not isinstance(parsed, dict):
            self.out("Error: live_options must be a JSON object, e.g. {\"dump\": false}")
            return
        self.cfg["live_options"] = parsed
        self._save()

    def _cmd_venv(self, args: list[str]) -> None:
        if args:
            self.cfg["venv_dir"] = str(resolve_venv_path(args[0], Path.cwd()))
            self._save()
            return
        candidates = detect_venv_candidates(self.manager.root)
        current = str(self.manager.resolved_venv_dir(self.cfg))
        for idx, (vp, label) in enumerate(candidates, 1):
            mark = " *" if vp == current else ""
            self.out(f"  {idx}) {vp} ({label}){mark}")
        raw = self.input_fn(f"Virtualenv path or number [{current}]: ").strip()
        if not raw:
            self.out("Virtualenv path unchanged.")
            return
        if raw.isdigit() and 1 <= int(raw) <= len(candidates):
            self.cfg["venv_dir"] = str(resolve_venv_path(candidates[int(raw) - 1][0], Path.cwd()))
        else:
            self.cfg["venv_dir"] = str(resolve_venv_path(raw, Path.cwd()))
        self._save()

    def _cmd_setup(self, args: list[str]) -> None:
        if args:
            self.cfg["venv_dir"] = str(resolve_venv_path(args[0], Path.cwd()))
            self._save()
        elif not self.cfg.get("venv_dir"):
            candidates = detect_venv_candidates(self.manager.root)
            default_venv = candidates[0][0] if candidates else str(self.manager.root / ".venv")
            self.out("Select virtualenv install path:")
            for idx, (vp, label) in enumerate(candidates, 1):
                self.out(f"  {idx}) {vp} ({label})")
            choice = self._ask("Virtualenv path or number", default_venv)
            if choice.isdigit() and 1 <= int(choice) <= len(candidates):
                self.cfg["venv_dir"] = str(resolve_venv_path(candidates[int(choice) - 1][0], Path.cwd()))
            else:
                self.cfg["venv_dir"] = str(resolve_venv_path(choice, Path.cwd()))
            self._save()
        else:
            current = str(self.manager.resolved_venv_dir(self.cfg))
            ans = self.input_fn(f"Install into virtualenv [{current}] (Enter to confirm, or type another path): ").strip()
            if ans:
                self.cfg["venv_dir"] = str(resolve_venv_path(ans, Path.cwd()))
                self._save()
        ok, msg = self.manager.run_setup(self.cfg)
        self.out(f"{'OK' if ok else 'FAIL'}: {msg}")

    def _cmd_test(self) -> bool:
        res = self.probe_fn(self.cfg)
        if not res["ok"]:
            self.out(f"FAIL ({res['latency_ms']:.0f} ms): {res['error']}")
            return False
        ids = [m["id"] for m in res["models"]]
        self.out(f"OK ({res['latency_ms']:.0f} ms) {safe_url(self.cfg['base_url'])} -> models: {', '.join(ids) or '(none)'}")
        if self.cfg["model"] and ids and self.cfg["model"] not in ids:
            self.out(f"WARNING: configured model {self.cfg['model']!r} not in server list. Run /model to switch.")
            return False
        for m in res["models"]:
            if m["id"] == self.cfg["model"] and m.get("max_model_len"):
                self.out(f"  context length: {m['max_model_len']}")
        return True

    def _cmd_hub(self, args: list[str]) -> None:
        cur = self.cfg.get("hub_port", 0)
        cur_str = "auto" if cur == "auto" else ("off" if not cur else str(cur))
        raw = (args[0] if args else self._ask("Reverse hub port (auto / off / 1..65535)", cur_str)).strip().lower()
        if raw in ("auto", "default"):
            self.cfg["hub_port"] = "auto"
            self._save()
            return
        if raw in ("off", "none", "0", "false"):
            self.cfg["hub_port"] = 0
            self._save()
            return
        try:
            val = int(raw)
        except ValueError:
            self.out("Error: hub port must be 'auto', 'off', or 1..65535.")
            return
        if not (1 <= val <= 65535):
            self.out("Error: hub port must be between 1 and 65535.")
            return
        self.cfg["hub_port"] = val
        self._save()

    def _cmd_devices(self) -> None:
        ctrl_file = (
            Path(os.environ["APPDATA"]) / "FlashCUA" / "control.json"
            if WINDOWS and os.environ.get("APPDATA")
            else Path.home() / ".config" / "flashcua" / "control.json"
        )
        if not ctrl_file.is_file():
            self.out("Hub control API is not active (run /start first).")
            return
        try:
            info = json.loads(ctrl_file.read_text(encoding="utf-8-sig"))
            url = str(info.get("url") or "").rstrip("/")
            token = str(info.get("token") or "")
            if not url:
                self.out("Hub control API URL is missing in control.json.")
                return
            req = urllib.request.Request(
                url + "/v1/devices",
                headers={"Accept": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})},
                method="GET",
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler)
            with opener.open(req, timeout=5.0) as resp:
                data = json.loads(resp.read(262144).decode("utf-8"))
        except Exception as err:
            self.out(f"Could not query hub devices: {err}")
            return
        devs = data.get("devices") or []
        if not devs:
            self.out("No FlashCUA desktop PCs connected yet.")
            return
        self.out(f"Connected PCs ({len(devs)}):")
        for d in devs:
            state = "BUSY" if d.get("busy") else "idle"
            screens = len(d.get("screens") or [])
            self.out(f"  - {d.get('name')} [id={d.get('device_id')}, {state}, {screens} screen(s)]")

    def _cmd_client(self, args: list[str]) -> None:
        show_key = "--show-key" in args
        key_file, key = self.manager.ensure_live_key(self.cfg)
        bind = self.cfg["live_bind"]
        host = "<this-server-ip>" if bind == "0.0.0.0" else bind
        endpoint = f"{host}:{self.cfg['live_port']}"
        self.out(f"Relay endpoint : {endpoint}")
        self.out(f"Key file       : {key_file}")
        self.out(f"LIVE_KEY       : {key if show_key else mask_secret(key)}")
        if not show_key:
            self.out("  (Run '/client --show-key' to display the full LIVE_KEY.)")
        self.out("Windows desktop panel:")
        self.out(f"  $env:LIVE_KEY='<key>'; python live/windows.py panel --relay {endpoint}")
        self.out("Headless test client:")
        self.out(f"  LIVE_KEY='<key>' python live/client.py {endpoint}")

    def handle_line(self, line: str) -> bool:
        """Process one command line. Returns False when the session should exit."""
        try:
            return self._dispatch_line(line)
        except (OSError, ValueError, TypeError) as err:
            self.out(f"Error: {err}")
            return True

    def _dispatch_line(self, line: str) -> bool:
        stripped = line.strip()
        if not stripped:
            return True
        head, _, rest = stripped.partition(" ")
        cmd_raw = head.lower()
        if not cmd_raw.startswith("/"):
            cmd_raw = "/" + cmd_raw
        if cmd_raw == "/options":
            rest_clean = rest.strip()
            self._cmd_options([rest_clean] if rest_clean else [])
            return True
        try:
            parts = shlex.split(stripped)
        except ValueError as err:
            self.out(f"Parse error: {err}")
            return True
        cmd = parts[0].lower()
        if not cmd.startswith("/"):
            cmd = "/" + cmd
        args = parts[1:]

        if cmd in ("/quit", "/exit", "/q"):
            if self.manager.is_running():
                _, msg = self.manager.stop()
                self.out(f"Relay {msg}.")
            return False
        if cmd in ("/help", "/?"):
            self.print_help()
        elif cmd == "/status":
            self.print_status()
        elif cmd == "/init":
            self.run_wizard()
            self.print_status()
        elif cmd == "/url":
            self._cmd_url(args)
        elif cmd == "/model":
            self._cmd_model(args)
        elif cmd == "/key":
            self._cmd_key(args)
        elif cmd == "/bind":
            self._cmd_bind(args)
        elif cmd == "/port":
            self._cmd_int_field("live_port", "Relay port", args, 1, 65535)
        elif cmd == "/hub":
            self._cmd_hub(args)
        elif cmd == "/devices":
            self._cmd_devices()
        elif cmd == "/edge":
            self._cmd_int_field("max_image_edge", "Max image edge (0=original)", args, 0, None)
        elif cmd == "/effort":
            self._cmd_choice_field("reasoning_effort", SUPPORTED_EFFORTS, args)
        elif cmd == "/profile":
            self._cmd_choice_field("profile", SUPPORTED_PROFILES, args)
        elif cmd == "/format":
            self._cmd_choice_field("image_format", SUPPORTED_FORMATS, args)
        elif cmd == "/quality":
            self._cmd_int_field("image_quality", "JPEG quality (1..95)", args, 1, 95)
        elif cmd == "/options":
            self._cmd_options(args)
        elif cmd == "/venv":
            self._cmd_venv(args)
        elif cmd == "/test":
            self._cmd_test()
        elif cmd == "/setup":
            self._cmd_setup(args)
        elif cmd == "/start":
            ok, msg = self.manager.start(self.cfg)
            if ok:
                self.dirty = False
            self.out(f"{'OK' if ok else 'FAIL'}: {msg}")
        elif cmd == "/stop":
            ok, msg = self.manager.stop()
            self.dirty = False
            self.out(f"{'OK' if ok else 'FAIL'}: {msg}")
        elif cmd == "/restart":
            if self.manager.is_running():
                self.manager.stop()
            ok, msg = self.manager.start(self.cfg)
            if ok:
                self.dirty = False
            self.out(f"{'OK' if ok else 'FAIL'}: {msg}")
        elif cmd == "/logs":
            n = int(args[0]) if args and args[0].isdigit() else 25
            text = self.manager.tail_logs(n)
            self.out(text if text else "(no relay logs yet)")
        elif cmd == "/client":
            self._cmd_client(args)
        else:
            self.out(f"Unknown command: {cmd}. Type /help for available commands.")
        return True

    def _setup_readline(self) -> None:
        if readline is None:
            return

        def completer(text: str, state: int) -> str | None:
            matches = [c for c in COMMANDS if c.startswith(text)]
            return matches[state] if state < len(matches) else None

        readline.set_completer(completer)
        readline.parse_and_bind("tab: complete")

    def loop(self, *, force_init: bool = False) -> int:
        self._setup_readline()
        atexit.register(self.manager.stop)
        with _sigterm_guard():
            try:
                if force_init or (not self.existed and sys.stdin.isatty()):
                    self.run_wizard()
                self.print_status()
                self.out(
                    "Type /help for commands, /test to check the server, /start to launch the relay, /quit to exit."
                )
                while True:
                    tag = f"running :{self.cfg['live_port']}" if self.manager.is_running() else "stopped"
                    try:
                        line = self.input_fn(f"flashcua [{tag}] > ")
                    except KeyboardInterrupt:
                        self.out("")
                        continue
                    except EOFError:
                        self.out("")
                        if self.manager.is_running():
                            _, msg = self.manager.stop()
                            self.out(f"Relay {msg}.")
                        break
                    if not self.handle_line(line):
                        break
            except _TerminateSignal:
                pass
            finally:
                if self.manager.is_running():
                    self.manager.stop()
        return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Interactive launcher and control CLI for FlashCUA Live.")
    ap.add_argument("--config", type=Path, default=None, help="Path to JSON config file.")
    ap.add_argument("--init", action="store_true", help="Run the interactive setup wizard immediately.")
    ap.add_argument("--status", action="store_true", help="Print current configuration and exit.")
    ap.add_argument("--test", action="store_true", help="Test /v1/models connectivity and exit.")
    ap.add_argument("--serve", action="store_true", help="Start the relay in the foreground until Ctrl-C.")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    cfg_path = args.config.expanduser() if args.config else default_config_path()
    try:
        cli = InteractiveCLI(cfg_path)
    except (OSError, ValueError, TypeError) as err:
        print(f"Configuration error: {err}", file=sys.stderr)
        return 2
    if args.status:
        cli.print_status()
        return 0
    if args.test:
        return 0 if cli._cmd_test() else 1
    if args.serve:
        stop_flag = False

        def _handle_sigint(_sig, _frame):
            nonlocal stop_flag
            stop_flag = True
            raise KeyboardInterrupt

        prev_int = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, _handle_sigint)
        with _sigterm_guard():
            try:
                ok, msg = cli.manager.start(cli.cfg)
                print(f"{'OK' if ok else 'FAIL'}: {msg}", flush=True)
                if not ok:
                    return 1
                while not stop_flag and cli.manager.is_running():
                    time.sleep(0.2)
            except (KeyboardInterrupt, _TerminateSignal):
                pass
            finally:
                cli.manager.stop()
                signal.signal(signal.SIGINT, prev_int)
        return 0
    return cli.loop(force_init=args.init)


if __name__ == "__main__":
    raise SystemExit(main())
