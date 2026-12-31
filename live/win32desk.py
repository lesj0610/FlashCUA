"""Windows 10/11 desktop for Live. All coordinates here are physical pixels."""
import contextlib
import ctypes as C
from ctypes import wintypes as W
import mmap
import os
from pathlib import Path
import secrets
import struct
import threading
import time

import numpy as np
from PIL import Image

from desk import Actions, Cancelled, Screen
from ril import character

user = C.WinDLL("user32", use_last_error=True)
gdi = C.WinDLL("gdi32", use_last_error=True)
kernel32 = C.WinDLL("kernel32", use_last_error=True)
try:
    dwmapi = C.WinDLL("dwmapi", use_last_error=True)
except OSError:
    dwmapi = None


def api(name, result, *args, dll=user):
    f = getattr(dll, name)
    f.argtypes, f.restype = args, result
    return f


# Win32 INPUT contains a union. In particular the keyboard variant alone is too
# small on x64, and ULONG_PTR must never be truncated to a Windows long.
class Mouse(C.Structure):
    _fields_ = [("dx", W.LONG), ("dy", W.LONG), ("data", W.DWORD), ("flags", W.DWORD),
                ("time", W.DWORD), ("extra", C.c_size_t)]


class Keyboard(C.Structure):
    _fields_ = [("vk", W.WORD), ("scan", W.WORD), ("flags", W.DWORD),
                ("time", W.DWORD), ("extra", C.c_size_t)]


class Event(C.Union):
    _fields_ = [("mouse", Mouse), ("key", Keyboard)]


class Input(C.Structure):
    _anonymous_ = ("event",)
    _fields_ = [("kind", W.DWORD), ("event", Event)]


class CursorInfo(C.Structure):
    _fields_ = [
        ("cbSize", W.DWORD),
        ("flags", W.DWORD),
        ("hCursor", W.HANDLE),
        ("ptScreenPos", W.POINT),
    ]


send_input = api("SendInput", W.UINT, W.UINT, C.POINTER(Input), C.c_int)
cursor_pos = api("GetCursorPos", W.BOOL, C.POINTER(W.POINT))
get_cursor_info = api("GetCursorInfo", W.BOOL, C.POINTER(CursorInfo))
load_cursor = api("LoadCursorW", W.HANDLE, W.HINSTANCE, C.c_void_p)
metrics = api("GetSystemMetrics", C.c_int, C.c_int)
foreground = api("GetForegroundWindow", W.HWND)
key_state = api("GetAsyncKeyState", C.c_short, C.c_int)
window_at = api("WindowFromPoint", W.HWND, W.POINT)
ancestor = api("GetAncestor", W.HWND, W.HWND, W.UINT)
client_rect = api("GetClientRect", W.BOOL, W.HWND, C.POINTER(W.RECT))
window_rect = api("GetWindowRect", W.BOOL, W.HWND, C.POINTER(W.RECT))
is_window_visible = api("IsWindowVisible", W.BOOL, W.HWND)
is_iconic = api("IsIconic", W.BOOL, W.HWND)
WNDENUMPROC = C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
enum_thread_windows = api("EnumThreadWindows", W.BOOL, W.DWORD, WNDENUMPROC, W.LPARAM)
enum_windows = api("EnumWindows", W.BOOL, WNDENUMPROC, W.LPARAM)
get_window_text_len = api("GetWindowTextLengthW", C.c_int, W.HWND)
get_window_text = api("GetWindowTextW", C.c_int, W.HWND, W.LPWSTR, C.c_int)
get_class_name = api("GetClassNameW", C.c_int, W.HWND, W.LPWSTR, C.c_int)
get_window_long = api("GetWindowLongW", W.LONG, W.HWND, C.c_int)
get_owner_window = api("GetWindow", W.HWND, W.HWND, W.UINT)
get_top_window = api("GetTopWindow", W.HWND, W.HWND)
open_process = api("OpenProcess", W.HANDLE, W.DWORD, W.BOOL, W.DWORD, dll=kernel32)
close_handle = api("CloseHandle", W.BOOL, W.HANDLE, dll=kernel32)
query_process_name = api("QueryFullProcessImageNameW", W.BOOL, W.HANDLE, W.DWORD, W.LPWSTR, C.POINTER(W.DWORD), dll=kernel32)
dwm_get_attr = (
    api("DwmGetWindowAttribute", C.c_long, W.HWND, W.DWORD, C.c_void_p, W.DWORD, dll=dwmapi)
    if dwmapi is not None
    else None
)
to_screen = api("ClientToScreen", W.BOOL, W.HWND, C.POINTER(W.POINT))
window_thread = api("GetWindowThreadProcessId", W.DWORD, W.HWND, C.POINTER(W.DWORD))
layout = api("GetKeyboardLayout", W.HANDLE, W.DWORD)
scan = api("VkKeyScanExW", C.c_short, W.WCHAR, W.HANDLE)
set_dpi = api("SetThreadDpiAwarenessContext", W.HANDLE, W.HANDLE)
STOP_KEY = "Esc"
MODEL_ESCAPE = secrets.randbits(32) or 1


def native():
    from cli import library
    return C.WinDLL(str(Path(library()).resolve().with_name("livecapture.dll")))


def physical_pixels():
    # A host process can already have a DPI mode. Set ours on each GUI/capture
    # and input thread, including ones created after Tk loaded.
    if not set_dpi(-4):  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
        raise C.WinError(C.get_last_error())


@contextlib.contextmanager
def stop_key(stop):
    """Consume the user's Escape during control, including while modifiers are held."""
    import win32event

    try:
        wait = api("wait_for_escape", C.c_long, W.HANDLE, W.HANDLE, C.c_size_t, dll=native())
    except (AttributeError, OSError) as error:
        raise RuntimeError("Missing Esc support. Run python live/windows.py setup again.") from error
    ready, closed = (win32event.CreateEvent(None, True, False, None) for _ in range(2))
    errors = []

    def listen():
        try:
            result = wait(int(ready), int(closed), MODEL_ESCAPE)
            if result < 0:
                raise C.WinError(result)
        except Exception as error:
            errors.append(error)
            if win32event.WaitForSingleObject(ready, 0) == win32event.WAIT_OBJECT_0:
                stop()  # do not continue a task if the stop control fails
        else:
            if result == 1:
                stop()
        finally:
            win32event.SetEvent(ready)

    thread = threading.Thread(target=listen, name="stop-key", daemon=True)
    thread.start()
    try:
        win32event.WaitForSingleObject(ready, win32event.INFINITE)
        if errors:
            raise RuntimeError(f"cannot reserve {STOP_KEY} to stop Live ({errors[0]})")
        yield
    finally:
        win32event.SetEvent(closed)
        thread.join()
        ready.Close()
        closed.Close()


def monitors():
    physical_pixels()
    import mss
    with mss.MSS() as capture:
        return capture.monitors[1:]


def window_box(hwnd):
    rect, origin = W.RECT(), W.POINT()
    if not client_rect(hwnd, C.byref(rect)) or not to_screen(hwnd, C.byref(origin)):
        raise C.WinError(C.get_last_error())
    return origin.x, origin.y, rect.right, rect.bottom


def virtual_screen():
    return tuple(metrics(i) for i in (76, 77, 78, 79))  # SM_X/Y/CX/CYVIRTUALSCREEN


class WindowFilter:
    """Exclude Live only from the frames sent to the model, on the capture thread."""

    def __init__(self, panel, box):
        dll = native()
        handle = C.c_void_p
        create = api("filter_open", C.c_long, W.HWND, *([C.c_int] * 4), C.POINTER(handle), dll=dll)
        self.gdi = api("filter_gdi", C.c_long, handle, W.HDC, C.c_int, C.c_int, dll=dll)
        try:
            self.gdi_rect = api("filter_gdi_rect", C.c_long, handle, W.HDC, *([C.c_int] * 4), dll=dll)
        except AttributeError:
            self.gdi_rect = None
        self.free = api("filter_close", None, handle, dll=dll)
        self.handle = handle()
        self.check(create(panel, *box, C.byref(self.handle)))

    @staticmethod
    def check(hr):
        if hr < 0:
            raise OSError(f"Could not capture beneath Live (HRESULT 0x{hr & 0xffffffff:08x})")

    def close(self):
        if self.handle:
            self.free(self.handle)
            self.handle = None


class DirectCapture:
    """DXGI Desktop Duplication. The DLL returns packed, downsampled RGB."""

    def __init__(self, box, size, window_filter=None):
        dll = native()
        handle = C.c_void_p
        create = api("capture_open", C.c_long, C.c_int, C.c_int, *([W.UINT] * 4), C.POINTER(handle), dll=dll)
        if window_filter:
            read = api("capture_read_filtered", C.c_long, handle, C.c_void_p, C.c_size_t, handle, dll=dll)
            self.read = lambda *args: read(*args, window_filter.handle)
        else:
            self.read = api("capture_read", C.c_long, handle, C.c_void_p, C.c_size_t, dll=dll)
        self.free = api("capture_close", None, handle, dll=dll)
        self.size = size
        self.last = None
        self.handle = handle()
        self.check(create(*box, *size, C.byref(self.handle)))

    @staticmethod
    def check(hr):
        if hr < 0:
            code = hr & 0xffffffff
            if code == 0x80070005:  # E_ACCESSDENIED
                raise PermissionError("Windows denied access to the desktop")
            if code in (0x80040F01, 0x80040F02, 0x80040F03):
                err = OSError(f"Live window filter capture failed (HRESULT 0x{code:08x})")
                err.hresult = code
                err.window_filter_error = True
                raise err
            err = OSError(f"DirectX display capture failed (HRESULT 0x{code:08x})")
            err.hresult = code
            raise err

    def grab(self, after_action=False):
        # The compositor can still be presenting the result of a click when
        # the settle interval expires. Give it two more refreshes on a 60 Hz
        # screen. An action need not change the screen, so the wait is bounded.
        previous = self.last
        deadline = time.perf_counter() + .035
        while True:
            pixels = self._read()
            if not after_action or previous is None or time.perf_counter() >= deadline:
                return pixels
            if pixels is not previous and not np.array_equal(pixels, previous):
                return pixels
            time.sleep(.002)

    def _read(self):
        w, h = self.size
        pixels = np.empty((h, w, 3), dtype=np.uint8)
        hr = self.read(self.handle, pixels.ctypes.data, pixels.nbytes)
        self.check(hr)
        if hr == 1 and self.last is not None:  # S_FALSE, no desktop update
            return self.last
        if hr:
            raise OSError("DirectX did not supply an initial frame")
        # Frames can outlive the next capture (delta encoding and recording).
        pixels.setflags(write=False)
        self.last = pixels
        return pixels

    def close(self):
        if self.handle:
            self.free(self.handle)
            self.handle = None
            self.last = None


class ScreenMap(mmap.mmap):
    """One published picture per section. NInfer can outlive the Python handle."""

    @staticmethod
    def allocate(w, h):
        name = "ninfer-flashcua-" + secrets.token_hex(16)
        mapping = ScreenMap(-1, w * h * 3, tagname="Local\\" + name)
        mapping.shared_name = name
        return np.ndarray((h, w, 3), np.uint8, buffer=mapping)


class CaptureDevice:
    """A reusable D3D11 device, shader and unstarted capture session."""
    def __init__(self, box, size, panel=None):
        dll = native()
        create = api("capture_stream_prepare", C.c_long, C.c_int, C.c_int, *([W.UINT] * 4),
                     W.HWND, C.POINTER(C.c_void_p), dll=dll)
        self.free = api("capture_close", None, C.c_void_p, dll=dll)
        self.box, self.size = box, size
        self.lock = threading.Lock()
        self.spare = None
        self.handle = C.c_void_p()
        DirectCapture.check(create(*box, *size, panel, C.byref(self.handle)))

    def warm(self):
        """Exercise D3D readback on black pixels before any capture has started."""
        warm = api("capture_stream_warm", C.c_long, C.c_void_p, C.c_void_p, C.c_size_t, dll=native())
        pixels = ScreenMap.allocate(*self.size)
        DirectCapture.check(warm(self.handle, pixels.ctypes.data, pixels.nbytes))
        self.spare = pixels

    def prepare_next(self):
        if self.spare is None:
            self.spare = ScreenMap.allocate(*self.size)
            self.spare.reshape(-1)[::4096] = 0

    def close(self):
        with self.lock:
            if self.handle:
                self.free(self.handle)
                self.handle = None


class GraphicsCapture(DirectCapture):
    """Windows.Graphics.Capture with per-session exclusions and frame arrival events."""
    compare = C.CDLL("msvcrt").memcmp
    compare.argtypes = C.c_void_p, C.c_void_p, C.c_size_t
    compare.restype = C.c_int

    def __init__(self, box, size, panel, shared, device=None):
        dll = native()
        handle = C.c_void_p
        start = api("capture_stream_start", C.c_long, handle, W.HWND, dll=dll)
        self.stop = api("capture_stream_stop", None, handle, W.BOOL, dll=dll)
        self.read = api("capture_stream_read", C.c_long, handle, C.c_void_p, C.c_size_t,
                        C.c_double, C.c_double, C.c_int, C.c_int, W.DWORD, C.POINTER(C.c_double), dll=dll)
        self.size, self.shared = size, shared
        self.extent = box[2:]
        self.last = self.pending = None
        self.borrowed = (device is not None and device.box == box and device.size == size
                         and device.lock.acquire(blocking=False))
        self.device = device if self.borrowed else CaptureDevice(box, size, panel)
        if self.shared:
            self.pending, self.device.spare = self.device.spare, None
        self.handle = self.device.handle
        try:
            self.check(start(self.handle, panel))
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.device is not None:
            self.stop(self.handle, self.borrowed)
            if self.borrowed:
                if self.shared:
                    self.device.spare = self.pending
                self.device.lock.release()
            else:
                self.device.close()
            self.device = self.handle = self.last = self.pending = None

    def allocate(self):
        w, h = self.size
        if not self.shared:
            return np.empty((h, w, 3), np.uint8)
        return ScreenMap.allocate(w, h)

    def prepare_next(self):
        if self.pending is None:
            if self.shared:
                self.device.prepare_next()
                self.pending, self.device.spare = self.device.spare, None
            else:
                self.pending = self.allocate()

    def grab(self, after=0.0, tap=None):
        # A desktop can be static (or present an identical frame). On input,
        # wake immediately on a change and bound the wait for a no-op.
        waited = C.c_double()
        contact, x, y = tap or (0.0, -1, -1)
        # Give a slow first pen promotion the same redraw budget as later
        # clicks. The deadline is a ceiling, never a sleep before capture.
        deadline = max(time.perf_counter(), contact) + .080
        if self.pending is None:
            self.pending = self.allocate()
        pixels = self.pending
        changed = False
        if tap:
            # WGC can report the entire browser surface as dirty for a
            # presentation that still shows the old button. Check a small
            # patch in the actual downsampled picture as well. Coordinates
            # here are relative to the captured monitor or window.
            w, h = self.size
            col, row = x * w // self.extent[0], y * h // self.extent[1]
            patch = np.s_[max(0, row - 4):row + 5, max(0, col - 4):col + 5]
        while True:
            timeout = max(0, round(1000 * (deadline - time.perf_counter()))) if after else 0
            hr = self.read(self.handle, pixels.ctypes.data, pixels.nbytes, after, contact,
                           x, y, timeout, C.byref(waited))
            self.check(hr)
            if hr == 1:
                if self.last is None:
                    raise OSError("Windows did not supply an initial frame")
                break
            if self.last is None:
                changed = True
                break
            changed = bool(self.compare(self.last.ctypes.data, pixels.ctypes.data, pixels.nbytes))
            if changed and not tap:
                break
            if changed:
                # A browser may first remove the translucent pressed-state
                # highlight from an otherwise unchanged button. Treat small
                # shifts (< 25% of a channel) as provisional. A substantial
                # change wakes immediately. Always keep the latest picture
                # if the click only changed something elsewhere.
                delta = np.subtract(pixels[patch], self.last[patch], dtype=np.int16)
                # A software pointer can arrive a refresh ahead of the
                # app, even with WGC cursor capture disabled. Require a
                # majority of this patch, including at a screen edge.
                repaint = np.any(np.abs(delta) >= 64, axis=2)
                if np.count_nonzero(repaint) * 2 > repaint.size:
                    break
            if not after or time.perf_counter() >= deadline:
                break
        if changed:
            pixels.setflags(write=False)
            self.last, self.pending = pixels, None
        self.waited = waited.value
        return self.last


class ScaledCapture:
    """Scale on the way from the Windows desktop into a reusable top-down DIB.

    Only the 1280x736 BGRX buffer crosses into Python, even on a 4K monitor.
    Release every GDI object on its creating thread, in reverse selection order.
    """
    get_dc = api("GetDC", W.HDC, W.HWND)
    release = api("ReleaseDC", C.c_int, W.HWND, W.HDC)
    create_dc = api("CreateCompatibleDC", W.HDC, W.HDC, dll=gdi)
    delete_dc = api("DeleteDC", W.BOOL, W.HDC, dll=gdi)
    create_dib = api("CreateDIBSection", W.HANDLE, W.HDC, C.c_void_p, W.UINT,
                     C.POINTER(C.c_void_p), W.HANDLE, W.DWORD, dll=gdi)
    select = api("SelectObject", W.HANDLE, W.HDC, W.HANDLE, dll=gdi)
    delete_object = api("DeleteObject", W.BOOL, W.HANDLE, dll=gdi)
    mode = api("SetStretchBltMode", C.c_int, W.HDC, C.c_int, dll=gdi)
    origin = api("SetBrushOrgEx", W.BOOL, W.HDC, C.c_int, C.c_int, C.c_void_p, dll=gdi)
    stretch = api("StretchBlt", W.BOOL, W.HDC, *([C.c_int] * 4), W.HDC, *([C.c_int] * 4), W.DWORD, dll=gdi)
    flush = api("GdiFlush", W.BOOL, dll=gdi)

    @staticmethod
    def check(result):
        if not result:
            raise C.WinError(C.get_last_error())
        return result

    def __init__(self, size):
        w, h = self.size = size
        header = struct.pack("<IiiHHIIiiII", 40, w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
        ptr = C.c_void_p()
        with contextlib.ExitStack() as cleanup:
            self.screen = self.check(self.get_dc(None))
            cleanup.callback(self.release, None, self.screen)
            self.dest = self.check(self.create_dc(self.screen))
            cleanup.callback(self.delete_dc, self.dest)
            bitmap = self.check(self.create_dib(self.screen, header, 0, C.byref(ptr), None, 0))
            cleanup.callback(self.delete_object, bitmap)
            previous = self.check(self.select(self.dest, bitmap))
            cleanup.callback(self.select, self.dest, previous)
            self.check(self.mode(self.dest, 4))  # HALFTONE
            self.check(self.origin(self.dest, 0, 0, None))
            self.pixels = (C.c_ubyte * (4 * w * h)).from_address(ptr.value)
            self.close = cleanup.pop_all().close

    def grab(self, box, window_filter=None, *, crop_rect=False):
        self.check(self.stretch(self.dest, 0, 0, *self.size, self.screen, *box, 0x40CC0020))  # SRCCOPY | CAPTUREBLT
        if window_filter:
            if crop_rect and getattr(window_filter, "gdi_rect", None) is not None:
                window_filter.check(window_filter.gdi_rect(window_filter.handle, self.dest, *box))
            else:
                window_filter.check(window_filter.gdi(window_filter.handle, self.dest, *self.size))
        self.check(self.flush())
        return Image.frombuffer("RGB", self.size, self.pixels, "raw", "BGRX", 0, 1)


def panel_overlaps_rect(panel_hwnd, vx, vy, width, height):
    """Return True if any visible non-iconic window on the panel UI thread overlaps (vx, vy, width, height)."""
    if not panel_hwnd or width <= 0 or height <= 0:
        return False
    tid = window_thread(panel_hwnd, None)
    if not tid:
        return False
    rx1, ry1, rx2, ry2 = int(vx), int(vy), int(vx + width), int(vy + height)
    overlaps = [False]

    def _cb(hwnd, _lparam):
        if not is_window_visible(hwnd) or is_iconic(hwnd):
            return True
        rc = W.RECT()
        if window_rect(hwnd, C.byref(rc)):
            if rc.left < rx2 and rc.right > rx1 and rc.top < ry2 and rc.bottom > ry1:
                overlaps[0] = True
                return False
        return True

    cb = WNDENUMPROC(_cb)
    enum_thread_windows(tid, cb, 0)
    return overlaps[0]


class Desk(Screen):
    """Capture one monitor, or a fixed foreground client area for desktop tests."""

    def __init__(self, display=None, size="auto", *, window=None, max_tiles=None):
        from desk import fit_capture_size, parse_capture_size_spec
        physical_pixels()
        parsed_size = parse_capture_size_spec(size)
        self.window = window
        self.panel = self.window_filter = None
        self.local, self.waited = False, 0.0
        self.contact = None
        self.device = None
        self.virtual = virtual_screen()
        self.capture = None
        self.scaled = None
        self.direct = None
        self._uia_busy = threading.Lock()
        self._active_uia_busy = threading.Lock()
        self._active_uia_lock = threading.Lock()
        self._active_uia_cache = []
        self._active_uia_fg = 0
        self._active_uia_ts = 0.0
        self._active_uia_dirty = True
        self._active_uia_partial = False
        self._active_uia_gen = 0
        self._active_uia_done = None
        self._active_uia_ms = 0.0
        self._active_uia_fn = False  # False = unresolved, None = unavailable, callable = loaded
        self._crop_lock = threading.Lock()
        self._pending_crop = None
        self._wake_capture = None
        self.backend = os.getenv("LIVE_CAPTURE", "auto").lower()
        if self.backend not in ("auto", "wgc", "dxgi", "gdi"):
            raise ValueError("LIVE_CAPTURE must be auto, wgc, dxgi or gdi")
        self._requested_backend = self.backend
        self.fallback = None
        if window:
            self.box = window_box(window)
            self.name = f"window {window}"
            self._monitor_index = None
            self._monitor_device = None
            self._monitor_box = None
        else:
            screens = monitors()
            primary = next((i for i, m in enumerate(screens, 1) if m.get("is_primary")), 1)
            index = primary if display in (None, "primary") else int(display)
            if not 1 <= index <= len(screens):
                raise ValueError(f"choose a monitor from 1 to {len(screens)}")
            m = screens[index - 1]
            self.box = m["left"], m["top"], m["width"], m["height"]
            self.name = f"monitor {index}"
            self._monitor_index = index
            self._monitor_device = m.get("device")
            self._monitor_box = self.box
        self.left, self.top, self.W, self.H = self.box
        if min(self.W, self.H) <= 0:
            raise RuntimeError("no visible desktop")
        self.size = fit_capture_size(self.W, self.H, parsed_size, max_tiles=max_tiles)
        self.check()

    def check(self):
        physical_pixels()  # the panel's capture worker can differ from the constructor thread
        if self.virtual != virtual_screen():
            raise RuntimeError("display configuration changed")
        if self.window and (foreground() != self.window or window_box(self.window) != self.box):
            raise RuntimeError("test window moved or lost focus")

    def _check_monitor(self):
        self.check()
        expected = getattr(self, "_monitor_box", None)
        if not expected or self.window:
            return
        screens = monitors()
        dev = getattr(self, "_monitor_device", None)
        idx = getattr(self, "_monitor_index", None)
        if dev is not None:
            matched = any(
                m.get("device") == dev and (m["left"], m["top"], m["width"], m["height"]) == expected
                for m in screens
            )
        elif idx is not None and 1 <= idx <= len(screens):
            m = screens[idx - 1]
            matched = (m["left"], m["top"], m["width"], m["height"]) == expected
        else:
            matched = any(
                (m["left"], m["top"], m["width"], m["height"]) == expected
                for m in screens
            )
        if not matched:
            raise RuntimeError("display configuration changed")

    def grab(self):
        self.check()
        if self.capture is None:
            import mss
            self.capture = mss.MSS()
        s = self.capture.grab(dict(left=self.left, top=self.top, width=self.W, height=self.H))
        self.check()
        return Image.frombuffer("RGB", s.size, s.raw, "raw", "BGRX", 0, 1)

    def _service_pending_crop(self):
        """Run a queued filtered zoom crop on the capture thread that owns self.window_filter."""
        with self._crop_lock:
            req = self._pending_crop
            self._pending_crop = None
        if req is None:
            return
        vx, vy, width, height = req["box"]
        try:
            if self.panel and self.window_filter is None:
                self.window_filter = WindowFilter(self.panel, self.box)
            wf = self.window_filter
            if wf is None or getattr(wf, "gdi_rect", None) is None:
                raise RuntimeError("WindowFilter crop capture is unavailable")
            sc = ScaledCapture((width, height))
            try:
                req["image"] = sc.grab((vx, vy, width, height), wf, crop_rect=True).copy()
            finally:
                sc.close()
        except Exception as exc:
            req["error"] = exc
        finally:
            req["done"].set()

    def _grab_crop_mss(self, vx, vy, width, height):
        import mss
        with mss.MSS() as sct:
            s = sct.grab(dict(left=vx, top=vy, width=width, height=height))
        self.check()
        return Image.frombuffer("RGB", s.size, s.raw, "raw", "BGRX", 0, 1)

    def grab_crop(self, x1, y1, x2, y2):
        """Thread-safe native-pixel sub-rectangle grab without creating a conflicting second WindowFilter."""
        self.check()
        vx, vy = self.left + int(x1), self.top + int(y1)
        width, height = max(1, int(x2 - x1)), max(1, int(y2 - y1))
        if self.panel and panel_overlaps_rect(self.panel, vx, vy, width, height):
            # Never open a second Magnification WindowFilter from the input thread: Windows
            # rejects concurrent Magnifier instances with HRESULT 0x80070032 (ERROR_NOT_SUPPORTED).
            # Delegate to the capture thread (which owns the sole WindowFilter) and wake it.
            req = {"box": (vx, vy, width, height), "done": threading.Event(), "image": None, "error": None}
            with self._crop_lock:
                prev = self._pending_crop
                self._pending_crop = req
            if prev is not None:
                prev["error"] = RuntimeError("Superseded by a newer zoom request")
                prev["done"].set()
            wake = self._wake_capture
            if callable(wake):
                try:
                    wake()
                except Exception:
                    pass
            if req["done"].wait(timeout=0.5):
                if req["image"] is not None:
                    self.check()
                    return req["image"]
                if req["error"] is not None:
                    raise req["error"]
            with self._crop_lock:
                if self._pending_crop is req:
                    self._pending_crop = None
            raise RuntimeError("Could not capture zoomed region beneath Live UI")
        return self._grab_crop_mss(vx, vy, width, height)

    def _process_name(self, pid, cache):
        cached = cache.get(pid)
        if cached is not None:
            return cached
        name = ""
        hproc = open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if hproc:
            try:
                buf_len = W.DWORD(260)
                buf = C.create_unicode_buffer(buf_len.value)
                if query_process_name(hproc, 0, buf, C.byref(buf_len)):
                    full = buf.value
                    name = full.rsplit("\\", 1)[-1] if "\\" in full else full
            finally:
                close_handle(hproc)
        cache[pid] = name
        return name

    @staticmethod
    def _window_bounds(hwnd):
        rc = W.RECT()
        if dwm_get_attr is not None:
            # DWMWA_EXTENDED_FRAME_BOUNDS (9) excludes invisible drop-shadow margins.
            if dwm_get_attr(hwnd, 9, C.byref(rc), C.sizeof(rc)) == 0 and rc.right > rc.left and rc.bottom > rc.top:
                return rc.left, rc.top, rc.right, rc.bottom
        if window_rect(hwnd, C.byref(rc)) and rc.right > rc.left and rc.bottom > rc.top:
            return rc.left, rc.top, rc.right, rc.bottom
        return None

    @staticmethod
    def _is_cloaked(hwnd):
        if dwm_get_attr is None:
            return False
        cloaked = W.DWORD(0)
        if dwm_get_attr(hwnd, 14, C.byref(cloaked), C.sizeof(cloaked)) == 0:  # DWMWA_CLOAKED
            return bool(cloaked.value)
        return False

    def window_context(self, ignore_pid=0, *, include_offscreen=None, units=None):
        """Enumerate foreground and visible top-level windows on this monitor via Win32 APIs (<1 ms)."""
        from desk import exposed_click_point, rect_occluded
        physical_pixels()
        if include_offscreen is None:
            include_offscreen = os.getenv("LIVE_OFFSCREEN_WINDOWS", "").strip().lower() in ("1", "true", "yes")
        ux, uy = 999, 999
        if isinstance(units, (list, tuple)) and len(units) == 2:
            try:
                ux = max(1, int(units[0]))
                uy = max(1, int(units[1]))
            except (TypeError, ValueError):
                ux, uy = 999, 999
        fg = foreground()
        mon_l, mon_t, mon_r, mon_b = self.left, self.top, self.left + self.W, self.top + self.H
        denom_x = max(1, self.W - 1)
        denom_y = max(1, self.H - 1)
        panel_hwnd = self.panel
        panel_tid = window_thread(panel_hwnd, None) if panel_hwnd else 0
        skip_pid = int(ignore_pid or 0)

        def _norm_rect(l, t, r, b):
            cl = max(mon_l, min(mon_r - 1, l))
            ct = max(mon_t, min(mon_b - 1, t))
            cr = max(cl + 1, min(mon_r, r))
            cb = max(ct + 1, min(mon_b, b))
            return [
                round((cl - mon_l) * 999 / denom_x),
                round((ct - mon_t) * 999 / denom_y),
                round((cr - 1 - mon_l) * 999 / denom_x),
                round((cb - 1 - mon_t) * 999 / denom_y),
            ]

        def _clean_text(s, limit=60):
            return " ".join(str(s or "").split())[:limit]

        active_info = None
        visible = []
        occluders = []  # (l, t, r, b) of higher z-order visible windows on this monitor
        pid_cache = {}
        other = []
        other_seen = set()

        def _verified_exposed_click(hwnd_v, inter_v, occ_list):
            exposed_pt, partially_covered = (
                exposed_click_point(inter_v, occ_list) if inter_v is not None else (None, False)
            )
            verified_click = None
            if partially_covered and exposed_pt is not None and inter_v is not None:
                nx = max(0, min(999, round((exposed_pt[0] - mon_l) * 999 / denom_x)))
                ny = max(0, min(999, round((exposed_pt[1] - mon_t) * 999 / denom_y)))
                # Verify full round-trip: wire 0..999 -> negotiated model units (ux,uy) -> Actions.point()
                # physical pixel lands strictly inside the unoccluded region and hit-tests to hwnd_v.
                mx = max(0, min(ux, round(nx * ux / 999.0)))
                my = max(0, min(uy, round(ny * uy / 999.0)))
                rx = mon_l + round(min(max(mx, 0), ux) / float(ux) * denom_x)
                ry = mon_t + round(min(max(my, 0), uy) / float(uy) * denom_y)
                il_v, it_v, ir_v, ib_v = inter_v
                if (
                    il_v <= rx < ir_v and it_v <= ry < ib_v
                    and not any(ol <= rx < or_ and ot <= ry < ob for ol, ot, or_, ob in occ_list)
                ):
                    hit = window_at(W.POINT(int(rx), int(ry)))
                    hit_root = ancestor(hit, 2) if hit else 0  # GA_ROOT = 2
                    if not hit_root:
                        hit_root = hit
                    if hit_root == hwnd_v:
                        verified_click = [nx, ny]
            return partially_covered, verified_click

        def _enum_hwnds():
            out = []

            def _collect(hwnd, _lparam):
                out.append(hwnd)
                return True

            enum_windows(WNDENUMPROC(_collect), 0)
            return out

        enum_hwnds = _enum_hwnds()
        enum_set = set(enum_hwnds)

        def _find_zorder_slot(target_hwnd):
            enum_pos = {h: idx for idx, h in enumerate(enum_hwnds)}
            # Walk upward (GW_HWNDPREV=3): first enumerated window above target_hwnd places it right after.
            seen = {target_hwnd}
            cur = get_owner_window(target_hwnd, 3)
            steps = 0
            reached_top = not cur
            while cur and cur not in seen and steps < 256:
                if cur in enum_pos:
                    return enum_pos[cur] + 1
                seen.add(cur)
                cur = get_owner_window(cur, 3)
                steps += 1
                if not cur:
                    reached_top = True
            # Walk downward (GW_HWNDNEXT=2): first enumerated window below target_hwnd places it right before.
            seen = {target_hwnd}
            cur = get_owner_window(target_hwnd, 2)
            steps = 0
            while cur and cur not in seen and steps < 256:
                if cur in enum_pos:
                    slot = enum_pos[cur]
                    if slot == 0 and not (reached_top and get_top_window(0) == target_hwnd):
                        return None
                    return slot
                seen.add(cur)
                cur = get_owner_window(cur, 2)
                steps += 1
            if reached_top and get_top_window(0) == target_hwnd:
                return 0
            return None

        # Windows 11 UWP/shell-band overlays (StartMenuExperienceHost, SearchHost, taskbar preview)
        # can be foreground while omitted by EnumWindows. Place fg at its actual Win32 Z-order slot
        # when resolvable so occlusion, exposed_click, and the 12-item visible cap run in one pass;
        # if relative Z-order cannot be resolved, recover active_info only without altering visible[].
        fg_inserted = False
        if fg and fg not in enum_set and fg != panel_hwnd:
            slot = _find_zorder_slot(fg)
            if slot is not None:
                # Re-check EnumWindows order immediately before inserting fg: if Z-order shifted
                # between initial enumeration and GetWindow walks (or a topmost window sits below
                # a non-topmost insertion slot), fall back safely to active-only instead of merging
                # fg into a stale order.
                enum_after = _enum_hwnds()
                if enum_after != enum_hwnds:
                    enum_hwnds = enum_after
                    enum_set = set(enum_hwnds)
                else:
                    fg_topmost = bool(get_window_long(fg, -20) & 0x00000008)
                    if (
                        (fg_topmost or not any(
                            get_window_long(h, -20) & 0x00000008 for h in enum_hwnds[slot:]
                        ))
                        and _find_zorder_slot(fg) == slot
                    ):
                        enum_hwnds.insert(slot, fg)
                        fg_inserted = True

        active_reason = "no_foreground" if not fg else None

        def _visit(hwnd, *, active_only=False):
            nonlocal active_info, active_reason
            is_fg = bool(fg and hwnd == fg)
            if not is_window_visible(hwnd):
                if is_fg:
                    active_reason = "hidden"
                return
            if hwnd == panel_hwnd:
                if is_fg:
                    active_reason = "own_panel"
                return
            pid_val = W.DWORD(0)
            tid = window_thread(hwnd, C.byref(pid_val))
            pid = int(pid_val.value)
            if panel_tid and tid == panel_tid:
                if is_fg:
                    active_reason = "own_panel"
                return
            if skip_pid and pid == skip_pid:
                if is_fg:
                    active_reason = "ignored_pid"
                return
            if self._is_cloaked(hwnd):
                if is_fg:
                    active_reason = "cloaked"
                return
            exstyle = get_window_long(hwnd, -20)  # GWL_EXSTYLE
            is_clickthrough = (exstyle & 0x00080020) == 0x00080020  # WS_EX_LAYERED | WS_EX_TRANSPARENT
            is_tool = bool(exstyle & 0x00000080)  # WS_EX_TOOLWINDOW
            is_app = bool(exstyle & 0x00040000)   # WS_EX_APPWINDOW
            has_owner = bool(get_owner_window(hwnd, 4))  # GW_OWNER
            tlen = get_window_text_len(hwnd)
            title = ""
            if tlen > 0:
                buf = C.create_unicode_buffer(min(tlen, 256) + 1)
                get_window_text(hwnd, buf, len(buf))
                title = _clean_text(buf.value, 60)
            cls_buf = C.create_unicode_buffer(64)
            cls_len = get_class_name(hwnd, cls_buf, len(cls_buf))
            cls_name = cls_buf.value[:cls_len] if cls_len else ""
            is_input_exp = False
            is_desktop_wallpaper = (cls_name == "Progman")
            app_cached = None
            if not is_desktop_wallpaper and cls_name == "WorkerW" and not title:
                app_cached = _clean_text(self._process_name(pid, pid_cache), 40)
                if app_cached.lower() == "explorer.exe":
                    is_desktop_wallpaper = True
            if not is_desktop_wallpaper and cls_name == "Windows.UI.Core.CoreWindow":
                app_cached = (
                    app_cached
                    if app_cached is not None
                    else _clean_text(self._process_name(pid, pid_cache), 40)
                )
                if app_cached.lower() == "textinputhost.exe":
                    is_input_exp = True
            is_desktop_shell = is_desktop_wallpaper or is_input_exp
            if is_desktop_shell and not is_fg:
                return
            minimized = bool(is_iconic(hwnd))
            bounds = None if minimized else self._window_bounds(hwnd)
            inter = None
            if bounds is not None:
                l, t, r, b = bounds
                il, it, ir, ib = max(l, mon_l), max(t, mon_t), min(r, mon_r), min(b, mon_b)
                if ir > il and ib > it:
                    inter = (il, it, ir, ib)

            def _record_occluder():
                if not active_only and inter is not None and not is_clickthrough and not is_desktop_shell:
                    occluders.append(inter)

            # Separate occlusion tracking from model-list filtering: untitled windows
            # (e.g. Shell_TrayWnd taskbar), owned dialogs, tool windows, and small popups
            # still intercept clicks and must occlude windows behind them.
            if not is_fg and (is_tool or (has_owner and not is_app)):
                _record_occluder()
                return
            if not title and not is_fg:
                _record_occluder()
                return
            on_screen = False
            rect_norm = None
            if bounds is not None:
                l, t, r, b = bounds
                if (r - l) < 40 or (b - t) < 24:
                    if not is_fg:
                        _record_occluder()
                        return
                if inter is not None:
                    if not active_only and rect_occluded(inter, occluders) and not is_fg:
                        # Completely hidden behind higher Z-order windows on this monitor:
                        # omit from both visible and offscreen lists.
                        _record_occluder()
                        return
                    on_screen = True
                    rect_norm = _norm_rect(*inter)
            if not on_screen and not include_offscreen:
                if is_fg:
                    active_info = {"on_screen": False}
                    active_reason = "minimized" if minimized else "offscreen"
                return
            app = app_cached if app_cached is not None else _clean_text(self._process_name(pid, pid_cache), 40)
            active_app = (f"Desktop ({app})" if app else "Desktop") if is_desktop_wallpaper else app
            if is_fg and (active_app or title):
                active_info = {"app": active_app, "title": title, "on_screen": on_screen, "wid": int(hwnd)}
                if rect_norm is not None:
                    active_info["rect"] = rect_norm
                active_reason = None if on_screen else ("minimized" if minimized else "offscreen")
            if on_screen and rect_norm is not None:
                if not active_only:
                    partially_covered, verified_click = _verified_exposed_click(hwnd, inter, occluders)
                    _record_occluder()
                    if not is_desktop_shell and (app or title) and len(visible) < 12:
                        vis_entry = {
                            "app": app,
                            "title": title,
                            "rect": rect_norm,
                            "active": is_fg,
                        }
                        if partially_covered:
                            vis_entry["partially_covered"] = True
                            if verified_click is not None:
                                vis_entry["click"] = verified_click
                        visible.append(vis_entry)
            elif include_offscreen and not is_desktop_shell and (app or title):
                state = "minimized" if minimized else "other_monitor"
                key = (app.lower(), title, state)
                if key not in other_seen and len(other) < 12:
                    other_seen.add(key)
                    other.append({"app": app, "title": title, "state": state})

        for hwnd in enum_hwnds:
            _visit(hwnd, active_only=False)

        if active_info is None and fg and not fg_inserted and fg not in enum_set:
            _visit(fg, active_only=True)

        result = {"active": active_info, "visible": visible}
        if active_reason:
            result["active_reason"] = active_reason
        if include_offscreen and other:
            result["other"] = other
        return result

    def cursor_busy(self):
        """Return 'appstarting', 'wait', or 'none' for a visible global cursor, or None if unreadable."""
        try:
            ci = CursorInfo()
            ci.cbSize = C.sizeof(CursorInfo)
            if not get_cursor_info(C.byref(ci)):
                return None
            # Require CURSOR_SHOWING (0x1) and not CURSOR_SUPPRESSED (0x2); hidden/suppressed/NULL is unreadable.
            if not (ci.flags & 0x00000001) or (ci.flags & 0x00000002) or not ci.hCursor:
                return None
            h_app = load_cursor(None, C.c_void_p(32650))  # IDC_APPSTARTING (shared; do not destroy)
            if h_app and ci.hCursor == h_app:
                return "appstarting"
            h_wait = load_cursor(None, C.c_void_p(32514))  # IDC_WAIT (shared; do not destroy)
            if h_wait and ci.hCursor == h_wait:
                return "wait"
            if not h_app or not h_wait:
                return None
            return "none"
        except Exception:
            return None

    def uia_elements(self, x1, y1, x2, y2, ignore_pid=0, timeout_s=0.18):
        """Query compact Windows UI Automation controls off the input worker with a hard timeout."""
        try:
            fn = api("uia_in_rect", C.c_int, W.LONG, W.LONG, W.LONG, W.LONG, W.DWORD, C.c_char_p, C.c_int, dll=native())
        except (AttributeError, OSError):
            return []
        # Never pile up threads if a previous UIA query is still wedged on an unresponsive app.
        if not self._uia_busy.acquire(blocking=False):
            return []
        result = []
        done = threading.Event()
        vx1, vy1 = int(self.left + x1), int(self.top + y1)
        vx2, vy2 = int(self.left + x2), int(self.top + y2)
        left, top = self.left, self.top
        pid = int(ignore_pid or 0)

        def worker():
            try:
                physical_pixels()
                buf = C.create_string_buffer(16384)
                n = fn(vx1, vy1, vx2, vy2, pid, buf, len(buf))
                if n <= 0:
                    return
                text = buf.raw[:n].decode("utf-8", errors="replace")
                for line in text.splitlines():
                    parts = line.split("\t", 5)
                    if len(parts) != 6:
                        continue
                    try:
                        el_l, el_t, el_r, el_b = (int(parts[i]) for i in range(4))
                    except ValueError:
                        continue
                    result.append({
                        "x1": el_l - left,
                        "y1": el_t - top,
                        "x2": el_r - left,
                        "y2": el_b - top,
                        "kind": parts[4],
                        "name": parts[5],
                    })
            except Exception:
                pass
            finally:
                done.set()
                self._uia_busy.release()

        try:
            threading.Thread(target=worker, name="uia-zoom", daemon=True).start()
        except Exception:
            self._uia_busy.release()
            return []
        if not done.wait(timeout=max(0.05, float(timeout_s))):
            return []
        return result

    def foreground_hwnd(self):
        return int(foreground() or 0)

    def _resolve_active_uia_fn(self):
        if self._active_uia_fn is False:
            try:
                self._active_uia_fn = api(
                    "uia_active_elements",
                    C.c_int,
                    W.HWND, W.LONG, W.LONG, W.LONG, W.LONG, W.DWORD, C.c_int, C.c_int, C.c_char_p, C.c_int,
                    dll=native(),
                )
            except (AttributeError, OSError):
                self._active_uia_fn = None
        return self._active_uia_fn

    def _spawn_active_uia_worker(self, fn, fg, ignore_pid, req_gen, ux=999, uy=999):
        """Start one off-thread UIA query while holding self._active_uia_busy; returns Event or None."""
        mon_l, mon_t = int(self.left), int(self.top)
        mon_r, mon_b = int(self.left + self.W), int(self.top + self.H)
        denom_x = max(1, self.W - 1)
        denom_y = max(1, self.H - 1)
        pid = int(ignore_pid or 0)
        ux = max(1, int(ux))
        uy = max(1, int(uy))
        done_ev = threading.Event()
        with self._active_uia_lock:
            self._active_uia_done = done_ev

        def worker():
            t0 = time.monotonic()
            els = []
            valid = False
            partial = False
            try:
                physical_pixels()
                buf = C.create_string_buffer(24576)
                n = fn(fg, mon_l, mon_t, mon_r, mon_b, pid, ux, uy, buf, len(buf))
                # Return encoding: >=0 complete bytes; -1 full error (retry); <-1 partial result ((-n)-1 bytes + retry).
                byte_len = 0
                if n >= 0:
                    byte_len = n
                elif n < -1:
                    byte_len = (-n) - 1
                    partial = True
                if (n >= 0 or partial) and self.foreground_hwnd() == fg:
                    valid = True
                    if byte_len > 0:
                        text = buf.raw[:byte_len].decode("utf-8", errors="replace")
                        for line in text.splitlines():
                            parts = line.split("\t", 6)
                            if len(parts) == 7:
                                kind_raw, area_raw, name_raw = parts[4], parts[5], parts[6]
                            elif len(parts) == 6:
                                kind_raw, area_raw, name_raw = parts[4], None, parts[5]
                            else:
                                continue
                            try:
                                el_l, el_t, el_r, el_b = (int(parts[i]) for i in range(4))
                            except ValueError:
                                continue
                            cx = ((el_l + el_r) / 2.0) - mon_l
                            cy = ((el_t + el_b) / 2.0) - mon_t
                            if not (0.0 <= cx < self.W and 0.0 <= cy < self.H):
                                continue
                            name = " ".join(name_raw.split())[:60]
                            if not name:
                                continue
                            rl = max(0, min(999, round((max(mon_l, el_l) - mon_l) * 999 / denom_x)))
                            rt = max(0, min(999, round((max(mon_t, el_t) - mon_t) * 999 / denom_y)))
                            rr = max(rl, min(999, round((min(mon_r, el_r) - mon_l) * 999 / denom_x)))
                            rb = max(rt, min(999, round((min(mon_b, el_b) - mon_t) * 999 / denom_y)))
                            el_item = {
                                "name": name,
                                "kind": kind_raw[:20] or "control",
                                "x": max(0, min(999, round(cx * 999 / denom_x))),
                                "y": max(0, min(999, round(cy * 999 / denom_y))),
                                "rect": [rl, rt, rr, rb],
                            }
                            if area_raw in ("window", "taskbar", "tray"):
                                el_item["area"] = area_raw
                            els.append(el_item)
                            if len(els) >= 40:
                                break
            except Exception:
                pass
            finally:
                q_ms = round(max(0.0, (time.monotonic() - t0) * 1000.0), 1)
                with self._active_uia_lock:
                    if self._active_uia_fg == fg:
                        self._active_uia_ts = time.monotonic()
                        if valid and self._active_uia_gen == req_gen:
                            self._active_uia_cache = els
                            self._active_uia_ms = q_ms
                            self._active_uia_dirty = False
                            self._active_uia_partial = partial
                self._active_uia_busy.release()
                with self._active_uia_lock:
                    if getattr(self, "_active_uia_done", None) is done_ev:
                        self._active_uia_done = None
                done_ev.set()

        try:
            threading.Thread(target=worker, name="uia-active", daemon=True).start()
            return done_ev
        except Exception:
            self._active_uia_busy.release()
            with self._active_uia_lock:
                if getattr(self, "_active_uia_done", None) is done_ev:
                    self._active_uia_done = None
            done_ev.set()
            return None

    def uia_active_elements(self, ignore_pid=0, *, changed=False, expected_fg=None, sync_wait_s=0.0, units=None):
        """Return normalized (0..999) interactive UIA control centers for active window + monitor taskbar.

        Background ticks use sync_wait_s=0.0 (strictly non-blocking; returns [] on any changed or
        worker-spawning frame). Settled turn frames (initial frame / post-action settle) may pass a
        bounded sync_wait_s (capped at 150 ms) to await off-thread completion; callers verify frame
        pixel invariance across the query before attaching the returned coordinates.
        """
        fn = self._resolve_active_uia_fn()
        if fn is None:
            return []

        fg_now = self.foreground_hwnd()
        if expected_fg is not None and fg_now != expected_fg:
            # Foreground changed between frame capture and UIA lookup; do not attach mismatched controls.
            with self._active_uia_lock:
                self._active_uia_dirty = True
                self._active_uia_gen += 1
            return []

        fg = fg_now
        now_s = time.monotonic()
        wait_budget = max(0.0, min(0.15, float(sync_wait_s or 0.0)))
        ux, uy = 999, 999
        if isinstance(units, (list, tuple)) and len(units) == 2:
            try:
                ux = max(1, int(units[0]))
                uy = max(1, int(units[1]))
            except (TypeError, ValueError):
                ux, uy = 999, 999
        with self._active_uia_lock:
            fg_changed = fg != self._active_uia_fg
            if fg_changed:
                # Commit the new foreground identity immediately so subsequent static ticks
                # while this window's worker is running do not bump generation and discard it.
                self._active_uia_fg = fg
                self._active_uia_cache = []
                self._active_uia_ts = 0.0
                self._active_uia_dirty = True
                self._active_uia_partial = False
                self._active_uia_gen += 1
            elif changed:
                self._active_uia_dirty = True
                self._active_uia_partial = False
                self._active_uia_gen += 1
            dirty = self._active_uia_dirty
            partial = bool(getattr(self, "_active_uia_partial", False))
            prev_partial_cache = list(self._active_uia_cache) if (not dirty and partial) else None
            elapsed = now_s - self._active_uia_ts
            can_start = (
                (dirty and (wait_budget > 0.0 or self._active_uia_ts == 0.0 or elapsed >= 0.30))
                or (partial and elapsed >= 0.30)
            )
            req_gen = self._active_uia_gen

        started_worker = False
        wait_ev = None
        if can_start and self._active_uia_busy.acquire(blocking=False):
            wait_ev = self._spawn_active_uia_worker(fn, fg, ignore_pid, req_gen, ux, uy)
            started_worker = wait_ev is not None
        elif wait_budget > 0.0 and dirty:
            with self._active_uia_lock:
                wait_ev = getattr(self, "_active_uia_done", None)

        if wait_budget > 0.0 and wait_ev is not None:
            deadline_w = time.monotonic() + wait_budget
            wait_ev.wait(timeout=wait_budget)
            if not started_worker:
                rem = deadline_w - time.monotonic()
                if rem > 0.015 and self.foreground_hwnd() == fg:
                    with self._active_uia_lock:
                        still_dirty = (
                            self._active_uia_fg == fg
                            and self._active_uia_dirty
                            and self._active_uia_gen == req_gen
                        )
                    if still_dirty and self._active_uia_busy.acquire(blocking=False):
                        wait_ev2 = self._spawn_active_uia_worker(fn, fg, ignore_pid, req_gen, ux, uy)
                        if wait_ev2 is not None:
                            started_worker = True
                            wait_ev2.wait(timeout=max(0.005, deadline_w - time.monotonic()))

        # For non-sync background frames, never attach newly queried controls to the triggering frame:
        # return [] on changed/dirty triggers, or the previously verified partial snapshot during a
        # static-screen partial retry (upgrading to the new result on the next static frame).
        if wait_budget <= 0.0 and (started_worker or changed or fg_changed):
            if started_worker and not changed and not fg_changed and prev_partial_cache is not None and self.foreground_hwnd() == fg:
                return prev_partial_cache
            return []
        if self.foreground_hwnd() != fg:
            return []
        with self._active_uia_lock:
            if self._active_uia_fg != fg or self._active_uia_dirty or self._active_uia_gen != req_gen:
                return []
            return list(self._active_uia_cache)

    def look_after_action(self, after=None):
        return self.look(after_action=True, after=after)

    def look(self, after_action=False, after=None):
        self.check()
        self._service_pending_crop()
        self.waited = 0.0
        if self.backend == "wgc" or (self.backend == "auto" and self.local):
            try:
                if self.direct is None:
                    self.direct = GraphicsCapture(self.box, self.size, self.panel, self.local, self.device)
                taken = time.perf_counter()
                tap, self.contact = self.contact, None
                pixels = self.direct.grab((after or taken) if after_action else 0.0,
                                          tap if after_action else None)
                self.waited = self.direct.waited
                self.backend = "wgc"
                self.check()
                return pixels, taken
            except OSError as error:
                if self.backend == "wgc" or isinstance(error, PermissionError):
                    raise
                self.pause()
                self.fallback = str(error)
        if self.panel and self.window_filter is None:
            self.window_filter = WindowFilter(self.panel, self.box)
        if self.backend != "gdi":
            was_dxgi = self.backend == "dxgi"
            requested = getattr(self, "_requested_backend", "auto")
            try:
                if self.direct is None:
                    self.direct = DirectCapture(self.box, self.size, self.window_filter)
                taken = time.perf_counter()
                pixels = self.direct.grab(after_action)
                self.backend = "dxgi"
                self.check()
                return pixels, taken
            except OSError as error:
                if isinstance(error, PermissionError):
                    raise
                # Verify display geometry/monitor topology before attempting any recovery
                # so topology changes (e.g. 2x1080p -> 1x3840x1080) still stop cleanly.
                self._check_monitor()
                if self.direct is not None:
                    self.direct.close()
                    self.direct = None
                if was_dxgi:
                    # Standard DXGI recovery: transient desktop/DWM/filter errors
                    # (e.g. DXGI_ERROR_ACCESS_LOST, E_FAIL, Magnifier E_FILTER_*)
                    # retry once with a freshly opened capture (and filter if active).
                    if self.panel and self.window_filter is not None:
                        self.window_filter.close()
                        self.window_filter = None
                    try:
                        if self.panel:
                            self.window_filter = WindowFilter(self.panel, self.box)
                        self.direct = DirectCapture(self.box, self.size, self.window_filter)
                        taken = time.perf_counter()
                        pixels = self.direct.grab(after_action)
                        self._check_monitor()
                        return pixels, taken
                    except OSError as retry_error:
                        if self.direct is not None:
                            self.direct.close()
                            self.direct = None
                        if (
                            isinstance(retry_error, PermissionError)
                            or requested == "dxgi"
                            or (self.panel and self.window_filter is None)
                        ):
                            raise
                        self._check_monitor()
                        error = retry_error
                elif requested == "dxgi":
                    raise
                self.fallback = str(error)
                self.backend = "gdi"
        if self.size == (self.W, self.H) and not self.panel:
            res = super().look()
            self._check_monitor()
            return res
        if self.scaled is None:
            self.scaled = ScaledCapture(self.size)
        taken = time.perf_counter()
        pixels = np.asarray(self.scaled.grab(self.box, self.window_filter))
        self._check_monitor()
        return pixels, taken

    def invalidate_ui_cache(self):
        with self._active_uia_lock:
            self._active_uia_cache = []
            self._active_uia_dirty = True
            self._active_uia_partial = False
            self._active_uia_gen += 1
            self._active_uia_ts = 0.0

    def pause(self):
        self.invalidate_ui_cache()
        if self.direct is not None:
            self.direct.close()
            self.direct = None

    def prepare_next(self):
        if self.backend == "wgc":
            self.direct.prepare_next()

    def close(self):
        with self._crop_lock:
            req = self._pending_crop
            self._pending_crop = None
        if req is not None:
            req["done"].set()
        self.pause()
        if self.scaled is not None:
            self.scaled.close()
            self.scaled = None
        if self.window_filter is not None:
            self.window_filter.close()
            self.window_filter = None
        if self.capture is not None:
            self.capture.close()
            self.capture = None

    def pointer(self):
        p = W.POINT()
        if not cursor_pos(C.byref(p)):
            raise C.WinError(C.get_last_error())
        x, y = p.x - self.left, p.y - self.top
        return (x, y) if 0 <= x < self.W and 0 <= y < self.H else None

    def check_pointer(self):
        p = self.pointer()
        if p is None:
            raise RuntimeError("pointer is outside the selected screen")
        if self.window:
            self.target(self.left + p[0], self.top + p[1])
        return p

    def target(self, x, y):
        hit = window_at(W.POINT(x, y))
        root = ancestor(hit, 2) if hit else None  # GA_ROOT
        if self.window and root != self.window:
            raise RuntimeError("another window covers the test target")
        return root


VK = {
    "backspace": 8, "tab": 9, "return": 13, "enter": 13, "kp_enter": 0x10D,
    "esc": 27, "escape": 27, "space": 32, "pageup": 33, "page_up": 33,
    "pagedown": 34, "page_down": 34, "end": 35, "home": 36, "left": 37,
    "up": 38, "right": 39, "down": 40, "insert": 45, "delete": 46, "forwarddelete": 46,
    **{f"f{i}": 111 + i for i in range(1, 20)},
}
MOD = {"shift": 16, "ctrl": 17, "alt": 18, "super": 91}
BUTTON = {1: (2, 4), 2: (32, 64), 3: (8, 16)}  # left, middle, right down/up flags


def send(*events):
    batch = (Input * len(events))(*events)
    C.set_last_error(0)
    if send_input(len(batch), batch, C.sizeof(Input)) != len(batch):
        raise RuntimeError(f"SendInput failed (Windows error {C.get_last_error()}). "
                           "Check the desktop is unlocked and the target app is not elevated.")


def absolute(pixel, origin, extent):
    # Aim at the center of the pixel, including on monitors left of the primary.
    return min(65535, max(0, ((pixel - origin) * 65536 + 32768) // extent))


class Hands(Actions):
    def __init__(self, desk, cmd="ctrl", typing_ms=1.0, *, draw=None):
        self.down = []  # actual presses, including transient chords and drag buttons
        self.draw = draw
        self.pen = None
        self.tap_enabled = os.getenv("LIVE_CLICK", "auto") != "mouse"
        self.taps = 0
        super().__init__(desk, cmd, typing_ms)

    def close(self):
        super().close()
        if self.pen:
            self.close_pen(self.pen)
            self.pen = None

    def _guard(self):
        if self.active.is_set():
            raise Cancelled
        self.desk.check()

    def _gap(self, ms):
        # Event.wait rounds a 1 ms keystroke interval to a Windows clock tick
        # (~16 ms). Python 3.11+ sleep uses a high-resolution waitable timer.
        if 0 < ms <= 10:
            if not self.active.is_set():
                time.sleep(ms / 1000)
            if self.active.is_set():
                raise Cancelled
        else:
            super()._gap(ms)

    def _modifier(self, key):
        if key.lower() in ("win", "super", "super_l", "meta"):
            return "super"
        m = super()._modifier(key)
        return self.cmd if m == "cmd" else m

    def _mod_code(self, m):
        if m not in MOD:
            raise ValueError(f"unsupported modifier {m}")
        return MOD[m]

    def _key_sym(self, name):
        return name

    def _code(self, name):
        if name.lower() in VK:
            return VK[name.lower()], False
        ch = character(name)
        if ch and ord(ch) < 65536:
            value = scan(ch, layout(window_thread(foreground(), None)))
            if value != -1 and value >> 8 in (0, 1):
                return value & 255, bool(value & 256)
        raise ValueError(f"cannot press {name!r} in the active keyboard layout. Use type! for text")

    def _press_input(self, identity, event, down):
        if down:
            self._guard()
        send(event)
        if down and identity not in self.down:
            self.down.append(identity)
        elif not down and identity in self.down:
            self.down.remove(identity)

    def _key(self, code, down):
        # Dedicated navigation keys, Win and keypad Enter are extended keys.
        extended = 33 <= code <= 40 or code in (45, 46, 91, 0x10D)
        flags = int(extended) | (0 if down else 2)
        tag = MODEL_ESCAPE if code == 27 else 0
        self._press_input(("key", code), Input(kind=1, key=Keyboard(code & 255, 0, flags, 0, tag)), down)

    def _move(self, p):
        self._guard()
        self.at = round(p[0]), round(p[1])
        x, y, w, h = self.desk.virtual
        dx = absolute(self.desk.left + self.at[0], x, w)
        dy = absolute(self.desk.top + self.at[1], y, h)
        send(Input(mouse=Mouse(dx, dy, 0, 0xC001)))  # ABSOLUTE | VIRTUALDESK | MOVE

    def _click(self, p, b, n):
        if n != 1 or not getattr(self.desk, "local", False):
            return super()._click(p, b, n)
        if p and b == 1 and not self.down and self.tap_enabled and self._tap_at(p):
            return
        # SendInput serializes the events. Keep the pointer/focus and
        # click-through checks between move and press, without timer gaps.
        if p:
            self._move(p)
        self._button(b, True)
        self._button(b, False)

    def _glide(self, p):
        # The model may send down and up on separate turns at the same
        # coordinates. Avoid ten identical moves, but honor a real drag
        # or a cursor that has moved since the previous action.
        if getattr(self.desk, "local", False) and self.at == (round(p[0]), round(p[1])):
            self._guard()
            if self.desk.pointer() == self.at:
                return
        super()._glide(p)

    def prepare_input(self):
        # Register the device during inference. No input is sent here.
        if self.pen is not None or not self.tap_enabled:
            return
        dll = native()
        self.tap = api("pen_tap", C.c_long, W.HANDLE, W.LONG, W.LONG, dll=dll)
        self.close_pen = api("pen_close", None, W.HANDLE, dll=dll)
        self.pen = api("pen_open", W.HANDLE, dll=dll)()
        if not self.pen:
            self.tap_enabled = False

    def _tap_target(self, x, y):
        return self.desk.target(x, y)

    def _tap_at(self, p):
        self._guard()
        self.prepare_input()
        if not self.pen:
            return False
        x, y = round(p[0]), round(p[1])
        px, py = self.desk.left + x, self.desk.top + y
        # Background windows, menus and held modifiers keep
        # mouse semantics. Never send directly to a background HWND.
        target = self._tap_target(px, py)
        if not target or target != foreground() or any(
                key_state(k) & 0x8000 for k in (1, 2, 4, 16, 17, 18, 91, 92)):
            return False
        self._guard()
        hr = self.tap(self.pen, px, py)
        if hr != 0:
            self.close_pen(self.pen)
            self.pen = None
            self.tap_enabled = False
            if hr < 0:
                raise OSError(f"Windows could not deliver the tap (HRESULT 0x{hr & 0xffffffff:08x})")
            return False
        self.at = x, y
        # Windows promoted the first pen contact to mouse input in about
        # 20-30 ms here, then 2-4 ms. Coalesce early presentations while
        # input is in flight, without holding up the input worker.
        self.desk.contact = (time.perf_counter() + (.004 if self.taps else .032), x, y)
        self.taps += 1
        return True

    def _button(self, button, down):
        point = None
        if down:
            self._guard()
            point = self.desk.check_pointer()
        if button in (4, 5):
            if down:
                send(Input(mouse=Mouse(0, 0, 120 if button == 4 else -120, 0x0800)))
            return
        flag = BUTTON[button][0 if down else 1]
        self._press_input(("button", button), Input(mouse=Mouse(0, 0, 0, flag)), down)
        if getattr(self.desk, "local", False):
            # The fallback mouse path can race unrelated presentations too.
            # Remember the hit before DesktopHands restores the user's cursor.
            if not down and self.mouse_held:
                point = self.at
            if point is not None:
                self.desk.contact = (time.perf_counter(), *point)

    def type(self, text):
        for ch in text:
            self._guard()
            if ch in "\r\n\t":
                self._tap("tab" if ch == "\t" else "enter")
            else:
                # VK_PACKET sends UTF-16 independently of the keyboard layout
                # without touching the clipboard. Send surrogate pairs together.
                events = [Input(kind=1, key=Keyboard(0, unit, flags))
                          for unit in memoryview(ch.encode("utf-16-le")).cast("H")
                          for flags in (4, 6)]  # UNICODE, UNICODE | KEYUP
                send(*events)
            if self.typing:
                self._gap(self.typing * 1e3)

    def _let_go(self):
        failure = None
        for kind, value in reversed(self.down.copy()):
            try:
                (self._key if kind == "key" else self._button)(value, False)
            except RuntimeError as error:
                failure = error
        self.held_keys.clear()
        self.held_mods.clear()
        self.mouse_held = False
        if failure:
            raise failure

    def perform(self, step):
        physical_pixels()  # in the worker, with error reporting and cleanup
        if self.draw and step[0] == "event" and step[1] in ("point", "mark", "arrow", "note", "clear"):
            self.draw(step, self.units)
        else:
            super().perform(step)
