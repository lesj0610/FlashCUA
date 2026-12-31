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

    def fake_fn(fg, mon_l, mon_t, mon_r, mon_b, pid, buf, cap):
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

    # 3. Worker busy + mid-query foreground switch (101 -> 202) never commits or leaks 101's list
    fake_clock[0] = 101.15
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
    fake_clock[0] = 102.00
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

    def fake_fn(fg, mon_l, mon_t, mon_r, mon_b, pid, buf, cap):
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
    # XAML-aware hit-test, and dedicated taskbar budget
    uia_cpp = (LIVE / "uia.cpp").read_text(encoding="utf-8")
    assert "uia_active_elements" in uia_cpp
    assert "TreeScope_Subtree" in uia_cpp
    assert "CreateOrConditionFromNativeArray" in uia_cpp
    assert "UIA_IsPasswordPropertyId" in uia_cpp
    assert "FAILED(child->get_CachedIsPassword(&is_pwd)) || is_pwd" in uia_cpp
    assert "WindowFromPoint(center)" in uia_cpp
    assert "GA_ROOTOWNER" in uia_cpp
    assert "is_taskbar" in uia_cpp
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

    # 3. Completely occluded -> (None, True)
    assert desk.exposed_click_point((100, 100, 300, 300), [(0, 0, 500, 500)]) == (None, True)

    # 4. >256 fragment stress exercises _exposed_click_point_exact
    strips = [(100 + i * 20, 100, 110 + i * 20, 400) for i in range(17)] + [
        (100, 100 + j * 15, 500, 108 + j * 15) for j in range(17)
    ]
    pt_stress, partial_stress = desk.exposed_click_point((100, 100, 500, 400), strips)
    assert partial_stress is True and pt_stress is not None
    assert not any(ol <= pt_stress[0] < or_ and ot <= pt_stress[1] < ob for ol, ot, or_, ob in strips)

    # 5. _sanitize_window_context preserves and scales partially_covered + click -> exposed_click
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
    assert "exposed_click" not in san["visible"][1]

    # 6. End-to-end Session turns: Turn 1 shows OS foreground process, Turn 2 shows foreground change after click,
    #    Turn 3 after type!"MySecretPass" never echoes typed text, and live log records active_app/win_count/ui_count/uia_ms.
    class FakeLink:
        def send(self, kind, data):
            pass
        def recv(self, ms):
            return None
        def rtt(self):
            return 1.0

    replies = [
        '«click!468,231»',
        '«type!"MySecretPass"»',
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
        s = openai_backend.Session(engine, FakeLink(), frames, {"zoom": False, "dump": False, "small": [], "settle_ms": 0, "effort": "off"})
        s.closed = True
        live_path = tmp_path / "active_session00001.json"
        s._live_log_path = live_path

        w1 = {"active": {"app": "Hermes.exe", "title": "Hermes Agent", "on_screen": True, "rect": [0, 0, 500, 500]}, "visible": [{"app": "Hermes.exe", "title": "Hermes Agent", "rect": [0, 0, 500, 500], "active": True}]}
        w2 = {"active": {"app": "Game.exe", "title": "Game", "on_screen": True, "rect": [0, 0, 500, 900]}, "visible": [{"app": "Game.exe", "title": "Game", "rect": [0, 0, 500, 900], "active": True}]}
        ui2 = [{"name": "Send", "kind": "button", "x": 647, "y": 637}]
        s._control(0.0, {"windows": w1, "ui_elements": [], "frame": 1})
        s._control(0.0, {"windows": w2, "ui_elements": ui2, "uia_ms": 18.5, "frame": 2})
        s._control(0.0, {"windows": w2, "ui_elements": ui2, "uia_ms": 12.0, "frame": 3})

        f1 = session.Frame(1, 100.0, 1760, 736, 0, "f1", None, 100.0, 1, (500, 500), raw=b"\x00" * (1760 * 736 * 3))
        f2 = session.Frame(2, 200.0, 1760, 736, 1, "f2", None, 200.0, 2, (468, 231), raw=b"\x00" * (1760 * 736 * 3))
        f3 = session.Frame(3, 300.0, 1760, 736, 2, "f3", None, 300.0, 3, (468, 231), raw=b"\x00" * (1760 * 736 * 3))

        await s.turn(f1)
        await s.turn(f2)
        await s.turn(f3)
        if s.dumping:
            await asyncio.gather(*s.dumping)

        t1 = [p["text"] for p in captured[0][-1]["content"] if p.get("type") == "text"][0]
        t2 = [p["text"] for p in captured[1][-1]["content"] if p.get("type") == "text"][0]
        t3 = [p["text"] for p in captured[2][-1]["content"] if p.get("type") == "text"][0]
        assert "OS foreground process: Hermes.exe." in t1
        assert "OS state after click!468,231: foreground changed Hermes.exe -> Game.exe." in t2
        assert "OS state after type!: foreground stayed Game.exe." in t3
        assert "MySecretPass" not in t3
        assert s.ctx.current_os_feedback is None

        saved = json.loads(live_path.read_text(encoding="utf-8"))
        assert saved[1]["active_app"] == "Game.exe"
        assert saved[1]["win_count"] == 1
        assert saved[1]["ui_count"] == 1
        assert saved[1]["uia_ms"] == 18.5

    import asyncio
    asyncio.run(_run())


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
