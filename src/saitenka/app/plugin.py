"""Install / uninstall the ``saitenka.lua`` mpv user-script (plugin mode).

Non-destructive: an existing ``saitenka.lua`` is backed up (timestamped) before overwrite, and
uninstall backs up before removing. The default scripts dir is ``~/.config/mpv/scripts/``; tests pass
a fake dir so the user's real mpv config is never touched.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

LUA_NAME = "saitenka.lua"

# The `local SAITENKA_BIN = '...'` line the lua declares; install_plugin rewrites its value to the
# resolved absolute path so a GUI-launched mpv (minimal PATH) can still spawn the overlay.
_BIN_LINE_RE = re.compile(r"^local SAITENKA_BIN = .*$", re.MULTILINE)

# Historical bundled scripts with the installation-specific path blanked by _bake_bin.
_LEGACY_SCRIPTS = {
    "ccc12fdf2a74b6808ce998e8d0a0d29c8cd54c0b7b303ce38053d4898d492c7f",  # 7378e523
    "fbcc4da67dff4b7f2c7468c1f3d3d16002b3fcf2c0d01f9bfdb810cadd4f82f6",  # 231c1acc
    "ce9d52bb96fa60c657678c63063f0f2055bd5d486a337f00200128d55c6f9069",  # df1dd08f
    "8a44eafb1a29f7882a32182bfdc6057ab459f2d97b092e7704ca409a96a581aa",  # bd67445c
}


def resolve_overlay_bin() -> str:
    """Absolute path to the ``saitenka`` executable, for baking into the plugin.

    A Finder/Dock-launched mpv inherits only launchd's minimal PATH (no ~/.local/bin, no Homebrew
    bin), so the bare command name wouldn't resolve.

    The console script beside the RUNNING interpreter wins over a PATH lookup, because `which` answers
    a different question: which `saitenka` this shell would start, not which one is asking. Run under
    `uv run`, PATH leads with the project's cache environment, so `install-plugin` baked that instead
    of the tool install the user had just made — and mpv then launched a copy nobody chose.
    """
    candidate = Path(sys.executable).with_name(
        "saitenka.exe" if sys.platform == "win32" else "saitenka"
    )
    if candidate.exists():
        return str(candidate)
    return shutil.which("saitenka") or "saitenka"


def _bake_bin(text: str, bin_path: str) -> str:
    """Replace the SAITENKA_BIN declaration with the resolved absolute path (lua ``[[...]]`` literal
    so spaces survive).

    The replacement is a FUNCTION, not a string: a Windows path (``C:\\Users\\…``) used as an
    ``re.sub`` replacement string would have its backslash escapes interpreted (``\\U`` → "bad escape
    \\U"), crashing install-plugin/setup. A callable inserts the value verbatim."""
    return _BIN_LINE_RE.sub(lambda _m: f"local SAITENKA_BIN = [[{bin_path}]]", text, count=1)


def _lua_source() -> Path:
    """Path to the bundled ``saitenka.lua``, resolved via importlib.resources."""
    from saitenka.assets import lua_path

    return lua_path()


def is_installed_script(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    try:
        script = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return False
    line = _BIN_LINE_RE.search(script)
    if not line or not re.fullmatch(r"local SAITENKA_BIN = \[\[(?:(?!\]\]).)*\]\]", line[0]):
        return False
    normalized = _bake_bin(script, "")
    return normalized == _bake_bin(_lua_source().read_text(encoding="utf-8"), "") or (
        hashlib.sha256(normalized.encode()).hexdigest() in _LEGACY_SCRIPTS
    )


def all_scripts_dirs() -> list[Path]:
    """Every scripts dir to install into so the plugin loads from any launcher: mpv's + mpv.net's."""
    from saitenka.app.paths import mpv_scripts_dirs

    return mpv_scripts_dirs()


def _backup(dest: Path) -> Path | None:
    """Back up ``dest`` to a sibling ``saitenka-backups/`` dir OUTSIDE the scripts folder — mpv loads
    every file directly under ``scripts/``, so a ``.bak`` left there is picked up as a broken script."""
    if not dest.exists():
        return None
    ts = time.strftime("%Y%m%d-%H%M%S")
    from saitenka.app.paths import write_backup

    return write_backup(dest, dest.parent.parent / "saitenka-backups", ts)


def install_plugin(scripts_dir: Path | None = None) -> Path:
    """Copy ``saitenka.lua`` into the mpv scripts dir(s), backing up any existing copy first. With no
    explicit ``scripts_dir`` it installs into EVERY dir from ``all_scripts_dirs`` (mpv + mpv.net on
    Windows) so the plugin loads whichever player the user launches. Returns the primary path."""
    targets = [scripts_dir] if scripts_dir is not None else all_scripts_dirs()
    from saitenka.app.paths import atomic_write_text

    lua = _bake_bin(_lua_source().read_text(encoding="utf-8"), resolve_overlay_bin())
    installed: list[Path] = []
    for d in targets:
        d.mkdir(parents=True, exist_ok=True)
        dest = d / LUA_NAME
        _backup(dest)
        # newline="\n": keep the Lua LF-only even on Windows (text-mode write would emit CRLF).
        atomic_write_text(dest, lua, newline="\n")
        installed.append(dest)
    return installed[0]


def _sync_backup(backup: Path) -> None:
    if os.name == "posix":
        # The launcher backup may live in a newly created sibling directory.
        for folder in (backup.parent, backup.parent.parent):
            dir_fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)


def uninstall_plugin(
    scripts_dir: Path | None = None,
    *,
    report: Callable[[str], None] = print,
    before_remove: Callable[[Path], None] | None = None,
) -> Path | None:
    """Remove ``saitenka.lua`` from the mpv scripts dir(s), backing each up first. Returns the first
    backup path, or None if nothing was installed anywhere."""
    targets = [scripts_dir] if scripts_dir is not None else all_scripts_dirs()
    from saitenka.app.paths import entry_present

    first_backup: Path | None = None
    for d in targets:
        dest = d / LUA_NAME
        if not entry_present(dest):
            continue
        if not is_installed_script(dest):
            report(f"Unrecognized script retained: {dest}")
            continue
        original = dest.lstat()
        backup = _backup(dest)
        if (
            backup is None
            or not os.path.samestat(dest.lstat(), original)
            or dest.read_bytes() != backup.read_bytes()
        ):
            raise OSError(f"Launcher changed during backup: {dest}")
        _sync_backup(backup)
        if before_remove is not None:
            before_remove(dest)
        dest.unlink()
        report(f"Removed {dest} (backup at {backup})")
        if first_backup is None:
            first_backup = backup
    return first_backup
