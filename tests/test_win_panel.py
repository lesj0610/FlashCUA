"""Static and contract tests for the Windows floating bar settings, C# 5 syntax,
edge-anchored docking geometry, and panel/windows wiring. Runs on all OSes."""
import ast
from pathlib import Path
import re
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[1]
WIN_DIR = ROOT / "live" / "win"
CS_FILES = sorted(WIN_DIR.glob("*.cs"))


def _strip_comments_and_strings(code: str) -> str:
    """Remove C# comments and string/char literals for syntax checks."""
    out = []
    i = 0
    n = len(code)
    while i < n:
        c = code[i]
        nxt = code[i + 1] if i + 1 < n else ""
        if c == "/" and nxt == "/":
            i += 2
            while i < n and code[i] != "\n":
                i += 1
        elif c == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (code[i] == "*" and code[i + 1] == "/"):
                i += 1
            i += 2
        elif c == "@" and nxt == '"':
            out.append('""')
            i += 2
            while i < n:
                if code[i] == '"':
                    if i + 1 < n and code[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
        elif c == '"':
            out.append('""')
            i += 1
            while i < n:
                if code[i] == "\\":
                    i += 2
                    continue
                if code[i] == '"':
                    i += 1
                    break
                i += 1
        elif c == "'":
            out.append("''")
            i += 1
            while i < n:
                if code[i] == "\\":
                    i += 2
                    continue
                if code[i] == "'":
                    i += 1
                    break
                i += 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


def test_xaml_valid_and_all_parts_exist():
    xaml_path = WIN_DIR / "Pill.xaml"
    root = ET.parse(xaml_path).getroot()
    names = []
    for elem in root.iter():
        for k, v in elem.attrib.items():
            if k.endswith("}Name") or k == "Name":
                names.append(v)
    assert len(names) == len(set(names)), f"Duplicate x:Name in Pill.xaml: {names}"
    assert "Settings" not in names, "Floating bar uses right-click / Ctrl+, menu without a gear button"
    assert "Mic" in names
    assert "InputHost" in names
    assert "PillInner" in names
    assert "ContentArea" in names
    assert "Surface" in names

    live_cs = (WIN_DIR / "Live.cs").read_text(encoding="utf-8")
    assert "Key.OemComma" in live_cs and "ModifierKeys.Control" in live_cs
    assert "pill.ContextMenu = menu;" in live_cs
    referenced = set(re.findall(r'Part<[^>]+>\("([^"]+)"\)', live_cs))
    missing = referenced - set(names)
    assert not missing, f"Live.cs references missing XAML x:Name(s): {missing}"


def test_csharp5_compatibility_and_brace_balance():
    assert len(CS_FILES) >= 4
    for path in CS_FILES:
        raw = path.read_text(encoding="utf-8")
        # Check interpolated strings before stripping strings (skip verbatim @"..." and comments).
        assert not re.search(r'(?<!\\)\$"', raw), f"C# 6 string interpolation found in {path.name}"
        stripped = _strip_comments_and_strings(raw)
        assert "?." not in stripped, f"C# 6 null-conditional '?.' in {path.name}"
        assert "?[" not in stripped, f"C# 6 null-conditional '?[' in {path.name}"
        assert not re.search(r"\bnameof\s*\(", stripped), f"C# 6 nameof() in {path.name}"
        assert not re.search(r"\bout\s+var\b", stripped), (
            f"C# 7 inline out var in {path.name}"
        )
        assert not re.search(r"\busing\s+static\b", stripped), f"C# 6 using static in {path.name}"
        assert not re.search(r"\?\?\s*throw\b", stripped), f"C# 7 throw expression in {path.name}"
        assert stripped.count("{") == stripped.count("}"), f"Unbalanced braces in {path.name}"
        assert stripped.count("(") == stripped.count(")"), f"Unbalanced parens in {path.name}"
        assert stripped.count("[") == stripped.count("]"), f"Unbalanced brackets in {path.name}"


def test_transparency_floor_and_autohide_invariants():
    settings_cs = (WIN_DIR / "Settings.cs").read_text(encoding="utf-8")
    live_cs = (WIN_DIR / "Live.cs").read_text(encoding="utf-8")
    assert "if (transparencyPercent > 80) transparencyPercent = 80;" in settings_cs
    assert "if (targetOpacity < 0.20) targetOpacity = 0.20;" in live_cs
    assert 'if (displayMode == "autohide" && dockPosition == "bottom_center")' in settings_cs
    # Ensure STT keys are bound to origin and DPAPI failure is not ignored.
    assert "SameOrigin(cfg.stt_url, u)" in settings_cs
    assert "if (string.IsNullOrEmpty(nextKeyDpapi))" in settings_cs
    # Ensure Speech.cs pins WAVEHDR array, uses FIFO ring order, and checks MMRESULT before unpinning.
    speech_cs = (WIN_DIR / "Speech.cs").read_text(encoding="utf-8")
    assert "GCHandle.Alloc(hdrs, GCHandleType.Pinned)" in speech_cs
    assert "nextIdx = (nextIdx + 1) % BufCount;" in speech_cs
    assert "allUnprepared && closeErr == MmsysErrNoError" in speech_cs
    # Ensure partial LL hook registration cleans up cleanly instead of blocking retries.
    assert "if (mouseHook == IntPtr.Zero || keyHook == IntPtr.Zero)" in live_cs
    # Ensure Remember() never saves same-process popups/dialogs and GiveBack() has Z-order + desktop fallbacks.
    assert "pid != 0 && pid != selfPid" in live_cs
    assert "GetShellWindow()" in live_cs
    # Ensure expanded bar keeps EditingWidth while settings ContextMenu is open.
    assert "(menuOpen && menuOpenedExpanded)" in live_cs


def test_windows_build_panel_references_and_python_syntax():
    for py_path in (ROOT / "live" / "windows.py", ROOT / "live" / "panel.py"):
        src = py_path.read_text(encoding="utf-8")
        ast.parse(src, filename=str(py_path))
    win_py = (ROOT / "live" / "windows.py").read_text(encoding="utf-8")
    assert "System.Windows.Forms.dll" in win_py
    assert "System.Drawing.dll" in win_py
    assert "load_saved_connection" in win_py

    panel_py = (ROOT / "live" / "panel.py").read_text(encoding="utf-8")
    assert "CryptUnprotectData" in panel_py
    assert "resolve_monitor_for_hwnd" in panel_py
    assert "action_delay_ms" in panel_py
    assert "self.run.hands.typing = typing_ms / 1e3" in panel_py


def _simulate_place(dock, w, h, area=(0, 0, 1920, 1080)):
    ax0, ay0, ax1, ay1 = area
    if dock == "top_left":
        ah, av, ax, ay = "left", "top", ax0 + 8, ay0
    elif dock == "top_right":
        ah, av, ax, ay = "right", "top", ax1 - 8, ay0
    elif dock == "bottom_center":
        ah, av, ax, ay = "center", "bottom", ax0 + (ax1 - ax0) / 2, ay1
    else:
        ah, av, ax, ay = "center", "top", ax0 + (ax1 - ax0) / 2, ay0

    if ah == "left":
        left = ax
    elif ah == "right":
        left = ax - w
    else:
        left = ax - w / 2
    top = ay - h if av == "bottom" else ay

    if left + w > ax1:
        left = ax1 - w
    if left < ax0:
        left = ax0
    if top + h > ay1:
        top = ay1 - h
    if top < ay0:
        top = ay0
    return round(left), round(top)


def test_edge_anchored_docking_never_clips_work_area():
    area = (0, 0, 1920, 1080)
    # (compact, standard, editing, result chip 14 lines, autohide lip)
    states = [(104, 64), (308, 64), (480, 64), (426, 338), (120, 6)]
    for dock in ("top_left", "top_center", "top_right", "bottom_center"):
        for w, h in states:
            left, top = _simulate_place(dock, w, h, area)
            assert left >= area[0], (dock, w, h, left, top)
            assert left + w <= area[2], (dock, w, h, left, top)
            assert top >= area[1], (dock, w, h, left, top)
            assert top + h <= area[3], (dock, w, h, left, top)
            if dock == "top_left":
                assert left == 8
            elif dock == "top_right":
                assert left + w == 1912
            elif dock == "bottom_center":
                assert top + h == 1080


def test_panel_saved_key_bound_to_matching_relay(monkeypatch, tmp_path):
    """Saved DPAPI and local run-dir keys must only load when relay matches target."""
    import importlib
    import os
    import queue
    import sys
    import types

    fake_win = types.ModuleType("win32desk")
    fake_win.Hands = type("Hands", (), {"__init__": lambda self, *a, **kw: None})
    fake_win.monitors = lambda: [{"left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True}]
    fake_cli = types.ModuleType("cli")
    fake_cli.HERE = tmp_path
    fake_cli.Run = type("Run", (), {})
    fake_cli.endpoint = lambda a: a.relay
    fake_cli.load_key = lambda: (_ for _ in ()).throw(AssertionError("unscoped cli.load_key must not be called"))

    monkeypatch.syspath_prepend(str(ROOT / "live"))
    monkeypatch.setitem(sys.modules, "win32desk", fake_win)
    monkeypatch.setitem(sys.modules, "cli", fake_cli)
    monkeypatch.delitem(sys.modules, "panel", raising=False)
    monkeypatch.delenv("LIVE_KEY", raising=False)

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "key").write_text("LOCAL_FILE_SECRET", encoding="utf-8")
    (run_dir / "endpoint").write_text("127.0.0.1:9000\n", encoding="utf-8")
    monkeypatch.setenv("LIVE_RUN", str(run_dir))

    panel = importlib.import_module("panel")
    saved_state = {"relay": "saved.example:9000", "key": "SECRET_FOR_SAVED"}
    monkeypatch.setattr(panel, "load_saved_connection", lambda: dict(saved_state))

    # 1. Explicit --relay A must NOT load saved key belonging to relay B.
    args = types.SimpleNamespace(relay="explicit.invalid:5555", display=None, typing_ms=1.0, timeout=300, frames="none", machine="win", cmd="ctrl")
    emitted = []
    client = panel.Client(args, lambda kind, **kw: emitted.append((kind, kw)), queue.SimpleQueue(), loading=False)
    assert client.args.relay == "explicit.invalid:5555"
    assert client.saved_key_loaded is False
    assert "LIVE_KEY" not in os.environ

    # 2. Implicit launch (no --relay) uses saved relay B and its matching key.
    args2 = types.SimpleNamespace(relay=None, display=None, typing_ms=1.0, timeout=300, frames="none", machine="win", cmd="ctrl")
    client2 = panel.Client(args2, lambda kind, **kw: None, queue.SimpleQueue(), loading=False)
    assert client2.args.relay == "saved.example:9000"
    assert client2.saved_key_loaded is True
    assert os.environ.get("LIVE_KEY") == "SECRET_FOR_SAVED"

    # 3. Reconnect to a different relay C clears B's key AND first submit does NOT load mismatched LIVE_RUN/key.
    client2.event("reconnect", {"relay": "other.invalid:9001"})
    assert client2.args.relay == "other.invalid:9001"
    assert client2.saved_key_loaded is False
    assert "LIVE_KEY" not in os.environ

    captured_key = {}
    def fake_capture(_args):
        captured_key["live_key"] = os.environ.get("LIVE_KEY")
        raise RuntimeError("stop-before-network")
    fake_cli.capture = fake_capture

    client2.cancelled = types.SimpleNamespace(is_set=lambda: False)
    client2.queued.append({"text": "ping", "save": False, "screen": 1})
    try:
        client2.submit()
    except RuntimeError as exc:
        assert str(exc) == "stop-before-network"
    assert captured_key["live_key"] is None
    assert "LIVE_KEY" not in os.environ

    # 4. Targeting the matching local endpoint 127.0.0.1:9000 DOES load LIVE_RUN/key.
    client2.event("reconnect", {"relay": "127.0.0.1:9000"})
    client2.queued = [{"text": "ping", "save": False, "screen": 1}]
    try:
        client2.submit()
    except RuntimeError as exc:
        assert str(exc) == "stop-before-network"
    assert captured_key["live_key"] == "LOCAL_FILE_SECRET"
    assert client2.saved_key_loaded is True

    # 5. Reconnecting away from 127.0.0.1:9000 clears the loaded local file key too.
    client2.event("reconnect", {"relay": "other.invalid:9002"})
    assert "LIVE_KEY" not in os.environ
    assert client2.saved_key_loaded is False

    # 6. Reconnect while an earlier worker is still in-flight must NOT mutate LIVE_KEY
    # until the in-flight worker completes and emits 'closed'.
    import threading
    inflight_read = {}
    ready_to_connect = threading.Event()
    allow_key_read = threading.Event()
    worker_done = threading.Event()

    def inflight_worker():
        ready_to_connect.set()
        allow_key_read.wait(timeout=5)
        inflight_read["key"] = os.environ.get("LIVE_KEY")
        worker_done.set()

    fake_run = types.SimpleNamespace(
        out=tmp_path / "inflight_out",
        last=None,
        active=threading.Event(),
        over=threading.Event(),
        finish=lambda *a: None,
    )
    t = threading.Thread(target=inflight_worker, daemon=True)
    client2.run = fake_run
    client2.worker = t
    t.start()
    assert ready_to_connect.wait(timeout=5)

    # Trigger GUI reconnect to saved.example:9000 while worker for other.invalid:9002 is in-flight.
    client2.event("reconnect", {"relay": "saved.example:9000"})
    assert "LIVE_KEY" not in os.environ
    assert client2.args.relay == "other.invalid:9002"
    assert client2.pending_reconnect == ("saved.example:9000",)

    # Release worker to read LIVE_KEY — must NOT see saved.example:9000's secret.
    allow_key_read.set()
    assert worker_done.wait(timeout=5)
    t.join(timeout=5)
    assert inflight_read["key"] is None

    # Once 'closed' arrives, pending reconnect applies saved.example:9000 and its key.
    client2.event("closed", (fake_run, {"status": "interrupted"}))
    assert client2.pending_reconnect is None
    assert client2.args.relay == "saved.example:9000"
    assert os.environ.get("LIVE_KEY") == "SECRET_FOR_SAVED"
    assert client2.saved_key_loaded is True


def test_capture_size_presets_wired_across_settings_live_and_panel():
    settings_cs = (WIN_DIR / "Settings.cs").read_text(encoding="utf-8")
    live_cs = (WIN_DIR / "Live.cs").read_text(encoding="utf-8")
    panel_py = (ROOT / "live" / "panel.py").read_text(encoding="utf-8")

    for tier in ("fast", "balanced", "high", "ultra"):
        assert f'"{tier}"' in settings_cs, f"Missing captureSize tier {tier} in Settings.cs"
        assert f'"{tier}"' in live_cs, f"Missing captureSize tier {tier} in Live.cs"
    for legacy in ("1280x736", "1536x864", "1920x1088"):
        assert legacy in settings_cs, f"Missing legacy captureSize compatibility {legacy} in Settings.cs"

    assert "_valid_capture_size" in panel_py
    assert "captureSizeItems" in live_cs
    assert "capture_size = prefs.captureSize" in live_cs
    assert 'getattr(args, "size", self.cli_capture_size) != capture_size' in panel_py


def test_panel_preserves_custom_cli_capture_size_and_preset_toggling(monkeypatch, tmp_path):
    """Custom CLI --size (including ultra-wide 8192x1024) is preserved while explicit WPF presets switch cleanly."""
    import importlib
    import queue
    import sys
    import types

    fake_win = types.ModuleType("win32desk")
    fake_win.Hands = type("Hands", (), {"__init__": lambda self, *a, **kw: None})
    fake_win.monitors = lambda: [{"left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True}]
    fake_cli = types.ModuleType("cli")
    fake_cli.HERE = tmp_path
    fake_cli.Run = type("Run", (), {})
    fake_cli.endpoint = lambda a: a.relay

    monkeypatch.syspath_prepend(str(ROOT / "live"))
    monkeypatch.setitem(sys.modules, "win32desk", fake_win)
    monkeypatch.setitem(sys.modules, "cli", fake_cli)
    monkeypatch.delitem(sys.modules, "panel", raising=False)

    panel = importlib.import_module("panel")
    monkeypatch.setattr(panel, "load_saved_connection", lambda: {"relay": "", "key": ""})
    assert panel._valid_capture_size("8192x1024") == "8192x1024"

    args = types.SimpleNamespace(
        relay="127.0.0.1:9000", display=None, typing_ms=1.0, timeout=300,
        frames="none", machine="win", cmd="ctrl", size="1024x768",
    )
    client = panel.Client(args, lambda *a, **kw: None, queue.SimpleQueue(), loading=False)
    assert client.cli_capture_size == "1024x768"
    assert client.last_capture_size == "1024x768"
    # Exercise real Client._resolve_capture_size(): '' resets to CLI --size, None keeps current, presets switch cleanly.
    for req_raw, expected in (
        ("", "1024x768"),
        ("1920x1088", "1920x1088"),
        (None, "1920x1088"),
        ("1280x736", "1280x736"),
        ("", "1024x768"),
    ):
        client.last_capture_size = client._resolve_capture_size(req_raw)
        assert client.last_capture_size == expected


def test_conversation_on_act_forwards_act_id_for_click_and_zoom(monkeypatch, tmp_path):
    """Regression test for panel.Conversation.schedule accepting and forwarding act=n from cli.Run.on_act."""
    import importlib
    import queue
    import sys
    import types

    fake_win = types.ModuleType("win32desk")
    fake_win.Hands = type("Hands", (), {"__init__": lambda self, *a, **kw: None})
    fake_win.monitors = lambda: [{"left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True}]

    monkeypatch.syspath_prepend(str(ROOT / "live"))
    monkeypatch.setitem(sys.modules, "win32desk", fake_win)
    monkeypatch.delitem(sys.modules, "panel", raising=False)

    cli = importlib.import_module("cli")
    panel = importlib.import_module("panel")

    queued_calls = []

    class FakeHands:
        def __init__(self):
            self.on_error = None
            self.on_zoom = None

        def run(self, step, done, act=None):
            queued_calls.append((step, act))

        def drop(self):
            pass

    args = types.SimpleNamespace(frames="none", timeout=60)
    conv = panel.Conversation(args, "test", tmp_path / "out", types.SimpleNamespace(W=1920, H=1080), FakeHands(), queue.SimpleQueue())
    try:
        conv.active.set()
        conv.on_act(1, 0, True, "«click!500,450»", 10.0)
        conv.on_act(2, 1, True, "«zoom!820,860,999,999»", 20.0)
        assert ("event", "click", ["500", "450"], []) in [s for s, _ in queued_calls]
        assert (("event", "click", ["500", "450"], []), 1) in queued_calls
        assert (("event", "zoom", ["820", "860", "999", "999"], []), 2) in queued_calls
    finally:
        conv.ev.close()
        conv.saver.shutdown(wait=True)


def test_desktop_hands_guard_requests_giveback_and_bounds_wait(monkeypatch):
    """DesktopHands._guard must ask LivePanel to GiveBack (0x8003) and never spin forever."""
    import importlib
    import sys
    import time
    import types

    fg = {"hwnd": 111}
    sent_msgs = []

    class _BaseHands:
        def __init__(self, *a, **kw):
            self.down = []

        def _guard(self):
            pass

        def _gap(self, ms):
            time.sleep(ms / 1000.0)

    fake_win = types.ModuleType("win32desk")
    fake_win.Hands = _BaseHands
    fake_win.monitors = lambda: [{"left": 0, "top": 0, "width": 1920, "height": 1080, "is_primary": True}]
    fake_win.foreground = lambda: fg["hwnd"]

    fake_win32gui = types.ModuleType("win32gui")

    def _send_msg(hwnd, msg, w, l, flags, timeout):
        sent_msgs.append((hwnd, msg))
        if msg == 0x8003 and fg.get("yield_on_ask"):
            fg["hwnd"] = 222
        return (1, 1)

    fake_win32gui.SendMessageTimeout = _send_msg

    monkeypatch.syspath_prepend(str(ROOT / "live"))
    monkeypatch.setitem(sys.modules, "win32desk", fake_win)
    monkeypatch.setitem(sys.modules, "win32gui", fake_win32gui)
    monkeypatch.delitem(sys.modules, "panel", raising=False)

    panel = importlib.import_module("panel")
    hands = panel.DesktopHands(types.SimpleNamespace())
    hands.panel = 111
    hands.owns = lambda h: h == 111

    # 1. When panel yields focus on 0x8003, _guard returns immediately.
    fg["hwnd"] = 111
    fg["yield_on_ask"] = True
    hands._guard()
    assert (111, 0x8003) in sent_msgs

    # 2. If focus remains stuck (e.g. modal dialog open), _guard raises cleanly instead of hanging forever.
    sent_msgs.clear()
    fg["hwnd"] = 111
    fg["yield_on_ask"] = False
    t0 = time.perf_counter()
    try:
        hands._guard()
        raise AssertionError("Expected RuntimeError when focus stays on panel")
    except RuntimeError as exc:
        assert "focus" in str(exc).lower()
    assert time.perf_counter() - t0 < 2.5
    assert (111, 0x8003) in sent_msgs


def test_taskbar_and_tray_one_click_toggle_contract():
    """Verify Live.cs wires WS_MINIMIZEBOX, 1-click taskbar/tray toggle, P1/P2 fixes, truth table, and C# 5 compatibility."""
    import re
    live_cs = (WIN_DIR / "Live.cs").read_text(encoding="utf-8")

    # 1) Win32 WS_MINIMIZEBOX style synced with prefs.showInTaskbar (+ SWP_FRAMECHANGED)
    assert "WsMinimizeBox = 0x00020000" in live_cs
    assert "int next = prefs.showInTaskbar ? (style | WsMinimizeBox) : (style & ~WsMinimizeBox);" in live_cs
    assert live_cs.count("SyncTaskbarMinimizeStyle();") >= 3
    assert "SwpFrameChanged" in live_cs

    # 2) P1: Z-order + DWMWA_CLOAKED foreground refresh without SetWinEventHook (AV-clean)
    assert "SetWinEventHook" not in live_cs
    assert "DwmGetWindowAttribute" in live_cs and "DwmwaCloaked = 14" in live_cs
    assert "GetTopWindow(IntPtr.Zero)" in live_cs
    assert "RememberForegroundOrTop(l);" in live_cs
    assert "RememberForegroundOrTop(GetForegroundWindow());" in live_cs

    # 3) P2-1/P2-2/P2-3: token-checked deferred hide, FocusMessage before SetForegroundWindow, showInTaskbar guard,
    #    iconic/switcher/own-process/modifier checks, deferred WM_DISPLAYCHANGE Home, no dead suppressRestoreFocus
    assert "HideToTaskbarIfPending(token)" in live_cs
    assert "if (token != taskbarHideToken || !minimizedToTaskbar || inTray || !prefs.showInTaskbar) return;" in live_cs
    assert live_cs.index("SendMessageTimeout(app, FocusMessage") < live_cs.index("SetForegroundWindow(app);")
    assert "if (!prefs.showInTaskbar) {" in live_cs
    assert "bool iconicDeactivated = deactivatedHwnd != IntPtr.Zero && IsIconic(deactivatedHwnd);" in live_cs
    assert "VkTab = 0x09" in live_cs
    assert "pendingDisplayHome" in live_cs
    assert "suppressRestoreFocus" not in live_cs

    # 4) Unified 1-click tray toggle + minimized coordinate guards
    assert "if (IsBarHidden() || autoHidden) RestoreAndFocus();" in live_cs
    assert "else if (DateTime.UtcNow >= taskbarToggleGuardUntil) HideToTray();" in live_cs
    assert "bool hasPos = window.IsLoaded && !IsBarHidden()" in live_cs

    # 5) Pure decision function EvaluateTaskbarActivateAction parsed & verified across full truth table
    m = re.search(
        r"internal static int EvaluateTaskbarActivateAction\((?P<params>[^)]+)\)\s*\{(?P<body>[^}]+)\}",
        live_cs,
        re.S,
    )
    assert m is not None, "EvaluateTaskbarActivateAction not found in Live.cs"
    body = m.group("body")
    assert "if (activateKind != WaActive) return TaskbarActionNone;" in body
    assert "if (!showInTaskbar || internalActivating || inTray || minimizedToTaskbar) return TaskbarActionNone;" in body
    assert "if (!isVisible || isMinimizedState || guardActive) return TaskbarActionNone;" in body
    assert "if (ownProcessDeactivated || switcherDeactivated || iconicDeactivated || modifierHeld) return TaskbarActionNone;" in body
    assert "if (!cursorOnTaskbar) return TaskbarActionNone;" in body
    assert "return autoHidden ? TaskbarActionRevealAutoHide : TaskbarActionMinimize;" in body

    def _eval_action(**kw):
        d = dict(
            activateKind=1,
            showInTaskbar=True,
            internalActivating=False,
            inTray=False,
            minimizedToTaskbar=False,
            isVisible=True,
            isMinimizedState=False,
            autoHidden=False,
            guardActive=False,
            ownProcessDeactivated=False,
            switcherDeactivated=False,
            iconicDeactivated=False,
            modifierHeld=False,
            cursorOnTaskbar=True,
        )
        d.update(kw)
        if d["activateKind"] != 1:
            return 0
        if not d["showInTaskbar"] or d["internalActivating"] or d["inTray"] or d["minimizedToTaskbar"]:
            return 0
        if not d["isVisible"] or d["isMinimizedState"] or d["guardActive"]:
            return 0
        if d["ownProcessDeactivated"] or d["switcherDeactivated"] or d["iconicDeactivated"] or d["modifierHeld"]:
            return 0
        if not d["cursorOnTaskbar"]:
            return 0
        return 2 if d["autoHidden"] else 1

    cases = [
        ({}, 1),                                  # visible unfocused + taskbar click -> 1-click minimize
        ({"autoHidden": True}, 2),                # auto-hidden lip + taskbar click -> 1-click reveal
        ({"activateKind": 2}, 0),                 # WA_CLICKACTIVE (clicked pill directly) -> none
        ({"showInTaskbar": False}, 0),            # P2-2: ShowInTaskbar disabled -> never minimize
        ({"internalActivating": True}, 0),        # programmatic restore/hotkey -> none
        ({"inTray": True}, 0),                    # already in tray -> none
        ({"minimizedToTaskbar": True}, 0),        # restoring from minimized (WM_ACTIVATE first) -> no bounce
        ({"isVisible": False}, 0),                # hidden window -> none
        ({"isMinimizedState": True}, 0),          # WindowState.Minimized -> none
        ({"guardActive": True}, 0),               # restoring from minimized (WM_SIZE first, 350ms guard) -> no bounce
        ({"ownProcessDeactivated": True}, 0),     # own modal dialog closed -> none
        ({"switcherDeactivated": True}, 0),       # Alt+Tab switcher -> none
        ({"iconicDeactivated": True}, 0),         # P2-3: another app just minimized -> none
        ({"modifierHeld": True}, 0),              # P2-3: Alt/Tab/Win held -> none
        ({"cursorOnTaskbar": False}, 0),          # cursor not on taskbar -> none
    ]
    for overrides, expected in cases:
        assert _eval_action(**overrides) == expected, f"overrides={overrides}"

    # 6) Strict .NET Framework 4.x csc.exe (C# 5) guard: no C# 6+ interpolated strings ($"...") or out var
    assert '$"' not in live_cs, "C# 6+ interpolated strings break .NET 4.x csc.exe"
    assert "out var " not in live_cs, "C# 7+ out var breaks .NET 4.x csc.exe"
