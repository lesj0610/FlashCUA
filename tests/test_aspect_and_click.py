"""Tests for aspect-ratio-preserving capture sizing, history shrink, cursor hold, zoom prompt, and live session logs."""
import ctypes
import importlib
import json
import queue
import sys
import threading
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LIVE = ROOT / "live"
if str(LIVE) not in sys.path:
    sys.path.insert(0, str(LIVE))

import desk  # noqa: E402
from backends import openai as openai_backend  # noqa: E402
from backends.rgb import RGBFrames  # noqa: E402
import session  # noqa: E402


@pytest.mark.parametrize(
    "native_w,native_h,tier",
    [
        (1920, 1080, "auto"),
        (1920, 1080, "fast"),
        (1920, 1080, "high"),
        (2560, 1440, "auto"),
        (3840, 2160, "auto"),
        (1920, 1200, "auto"),
        (2880, 1800, "balanced"),
        (3440, 1440, "auto"),
        (3440, 1440, "fast"),
        (3440, 1440, "high"),
        (2560, 1080, "auto"),
        (3840, 1600, "balanced"),
        (5120, 1440, "auto"),
        (5120, 1440, "high"),
        (1080, 1920, "auto"),
        (1440, 3440, "auto"),
        (1024, 768, "auto"),
        (800, 600, "auto"),
        (1366, 768, "auto"),
        (1600, 900, "auto"),
        (1280, 1024, "auto"),
        (640, 480, "auto"),
    ],
)
def test_fit_capture_size_preserves_aspect_across_all_monitor_geometries(native_w, native_h, tier):
    w, h = desk.fit_capture_size(native_w, native_h, tier)
    assert w > 0 and h > 0
    assert w % 32 == 0 and h % 32 == 0
    _, max_edge = desk.CAPTURE_TIERS[tier]
    assert max(w, h) <= max_edge
    native_ratio = native_w / float(native_h)
    got_ratio = w / float(h)
    rel_err = abs(got_ratio / native_ratio - 1.0)
    assert rel_err < 0.03, f"{native_w}x{native_h} ({tier}) -> {w}x{h}, aspect err {rel_err:.4f}"


def test_fit_capture_size_extreme_strips_and_explicit_override():
    for nw, nh in ((200, 1200), (4000, 200), (64, 64), (17, 19)):
        w, h = desk.fit_capture_size(nw, nh, "auto")
        assert w >= 32 and h >= 32 and w % 32 == 0 and h % 32 == 0

    assert desk.fit_capture_size(3440, 1440, "1280x736") == (1280, 736)
    assert desk.fit_capture_size(3440, 1440, (1600, 896)) == (1600, 896)
    assert desk.fit_capture_size(3440, 1440, "8192x1024") == (8192, 1024)
    assert desk.fit_capture_size(3440, 1440, "auto") == (1760, 736)

    with pytest.raises(ValueError):
        desk.parse_capture_size_spec("100x100")
    with pytest.raises(ValueError):
        desk.parse_capture_size_spec("unknown-tier")


def test_openai_small_size_and_prompt_adapt_to_any_aspect_ratio():
    class FakeLink:
        def __init__(self):
            self.sent = []
        def send(self, kind, data):
            self.sent.append((kind, data))
        def recv(self, ms):
            return None
        def rtt(self):
            return 1.0

    class FakeEngine:
        context = 131072
        reasoning_effort = "low"
        profile = "mistral"
        last_usage = None
        def _has_cached_or_inflight(self, f):
            return True

    async def _run():
        engine = FakeEngine()
        _, frames = openai_backend.bind(engine, {})
        link = FakeLink()
        s = openai_backend.Session(engine, link, frames, {"zoom": True})
        s.closed = True
        try:
            assert "1000x1000" not in s.ctx.system
            assert "aspect ratio" in s.ctx.system
            assert "PRECISION CLICK RULE" in s.ctx.system
            assert "zoom!X1,Y1,X2,Y2" in s.ctx.system

            for fw, fh in ((1760, 736), (2176, 608), (864, 1536), (1440, 896)):
                sw, sh = s._small_size_for(fw, fh)
                assert sw >= 32 and sh >= 32 and sw % 2 == 0 and sh % 2 == 0
                rel_err = abs((sw / float(sh)) / (fw / float(fh)) - 1.0)
                assert rel_err < 0.02, f"small {fw}x{fh} -> {sw}x{sh} (err={rel_err:.4f})"

            # zoom=False omits PRECISION CLICK RULE
            s2 = openai_backend.Session(FakeEngine(), FakeLink(), frames, {"zoom": False})
            s2.closed = True
            assert "PRECISION CLICK RULE" not in s2.ctx.system
        finally:
            pass

    import asyncio
    asyncio.run(_run())


def test_desktop_hands_keeps_cursor_during_active_task_and_restores_on_let_go(monkeypatch, tmp_path):
    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    cursor = [261, 771]
    restored = []

    class FakeUser:
        @staticmethod
        def SetCursorPos(x, y):
            cursor[0], cursor[1] = x, y
            restored.append((x, y))
            return 1

    class FakeHands:
        def __init__(self, desk_obj, cmd="ctrl", typing_ms=1.0, *, draw=None):
            self.desk = desk_obj
            self.units = (999.0, 999.0)
            self.mouse_held = False
            self.active = threading.Event()
            self.q = queue.Queue()
            self.at = (0, 0)
            self.draw = draw or (lambda *a, **kw: None)

        def point(self, args, idx):
            return (808, 980)

        def perform(self, step):
            # Simulate click landing on (808, 980)
            self.at = (808, 980)
            cursor[0], cursor[1] = self.desk.left + 808, self.desk.top + 980

        def _let_go(self):
            pass

    fake_win = types.ModuleType("win32desk")
    fake_win.Hands = FakeHands
    fake_win.W = types.SimpleNamespace(POINT=POINT)
    fake_win.user = FakeUser
    fake_win.physical_pixels = lambda: None
    fake_win.key_state = lambda k: 0

    def fake_cursor_pos(ptr):
        p = ptr._obj
        p.x, p.y = cursor[0], cursor[1]
        return 1

    fake_win.cursor_pos = fake_cursor_pos
    fake_cli = types.ModuleType("cli")
    fake_cli.HERE = tmp_path
    fake_cli.Run = type("Run", (), {})

    monkeypatch.setitem(sys.modules, "win32desk", fake_win)
    monkeypatch.setitem(sys.modules, "cli", fake_cli)
    monkeypatch.delitem(sys.modules, "panel", raising=False)
    panel = importlib.import_module("panel")

    fake_desk = types.SimpleNamespace(left=1920, top=0, W=3440, H=1440)
    hands = panel.DesktopHands(fake_desk)
    task_active = threading.Event()
    task_active.set()
    hands.task_active = task_active

    # While task is active: click moves cursor to (1920+808, 980) and does NOT schedule 60ms give_back.
    hands.perform(("event", "click", ["808", "980"], []))
    assert hands.user_at == (261, 771)
    assert hands.give_back is None
    assert restored == []
    assert tuple(cursor) == (1920 + 808, 980)

    # When task completes (_let_go runs via drop()), user cursor is restored once.
    task_active.clear()
    hands._let_go()
    assert restored == [(261, 771)]
    assert hands.user_at is None


def test_session_flush_live_log_writes_compact_atomic_json(tmp_path):
    dummy = object.__new__(session.Session)
    live_path = tmp_path / "active_session00001.json"
    dummy._live_log_path = live_path
    dummy.log = [
        {"n": 1, "text": "«click!500,500»", "jpg": "HUGE_BASE64", "asked": "PROMPT_DUMP"},
        {"did": 1, "at": 123.4},
    ]
    dummy._flush_live_log()
    assert live_path.is_file()
    assert not live_path.with_suffix(".tmp").exists()
    loaded = json.loads(live_path.read_text(encoding="utf-8"))
    assert len(loaded) == 2
    assert loaded[0] == {"n": 1, "text": "«click!500,500»"}
    assert "jpg" not in loaded[0] and "asked" not in loaded[0]
    assert loaded[1] == {"did": 1, "at": 123.4}


def test_win32desk_grab_crop_never_spawns_second_window_filter():
    """Regression test for HRESULT 0x80070032 when zoom! opened a second WindowFilter on the hands thread."""
    src = (LIVE / "win32desk.py").read_text(encoding="utf-8")
    hdr = (LIVE / "window_filter.h").read_text(encoding="utf-8")
    assert "filter_gdi_rect" in hdr
    assert "savedCurrent = f->current;" in hdr
    assert "panel_overlaps_rect" in src
    assert "_service_pending_crop" in src
    # Ensure grab_crop itself does not instantiate a second WindowFilter(...)
    start = src.index("def grab_crop(")
    end = src.index("def uia_elements(", start)
    grab_crop_body = src[start:end]
    assert "WindowFilter(" not in grab_crop_body

