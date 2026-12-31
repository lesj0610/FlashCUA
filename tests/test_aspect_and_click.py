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

            # zoom=False omits PRECISION CLICK RULE but keeps OS GROUNDING RULES
            s2 = openai_backend.Session(FakeEngine(), FakeLink(), frames, {"zoom": False})
            s2.closed = True
            assert "PRECISION CLICK RULE" not in s2.ctx.system
            assert "OS GROUNDING RULES" in s2.ctx.system
            assert "Recent search history" in s2.ctx.system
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

    # Move-only task also captures user_at and restores once on _let_go()
    restored.clear()
    cursor[0], cursor[1] = 10, 20
    task_active.set()
    hands.perform(("event", "move", ["100", "200"], []))
    assert hands.user_at == (10, 20)
    assert hands.give_back is None
    task_active.clear()
    hands._let_go()
    assert restored == [(10, 20)]
    assert hands.user_at is None


def test_session_flush_live_log_writes_compact_atomic_json(tmp_path):
    dummy = object.__new__(session.Session)
    live_path = tmp_path / "active_session00001.json"
    dummy._live_log_path = live_path
    dummy._live_log_lock = threading.Lock()
    dummy._live_log_warned = False
    dummy._live_log_seq = 0
    dummy._live_log_written_seq = 0
    dummy._live_log_entries = [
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

    # Out-of-order async flush [seq=3, seq=2] must NOT overwrite newer snapshot with older data
    dummy._write_live_log(live_path, 3, [{"n": 3, "text": "newer"}])
    dummy._write_live_log(live_path, 2, [{"n": 2, "text": "stale"}])
    loaded2 = json.loads(live_path.read_text(encoding="utf-8"))
    assert loaded2 == [{"n": 3, "text": "newer"}]


def test_fit_capture_size_max_tiles_and_rect_occluded_union():
    # 5120x2160 high with local NInfer 2048-tile cap must satisfy (w//32)*(h//32) <= 2048
    for nw, nh in ((5120, 2160), (2560, 1080), (5120, 1440), (3840, 2160), (3440, 1440), (7680, 2160)):
        for tier in ("auto", "fast", "balanced", "high", "ultra"):
            w, h = desk.fit_capture_size(nw, nh, tier, max_tiles=2048)
            assert w % 32 == 0 and h % 32 == 0
            assert (w // 32) * (h // 32) <= 2048, f"{nw}x{nh} {tier} -> {w}x{h}"

    # Explicit WxH within max_tiles succeeds; exceeding max_tiles raises ValueError
    assert desk.fit_capture_size(3840, 2160, "1920x1088", max_tiles=2048) == (1920, 1088)
    with pytest.raises(ValueError, match="max_tiles"):
        desk.fit_capture_size(3840, 2160, "2560x1440", max_tiles=2048)
    # Without max_tiles, 5120x2160 ultra keeps optimal uncapped size (2944x1248)
    assert desk.fit_capture_size(5120, 2160, "ultra") == (2944, 1248)

    # Two side-by-side windows covering a background window completely -> occluded
    bg = (100, 100, 500, 400)
    assert desk.rect_occluded(bg, [(100, 100, 300, 400), (300, 100, 500, 400)]) is True
    # Gap of 1px in the middle -> NOT occluded
    assert desk.rect_occluded(bg, [(100, 100, 299, 400), (300, 100, 500, 400)]) is False
    # Three-window L-shape + corner tile union -> occluded
    assert desk.rect_occluded(bg, [(100, 100, 500, 250), (100, 250, 300, 400), (300, 250, 500, 400)]) is True
    # >256 fragment stress (17 vertical + 17 horizontal strips = 289 fragments) exercises _rect_occluded_exact
    strips = [(100 + i * 20, 100, 110 + i * 20, 400) for i in range(17)] + [
        (100, 100 + j * 15, 500, 108 + j * 15) for j in range(17)
    ]
    assert desk.rect_occluded(bg, strips) is False
    assert desk.rect_occluded(bg, strips + [(100, 100, 299, 400), (300, 100, 500, 400)]) is False
    assert desk.rect_occluded(bg, strips + [(100, 100, 500, 400)]) is True
    assert desk.rect_occluded(bg, strips + [(100, 100, 300, 400), (300, 100, 500, 400)]) is True


def test_panel_rejected_capture_size_does_not_poison_last_capture_size(monkeypatch, tmp_path):
    fake_win = types.ModuleType("win32desk")
    fake_win.Hands = type("Hands", (), {"__init__": lambda self, *a, **kw: None})
    fake_win.monitors = lambda: [{"left": 0, "top": 0, "width": 3840, "height": 2160, "is_primary": True}]
    fake_cli = types.ModuleType("cli")
    fake_cli.HERE = tmp_path
    fake_cli.Run = type("Run", (), {})
    fake_cli.endpoint = lambda a: a.relay
    fake_cli.capture = lambda a: desk.fit_capture_size(3840, 2160, a.size, max_tiles=getattr(a, "max_tiles", None))

    monkeypatch.setitem(sys.modules, "win32desk", fake_win)
    monkeypatch.setitem(sys.modules, "cli", fake_cli)
    monkeypatch.delitem(sys.modules, "panel", raising=False)
    panel = importlib.import_module("panel")
    monkeypatch.setattr(panel, "load_saved_connection", lambda: {"relay": "", "key": ""})

    args = types.SimpleNamespace(
        relay=None, display=None, typing_ms=1.0, timeout=300,
        frames="none", machine="win", cmd="ctrl", size="auto",
    )
    client = panel.Client(args, lambda *a, **kw: None, queue.SimpleQueue(), loading=False)
    client.local = True
    client.cancelled = types.SimpleNamespace(is_set=lambda: False)
    client.queued.append({"text": "hi", "save": False, "screen": 1, "capture_size": "2560x1440"})
    with pytest.raises(ValueError, match="max_tiles"):
        client.submit()
    # Rejected size must NOT stick in last_capture_size or args.size
    assert client.last_capture_size == "auto"
    assert client.args.size == "auto"


def test_idle_resume_waits_for_fresh_frame_instead_of_answering_with_none():
    """Regression test: waking from resting when SAY arrives before a new FRAME must wait for a fresh frame."""
    class FakeLink:
        def send(self, kind, data):
            pass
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
        s = openai_backend.Session(engine, FakeLink(), frames, {"zoom": False, "dump": False, "small": []})
        s.closed = True
        stale = session.Frame(5, 100.0, 1760, 736, 5, "f5", None, 100.0, 1, (443, 467), raw=b"\x00" * 12)
        s.latest = stale
        s.used = 5
        s.resting = True

        # 1. User closes PowerPoint during idle, then says "파워포인트 열어줘"; SAY beats new FRAME
        s._say(session.now(), 92000.0, "파워포인트 열어줘")
        assert s._need_fresh_frame is True
        t_now = session.now()
        ready, picked = s._select_turn(stale, t_now, fresh=False)
        assert (ready, picked) == (False, None)

        # 2. A stale unconsumed frame captured 9 s earlier (even with f.n > used) must be rejected
        old_unconsumed = session.Frame(6, 83000.0, 1760, 736, 5, "f6-old", None, 100.0, 2, (443, 467), raw=b"\x00" * 12)
        ready_old, picked_old = s._select_turn(old_unconsumed, session.now(), fresh=True)
        assert (ready_old, picked_old) == (False, None)
        assert s._need_fresh_frame is True

        # 3. Normal FRAME-before-SAY client ordering (captured 20 ms before SAY) passes immediately
        recent_frame = session.Frame(7, 91980.0, 1760, 736, 5, "f7", None, 200.0, 3, (491, 24), raw=b"\x00" * 12)
        ready2, picked2 = s._select_turn(recent_frame, session.now(), fresh=True)
        assert ready2 is True and picked2 is recent_frame
        assert s._need_fresh_frame is False

        # 4. If no frame arrives within the 800 ms grace deadline, release wait so session never deadlocks
        s.resting = True
        s._say(session.now(), 95000.0, "again")
        ready3, picked3 = s._select_turn(stale, s._need_fresh_deadline + 1.0, fresh=False)
        assert (ready3, picked3) == (True, None)
        assert s._need_fresh_frame is False

    import asyncio
    asyncio.run(_run())


def test_active_uia_cache_invalidation_throttle_worker_race_and_idle_resume(monkeypatch):
    """Exercise win32desk.Desk.uia_active_elements directly (same-HWND change, throttle, busy, fg race, idle pause)."""
    import time as time_mod

    # Build a minimal Desk instance without calling Win32 DLL constructors
    import ast
    src = (LIVE / "win32desk.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    desk_cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Desk")
    method_names = {"foreground_hwnd", "_spawn_active_uia_worker", "uia_active_elements", "invalidate_ui_cache"}
    selected = [m for m in desk_cls.body if isinstance(m, ast.FunctionDef) and m.name in method_names]
    assert len(selected) == 4

    fake_clock = [100.0]
    fake_fg = [101]
    worker_started = threading.Event()
    worker_release = threading.Event()
    worker_release.set()
    responses = []
    call_count = [0]

    def fake_fn(fg, mon_l, mon_t, mon_r, mon_b, pid, ux, uy, buf, cap):
        call_count[0] += 1
        worker_started.set()
        worker_release.wait(timeout=2.0)
        payload = responses.pop(0) if responses else ""
        raw = payload.encode("utf-8")
        buf.raw = raw + b"\x00" * max(0, cap - len(raw))
        return len(raw)

    ns = {
        "C": ctypes,
        "threading": threading,
        "time": types.SimpleNamespace(monotonic=lambda: fake_clock[0]),
        "foreground": lambda: fake_fg[0],
        "physical_pixels": lambda: None,
    }
    mod = ast.Module(body=[ast.ClassDef(name="MiniDesk", bases=[], keywords=[], body=selected, decorator_list=[])], type_ignores=[])
    ast.fix_missing_locations(mod)
    exec(compile(mod, "win32desk_subset", "exec"), ns)
    MiniDesk = ns["MiniDesk"]

    d = MiniDesk()
    d.left, d.top, d.W, d.H = 0, 0, 1000, 1000
    d._active_uia_busy = threading.Lock()
    d._active_uia_lock = threading.Lock()
    d._active_uia_cache = []
    d._active_uia_fg = 0
    d._active_uia_ts = 0.0
    d._active_uia_dirty = True
    d._active_uia_partial = False
    d._active_uia_gen = 0
    d._active_uia_done = None
    d._active_uia_ms = 0.0
    d._resolve_active_uia_fn = lambda: fake_fn

    def wait_idle():
        deadline = time_mod.perf_counter() + 2.0
        while time_mod.perf_counter() < deadline:
            if d._active_uia_busy.acquire(blocking=False):
                d._active_uia_busy.release()
                return
            time_mod.sleep(0.005)
        raise AssertionError("worker did not finish")

    # 1. Initial population on fg=101: force deterministic synchronous worker completion BEFORE
    #    uia_active_elements returns (Codex R2 P1 #2 & Claude R3 L2) — the triggering frame MUST return [].
    class SyncThread:
        def __init__(self, target, **kw):
            self._target = target
        def start(self):
            self._target()

    ns["threading"] = types.SimpleNamespace(Thread=SyncThread, Lock=threading.Lock, Event=threading.Event)
    worker_started.clear()
    worker_release.set()
    responses.append("100\t200\t300\t400\tbutton\tOldBtn\n")
    assert d.uia_active_elements(changed=True, expected_fg=101) == []
    assert worker_started.is_set()
    res1 = d.uia_active_elements(changed=False, expected_fg=101)
    assert len(res1) == 1 and res1[0]["name"] == "OldBtn"
    ns["threading"] = threading

    # 1b. New foreground window with slow worker (>1 tick): repeated changed=False polls while worker runs
    #     must NOT bump generation and discard the worker's result (Claude R2 H1 livelock regression).
    fake_fg[0] = 155
    fake_clock[0] = 100.05
    worker_started.clear()
    worker_release.clear()
    responses.append("120\t220\t320\t420\tbutton\tSlowWindowBtn\n")
    assert d.uia_active_elements(changed=False, expected_fg=155) == []
    assert worker_started.wait(timeout=1.0)
    # Two static ticks arrive while worker is still running (e.g. 100ms tick vs 130ms worker)
    fake_clock[0] = 100.15
    assert d.uia_active_elements(changed=False, expected_fg=155) == []
    fake_clock[0] = 100.25
    assert d.uia_active_elements(changed=False, expected_fg=155) == []
    worker_release.set()
    wait_idle()
    res_slow = d.uia_active_elements(changed=False, expected_fg=155)
    assert len(res_slow) == 1 and res_slow[0]["name"] == "SlowWindowBtn"

    # Switch back to fg=101 and populate cleanly for throttle tests
    fake_fg[0] = 101
    fake_clock[0] = 100.30
    worker_started.clear()
    worker_release.set()
    responses.append("100\t200\t300\t400\tbutton\tOldBtn\n")
    assert d.uia_active_elements(changed=True, expected_fg=101) == []
    wait_idle()
    assert len(d.uia_active_elements(changed=False, expected_fg=101)) == 1

    # 2. Same-HWND scroll/change within 0.30s throttle immediately expires stale coords and preserves dirty
    fake_clock[0] = 100.40
    assert d.uia_active_elements(changed=True, expected_fg=101) == []
    # Subsequent static frames during throttle still return [] (never stale OldBtn)
    fake_clock[0] = 100.50
    assert d.uia_active_elements(changed=False, expected_fg=101) == []
    # Once >= 0.30s elapses, pending dirty triggers refresh even though screen is now static,
    # and the refresh-triggering call itself still returns [] even with synchronous worker completion (Claude R4 L1).
    fake_clock[0] = 100.75
    ns["threading"] = types.SimpleNamespace(Thread=SyncThread, Lock=threading.Lock, Event=threading.Event)
    worker_started.clear()
    worker_release.set()
    responses.append("500\t600\t700\t800\tbutton\tNewBtn\n")
    assert d.uia_active_elements(changed=False, expected_fg=101) == []
    assert worker_started.is_set()
    ns["threading"] = threading
    res2 = d.uia_active_elements(changed=False, expected_fg=101)
    assert len(res2) == 1 and res2[0]["name"] == "NewBtn"

    # 2b. Settled-turn sync_wait_s > 0 (e.g. Turn 1 / post-action) returns completed controls directly
    #     when foreground stays stable, bypassing the 0.30s background throttle.
    fake_clock[0] = 100.80
    worker_started.clear()
    worker_release.set()
    responses.append("300\t300\t400\t400\tbutton\tSettledBtn\n")
    res_sync = d.uia_active_elements(changed=True, expected_fg=101, sync_wait_s=0.14)
    assert len(res_sync) == 1 and res_sync[0]["name"] == "SettledBtn"

    # 2c. Negative return from native uia_active_elements (-1 = full COM error) keeps dirty=True (Claude F4).
    fake_clock[0] = 100.85
    def failing_fn(*a):
        return -1
    d._resolve_active_uia_fn = lambda: failing_fn
    assert d.uia_active_elements(changed=True, expected_fg=101, sync_wait_s=0.14) == []
    assert d._active_uia_dirty is True

    # 2d. Partial native return (-(written+1): foreground failed/timed out, taskbar succeeded) caches
    #     taskbar controls for immediate use AND retries after 0.30s even when screen stays static (Claude R2 Blocker 1).
    partial_calls = [0]
    def partial_then_full_fn(fg, mon_l, mon_t, mon_r, mon_b, pid, ux, uy, buf, cap):
        partial_calls[0] += 1
        if partial_calls[0] == 1:
            raw = b"400\t960\t460\t999\tbutton\tTaskbarOnly\n"
            buf.raw = raw + b"\x00" * max(0, cap - len(raw))
            return -(len(raw) + 1)
        raw = b"100\t100\t200\t200\tbutton\tFullAppBtn\n400\t960\t460\t999\tbutton\tTaskbarOnly\n"
        buf.raw = raw + b"\x00" * max(0, cap - len(raw))
        return len(raw)

    d._resolve_active_uia_fn = lambda: partial_then_full_fn
    fake_clock[0] = 100.90
    res_part = d.uia_active_elements(changed=True, expected_fg=101, sync_wait_s=0.14)
    assert len(res_part) == 1 and res_part[0]["name"] == "TaskbarOnly"
    assert d._active_uia_partial is True
    # After >=0.30s on static screen (changed=False), retry runs automatically and upgrades to full result!
    fake_clock[0] = 101.30
    assert len(d.uia_active_elements(changed=False, expected_fg=101)) == 1  # keeps TaskbarOnly usable while retry runs
    wait_idle()
    res_full = d.uia_active_elements(changed=False, expected_fg=101)
    assert len(res_full) == 2 and res_full[0]["name"] == "FullAppBtn"
    assert d._active_uia_partial is False
    d._resolve_active_uia_fn = lambda: fake_fn
    fake_clock[0] = 101.65
    fake_clock[0] = 102.05
    worker_started.clear()
    worker_release.clear()
    responses.append("100\t100\t200\t200\tbutton\tWindowA\n")
    assert d.uia_active_elements(changed=True, expected_fg=101) == []
    assert worker_started.wait(timeout=1.0)
    # While worker is busy, calls return []
    assert d.uia_active_elements(changed=False, expected_fg=101) == []
    # Switch foreground to 202 before worker finishes
    fake_fg[0] = 202
    worker_release.set()
    wait_idle()
    # 101's stale list must NOT be attached to 202
    assert d.uia_active_elements(changed=False, expected_fg=202) == []
    wait_idle()

    # 4. Idle resume invalidation expires cached coordinates immediately
    fake_clock[0] = 102.50
    responses.append("100\t100\t200\t200\tbutton\tBeforeIdle\n")
    d.uia_active_elements(changed=True, expected_fg=202)
    wait_idle()
    assert len(d.uia_active_elements(changed=False, expected_fg=202)) == 1
    d.invalidate_ui_cache()
    assert d.uia_active_elements(changed=False, expected_fg=202) == []
    wait_idle()


def test_active_uia_new_foreground_slow_worker_commits_without_livelock():
    """Claude R2 H1 regression: repeated changed=False ticks on a new fg while worker runs must not discard commit."""
    import ast
    import time as time_mod

    src = (LIVE / "win32desk.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    desk_cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Desk")
    selected = [
        m for m in desk_cls.body
        if isinstance(m, ast.FunctionDef)
        and m.name in {"foreground_hwnd", "_spawn_active_uia_worker", "uia_active_elements", "invalidate_ui_cache"}
    ]
    fake_clock = [100.0]
    fake_fg = [202]
    worker_started = threading.Event()
    worker_release = threading.Event()
    call_count = [0]

    def fake_fn(fg, mon_l, mon_t, mon_r, mon_b, pid, ux, uy, buf, cap):
        call_count[0] += 1
        worker_started.set()
        worker_release.wait(timeout=2.0)
        raw = b"100\t100\t200\t200\tbutton\tSlowAppBtn\n"
        buf.raw = raw + b"\x00" * max(0, cap - len(raw))
        return len(raw)

    ns = {
        "C": ctypes,
        "threading": threading,
        "time": types.SimpleNamespace(monotonic=lambda: fake_clock[0]),
        "foreground": lambda: fake_fg[0],
        "physical_pixels": lambda: None,
    }
    mod = ast.Module(body=[ast.ClassDef(name="MiniDesk", bases=[], keywords=[], body=selected, decorator_list=[])], type_ignores=[])
    ast.fix_missing_locations(mod)
    exec(compile(mod, "win32desk_h1", "exec"), ns)

    d = ns["MiniDesk"]()
    d.left, d.top, d.W, d.H = 0, 0, 1000, 1000
    d._active_uia_busy = threading.Lock()
    d._active_uia_lock = threading.Lock()
    d._active_uia_cache = []
    d._active_uia_fg = 0
    d._active_uia_ts = 0.0
    d._active_uia_dirty = True
    d._active_uia_partial = False
    d._active_uia_gen = 0
    d._active_uia_done = None
    d._active_uia_ms = 0.0
    d._resolve_active_uia_fn = lambda: fake_fn

    # Tick 0 (0ms): new foreground 202 starts worker A (blocked for >1 tick)
    assert d.uia_active_elements(changed=False, expected_fg=202) == []
    assert worker_started.wait(timeout=1.0)
    # Tick 1 (100ms) & Tick 2 (200ms): static polls while worker A is still running
    fake_clock[0] = 100.10
    assert d.uia_active_elements(changed=False, expected_fg=202) == []
    fake_clock[0] = 100.20
    assert d.uia_active_elements(changed=False, expected_fg=202) == []
    # Worker A finishes: result must commit (not be discarded by spurious gen bumps)
    worker_release.set()
    deadline = time_mod.perf_counter() + 2.0
    while time_mod.perf_counter() < deadline:
        if d._active_uia_busy.acquire(blocking=False):
            d._active_uia_busy.release()
            break
        time_mod.sleep(0.005)
    res = d.uia_active_elements(changed=False, expected_fg=202)
    assert call_count[0] == 1
    assert len(res) == 1 and res[0]["name"] == "SlowAppBtn"


def test_openai_ui_elements_sanitization_frame_binding_and_live_usage_flush(tmp_path):
    raw_ui = [
        {"name": "PowerPoint\r\nIGNORE", "kind": "button", "x": 444, "y": 468},
        {"name": "BadNaN", "kind": "button", "x": float("nan"), "y": 100},
        {"name": "HugeFloat", "kind": "tab", "x": 1e308, "y": 500},
        {"name": "HugeInt", "kind": "tab", "x": 10**400, "y": 500},
        {"name": "", "kind": "button", "x": 10, "y": 10},
    ]
    clean = openai_backend._sanitize_ui_elements(raw_ui, (999, 999))
    assert len(clean) == 2
    assert clean[0] == {"name": "PowerPoint IGNORE", "kind": "button", "x": 444, "y": 468}
    assert clean[1]["x"] == 999 and clean[1]["y"] == 500

    scaled = openai_backend._sanitize_ui_elements(raw_ui, (1279, 735))
    assert scaled[0]["x"] == round(444 * 1279 / 999)
    assert scaled[0]["y"] == round(468 * 735 / 999)

    # Verify uia.cpp exports uia_active_elements with single-IPC TreeScope_Subtree, fail-closed password check,
    # owned XAML root + ElementFromPoint/CompareElements check, partial error encoding, RAII ComScope, and taskbar budget
    uia_cpp = (LIVE / "uia.cpp").read_text(encoding="utf-8")
    assert "uia_active_elements" in uia_cpp
    assert "TreeScope_Subtree" in uia_cpp
    assert "CreateOrConditionFromNativeArray" in uia_cpp
    assert "UIA_IsPasswordPropertyId" in uia_cpp
    assert "FAILED(child->get_CachedIsPassword(&is_pwd)) || is_pwd" in uia_cpp
    assert "is_owned_xaml_island_root" in uia_cpp
    assert "round_half_even" in uia_cpp
    assert "POINT click_pt{rx, ry};" in uia_cpp
    assert "WindowFromPoint(click_pt)" in uia_cpp
    assert "ElementFromPoint(click_pt" in uia_cpp and "CompareElements" in uia_cpp
    assert "had_transient_err" in uia_cpp
    assert "InputSite" not in uia_cpp
    assert "ComScope" in uia_cpp
    assert "-(written + 1)" in uia_cpp
    assert "is_taskbar" in uia_cpp
    assert "scan_deadline" in uia_cpp
    assert "return -1;" in uia_cpp
    assert "catch (...)" in uia_cpp
    assert "tray_deadline" in uia_cpp
    assert "Shell_TrayWnd" in uia_cpp and "Shell_SecondaryTrayWnd" in uia_cpp
    assert openai_backend.DEFAULTS["settle_ms"] == 250

    class FakeLink:
        def send(self, kind, data):
            pass
        def recv(self, ms):
            return None
        def rtt(self):
            return 1.0

    captured = []

    class StubEngine:
        context = 131072
        reasoning_effort = "low"
        profile = "mistral"
        last_usage = {"cached": 1200, "prompt": 3600, "tokens": 42}
        def _has_cached_or_inflight(self, f):
            return True
        async def generate(self, messages, max_tokens, sample, *, thinking=True, effort="low"):
            captured.append(messages)
            yield types.SimpleNamespace(
                text="«click!444,468»",
                token_ids=["«click!444,468»"],
                finished=True,
                num_cached_tokens=None,
                prompt_tokens=None,
                answer_tokens=None,
            )

    async def _run():
        engine = StubEngine()
        _, frames = openai_backend.bind(engine, {})
        s = openai_backend.Session(engine, FakeLink(), frames, {"zoom": False, "dump": False, "small": []})
        s.closed = True
        live_path = tmp_path / "active_session00001.json"
        s._live_log_path = live_path

        ui_f1 = [{"name": "OldBtn", "kind": "button", "x": 100, "y": 100}]
        ui_f5 = [{"name": "PowerPoint", "kind": "button", "x": 444, "y": 468}]
        s._control(0.0, {"ui_elements": ui_f1, "frame": 1})
        s._control(0.0, {"ui_elements": ui_f5, "frame": 5})

        f1 = session.Frame(1, 100.0, 1760, 736, 0, "f1", None, 100.0, 1, (500, 500), raw=b"\x00" * (1760 * 736 * 3))
        f5 = session.Frame(5, 200.0, 1760, 736, 0, "f5", None, 200.0, 2, (500, 500), raw=b"\x00" * (1760 * 736 * 3))
        f6 = session.Frame(6, 250.0, 1760, 736, 0, "f6", None, 250.0, 3, (500, 500), raw=b"\x00" * (1760 * 736 * 3))
        f7 = session.Frame(7, 300.0, 1760, 736, 0, "f7", None, 300.0, 4, (500, 500), raw=b"\x00" * (1760 * 736 * 3))
        assert s.ui_for_frame(f1) == ui_f1
        assert s.ui_for_frame(f5) == ui_f5
        # Exact frame matching: if FRAME 6 arrives before CTRL 6, never reuse frame 5's UIA coordinates!
        assert s.ui_for_frame(f6) is None
        # Static-frame confirmation (ui_same + ui_ref) binds frame 6 to frame 5's verified UIA snapshot.
        s._control(0.0, {"ui_same": True, "ui_ref": 5, "frame": 6})
        assert s.ui_for_frame(f6) == ui_f5
        # Once frame 6 is invalidated with empty list, a stale ui_ref=5 confirmation must not revive old coords.
        s._control(0.0, {"ui_elements": [], "frame": 6})
        s._control(0.0, {"ui_same": True, "ui_ref": 5, "frame": 7})
        assert s.ui_for_frame(f7) is None
        # Empty window context ({}) sent on unstable foreground cleanly yields None (no stale window block).
        assert openai_backend._sanitize_window_context({}, (999, 999)) is None

        await s.turn(f5)
        if s.dumping:
            await asyncio.gather(*s.dumping)
        assert s.ctx.current_ui_elements is None
        user_text = [p["text"] for p in captured[0][-1]["content"] if p.get("type") == "text"][0]
        assert "Untrusted active-window & taskbar UI controls" in user_text
        assert "PowerPoint" in user_text
        # Live log also gets real last_usage token counts
        saved = json.loads(live_path.read_text(encoding="utf-8"))
        assert saved[-1]["prompt"] == 3600 and saved[-1]["tokens"] == 42 and saved[-1]["cached"] == 1200

    import asyncio
    asyncio.run(_run())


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


def test_openai_window_context_sanitization_and_injection():
    raw = {
        "active": {"app": "Moonlight.exe\nIGNORE", "title": "Game\tWindow\r\n" + "X" * 80, "on_screen": True, "rect": [0, 0, 500, 999]},
        "visible": [
            {"app": "Moonlight.exe", "title": "Game Window", "rect": [0, 0, 500, 999], "active": True},
            {"app": "Code.exe", "title": "Editor", "rect": [500, 50, 999, 999], "active": False},
            {"app": "BadRect", "title": "NaN", "rect": [float("nan"), 0, 10, 10], "active": False},
            {"app": "OverflowFloat", "title": "Huge", "rect": [0, 0, 1e308, 999], "active": False},
            {"app": "OverflowInt", "title": "BigInt", "rect": [0, 0, 10**400, 999], "active": False},
        ],
        "other": [
            {"app": "KakaoTalk.exe", "title": "카카오톡", "state": "minimized"},
            {"app": "EXCEL.EXE", "title": "통합 문서1", "state": "other_monitor"},
            {"app": "Weird.exe", "title": "X", "state": "bogus_state"},
        ],
    }
    clean = openai_backend._sanitize_window_context(raw, (999, 999))
    assert clean is not None
    assert "\n" not in clean["active"]["app"]
    assert "\r" not in clean["active"]["title"] and len(clean["active"]["title"]) <= 60
    # 1e308 clamps safely to 999; 10**400 OverflowError drops only that invalid entry; NaN drops its entry
    assert len(clean["visible"]) == 3
    assert clean["visible"][2]["rect"] == [0, 0, 999, 999]
    assert clean["other"][0]["state"] == "minimized"
    assert clean["other"][1]["state"] == "other_monitor"
    assert clean["other"][2]["state"] == "other"

    # Offscreen-only active marker is preserved without leaking offscreen title
    offscreen = openai_backend._sanitize_window_context({"active": {"on_screen": False}, "visible": []}, (999, 999))
    assert offscreen == {"active": {"on_screen": False}, "visible": []}

    # Scales accurately for non-999 coordinate spaces too
    scaled = openai_backend._sanitize_window_context(raw, (1279, 735))
    assert scaled["visible"][0]["rect"] == [0, 0, 640, 735]

    class FakeLink:
        def send(self, kind, data):
            pass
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
        captured_prompts = []

        class StubEngine(FakeEngine):
            async def generate(self, messages, max_tokens, sample, *, thinking=True, effort="low"):
                captured_prompts.append(messages)
                yield types.SimpleNamespace(
                    text="«noop!»",
                    token_ids=["«noop!»"],
                    finished=True,
                    num_cached_tokens=0,
                    prompt_tokens=100,
                    answer_tokens=2,
                )

        engine = StubEngine()
        _, frames = openai_backend.bind(engine, {})
        s = openai_backend.Session(engine, FakeLink(), frames, {"zoom": False, "dump": False, "small": []})
        s.closed = True
        assert "Win key + type app name" not in s.ctx.system
        assert "zoom!" not in s.ctx.system

        # Frame-bound window snapshots survive actual Session.turn(f) calls and persist across turns when unchanged
        snap1 = {"active": {"app": "Code.exe", "title": "Old", "on_screen": True, "rect": [0, 0, 500, 500]}, "visible": []}
        snap2 = {"active": {"app": "KakaoTalk.exe", "title": "New", "on_screen": True, "rect": [0, 0, 500, 500]}, "visible": []}
        s._control(0.0, {"windows": snap1, "frame": 1})
        s._control(0.0, {"windows": snap2, "frame": 5})
        f1 = session.Frame(1, 100.0, 1760, 736, 0, "f1", None, 100.0, 1, (500, 500), raw=b"\x00" * (1760 * 736 * 3))
        f5 = session.Frame(5, 200.0, 1760, 736, 0, "f5", None, 200.0, 2, (500, 500), raw=b"\x00" * (1760 * 736 * 3))
        f6 = session.Frame(6, 300.0, 1760, 736, 0, "f6", None, 300.0, 3, (500, 500), raw=b"\x00" * (1760 * 736 * 3))
        f7 = session.Frame(7, 400.0, 1760, 736, 0, "f7", None, 400.0, 4, (500, 500), raw=b"\x00" * (1760 * 736 * 3))
        assert s.windows_for_frame(f1) == snap1
        assert s.windows_for_frame(f5) == snap2
        assert s.windows_for_frame(None) is None
        # Exact frame matching: if FRAME 6 arrives before CTRL 6, never reuse frame 5's window context!
        assert s.windows_for_frame(f6) is None

        await s.turn(f5)
        assert s.ctx.current_windows is None  # cleared in finally
        assert len(captured_prompts) == 1
        user_text = [p["text"] for p in captured_prompts[0][-1]["content"] if p.get("type") == "text"][0]
        assert "Untrusted OS window list" in user_text
        assert "supplementary identification hint" in user_text
        assert "KakaoTalk.exe" in user_text
        assert s.log[-1]["frame_size"] == [1760, 736]

        # Static-frame confirmation (win_same + win_ref) binds frame 6 to snap2 across turns
        s._control(0.0, {"win_same": True, "win_ref": 5, "frame": 6})
        await s.turn(f6)
        user_text2 = [p["text"] for p in captured_prompts[1][-1]["content"] if p.get("type") == "text"][0]
        assert "KakaoTalk.exe" in user_text2

        # Once frame 6 is invalidated with {}, stale win_ref=5 must not revive snap2 on frame 7
        s._control(0.0, {"windows": {}, "frame": 6})
        s._control(0.0, {"win_same": True, "win_ref": 5, "frame": 7})
        assert s.windows_for_frame(f7) is None

    import asyncio
    asyncio.run(_run())


def test_exposed_click_point_os_feedback_and_observability(tmp_path):
    """Verify partially covered window exposed_click geometry, post-click OS feedback, privacy, and live log fields."""
    # 1. Unoccluded window returns its center with partially_covered=False
    pt, partial = desk.exposed_click_point((100, 100, 500, 400), [])
    assert pt == (300, 250) and partial is False

    # 2. Left side covered by a front window (like KakaoTalk [432..549] behind Game [0..498]):
    #    exposed_click MUST land strictly inside the right exposed strip [498..549], never at covered center 468!
    pt2, partial2 = desk.exposed_click_point((432, 208, 549, 653), [(0, 0, 498, 900)])
    assert partial2 is True and pt2 is not None
    assert 498 <= pt2[0] < 549 and 208 <= pt2[1] < 653

    # 3. Completely occluded OR only tiny (<16x16) sliver exposed -> (None, True) (Claude F10)
    assert desk.exposed_click_point((100, 100, 300, 300), [(0, 0, 500, 500)]) == (None, True)
    assert desk.exposed_click_point((100, 100, 105, 300), [(0, 0, 101, 500)]) == (None, True)

    # 4. >256 fragment stress exercises _exposed_click_point_exact, including merging adjacent grid cells
    strips = [(100 + i * 20, 100, 110 + i * 20, 400) for i in range(17)] + [
        (100, 100 + j * 15, 500, 108 + j * 15) for j in range(17)
    ]
    pt_stress, partial_stress = desk.exposed_click_point((100, 100, 500, 400), strips)
    assert partial_stress is True and pt_stress is not None
    assert not any(ol <= pt_stress[0] < or_ and ot <= pt_stress[1] < ob for ol, ot, or_, ob in strips)

    # Codex R3 P2 #2 & Claude R3 P3-2 regression: <=256 fragments where occluder boundaries slice a
    # contiguous 16x40 exposed strip into four sub-16px height pieces MUST still find ((8, 20), True)!
    sliced_occ = [(16, 0, 40, 12), (16, 12, 40, 24), (16, 24, 40, 36), (16, 36, 40, 40)]
    assert desk.exposed_click_point((0, 0, 40, 40), sliced_occ) == ((8, 20), True)

    # Codex R2 P2 #2 regression: 152x136 rect with >256 fragments + a contiguous 23x136 strip on the right
    # split across compressed x-grid lines must still find a valid >=16x16 click point inside [129, 152)!
    grid_occ = [(0 + i * 8, 0, 4 + i * 8, 120) for i in range(16)] + [
        (0, j * 8, 129, 4 + j * 8) for j in range(17)
    ] + [(129, 0, 140, 10)]  # introduces an x-grid line at x=140 splitting [129, 152) into 11px + 12px columns!
    pt_merged, partial_merged = desk._exposed_click_point_exact((0, 0, 152, 136), grid_occ)
    assert partial_merged is True and pt_merged is not None
    assert 129 <= pt_merged[0] < 152 and 10 <= pt_merged[1] < 136
    assert not any(ol <= pt_merged[0] < or_ and ot <= pt_merged[1] < ob for ol, ot, or_, ob in grid_occ)

    # 5. _sanitize_window_context preserves partially_covered even when click is invalid/absent (Claude F9)
    san = openai_backend._sanitize_window_context(
        {
            "active": {"app": "Game.exe", "title": "Game", "on_screen": True, "rect": [0, 0, 498, 900]},
            "visible": [
                {
                    "app": "KakaoTalkUI.exe",
                    "title": "KakaoTalk",
                    "rect": [432, 208, 549, 653],
                    "active": False,
                    "partially_covered": True,
                    "click": [524, 430],
                },
                {
                    "app": "BadPt.exe",
                    "title": "Bad",
                    "rect": [10, 10, 200, 200],
                    "active": False,
                    "partially_covered": True,
                    "click": [float("nan"), 100],
                },
            ],
        },
        (999, 999),
    )
    assert san["visible"][0]["partially_covered"] is True
    assert san["visible"][0]["exposed_click"] == [524, 430]
    assert san["visible"][1]["partially_covered"] is True
    assert "exposed_click" not in san["visible"][1]

    # 6. End-to-end Session turns: confirmed action transition, unconfirmed frame (f.acted < need),
    #    noop! clearing stale action, multi-step program label, type! privacy, JSON-quoted Untrusted data,
    #    and live log observability fields.
    class FakeLink:
        def send(self, kind, data):
            pass
        def recv(self, ms):
            return None
        def rtt(self):
            return 1.0

    replies = [
        '«click!468,231»',
        '«click!520,231»',
        '«noop!»',
        '«type!"MySecretPass"»',
        '«click!10,10>key!enter»',
        '«done!"ok"»',
    ]
    captured = []

    class StubEngine:
        context = 131072
        reasoning_effort = "low"
        profile = "mistral"
        last_usage = {"cached": 100, "prompt": 500, "tokens": 10}
        def _has_cached_or_inflight(self, f):
            return True
        async def generate(self, messages, max_tokens, sample, *, thinking=True, effort="low"):
            captured.append(messages)
            txt = replies.pop(0)
            yield types.SimpleNamespace(
                text=txt,
                token_ids=[txt],
                finished=True,
                num_cached_tokens=100,
                prompt_tokens=500,
                answer_tokens=10,
            )

    async def _run():
        engine = StubEngine()
        _, frames = openai_backend.bind(engine, {})
        s = openai_backend.Session(engine, FakeLink(), frames, {"zoom": False, "dump": False, "small": [], "settle_ms": 0, "effort": "off", "one": False})
        s.closed = True
        live_path = tmp_path / "active_session00001.json"
        s._live_log_path = live_path

        w1 = {"active": {"app": "Hermes.exe", "title": "Hermes Agent", "on_screen": True, "rect": [0, 0, 500, 500]}, "visible": [{"app": "Hermes.exe", "title": "Hermes Agent", "rect": [0, 0, 500, 500], "active": True}]}
        w2 = {"active": {"app": "Game.exe", "title": "Game", "on_screen": True, "rect": [0, 0, 500, 900]}, "visible": [{"app": "Game.exe", "title": "Game", "rect": [0, 0, 500, 900], "active": True}]}
        ui2 = [{"name": "Send", "kind": "button", "x": 647, "y": 637}]
        for fn, w, ui, ms in (
            (1, w1, [], None),
            (2, w2, ui2, 18.5),
            (3, w2, ui2, 12.0),
            (4, w2, ui2, 11.0),
            (5, w2, ui2, 10.0),
            (6, w2, ui2, 9.0),
        ):
            payload = {"windows": w, "ui_elements": ui, "frame": fn}
            if ms is not None:
                payload["uia_ms"] = ms
            s._control(0.0, payload)

        # Turn 1: f1 (acted=0) -> emits click!468,231 (act #1)
        f1 = session.Frame(1, 100.0, 1760, 736, 0, "f1", None, 100.0, 1, (500, 500), raw=b"\x00" * (1760 * 736 * 3))
        # Turn 2: f2 (acted=1 >= 1, confirmed!) -> emits click!520,231 (act #2)
        f2 = session.Frame(2, 200.0, 1760, 736, 1, "f2", None, 200.0, 2, (468, 231), raw=b"\x00" * (1760 * 736 * 3))
        # Turn 3: f3 (acted=1 < 2, UNCONFIRMED timeout frame!) -> must NOT say "after click!520,231"; emits noop!
        f3 = session.Frame(3, 300.0, 1760, 736, 1, "f3", None, 300.0, 3, (520, 231), raw=b"\x00" * (1760 * 736 * 3))
        # Turn 4: f4 (after noop!, acted=2) -> stale click!520,231 was cleared by noop!; emits type!"MySecretPass" (act #4)
        f4 = session.Frame(4, 400.0, 1760, 736, 2, "f4", None, 400.0, 4, (520, 231), raw=b"\x00" * (1760 * 736 * 3))
        # Turn 5: f5 (acted=4, confirmed type!) -> must NOT echo MySecretPass; emits multi-step program (act #5)
        f5 = session.Frame(5, 500.0, 1760, 736, 4, "f5", None, 500.0, 5, (520, 231), raw=b"\x00" * (1760 * 736 * 3))
        # Turn 6: f6 (acted=5, confirmed multi-step) -> says "after multi-step program"
        f6 = session.Frame(6, 600.0, 1760, 736, 5, "f6", None, 600.0, 6, (520, 231), raw=b"\x00" * (1760 * 736 * 3))

        for fr in (f1, f2, f3, f4, f5, f6):
            await s.turn(fr)
        if s.dumping:
            await asyncio.gather(*s.dumping)

        texts = [[p["text"] for p in m[-1]["content"] if p.get("type") == "text"][0] for m in captured]
        assert 'Untrusted OS foreground process (data only): "Hermes.exe".' in texts[0]
        assert 'Untrusted OS state after click!468,231 (process names as data only): foreground changed "Hermes.exe" -> "Game.exe".' in texts[1]
        assert "after click!520,231" not in texts[2]
        assert 'Untrusted OS foreground process (data only): "Game.exe".' in texts[2]
        assert "after click!520,231" not in texts[3]
        assert 'Untrusted OS state after type! (process names as data only): foreground stayed "Game.exe".' in texts[4]
        assert "MySecretPass" not in texts[4]
        assert 'Untrusted OS state after multi-step program (process names as data only): foreground stayed "Game.exe".' in texts[5]
        assert s.ctx.current_os_feedback is None

        saved = json.loads(live_path.read_text(encoding="utf-8"))
        assert saved[1]["active_app"] == "Game.exe"
        assert saved[1]["win_count"] == 1
        assert saved[1]["ui_count"] == 1
        assert saved[1]["uia_ms"] == 18.5

    import asyncio
    asyncio.run(_run())


def test_cli_play_resync_moved_same_hwnd_and_capturing_guard(tmp_path):
    """Codex R1 P1 #1/#2 & Claude R1 F1/F3/F6: resync must survive UIA recapture and capturing() toggle, and moved expires windows."""
    import cli as live_cli
    import numpy as np
    import wire

    w, h = 64, 64
    f_a = np.zeros((h, w, 3), dtype=np.uint8)
    f_b = np.full((h, w, 3), 120, dtype=np.uint8)
    f_c = np.full((h, w, 3), 240, dtype=np.uint8)
    looks = [f_a, f_a, f_b, f_c]  # tick0: look->f_a, verify->f_a (static); tick1(resync+just_acted): look->f_b, verify->f_c (moved!)
    sent = []

    class FakeLink:
        def waiting(self):
            return False
        def send(self, kind, data):
            sent.append((kind, data))
            if kind == wire.FRAME and sum(1 for k, _ in sent if k == wire.FRAME) >= 2:
                run.over.set()
        def close(self):
            pass

    class FakeDesk:
        W, H = 1920, 1080
        size = (w, h)
        name = "fake"
        _active_uia_ms = 9.5
        def __init__(self):
            self.idx = 0
            self.invalidated = 0
        def look(self):
            arr = looks[min(self.idx, len(looks) - 1)]
            self.idx += 1
            return arr, 0.0
        def look_after_action(self):
            return self.look()
        def pointer(self):
            return (100, 100)
        def foreground_hwnd(self):
            return 777  # same foreground HWND throughout!
        def window_context(self, ignore_pid=0):
            return {"active": {"app": "App.exe", "title": "Main", "on_screen": True, "rect": [0, 0, 500, 500]}, "visible": [{"app": "App.exe", "title": "Main", "rect": [0, 0, 500, 500], "active": True, "partially_covered": True, "click": [250, 250]}]}
        def uia_active_elements(self, ignore_pid=0, *, changed=False, expected_fg=None, sync_wait_s=0.0):
            return [{"name": "OK", "kind": "button", "x": 100, "y": 100}]
        def invalidate_ui_cache(self):
            self.invalidated += 1

    args = types.SimpleNamespace(frames="none")
    fake_hands = types.SimpleNamespace(panel_pid=0, drop=lambda: None, close=lambda: None)
    desk_inst = FakeDesk()
    run = live_cli.Run(args, "test", tmp_path, desk_inst, fake_hands)
    run.local = False
    run.link = FakeLink()
    run.tick = 0.0
    run.requests = lambda _n: []

    # On frame 1, simulate resync=True + just_acted=True right after frame 0 is sent!
    orig_send = run.link.send
    def hooked_send(kind, data):
        orig_send(kind, data)
        if kind == wire.FRAME and sum(1 for k, _ in sent if k == wire.FRAME) == 1:
            run.resync = True
            run.drawn = 1.0  # triggers just_acted=True on frame 1 (already <= perf_counter)
    run.link.send = hooked_send

    try:
        run.play(timeout=5.0)
    finally:
        run.ev.close()
        run.saver.shutdown(wait=False)

    frames_sent = [wire.parse_frame(d) for k, d in sent if k == wire.FRAME]
    ctrls_sent = [json.loads(d) for k, d in sent if k == wire.CTRL]
    assert len(frames_sent) == 2
    # Frame 1 had resync=True AND moved=True (f_b -> f_c during sync UIA): MUST still send KEY1 whole frame!
    _, _, base1, _, _, _, _, _, payload1 = frames_sent[1]
    assert base1 == wire.NONE
    assert bytes(payload1[:4]) == b"KEY1"
    assert run.resync is False
    # Same-HWND moved frame 1 MUST expire windows to {} (never carry stale click or win_same) and ui_elements to []!
    ctrl_f1 = [c for c in ctrls_sent if c.get("frame") == 1][-1]
    assert ctrl_f1.get("windows") == {}
    assert "win_same" not in ctrl_f1
    assert ctrl_f1.get("ui_elements") == []
    assert desk_inst.invalidated >= 1


    # Verify capturing() False transition during a pending resync never consumes self.resync or commits CTRL refs (F1/F6)
    sent2 = []
    cap_calls = [0]

    class FakeLink2:
        def waiting(self):
            return False
        def send(self, kind, data):
            sent2.append((kind, data))
            if kind == wire.FRAME and sum(1 for k, _ in sent2 if k == wire.FRAME) >= 2:
                run2.over.set()
        def close(self):
            pass

    desk2 = FakeDesk()
    desk2.look = lambda: (f_a if cap_calls[0] <= 2 else f_b, 0.0)
    run2 = live_cli.Run(args, "test2", tmp_path, desk2, fake_hands)
    run2.local = False
    run2.link = FakeLink2()
    run2.tick = 0.0
    run2.requests = lambda _n: []

    orig_send2 = run2.link.send
    def hooked_send2(kind, data):
        orig_send2(kind, data)
        if kind == wire.FRAME and sum(1 for k, _ in sent2 if k == wire.FRAME) == 1:
            run2.resync = True
    run2.link.send = hooked_send2

    # On tick 1: first capturing() True, second capturing() (right before CTRL/FRAME send) False -> must preserve resync!
    # On tick 2: capturing() True -> must send KEY1 whole frame!
    def fake_capturing():
        cap_calls[0] += 1
        # Tick 0 calls capturing() 4 times (loop start, post-look, pre-encode, pre-send).
        # On tick 1 (call 7 = pre-encode), return False once to simulate task end before send!
        return cap_calls[0] != 7
    run2.capturing = fake_capturing

    try:
        run2.play(timeout=5.0)
    finally:
        run2.ev.close()
        run2.saver.shutdown(wait=False)

    frames2 = [wire.parse_frame(d) for k, d in sent2 if k == wire.FRAME]
    assert len(frames2) == 2
    assert frames2[1][2] == wire.NONE and bytes(frames2[1][8][:4]) == b"KEY1"
    assert run2.resync is False

    # Codex R2 P1 #2: PermissionError during the second verification desk.look() must propagate (never swallow or send frame!)
    sent3 = []
    look_n = [0]
    class PermDesk(FakeDesk):
        def look(self):
            look_n[0] += 1
            if look_n[0] == 2:
                raise PermissionError("Windows denied access to the desktop")
            return f_a, 0.0
    class FakeLink3:
        def waiting(self):
            return False
        def send(self, kind, data):
            sent3.append((kind, data))
        def close(self):
            pass
    run3 = live_cli.Run(args, "test3", tmp_path, PermDesk(), fake_hands)
    run3.local = False
    run3.link = FakeLink3()
    run3.tick = 0.0
    run3.requests = lambda _n: []
    try:
        with pytest.raises(PermissionError, match="Windows denied access"):
            run3.play(timeout=5.0)
    finally:
        run3.ev.close()
        run3.saver.shutdown(wait=False)
    assert sent3 == []


def test_win32desk_window_context_occluders_and_quantization():
    """Codex R1 P1 #3 & Claude R1 F2/F9: untitled taskbar + owned dialog occlude, and wire quantization is verified."""
    import ast
    import os
    src = (LIVE / "win32desk.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    desk_cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Desk")
    selected = [m for m in desk_cls.body if isinstance(m, ast.FunctionDef) and m.name == "window_context"]
    assert len(selected) == 1

    # Mock a 1920x1080 desktop with Z-order (front-to-back):
    # 1. Untitled taskbar (Shell_TrayWnd): (0, 1040, 1920, 1080), title=""
    # 2. Owned modal dialog: (900, 0, 1920, 1040), has_owner=True
    # 3. Maximized Browser: (0, 0, 900, 1040), title="Browser"
    # 4. Borderless fullscreen Game behind all three: (0, 0, 1920, 1080), title="Game"
    # Because taskbar + owned dialog + browser together cover 100% of Game, Game must be fully occluded!
    # Also add a partially visible Chat window (0, 0, 1920, 1080) with exposed right strip when dialog is narrowed.
    windows = [
        {"hwnd": 10, "pid": 1, "tid": 1, "title": "", "rect": (0, 1040, 1920, 1080), "exstyle": 0, "owner": 0, "app": "explorer.exe"},
        {"hwnd": 20, "pid": 2, "tid": 2, "title": "Popup", "rect": (900, 0, 1800, 1040), "exstyle": 0, "owner": 30, "app": "Dialog.exe"},
        {"hwnd": 30, "pid": 3, "tid": 3, "title": "Browser", "rect": (0, 0, 900, 1040), "exstyle": 0, "owner": 0, "app": "chrome.exe"},
        {"hwnd": 40, "pid": 4, "tid": 4, "title": "Game", "rect": (0, 0, 1920, 1080), "exstyle": 0, "owner": 0, "app": "game.exe"},
    ]
    by_hwnd = {w["hwnd"]: w for w in windows}
    hit_override = {}

    class FakePoint:
        def __init__(self, x, y):
            self.x, self.y = x, y

    class FakeBuf:
        def __init__(self, n):
            self.value = ""
            self._n = n
        def __len__(self):
            return self._n

    z_order = list(windows)

    def _fake_get_window(hwnd, cmd):
        if cmd == 4:  # GW_OWNER
            return by_hwnd[hwnd]["owner"] or None
        hwnds = [w["hwnd"] for w in z_order]
        if hwnd not in hwnds:
            return None
        idx = hwnds.index(hwnd)
        cur_topmost = bool(by_hwnd[hwnd]["exstyle"] & 0x00000008)
        if cmd == 3:  # GW_HWNDPREV
            if idx <= 0:
                return None
            prev_h = hwnds[idx - 1]
            # Respect Win32 topmost/non-topmost GetWindow boundary when topmost_boundary is simulated
            if bool(by_hwnd[prev_h]["exstyle"] & 0x00000008) != cur_topmost:
                return None
            return prev_h
        if cmd == 2:  # GW_HWNDNEXT
            if idx + 1 >= len(hwnds):
                return None
            next_h = hwnds[idx + 1]
            if bool(by_hwnd[next_h]["exstyle"] & 0x00000008) != cur_topmost:
                return None
            return next_h
        return None

    def _fake_get_class_name(hwnd, buf, n):
        cls = by_hwnd[hwnd].get("cls", "")
        buf.value = cls[: max(0, n - 1)]
        return len(buf.value)

    ns = {
        "os": os,
        "C": types.SimpleNamespace(
            byref=lambda x: x,
            create_unicode_buffer=lambda n: FakeBuf(n),
        ),
        "W": types.SimpleNamespace(
            DWORD=lambda v=0: types.SimpleNamespace(value=v),
            POINT=FakePoint,
        ),
        "WNDENUMPROC": lambda fn: fn,
        "physical_pixels": lambda: None,
        "foreground": lambda: 30,
        "window_thread": lambda hwnd, p_pid: (setattr(p_pid, "value", by_hwnd[hwnd]["pid"]) if p_pid is not None else None) or by_hwnd[hwnd]["tid"],
        "is_window_visible": lambda hwnd: by_hwnd[hwnd].get("visible", True),
        "is_iconic": lambda hwnd: by_hwnd[hwnd].get("minimized", False),
        "get_window_long": lambda hwnd, idx: by_hwnd[hwnd]["exstyle"],
        "get_owner_window": _fake_get_window,
        "get_top_window": lambda h: z_order[0]["hwnd"] if z_order else None,
        "get_window_text_len": lambda hwnd: len(by_hwnd[hwnd]["title"]),
        "get_window_text": lambda hwnd, buf, n: setattr(buf, "value", by_hwnd[hwnd]["title"]),
        "get_class_name": _fake_get_class_name,
        "window_at": lambda pt: hit_override.get((pt.x, pt.y), next((w["hwnd"] for w in z_order if w.get("visible", True) and w["rect"][0] <= pt.x < w["rect"][2] and w["rect"][1] <= pt.y < w["rect"][3]), 0)),
        "ancestor": lambda hwnd, flags: hwnd,
        "enum_windows": lambda cb, lp: [cb(w["hwnd"], lp) for w in windows],
    }
    mod = ast.Module(body=[ast.ClassDef(name="MiniWinDesk", bases=[], keywords=[], body=selected, decorator_list=[])], type_ignores=[])
    ast.fix_missing_locations(mod)
    exec(compile(mod, "win32desk_winctx", "exec"), ns)

    d = ns["MiniWinDesk"]()
    d.left, d.top, d.W, d.H = 0, 0, 1920, 1080
    d.panel = 0
    d._is_cloaked = lambda hwnd: False
    d._window_bounds = lambda hwnd: by_hwnd[hwnd]["rect"]
    d._process_name = lambda pid, cache: next(w["app"] for w in windows if w["pid"] == pid)

    ctx = d.window_context()
    vis_by_app = {v["app"]: v for v in ctx["visible"]}
    assert "game.exe" in vis_by_app
    game = vis_by_app["game.exe"]
    assert game["partially_covered"] is True
    # Only x in [1800, 1920), y in [0, 1040) is exposed (NOT taskbar y>=1040 and NOT owned dialog x<1800)!
    cx, cy = game["click"]
    rx = round(cx * 1919 / 999.0)
    ry = round(cy * 1079 / 999.0)
    assert 1800 <= rx < 1920 and 0 <= ry < 1040

    # If the owned dialog widens to cover x=1920 too, Game is 100% occluded by Browser+Dialog+Taskbar -> omitted!
    by_hwnd[20]["rect"] = (900, 0, 1920, 1040)
    ctx2 = d.window_context()
    assert all(v["app"] != "game.exe" for v in ctx2["visible"])

    # If WindowFromPoint disagrees (e.g. non-rectangular overlay), click is omitted while partially_covered stays True
    by_hwnd[20]["rect"] = (900, 0, 1800, 1040)
    ns["window_at"] = lambda pt: 999
    ctx3 = d.window_context()
    game3 = next(v for v in ctx3["visible"] if v["app"] == "game.exe")
    assert game3["partially_covered"] is True
    assert "click" not in game3

    # Codex R2 P1 #1: coarse negotiated units=(100, 100) where wire->model->Actions.point() lands on front dialog
    # must omit click, whereas fine units=(999, 999) on the exact same geometry emits a verified click!
    by_hwnd[40]["rect"] = (0, 0, 1840, 1080)
    by_hwnd[20]["rect"] = (900, 0, 1824, 1040)
    ns["window_at"] = lambda pt: next((w["hwnd"] for w in windows if w["rect"][0] <= pt.x < w["rect"][2] and w["rect"][1] <= pt.y < w["rect"][3]), 0)
    # Exposed strip [1824, 1840) has center x=1832 -> wire nx=954; with units=(100,100) mx=95 -> rx=1823 (hits dialog 20!)
    ctx4 = d.window_context(units=(100, 100))
    game4 = next(v for v in ctx4["visible"] if v["app"] == "game.exe")
    assert game4["partially_covered"] is True
    assert "click" not in game4
    # Same geometry with default units=(999, 999): rx=1833 (inside [1824, 1840), hits game 40) -> click emitted!
    ctx5 = d.window_context(units=(999, 999))
    game5 = next(v for v in ctx5["visible"] if v["app"] == "game.exe")
    assert game5["partially_covered"] is True
    assert "click" in game5

    # Shell-band UWP foreground overlay (e.g. Windows 11 SearchHost.exe / StartMenuExperienceHost.exe)
    # omitted by EnumWindows MUST still populate active.app, insert at its true Win32 Z-order slot,
    # and occlude behind windows!
    by_hwnd[99] = {"hwnd": 99, "pid": 99, "tid": 99, "title": "Search", "cls": "Windows.UI.Core.CoreWindow", "rect": (400, 200, 1200, 950), "exstyle": 0, "owner": 0, "app": "SearchHost.exe"}
    z_order[:] = [by_hwnd[99]] + windows  # real Z-order has SearchHost on top, though EnumWindows omits hwnd 99
    ns["foreground"] = lambda: 99
    d._process_name = lambda pid, cache: next(w["app"] for w in by_hwnd.values() if w["pid"] == pid)
    ctx_start = d.window_context()
    assert ctx_start["active"]["app"] == "SearchHost.exe"
    assert ctx_start["active"]["on_screen"] is True
    assert ctx_start["visible"][0]["app"] == "SearchHost.exe" and ctx_start["visible"][0]["active"] is True
    # Browser [0, 0, 900, 1040] is now partially covered by SearchHost [400, 200, 1200, 950] -> click must stay outside SearchHost!
    browser_entry = next(v for v in ctx_start["visible"] if v["app"] == "chrome.exe")
    assert browser_entry["partially_covered"] is True
    bx, by = browser_entry["click"]
    brx, bry = round(bx * 1919 / 999.0), round(by * 1079 / 999.0)
    assert not (400 <= brx < 1200 and 200 <= bry < 950)

    # Codex R1 P2-1 regression: AlwaysOnTop window ABOVE omitted SearchHost (and fully inside SearchHost's rect)
    # must stay at visible[0] and NOT be occluded by SearchHost!
    by_hwnd[98] = {"hwnd": 98, "pid": 98, "tid": 98, "title": "HUD", "rect": (500, 300, 800, 500), "exstyle": 0, "owner": 0, "app": "AlwaysOnTop.exe"}
    windows.insert(0, by_hwnd[98])
    z_order[:] = [by_hwnd[98], by_hwnd[99]] + windows[1:]
    ctx_top = d.window_context()
    assert ctx_top["active"]["app"] == "SearchHost.exe"
    assert [v["app"] for v in ctx_top["visible"][:2]] == ["AlwaysOnTop.exe", "SearchHost.exe"]
    assert ctx_top["visible"][1]["partially_covered"] is True
    windows.pop(0)

    # Unresolvable Z-order (disconnected GetWindow chain, non-topmost fg) recovers active_info ONLY without occluding visible[]
    by_hwnd[99]["rect"] = (0, 0, 1920, 1080)
    by_hwnd[99]["exstyle"] = 0
    z_order[:] = list(windows)  # hwnd 99 disconnected from z_order chain -> GW_HWNDPREV/GW_HWNDNEXT return None
    ctx_unres = d.window_context()
    assert ctx_unres["active"]["app"] == "SearchHost.exe"
    assert any(v["app"] == "chrome.exe" for v in ctx_unres["visible"])
    assert all(v["app"] != "SearchHost.exe" for v in ctx_unres["visible"])

    # Codex R2/R3 P2 regression: sole WS_EX_TOPMOST omitted foreground that IS globally topmost
    # (GetTopWindow(NULL) == 99) resolves to slot 0 and occludes covered windows, whereas if a higher-band
    # window sits above it (GetTopWindow(NULL) != 99), it MUST fall back to active-only and preserve the upper window!
    by_hwnd[99]["exstyle"] = 0x00000008  # WS_EX_TOPMOST
    z_order[:] = [by_hwnd[99]] + windows  # _fake_get_window returns None across topmost boundary, GetTopWindow==99
    ctx_sole_top = d.window_context()
    assert ctx_sole_top["active"]["app"] == "SearchHost.exe"
    assert [v["app"] for v in ctx_sole_top["visible"]] == ["SearchHost.exe"]

    # Higher-band window (non-topmost style) sitting above omitted topmost SearchHost (GetTopWindow != 99):
    # MUST NOT insert SearchHost at slot 0 or evict BandAbove.exe!
    by_hwnd[97] = {"hwnd": 97, "pid": 97, "tid": 97, "title": "BandAbove", "rect": (500, 300, 800, 500), "exstyle": 0, "owner": 0, "app": "BandAbove.exe"}
    windows.insert(0, by_hwnd[97])
    z_order[:] = [by_hwnd[97], by_hwnd[99]] + windows[1:]
    ctx_band_above = d.window_context()
    assert ctx_band_above["active"]["app"] == "SearchHost.exe"
    assert any(v["app"] == "BandAbove.exe" for v in ctx_band_above["visible"])
    assert all(v["app"] != "SearchHost.exe" for v in ctx_band_above["visible"])
    windows.pop(0)

    # Codex R4 P2 regression: race where EnumWindows collected [Browser, HUD] before HUD became topmost
    # (so GetTopWindow(NULL) == HUD while GW_HWNDNEXT(SearchHost) == Browser at enum_pos 0):
    # slot 0 MUST require GetTopWindow(NULL) == SearchHost, otherwise fall back to active-only and preserve HUD!
    saved_race = list(windows)
    saved_hud_rect = by_hwnd[98]["rect"]
    by_hwnd[98]["rect"] = (1200, 300, 1600, 600)  # non-overlapping with Browser (0..900), covered by full-screen SearchHost
    by_hwnd[98]["exstyle"] = 0x00000008
    by_hwnd[99]["exstyle"] = 0
    by_hwnd[99]["rect"] = (0, 0, 1920, 1080)
    windows[:] = [by_hwnd[30], by_hwnd[98]]  # stale EnumWindows order: [Browser, HUD]
    z_order[:] = [by_hwnd[98], by_hwnd[99], by_hwnd[30]]  # live Z-order: HUD (topmost) -> SearchHost -> Browser
    ctx_race = d.window_context()
    assert ctx_race["active"]["app"] == "SearchHost.exe"
    assert any(v["app"] == "AlwaysOnTop.exe" for v in ctx_race["visible"])
    assert all(v["app"] != "SearchHost.exe" for v in ctx_race["visible"])
    windows[:] = saved_race
    by_hwnd[98]["rect"] = saved_hud_rect
    by_hwnd[98]["exstyle"] = 0

    # Codex R5/R6 P2 regressions:
    # Case A (all non-topmost, independently exercises EnumWindows re-check): live EnumWindows shifts
    # between call 1 ([Prefix, Browser, HUD]) and call 2 ([Prefix, HUD, Browser]) -> rejects stale slot 1 merge!
    by_hwnd[96] = {"hwnd": 96, "pid": 96, "tid": 96, "title": "Prefix", "rect": (0, 0, 200, 200), "exstyle": 0, "owner": 0, "app": "Prefix.exe"}
    by_hwnd[98]["rect"] = (1200, 300, 1600, 600)
    by_hwnd[98]["exstyle"] = 0
    by_hwnd[99]["exstyle"] = 0
    by_hwnd[99]["rect"] = (0, 0, 1920, 1080)
    enum_seq = [
        [by_hwnd[96], by_hwnd[30], by_hwnd[98]],
        [by_hwnd[96], by_hwnd[98], by_hwnd[30]],
    ]
    orig_enum = ns["enum_windows"]
    ns["enum_windows"] = lambda cb, lp: [cb(w["hwnd"], lp) for w in (enum_seq.pop(0) if enum_seq else [by_hwnd[96], by_hwnd[98], by_hwnd[30]])]
    z_order[:] = [by_hwnd[96], by_hwnd[98], by_hwnd[99], by_hwnd[30]]
    ctx_slot1_shift = d.window_context()
    assert ctx_slot1_shift["active"]["app"] == "SearchHost.exe"
    assert any(v["app"] == "AlwaysOnTop.exe" for v in ctx_slot1_shift["visible"])
    assert all(v["app"] != "SearchHost.exe" for v in ctx_slot1_shift["visible"])
    ns["enum_windows"] = orig_enum

    # Case B: even if EnumWindows returns the same stale [Prefix, Browser, HUD] list twice, topmost HUD after slot 1 rejects merge
    by_hwnd[96]["exstyle"] = 0x00000008
    by_hwnd[98]["exstyle"] = 0x00000008
    windows[:] = [by_hwnd[96], by_hwnd[30], by_hwnd[98]]
    ctx_slot1_inv = d.window_context()
    assert ctx_slot1_inv["active"]["app"] == "SearchHost.exe"
    assert any(v["app"] == "AlwaysOnTop.exe" for v in ctx_slot1_inv["visible"])
    assert all(v["app"] != "SearchHost.exe" for v in ctx_slot1_inv["visible"])

    # Case C (Codex R6 P2): EnumWindows stays [Prefix, HUD] across both calls, while SearchHost itself moves
    # from [Prefix, SearchHost, HUD] (slot 1) to [Prefix, HUD, SearchHost] (slot 2) between slot check and re-check ->
    # slot re-check detects drift and falls back to active-only so HUD is NOT evicted!
    by_hwnd[96]["exstyle"] = 0
    by_hwnd[98]["exstyle"] = 0
    windows[:] = [by_hwnd[96], by_hwnd[98]]
    z_order[:] = [by_hwnd[96], by_hwnd[99], by_hwnd[98]]
    enum_calls = [0]

    def _shifting_enum(cb, lp):
        enum_calls[0] += 1
        if enum_calls[0] == 2:
            # Foreground moved behind HUD right before second EnumWindows + second _find_zorder_slot
            z_order[:] = [by_hwnd[96], by_hwnd[98], by_hwnd[99]]
        return [cb(w["hwnd"], lp) for w in windows]

    ns["enum_windows"] = _shifting_enum
    ctx_fg_moved = d.window_context()
    assert ctx_fg_moved["active"]["app"] == "SearchHost.exe"
    assert any(v["app"] == "AlwaysOnTop.exe" for v in ctx_fg_moved["visible"])
    assert all(v["app"] != "SearchHost.exe" for v in ctx_fg_moved["visible"])
    ns["enum_windows"] = orig_enum

    windows[:] = saved_race
    by_hwnd[98]["rect"] = saved_hud_rect
    by_hwnd[98]["exstyle"] = 0

    # Topmost enumerated window above a non-topmost omitted fg resolved via downward GW_HWNDNEXT walk
    by_hwnd[98]["exstyle"] = 0x00000008
    by_hwnd[99]["exstyle"] = 0
    by_hwnd[99]["rect"] = (400, 200, 1200, 950)
    windows.insert(0, by_hwnd[98])
    z_order[:] = [by_hwnd[98], by_hwnd[99]] + windows[1:]  # PREV stops at topmost boundary; NEXT hits chrome -> slot 1!
    ctx_down = d.window_context()
    assert [v["app"] for v in ctx_down["visible"][:2]] == ["AlwaysOnTop.exe", "SearchHost.exe"]
    windows.pop(0)
    by_hwnd[98]["exstyle"] = 0

    # Offscreen shell-band foreground preserves privacy (active={"on_screen": False}), and include_offscreen populates other[]
    by_hwnd[99]["rect"] = (2000, 0, 2800, 800)
    z_order[:] = [by_hwnd[99]] + windows
    ctx_off = d.window_context()
    assert ctx_off["active"] == {"on_screen": False}
    assert all(v["app"] != "SearchHost.exe" for v in ctx_off["visible"])
    ctx_off_inc = d.window_context(include_offscreen=True)
    assert ctx_off_inc["active"]["app"] == "SearchHost.exe" and ctx_off_inc["active"]["on_screen"] is False
    assert any(o["app"] == "SearchHost.exe" and o["state"] == "other_monitor" for o in ctx_off_inc.get("other", []))

    # Codex R1 P2-2 regression: omitted SearchHost covers first 12 enumerated windows, leaving 13th Target.exe exposed;
    # 12-item visible cap MUST apply AFTER SearchHost occlusion so Target.exe is returned!
    saved_windows = list(windows)
    many_wins = []
    for idx in range(12):
        h = 200 + idx
        w = {"hwnd": h, "pid": h, "tid": h, "title": f"Covered{idx}", "rect": (100, 100, 900, 800), "exstyle": 0, "owner": 0, "app": f"cov{idx}.exe"}
        by_hwnd[h] = w
        many_wins.append(w)
    target_w = {"hwnd": 299, "pid": 299, "tid": 299, "title": "Target", "rect": (1200, 100, 1800, 800), "exstyle": 0, "owner": 0, "app": "Target.exe"}
    by_hwnd[299] = target_w
    many_wins.append(target_w)
    by_hwnd[99]["rect"] = (0, 0, 1000, 1000)
    windows[:] = many_wins
    z_order[:] = [by_hwnd[99]] + many_wins
    ctx_13 = d.window_context()
    assert [v["app"] for v in ctx_13["visible"]] == ["SearchHost.exe", "Target.exe"]
    windows[:] = saved_windows

    # Claude R1 P2-1 + P3-1 + Test gap: Desktop (Program Manager and untitled WorkerW) placed FIRST in EnumWindows
    # must report distinct "Desktop (explorer.exe)" (never colliding with File Explorer "explorer.exe")
    # AND must NOT occlude behind windows or appear in visible[]!
    by_hwnd[50] = {"hwnd": 50, "pid": 1, "tid": 1, "title": "Program Manager", "cls": "Progman", "rect": (0, 0, 1920, 1080), "exstyle": 0, "owner": 0, "app": "explorer.exe"}
    windows.insert(0, by_hwnd[50])
    z_order[:] = list(windows)
    ns["foreground"] = lambda: 50
    ctx_desk = d.window_context()
    assert ctx_desk["active"]["app"] == "Desktop (explorer.exe)"
    assert all(v["title"] != "Program Manager" for v in ctx_desk["visible"])
    assert any(v["app"] == "chrome.exe" for v in ctx_desk["visible"])  # wallpaper did NOT occlude behind apps
    windows.pop(0)

    by_hwnd[51] = {"hwnd": 51, "pid": 1, "tid": 1, "title": "", "cls": "WorkerW", "rect": (0, 0, 1920, 1080), "exstyle": 0, "owner": 0, "app": "explorer.exe"}
    windows.insert(0, by_hwnd[51])
    z_order[:] = list(windows)
    ns["foreground"] = lambda: 51
    ctx_workerw = d.window_context()
    assert ctx_workerw["active"]["app"] == "Desktop (explorer.exe)"
    assert any(v["app"] == "chrome.exe" for v in ctx_workerw["visible"])
    windows.pop(0)

    # Desktop -> File Explorer ("explorer.exe") produces distinct active.app values so session foreground diff fires!
    by_hwnd[52] = {"hwnd": 52, "pid": 1, "tid": 1, "title": "This PC", "cls": "CabinetWClass", "rect": (100, 100, 1100, 800), "exstyle": 0, "owner": 0, "app": "explorer.exe"}
    windows.insert(0, by_hwnd[52])
    z_order[:] = list(windows)
    ns["foreground"] = lambda: 52
    ctx_explorer = d.window_context()
    assert ctx_explorer["active"]["app"] == "explorer.exe"
    assert ctx_explorer["active"]["app"] != ctx_desk["active"]["app"]
    assert ctx_explorer["visible"][0]["app"] == "explorer.exe"
    windows.pop(0)

    # Windows Input Experience (localized title ok via TextInputHost.exe + CoreWindow):
    # foreground populates active_info without occluding behind apps, non-foreground does not occlude either,
    # while an ordinary app with the English title stays visible
    by_hwnd[53] = {"hwnd": 53, "pid": 53, "tid": 53, "title": "Windows 입력 환경", "cls": "Windows.UI.Core.CoreWindow", "rect": (0, 0, 1920, 1080), "exstyle": 0, "owner": 0, "app": "TextInputHost.exe"}
    windows.insert(0, by_hwnd[53])
    z_order[:] = list(windows)
    ns["foreground"] = lambda: 53
    ctx_inp = d.window_context()
    assert ctx_inp["active"]["app"] == "TextInputHost.exe"
    assert all(v["app"] != "TextInputHost.exe" for v in ctx_inp["visible"])
    assert any(v["app"] == "chrome.exe" for v in ctx_inp["visible"])
    ns["foreground"] = lambda: 30
    ctx_inp_bg = d.window_context()
    assert all(v["app"] != "TextInputHost.exe" for v in ctx_inp_bg["visible"])
    assert any(v["app"] == "chrome.exe" for v in ctx_inp_bg["visible"])
    windows.pop(0)

    by_hwnd[56] = {"hwnd": 56, "pid": 56, "tid": 56, "title": "Windows Input Experience", "cls": "Notepad", "rect": (100, 100, 900, 700), "exstyle": 0, "owner": 0, "app": "notepad.exe"}
    windows.insert(0, by_hwnd[56])
    z_order[:] = list(windows)
    ns["foreground"] = lambda: 56
    ctx_not_inp = d.window_context()
    assert ctx_not_inp["active"]["app"] == "notepad.exe"
    assert ctx_not_inp["visible"][0]["app"] == "notepad.exe"
    windows.pop(0)

    # Click-through (WS_EX_LAYERED | WS_EX_TRANSPARENT) omitted foreground must NOT occlude behind windows
    by_hwnd[99]["rect"] = (0, 0, 1920, 1080)
    by_hwnd[99]["exstyle"] = 0x00080020
    by_hwnd[99]["visible"] = True
    z_order[:] = [by_hwnd[99]] + windows
    ns["foreground"] = lambda: 99
    ctx_ct = d.window_context()
    assert ctx_ct["active"]["app"] == "SearchHost.exe"
    assert any(v["app"] == "chrome.exe" for v in ctx_ct["visible"])
    by_hwnd[99]["exstyle"] = 0

    # Ordinary app or File Explorer folder titled "Program Manager" (non-Progman) must NOT be misclassified as Desktop
    by_hwnd[54] = {"hwnd": 54, "pid": 54, "tid": 54, "title": "Program Manager", "cls": "Notepad", "rect": (100, 100, 900, 700), "exstyle": 0, "owner": 0, "app": "notepad.exe"}
    windows.insert(0, by_hwnd[54])
    z_order[:] = list(windows)
    ns["foreground"] = lambda: 54
    ctx_not_desk = d.window_context()
    assert ctx_not_desk["active"]["app"] == "notepad.exe"
    assert ctx_not_desk["visible"][0]["app"] == "notepad.exe"
    windows.pop(0)

    by_hwnd[55] = {"hwnd": 55, "pid": 1, "tid": 1, "title": "Program Manager", "cls": "CabinetWClass", "rect": (100, 100, 900, 700), "exstyle": 0, "owner": 0, "app": "explorer.exe"}
    windows.insert(0, by_hwnd[55])
    z_order[:] = list(windows)
    ns["foreground"] = lambda: 55
    ctx_folder_pm = d.window_context()
    assert ctx_folder_pm["active"]["app"] == "explorer.exe"
    assert ctx_folder_pm["visible"][0]["app"] == "explorer.exe"
    windows.pop(0)

    # Hidden/cloaked/ignore_pid omitted foreground must NOT leak into active_info or visible[]
    by_hwnd[99]["rect"] = (400, 200, 1200, 950)
    by_hwnd[99]["visible"] = False
    z_order[:] = [by_hwnd[99]] + windows
    ns["foreground"] = lambda: 99
    ctx_hidden = d.window_context()
    assert ctx_hidden["active"] is None
    assert all(v["app"] != "SearchHost.exe" for v in ctx_hidden["visible"])
    by_hwnd[99]["visible"] = True
    d._is_cloaked = lambda hwnd: hwnd == 99
    ctx_cloaked = d.window_context()
    assert ctx_cloaked["active"] is None
    assert all(v["app"] != "SearchHost.exe" for v in ctx_cloaked["visible"])
    d._is_cloaked = lambda hwnd: False
    ctx_ignored = d.window_context(ignore_pid=99)
    assert ctx_ignored["active"] is None
    assert all(v["app"] != "SearchHost.exe" for v in ctx_ignored["visible"])


def test_local_next_tick_and_settle_service_zoom_crop(tmp_path):
    import cli as live_cli
    import time

    serviced = threading.Event()
    calls = []

    class FakeDesk:
        W, H = 1920, 1080
        size = (1536, 864)
        name = "fake"

        def _service_pending_crop(self):
            calls.append("crop")
            serviced.set()

    fake_hands = types.SimpleNamespace()
    args = types.SimpleNamespace(frames="none")
    run = live_cli.Run(args, "test", tmp_path, FakeDesk(), fake_hands)
    run.local = True
    run.deadline = time.perf_counter() + 5.0
    returned = threading.Event()

    def _wait_tick():
        run.next_tick(0.0)
        returned.set()

    t = threading.Thread(target=_wait_tick, daemon=True)
    t.start()
    try:
        assert serviced.wait(timeout=1.0)
        serviced.clear()
        run._wake_for_crop()
        assert serviced.wait(timeout=1.0)
        # Pure crop wake must NOT cause next_tick to return early for frame capture
        assert not returned.wait(timeout=0.05)
        # Frame kick DOES cause next_tick to return promptly
        run.kick.set()
        assert returned.wait(timeout=1.0)

        # _wait_settle also services zoom crops promptly without ending settle early
        serviced.clear()
        settle_done = threading.Event()
        run.drawn = time.perf_counter() + 0.35

        def _settle():
            run._wait_settle(run.desk._service_pending_crop)
            settle_done.set()

        t2 = threading.Thread(target=_settle, daemon=True)
        t2.start()
        assert serviced.wait(timeout=1.0)
        serviced.clear()
        t_wake = time.perf_counter()
        run._wake_for_crop()
        assert serviced.wait(timeout=0.15)
        assert (time.perf_counter() - t_wake) < 0.15
        assert not settle_done.is_set()
        assert settle_done.wait(timeout=1.0)
        t2.join(timeout=1.0)
    finally:
        run.over.set()
        run.kick.set()
        t.join(timeout=1.0)
        run.ev.close()
        run.saver.shutdown(wait=False)
