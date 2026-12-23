"""Preserve installation intent and remove only identifiable Saitenka files."""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

from saitenka.app.paths import entry_present

if TYPE_CHECKING:
    from collections.abc import Callable

    Confirm = Callable[[str], bool]

# extra -> a package that is importable ONLY when that extra was installed. Lets a --reinstall preserve
# what's actually present without recording the original install spec anywhere.
_EXTRA_PROBES = {
    "deinflect": "saitenka_deinflect",
    "telemetry": "opentelemetry",
    "jmdict": "jamdict",
    "images": "resvg_py",
    "layout-engine": "taffylite",
    "subtitle-geometry": "libasslite",
    "subtitle-geometry-bundle": "libasslite_bundle",
}

# The root project maps its local `deinflect/` source, so a git install carries the GPL add-on too
# (verified via dry-run).
_GIT_URL = "git+https://github.com/serjflint/saitenka.git"


def _requested_extras() -> list[str] | None:
    try:
        with (Path(sys.prefix) / "uv-receipt.toml").open("rb") as stream:
            requirements = tomllib.load(stream)["tool"]["requirements"]
        for requirement in requirements:
            if requirement["name"] == "saitenka":
                extras = requirement.get("extras", [])
                known = {*_EXTRA_PROBES, "minimal", "full", "linux-keyring"}
                if isinstance(extras, list) and all(extra in known for extra in extras):
                    return sorted(extras)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return None


def detect_extras() -> list[str]:
    """Prefer uv's original request over potentially transitive imports."""
    requested = _requested_extras()
    if requested is not None:
        return requested
    probes = _EXTRA_PROBES
    if sys.platform == "linux" and sys.version_info >= (3, 15):
        probes = {**probes, "linux-keyring": "keyring"}
    return sorted(x for x, mod in probes.items() if importlib.util.find_spec(mod) is not None)


def _reinstall_command(extras: list[str], *, source: str, ref: str | None = None) -> list[str]:
    """A ``uv tool install --reinstall`` command that keeps the given extras. ``source``:
    ``"pypi"`` → ``saitenka[extras]`` (once published); ``"github"`` → the same package pulled
    from GitHub (latest on the default branch, or a ``ref`` tag/branch), which always works and carries
    the GPL ``deinflect`` add-on from the repo's ``deinflect/`` subdirectory. Pure — unit-tested."""
    es = f"[{','.join(sorted(extras))}]" if extras else ""
    if source == "github":
        spec = f"saitenka{es} @ {_GIT_URL}{f'@{ref}' if ref else ''}"
    else:
        spec = f"saitenka{es}"
    return ["uv", "tool", "install", "--reinstall", spec]


def latest_release_tag(timeout: float = 5.0) -> str | None:
    """The newest GitHub release tag (e.g. ``v0.5.0``), or ``None`` when offline / no releases — so
    reinstall can default to the latest RELEASE rather than bleeding-edge ``main``. The release itself
    ships a packaged zip (wheel + installer); installing this tag from git builds the same source."""
    import json
    import urllib.request

    url = "https://api.github.com/repos/serjflint/saitenka/releases/latest"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            tag = json.loads(r.read()).get("tag_name")
    except (OSError, ValueError):
        return None
    return tag if isinstance(tag, str) and tag else None


def reinstall_attempts(
    extras: list[str], *, source: str = "auto", github_ref: str | None = None
) -> list[list[str]]:
    """The reinstall command(s) to try, in order, for the chosen ``source``: ``"pypi"`` / ``"github"``
    force one; ``"auto"`` (default) tries PyPI then falls back to GitHub. ``github_ref`` is the tag/branch
    the GitHub attempt targets (a resolved release tag, an explicit pin, or ``None`` = default branch) —
    it selects WHICH ref, not the source. Pure — unit-tested."""
    if source == "pypi":
        return [_reinstall_command(extras, source="pypi")]
    github = _reinstall_command(extras, source="github", ref=github_ref)
    if source == "github":
        return [github]
    return [_reinstall_command(extras, source="pypi"), github]


def update_command() -> list[str]:
    """``uv tool upgrade saitenka`` — the plain "get the latest, keep my setup" path. Unlike a bare
    ``install --reinstall`` (which *replaces* the extras set), ``upgrade`` re-resolves the recorded
    request, so extras/constraints/settings from the original install are preserved automatically —
    no ``detect_extras`` dance needed. Pure — unit-tested."""
    return ["uv", "tool", "upgrade", "saitenka"]


def resolve_uv() -> str:
    """Absolute path to the ``uv`` binary (or the bare name if not found). Resolve it in-process: a
    detached updater console — especially one spawned from a GUI/mpv launch — can start with a minimal
    PATH that no longer contains uv."""
    return shutil.which("uv") or "uv"


def handoff_script(attempts: list[list[str]], pid: int) -> str:
    """A self-deleting Windows ``.cmd`` that waits for OUR process (``pid``) to exit — releasing the
    lock on saitenka's own uv-tool venv — then runs the install command(s), trying each in order until
    one succeeds (``||``). This is the only safe way to reinstall on Windows: a running uv-tool process
    can't delete the ``Scripts`` dir its interpreter lives in (``os error 5``). Pure — unit-tested;
    the caller resolves argv[0] to an absolute uv path and spawns this detached in a new console."""
    chain = " || ".join(" ".join(f'"{arg}"' for arg in cmd) for cmd in attempts)
    return (
        "@echo off\r\n"
        "title saitenka update\r\n"
        f"echo Waiting for saitenka (PID {pid}) to exit...\r\n"
        ":wait\r\n"
        f'tasklist /fi "PID eq {pid}" 2>nul | find "{pid}" >nul '
        "&& (timeout /t 1 /nobreak >nul & goto wait)\r\n"
        "echo Updating saitenka...\r\n"
        f"{chain}\r\n"
        "echo.\r\n"
        "if errorlevel 1 (echo Update FAILED - see the output above.) "
        "else (echo Update complete.)\r\n"
        "echo Press any key to close this window.\r\n"
        "pause >nul\r\n"
        'del "%~f0"\r\n'
    )


def _owned_database(path: Path, application_id: int) -> bool:
    import sqlite3
    from contextlib import closing

    if path.is_symlink() or not path.is_file():
        return False
    # Keep sidecars with their database. An idle connection can have no sidecar.
    if any(
        entry_present(path.with_name(path.name + suffix)) for suffix in ("-wal", "-shm", "-journal")
    ):
        return False
    try:
        uri = path.absolute().as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            return conn.execute("PRAGMA application_id").fetchone()[0] == application_id
    except sqlite3.Error:
        return False


def _owned_config(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    from saitenka.app.init_wizard import CONFIG_HEADER

    try:
        with path.open("rb") as stream:
            return stream.readline(128).rstrip(b"\r\n") == CONFIG_HEADER.encode()
    except OSError:
        return False


def _owned_files(*, keep_dicts: bool) -> list[Path]:
    from saitenka_dict.schema import APPLICATION_ID as DICTIONARY_ID

    from saitenka.app.config import config_path
    from saitenka.app.crashlog import crash_dir, owned_reports
    from saitenka.app.paths import cache_dir, data_dir
    from saitenka.sqlite_pool import APPLICATION_ID

    data, cache = data_dir(), cache_dir()
    stores = [
        data / "backlog.sqlite",
        data / "sessions.sqlite",
        data / "mined.sqlite",
        cache / "render-cache.sqlite",
        cache / "mask-atlas.sqlite",
    ]
    files = [p for p in stores if _owned_database(p, APPLICATION_ID)]
    dictionary = data / "dictionaries.sqlite"
    if not keep_dicts and _owned_database(dictionary, DICTIONARY_ID):
        files.append(dictionary)
    cfg = config_path()
    if _owned_config(cfg):
        files.append(cfg)
    files.extend(owned_reports(crash_dir()))
    return files


def _protected_roots(roots: set[Path], route: Path | None) -> set[Path]:
    from saitenka.app.paths import expand

    overrides = {
        expand(value)
        for key in ("SAITENKA_HOME", "SAITENKA_DATA_DIR", "SAITENKA_CACHE_DIR")
        if (value := os.environ.get(key))
    }
    protected = {path.resolve() for path in overrides}
    protected.update(root.resolve() for root in roots if root.is_symlink() or root.is_junction())
    if route is not None:
        protected.add(route.parent.resolve())
        overrides.add(route)
    # A symlink or '..' may traverse an empty directory absent from the resolved path.
    if any(path.absolute() != path.resolve() for path in overrides):
        protected.update(root.resolve() for root in roots)
    return protected


def _protected_directory(root: Path, protected: set[Path]) -> bool:
    resolved = root.resolve()
    return any(
        resolved.is_relative_to(parent) or (parent.is_dir() and root.samefile(parent))
        for parent in protected
    )


def _prune_empty(roots: set[Path], route: Path | None, report: Callable[[str], None]) -> list[Path]:
    protected = _protected_roots(roots, route)
    removed = []
    for root in sorted(roots, key=lambda p: len(p.parts), reverse=True):
        if not root.is_dir():
            continue
        if _protected_directory(root, protected) or any(root.iterdir()):
            report(f"Retained {root} (review remaining files manually)")
        else:
            root.rmdir()
            report(f"Removed {root}")
            removed.append(root)
    return removed


def _installed_scripts(report: Callable[[str], None]) -> list[Path]:
    from saitenka.app import plugin

    scripts: list[Path] = []
    for directory in plugin.all_scripts_dirs():
        path = directory / plugin.LUA_NAME
        if not entry_present(path):
            continue
        if not plugin.is_installed_script(path):
            report(f"Unrecognized script retained: {path}")
            continue
        if not any(path.parent.samefile(other.parent) for other in scripts):
            scripts.append(path)
    return scripts


def _identity(path: Path) -> tuple[Path, int, int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return path.resolve(), info.st_dev, info.st_ino, info.st_mtime_ns


def _remove_targets(
    files: list[Path],
    scripts: list[Path],
    identities: dict[Path, tuple[Path, int, int, int] | None],
    *,
    route: Path | None,
    report: Callable[[str], None],
) -> None:
    from saitenka.app import plugin

    # A recognized file can replace another while the prompt is open.
    current = set(_owned_files(keep_dicts=route is not None))
    if (
        not current.issuperset(files)
        or any(not plugin.is_installed_script(p) for p in scripts)
        or any(_identity(p) != identity for p, identity in identities.items())
    ):
        raise OSError("Uninstall targets changed during confirmation")

    def check(path: Path) -> None:
        if _identity(path) != identities[path] or (
            route is not None and _identity(route) != identities[route]
        ):
            raise OSError("Uninstall targets changed before removal")

    for script in scripts:
        plugin.uninstall_plugin(script.parent, before_remove=check, report=report)
    for path in files:
        check(path)
        path.unlink()
        report(f"Removed {path}")


def uninstall(
    confirm: Confirm,
    *,
    keep_dicts: bool = False,
    remove_plugin: bool = True,
    report: Callable[[str], None] = print,
) -> list[Path]:
    """Remove only recognized files. Never recursively delete a configured directory."""
    from saitenka.app.config import config_path
    from saitenka.app.crashlog import crash_dir
    from saitenka.app.paths import cache_dir, config_dir, data_dir

    roots = {config_dir(), data_dir(), cache_dir(), crash_dir()}
    files = _owned_files(keep_dicts=keep_dicts)
    scripts = _installed_scripts(report) if remove_plugin else []
    route = data_dir() / "dictionaries.sqlite" if keep_dicts else None
    if route is not None and route.exists():
        files = [p for p in files if not p.samefile(route)]
        scripts = [p for p in scripts if not p.samefile(route)]
    paths = [*scripts, *files]
    watched = {*paths, *roots}
    if route is not None:
        watched.add(route)
    identities = {p: _identity(p) for p in watched}
    if not confirm(
        "Close Saitenka sessions first. Remove Saitenka files and empty app directories?\n"
        + "\n".join(map(str, [*paths, *roots]))
    ):
        return []
    _remove_targets(files, scripts, identities, route=route, report=report)
    cfg = config_path()
    if entry_present(cfg):
        report(f"Retained configuration: {cfg}")
    return paths + _prune_empty(roots, route, report)
