"""Live desktop capture and RIL execution. The X11 adapter uses mss and XTest."""
import math
import os
import queue
import threading
import time

import numpy as np
from PIL import Image

from ril import MODIFIERS, character

# Aspect-ratio-preserving capture quality tiers (pixel budget + long-edge cap).
# Every monitor aspect ratio (16:9, 16:10, 21:9, 32:9, portrait, 4:3, odd sizes)
# is mapped to a 32-aligned capture resolution with minimal aspect distortion.
CAPTURE_TIERS = {
    "auto": (1536 * 864, 2304),
    "fast": (1280 * 736, 1920),
    "balanced": (1536 * 864, 2304),
    "high": (1920 * 1088, 2560),
    "ultra": (2560 * 1440, 3840),
}


def parse_capture_size_spec(spec):
    """Parse a capture size spec: tier name ('auto', 'fast', 'balanced', 'high', 'ultra') or (W, H) / 'WxH'."""
    if spec is None:
        return "auto"
    if isinstance(spec, (tuple, list)):
        if len(spec) != 2:
            raise ValueError("the picture's sides must be positive multiples of 32")
        w, h = int(spec[0]), int(spec[1])
        if w <= 0 or h <= 0 or w % 32 or h % 32:
            raise ValueError("the picture's sides must be positive multiples of 32")
        return (w, h)
    s = str(spec).strip().lower()
    if not s:
        return "auto"
    if s in CAPTURE_TIERS:
        return s
    if "x" in s:
        parts = s.split("x", 1)
        try:
            w, h = int(parts[0]), int(parts[1])
        except ValueError as exc:
            raise ValueError(f"invalid capture size: {spec!r}") from exc
        if w <= 0 or h <= 0 or w % 32 or h % 32:
            raise ValueError("the picture's sides must be positive multiples of 32")
        return (w, h)
    raise ValueError(f"invalid capture size: {spec!r}")


def fit_capture_size(native_w, native_h, spec="auto", *, max_tiles=None):
    """Compute a 32-aligned (W, H) capture resolution preserving the native aspect ratio.

    When max_tiles is given (e.g. 2048 for local NInfer --vision-max-merged), auto/tier
    selection guarantees (W // 32) * (H // 32) <= max_tiles.
    """
    parsed = parse_capture_size_spec(spec)
    if isinstance(parsed, tuple):
        if max_tiles is not None and max_tiles > 0 and (parsed[0] // 32) * (parsed[1] // 32) > max_tiles:
            raise ValueError(
                f"capture size {parsed[0]}x{parsed[1]} exceeds max_tiles limit ({max_tiles})"
            )
        return parsed
    nw, nh = int(native_w or 0), int(native_h or 0)
    if nw <= 0 or nh <= 0:
        return (1280, 736)
    target_px, max_edge = CAPTURE_TIERS[parsed]
    if max_tiles is not None and max_tiles > 0:
        target_px = min(target_px, int(max_tiles) * 1024)
    scale = min(1.0, math.sqrt(target_px / float(nw * nh)), max_edge / float(max(nw, nh)))
    ideal_w = max(32.0, nw * scale)
    ideal_h = max(32.0, nh * scale)
    max_w = min(max_edge, max(32, ((nw + 31) // 32) * 32))
    max_h = min(max_edge, max(32, ((nh + 31) // 32) * 32))

    def _cands(val, limit):
        lo = max(32, min(limit, (int(val) // 32) * 32))
        hi = max(32, min(limit, ((int(math.ceil(val)) + 31) // 32) * 32))
        out = set()
        neighbors = (lo - 64, lo - 32, lo, hi, hi + 32) if max_tiles is not None else (lo - 32, lo, hi, hi + 32)
        for v in neighbors:
            if 32 <= v <= limit and v % 32 == 0:
                out.add(v)
        return sorted(out) or [max(32, min(limit, 32))]

    native_ratio = nw / float(nh)
    ideal_area = ideal_w * ideal_h
    best = None
    best_score = None
    for w in _cands(ideal_w, max_w):
        for h in _cands(ideal_h, max_h):
            if max_tiles is not None and (w // 32) * (h // 32) > max_tiles:
                continue
            aspect_err = abs((w / float(h)) / native_ratio - 1.0)
            area_err = abs((w * h) / ideal_area - 1.0)
            score = aspect_err + 0.08 * area_err
            if best_score is None or score < best_score:
                best_score = score
                best = (w, h)
    if best is None and max_tiles is not None and max_tiles > 0:
        # Guaranteed fallback within tile budget even for degenerate aspect ratios.
        w = max(32, min(max_w, (int(ideal_w) // 32) * 32))
        h = max(32, min(max_h, (int(ideal_h) // 32) * 32))
        while (w // 32) * (h // 32) > max_tiles and (w > 32 or h > 32):
            if w >= h and w > 32:
                w -= 32
            elif h > 32:
                h -= 32
            else:
                break
        best = (w, h)
    return best or (1280, 736)


def _rect_occluded_exact(rect, occluders):
    """Exact coordinate-compressed union coverage check when piece count exceeds fast-path limit."""
    l0, t0, r0, b0 = rect
    clipped = []
    xs = {l0, r0}
    ys = {t0, b0}
    for ol, ot, or_, ob in occluders:
        cl, ct, cr, cb = max(l0, ol), max(t0, ot), min(r0, or_), min(b0, ob)
        if cr > cl and cb > ct:
            if cl == l0 and ct == t0 and cr == r0 and cb == b0:
                return True
            clipped.append((cl, ct, cr, cb))
            xs.add(cl)
            xs.add(cr)
            ys.add(ct)
            ys.add(cb)
    if not clipped:
        return False
    sx = sorted(xs)
    sy = sorted(ys)
    for i in range(len(sx) - 1):
        x1, x2 = sx[i], sx[i + 1]
        for j in range(len(sy) - 1):
            y1, y2 = sy[j], sy[j + 1]
            if not any(ol <= x1 and or_ >= x2 and ot <= y1 and ob >= y2 for ol, ot, or_, ob in clipped):
                return False
    return True


def _exposed_click_point_exact(rect, occluders):
    """Exact coordinate-compressed fallback for >256 unoccluded fragments.

    Merges adjacent unoccluded grid cells (via per-row vertical span histograms) so
    contiguous >=16x16 regions split across coordinate grid lines are found accurately.
    """
    l0, t0, r0, b0 = rect
    clipped = []
    xs = {l0, r0}
    ys = {t0, b0}
    for ol, ot, or_, ob in occluders:
        cl, ct, cr, cb = max(l0, ol), max(t0, ot), min(r0, or_), min(b0, ob)
        if cr > cl and cb > ct:
            clipped.append((cl, ct, cr, cb))
            xs.add(cl)
            xs.add(cr)
            ys.add(ct)
            ys.add(cb)
    if not clipped:
        return ((l0 + r0) // 2, (t0 + b0) // 2), False
    sx = sorted(xs)
    sy = sorted(ys)
    nx = len(sx) - 1
    ny = len(sy) - 1
    # height_start[i] = top y-coordinate of the contiguous unoccluded vertical run ending at row j+1, or None
    height_start = [None] * nx
    best_large = None  # (area, -y, -x, cx, cy)
    for j in range(ny):
        y1, y2 = sy[j], sy[j + 1]
        for i in range(nx):
            x1, x2 = sx[i], sx[i + 1]
            covered = any(ol <= x1 and or_ >= x2 and ot <= y1 and ob >= y2 for ol, ot, or_, ob in clipped)
            if covered:
                height_start[i] = None
            elif height_start[i] is None:
                height_start[i] = y1
        # Maximal rectangle over column runs ending at y2 (stack holds (start_col, run_top_y))
        stack = []
        for i in range(nx + 1):
            cur_top = height_start[i] if i < nx else None
            start_col = i
            while stack and (cur_top is None or stack[-1][1] < cur_top):
                sc, top_y = stack.pop()
                rx1, rx2 = sx[sc], sx[i]
                w, h = rx2 - rx1, y2 - top_y
                if w >= 16 and h >= 16:
                    cand = (w * h, -top_y, -rx1, (rx1 + rx2) // 2, (top_y + y2) // 2)
                    if best_large is None or cand > best_large:
                        best_large = cand
                start_col = sc
            if cur_top is not None and (not stack or stack[-1][1] > cur_top):
                stack.append((start_col, cur_top))
    if best_large is None:
        return None, True
    return (best_large[3], best_large[4]), True


def exposed_click_point(rect, occluders):
    """Return ((cx, cy), partially_covered) strictly inside rect and outside all occluders.

    Returns (None, True) if rect is completely occluded or has no clickable (>=16x16 px) fragment.
    Selects the largest-area unoccluded fragment >=16x16 px so partially covered windows never
    direct clicks into a front occluding window or a narrow border sliver.
    """
    l0, t0, r0, b0 = rect
    if r0 <= l0 or b0 <= t0:
        return None, True
    overlapping = []
    for ol, ot, or_, ob in occluders:
        if or_ <= ol or ob <= ot:
            continue
        if or_ <= l0 or ol >= r0 or ob <= t0 or ot >= b0:
            continue
        if ol <= l0 and ot <= t0 and or_ >= r0 and ob >= b0:
            return None, True
        overlapping.append((ol, ot, or_, ob))
    if not overlapping:
        return ((l0 + r0) // 2, (t0 + b0) // 2), False
    pieces = [(l0, t0, r0, b0)]
    for ol, ot, or_, ob in overlapping:
        nxt = []
        for l, t, r, b in pieces:
            if or_ <= l or ol >= r or ob <= t or ot >= b:
                nxt.append((l, t, r, b))
                continue
            if ot > t:
                nxt.append((l, t, r, ot))
            if ob < b:
                nxt.append((l, ob, r, b))
            mid_t, mid_b = max(t, ot), min(b, ob)
            if ol > l:
                nxt.append((l, mid_t, ol, mid_b))
            if or_ < r:
                nxt.append((or_, mid_t, r, mid_b))
        pieces = nxt
        if not pieces:
            return None, True
        if len(pieces) > 256:
            return _exposed_click_point_exact(rect, overlapping)
    best_large = None
    for l, t, r, b in pieces:
        w, h = r - l, b - t
        if w >= 16 and h >= 16:
            cand = (w * h, -t, -l, (l + r) // 2, (t + b) // 2)
            if best_large is None or cand > best_large:
                best_large = cand
    if best_large is None:
        # Fast piece-splitting can slice a contiguous >=16x16 region along occluder boundaries;
        # fall back to the exact grid-merging solver before declaring no clickable region.
        return _exposed_click_point_exact(rect, overlapping)
    return (best_large[3], best_large[4]), True


def rect_occluded(rect, occluders):
    """Return True iff rect (l, t, r, b) is completely covered by the union of occluders."""
    l0, t0, r0, b0 = rect
    if r0 <= l0 or b0 <= t0:
        return True
    for ol, ot, or_, ob in occluders:
        if ol <= l0 and ot <= t0 and or_ >= r0 and ob >= b0:
            return True
    pieces = [(l0, t0, r0, b0)]
    for ol, ot, or_, ob in occluders:
        if or_ <= ol or ob <= ot:
            continue
        nxt = []
        for l, t, r, b in pieces:
            if or_ <= l or ol >= r or ob <= t or ot >= b:
                nxt.append((l, t, r, b))
                continue
            if ot > t:
                nxt.append((l, t, r, ot))
            if ob < b:
                nxt.append((l, ob, r, b))
            mid_t, mid_b = max(t, ot), min(b, ob)
            if ol > l:
                nxt.append((l, mid_t, ol, mid_b))
            if or_ < r:
                nxt.append((or_, mid_t, r, mid_b))
        pieces = nxt
        if not pieces:
            return True
        if len(pieces) > 256:
            return _rect_occluded_exact(rect, occluders)
    return False

SYMS = {"return": "Return", "enter": "Return", "kp_enter": "KP_Enter", "tab": "Tab", "space": "space", "backspace": "BackSpace", "delete": "Delete",
        "forwarddelete": "Delete", "escape": "Escape", "esc": "Escape", "left": "Left", "right": "Right", "up": "Up", "down": "Down", "home": "Home", "end": "End",
        "page_up": "Prior", "pageup": "Prior", "page_down": "Next", "pagedown": "Next", "insert": "Insert", **{f"f{i}": f"F{i}" for i in range(1, 20)}}
CHARS = {"\n": "Return", "\t": "Tab", " ": "space"}


class Screen:
    def look(self):
        """-> (the picture to send: (h, w, 3) uint8, when it was taken (time.perf_counter() s))"""
        t = time.perf_counter(); im = self.grab()
        if im.size != self.size: im = im.resize(self.size, Image.BILINEAR)
        return np.asarray(im), t

    def grab_crop(self, x1, y1, x2, y2):
        """Capture a native-resolution sub-rectangle (x1, y1, x2, y2) in physical monitor pixels."""
        return self.grab().crop((x1, y1, x2, y2))

    def uia_elements(self, x1, y1, x2, y2, ignore_pid=0):
        """Return compact labeled OS UI elements inside physical monitor pixels (x1, y1, x2, y2)."""
        return []

    def foreground_hwnd(self):
        """Return an opaque foreground window identifier for capture consistency checks, or None."""
        return None

    def uia_active_elements(self, ignore_pid=0, *, changed=False, expected_fg=None, sync_wait_s=0.0, units=None):
        """Return compact normalized (0..999) interactive UIA controls for active window + taskbar."""
        return []

    def window_context(self, ignore_pid=0):
        """Return compact OS window summary (active, visible on monitor, other/minimized apps) or None."""
        return None


class Desk(Screen):
    """The whole screen of an X display, scaled to a 32-aligned capture size."""
    def __init__(self, display=None, size="auto"):
        from Xlib import display as xd
        self.name = display or os.environ.get("DISPLAY") or ":0"; self.x = xd.Display(self.name); s = self.x.screen()
        self.W, self.H, self.root = s.width_in_pixels, s.height_in_pixels, s.root
        self.size = fit_capture_size(self.W, self.H, size)
        self.local = threading.local()
        assert self.size[0] % 32 == 0 and self.size[1] % 32 == 0, "the picture's sides must be multiples of 32"

    def grab(self):
        """The screen at its own size, as a PIL image."""
        import mss
        g = getattr(self.local, "mss", None)
        if g is None: g = self.local.mss = mss.mss(display=self.name)                       # (an mss object belongs to the thread that made it)
        s = g.grab({"left": 0, "top": 0, "width": self.W, "height": self.H})
        return Image.frombuffer("RGB", s.size, s.bgra, "raw", "BGRX", 0, 1)

    def pointer(self):
        """Where the pointer is, in pixels of the screen (thread-local Xlib connection)."""
        from Xlib import display as xd
        dpy = getattr(self.local, "x", None)
        if dpy is None:
            dpy = self.local.x = xd.Display(self.name)
            self.local.root = dpy.screen().root
        p = self.local.root.query_pointer()
        return p.root_x, p.root_y


class Cancelled(Exception):
    """A running sequence was interrupted between two input events."""


class Actions:
    """One ordered input queue. Adapters provide native key, button, motion and text events."""

    def __init__(self, desk, cmd="ctrl", typing_ms=1.0):
        self.desk = desk
        self.units, self.cmd, self.typing = (999.0, 999.0), cmd, typing_ms / 1e3
        self.q, self.lock = queue.Queue(), threading.Lock()
        self.epoch = self.active = threading.Event()
        self.held_keys, self.held_mods, self.mouse_held = [], [], False
        self.at = desk.pointer() or (0, 0)
        self.on_error = None
        self.on_zoom = None
        self._current_act = None
        self.worker = threading.Thread(target=self._loop, daemon=True, name="hands")
        self.worker.start()

    def run(self, step, done, act=None):
        with self.lock:
            self.q.put((self.epoch, step, done, act))

    def drop(self):
        """Cancel queued and in-progress steps. The returned event signals key release."""
        released = threading.Event()
        with self.lock:
            self.epoch.set()
            self.epoch = threading.Event()
            self.q.put((None, None, released, None))
        return released

    def close(self):
        self.drop()
        self.q.put(None)
        self.worker.join()

    def _next_job(self):
        return self.q.get()

    def _loop(self):
        while (job := self._next_job()) is not None:
            self.active, step, done, act = job
            if step is None:
                try:
                    self._let_go()
                except Exception as error:
                    self._failed(error)
                finally:
                    done.set()
                continue
            if self.active.is_set():
                continue
            self._current_act = act
            try:
                self.perform(step)
                if not self.active.is_set():
                    done(time.perf_counter())
            except Cancelled:
                pass
            except Exception as error:
                self._failed(error)
            finally:
                self._current_act = None

    def _failed(self, error):
        if self.on_error:
            self.on_error(error)
        else:
            print(f"hands: {error!r}", flush=True)

    def _gap(self, ms):
        if self.active.wait(ms / 1e3):
            raise Cancelled

    def _modifier(self, key):
        return MODIFIERS.get(key.lower())

    # ---- RIL
    def point(self, a, i):
        if len(a) < i + 2: return None
        try: x, y = float(a[i]), float(a[i + 1])
        except ValueError: return None
        W, H = self.desk.W, self.desk.H
        return min(max(x, 0), self.units[0]) / self.units[0] * (W - 1), min(max(y, 0), self.units[1]) / self.units[1] * (H - 1)

    def _hold(self, mods, body):
        """Modifiers down before and up after `body`, as keys of their own; those already held stay."""
        codes = []
        try:
            for m in mods:
                c = self._mod_code(m)
                if c and c not in codes and m not in self.held_mods:
                    self._key(c, True)
                    codes.append(c)
            if codes: self._gap(1)
            body()
        finally:
            for c in reversed(codes): self._key(c, False)

    def _click(self, p, b, n):
        if p: self._move(p); self._gap(1)
        for k in range(n):
            self._button(b, True)
            try: self._gap(4)
            finally: self._button(b, False)
            if k < n - 1: self._gap(20)

    def _glide(self, p):
        s = self.at
        for k in range(1, 11): self._move((s[0] + (p[0] - s[0]) * k / 10, s[1] + (p[1] - s[1]) * k / 10)); self._gap(4)

    def _tap(self, sym, mods=()):
        c, shift = self._code(sym)
        if not c: return
        def tap():
            self._key(c, True)
            try: self._gap(4)
            finally: self._key(c, False)
        self._hold(list(mods) + (["shift"] if shift else []), tap)

    def _press(self, keys, held):
        mods = [m for k in keys + held if (m := self._modifier(k))]
        plain = [k for k in keys if k.lower() not in MODIFIERS]
        for k in plain:
            s = self._key_sym(k)
            if s: self._tap(s, mods)
        if not plain and mods: self._hold(mods, lambda: None)                                     # (a modifier alone: pressed and let go)

    def _keydown(self, keys):
        for k in keys:
            m = self._modifier(k)
            if m:
                if m not in self.held_mods and (c := self._mod_code(m)): self._key(c, True); self.held_mods.append(m)
                continue
            s = self._key_sym(k); c = self._code(s)[0] if s else None
            if c and c not in self.held_keys: self._key(c, True); self.held_keys.append(c)

    def _keyup(self, keys):
        everything = not keys
        codes = set() if everything else {self._code(s)[0] for s in (self._key_sym(k) for k in keys if k.lower() not in MODIFIERS) if s}
        mods = set() if everything else {m for k in keys if (m := self._modifier(k))}
        for c in reversed(self.held_keys):
            if everything or c in codes: self._key(c, False)
        self.held_keys = [c for c in self.held_keys if not (everything or c in codes)]
        for m in reversed(list(self.held_mods)):
            if everything or m in mods: self._key(self._mod_code(m), False); self.held_mods.remove(m)

    def _let_go(self):
        self._keyup([])
        if self.mouse_held: self._button(1, False); self.mouse_held = False

    def perform(self, step):
        if step[0] == "text": self.type(step[1]); return
        if step[0] != "event": return
        _, n, a, held = step
        mods = [m for k in held if (m := self._modifier(k))]
        if mods and n != "key": self._hold(mods, lambda: self._act(n, a, held))
        else: self._act(n, a, held)

    def _act(self, n, a, held):
        p = self.point(a, 0)
        if n == "click": self._click(p, 1, 1)
        elif n == "right": self._click(p, 3, 1)
        elif n == "middle": self._click(p, 2, 1)
        elif n == "double": self._click(p, 1, 2)
        elif n == "triple": self._click(p, 1, 3)
        elif n == "move" and p: self._glide(p) if self.mouse_held else self._move(p)
        elif n == "mousedown":
            if p: self._move(p); self._gap(1)
            self._button(1, True); self.mouse_held = True
        elif n == "mouseup":
            if p: self._glide(p)
            self._button(1, False); self.mouse_held = False
        elif n == "drag":
            to = self.point(a, 2)
            if p and to:
                self._move(p); self._gap(2); self._button(1, True)
                try: self._gap(10); self._glide(to); self._gap(10)
                finally: self._button(1, False)
        elif n == "scroll":
            try: k = int(round(float(a[0])))
            except (ValueError, IndexError): return
            q = self.point(a, 1)
            if q: self._move(q); self._gap(1)
            b = 4 if k > 0 else 5
            for _ in range(min(abs(k), 10)): self._button(b, True); self._button(b, False); self._gap(8)
        elif n == "key": self._press(a, held)
        elif n == "keydown": self._keydown(a)
        elif n == "keyup": self._keyup(a)
        elif n == "zoom":
            if self.on_zoom:
                self.on_zoom(("event", n, a, held), self.units, self._current_act)
        elif n in ("done", "fail"): self._let_go()
        # noop, pause, answer, and the drawings for a user (point, note, mark, arrow, clear): nothing for the hands


class Hands(Actions):
    """XTest input on its own X connection."""

    def __init__(self, desk, cmd="ctrl", typing_ms=1.0):
        from Xlib import X, XK, display as xd
        from Xlib.ext import xtest
        self.X, self.XK, self.xtest = X, XK, xtest
        self.desk, self.x = desk, xd.Display(desk.name)                                      # (a connection of its own: python-xlib is not for two threads)
        self.spare, self.bound = self._spare_codes(), {}
        super().__init__(desk, cmd, typing_ms)

    # ---- X
    def _sync(self): self.x.sync()
    def _move(self, p):
        # Round to the nearest X11 pixel to avoid bias toward the upper left.
        self.at = (round(p[0]), round(p[1]))
        self.xtest.fake_input(self.x, self.X.MotionNotify, x=self.at[0], y=self.at[1])
        self._sync()
    def _button(self, b, down): self.xtest.fake_input(self.x, self.X.ButtonPress if down else self.X.ButtonRelease, b); self._sync()
    def _key(self, code, down): self.xtest.fake_input(self.x, self.X.KeyPress if down else self.X.KeyRelease, code); self._sync()

    def _spare_codes(self):
        lo, hi = self.x.display.info.min_keycode, self.x.display.info.max_keycode
        m = self.x.get_keyboard_mapping(lo, hi - lo + 1)
        return [lo + i for i, syms in enumerate(m) if not any(syms)][-8:]

    def _code(self, sym):
        """-> (keycode, needs shift) for a keysym; one that no key has is put on a spare key for a while."""
        c = self.x.keysym_to_keycode(sym)
        if c: return c, self.x.keycode_to_keysym(c, 0) != sym and self.x.keycode_to_keysym(c, 1) == sym
        if sym in self.bound: return self.bound[sym], False
        if not self.spare: return None, False
        c = self.spare.pop(0); old = next((s for s, k in self.bound.items() if k == c), None)
        if old is not None: del self.bound[old]
        self.x.change_keyboard_mapping(c, [(sym, sym)]); self._sync(); self.bound[sym] = c; self.spare.append(c)
        self._gap(10)   # programs must see the new map before the key
        return c, False

    def _sym(self, name):
        s = self.XK.string_to_keysym(name)
        return s or None

    def _mod_code(self, m):
        name = {"ctrl": "Control_L", "shift": "Shift_L", "alt": "Alt_L", "cmd": "Control_L" if self.cmd == "ctrl" else "Super_L"}.get(m)
        return self.x.keysym_to_keycode(self._sym(name)) if name else None

    def _char_sym(self, ch):
        if ch in CHARS: return self._sym(CHARS[ch])
        o = ord(ch)
        return o if 0x20 <= o <= 0x7E or 0xA0 <= o <= 0xFF else 0x01000000 | o

    def _key_sym(self, k):
        """keysym of a key name of RIL (return, f5, a, minus, ...)"""
        k2 = k.lower()
        if k2 in SYMS: return self._sym(SYMS[k2])
        c = character(k)
        return self._char_sym(c) if c is not None else None

    def type(self, text):
        for ch in text:
            c, shift = self._code(self._char_sym(ch))
            if not c: continue
            if shift and "shift" not in self.held_mods: sc = self._mod_code("shift"); self._key(sc, True); self._key(c, True); self._key(c, False); self._key(sc, False)
            else: self._key(c, True); self._key(c, False)
            if self.typing: self._gap(self.typing * 1e3)
