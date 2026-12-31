"""Windows Live. The WPF bar and the client exchange JSON on two private pipes."""
import argparse
import base64
import contextlib
import ctypes as C
import json
import os
from pathlib import Path
import queue
import secrets
import socket
import subprocess
import sys
import threading
import time

from PIL import Image, ImageDraw

import cli
import control_api
import hermes_install
import hub
import win32desk as win


class NoRelayError(RuntimeError):
    """Raised when a remote relay task is submitted before any relay is configured."""


def _norm_relay(addr):
    if not addr:
        return ""
    text = str(addr).strip()
    for prefix in ("http://", "https://"):
        if text.lower().startswith(prefix):
            text = text[len(prefix):]
    return text.rstrip("/").lower()


def connection_config_path():
    appdata = os.getenv("APPDATA")
    if appdata:
        return Path(appdata) / "FlashCUA" / "connection.json"
    return Path.home() / ".config" / "flashcua" / "connection.json"


def dpapi_unprotect(b64_text):
    """Decrypt a base64 Windows DPAPI CurrentUser blob created by LivePanel.exe."""
    if not b64_text or sys.platform != "win32":
        return ""
    try:
        raw = base64.b64decode(b64_text.strip())
    except Exception:
        return ""
    if not raw:
        return ""

    class _DataBlob(C.Structure):
        _fields_ = [("cbData", win.W.DWORD), ("pbData", C.POINTER(C.c_byte))]

    crypt32 = C.WinDLL("crypt32", use_last_error=True)
    kernel32 = C.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptUnprotectData.argtypes = [
        C.POINTER(_DataBlob), C.c_void_p, C.c_void_p,
        C.c_void_p, C.c_void_p, win.W.DWORD, C.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = win.W.BOOL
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


def read_matching_run_key(relay):
    """Read a local run key file only when its sibling endpoint file matches relay (no env mutation)."""
    target = _norm_relay(relay)
    if not target:
        return ""
    candidates = [Path(os.getenv("LIVE_RUN", cli.HERE / ".run")), cli.HERE / ".run"]
    for run_dir in candidates:
        key_file = run_dir / "key"
        ep_file = run_dir / "endpoint"
        if not key_file.is_file() or not ep_file.is_file():
            continue
        try:
            ep = _norm_relay(ep_file.read_text(encoding="utf-8"))
            if ep == target:
                key = key_file.read_text(encoding="utf-8").strip()
                if key:
                    return key
        except OSError:
            continue
    return ""


def load_matching_run_key(relay):
    """Load a local run key file only when its sibling endpoint file matches relay."""
    if os.environ.get("LIVE_KEY"):
        return False
    key = read_matching_run_key(relay)
    if key:
        os.environ["LIVE_KEY"] = key
        return True
    return False


def device_identity_path():
    """Store per-PC device_id in LOCALAPPDATA on Windows so roaming profiles do not collide."""
    if sys.platform == "win32":
        local_app = os.getenv("LOCALAPPDATA")
        if local_app:
            return Path(local_app) / "FlashCUA" / "device.json"
    return control_api.config_dir() / "device.json"


def ensure_device_id():
    """Return a stable per-PC device_id stored in %LOCALAPPDATA%\\FlashCUA\\device.json (or POSIX config dir)."""
    path = device_identity_path()
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                existing = str(data.get("device_id") or "").strip()
                if existing:
                    return existing
    except Exception:
        pass
    new_id = secrets.token_hex(6)
    try:
        control_api._write_private_json(path, {"device_id": new_id})
    except OSError:
        pass
    return new_id


def load_saved_connection():
    """Load saved relay address, PC alias, and DPAPI-decrypted LIVE_KEY from connection.json."""
    path = connection_config_path()
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            return {}
        relay = str(data.get("relay") or "").strip()
        key = dpapi_unprotect(str(data.get("key_dpapi") or ""))
        device_name = str(data.get("device_name") or "").strip()
        hub_override = str(data.get("hub") or "").strip()
        return {"relay": relay, "key": key, "device_name": device_name, "hub": hub_override}
    except Exception:
        return {}


def resolve_monitor_for_hwnd(target_hwnd, screens=None):
    """Return 1-based monitor index owning target_hwnd's center (or cursor fallback)."""
    screens = win.monitors() if screens is None else screens
    if not screens:
        return 1
    cx = cy = None
    if target_hwnd and sys.platform == "win32":
        try:
            get_window_rect = win.api("GetWindowRect", win.W.BOOL, win.W.HWND, C.POINTER(win.W.RECT))
            rect = win.W.RECT()
            if get_window_rect(win.W.HWND(int(target_hwnd)), C.byref(rect)):
                w, h = rect.right - rect.left, rect.bottom - rect.top
                # Ignore virtual-desktop spanning windows (e.g. Progman) so cursor picks the active monitor.
                fits_single = any(w <= m["width"] + 32 and h <= m["height"] + 32 for m in screens)
                if w > 0 and h > 0 and fits_single:
                    cx = (rect.left + rect.right) // 2
                    cy = (rect.top + rect.bottom) // 2
        except Exception:
            pass
    if cx is None and sys.platform == "win32":
        try:
            pt = win.W.POINT()
            if win.cursor_pos(C.byref(pt)):
                cx, cy = pt.x, pt.y
        except Exception:
            pass
    if cx is not None and cy is not None:
        for i, m in enumerate(screens, 1):
            if m["left"] <= cx < m["left"] + m["width"] and m["top"] <= cy < m["top"] + m["height"]:
                return i
    return next((i for i, m in enumerate(screens, 1) if m.get("is_primary")), 1)


def logo_image(size):
    shape = Image.new("RGBA", (240, 240))
    pen = ImageDraw.Draw(shape)
    pen.ellipse((0, 0, 239, 239), fill="#00695f")
    pen.polygon([(x * 8, y * 8) for x, y in ((17, 3), (7, 17), (14, 17),
                                           (12, 27), (23, 12), (16, 12))], fill="white")
    return shape.resize((size, size), Image.Resampling.LANCZOS)


class DesktopHands(win.Hands):
    """Never type into our own prompt or let an agent click enable the mic."""
    panel = None
    panel_pid = None
    pass_click = False
    user_at = give_back = None
    task_active = None
    action_delay_ms = 0

    def __init__(self, desk, cmd="ctrl", typing_ms=1.0, *, draw=None, action_delay_ms=0):
        self.action_delay_ms = max(0, min(2000, int(action_delay_ms or 0)))
        super().__init__(desk, cmd, typing_ms, draw=draw)

    def owns(self, hwnd):
        pid = win.W.DWORD()
        win.window_thread(hwnd, C.byref(pid))
        return pid.value == self.panel_pid

    def _guard(self):
        super()._guard()
        if not self.owns(win.foreground()):
            return
        if self.down:
            raise RuntimeError("Live regained focus during input. Released the held keys and buttons.")
        deadline = time.perf_counter() + 1.5
        next_ask = 0.0
        while self.owns(win.foreground()):
            if self.down:
                raise RuntimeError("Live regained focus during input. Released the held keys and buttons.")
            now = time.perf_counter()
            if now >= deadline:
                raise RuntimeError(
                    "FlashCUA panel holds focus (close any open FlashCUA dialog or click the target window)."
                )
            if self.panel and now >= next_ask:
                next_ask = now + 0.3
                try:
                    import win32gui
                    win32gui.SendMessageTimeout(self.panel, 0x8003, 0, 0, 2, 200)
                except Exception:
                    pass
            self._gap(20)
            super()._guard()

    def _tap_target(self, x, y):
        target = super()._tap_target(x, y)
        if target and target == self.panel:
            # Windows routes a pen press asynchronously. Let the bar stay
            # transparent to hit testing through delivery, then restore it
            # on the UI thread. Always check the actual foreground target.
            import win32gui
            win32gui.SendMessageTimeout(self.panel, 0x8002, 2, 0, 2, 200)
            target = super()._tap_target(x, y)
            if not target or self.owns(target):
                raise RuntimeError("Live could not reach the app under the bar.")
        return target

    def _button(self, button, down):
        import win32gui
        keep = False
        try:
            if down:
                p = win.W.POINT()
                if not win.cursor_pos(C.byref(p)):
                    raise C.WinError(C.get_last_error())
                if self.owns(win.window_at(p)):
                    # Only the bar changes hit testing, only for this click.
                    win32gui.SendMessageTimeout(self.panel, 0x8002, 1, 0, 2, 200)
                    self.pass_click = True
                    if self.owns(win.window_at(p)):
                        raise RuntimeError("Live could not reach the app under the bar.")
            super()._button(button, down)
            keep = down and button not in (4, 5)
        finally:
            if self.pass_click and not keep:
                self.pass_click = False
                win32gui.SendMessageTimeout(self.panel, 0x8002, 0, 0, 2, 200)

    def _at_target(self, point):
        x, y = self.at
        return (point.x - self.desk.left - x) ** 2 + (point.y - self.desk.top - y) ** 2 <= 4

    def _task_busy(self):
        return self.task_active is not None and self.task_active.is_set()

    def _restore_user_cursor(self):
        if self.user_at is None:
            return
        target_user = self.user_at
        self.user_at = None
        p = win.W.POINT()
        if (not self.mouse_held
                and not any(win.key_state(b) & 0x8000 for b in (1, 2, 4))
                and win.cursor_pos(C.byref(p)) and self._at_target(p)):
            win.user.SetCursorPos(*target_user)

    def _let_go(self):
        try:
            super()._let_go()
        finally:
            self.give_back = None
            self._restore_user_cursor()

    def _next_job(self):
        # A pen tap moves the Windows pointer asynchronously. When idle
        # (no active task), restore the user's cursor only if the user hasn't
        # moved and no further action has arrived. While a task is running,
        # keep the pointer at the last action so hover states stay open and
        # the model's pointer feedback matches the last click/move.
        if self.give_back is not None:
            deadline, self.give_back = self.give_back, None
            if not self._task_busy():
                try:
                    job = self.q.get(timeout=max(0, deadline - time.perf_counter()))
                    # The queue barrier that acknowledges an action isn't input.
                    if job and job[1] and job[1][:2] == ("event", "noop"):
                        self.give_back = deadline
                    return job
                except queue.Empty:
                    if not self.active.is_set() and self.q.empty():
                        self._restore_user_cursor()
        return super()._next_job()

    def perform(self, step):
        if step[0] == "event" and step[1] in (
            "click", "double", "triple", "right", "middle", "scroll", "drag", "move", "mousedown", "mouseup"
        ):
            win.physical_pixels()
            old = win.W.POINT()
            restore = not self.mouse_held and win.cursor_pos(C.byref(old))
            if restore and (self.user_at is None or not self._at_target(old)):
                self.user_at = old.x, old.y
            if step[1] not in ("scroll", "move", "mousedown", "mouseup") and self.point(step[2], 0):
                self.draw(("event", "click", step[2][:2], []), self.units)
            super().perform(step)
            if (
                step[1] not in ("move", "mousedown")
                and restore
                and not self.mouse_held
                and not self.active.is_set()
                and not self._task_busy()
            ):
                self.give_back = time.perf_counter() + .060
        else:
            super().perform(step)
        if self.action_delay_ms > 0 and step[0] == "event" and step[1] != "noop":
            self._gap(self.action_delay_ms)


class Conversation(cli.Run):
    """Keep history and the Live session across requests, with no idle capture."""
    save_final = False  # closing the app can be much later than the last task

    def __init__(self, args, task, out, desk, hands, events):
        super().__init__(args, task, out, desk, hands)
        self.events = events
        self.active = threading.Event()
        if hasattr(hands, "task_active"):
            hands.task_active = self.active
        self.words = []
        self.serial = 0
        self.overlap = False
        self.request_frame = 0
        self.request_time = None
        self.request_turn = None
        self.pending_end = None
        self.last = None
        self.working_ms = 0.
        self.active_from = None

    def say(self, text, serial):
        with self.state:
            if self.over.is_set():
                return False
            self.serial, self.task = serial, text
            self.overlap = self.active.is_set()
            self.pending_end = None
            self.deadline = time.perf_counter() + self.a.timeout
            self.words.append(text)
            if self.active_from is None:
                self.active_from = self.ms()
            self.active.set()
            self.kick.set()
            return True

    def stop_scope(self):
        # Client.arm covers cold starts as well as active work. On completion
        # it releases Esc even though this session remains open.
        return contextlib.nullcontext()

    def has_pending_request(self):
        with self.state:
            return not self.over.is_set() and bool(self.words)

    def requests(self, frame):
        with self.state:
            words, self.words = self.words, []
            if self.over.is_set() or not words:
                return ()
            requests = tuple((self.ms(), word) for word in words)
            self.request_frame = frame
            self.request_time = requests[-1][0]
            self.request_turn = None
            return requests

    def on_turn(self, turn):
        super().on_turn(turn)
        # A retry can reuse an older screenshot, and a text-only turn has no
        # new frame. The server echoes the client time of each SAY it used.
        with self.state:
            if (self.request_time is None or self.words or not self.capturing()
                    or not any(sent == self.request_time for _, sent in turn.get("heard", ()))):
                return
            self.request_turn = turn["n"]
            self.request_time = None
            pending, self.pending_end = self.pending_end, None
            if pending and pending[0] >= self.request_turn:
                self._complete(*pending[1:])

    def next_tick(self, nxt):
        if not self.active.is_set():
            if hasattr(self.desk, "pause"):
                self.desk.pause()
            while not self.over.is_set() and not self.active.wait(.1):
                pass
            self.kick.clear()
            return time.perf_counter() + .1
        return super().next_tick(max(nxt, time.perf_counter()))

    def capturing(self):
        return self.active.is_set() and not self.over.is_set()

    def schedule(self, step, done, act=None):
        with self.state:
            if self.capturing():
                self.hands.run(step, done, act=act)

    def completed(self, status, text, *, frame=None):
        with self.state:
            if self.over.is_set() or self.active_from is None or self.words:
                return
            if self.request_turn is not None:
                if self.acted < self.request_turn:
                    return
            elif self.overlap or (frame is not None and frame < self.request_frame):
                # The input worker can finish before the turn log arrives.
                self.pending_end = self.acted, status, text
                return
            self._complete(status, text)

    def _complete(self, status, text):
        # Called under self.state by either the input or the receive thread.
        self.active.clear()
        self.pending_end = None
        self.hands.drop()
        self.last = status, text
        elapsed = self.ms() - self.active_from
        self.working_ms += elapsed
        self.active_from = None
        self.log("completed", task=self.task, status=status, text=text, elapsed_ms=round(elapsed, 2))
        with self.evl:
            self.ev.flush()
        self.events.put(("result", (self, self.serial, status, text)))

    def duration(self, outcome):
        # A conversation can sit open for hours between requests.
        end = outcome.get("at", self.ms())
        active = self.working_ms + (end - self.active_from if self.active_from is not None else 0)
        return dict(seconds=round(active / 1e3, 2), session_seconds=round(end / 1e3, 2))

    def draw(self, step, units):
        _, name, args, _ = step
        points = [max(0, min(1, float(n) / units[i % 2]))
                  for i, n in enumerate(args[:2 if name in ("note", "point") else 4])]
        event = dict(name=name, points=points, box=self.desk.box,
                     text=args[2] if name == "note" else "", serial=self.serial)
        self.events.put(("draw", (self, event)))


_CAPTURE_TIERS = ("auto", "fast", "balanced", "high", "ultra")


def _valid_capture_size(value):
    s = str(value or "").strip().lower()
    if s in _CAPTURE_TIERS:
        return s
    if "x" not in s:
        return None
    parts = s.split("x", 1)
    try:
        w, h = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if w > 0 and h > 0 and w % 32 == 0 and h % 32 == 0:
        return f"{w}x{h}"
    return None


class Client:
    def __init__(self, args, emit, events, loading):
        self.args, self.emit, self.events = args, emit, events
        self.loading = loading
        self.local = None
        self.queued = []
        self.run = self.worker = self.report = None
        self.scope = self.hwnd = self.pid = None
        self.serial = 0
        self.cancelled = None
        self.failure = None
        self.external_key = bool(os.environ.get("LIVE_KEY"))
        self.initial_relay = _norm_relay(args.relay)
        self.saved_key_loaded = False
        self.pending_reconnect = None
        self._api_lock = threading.Lock()
        self.active_external = None
        self.jobs = {}
        self.last_screens = []
        self.last_selected_screen = 1
        self.cli_capture_size = _valid_capture_size(getattr(args, "size", None)) or "auto"
        self.last_capture_size = self.cli_capture_size
        self.device_id = ensure_device_id()
        self.hostname = socket.gethostname() or self.device_id
        self.device_name = self.hostname
        self.hub_override = ""
        self.control_enabled = True
        self.control_server = None
        self.hub_client = None
        self.apply_saved_connection(override_relay=False)

    def start_control_server(self):
        control_api.record_installed_executable()
        cfg = control_api.load_or_create_control_config()
        with self._api_lock:
            self.control_enabled = bool(cfg["enabled"])
        if self.control_server is None:
            self.control_server = control_api.ControlServer(
                on_status=self._api_status,
                on_run=self._api_run,
                on_stop=self._api_stop,
                on_job=self._api_job,
                on_devices=self._api_devices,
            )
        self.control_server.start(
            enabled=cfg["enabled"],
            bind=cfg["bind"],
            port=cfg["port"],
            token=cfg["token"],
        )
        if self.hub_client is None:
            self.hub_client = hub.HubClient(
                get_config=self._hub_config,
                on_status=self._api_status,
                on_run=self._hub_run,
                on_stop=self._api_stop,
                on_release_session=self._hub_release_session,
                on_state_change=lambda st: self.events.put(("hub_state", st)),
            )
            self.hub_client.start()
        else:
            self.hub_client.reconfigure()
        self.emit_control_info()

    def stop_control_server(self):
        if self.hub_client is not None:
            self.hub_client.stop()
            self.hub_client = None
        if self.control_server is not None:
            self.control_server.stop()

    def _hub_config(self):
        with self._api_lock:
            enabled = self.control_enabled
            local_mode = bool(self.local or self.loading)
            relay = self.args.relay or ""
            hub_override = os.getenv("LIVE_HUB", "").strip() or self.hub_override
            dev_name = self.device_name or self.hostname
        if not enabled or local_mode:
            hub_addr = None
        else:
            hub_addr = hub.derive_hub_address(relay, hub_override)
        key = os.environ.get("LIVE_KEY", "").strip()
        if not key and relay:
            key = read_matching_run_key(relay)
        return {
            "hub_addr": hub_addr,
            "live_key": key,
            "device_id": self.device_id,
            "device_name": dev_name,
            "hostname": self.hostname,
            "platform": sys.platform,
        }

    def _notify_hub_status(self):
        hc = self.hub_client
        if hc is not None:
            hc.notify_status()

    def emit_control_info(self):
        info = self.control_server.info() if self.control_server is not None else {
            "enabled": False, "running": False, "bind": control_api.DEFAULT_BIND,
            "port": control_api.DEFAULT_PORT, "url": "", "token": "", "error": "",
        }
        hstate = self.hub_client.state() if self.hub_client is not None else {
            "connected": False, "endpoint": "", "error": "",
        }
        installed, target = hermes_install.is_hermes_plugin_installed()
        self.emit(
            "control_info",
            enabled=info["enabled"],
            running=info["running"],
            bind=info["bind"],
            port=info["port"],
            url=info["url"],
            token=info["token"],
            error=info["error"],
            hermes_installed=installed,
            hermes_target=str(target),
            hub_connected=bool(hstate.get("connected", False)),
            hub_endpoint=str(hstate.get("endpoint") or ""),
            hub_error=str(hstate.get("error") or ""),
            device_id=self.device_id,
            device_name=self.device_name or self.hostname,
        )

    def _is_busy(self):
        return (
            self.active_external is not None
            or (self.run is not None and self.run.active.is_set())
            or bool(self.queued)
            or self.loading
        )

    def _finish_external(self, status, text, ok, *, serial=None, action_required=None):
        on_complete = None
        payload = None
        with self._api_lock:
            holder = self.active_external
            if holder is None:
                return
            if serial is not None and holder["serial"] != serial:
                return
            self.active_external = None
            elapsed = round(max(0.0, time.monotonic() - holder["started"]), 2)
            payload = {
                "ok": bool(ok),
                "job_id": holder["job_id"],
                "status": status,
                "text": text,
                "elapsed_s": elapsed,
                "device": self.device_name or self.hostname,
                "device_id": self.device_id,
            }
            if self.report:
                payload["report_path"] = str(self.report)
            if action_required:
                payload["action_required"] = action_required
            holder["payload"] = payload
            on_complete = holder.pop("on_complete", None)
            holder["done"].set()
        if on_complete is not None and payload is not None:
            try:
                on_complete(dict(payload))
            except Exception:
                pass
        self._notify_hub_status()

    def _matches_self_device(self, selector):
        if not selector:
            return True
        needle = str(selector).strip().lower()
        return needle in {
            self.device_id.lower(),
            (self.device_name or "").lower(),
            (self.hostname or "").lower(),
        }

    def _api_status(self):
        with self._api_lock:
            busy = self._is_busy()
            worker = self.worker
            has_session = (self.run is not None) or (worker is not None and worker.is_alive())
            screens = list(self.last_screens)
            selected = self.last_selected_screen
            relay = self.args.relay or ""
            local_mode = bool(self.local or self.loading)
            dev_name = self.device_name or self.hostname
        hstate = self.hub_client.state() if self.hub_client is not None else {}
        return {
            "mode": "single",
            "busy": busy,
            "has_session": has_session,
            "relay": relay,
            "local_mode": local_mode,
            "screens": screens,
            "selected_screen": selected,
            "device_id": self.device_id,
            "device_name": dev_name,
            "hostname": self.hostname,
            "hub_connected": bool(hstate.get("connected", False)),
            "hub_endpoint": str(hstate.get("endpoint") or ""),
            "pid": os.getpid(),
        }

    def _api_devices(self):
        st = self._api_status()
        return {
            "mode": "single",
            "device_count": 1,
            "devices": [{
                "device_id": self.device_id,
                "name": st["device_name"],
                "hostname": self.hostname,
                "platform": sys.platform,
                "busy": st["busy"],
                "screens": st["screens"],
                "selected_screen": st["selected_screen"],
            }],
        }

    def _start_external_job(self, body, *, job_id=None, on_complete=None, accept_timeout=5.0):
        try:
            clean = control_api.validate_run_payload(body)
        except ValueError as exc:
            return 400, {"ok": False, "status": "error", "error": str(exc)}, None
        if clean.get("device") and not self._matches_self_device(clean["device"]):
            return 404, {"ok": False, "status": "error", "error": f"Device {clean['device']!r} does not match this PC ({self.device_name or self.hostname})"}, None
        timeout = clean["timeout"]
        jid = job_id or f"job-{time.time_ns()}"
        holder = {
            "job_id": jid,
            "accepted": threading.Event(),
            "done": threading.Event(),
            "cancelled": False,
            "code": 500,
            "payload": {"ok": False, "job_id": jid, "status": "error", "text": "Control request not processed"},
            "serial": 0,
            "started": time.monotonic(),
            "deadline": time.monotonic() + timeout,
            "on_complete": on_complete,
        }
        self.events.put(("api_run", (clean, holder, timeout)))
        if not holder["accepted"].wait(timeout=accept_timeout):
            with self._api_lock:
                if not holder["accepted"].is_set():
                    holder["cancelled"] = True
                    holder["code"] = 503
                    holder["payload"] = {"ok": False, "job_id": jid, "status": "error", "error": "FlashCUA UI loop did not respond"}
                    holder["on_complete"] = None
                    holder["done"].set()
                    return 503, holder["payload"], None
        if holder["code"] != 200:
            holder["on_complete"] = None
            return holder["code"], holder["payload"], None
        return 200, {"ok": True, "job_id": jid, "status": "running"}, holder

    def _hub_run(self, body, job_id, on_done):
        code, payload, _holder = self._start_external_job(
            body,
            job_id=job_id,
            on_complete=on_done,
            accept_timeout=hub.CLIENT_ACCEPT_TIMEOUT_S,
        )
        return code, payload

    def _hub_release_session(self):
        state = {"event": threading.Event(), "ok": False}
        self.events.put(("hub_release_session", state))
        if not state["event"].wait(timeout=2.0):
            return False
        return bool(state["ok"])

    def _api_run(self, body):
        code, init_payload, holder = self._start_external_job(body)
        if code != 200 or holder is None:
            return code, init_payload
        clean = control_api.validate_run_payload(body)
        timeout = clean["timeout"]
        wait_s = clean["wait_s"]
        job_id = holder["job_id"]
        if wait_s is not None:
            if holder["done"].wait(timeout=wait_s):
                return 200, holder["payload"]
            elapsed = round(max(0.0, time.monotonic() - holder["started"]), 2)
            return 202, {"ok": True, "job_id": job_id, "status": "running", "elapsed_s": elapsed}
        if not holder["done"].wait(timeout=timeout + 10.0):
            timeout_msg = f"Task timed out after {timeout:.0f}s"
            self.events.put(("api_stop", {"job_id": job_id, "reason": "timeout", "text": timeout_msg}))
            if holder["done"].wait(timeout=3.0):
                return 504, holder["payload"]
            elapsed = round(max(0.0, time.monotonic() - holder["started"]), 2)
            return 504, {"ok": False, "job_id": job_id, "status": "timeout", "text": timeout_msg, "elapsed_s": elapsed}
        return 200, holder["payload"]

    def _api_job(self, job_id, wait_s=0.0):
        with self._api_lock:
            holder = self.jobs.get(job_id)
        if holder is None:
            return 404, {"ok": False, "error": f"Unknown job_id: {job_id}"}
        if not holder["done"].is_set() and wait_s > 0:
            remaining = max(0.0, holder["deadline"] - time.monotonic())
            holder["done"].wait(timeout=min(wait_s, remaining + 1.0))
        if holder["done"].is_set():
            return 200, holder["payload"]
        if time.monotonic() > holder["deadline"] + 5.0:
            timeout_msg = "Task timed out"
            self.events.put(("api_stop", {"job_id": job_id, "reason": "timeout", "text": timeout_msg}))
            if holder["done"].wait(timeout=3.0):
                return 504, holder["payload"]
            elapsed = round(max(0.0, time.monotonic() - holder["started"]), 2)
            return 504, {"ok": False, "job_id": job_id, "status": "timeout", "text": timeout_msg, "elapsed_s": elapsed}
        elapsed = round(max(0.0, time.monotonic() - holder["started"]), 2)
        return 202, {"ok": True, "job_id": job_id, "status": "running", "elapsed_s": elapsed}

    def _api_stop(self, job_id=None, device=None):
        if device and not self._matches_self_device(device):
            return 404, {"ok": False, "error": f"Device {device!r} does not match this PC ({self.device_name or self.hostname})"}
        payload = {"job_id": job_id} if job_id else {}
        self.events.put(("api_stop", payload))
        return 200, {"ok": True, "status": "stopping", **({"job_id": job_id} if job_id else {})}

    def apply_saved_connection(self, override_relay=False, explicit_relay=None, *, notify_hub=True):
        prev_relay = _norm_relay(self.args.relay)
        prev_eff_key = os.environ.get("LIVE_KEY", "").strip() or (read_matching_run_key(self.args.relay) if self.args.relay else "")
        prev_conn = (prev_relay, prev_eff_key, self.hub_override)
        prev_name = self.device_name
        saved = load_saved_connection()
        saved_relay = _norm_relay(saved.get("relay"))
        with self._api_lock:
            self.device_name = saved.get("device_name") or self.hostname
            self.hub_override = saved.get("hub") or ""
        if explicit_relay is not None:
            self.args.relay = str(explicit_relay).strip() or None
        elif override_relay:
            self.args.relay = saved.get("relay") or None
        elif not self.args.relay and saved.get("relay"):
            self.args.relay = saved["relay"]

        active_relay = _norm_relay(self.args.relay)
        relay_matches = bool(active_relay and saved_relay and active_relay == saved_relay)
        if relay_matches and saved.get("key") and (override_relay or not self.external_key):
            os.environ["LIVE_KEY"] = saved["key"]
            self.saved_key_loaded = True
            self.external_key = False
        else:
            if self.saved_key_loaded:
                os.environ.pop("LIVE_KEY", None)
                self.saved_key_loaded = False
            elif override_relay and self.external_key and active_relay != self.initial_relay:
                os.environ.pop("LIVE_KEY", None)
                self.external_key = False
        new_eff_key = os.environ.get("LIVE_KEY", "").strip() or (read_matching_run_key(self.args.relay) if self.args.relay else "")
        new_conn = (_norm_relay(self.args.relay), new_eff_key, self.hub_override)
        if notify_hub and self.hub_client is not None:
            if new_conn != prev_conn:
                self.hub_client.reconfigure()
            elif self.device_name != prev_name:
                self.hub_client.notify_status()

    def emit_init(self):
        launcher = sys.executable if getattr(sys, "frozen", False) else ""
        self.emit(
            "init",
            relay=self.args.relay or "",
            has_key=bool(os.environ.get("LIVE_KEY")),
            launcher=launcher,
            local_mode=bool(self.loading),
        )

    def screens(self):
        screens = win.monitors()
        selected = self.args.display or next((i for i, m in enumerate(screens, 1) if m.get("is_primary")), 1)
        if not 1 <= selected <= len(screens):
            selected = 1
        labels = [f"Screen {i}  ·  {m['width']} × {m['height']}" for i, m in enumerate(screens, 1)]
        with self._api_lock:
            self.last_screens = labels
            self.last_selected_screen = selected
        self.emit("screens", screens=labels, selected=selected)
        self._notify_hub_status()

    def arm(self):
        if self.scope:
            return
        cancelled = self.cancelled = threading.Event()

        def stop():
            cancelled.set()
            run = self.run
            if run and cancelled is self.cancelled:
                run.finish("interrupted")
            self.events.put(("escape", cancelled))
        scope = win.stop_key(stop)
        scope.__enter__()
        self.scope = scope

    def disarm(self):
        if self.scope:
            self.scope.__exit__(None, None, None)
            self.scope = self.cancelled = None

    def finish(self, interrupted=True):
        self.queued.clear()
        run, self.run = self.run, None
        if run:
            if not interrupted and run.last and not run.active.is_set():
                run.finish(*run.last)
            else:
                run.finish("interrupted")
        self.disarm()

    def say(self, data):
        self.serial = data["serial"]
        if self.failure:
            self.emit("error", text=self.failure)
            return
        self.arm()
        self.queued.append(data)
        if not self.loading:
            self.submit()

    def _resolve_capture_size(self, req_raw):
        """Resolve capture size: None keeps current, '' resets to CLI --size, valid WxH overrides."""
        if req_raw is None:
            return self.last_capture_size
        clean = str(req_raw).strip()
        if not clean:
            return self.cli_capture_size
        return _valid_capture_size(clean) or self.last_capture_size

    def submit(self):
        if not self.queued or self.cancelled.is_set():
            return
        data = self.queued[-1]
        text = " ".join(item["text"] for item in self.queued)
        args = self.args
        recording = "changed" if data["save"] else "none"
        display = int(data["screen"])
        if data.get("auto_screen"):
            resolved = resolve_monitor_for_hwnd(data.get("target_hwnd", 0))
            if resolved != display:
                display = resolved
                self.emit("screen_selected", selected=display)
        action_delay_ms = max(0, min(2000, int(data.get("action_delay_ms", 0) or 0)))
        typing_ms = max(0.5, min(200.0, float(data.get("typing_ms", args.typing_ms) or args.typing_ms)))
        timeout = max(15.0, min(3600.0, float(data.get("timeout", args.timeout) or args.timeout)))
        capture_size = self._resolve_capture_size(data.get("capture_size"))
        if self.local and capture_size == "ultra":
            # Local NInfer starts with --vision-max-merged 2048; cap ultra (~3600 tokens) to high (~2040).
            capture_size = "high"
        args.typing_ms, args.timeout = typing_ms, timeout

        if self.run and (
            args.frames != recording
            or args.display != display
            or getattr(args, "size", self.cli_capture_size) != capture_size
            or self.run.over.is_set()
        ):
            self.run.finish("interrupted")
            self.run = None
        if self.run:
            self.last_capture_size = capture_size
            self.run.hands.typing = typing_ms / 1e3
            self.run.hands.action_delay_ms = action_delay_ms
            if self.run.say(text, self.serial):
                self.queued.clear()
                self.emit("working", text=text, serial=self.serial)
                self._notify_hub_status()
            return
        # An interrupted session may still be closing its link. Never overlap
        # its input worker with a new one, or replay the cancelled instruction.
        if self.worker:
            return
        if not self.local:
            self.apply_saved_connection(override_relay=False, notify_hub=False)
            if not args.relay:
                raise NoRelayError("No relay server configured. Right-click the bar (or press Ctrl+,) -> Connection.")
            if load_matching_run_key(args.relay):
                self.saved_key_loaded = True
        relay = self.local or cli.endpoint(args)
        prev_args = (getattr(args, "frames", None), getattr(args, "display", None),
                     getattr(args, "size", self.cli_capture_size), getattr(args, "max_tiles", None))
        args.frames, args.display, args.size = recording, display, capture_size
        args.max_tiles = 2048 if self.local else None
        options = {"dump": False, "machine": args.machine, "zoom": True}
        try:
            desk = cli.capture(args)
        except BaseException:
            args.frames, args.display, args.size, args.max_tiles = prev_args
            raise
        self.last_capture_size = capture_size
        desk.panel = self.hwnd
        hands = DesktopHands(desk, cmd=args.cmd, typing_ms=args.typing_ms, action_delay_ms=action_delay_ms)
        hands.panel, hands.panel_pid = self.hwnd, self.pid
        out = Path(os.getenv("LIVE_RUN", cli.HERE / ".run")) / f"client-{time.time_ns()}"
        try:
            run = self.run = Conversation(args, text, out, desk, hands, self.events)
        except BaseException:
            hands.close()
            desk.close()
            raise
        hands.draw = run.draw
        run.say(text, self.serial)
        if self.cancelled.is_set():
            run.finish("interrupted")
        self.queued.clear()
        self.emit("working", text=text, serial=self.serial)
        self._notify_hub_status()

        def work():
            try:
                result = run.go(relay, options, args.timeout)
            except Exception as e:
                result = dict(status="error", text=str(e))
            finally:
                hands.close()
            self.events.put(("closed", (run, result)))
        self.worker = threading.Thread(target=work, name="Live session")
        self.worker.start()

    def event(self, kind, data):
        if kind == "loading":
            self.emit("loading", text=data)
        elif kind == "ready":
            self.loading = False
            self.local = data
            if not self.local and self.args.relay:
                cli.endpoint(self.args)
            self.emit("ready")
            self.submit()
        elif kind == "failure":
            self.failure = data
            self.finish()
            self._finish_external("error", str(data), False)
            self.emit("failure", text=data)
        elif kind == "draw":
            run, marked = data
            if run is self.run:
                self.emit("draw", **marked)
        elif kind == "result":
            run, serial, status, text = data
            if run is not self.run or serial != self.serial or self.cancelled.is_set():
                return
            self.disarm()
            failed = status == "fail"
            message = cli.display_result(text or ("Could not do it" if failed else "Done"))
            self._finish_external("error" if failed else "done", message, not failed, serial=serial)
            self.emit("error" if failed else "result", text=message, serial=serial)
            self.emit("report")
            self._notify_hub_status()
        elif kind == "closed":
            run, result = data
            self.worker = None
            if (run.out / "index.html").is_file():
                self.report = run.out / "index.html"
            if self.pending_reconnect is not None:
                (explicit,) = self.pending_reconnect
                self.pending_reconnect = None
                self.apply_saved_connection(override_relay=True, explicit_relay=explicit)
                self.emit_init()
                self.emit_control_info()
            if run is self.run:
                self.run = None
                if not self.queued:
                    self.disarm()
                    if result["status"] == "interrupted":
                        self._finish_external("interrupted", "Interrupted", False)
                        self.emit("stopped", serial=self.serial)
                    else:
                        err_text = result.get("text") or result["status"]
                        self._finish_external("error", err_text, False)
                        self.emit("error", text=err_text, serial=self.serial)
            self._notify_hub_status()
            self.submit()
        elif kind == "escape" and data is self.cancelled:
            self.finish()
            self._finish_external("interrupted", "Stopped by user (Esc)", False)
            self.emit("stopped", serial=self.serial)
            self._notify_hub_status()
        elif kind == "say":
            self.say(data)
        elif kind == "api_run":
            body, holder, timeout = data
            with self._api_lock:
                if holder.get("cancelled"):
                    return
                if self.failure:
                    holder["code"] = 503
                    holder["payload"] = {"ok": False, "status": "error", "error": self.failure}
                    holder["accepted"].set()
                    return
                if self._is_busy():
                    holder["code"] = 409
                    holder["payload"] = {"ok": False, "status": "busy", "error": "FlashCUA is already running a task"}
                    holder["accepted"].set()
                    return
                self.serial += 1
                holder["serial"] = self.serial
                self.active_external = holder
                self.jobs[holder["job_id"]] = holder
                if len(self.jobs) > 32:
                    oldest = next(iter(self.jobs))
                    if self.jobs[oldest] is not self.active_external:
                        del self.jobs[oldest]
                holder["code"] = 200
                holder["accepted"].set()
            task = body["task"]
            display = body["display"]
            auto_screen = display is None
            screen_num = display if display is not None else self.last_selected_screen
            typing_ms = body["typing_ms"] if body["typing_ms"] is not None else self.args.typing_ms
            self.emit("external_task", text=task, serial=self.serial)
            self.say({
                "text": task,
                "serial": self.serial,
                "screen": screen_num,
                "auto_screen": auto_screen,
                "target_hwnd": 0,
                "save": False,
                "timeout": timeout,
                "action_delay_ms": body["action_delay_ms"],
                "typing_ms": typing_ms,
                "capture_size": self.last_capture_size,
            })
        elif kind == "api_stop":
            req_job_id = data.get("job_id") if isinstance(data, dict) else None
            req_serial = data.get("serial") if isinstance(data, dict) else None
            reason = str(data.get("reason") or "interrupted") if isinstance(data, dict) else "interrupted"
            stop_text = str(data.get("text") or "Stopped via control API") if isinstance(data, dict) else "Stopped via control API"
            should_stop = False
            stop_serial = None
            with self._api_lock:
                if req_job_id:
                    active = self.active_external
                    if active is not None and active["job_id"] == req_job_id:
                        should_stop = True
                        stop_serial = active["serial"]
                elif req_serial is not None:
                    if req_serial == self.serial:
                        should_stop = True
                        stop_serial = req_serial
                else:
                    should_stop = True
            if should_stop:
                self.finish(interrupted=True)
                self._finish_external(reason, stop_text, False, serial=stop_serial)
                self.emit("stopped", serial=self.serial)
        elif kind in ("stop", "pause"):
            self.serial = data["serial"]
            self.finish(interrupted=kind == "stop")
            self._finish_external("interrupted", "Paused by user" if kind == "pause" else "Stopped by user", False)
            self.emit("stopped", serial=self.serial)
        elif kind == "control_config":
            cfg = control_api.load_or_create_control_config(
                rotate_token=bool(data.get("rotate_token", False))
            )
            saved = control_api.save_control_config(
                enabled=bool(data.get("enabled", cfg["enabled"])),
                bind=str(data.get("bind", cfg["bind"])),
                port=int(data.get("port", cfg["port"])),
                token=cfg["token"],
            )
            with self._api_lock:
                self.control_enabled = bool(saved["enabled"])
            if self.control_server is None:
                self.start_control_server()
            else:
                self.control_server.start(
                    enabled=saved["enabled"],
                    bind=saved["bind"],
                    port=saved["port"],
                    token=saved["token"],
                )
                if self.hub_client is not None:
                    self.hub_client.reconfigure()
                self.emit_control_info()
        elif kind == "install_hermes_plugin":
            res = hermes_install.install_hermes_plugin(
                data.get("hermes_home") if isinstance(data, dict) else None
            )
            self.emit("hermes_install_result", **res)
            self.emit_control_info()
        elif kind == "screens":
            self.screens()
        elif kind == "hub_state":
            self.emit_control_info()
        elif kind == "device_name_changed":
            saved = load_saved_connection()
            with self._api_lock:
                self.device_name = saved.get("device_name") or self.hostname
            self._notify_hub_status()
            self.emit_control_info()
        elif kind == "hub_release_session":
            released = False
            if self._is_busy():
                released = False
            elif self.run is None and (self.worker is None or not self.worker.is_alive()):
                released = True
            else:
                worker = self.worker
                self.finish(interrupted=False)
                if worker is not None and worker.is_alive():
                    worker.join(timeout=1.5)
                released = self.run is None and (worker is None or not worker.is_alive())
            if isinstance(data, dict):
                data["ok"] = released
                ev = data.get("event")
                if isinstance(ev, threading.Event):
                    ev.set()
            elif isinstance(data, threading.Event):
                data.set()
            self._notify_hub_status()
        elif kind == "reconnect":
            self.finish(interrupted=True)
            self._finish_external("interrupted", "Reconnecting to relay", False)
            self.emit("stopped", serial=self.serial)
            explicit = data.get("relay") if isinstance(data, dict) and "relay" in data else None
            if self.worker is not None:
                # Never mutate LIVE_KEY while a previous worker may still be reading it.
                self.pending_reconnect = (explicit,)
                self._notify_hub_status()
                return
            self.pending_reconnect = None
            self.apply_saved_connection(override_relay=True, explicit_relay=explicit)
            self.emit_init()
            self.emit_control_info()
            self._notify_hub_status()
        elif kind == "report":
            if self.run and self.run.last and not self.run.active.is_set() and not self.run.over.is_set():
                # Snapshot a completed request without ending the conversation.
                run = self.run
                with run.evl:
                    run.ev.flush()
                    run.write_report(dict(status=run.last[0], text=run.last[1]))
                self.report = run.out / "index.html"
            if self.report:
                os.startfile(self.report)


def main(argv, launch=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--relay", help="Live server host:port")
    parser.add_argument("--display", type=int, help="monitor number, starting at 1")
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--size", default="auto")
    parser.set_defaults(cmd="ctrl", typing_ms=1.0, machine=cli.WINDOWS_MACHINE)
    args = parser.parse_args(argv)
    win.physical_pixels()
    bar = Path(cli.library()).resolve().with_name("LivePanel.exe")
    if not bar.is_file():
        raise RuntimeError("Missing LivePanel.exe. Run python live/windows.py setup.")
    events, closing = queue.SimpleQueue(), threading.Event()
    servers = None
    directory = Path(os.getenv("LIVE_RUN", cli.HERE / ".run"))
    directory.mkdir(exist_ok=True, parents=True)
    with (directory / "panel.log").open("ab") as log, subprocess.Popen(
            [bar], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
            text=True, encoding="utf-8", creationflags=subprocess.CREATE_NO_WINDOW) as ui:
        def emit(kind, **data):
            ui.stdin.write(json.dumps(dict(kind=kind, **data)) + "\n")
            ui.stdin.flush()

        def listen():
            try:
                for line in ui.stdout:
                    data = json.loads(line)
                    events.put((data["kind"], data))
            finally:
                events.put(("quit", None))

        client = Client(args, emit, events, launch is not None)
        threading.Thread(target=listen, name="Live panel", daemon=True).start()
        try:
            while True:
                kind, data = events.get()
                if kind == "quit":
                    break
                try:
                    if kind == "open":
                        client.hwnd, client.pid = data["hwnd"], ui.pid
                        client.screens()
                        client.emit_init()
                        client.start_control_server()
                        if launch:
                            emit("loading", text="Loading Qwen4…")
                            servers = threading.Thread(target=launch, args=(events, closing, client.hwnd), name="local services")
                            servers.start()
                        else:
                            events.put(("ready", None))
                    else:
                        client.event(kind, data)
                except NoRelayError as error:
                    client.finish()
                    client._finish_external("error", str(error), False, action_required="configure_relay")
                    emit("error", text=str(error), code="no_relay")
                except (OSError, RuntimeError, ValueError, TypeError, KeyError, SystemExit) as error:
                    client.finish()
                    client._finish_external("error", str(error), False)
                    emit("error", text=str(error))
        except BrokenPipeError:
            pass
        finally:
            client.stop_control_server()
            client._finish_external("interrupted", "FlashCUA closed", False)
            client.finish(interrupted=False)
            closing.set()
            if client.worker:
                client.worker.join()
            if servers:
                servers.join()
        return ui.wait()
