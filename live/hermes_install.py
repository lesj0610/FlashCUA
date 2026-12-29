"""Install or update the bundled native Hermes Agent plugin without git or Python."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys


PLUGIN_NAME = "flashcua"
PLUGIN_FILES = ("plugin.yaml", "__init__.py")


def bundled_plugin_dir() -> Path:
    """Locate bundled hermes_plugin/flashcua in either frozen FlashCUA.exe or repo checkout."""
    here = Path(__file__).resolve().parent
    candidates = [
        here / "hermes_plugin" / PLUGIN_NAME,
        here.parent / "hermes_plugin" / PLUGIN_NAME,
    ]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.insert(0, Path(meipass) / "hermes_plugin" / PLUGIN_NAME)
    for cand in candidates:
        if all((cand / name).is_file() for name in PLUGIN_FILES):
            return cand
    raise FileNotFoundError("Bundled Hermes plugin files not found.")


def resolve_hermes_home(explicit: str | None = None) -> Path:
    if explicit and explicit.strip():
        return Path(explicit.strip()).expanduser().resolve()
    env_home = os.getenv("HERMES_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".hermes").resolve()


def install_hermes_plugin(hermes_home: str | None = None, *, require_existing_home: bool = False) -> dict:
    """Copy bundled plugin.yaml and __init__.py into <HERMES_HOME>/plugins/flashcua/."""
    src = bundled_plugin_dir()
    home = resolve_hermes_home(hermes_home)
    if require_existing_home and not home.is_dir():
        return {
            "ok": False,
            "installed": False,
            "hermes_home": str(home),
            "target": str(home / "plugins" / PLUGIN_NAME),
            "message": f"Hermes home not found at {home}",
        }
    target = home / "plugins" / PLUGIN_NAME
    target.mkdir(parents=True, exist_ok=True)
    for name in PLUGIN_FILES:
        src_file = src / name
        dst_file = target / name
        tmp_file = target / f".{name}.tmp"
        shutil.copyfile(src_file, tmp_file)
        os.replace(tmp_file, dst_file)
    return {
        "ok": True,
        "installed": True,
        "hermes_home": str(home),
        "target": str(target),
        "message": f"Installed FlashCUA Hermes plugin to {target}",
    }


def is_hermes_plugin_installed(hermes_home: str | None = None) -> tuple[bool, Path]:
    home = resolve_hermes_home(hermes_home)
    target = home / "plugins" / PLUGIN_NAME
    ok = all((target / name).is_file() for name in PLUGIN_FILES)
    return ok, target
