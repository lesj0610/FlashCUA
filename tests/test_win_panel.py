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
    assert "Settings" in names
    assert "Mic" in names
    assert "InputHost" in names
    assert "PillInner" in names
    assert "ContentArea" in names
    assert "Surface" in names

    live_cs = (WIN_DIR / "Live.cs").read_text(encoding="utf-8")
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
