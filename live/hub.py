"""Reverse multi-PC control hub for FlashCUA.

Allows any number of desktop FlashCUA.exe clients (behind NAT/firewalls on LAN,
Tailscale, WireGuard, or VPN) to maintain an outbound authenticated control
channel to the FlashCUA relay server using the same LIVE_KEY they already share
for visual sessions.

On the relay server, HubServer exposes the standard FlashCUA HTTP Control API
on 127.0.0.1 (auto-discovered via ~/.config/flashcua/control.json) so a server-
hosted orchestrator (such as Hermes Agent) can inspect all connected PCs and
dispatch tasks to any specific PC without opening inbound ports on Windows.

Security properties (100% Python stdlib):
  - Plaintext TCP hub connections are restricted strictly to loopback and
    private LAN/VPN/WireGuard/Tailscale interfaces (blocks 0.0.0.0 and public IPs).
  - Mutual HMAC-SHA256 challenge-response authentication derived from LIVE_KEY
    (prevents both unauthenticated clients and spoofed hub servers).
  - All routing metadata (device name, hostname, screens, busy state) is sent
    and registered ONLY inside the authenticated signed channel after handshake.
  - Session-keyed per-message HMAC-SHA256 with strict directional monotonic
    sequence numbers (prevents replay, reflection, and mid-stream injection).
  - Total handshake deadline, small pre-auth line cap (4 KiB), per-IP handshake
    concurrency cap, and 256 KiB post-auth line cap.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import threading
import time
from typing import Any, Callable

import control_api


PROTOCOL_VERSION = 1
HANDSHAKE_MAX_LINE_BYTES = 4096
MAX_LINE_BYTES = 262144
HANDSHAKE_TIMEOUT_S = 5.0
HEARTBEAT_INTERVAL_S = 15.0
HEARTBEAT_TIMEOUT_S = 45.0
RUN_ACK_TIMEOUT_S = 8.0
CLIENT_ACCEPT_TIMEOUT_S = 4.5
RELEASE_ACK_TIMEOUT_S = 2.5
MAX_DEVICES = 64
MAX_UNAUTH_CONNS = 16
MAX_UNAUTH_PER_IP = 4
MAX_JOBS = 128
RECONNECT_MIN_S = 1.0
RECONNECT_MAX_S = 15.0


class ProtocolError(RuntimeError):
    """Raised on malformed, oversized, unauthenticated, or out-of-order hub frames."""


def _canonical_json(obj: dict[str, Any]) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _hmac_hex(key: bytes, payload: bytes) -> str:
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def _hmac_bytes(key: bytes, payload: bytes) -> bytes:
    return hmac.new(key, payload, hashlib.sha256).digest()


def _clean_text(value: Any, max_len: int = 128) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = "".join(ch for ch in value.strip() if ch.isprintable())
    return cleaned[:max_len]


def _clean_screens(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw[:32]:
        txt = _clean_text(str(item), 128)
        if txt:
            out.append(txt)
    return out


def is_allowed_hub_host(host: str) -> bool:
    """Allow plaintext hub connections only to localhost or explicit numeric private/VPN IPs."""
    h = str(host or "").strip().lower().rstrip(".")
    if not h:
        return False
    if h == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    return control_api.is_allowed_plaintext_bind(str(ip))


def parse_host_port(addr: str | None) -> tuple[str, int] | None:
    """Parse 'host:port' or '[ipv6]:port' (stripping optional http/https scheme)."""
    text = str(addr or "").strip()
    if not text:
        return None
    for prefix in ("http://", "https://"):
        if text.lower().startswith(prefix):
            text = text[len(prefix):]
    text = text.rstrip("/")
    if not text:
        return None
    if text.startswith("["):
        end = text.find("]")
        if end < 0 or end + 2 > len(text) or text[end + 1] != ":":
            return None
        host = text[1:end].strip()
        port_raw = text[end + 2:].strip()
    else:
        if ":" not in text:
            return None
        host, port_raw = text.rsplit(":", 1)
        host = host.strip()
        port_raw = port_raw.strip()
        if ":" in host:
            return None
    if not host:
        return None
    try:
        port = int(port_raw)
    except ValueError:
        return None
    if not (1 <= port <= 65535):
        return None
    return host, port


def format_host_port(host: str, port: int) -> str:
    if ":" in host and not host.startswith("["):
        return f"[{host}]:{port}"
    return f"{host}:{port}"


def derive_hub_address(relay: str | None, override: str | None = None) -> tuple[str, int] | None:
    """Resolve the reverse hub address from explicit override or relay port + 1."""
    ov = str(override or "").strip()
    if ov:
        if ov.lower() in ("off", "none", "0", "false", "disabled"):
            return None
        return parse_host_port(ov)
    parsed = parse_host_port(relay)
    if parsed is None:
        return None
    host, port = parsed
    if port >= 65535:
        return None
    return host, port + 1


def _client_auth_tag(key: bytes, nonce_s: str, nonce_c: str, device_id: str) -> str:
    msg = f"flashcua-hub-v1:client:{nonce_s}:{nonce_c}:{device_id}".encode("utf-8")
    return _hmac_hex(key, msg)


def _server_auth_tag(key: bytes, nonce_s: str, nonce_c: str, device_id: str) -> str:
    msg = f"flashcua-hub-v1:server:{nonce_s}:{nonce_c}:{device_id}".encode("utf-8")
    return _hmac_hex(key, msg)


def _derive_session_key(key: bytes, nonce_s: str, nonce_c: str, device_id: str) -> bytes:
    msg = f"flashcua-hub-v1:session:{nonce_s}:{nonce_c}:{device_id}".encode("utf-8")
    return _hmac_bytes(key, msg)


class _LineReader:
    """Bounded newline-delimited JSON reader with optional total monotonic deadline."""

    def __init__(self, sock: socket.socket, max_bytes: int = MAX_LINE_BYTES):
        self._sock = sock
        self.max_bytes = max_bytes
        self._buf = bytearray()

    def recv_json(
        self,
        timeout: float | None = None,
        *,
        deadline: float | None = None,
    ) -> dict[str, Any] | None:
        while True:
            nl = self._buf.find(b"\n")
            if nl >= 0:
                if nl > self.max_bytes:
                    raise ProtocolError("Hub frame exceeded maximum size")
                line = bytes(self._buf[:nl])
                del self._buf[: nl + 1]
                try:
                    parsed = json.loads(line.decode("utf-8"))
                except Exception as exc:
                    raise ProtocolError(f"Invalid JSON frame: {exc}") from exc
                if not isinstance(parsed, dict):
                    raise ProtocolError("Hub frame must be a JSON object")
                return parsed
            if len(self._buf) > self.max_bytes:
                raise ProtocolError("Hub frame exceeded maximum size")
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise socket.timeout("Hub frame deadline exceeded")
                eff_timeout = rem if timeout is None else min(timeout, rem)
            else:
                eff_timeout = timeout
            self._sock.settimeout(eff_timeout)
            chunk = self._sock.recv(min(16384, self.max_bytes + 1 - len(self._buf)))
            if not chunk:
                if self._buf:
                    raise ProtocolError("Truncated frame before EOF")
                return None
            self._buf.extend(chunk)


def _encode_json_line(obj: dict[str, Any], *, max_bytes: int = MAX_LINE_BYTES) -> bytes:
    raw = (json.dumps(obj, separators=(",", ":"), ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    if len(raw) > max_bytes:
        raise ProtocolError("Outbound hub frame exceeded maximum size")
    return raw


def _send_raw_json(sock: socket.socket, obj: dict[str, Any], *, max_bytes: int = MAX_LINE_BYTES) -> None:
    raw = _encode_json_line(obj, max_bytes=max_bytes)
    sock.sendall(raw)


class _SignedChannel:
    """Post-handshake authenticated JSON channel with directional monotonic sequence numbers."""

    def __init__(
        self,
        sock: socket.socket,
        reader: _LineReader,
        session_key: bytes,
        *,
        tx_dir: str,
        rx_dir: str,
    ):
        self.sock = sock
        self._reader = reader
        self._key = session_key
        self._tx_dir = tx_dir
        self._rx_dir = rx_dir
        self._tx_lock = threading.Lock()
        self._tx_seq = 0
        self._rx_seq = 0
        self._closed = False

    def send(self, msg: dict[str, Any]) -> None:
        with self._tx_lock:
            if self._closed:
                raise OSError("Channel is closed")
            next_seq = self._tx_seq + 1
            # Serialize and validate frame size BEFORE committing sequence number.
            body = _canonical_json(msg)
            mac = _hmac_hex(self._key, f"{self._tx_dir}:{next_seq}:{body}".encode("utf-8"))
            raw = _encode_json_line({"seq": next_seq, "msg": msg, "mac": mac})
            try:
                self.sock.sendall(raw)
            except OSError:
                self._closed = True
                try:
                    self.sock.close()
                except OSError:
                    pass
                raise
            self._tx_seq = next_seq

    def recv(self, timeout: float | None = None, *, deadline: float | None = None) -> dict[str, Any] | None:
        env = self._reader.recv_json(timeout=timeout, deadline=deadline)
        if env is None:
            return None
        seq = env.get("seq")
        msg = env.get("msg")
        mac = env.get("mac")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq != self._rx_seq + 1:
            raise ProtocolError(f"Out-of-order hub sequence (got {seq!r}, expected {self._rx_seq + 1})")
        if not isinstance(msg, dict) or not isinstance(mac, str):
            raise ProtocolError("Malformed signed hub envelope")
        body = _canonical_json(msg)
        expected = _hmac_hex(self._key, f"{self._rx_dir}:{seq}:{body}".encode("utf-8"))
        if not hmac.compare_digest(mac.encode("ascii", errors="ignore"), expected.encode("ascii")):
            raise ProtocolError("Invalid hub message MAC")
        self._rx_seq = seq
        return msg

    def close(self) -> None:
        with self._tx_lock:
            if self._closed:
                return
            self._closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


# ---- Server side (runs inside live/server.py on the relay host)


class _ConnectedDevice:
    def __init__(
        self,
        *,
        device_id: str,
        name: str,
        hostname: str,
        platform: str,
        screens: list[str],
        selected_screen: int,
        busy: bool,
        has_session: bool,
        peer: str,
        channel: _SignedChannel,
    ):
        self.device_id = device_id
        self.name = name
        self.hostname = hostname
        self.platform = platform
        self.screens = screens
        self.selected_screen = selected_screen
        self.busy = busy
        self.has_session = has_session
        self.peer = peer
        self.channel = channel
        now = time.monotonic()
        self.connected_at = now
        self.last_rx = now
        self.active_job_id: str | None = None
        self.pending_reqs: dict[str, dict[str, Any]] = {}
        self.cmd_lock = threading.Lock()

    def summary(self) -> dict[str, Any]:
        now = time.monotonic()
        return {
            "device_id": self.device_id,
            "name": self.name,
            "hostname": self.hostname,
            "platform": self.platform,
            "busy": self.busy,
            "has_session": self.has_session,
            "screens": list(self.screens),
            "selected_screen": self.selected_screen,
            "connected_s": round(max(0.0, now - self.connected_at), 1),
            "last_seen_s": round(max(0.0, now - self.last_rx), 1),
            "active_job_id": self.active_job_id,
        }


class HubServer:
    """Accepts outbound FlashCUA desktop clients and serves local HTTP Control API."""

    def __init__(
        self,
        *,
        agent_bind: str,
        agent_port: int,
        live_key: str,
        api_bind: str = control_api.DEFAULT_BIND,
        api_port: int = control_api.DEFAULT_PORT,
        api_token: str = "",
        discovery_path: Path | None = None,
        heartbeat_interval: float = HEARTBEAT_INTERVAL_S,
        heartbeat_timeout: float = HEARTBEAT_TIMEOUT_S,
        handshake_timeout: float = HANDSHAKE_TIMEOUT_S,
        run_ack_timeout: float = RUN_ACK_TIMEOUT_S,
        on_release_relay: Callable[..., bool] | None = None,
        get_relay_epoch: Callable[[], int] | None = None,
        begin_release_relay: Callable[[int], tuple[str, Any]] | None = None,
        wait_release_relay: Callable[[Any], bool] | None = None,
    ):
        if not live_key or not str(live_key).strip():
            raise ValueError("HubServer requires a non-empty live_key")
        self.agent_bind = control_api.validate_bind_host(agent_bind, strict=True)
        self.agent_port = int(agent_port)
        self._key = str(live_key).strip().encode("utf-8")
        self.api_bind = control_api.validate_bind_host(api_bind, strict=True)
        self.api_port = int(api_port)
        self._api_token = str(api_token or "").strip()
        self._discovery_path = discovery_path or control_api.control_discovery_path()
        self._heartbeat_interval = max(0.2, float(heartbeat_interval))
        self._heartbeat_timeout = max(self._heartbeat_interval * 2.0, float(heartbeat_timeout))
        self._handshake_timeout = max(0.5, float(handshake_timeout))
        self._run_ack_timeout = max(0.5, float(run_ack_timeout))
        self._on_release_relay = on_release_relay
        self._get_relay_epoch = get_relay_epoch
        self._begin_release_relay = begin_release_relay
        self._wait_release_relay = wait_release_relay

        self._lock = threading.Lock()
        self._devices: dict[str, _ConnectedDevice] = {}
        self._unreleased_relay_devices: dict[str, set[int | None]] = {}
        self._jobs: dict[str, dict[str, Any]] = {}
        self._unauth_total = 0
        self._unauth_by_ip: dict[str, int] = {}
        self._stop_ev = threading.Event()
        self._sock: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._hb_thread: threading.Thread | None = None
        self.control_server: control_api.ControlServer | None = None

    @property
    def api_url(self) -> str:
        return self.control_server.url if self.control_server is not None else ""

    @property
    def api_token(self) -> str:
        return self.control_server.token if self.control_server is not None else ""

    def start(self) -> bool:
        self._stop_ev.clear()
        family = socket.AF_INET6 if ":" in self.agent_bind else socket.AF_INET
        srv = socket.socket(family, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            srv.bind((self.agent_bind, self.agent_port))
            srv.listen(32)
            srv.settimeout(0.5)
        except OSError:
            srv.close()
            raise
        self._sock = srv
        self.agent_port = int(srv.getsockname()[1])

        token = self._api_token
        if not token:
            cfg = control_api.load_or_create_control_config()
            token = cfg["token"]
        self.control_server = control_api.ControlServer(
            on_status=self._api_status,
            on_run=self._api_run,
            on_stop=self._api_stop,
            on_job=self._api_job,
            on_devices=self._api_devices,
            discovery_path=self._discovery_path,
        )
        ok = self.control_server.start(
            enabled=True,
            bind=self.api_bind,
            port=self.api_port,
            token=token,
        )
        if not ok:
            err = self.control_server.last_error
            self.stop()
            raise OSError(f"Failed to start hub control API on {self.api_bind}:{self.api_port}: {err}")
        self.api_port = self.control_server.port

        self._accept_thread = threading.Thread(target=self._accept_loop, name="FlashCUA hub accept", daemon=True)
        self._hb_thread = threading.Thread(target=self._heartbeat_loop, name="FlashCUA hub heartbeat", daemon=True)
        self._accept_thread.start()
        self._hb_thread.start()
        return True

    def stop(self) -> None:
        self._stop_ev.set()
        if self.control_server is not None:
            self.control_server.stop()
            self.control_server = None
        srv, self._sock = self._sock, None
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass
        with self._lock:
            devs = list(self._devices.values())
            self._devices.clear()
        for dev in devs:
            dev.channel.close()
            self._fail_device_pending(dev, f"Hub shut down while '{dev.name}' was connected")
        for t in (self._accept_thread, self._hb_thread):
            if t is not None and t.is_alive():
                t.join(timeout=2.0)
        self._accept_thread = None
        self._hb_thread = None

    def devices_snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            devs = sorted(self._devices.values(), key=lambda d: (d.name.lower(), d.device_id))
            return [d.summary() for d in devs]

    def _acquire_unauth_slot(self, ip: str) -> bool:
        with self._lock:
            if self._unauth_total >= MAX_UNAUTH_CONNS:
                return False
            cur_ip = self._unauth_by_ip.get(ip, 0)
            if cur_ip >= MAX_UNAUTH_PER_IP:
                return False
            self._unauth_total += 1
            self._unauth_by_ip[ip] = cur_ip + 1
            return True

    def _release_unauth_slot(self, ip: str) -> None:
        with self._lock:
            if self._unauth_total > 0:
                self._unauth_total -= 1
            cur_ip = self._unauth_by_ip.get(ip, 0)
            if cur_ip <= 1:
                self._unauth_by_ip.pop(ip, None)
            else:
                self._unauth_by_ip[ip] = cur_ip - 1

    def _accept_loop(self) -> None:
        while not self._stop_ev.is_set():
            srv = self._sock
            if srv is None:
                break
            try:
                conn, addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                if self._stop_ev.is_set() or self._sock is None:
                    break
                time.sleep(0.1)
                continue
            peer_ip = str(addr[0]) if isinstance(addr, tuple) and len(addr) >= 1 else "unknown"
            peer = f"{addr[0]}:{addr[1]}" if isinstance(addr, tuple) and len(addr) >= 2 else str(addr)
            if not self._acquire_unauth_slot(peer_ip):
                try:
                    conn.close()
                except OSError:
                    pass
                continue
            t = threading.Thread(
                target=self._handle_conn,
                args=(conn, peer, peer_ip),
                name=f"FlashCUA hub peer {peer}",
                daemon=True,
            )
            t.start()

    def _handle_conn(self, conn: socket.socket, peer: str, peer_ip: str) -> None:
        dev: _ConnectedDevice | None = None
        slot_held = True
        channel: _SignedChannel | None = None
        try:
            try:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            hs_deadline = time.monotonic() + self._handshake_timeout
            reader = _LineReader(conn, max_bytes=HANDSHAKE_MAX_LINE_BYTES)
            nonce_s = secrets.token_hex(16)
            conn.settimeout(self._handshake_timeout)
            _send_raw_json(
                conn,
                {"type": "challenge", "protocol": PROTOCOL_VERSION, "nonce": nonce_s},
                max_bytes=HANDSHAKE_MAX_LINE_BYTES,
            )
            hello = reader.recv_json(deadline=hs_deadline)
            if not hello or hello.get("type") != "hello":
                _send_raw_json(conn, {"type": "error", "error": "expected hello"}, max_bytes=HANDSHAKE_MAX_LINE_BYTES)
                return
            if hello.get("protocol") != PROTOCOL_VERSION:
                _send_raw_json(conn, {"type": "error", "error": "unsupported protocol version"}, max_bytes=HANDSHAKE_MAX_LINE_BYTES)
                return
            device_id = _clean_text(hello.get("device_id"), 64)
            nonce_c = _clean_text(hello.get("nonce"), 64)
            auth = hello.get("auth")
            if not device_id or not nonce_c or not isinstance(auth, str):
                _send_raw_json(conn, {"type": "error", "error": "invalid hello fields"}, max_bytes=HANDSHAKE_MAX_LINE_BYTES)
                return
            expected = _client_auth_tag(self._key, nonce_s, nonce_c, device_id)
            if not hmac.compare_digest(auth.encode("ascii", errors="ignore"), expected.encode("ascii")):
                _send_raw_json(conn, {"type": "error", "error": "unauthorized"}, max_bytes=HANDSHAKE_MAX_LINE_BYTES)
                return

            srv_auth = _server_auth_tag(self._key, nonce_s, nonce_c, device_id)
            _send_raw_json(
                conn,
                {
                    "type": "welcome",
                    "protocol": PROTOCOL_VERSION,
                    "device_id": device_id,
                    "auth": srv_auth,
                },
                max_bytes=HANDSHAKE_MAX_LINE_BYTES,
            )

            # Raise line limit only after mutual authentication succeeds.
            reader.max_bytes = MAX_LINE_BYTES
            session_key = _derive_session_key(self._key, nonce_s, nonce_c, device_id)
            channel = _SignedChannel(conn, reader, session_key, tx_dir="s2c", rx_dir="c2s")

            # Routing metadata MUST arrive inside the authenticated signed channel.
            reg = channel.recv(deadline=hs_deadline)
            if not reg or reg.get("type") != "register":
                raise ProtocolError("Missing authenticated register frame")

            hostname = _clean_text(reg.get("hostname"), 128) or device_id
            name = _clean_text(reg.get("name"), 128) or hostname
            platform = _clean_text(reg.get("platform"), 32) or "unknown"
            screens = _clean_screens(reg.get("screens"))
            raw_sel = reg.get("selected_screen", 1)
            selected_screen = (
                raw_sel if isinstance(raw_sel, int) and not isinstance(raw_sel, bool) and 1 <= raw_sel <= 32 else 1
            )
            busy = bool(reg.get("busy", False))
            has_session = bool(reg.get("has_session", False))

            candidate = _ConnectedDevice(
                device_id=device_id,
                name=name,
                hostname=hostname,
                platform=platform,
                screens=screens,
                selected_screen=selected_screen,
                busy=busy,
                has_session=has_session,
                peer=peer,
                channel=channel,
            )

            replaced: _ConnectedDevice | None = None
            with self._lock:
                if device_id not in self._devices and len(self._devices) >= MAX_DEVICES:
                    rejected = True
                else:
                    rejected = False
                    replaced = self._devices.get(device_id)
                    self._devices[device_id] = candidate
                    if not has_session:
                        self._unreleased_relay_devices.pop(device_id, None)
            if rejected:
                try:
                    channel.send({"type": "error", "error": "hub device limit reached"})
                except OSError:
                    pass
                return

            dev = candidate
            self._release_unauth_slot(peer_ip)
            slot_held = False

            if replaced is not None:
                replaced.channel.close()
                self._fail_device_pending(replaced, f"Device '{replaced.name}' reconnected")

            print(f"hub: device connected name={dev.name!r} id={dev.device_id} peer={peer}", flush=True)

            while not self._stop_ev.is_set():
                try:
                    msg = channel.recv(timeout=2.0)
                except socket.timeout:
                    continue
                if msg is None:
                    break
                dev.last_rx = time.monotonic()
                self._on_device_message(dev, msg)
        except (OSError, ProtocolError, ValueError):
            pass
        finally:
            if slot_held:
                self._release_unauth_slot(peer_ip)
            if dev is not None:
                dev.channel.close()
                removed = False
                with self._lock:
                    if self._devices.get(dev.device_id) is dev:
                        del self._devices[dev.device_id]
                        removed = True
                        if dev.has_session:
                            ep = self._get_relay_epoch() if self._get_relay_epoch is not None else None
                            self._unreleased_relay_devices.setdefault(dev.device_id, set()).add(
                                None if ep is None else int(ep)
                            )
                self._fail_device_pending(dev, f"Device '{dev.name}' disconnected during task")
                if removed:
                    print(f"hub: device disconnected name={dev.name!r} id={dev.device_id}", flush=True)
            elif channel is not None:
                channel.close()
            else:
                try:
                    conn.close()
                except OSError:
                    pass

    def _fail_device_pending(self, dev: _ConnectedDevice, reason: str) -> None:
        now = time.monotonic()
        with self._lock:
            reqs = list(dev.pending_reqs.values())
            dev.pending_reqs.clear()
            active_jid = dev.active_job_id
            dev.active_job_id = None
            dev.busy = False
            for r in reqs:
                if r["response"] is None:
                    r["response"] = {"code": 503, "payload": {"ok": False, "status": "error", "error": reason}}
                r["event"].set()
            owned_jobs = [
                j for j in self._jobs.values()
                if j.get("device_ref") is dev and not j["done"].is_set()
            ]
            if active_jid and active_jid in self._jobs:
                j_active = self._jobs[active_jid]
                if j_active not in owned_jobs and not j_active["done"].is_set():
                    owned_jobs.append(j_active)
            for job in owned_jobs:
                if not job["done"].is_set():
                    elapsed = round(max(0.0, now - job["started"]), 2)
                    job["payload"] = {
                        "ok": False,
                        "job_id": job["job_id"],
                        "status": "error",
                        "error": reason,
                        "text": reason,
                        "device": dev.name,
                        "device_id": dev.device_id,
                        "elapsed_s": elapsed,
                    }
                    job["done"].set()

    def _apply_status_fields_locked(self, dev: _ConnectedDevice, msg: dict[str, Any]) -> None:
        if "name" in msg:
            new_name = _clean_text(msg.get("name"), 128)
            if new_name:
                dev.name = new_name
        if "screens" in msg:
            dev.screens = _clean_screens(msg.get("screens"))
        if "selected_screen" in msg:
            sel = msg.get("selected_screen")
            if isinstance(sel, int) and not isinstance(sel, bool) and 1 <= sel <= 32:
                dev.selected_screen = sel
        if "busy" in msg:
            reported_busy = bool(msg.get("busy"))
            if reported_busy:
                dev.busy = True
            elif dev.active_job_id is None:
                dev.busy = False
        if "has_session" in msg:
            dev.has_session = bool(msg.get("has_session"))
            if not dev.has_session:
                self._unreleased_relay_devices.pop(dev.device_id, None)

    def _on_device_message(self, dev: _ConnectedDevice, msg: dict[str, Any]) -> None:
        mtype = msg.get("type")
        if mtype == "pong":
            # Periodic heartbeat resync prevents any stale busy/screen drift.
            if any(k in msg for k in ("busy", "has_session", "screens", "selected_screen", "name")):
                with self._lock:
                    self._apply_status_fields_locked(dev, msg)
            return
        if mtype == "ping":
            try:
                dev.channel.send({"type": "pong", "ts": msg.get("ts")})
            except (OSError, ProtocolError, ValueError):
                dev.channel.close()
            return
        if mtype == "status_update":
            with self._lock:
                self._apply_status_fields_locked(dev, msg)
            return
        if mtype in ("run_ack", "release_ack", "stop_ack"):
            req_id = msg.get("req_id")
            delivered = False
            if isinstance(req_id, str):
                with self._lock:
                    holder = dev.pending_reqs.pop(req_id, None)
                    if holder is not None:
                        holder["response"] = msg
                        holder["event"].set()
                        delivered = True
            if not delivered and mtype == "run_ack":
                # Late non-200 run_ack arriving after server ack timeout must still release
                # the reserved job/busy state so the hub never stays stuck in 409.
                job_id = msg.get("job_id")
                try:
                    code = int(msg.get("code", 500))
                except (TypeError, ValueError):
                    code = 500
                if isinstance(job_id, str) and code != 200:
                    with self._lock:
                        job = self._jobs.get(job_id)
                        if job is not None and job.get("device_ref") is dev and not job["done"].is_set():
                            if dev.active_job_id == job_id:
                                dev.active_job_id = None
                                dev.busy = False
                            pay = (
                                dict(msg["payload"])
                                if isinstance(msg.get("payload"), dict)
                                else {"ok": False, "status": "error", "error": f"Device rejected task (HTTP {code})"}
                            )
                            pay.setdefault("ok", False)
                            pay.setdefault("job_id", job_id)
                            pay.setdefault("device", dev.name)
                            pay.setdefault("device_id", dev.device_id)
                            job["payload"] = pay
                            job["done"].set()
            return
        if mtype == "job_done":
            job_id = msg.get("job_id")
            payload = msg.get("payload")
            if not isinstance(job_id, str) or not isinstance(payload, dict):
                return
            with self._lock:
                job = self._jobs.get(job_id)
                if job is None or job.get("device_ref") is not dev:
                    return
                if dev.active_job_id == job_id:
                    dev.active_job_id = None
                    dev.busy = False
                if not job["done"].is_set():
                    merged = dict(payload)
                    merged.setdefault("job_id", job_id)
                    merged.setdefault("device", dev.name)
                    merged.setdefault("device_id", dev.device_id)
                    job["payload"] = merged
                    job["done"].set()

    def _heartbeat_loop(self) -> None:
        while not self._stop_ev.wait(self._heartbeat_interval):
            now = time.monotonic()
            expired_stops: list[tuple[_ConnectedDevice, str]] = []
            with self._lock:
                devs = list(self._devices.values())
                for dev in devs:
                    jid = dev.active_job_id
                    if jid and jid in self._jobs:
                        job = self._jobs[jid]
                        if not job["done"].is_set() and now > job["deadline"] + 15.0:
                            if not job.get("dispatched"):
                                self._cancel_reserved_job_locked(
                                    dev, job, status="timeout", text="Task timed out before dispatch"
                                )
                            else:
                                elapsed = round(max(0.0, now - job["started"]), 2)
                                job["payload"] = {
                                    "ok": False,
                                    "job_id": jid,
                                    "status": "timeout",
                                    "text": "Task timed out (hub deadline cleanup)",
                                    "error": "Task timed out (hub deadline cleanup)",
                                    "device": dev.name,
                                    "device_id": dev.device_id,
                                    "elapsed_s": elapsed,
                                }
                                job["done"].set()
                                dev.active_job_id = None
                                dev.busy = False
                                expired_stops.append((dev, jid))
            for dev, jid in expired_stops:
                try:
                    with dev.cmd_lock:
                        dev.channel.send({"type": "stop", "job_id": jid})
                except (OSError, ProtocolError, ValueError):
                    dev.channel.close()
            for dev in devs:
                if now - dev.last_rx > self._heartbeat_timeout:
                    dev.channel.close()
                    continue
                try:
                    dev.channel.send({"type": "ping", "ts": round(now, 3)})
                except (OSError, ProtocolError, ValueError):
                    dev.channel.close()

    def _send_and_wait(self, dev: _ConnectedDevice, msg: dict[str, Any], timeout: float = 5.0) -> dict[str, Any] | None:
        req_id = f"req-{secrets.token_hex(8)}"
        holder: dict[str, Any] = {"event": threading.Event(), "response": None}
        payload = {**msg, "req_id": req_id}
        with self._lock:
            dev.pending_reqs[req_id] = holder
        try:
            dev.channel.send(payload)
        except (OSError, ProtocolError, ValueError):
            with self._lock:
                dev.pending_reqs.pop(req_id, None)
            dev.channel.close()
            return None
        holder["event"].wait(timeout=timeout)
        with self._lock:
            dev.pending_reqs.pop(req_id, None)
            return holder["response"]

    def _resolve_device_locked(
        self,
        selector: str | None,
    ) -> tuple[_ConnectedDevice | None, tuple[int, dict[str, Any]] | None]:
        """Resolve a connected PC strictly by exact device_id, name, or hostname (no fuzzy guessing)."""
        devs = sorted(self._devices.values(), key=lambda d: (d.name.lower(), d.device_id))
        summaries = [d.summary() for d in devs]
        if not devs:
            return None, (
                503,
                {
                    "ok": False,
                    "status": "error",
                    "error": "No FlashCUA desktop devices are connected to the hub. Launch FlashCUA.exe on a PC first.",
                    "devices": [],
                },
            )
        if not selector:
            if len(devs) == 1:
                return devs[0], None
            names = ", ".join(f"{d.name} ({d.device_id})" for d in devs)
            return None, (
                400,
                {
                    "ok": False,
                    "status": "error",
                    "error": f"Multiple PCs are connected ({names}). Specify the 'device' parameter.",
                    "devices": summaries,
                },
            )
        needle = selector.strip().lower()
        for d in devs:
            if d.device_id.lower() == needle:
                return d, None
        exact_name = [d for d in devs if d.name.lower() == needle]
        if len(exact_name) == 1:
            return exact_name[0], None
        if len(exact_name) > 1:
            return None, (
                400,
                {
                    "ok": False,
                    "status": "error",
                    "error": f"Multiple connected PCs share the name {selector!r}. Specify device_id.",
                    "devices": [d.summary() for d in exact_name],
                },
            )
        exact_host = [d for d in devs if d.hostname.lower() == needle]
        if len(exact_host) == 1:
            return exact_host[0], None
        if len(exact_host) > 1:
            return None, (
                400,
                {
                    "ok": False,
                    "status": "error",
                    "error": f"Multiple connected PCs share the hostname {selector!r}. Specify device_id.",
                    "devices": [d.summary() for d in exact_host],
                },
            )
        return None, (
            404,
            {
                "ok": False,
                "status": "error",
                "error": f"Device {selector!r} is not connected.",
                "devices": summaries,
            },
        )

    def _api_status(self) -> dict[str, Any]:
        devs = self.devices_snapshot()
        return {
            "mode": "hub",
            "busy": any(d["busy"] for d in devs),
            "hub_listen": format_host_port(self.agent_bind, self.agent_port),
            "device_count": len(devs),
            "devices": devs,
            "screens": devs[0]["screens"] if len(devs) == 1 else [],
            "selected_screen": devs[0]["selected_screen"] if len(devs) == 1 else 1,
            "pid": os.getpid(),
        }

    def _api_devices(self) -> dict[str, Any]:
        devs = self.devices_snapshot()
        return {"mode": "hub", "device_count": len(devs), "devices": devs}

    def _rollback_reservation_locked(self, target: _ConnectedDevice, job_id: str, *, remove_job: bool) -> None:
        if target.active_job_id == job_id:
            target.active_job_id = None
            target.busy = False
        if remove_job:
            job = self._jobs.get(job_id)
            if job is not None and not job["done"].is_set():
                del self._jobs[job_id]

    def _rollback_reservation(self, target: _ConnectedDevice, job_id: str, *, remove_job: bool) -> None:
        with self._lock:
            self._rollback_reservation_locked(target, job_id, remove_job=remove_job)

    def _begin_relay_release_locked(self, expected_epoch: int | None) -> tuple[str, Any]:
        """Register relay session close atomically under self._lock (non-blocking)."""
        if self._begin_release_relay is not None and expected_epoch is not None:
            try:
                return self._begin_release_relay(expected_epoch)
            except Exception:
                return ("failed", None)
        if self._on_release_relay is not None:
            return ("legacy", expected_epoch)
        return ("none", None)

    def _finish_relay_release(self, status: str, handle: Any) -> bool:
        if status == "ok":
            return True
        if status == "wait" and self._wait_release_relay is not None:
            try:
                return bool(self._wait_release_relay(handle))
            except Exception:
                return False
        if status == "legacy" and self._on_release_relay is not None:
            fn = self._on_release_relay
            try:
                if handle is not None and self._get_relay_epoch is not None:
                    return bool(fn(handle))
                return bool(fn())
            except TypeError:
                try:
                    return bool(fn())
                except Exception:
                    return False
            except Exception:
                return False
        return False

    def _api_run(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            clean = control_api.validate_run_payload(body)
        except ValueError as exc:
            return 400, {"ok": False, "status": "error", "error": str(exc)}

        selector = clean.get("device")
        job_id = f"hub-{time.time_ns()}-{secrets.token_hex(3)}"
        timeout = float(clean["timeout"])
        wait_s = clean["wait_s"]
        started = time.monotonic()

        others_to_release: list[_ConnectedDevice] = []
        stale_unreleased: list[tuple[str, int | None]] = []
        initial_epoch: int | None = None
        stale_rel_ops: list[tuple[str, int | None, str, Any]] = []
        with self._lock:
            target, err = self._resolve_device_locked(selector)
            if err is not None:
                return err
            assert target is not None
            if target.busy:
                return 409, {
                    "ok": False,
                    "status": "busy",
                    "error": f"Device '{target.name}' is already running a task",
                    "device": target.name,
                    "device_id": target.device_id,
                }
            for other in self._devices.values():
                if other is target:
                    continue
                if other.busy:
                    return 409, {
                        "ok": False,
                        "status": "busy",
                        "error": f"Relay server is busy running a task on '{other.name}'",
                        "device": other.name,
                        "device_id": other.device_id,
                    }
                if other.has_session:
                    others_to_release.append(other)
            target_has_session = bool(target.has_session)
            stale_unreleased = [
                (did, ep)
                for did, eps in self._unreleased_relay_devices.items()
                if did != target.device_id and did not in self._devices
                for ep in sorted(eps, key=lambda x: (-1 if x is None else x))
            ]
            # If target already owns an active relay session, stale disconnected records are superseded.
            if target_has_session and stale_unreleased:
                for did, _ in stale_unreleased:
                    self._unreleased_relay_devices.pop(did, None)
                stale_unreleased = []

            # Capture relay session epoch atomically under self._lock (0 = no active session).
            if self._get_relay_epoch is not None:
                ep = self._get_relay_epoch()
                initial_epoch = 0 if ep is None else int(ep)

            # Atomically reserve target BEFORE releasing other idle sessions so no concurrent
            # /v1/run can race into the relay slot during session switch.
            job: dict[str, Any] = {
                "job_id": job_id,
                "device_id": target.device_id,
                "device_name": target.name,
                "device_ref": target,
                "cancelled": False,
                "dispatched": False,
                "done": threading.Event(),
                "started": started,
                "deadline": started + timeout,
                "payload": {
                    "ok": False,
                    "job_id": job_id,
                    "status": "error",
                    "error": "Task did not complete",
                    "device": target.name,
                    "device_id": target.device_id,
                },
            }
            target.busy = True
            target.active_job_id = job_id
            self._jobs[job_id] = job
            if len(self._jobs) > MAX_JOBS:
                for old_id in list(self._jobs.keys()):
                    if old_id != job_id and self._jobs[old_id]["done"].is_set():
                        del self._jobs[old_id]
                        if len(self._jobs) <= MAX_JOBS:
                            break
            for did, saved_ep in stale_unreleased:
                check_ep = saved_ep if saved_ep is not None else initial_epoch
                st_op, h_op = self._begin_relay_release_locked(check_ep)
                stale_rel_ops.append((did, saved_ep, st_op, h_op))

        if stale_rel_ops:
            all_cleared = True
            for did, saved_ep, st_op, h_op in stale_rel_ops:
                if self._finish_relay_release(st_op, h_op):
                    with self._lock:
                        eps = self._unreleased_relay_devices.get(did)
                        if eps is not None:
                            eps.discard(saved_ep)
                            if not eps:
                                self._unreleased_relay_devices.pop(did, None)
                else:
                    all_cleared = False
            if not all_cleared:
                with self._lock:
                    if job["cancelled"] or job["done"].is_set() or target.active_job_id != job_id:
                        return 200, job["payload"]
                    self._rollback_reservation_locked(target, job_id, remove_job=True)
                return 409, {
                    "ok": False,
                    "status": "busy",
                    "error": "Previous disconnected device has an unconfirmed relay session; retry after it closes",
                }

        for other in others_to_release:
            with self._lock:
                if job["cancelled"] or job["done"].is_set() or target.active_job_id != job_id:
                    return 200, job["payload"]
            rel_ack = self._send_and_wait(other, {"type": "release_session"}, timeout=RELEASE_ACK_TIMEOUT_S)
            released_ok = isinstance(rel_ack, dict) and rel_ack.get("ok") is True
            explicitly_refused = isinstance(rel_ack, dict) and rel_ack.get("ok") is False

            # Check cancellation/ownership AND initiate epoch-bound server close atomically under self._lock.
            rel_op: tuple[str, Any] = ("none", None)
            with self._lock:
                if released_ok:
                    self._unreleased_relay_devices.pop(other.device_id, None)
                    if self._devices.get(other.device_id) is other and not other.busy:
                        other.has_session = False
                if self._devices.get(target.device_id) is not target:
                    self._rollback_reservation_locked(target, job_id, remove_job=True)
                    return 503, {"ok": False, "status": "error", "error": f"Device '{target.name}' disconnected"}
                if job["cancelled"] or job["done"].is_set() or target.active_job_id != job_id:
                    return 200, job["payload"]
                other_still_connected = self._devices.get(other.device_id) is other
                another_busy = any(d.busy for d in self._devices.values() if d is not target)
                if not released_ok and not explicitly_refused and not other_still_connected and not another_busy:
                    rel_op = self._begin_relay_release_locked(initial_epoch)

            if not released_ok and rel_op[0] != "none":
                released_ok = self._finish_relay_release(*rel_op)

            if not released_ok:
                with self._lock:
                    if self._devices.get(other.device_id) is not other:
                        self._unreleased_relay_devices.setdefault(other.device_id, set()).add(initial_epoch)
                    if job["cancelled"] or job["done"].is_set() or target.active_job_id != job_id:
                        return 200, job["payload"]
                    self._rollback_reservation_locked(target, job_id, remove_job=True)
                return 409, {
                    "ok": False,
                    "status": "busy",
                    "error": f"Previous device '{other.name}' did not confirm relay session release",
                    "device": other.name,
                    "device_id": other.device_id,
                }
            with self._lock:
                self._unreleased_relay_devices.pop(other.device_id, None)
                if self._devices.get(other.device_id) is other and not other.busy:
                    other.has_session = False

        # Serialize cancellation/expiry check + dispatch with /v1/stop so 'stop' can never overtake 'run'.
        fwd_payload = {k: v for k, v in clean.items() if k not in ("device", "wait_s")}
        req_id = f"req-{secrets.token_hex(8)}"
        ack_holder: dict[str, Any] = {"event": threading.Event(), "response": None}
        with target.cmd_lock:
            with self._lock:
                if self._devices.get(target.device_id) is not target:
                    self._rollback_reservation_locked(target, job_id, remove_job=True)
                    return 503, {"ok": False, "status": "error", "error": f"Device '{target.name}' disconnected"}
                if job["cancelled"] or job["done"].is_set() or target.active_job_id != job_id:
                    return 200, job["payload"]
                job["dispatched"] = True
                target.pending_reqs[req_id] = ack_holder
            try:
                target.channel.send({
                    "type": "run",
                    "req_id": req_id,
                    "job_id": job_id,
                    "accept_timeout_s": CLIENT_ACCEPT_TIMEOUT_S,
                    "payload": fwd_payload,
                })
            except (OSError, ProtocolError, ValueError):
                with self._lock:
                    target.pending_reqs.pop(req_id, None)
                    self._rollback_reservation_locked(target, job_id, remove_job=True)
                target.channel.close()
                return 503, {
                    "ok": False,
                    "job_id": job_id,
                    "status": "error",
                    "error": f"Device '{target.name}' disconnected while sending task",
                    "device": target.name,
                    "device_id": target.device_id,
                }

        ack_holder["event"].wait(timeout=self._run_ack_timeout)
        with self._lock:
            target.pending_reqs.pop(req_id, None)
            ack = ack_holder["response"]

        if ack is None:
            # If job_done already arrived before run_ack, preserve and return the completed result.
            if job["done"].is_set():
                return 200, job["payload"]
            # Otherwise send stop(job_id) and keep job_id queryable/stoppable instead of deleting it.
            try:
                with target.cmd_lock:
                    target.channel.send({"type": "stop", "job_id": job_id})
            except (OSError, ProtocolError, ValueError):
                target.channel.close()
            return 503, {
                "ok": False,
                "job_id": job_id,
                "status": "error",
                "error": f"Device '{target.name}' did not acknowledge task in time; stop requested",
                "device": target.name,
                "device_id": target.device_id,
            }

        try:
            ack_code = int(ack.get("code", 500))
        except (TypeError, ValueError):
            ack_code = 500

        if ack_code != 200:
            if job["done"].is_set():
                return 200, job["payload"]
            self._rollback_reservation(target, job_id, remove_job=True)
            ack_payload = (
                dict(ack["payload"])
                if isinstance(ack.get("payload"), dict)
                else {"ok": False, "status": "error", "error": "Device rejected task"}
            )
            ack_payload.setdefault("device", target.name)
            ack_payload.setdefault("device_id", target.device_id)
            return ack_code, ack_payload

        if wait_s is not None:
            if job["done"].wait(timeout=wait_s):
                return 200, job["payload"]
            elapsed = round(max(0.0, time.monotonic() - started), 2)
            return 202, {
                "ok": True,
                "job_id": job_id,
                "status": "running",
                "device": target.name,
                "device_id": target.device_id,
                "elapsed_s": elapsed,
            }
        if not job["done"].wait(timeout=timeout + 10.0):
            timeout_msg = f"Task timed out after {timeout:.0f}s"
            self._api_stop(job_id=job_id)
            if job["done"].wait(timeout=3.0):
                return 504, job["payload"]
            elapsed = round(max(0.0, time.monotonic() - started), 2)
            return 504, {
                "ok": False,
                "job_id": job_id,
                "status": "timeout",
                "text": timeout_msg,
                "device": target.name,
                "device_id": target.device_id,
                "elapsed_s": elapsed,
            }
        return 200, job["payload"]

    def _api_job(self, job_id: str, wait_s: float = 0.0) -> tuple[int, dict[str, Any]]:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            return 404, {"ok": False, "error": f"Unknown job_id: {job_id}"}
        if not job["done"].is_set() and wait_s > 0:
            remaining = max(0.0, job["deadline"] - time.monotonic())
            job["done"].wait(timeout=min(wait_s, remaining + 1.0))
        if job["done"].is_set():
            return 200, job["payload"]
        if time.monotonic() > job["deadline"] + 5.0:
            timeout_msg = "Task timed out"
            self._api_stop(job_id=job_id)
            if job["done"].wait(timeout=3.0):
                return 504, job["payload"]
            elapsed = round(max(0.0, time.monotonic() - job["started"]), 2)
            return 504, {
                "ok": False,
                "job_id": job_id,
                "status": "timeout",
                "text": timeout_msg,
                "device": job["device_name"],
                "device_id": job["device_id"],
                "elapsed_s": elapsed,
            }
        elapsed = round(max(0.0, time.monotonic() - job["started"]), 2)
        return 202, {
            "ok": True,
            "job_id": job_id,
            "status": "running",
            "device": job["device_name"],
            "device_id": job["device_id"],
            "elapsed_s": elapsed,
        }

    def _cancel_reserved_job_locked(
        self,
        dev: _ConnectedDevice,
        job: dict[str, Any],
        *,
        status: str = "interrupted",
        text: str = "Stopped before dispatch",
    ) -> None:
        job["cancelled"] = True
        elapsed = round(max(0.0, time.monotonic() - job["started"]), 2)
        if not job["done"].is_set():
            job["payload"] = {
                "ok": False,
                "job_id": job["job_id"],
                "status": status,
                "text": text,
                "error": text,
                "device": dev.name,
                "device_id": dev.device_id,
                "elapsed_s": elapsed,
            }
            job["done"].set()
        if dev.active_job_id == job["job_id"]:
            dev.active_job_id = None
            dev.busy = False

    def _api_stop(self, job_id: str | None = None, device: str | None = None) -> tuple[int, dict[str, Any]]:
        targets: list[tuple[_ConnectedDevice, str | None]] = []
        cancelled_local: list[str] = []
        with self._lock:
            if job_id:
                job = self._jobs.get(job_id)
                if job is None:
                    return 404, {"ok": False, "error": f"Unknown job_id: {job_id}"}
                if job["done"].is_set():
                    return 200, {"ok": True, "status": "already_finished", "job_id": job_id, "devices": []}
                d = self._devices.get(job["device_id"])
                if d is None or d is not job.get("device_ref"):
                    return 503, {
                        "ok": False,
                        "error": f"Device '{job['device_name']}' for job {job_id} is not connected",
                        "job_id": job_id,
                    }
                if not job.get("dispatched"):
                    self._cancel_reserved_job_locked(d, job)
                    return 200, {"ok": True, "status": "stopped", "devices": [d.name], "job_id": job_id}
                targets.append((d, job_id))
            elif device:
                d, err = self._resolve_device_locked(device)
                if err is not None:
                    return err
                assert d is not None
                if d.active_job_id and d.active_job_id in self._jobs:
                    active_job = self._jobs[d.active_job_id]
                    if not active_job.get("dispatched"):
                        self._cancel_reserved_job_locked(d, active_job)
                        return 200, {"ok": True, "status": "stopped", "devices": [d.name], "job_id": active_job["job_id"]}
                    targets.append((d, active_job["job_id"]))
                elif not d.busy:
                    return 200, {"ok": True, "status": "idle", "devices": []}
                else:
                    targets.append((d, None))
            else:
                if not self._devices:
                    return 503, {
                        "ok": False,
                        "error": "No FlashCUA desktop devices are connected to the hub.",
                        "devices": [],
                    }
                busy_devs = [d for d in self._devices.values() if d.busy]
                if not busy_devs:
                    return 200, {"ok": True, "status": "idle", "devices": []}
                for d in busy_devs:
                    if d.active_job_id and d.active_job_id in self._jobs:
                        active_job = self._jobs[d.active_job_id]
                        if not active_job.get("dispatched"):
                            self._cancel_reserved_job_locked(d, active_job)
                            cancelled_local.append(d.name)
                            continue
                        targets.append((d, active_job["job_id"]))
                    else:
                        targets.append((d, None))

        stopped: list[str] = list(cancelled_local)
        failed: list[str] = []
        for d, target_jid in targets:
            try:
                with d.cmd_lock:
                    d.channel.send({"type": "stop", **({"job_id": target_jid} if target_jid else {})})
                stopped.append(d.name)
            except (OSError, ProtocolError, ValueError):
                d.channel.close()
                failed.append(d.name)
        if failed and not stopped:
            return 503, {
                "ok": False,
                "error": f"Failed to deliver stop command to {', '.join(failed)}",
                "devices": [],
                **({"job_id": job_id} if job_id else {}),
            }
        return 200, {
            "ok": True,
            "status": "stopping" if targets else "stopped",
            "devices": stopped,
            **({"failed": failed} if failed else {}),
            **({"job_id": job_id} if job_id else {}),
        }


# ---- Client side (runs inside Windows FlashCUA.exe / live/panel.py)


class HubClient:
    """Persistent outbound connector from a desktop FlashCUA client to HubServer."""

    def __init__(
        self,
        *,
        get_config: Callable[[], dict[str, Any]],
        on_status: Callable[[], dict[str, Any]],
        on_run: Callable[[dict[str, Any], str, Callable[[dict[str, Any]], None]], tuple[int, dict[str, Any]]],
        on_stop: Callable[[str | None], Any],
        on_release_session: Callable[[], bool],
        on_state_change: Callable[[dict[str, Any]], None] | None = None,
        reconnect_min: float = RECONNECT_MIN_S,
        reconnect_max: float = RECONNECT_MAX_S,
        heartbeat_timeout: float = HEARTBEAT_TIMEOUT_S,
    ):
        self._get_config = get_config
        self._on_status = on_status
        self._on_run = on_run
        self._on_stop = on_stop
        self._on_release_session = on_release_session
        self._on_state_change = on_state_change
        self._reconnect_min = max(0.1, float(reconnect_min))
        self._reconnect_max = max(self._reconnect_min, float(reconnect_max))
        self._heartbeat_timeout = max(1.0, float(heartbeat_timeout))

        self._lock = threading.Lock()
        self._status_lock = threading.Lock()
        self._stop_ev = threading.Event()
        self._wake_ev = threading.Event()
        self._channel: _SignedChannel | None = None
        self._owned_jobs: set[str] = set()
        self._thread: threading.Thread | None = None
        self._state: dict[str, Any] = {
            "connected": False,
            "endpoint": "",
            "device_id": "",
            "device_name": "",
            "error": "",
        }

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_ev.clear()
            self._wake_ev.clear()
            self._thread = threading.Thread(target=self._run_loop, name="FlashCUA hub client", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop_ev.set()
        self._wake_ev.set()
        with self._lock:
            ch = self._channel
            t = self._thread
        if ch is not None:
            ch.close()
        if t is not None and t.is_alive():
            t.join(timeout=3.0)
        with self._lock:
            self._thread = None
            self._channel = None

    def reconfigure(self) -> None:
        """Reconnect immediately after relay, LIVE_KEY, enabled toggle, or hub override changes."""
        self._wake_ev.set()
        with self._lock:
            ch = self._channel
        if ch is not None:
            ch.close()

    def state(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def _status_payload(self) -> dict[str, Any]:
        cfg = self._get_config()
        st = self._on_status()
        return {
            "name": _clean_text(cfg.get("device_name"), 128) or _clean_text(cfg.get("hostname"), 128),
            "hostname": _clean_text(cfg.get("hostname"), 128),
            "platform": _clean_text(cfg.get("platform"), 32) or "unknown",
            "screens": _clean_screens(st.get("screens")),
            "selected_screen": int(st.get("selected_screen", 1) or 1),
            "busy": bool(st.get("busy", False)),
            "has_session": bool(st.get("has_session", False)),
        }

    def notify_status(self) -> None:
        # Take status snapshot AND send under _status_lock so concurrent UI/hub threads
        # cannot deliver an older busy=True after a newer busy=False.
        with self._status_lock:
            with self._lock:
                ch = self._channel
            if ch is None:
                return
            try:
                snap = self._status_payload()
                ch.send({
                    "type": "status_update",
                    "name": snap["name"],
                    "screens": snap["screens"],
                    "selected_screen": snap["selected_screen"],
                    "busy": snap["busy"],
                    "has_session": snap["has_session"],
                })
            except (OSError, ProtocolError, ValueError):
                ch.close()
            except Exception:
                pass

    def _cancel_owned_jobs(self) -> None:
        with self._lock:
            jids = list(self._owned_jobs)
            self._owned_jobs.clear()
        for jid in jids:
            try:
                self._on_stop(jid)
            except Exception:
                pass

    def _set_state(self, *, connected: bool, endpoint: str, device_id: str, device_name: str, error: str = "") -> None:
        new_state = {
            "connected": connected,
            "endpoint": endpoint,
            "device_id": device_id,
            "device_name": device_name,
            "error": error,
        }
        changed = False
        with self._lock:
            if new_state != self._state:
                self._state = new_state
                changed = True
        if changed and self._on_state_change is not None:
            try:
                self._on_state_change(dict(new_state))
            except Exception:
                pass

    def _run_loop(self) -> None:
        backoff = self._reconnect_min
        while not self._stop_ev.is_set():
            self._wake_ev.clear()
            try:
                cfg = self._get_config()
            except Exception as exc:
                self._set_state(connected=False, endpoint="", device_id="", device_name="", error=str(exc))
                self._wake_ev.wait(timeout=backoff)
                continue

            hub_addr = cfg.get("hub_addr")
            live_key = str(cfg.get("live_key") or "").strip()
            device_id = _clean_text(cfg.get("device_id"), 64)
            device_name = _clean_text(cfg.get("device_name"), 128) or _clean_text(cfg.get("hostname"), 128) or device_id

            if not hub_addr or not live_key or not device_id:
                self._set_state(connected=False, endpoint="", device_id=device_id, device_name=device_name, error="")
                self._wake_ev.wait(timeout=2.0)
                backoff = self._reconnect_min
                continue

            host, port = hub_addr
            endpoint = format_host_port(host, port)
            if not is_allowed_hub_host(host):
                self._set_state(
                    connected=False,
                    endpoint=endpoint,
                    device_id=device_id,
                    device_name=device_name,
                    error="Refused plaintext hub connection to non-private host (use LAN/WireGuard/Tailscale IP)",
                )
                self._wake_ev.wait(timeout=5.0)
                continue

            sock: socket.socket | None = None
            channel: _SignedChannel | None = None
            try:
                hs_deadline = time.monotonic() + HANDSHAKE_TIMEOUT_S
                sock = socket.create_connection((host, port), timeout=HANDSHAKE_TIMEOUT_S)
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
                reader = _LineReader(sock, max_bytes=HANDSHAKE_MAX_LINE_BYTES)
                challenge = reader.recv_json(deadline=hs_deadline)
                if not challenge or challenge.get("type") != "challenge":
                    raise ProtocolError("Missing hub challenge")
                nonce_s = _clean_text(challenge.get("nonce"), 64)
                if not nonce_s:
                    raise ProtocolError("Empty hub challenge nonce")

                key_bytes = live_key.encode("utf-8")
                nonce_c = secrets.token_hex(16)
                auth = _client_auth_tag(key_bytes, nonce_s, nonce_c, device_id)
                _send_raw_json(
                    sock,
                    {
                        "type": "hello",
                        "protocol": PROTOCOL_VERSION,
                        "device_id": device_id,
                        "nonce": nonce_c,
                        "auth": auth,
                    },
                    max_bytes=HANDSHAKE_MAX_LINE_BYTES,
                )
                welcome = reader.recv_json(deadline=hs_deadline)
                if not welcome or welcome.get("type") != "welcome":
                    err_msg = str((welcome or {}).get("error") or "hub rejected hello")
                    raise ProtocolError(err_msg)
                srv_auth = welcome.get("auth")
                expected_srv = _server_auth_tag(key_bytes, nonce_s, nonce_c, device_id)
                if not isinstance(srv_auth, str) or not hmac.compare_digest(
                    srv_auth.encode("ascii", errors="ignore"), expected_srv.encode("ascii")
                ):
                    raise ProtocolError("Hub server authentication failed")

                reader.max_bytes = MAX_LINE_BYTES
                session_key = _derive_session_key(key_bytes, nonce_s, nonce_c, device_id)
                channel = _SignedChannel(sock, reader, session_key, tx_dir="c2s", rx_dir="s2c")
                sock = None

                # Send routing metadata ONLY over the verified signed channel.
                with self._status_lock:
                    snap = self._status_payload()
                    channel.send({"type": "register", **snap})
                    with self._lock:
                        self._channel = channel

                backoff = self._reconnect_min
                self._set_state(connected=True, endpoint=endpoint, device_id=device_id, device_name=snap["name"] or device_name, error="")

                last_rx = time.monotonic()
                while not self._stop_ev.is_set() and not self._wake_ev.is_set():
                    try:
                        msg = channel.recv(timeout=2.0)
                    except socket.timeout:
                        if time.monotonic() - last_rx > self._heartbeat_timeout:
                            raise TimeoutError("Hub heartbeat timed out")
                        continue
                    if msg is None:
                        break
                    last_rx = time.monotonic()
                    self._handle_server_message(channel, msg)
                if not self._stop_ev.is_set() and not self._wake_ev.is_set():
                    self._set_state(connected=False, endpoint=endpoint, device_id=device_id, device_name=device_name, error="disconnected")
            except Exception as exc:
                if not self._stop_ev.is_set():
                    self._set_state(
                        connected=False,
                        endpoint=endpoint,
                        device_id=device_id,
                        device_name=device_name,
                        error=str(exc),
                    )
            finally:
                with self._lock:
                    if self._channel is channel:
                        self._channel = None
                if channel is not None:
                    channel.close()
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                # Never leave an unmonitored hub-dispatched GUI task running after link loss,
                # and release any idle relay session so another PC can switch cleanly.
                self._cancel_owned_jobs()
                if channel is not None:
                    try:
                        self._on_release_session()
                    except Exception:
                        pass

            if self._stop_ev.is_set():
                break
            if self._wake_ev.is_set():
                backoff = self._reconnect_min
                continue
            self._wake_ev.wait(timeout=backoff)
            backoff = min(self._reconnect_max, backoff * 2.0)

    def _handle_server_message(self, channel: _SignedChannel, msg: dict[str, Any]) -> None:
        mtype = msg.get("type")
        if mtype == "ping":
            with self._status_lock:
                snap = self._status_payload()
                channel.send({
                    "type": "pong",
                    "ts": msg.get("ts"),
                    "name": snap["name"],
                    "screens": snap["screens"],
                    "selected_screen": snap["selected_screen"],
                    "busy": snap["busy"],
                    "has_session": snap["has_session"],
                })
            return
        if mtype == "pong":
            return
        if mtype == "release_session":
            req_id = msg.get("req_id")
            released = False
            try:
                released = bool(self._on_release_session())
            except Exception:
                released = False
            if isinstance(req_id, str):
                channel.send({"type": "release_ack", "req_id": req_id, "ok": released})
            return
        if mtype == "stop":
            job_id = msg.get("job_id")
            try:
                self._on_stop(job_id if isinstance(job_id, str) else None)
            except Exception:
                pass
            return
        if mtype == "run":
            req_id = msg.get("req_id")
            job_id = msg.get("job_id")
            payload = msg.get("payload")
            if not isinstance(req_id, str) or not isinstance(job_id, str) or not isinstance(payload, dict):
                return

            def _on_done(final_payload: dict[str, Any]) -> None:
                with self._lock:
                    self._owned_jobs.discard(job_id)
                try:
                    channel.send({"type": "job_done", "job_id": job_id, "payload": final_payload})
                except (OSError, ProtocolError, ValueError):
                    channel.close()
                self.notify_status()

            with self._lock:
                self._owned_jobs.add(job_id)
            try:
                code, res = self._on_run(payload, job_id, _on_done)
            except Exception as exc:
                code, res = 500, {"ok": False, "status": "error", "error": str(exc)}
            if code != 200:
                with self._lock:
                    self._owned_jobs.discard(job_id)
            channel.send({"type": "run_ack", "req_id": req_id, "job_id": job_id, "code": code, "payload": res})
            self.notify_status()
