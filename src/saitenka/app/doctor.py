"""``saitenka doctor`` — read-only health check.

Mirrors the ✓/!/✗ inventory style of ``install/doctor-*.sh`` and the SubMiner doctors, but for the
overlay's own runtime: mpv ≥ 0.37 (overlay-add BGRA), ffmpeg + aac encoder, the config parses, every
configured dict/freq/pitch zip exists, the SQLite dict cache is built, fonts load, AnkiConnect is
reachable (+ the mine deck/model exist), the interpreter is free-threaded with the GIL actually off,
and — socket coexistence — whether ``mpv.conf`` sets ``input-ipc-server`` and which other tools are
known to share it. If plugin mode is installed, it checks the ``saitenka.lua`` user-script spawns the
correct ``attach`` subcommand (not a stale ``--attach``) and matches this build; when jimaku is
enabled it checks an API key resolves (and warns if it's only in a GUI-invisible env var). It WARNS,
never modifies. ``--json`` for tooling. A "recent errors" section tails the rotating error log.

Every check is a pure function returning a :class:`Check`, so the whole thing is mockable and
hermetic in tests (no network, no real files).
"""

from __future__ import annotations

import importlib
import json
import re
import subprocess
import sys
import sysconfig
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from saitenka.app.anki import ANKI_DOWN_ERRORS
from saitenka.app.config import config_path, load_config
from saitenka.app.paths import cache_dir

if TYPE_CHECKING:
    from collections.abc import Iterable

# A closed set — the type-checker now rejects a typo'd status literal at every Check(...) call site,
# and VALID_STATUSES is the runtime SSOT `Report.counts` buckets by (so a status outside the set can't
# silently vanish from the tally and erode `exit_code`, which keys off `counts["fail"]`).
Status = Literal["ok", "warn", "fail"]
VALID_STATUSES: tuple[Status, ...] = ("ok", "warn", "fail")

LOG_PATH = cache_dir() / "overlay.log"
ANKI_HOST = "http://127.0.0.1:8765"
MPV_MIN = (0, 37)  # overlay-add BGRA landed in 0.37

# Known consumers of an mpv input-ipc-server socket — flagged for the coexistence story so the user
# knows we JOIN a shared socket rather than fight over it (the SubMiner-vs-animecards Windows bug).
KNOWN_SOCKETS = {
    "/tmp/subminer-socket": "SubMiner",  # noqa: S108  # third-party tool socket path we DETECT, not one we create
    "/tmp/mpv-socket": "animecards",  # noqa: S108  # third-party tool socket path we DETECT, not one we create
    "/tmp/mpvsocket": "mpv_websocket",  # noqa: S108  # third-party tool socket path we DETECT, not one we create
}


@dataclass(frozen=True)
class Check:
    name: str
    status: Status
    detail: str
    info: bool = False  # a passing, purely-informational line — hidden in the default view (kept in
    # `--json` and shown with `doctor --verbose`), so a healthy run isn't a wall of green noise.


@dataclass
class Report:
    checks: list[Check]

    @property
    def counts(self) -> dict[str, int]:
        out: dict[str, int] = dict.fromkeys(VALID_STATUSES, 0)
        for c in self.checks:
            out[c.status] += 1  # c.status is a closed Literal — always a real bucket
        return out

    @property
    def exit_code(self) -> int:
        return 1 if self.counts["fail"] else 0

    def to_json(self) -> dict:
        return {
            "checks": [
                {"name": c.name, "status": c.status, "detail": c.detail, "info": c.info}
                for c in self.checks
            ],
            "summary": self.counts,
        }


# --- low-level helpers (mock points) ---------------------------------------------------------


def _run(*args: str) -> str:
    """Run a command, returning combined stdout (best-effort; '' on failure)."""
    try:
        out = subprocess.run(
            args, capture_output=True, text=True, encoding="utf-8", timeout=10, check=False
        )
        return (out.stdout or "") + (out.stderr or "")
    except (OSError, subprocess.SubprocessError):
        return ""


def _anki_call(action: str, **params):
    """doctor's AnkiConnect probe — fast-fail (short timeout, no retry) via the single client (SSOT).
    Raises from :data:`~saitenka.app.anki.ANKI_DOWN_ERRORS`; callers catch that and warn."""
    from saitenka.app.anki import Anki

    return Anki()._call(action, timeout=5, attempts=1, **params)


def _mpv_conf_path() -> Path:
    """The mpv.conf that exists (checking mpv's own dir then mpv.net's), else mpv's default. Mirrors
    mpv's own resolution so the Windows checks look at %APPDATA%\\mpv, not ~/.config/mpv."""
    from saitenka.app.paths import mpv_conf_paths

    candidates = mpv_conf_paths()
    for p in candidates:
        if p.exists():
            return p
    return candidates[0]


# --- individual checks -----------------------------------------------------------------------


def check_mpv() -> Check:
    from saitenka.mpvio.discover import find_mpv

    # Resolve like `run` does (config mpv_path → $SAITENKA_MPV_PATH → PATH → known dirs / mpv.net), so
    # doctor doesn't cry "not found" for a perfectly usable off-PATH mpv (the Windows norm).
    mpv = find_mpv(load_config().get("mpv_path"))
    if not mpv:
        return Check(
            "mpv",
            "fail",
            "mpv not found (needed to play + composite the overlay) — install it, or set `mpv_path` "
            "in overlay.toml / $SAITENKA_MPV_PATH",
        )
    out = _run(mpv, "--version")
    m = re.search(r"mpv\s+v?(\d+)\.(\d+)", out)
    if not m:
        # mpv.net reports its own version string; if it responded at all, treat as present.
        detail = f"mpv.net ({mpv})" if "mpvnet" in Path(mpv).name.lower() else f"present ({mpv})"
        return Check("mpv", "warn", f"mpv version unparseable — {detail}")
    ver = (int(m.group(1)), int(m.group(2)))
    vs = f"{ver[0]}.{ver[1]}"
    label = "mpv.net" if "mpvnet" in Path(mpv).name.lower() else "mpv"
    if ver < MPV_MIN:
        return Check("mpv", "fail", f"{label} {vs} too old — need ≥ 0.37 for overlay-add BGRA")
    return Check("mpv", "ok", f"{label} {vs} ({mpv})")


def check_ffmpeg() -> Check:
    from saitenka.mpvio.discover import find_tool

    ffmpeg = find_tool("ffmpeg")
    if not ffmpeg:
        return Check(
            "ffmpeg", "fail", "ffmpeg not found on PATH (needed for mined-clip audio/frames)"
        )
    out = _run(ffmpeg, "-hide_banner", "-encoders")
    if not re.search(r"^\s*\S*\s+aac\b", out, re.MULTILINE):
        return Check(
            "ffmpeg", "warn", "ffmpeg present but no aac encoder — mined SentenceAudio won't encode"
        )
    # Opt-in [mine].animated_screenshot prefers WebP but falls back to GIF (native to every ffmpeg), so
    # animation works even without libwebp — informational, never a warning.
    if any(e in out for e in ("libwebp_anim", "libwebp")):
        anim = " + animated webp"
    elif re.search(r"^\s*\S*\s+gif\b", out, re.MULTILINE):
        anim = " + animated gif (no libwebp — WebP clips unavailable, GIF used)"
    else:
        anim = " (no webp/gif encoder — animated screenshots stay still)"
    return Check("ffmpeg", "ok", "ffmpeg + aac" + anim)


_RESYNC_ALIGNERS = ("alass", "alass-cli")


def check_resync() -> Check:
    """The subtitle-resync toolchain (auto-sync of fetched subs + ``Ctrl+Shift+T``). Resolves
    ffprobe/ffmpeg the way a GUI-launched attach does — ``find_tool`` + a ``-version`` health-probe,
    NOT bare ``shutil.which`` on the shell PATH — because a present-but-crashing ffprobe (dangling
    dylib → SIGABRT) is exactly what read "ok" while every resync silently fell back to a failing audio
    VAD (#100). Warn-level: resync is optional; without a working ffprobe/ffmpeg it loses the embedded-
    sub reference and degrades to audio VAD, and without an aligner it can't run at all."""
    from saitenka.mpvio.discover import find_healthy_tool, find_tool

    degraded = []
    for name in ("ffprobe", "ffmpeg"):
        path, healthy = find_healthy_tool(name)
        if path is None:
            degraded.append(f"{name} not found")
        elif not healthy:
            degraded.append(f"{name} present but crashes on `-version` ({path})")
    aligner = next((b for b in _RESYNC_ALIGNERS if find_tool(b)), None)
    if aligner is None and find_tool("uvx") is None:
        return Check(
            "resync",
            "warn",
            "no subtitle aligner — install alass (`brew install alass`) or ensure `uvx` is on PATH "
            "for the ffsubsync fallback; auto-sync and Ctrl+Shift+T re-sync won't run",
        )
    tool = aligner or "uvx ffsubsync"
    if degraded:
        return Check(
            "resync",
            "warn",
            f"resync aligner is {tool}, but the embedded-reference extractor is degraded: "
            + "; ".join(degraded)
            + " — resync falls back to audio VAD (unreliable on some encodes; the #100 signature)",
        )
    return Check("resync", "ok", f"resync ready — {tool} + ffprobe/ffmpeg embedded reference")


def check_config() -> Check:
    p = config_path()
    if not p.exists():
        return Check("config", "warn", f"no config at {p} — run `saitenka init`")
    try:
        with p.open("rb") as stream:
            tomllib.load(stream)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        return Check(
            "config",
            "fail",
            f"config parse error: {e}; Windows pipe paths are safest as single-quoted TOML, "
            r"for example mpv_socket = '\\.\pipe\mpvsocket'",
        )
    return Check("config", "ok", f"config parses ({p})")


def _no_db_checks(db_file, *, any_configured: bool) -> list[Check]:
    if any_configured:
        return [
            Check(
                "dict-db",
                "fail",
                "config lists dictionaries but none are imported yet — run "
                f"`saitenka import <dir-with-zips>` (no DB at {db_file})",
            )
        ]
    if _jmdict_available():
        return [Check("dict-db", "warn", "no dictionaries imported (JMdict fallback only)")]
    return [
        Check(
            "dict-db",
            "warn",
            "no dictionaries imported and no JMdict fallback installed — tooltips and mined cards "
            "will have no glosses. Import Yomitan dicts (`saitenka import <dir>`), or add "
            "the fallback: reinstall with the `jmdict` extra.",
        )
    ]


def _title_checks(configured: dict[str, list[str]], imported: dict) -> list[Check]:
    """One check per configured title. A resolved title is an ``info`` line (the full itemised list,
    shown only with --verbose); a title the config references but the DB lacks is a hard failure."""
    checks: list[Check] = []
    for kind, titles in configured.items():
        for title in titles:
            if title in imported:
                checks.append(Check(kind, "ok", f"{kind}: {title}", info=True))
            else:
                checks.append(
                    Check(
                        kind,
                        "fail",
                        f"{kind} not imported: {title!r} — run `saitenka import <dir>`",
                    )
                )
    return checks


def check_dict_db() -> list[Check]:
    """Report the consolidated dictionary DB: which dictionaries are imported, and whether every title
    the config references actually resolves (dictionaries are imported once by ``saitenka
    import`` — a configured-but-unimported title is a clear failure, not a silent empty lookup)."""
    from saitenka.app.dictdb import DictionaryDb, db_path

    cfg = load_config()
    configured = {kind: list(cfg.get(kind) or []) for kind in ("dicts", "freq", "pitch")}
    any_configured = any(configured.values())
    db_file = db_path()

    if not db_file.exists():
        return _no_db_checks(db_file, any_configured=any_configured)

    db = DictionaryDb.open()
    imported = {
        r.title: r for r in db.list_dictionaries() if r.import_order >= 0
    }  # hide system dicts
    n = {kind: sum(1 for t in titles if t in imported) for kind, titles in configured.items()}
    checks = [
        Check("dict-db", "ok", f"dicts: {n['dicts']} · freq: {n['freq']} · pitch: {n['pitch']}"),
        Check("dict-db", "ok", f"{len(imported)} imported in {db_file}", info=True),
    ]
    checks += _title_checks(configured, imported)
    # Per-dict row counts (info tier — --verbose/--json only). Surfaces a dict-kind dictionary with
    # entries but tags=0: a sidecar-era import that never populated the tags table (re-import fixes it).
    for d in db.stats().dicts:
        nums = " ".join(
            f"{k}={d.counts[k]}"
            for k in ("entries", "keys", "kanji", "term_meta", "tags")
            if d.counts[k]
        )
        checks.append(Check("dict-db", "ok", f"{d.row.kind}: {d.row.title} — {nums}", info=True))
    return checks


def _profile_dict_misses(db, cfg: dict, override: str | None) -> list[str]:
    """Scoped dict/freq/pitch TITLES of a profile that aren't imported in ``db`` — the classic
    "profile points at a dictionary I never imported" failure, invisible until a hover finds nothing."""
    from saitenka.app.profiles import scope_config

    scoped = scope_config(cfg, override=override)
    misses: list[str] = []
    for kind in ("dicts", "freq", "pitch"):
        titles = scoped.get(kind) or []
        if titles:
            _rows, miss = db.resolve(titles)
            misses.extend(miss)
    return misses


def _check_one_profile(label: str, resolve_cfg: dict, override: str | None, db, cfg: dict) -> Check:
    """One profile's health as a single :class:`Check`: resolution (language codes) → tokenizer
    registered → its scoped dict titles imported. Split out of :func:`check_profiles` so the loop just
    collects these (keeps each piece under the complexity watermark)."""
    from saitenka_tokenize.registry import get_tokenizer

    from saitenka.app.profiles import resolve_profile

    try:
        profile = resolve_profile(resolve_cfg, override=override)
    except ValueError as e:
        return Check("profile", "fail", f"{label}: {e}")
    try:
        get_tokenizer(profile.tokenizer)
    except ValueError:
        return Check("profile", "fail", f"{label}: tokenizer {profile.tokenizer!r} not registered")
    ident = f"{profile.langs.main}→{profile.langs.second} [{profile.tokenizer}]"
    misses = _profile_dict_misses(db, cfg, override) if db is not None else []
    if misses:
        return Check(
            "profile", "warn", f"{label} ({ident}): dict title(s) not imported: {', '.join(misses)}"
        )
    return Check("profile", "ok", f"{label}: {ident}", info=True)


def _open_dict_db_or_none():
    """The dict DB for the title-resolution sub-check, or ``None`` when it can't open (then that
    sub-check is skipped rather than failing the whole doctor run)."""
    try:
        from saitenka.app.dictdb import DictionaryDb

        return DictionaryDb.open()
    except Exception:  # noqa: BLE001 — no DB just means we skip title resolution
        return None


def check_profiles() -> list[Check]:
    """Validate every configured reading profile (#254 W5): its tokenizer is registered, its language
    codes are well-formed, and its scoped dictionary titles are actually imported — plus a dangling
    ``active_profile`` selector. A single-profile (JP default) config yields one info line."""
    from saitenka.app.profiles import profile_exists, profile_names

    cfg = load_config()
    named = profile_names(cfg)
    active = cfg.get("active_profile")
    checks: list[Check] = []
    if not profile_exists(cfg, active):
        checks.append(
            Check(
                "profile",
                "warn",
                f"active_profile={active!r} names no [profiles.*] — mining disabled",
            )
        )
    if not named and not isinstance(cfg.get("profile"), dict):
        return checks or [
            Check("profile", "ok", "single default profile (jp→en, unidic)", info=True)
        ]

    db = _open_dict_db_or_none()
    # The base default (resolved without active_profile) then each named overlay — the switcher's cycle.
    base_cfg = {k: v for k, v in cfg.items() if k != "active_profile"}
    targets = [("default", base_cfg, None), *((n, cfg, n) for n in named)]
    checks.extend(_check_one_profile(lbl, rcfg, ov, db, cfg) for lbl, rcfg, ov in targets)
    return checks


def _jmdict_available() -> bool:
    """True when the optional JMdict fallback (jamdict + its database) is importable."""
    import importlib.util

    return all(importlib.util.find_spec(m) is not None for m in ("jamdict", "jamdict_data"))


def check_legacy_files() -> Check:
    """Warn (informational) when pre-consolidation leftovers exist: the old per-zip SQLite cache and the
    copied dictionary zips. The single ``dictionaries.sqlite`` no longer needs them, so they're safe to
    delete — but nothing is removed automatically."""
    from saitenka.app.paths import legacy_dict_artifacts

    arts = legacy_dict_artifacts()
    if not arts:
        return Check("legacy-files", "ok", "no pre-consolidation dictionary files to clean up")
    total = sum(b for _, _, b in arts)
    where = "; ".join(f"{d} ({n} files, {b / 1e6:.0f} MB)" for d, n, b in arts)
    return Check(
        "legacy-files",
        "warn",
        f"{total / 1e6:.0f} MB of pre-consolidation files are unused and safe to delete: {where}",
    )


def check_sub_auto() -> Check:
    """mpv's ``sub-auto=all`` loads EVERY text file in the video's folder as a subtitle (junk
    externals the overlay may read). ``fuzzy``/``exact`` are safe."""
    p = _mpv_conf_path()
    if not p.exists():
        return Check("sub-auto", "ok", "no mpv.conf — mpv default sub-auto=exact", info=True)
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError as e:  # pragma: no cover
        return Check("sub-auto", "warn", f"couldn't read {p}: {e}")
    m = re.search(r"^\s*sub-auto\s*=\s*(\S+)", text, re.MULTILINE)
    val = m.group(1) if m else "exact"
    if val == "all":
        return Check(
            "sub-auto",
            "warn",
            "mpv.conf sub-auto=all loads every text file in the folder as a subtitle — set "
            "sub-auto=fuzzy (or exact) so the overlay doesn't pick up junk externals",
        )
    return Check("sub-auto", "ok", f"mpv.conf sub-auto={val}", info=True)


_LIST_OPTIONS = frozenset({"sub-ass-style-overrides"})
#: Old spellings mpv still accepts for an option the gate reads.
_ALIASES = {"sub-ass-force-style": "sub-ass-style-overrides"}


def _mpv_conf_value(raw: str) -> str:
    """One option value the way mpv's config parser reads it: quoted, `%N%`-quoted, or bare."""
    raw = raw.strip()
    if raw[:1] in {'"', "'"}:
        end = raw.find(raw[0], 1)
        return raw[1:end] if end > 0 else raw[1:]
    if raw.startswith("%"):
        length, _, rest = raw[1:].partition("%")
        if length.isdigit():
            return rest[: int(length)]
    return raw.partition("#")[0].strip()


def _mpv_conf_entry(line: str) -> tuple[str, str] | None:
    """`(option, value)` for one config line; a bare flag is `yes`, a `no-` flag is `no`."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if "=" not in line.partition("#")[0]:
        name = line.partition("#")[0].strip().removeprefix("--")
        return (name.removeprefix("no-"), "no") if name.startswith("no-") else (name, "yes")
    name, _separator, raw = line.partition("=")
    name = name.strip().removeprefix("--")
    for suffix in ("", "-append", "-clr"):
        base = name.removesuffix(suffix) if suffix else name
        if (suffix == "" or name.endswith(suffix)) and base in _ALIASES:
            return _ALIASES[base] + suffix, _mpv_conf_value(raw)
    return name, _mpv_conf_value(raw)


def _mpv_conf_top_level(path: Path) -> list[tuple[str, str]]:
    """`(option, value)` in order, outside profiles — mpv.conf's top level and `[default]`."""
    entries: list[tuple[str, str]] = []
    active = True
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            # `[]` names the default profile too (`m_config_add_profile`).
            # Not stripped: mpv reads `[ default ]` as a profile named " default ".
            active = stripped[1:].partition("]")[0] in {"", "default"}
        elif active and (entry := _mpv_conf_entry(line)) is not None:
            entries.append(entry)
    return entries


def _mpv_conf_options(path: Path, names: Iterable[str]) -> dict[str, str | list[str]]:
    """The named options mpv.conf sets outside profiles, last one winning; lists appended."""
    wanted = set(names)
    options: dict[str, str | list[str]] = {}
    for name, value in _mpv_conf_top_level(path):
        base = name.removesuffix("-append").removesuffix("-clr")
        if base not in wanted:
            continue
        if name.endswith("-clr"):
            options.pop(base, None)
            continue
        if base not in _LIST_OPTIONS:
            options[base] = value
            continue
        items = [item for item in value.split(",") if item]
        previous = options.get(base, [])
        options[base] = (
            [*previous, *items] if name != base and isinstance(previous, list) else items
        )
    return options


def _typed(value: str | list[str]) -> object:
    if isinstance(value, list) or value not in {"yes", "no"}:
        try:
            return float(value) if isinstance(value, str) else value
        except ValueError:
            return value
    return value == "yes"


def check_subtitle_options() -> Check:
    """Name an mpv.conf subtitle setting that native-visible mode refuses.

    Neither `run` nor `attach` overrides mpv's subtitle settings, so a refused one costs hover — and
    for some, the colored track — with only a toast to say so at runtime.
    """
    from saitenka.app import colored_subs
    from saitenka.app.config import subtitle_geometry_options
    from saitenka.app.native_subtitles import (
        MPV_DEFAULT_RENDER_SETTINGS,
        unsupported_render_settings,
    )

    try:
        options = subtitle_geometry_options(load_config())
    except (TypeError, ValueError):
        return Check("subtitle-options", "ok", "subtitle geometry config invalid", info=True)
    path = _mpv_conf_path()
    if not options.native_visible or options.source == "mpv" or not path.exists():
        return Check("subtitle-options", "ok", "no mpv subtitle settings to check", info=True)
    written = _mpv_conf_options(path, MPV_DEFAULT_RENDER_SETTINGS)
    overrides = {name: _typed(value) for name, value in written.items()}
    authored = unsupported_render_settings(overrides)
    converted = (
        unsupported_render_settings(overrides, authored=False)
        if options.native_formats == "all"
        else ()
    )
    if not authored and not converted:
        return Check("subtitle-options", "ok", "mpv.conf subtitle settings are supported")
    colors = colored_subs.refusing_options({**MPV_DEFAULT_RENDER_SETTINGS, **overrides})
    costs = [
        _refusal("authored", authored, written, colors=colors is not None),
        _refusal("SubRip", tuple(n for n in converted if n not in authored), written, colors=False),
    ]
    return Check("subtitle-options", "warn", "; ".join(cost for cost in costs if cost))


def _refusal(tracks: str, names: tuple[str, ...], written: dict, *, colors: bool) -> str:
    if not names:
        return ""
    listed = ", ".join(f"{name}={_shown(written[name])}" for name in names)
    cost = "hover and the colored track" if colors else "hover"
    return f"mpv.conf {listed} costs {cost} on {tracks} tracks"


def _shown(value: str | list[str]) -> str:
    return ",".join(value) if isinstance(value, list) else value


def check_sub_font() -> Check:
    """`--sub-font` names ONE family, and mpv is last-wins. Several lines read like a fallback
    chain and are not one: only the last takes effect, and libass then falls back per glyph from
    *that* family — so a list ending in a symbol font draws the whole cue from it.

    Observed as a dashed `IDSP` box mid-sentence: six `sub-font=` lines ending in Symbola, whose
    U+3000 is a real outline where every other font's is empty, with Japanese falling back to a
    Mincho serif nobody chose.
    """
    p = _mpv_conf_path()
    if not p.exists():
        return Check("sub-font", "ok", "no mpv.conf — mpv default sub-font=sans-serif", info=True)
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError as e:  # pragma: no cover
        return Check("sub-font", "warn", f"couldn't read {p}: {e}")
    values = re.findall(r"^\s*sub-font\s*=\s*(\S.*?)\s*$", text, re.MULTILINE)
    if len(values) <= 1:
        return Check("sub-font", "ok", f"mpv.conf sub-font={values[0] if values else '(unset)'}")
    return Check(
        "sub-font",
        "warn",
        f"mpv.conf sets sub-font {len(values)} times — mpv takes only the last ({values[-1]}); "
        "the earlier ones do nothing. Keep the one family you want and let libass fall back",
    )


def check_fonts() -> Check:
    try:
        from saitenka import fonts

        missing = [f for f in fonts.FONT_FILES if not (fonts.ASSETS / f).exists()]
    except (ImportError, OSError) as e:  # pragma: no cover — import failure fails elsewhere first
        return Check("fonts", "fail", f"font module import failed: {e}")
    if missing:
        return Check("fonts", "fail", f"vendored fonts missing: {missing}")
    return Check("fonts", "ok", f"vendored fonts present ({len(fonts.FONT_FILES)})")


_TTS_HINTS = {
    "win32": "Install the Japanese language pack: Settings → Time & Language → Language → add 日本語 "
    "→ Language options → Speech.",
    "darwin": "Add a Japanese voice: System Settings → Accessibility → Spoken Content → System Voice "
    "→ Manage Voices (e.g. Kyoko).",
}


def check_tts() -> Check:
    """The OS TTS the tooltip 🔊 button uses to pronounce a scanned word. When no JAPANESE voice is
    available the button is hidden (it would silently do nothing) — surface why so it's not a mystery."""
    from saitenka.app.media import tts_available

    if tts_available():
        return Check("tts", "ok", "Japanese TTS voice available — 🔊 speaks scanned words")
    hint = _TTS_HINTS.get(sys.platform, "Install espeak (e.g. `apt install espeak`).")
    return Check("tts", "warn", f"no Japanese TTS voice — the 🔊 button is hidden. {hint}")


def check_anki(deck: str, model: str) -> Check:
    from saitenka.app.anki import resolve_anki

    host, _ = resolve_anki()
    try:
        ver = _anki_call("version")
    except ANKI_DOWN_ERRORS:
        return Check(
            "anki",
            "warn",
            f"AnkiConnect unreachable at {host} (optional — needed for mining/coloring; set "
            "[anki].url if you changed AnkiConnect's port)",
        )
    detail = f"AnkiConnect v{ver}"
    try:
        decks = _anki_call("deckNames") or []
        models = _anki_call("modelNames") or []
    except ANKI_DOWN_ERRORS:
        return Check("anki", "warn", f"{detail}, but couldn't list decks/models")
    if model not in models:  # a note type can't be auto-created — mining truly can't run without it
        return Check("anki", "fail", f"{detail}, but mining note type {model!r} doesn't exist")
    if problem := _mining_field_problem(
        model
    ):  # configured field map vs the note type's real fields
        return Check("anki", "warn", f"{detail}, but mining note type {model!r} {problem}")
    if deck not in decks:  # a deck IS auto-created on the first addNote, so this is only a heads-up
        return Check(
            "anki",
            "warn",
            f"{detail}, but mining deck {deck!r} doesn't exist yet (created on first mine)",
        )
    return Check("anki", "ok", f"{detail}; mining deck+note type present")


def _card_format_marker_problem(card_format: dict) -> str | None:
    """Unknown ``{marker}`` in a ``[mine.card_format]`` template — a marker Saitenka can't fill, so the
    field would render empty. Doesn't need Anki (a pure marker-name check)."""
    from saitenka_card import MARKERS, markers_in

    used = {m for tmpl in card_format.values() for m in markers_in(str(tmpl))}
    unknown = sorted(used - MARKERS)
    return f"uses unknown [mine.card_format] marker(s) {unknown}" if unknown else None


def _mining_field_problem(model: str) -> str | None:
    """The mismatch (if any) between the effective mining fields and ``model``'s real fields: configured
    field names absent from the note type, or an unknown ``card_format`` marker. ``None`` when all is
    well, or the fields can't be read (skip rather than guess). Warn-level — an unknown field/marker just
    writes nothing (fields are dropped at build time), it doesn't crash mining. The effective field names
    are ``card_format``'s keys when it's set (it wins wholesale, #192), else the ``fields`` map values."""
    from saitenka.app.mining_config import mine_config_from

    mine_conf = mine_config_from(load_config().get("mine") or {})
    if mine_conf.card_format and (problem := _card_format_marker_problem(mine_conf.card_format)):
        return problem  # marker names need no Anki call — report first
    field_names = (
        set(mine_conf.card_format) if mine_conf.card_format else set(mine_conf.fields.values())
    )
    try:
        real = set(_anki_call("modelFieldNames", modelName=model) or [])
    except ANKI_DOWN_ERRORS:
        return None  # a transient read failure must skip validation, not crash the doctor run
    if not real:
        return None
    missing = sorted(name for name in field_names if name not in real)
    return f"is missing mining field(s) {missing}" if missing else None


def _known_deck_fields(deck: str) -> set[str] | None:
    """Field names on the first note of ``deck``, or ``None`` when the deck is empty / unreadable — so
    the caller can confirm the deck exists yet skip field validation it can't perform."""
    ids = _anki_call("findNotes", query=f'deck:"{deck}"') or []
    if not ids:
        return None
    info = _anki_call("notesInfo", notes=ids[:1]) or []
    return set(info[0].get("fields", {})) if info else None


def _known_deck_problem(deck: str, fields, decks: set[str]) -> str | None:
    """The mismatch (if any) between one configured ``[known]`` deck and Anki: a missing deck, or a
    chosen field absent from its note type. ``None`` when the deck is fine (or is empty/unreadable, so
    its fields can't be checked — the deck exists, which is what matters)."""
    if deck not in decks:
        return f"deck {deck!r} not found"
    note_fields = _known_deck_fields(deck)
    if note_fields is None:
        return None
    missing = [f for f in (fields or []) if f not in note_fields]
    if missing:
        return f"{deck!r} has no field(s) {missing} (has {sorted(note_fields)})"
    return None


def check_known() -> Check:
    """Validate the ``[known]`` coloring config against Anki: every configured deck exists and its chosen
    field(s) exist on the deck's note type. A deck/field that isn't there means coloring silently sees an
    empty known set, so it's an error the user should fix (or re-run ``setup``), not a silent no-op."""
    known = load_config().get("known") or {}
    if not known:
        return Check("known", "ok", "no known-words deck configured (coloring by freq+JLPT)")
    try:
        decks = set(_anki_call("deckNames") or [])
    except ANKI_DOWN_ERRORS:
        # The `anki` check already owns the single "AnkiConnect is down" warning — don't warn twice
        # for one root cause. This is just a skipped validation, hidden unless --verbose.
        return Check(
            "known", "ok", "[known] deck/fields unverified — AnkiConnect unreachable", info=True
        )
    problems = [
        p for deck, fields in known.items() if (p := _known_deck_problem(deck, fields, decks))
    ]
    if problems:
        return Check(
            "known", "fail", "known-words config doesn't match Anki: " + "; ".join(problems)
        )
    return Check("known", "ok", f"[known] deck(s)+field(s) present ({len(known)})")


def check_python() -> Check:
    """Report the exact interpreter — version, implementation, and GIL/free-threaded build. Always
    green (informational): it exists so a bug report shows *which* Python is really running, since the
    free-threading advice below reads very differently on a 3.14 vs a 3.14t build, and a user can swap
    builds between installs. ``platform.python_version()`` has no 't' suffix, so the build string
    carries the free-threaded/GIL fact."""
    import platform

    ft_build = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
    if ft_build:
        gil_off = not getattr(sys, "_is_gil_enabled", lambda: True)()
        build = "free-threaded, GIL off" if gil_off else "free-threaded, GIL ON"
    else:
        build = "standard (GIL)"
    return Check(
        "python", "ok", f"{platform.python_implementation()} {platform.python_version()} ({build})"
    )


def check_free_threading() -> Check:
    ft_build = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
    gil_off = not getattr(sys, "_is_gil_enabled", lambda: True)()
    if not ft_build:
        if sys.platform == "win32":
            # fugashi (the MeCab tokenizer) ships NO free-threaded Windows wheels yet, so a 3.14t
            # install builds it from source and fails (needs a system MeCab). Regular 3.14 is the
            # working config here — not a problem the user should "fix". Green, with a note.
            return Check(
                "free-threading",
                "ok",
                "standard 3.14 build — fine. For the ~3.8x render win on Windows, install the MSVC++ "
                "Build Tools (14+) and MeCab at C:\\mecab, then reinstall on 3.14t (fugashi builds from "
                "source; there are no 3.14t wheels yet)",
            )
        return Check(
            "free-threading",
            "warn",
            "not a free-threaded (3.14t) build — render won't parallelise (~3.8× lost). Reinstall on "
            "3.14t: `uv tool install --python 3.14+freethreaded --reinstall 'saitenka[full]'`",
        )
    if not gil_off:
        return Check(
            "free-threading", "warn", "3.14t build but GIL is ON — set PYTHON_GIL=0 (cli re-execs)"
        )
    return Check("free-threading", "ok", "free-threaded interpreter, GIL off")


def check_mpv_ipc() -> Check:
    p = _mpv_conf_path()
    if not p.exists():
        return Check(
            "mpv-ipc", "ok", "no mpv.conf input-ipc-server — overlay uses its own socket", info=True
        )
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError as e:  # pragma: no cover
        return Check("mpv-ipc", "warn", f"couldn't read {p}: {e}")
    m = re.search(r"^\s*input-ipc-server\s*=\s*(\S+)", text, re.MULTILINE)
    if not m:
        return Check(
            "mpv-ipc", "ok", "mpv.conf has no input-ipc-server — no socket to share", info=True
        )
    sock = m.group(1)
    owner = KNOWN_SOCKETS.get(sock)
    who = f" (used by {owner})" if owner else ""
    return Check(
        "mpv-ipc",
        "ok",
        f"mpv.conf input-ipc-server={sock}{who} — attach mode can share it (mpv allows many clients)",
    )


def check_subtitle_geometry() -> Check:
    from saitenka.app.config import subtitle_geometry_options

    try:
        options = subtitle_geometry_options(load_config())
    except (TypeError, ValueError) as error:
        return Check("subtitle-geometry", "warn", f"invalid subtitle geometry config: {error}")
    if options.native_visible and options.source == "mpv":
        return Check(
            "subtitle-geometry",
            "ok",
            "mpv layout source configured; live capabilities are checked on connection; scan-only",
            info=True,
        )
    if not options.native_visible:
        return Check(
            "subtitle-geometry",
            "ok",
            "native-visible subtitle geometry disabled (experimental)",
            info=True,
        )
    probe = b"""[Script Info]\nScriptType: v4.00+\n[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\nStyle: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,1,0,2,10,10,10,1\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\nDialogue: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,probe\n"""
    try:
        module = importlib.import_module("libasslite")
        renderer = module.AssRenderer(
            probe,
            library_path=Path(options.library_path) if options.library_path else None,
        )
        try:
            path = renderer.library_path()
            version = renderer.library_version()
        finally:
            renderer.close()
    # AttributeError belongs here: the import can SUCCEED and still yield nothing usable. A bare
    # `libasslite/` directory beside the CWD is a PEP 420 namespace package, so `import` binds an
    # empty module and only the attribute reach says so. Running `saitenka setup` from the repo root
    # hit exactly that and crashed the whole doctor rather than warning on one check.
    except (AttributeError, ImportError, OSError, RuntimeError, ValueError) as error:
        return Check(
            "subtitle-geometry",
            "warn",
            f"native-visible geometry unavailable: {error}; mpv subtitles remain visible",
        )
    return Check(
        "subtitle-geometry",
        "ok",
        f"shadow geometry ready — libass ABI 0x{version:08x} ({path}); source={options.source}"
        + ("; mpv capabilities checked on connection" if options.source == "auto" else ""),
    )


def check_plugin() -> Check:
    """The mpv user-script (plugin mode). Absent is fine — plugin mode is opt-in. If installed,
    catch the two ways it silently no-ops on mpv launch:

    * the ``--attach`` form (a stale build called a flag the CLI rejects), and
    * a **bare** ``SAITENKA_BIN`` that a Finder/Dock-launched mpv can't resolve on its minimal PATH,
      or a baked path that no longer exists — both fixed by re-running ``install-plugin``."""
    from saitenka.app.plugin import LUA_NAME, all_scripts_dirs

    copies = [d / LUA_NAME for d in all_scripts_dirs() if (d / LUA_NAME).exists()]
    if not copies:
        return Check(
            "plugin", "ok", "mpv plugin not installed (optional — `install-plugin` for auto-start)"
        )
    checks = [_check_script(dest) for dest in copies]
    status = max(checks, key=lambda check: ("ok", "warn", "fail").index(check.status)).status
    return Check(
        "plugin",
        status,
        " | ".join(f"{path}: {check.detail}" for path, check in zip(copies, checks, strict=True)),
    )


def _check_script(dest: Path) -> Check:
    from saitenka.app.plugin import LUA_NAME

    try:
        installed = dest.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as e:  # pragma: no cover
        return Check("plugin", "warn", f"couldn't read {dest}: {e}")
    if "'--attach'" in installed or "'attach'" not in installed:
        return Check(
            "plugin",
            "fail",
            f"installed {LUA_NAME} uses the broken `--attach` form (mpv spawns a process that dies) "
            "— re-run `saitenka install-plugin`",
        )
    m = re.search(r"SAITENKA_BIN\s*=\s*(?:\[\[(.*?)\]\]|'([^']*)')", installed)
    binp = (m.group(1) or m.group(2)) if m else None
    if not binp or ("/" not in binp and "\\" not in binp):  # bare name (no separator, either OS)
        return Check(
            "plugin",
            "fail",
            f"installed {LUA_NAME} spawns a bare `{binp or '?'}` — a Finder-launched mpv can't "
            "resolve it on its PATH; re-run `saitenka install-plugin` to bake the abs path",
        )
    if not Path(binp).exists():
        return Check(
            "plugin",
            "warn",
            f"installed {LUA_NAME} points at {binp} which no longer exists — re-run `install-plugin`",
        )
    # A path that exists but is not the one this saitenka runs from. Silent, and worse than a
    # missing one: mpv launches the *other* install, so a live test of a checkout exercises
    # whatever was baked last. Observed pointing at a uv cache environment for a different tree.
    from saitenka.app.plugin import resolve_overlay_bin

    current = Path(resolve_overlay_bin())
    if current.is_absolute() and Path(binp).resolve() != current.resolve():
        return Check(
            "plugin",
            "warn",
            f"installed {LUA_NAME} spawns {binp}, but this saitenka is {current} — mpv would run "
            "the other one; re-run `saitenka install-plugin`",
        )
    return Check("plugin", "ok", f"mpv plugin installed ({dest}) → {binp} attach")


def check_jimaku() -> Check:
    """When ``[jimaku].enabled``, confirm an API key resolves from persistent storage or the env."""
    cfg = load_config()
    _jm = cfg.get("jimaku")
    jm = _jm if isinstance(_jm, dict) else {}
    if not jm.get("enabled"):
        return Check("jimaku", "ok", "jimaku disabled (embedded JP subs only)")
    from saitenka.app.jimaku import resolve_jimaku_key

    key, src = resolve_jimaku_key(jm.get("key"))
    if not key:
        msg = (
            "jimaku enabled but no API key — run `saitenka set-jimaku-key` (persistent and readable "
            "by plugin-mode mpv)"
        )
        # A Windows AV that blocks the first Credential Locker read makes keychain_get() fail, so a key
        # the user DID set won't resolve and lands here. Point at the file-based escape hatch.
        if sys.platform == "win32":
            msg += ". If your antivirus blocks the Windows keyring, store it in a file instead: "
            msg += "`saitenka set-jimaku-key --file <key>`"
        return Check("jimaku", "warn", msg)
    if src == "env":
        # The resolver prefers env over the Keychain, so a key present in BOTH reports src=env. What
        # actually matters for plugin-mode mpv is whether the Keychain has it (it can't read the shell
        # env) — so only warn when the Keychain is genuinely empty, not just shadowed by $JIMAKU_API_KEY.
        from saitenka.app.jimaku import keychain_get

        if keychain_get():
            return Check(
                "jimaku", "ok", "jimaku enabled; API key in Keychain (also set in $JIMAKU_API_KEY)"
            )
        return Check(
            "jimaku",
            "warn",
            "jimaku key from $JIMAKU_API_KEY only — works in a terminal but NOT under a GUI-launched "
            "(plugin) mpv; run `set-jimaku-key` to persist it",
        )
    return Check("jimaku", "ok", f"jimaku enabled; API key from {src}")


def _mine_first_field_unwritten(model: str, targets: set[str]) -> str | None:
    """The killer add-fails case: the note type's FIRST field (its sort field) is not a target of the
    map, so it's written empty — and Anki refuses a note whose first field is empty. Needs Anki to read
    the field order; skipped (``None``) when it's unreachable."""
    try:
        real_order = _anki_call("modelFieldNames", modelName=model) or []
    except ANKI_DOWN_ERRORS:
        return None
    if not real_order or real_order[0] in targets:
        return None
    return (
        f"note type's first field {real_order[0]!r} is unmapped — Anki rejects the note as empty; "
        "map an entity (usually `expression`) to it"
    )


def check_mine_mapping() -> Check:
    """Dump the resolved mining field map so a report shows exactly what each mined value writes to —
    the fastest way to spot the mis-mapped / empty-note config a report otherwise hides. Flags the two
    silent adds-fail traps: an unknown logical entity (writes nothing) and the note type's first field
    left unmapped (empty note → rejected). ``info`` when clean (shown by ``--verbose`` / kept in
    ``--json``), ``warn`` when a trap is present."""
    from saitenka_card import KNOWN_ENTITIES

    from saitenka.app.mining_config import mine_config_from

    raw = load_config().get("mine")
    if not isinstance(raw, dict) or not raw:
        return Check("mine-fields", "ok", "mining not configured", info=True)
    mc = mine_config_from(raw)
    if mc.card_format:  # card_format wins wholesale (#192) — dump templates, not the fields map
        lines = "\n    ".join(f"{name} = {tmpl!r}" for name, tmpl in mc.card_format.items())
        body = f"mining card_format for {mc.model!r} (field -> template):\n    {lines}"
        return Check("mine-fields", "ok", body, info=True)
    lines = "\n    ".join(f"{logical} -> {real}" for logical, real in mc.fields.items())
    body = f"mining fields for {mc.model!r} (logical entity -> note field):\n    {lines}"
    problems: list[str] = []
    if unknown := sorted(k for k in mc.fields if k not in KNOWN_ENTITIES):
        problems.append(
            f"unknown logical entity {unknown} — writes nothing (valid: {sorted(KNOWN_ENTITIES)})"
        )
    if first := _mine_first_field_unwritten(mc.model, set(mc.fields.values())):
        problems.append(first)
    if problems:
        return Check("mine-fields", "warn", body + "\n  problem: " + "; ".join(problems))
    return Check("mine-fields", "ok", body, info=True)


def _mining_targets_id(mc) -> bool:
    """Whether the effective mining config writes the JMdict entry id — either the ``id`` logical entity
    (default ``LAPIS_FIELDS`` maps ``id -> ID``) or an ``{ent-seq}`` marker in a ``[mine.card_format]``."""
    from saitenka_card import markers_in

    if mc.card_format:
        return any("ent-seq" in markers_in(str(tmpl)) for tmpl in mc.card_format.values())
    return "id" in mc.fields


def _dictdb_seq_source_available() -> bool:
    """True when an imported dictionary **actually** supplies the JMdict id via its persisted ``seq``
    (#255): a dict that is configured, imported, JMdict-derived by title (``_looks_like_jmdict`` —
    JMdict itself, Jitendex, …), AND has at least one non-NULL ``seq`` row. The data check is
    load-bearing, not a formality: ``[dictdb] persist_seq`` can be flipped on **after** an import (the
    "re-import to backfill" ordering the docs warn about), leaving every row's ``seq`` NULL — config
    intent then lies about the data, and the ID field keeps writing empty. A non-JMdict-derived dict's
    ``seq`` is never trusted as the Kanji Study id (see ``Dictionary._card_from_hit``), so it doesn't
    count here either. (``persist_seq`` isn't re-checked: the populated-row test subsumes it — no rows
    can be populated with it off.)"""
    from saitenka.app.dictdb import DictionaryDb, db_path
    from saitenka.app.dictionary import _looks_like_jmdict

    if not db_path().exists():
        return False
    configured = set(load_config().get("dicts") or [])
    if not configured:
        return False
    db = DictionaryDb.open()
    matched = [
        r for r in db.list_dictionaries() if r.title in configured and _looks_like_jmdict(r.title)
    ]
    conn = db.connection()
    return any(
        conn.execute(
            "SELECT 1 FROM entries WHERE dict_id=? AND seq IS NOT NULL LIMIT 1", (r.id,)
        ).fetchone()
        is not None
        for r in matched
    )


def _dictdb_seq_configured_but_unpopulated() -> bool:
    """True for the specific misconfig the docs warn about: ``[dictdb] persist_seq`` is on and a
    JMdict-derived dict is configured + imported, but its ``entries.seq`` is still all-NULL — because
    ``persist_seq`` was flipped on **after** the import and the dict was never re-imported. The intent
    is there; only the re-import is missing, so the warning is a precise "re-import to backfill", not the
    generic no-source message."""
    from saitenka.app.config import resolve_dictdb
    from saitenka.app.dictdb import DictionaryDb, db_path
    from saitenka.app.dictionary import _looks_like_jmdict

    if not resolve_dictdb().persist_seq or not db_path().exists():
        return False
    configured = set(load_config().get("dicts") or [])
    db = DictionaryDb.open()
    matched = [
        r for r in db.list_dictionaries() if r.title in configured and _looks_like_jmdict(r.title)
    ]
    return bool(matched) and not _dictdb_seq_source_available()


def check_deeplink_id() -> Check:
    """The ``ID`` field carries the JMdict ``ent_seq`` that makes Kanji Study
    ``kanjistudy://word?id={{ID}}`` deep-links work. It's mapped by default, and its value can come
    from either jamdict (the optional ``jmdict`` extra) or an imported JMdict-derived dict's persisted
    ``seq`` (opt-in ``[dictdb] persist_seq`` — #255). With neither, a ``minimal``/default install writes
    it **empty** with no feedback. Warn when the id is mapped but no source is available; either way,
    point at the one-time backfill for cards mined before a source existed."""
    from saitenka.app.mining_config import mine_config_from

    backfill_hint = (
        "Pre-existing cards with an empty ID aren't touched retroactively — backfill a whole deck with "
        "`uv run --extra full python tools/backfill_deeplink_id.py --apply` (dry-run by default; reuses "
        "this config's id resolution), or `tools/anki_normalize_fields.py` for a JMdict-zip-driven fill."
    )
    mc = mine_config_from(load_config().get("mine") or {})
    if not _mining_targets_id(mc):
        return Check("deeplink-id", "ok", "no ID / deep-link field mapped", info=True)
    if _jmdict_available():
        return Check(
            "deeplink-id",
            "ok",
            f"deep-link ID fills from JMdict (jamdict present). {backfill_hint}",
            info=True,
        )
    if _dictdb_seq_source_available():
        return Check(
            "deeplink-id",
            "ok",
            "deep-link ID fills from the imported JMdict-derived dictionary's seq "
            f"([dictdb] persist_seq). {backfill_hint}",
            info=True,
        )
    if _dictdb_seq_configured_but_unpopulated():
        return Check(
            "deeplink-id",
            "warn",
            "mining maps the ID field but the JMdict-derived dictionary's `seq` is empty: "
            "`[dictdb] persist_seq` was enabled after import, so no `seq` was persisted → ID writes "
            f"empty. Re-import that dictionary (`saitenka import <dir>`) to backfill it. {backfill_hint}",
        )
    return Check(
        "deeplink-id",
        "warn",
        "mining maps the ID field (Kanji Study kanjistudy://word?id={{ID}} deep-links) but no JMdict id "
        "source is available → ID writes empty. Reinstall with the `jmdict` extra, or set "
        "`[dictdb] persist_seq = true` and import a JMdict-derived dict (e.g. Jitendex) — then "
        f"re-import it to populate `seq` on existing entries. {backfill_hint}",
    )


def check_subminer_conflict() -> Check:
    """SubMiner injects its own mpv overlay; running it alongside the Saitenka plugin draws two
    overlays over one video (flicker / stuck "overlay loading"). Warn when it's live."""
    from saitenka.app.conflicts import subminer_installed, subminer_running

    if subminer_running():
        return Check(
            "subminer",
            "warn",
            "SubMiner is RUNNING — it injects its own mpv overlay; the Saitenka overlay steps aside "
            "while it runs. Quit SubMiner (or uninstall its plugin) to use saitenka",
        )
    if subminer_installed():
        return Check(
            "subminer", "ok", "SubMiner installed but not running (no overlay conflict)", info=True
        )
    return Check("subminer", "ok", "no SubMiner (no overlay conflict)", info=True)


def check_crashes() -> Check:
    """Surface captured crash reports (from crashlog's excepthooks) so the user knows to send them."""
    from saitenka.app.paths import crash_dir

    d = crash_dir()
    reports = sorted(d.glob("crash-*.log")) if d.exists() else []
    if not reports:
        return Check("crashes", "ok", "no crash reports")
    return Check(
        "crashes",
        "warn",
        f"{len(reports)} crash report(s) captured; latest {reports[-1].name} — run "
        "`saitenka report --diagnostic-detail` to bundle them; review private text/paths before sharing",
    )


def check_perf() -> Check:
    """Live latency + memory snapshot (render, hover hit-test, RSS) from :mod:`saitenka.app.perf` — the
    same percentiles the ``--stress`` benchmark reports, but from the actual running session.
    Informational: latency is empty until a tooltip has been shown; RSS is always available."""
    from saitenka.app.perf import rss_mb, snapshot

    snap = snapshot()
    rss = rss_mb()
    parts = [
        f"{op} p50={s['p50']:.1f}ms p95={s['p95']:.1f}ms max={s['max']:.1f}ms (n={s['n']:.0f})"
        for op, s in snap.items()
    ]
    if not parts:
        parts.append("no ops recorded yet (nothing shown this session)")
    if rss is not None:
        parts.append(f"rss={rss:.0f}MB")
    return Check("perf", "ok", "; ".join(parts))


def check_telemetry() -> Check:
    """OTel tracing/metrics status — off by default, purely
    informational either way. ``doctor`` runs as its OWN short-lived process, so it can't read a
    separate live overlay session's in-memory metrics (pull-based / process-local by design,
    :func:`saitenka.otel_metrics.snapshot`); it reports config state + the on-disk CTF trace
    file the live session wrote, if telemetry was enabled for it."""
    from saitenka.app.config import load_config, resolve_telemetry
    from saitenka.app.telemetry import export_dir, latest_trace

    opts = resolve_telemetry(load_config())
    if not opts.enabled:
        return Check(
            "telemetry", "ok", "telemetry disabled ([telemetry] enabled = false)", info=True
        )
    trace_path = latest_trace(
        export_dir(opts)
    )  # newest per-session trace (they rotate, timestamped)
    if trace_path is None:
        return Check(
            "telemetry",
            "ok",
            f"telemetry enabled, no trace yet in {export_dir(opts)} (nothing recorded this session, "
            "or the 'telemetry' extra isn't installed)",
        )
    st = trace_path.stat()
    return Check(
        "telemetry",
        "ok",
        f"telemetry enabled — last trace {trace_path} ({st.st_size / 1024:.0f} KiB, "
        f"modified {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(st.st_mtime))})",
    )


def _summarize_log_line(ln: str) -> str | None:
    """Compact one-liner for a recent-errors entry, or ``None`` to skip it.

    Structured (JSON) records are filtered by their real ``level`` — an ``error`` string buried
    in an ``exception`` traceback must NOT promote a ``debug`` record (e.g. the expected
    Anki-down cache-refresh noise). The full traceback is collapsed to its final
    ``ExcType: message`` line so ``doctor`` never dumps a screenful. Non-JSON lines fall back to a
    word match on the raw text."""
    try:
        rec = json.loads(ln)
    except ValueError:
        raw = ln.strip()
        return (
            _clip(raw) if re.search(r"\b(error|critical|warning)\b", raw, re.IGNORECASE) else None
        )
    if not isinstance(rec, dict) or str(rec.get("level", "")).lower() not in {
        "warning",
        "error",
        "critical",
    }:
        return None
    event = str(rec.get("event", "")).strip()
    if exc := rec.get("exception"):
        last = next((ln.strip() for ln in reversed(str(exc).splitlines()) if ln.strip()), "")
        event = f"{event} — {last}" if event and last else event or last
    return _clip(f"[{rec['level']}] {event}") if event else None


def _clip(s: str, width: int = 200) -> str:
    return s if len(s) <= width else s[: width - 1] + "…"


def check_recent_errors(n: int = 5) -> Check:
    if not LOG_PATH.exists():
        return Check("recent-errors", "ok", "no log yet (nothing has failed)")
    try:
        lines = LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as e:  # pragma: no cover
        return Check("recent-errors", "warn", f"couldn't read log: {e}")
    errs = [s for ln in lines if (s := _summarize_log_line(ln))][-n:]
    if not errs:
        return Check("recent-errors", "ok", "no recent errors in the log")
    return Check("recent-errors", "warn", "recent log errors:\n    " + "\n    ".join(errs))


_OVERLAY_START_RE = re.compile(r"saitenka overlay (\S+) starting")


def _norm_version(v: str) -> str:
    """Drop the volatile ``-dirty`` suffix: an editable checkout's working tree can be dirty at session
    start but clean at doctor time (or vice versa — a test run rewrites the complexipy snapshot), and
    that flip alone must not read as a different build. Base + git sha still compare."""
    return v.removesuffix("-dirty")


def check_stale_overlay() -> Check:
    """Warn when the overlay that LAST ran (its ``… starting`` line in overlay.log) is a different build
    from the installed one — the 'I reinstalled but nothing changed' trap. The mpv plugin spawns
    ``saitenka attach`` ONCE per mpv session, so an mpv left open across an update keeps its old modules
    until you fully quit and relaunch. No log, no version line (a fresh install, or logs predating this
    line), or an unreadable log → informational, never a false warning."""
    from saitenka.version import overlay_version

    if not LOG_PATH.exists():
        return Check("overlay-build", "ok", "no overlay session logged yet", info=True)
    try:
        text = LOG_PATH.read_text(encoding="utf-8", errors="replace")
    except OSError as e:  # pragma: no cover
        return Check("overlay-build", "ok", f"couldn't read overlay log: {e}", info=True)
    seen = _OVERLAY_START_RE.findall(text)
    if not seen:
        return Check(
            "overlay-build",
            "ok",
            "overlay build unknown (log predates the version line)",
            info=True,
        )
    ran, installed = seen[-1], overlay_version()
    if _norm_version(ran) == _norm_version(installed):
        return Check(
            "overlay-build", "ok", f"overlay build matches installed ({installed})", info=True
        )
    return Check(
        "overlay-build",
        "warn",
        f"overlay last ran {ran} but {installed} is installed — fully quit and relaunch mpv to load it "
        "(the attach process is spawned once per mpv session)",
    )


def check_deinflect() -> Check:
    """The optional GPL-3.0 deinflect add-on supplies the tooltip's inflection-chain chips
    (🧩 -て « -いる « -た). The Apache-2.0 core runs without it (no chips shown), so this WARNS with
    how to enable it rather than failing."""
    try:
        import saitenka_deinflect  # noqa: F401,TID251  # GPL-3.0 chokepoint: doctor is a sanctioned importer (.importlinter gpl-chokepoint)
    except ImportError:
        return Check(
            "deinflect",
            "warn",
            "deinflect add-on not installed → no inflection chips. Enable it with "
            "`uv tool install 'saitenka[deinflect]'` (GPL-3.0) or `[full]`",
        )
    return Check("deinflect", "ok", "deinflect add-on installed → inflection chips enabled")


# --- driver ----------------------------------------------------------------------------------


def check_version() -> Check:
    """The overlay's own version — first line of the report, so a bug report is anchored to a build
    without cross-referencing versions.txt."""
    from saitenka.version import overlay_version as _overlay_version

    return Check("version", "ok", f"saitenka {_overlay_version()}")


def check_windows() -> Check:
    """Windows edition + build (the OS half of a Windows bug report). Green everywhere — informational;
    on non-Windows it just records the platform. Positive ``== 'win32'`` guard so mypy exempts the
    Windows-only branch from ``warn_unreachable`` off-Windows."""
    import platform

    if sys.platform == "win32":
        return Check(
            "windows", "ok", f"{platform.platform()} (edition {platform.win32_edition() or '?'})"
        )
    return Check("windows", "ok", f"not Windows ({platform.system()})", info=True)


def check_powershell() -> Check:
    """PowerShell version — the shell that runs the install stubs; a bug report needs it and it isn't
    in versions.txt. Non-Windows → n/a."""
    if sys.platform == "win32":
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command", "$PSVersionTable.PSVersion.ToString()"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return Check("powershell", "warn", "PowerShell not found / not queryable")
        v = out.stdout.strip()
        return Check("powershell", "ok", f"PowerShell {v}" if v else "PowerShell (version unknown)")
    return Check("powershell", "ok", "n/a (not Windows)", info=True)


def check_mpv_socket() -> Check:
    """Whether ``mpv_socket`` is set (attach-to-your-own-mpv). Informational (never warns): plugin mode
    passes its own socket, so an unset value is fine — but a manual ``attach`` NEEDS it, and its silent
    absence is what stalls users. mpv.net's default IPC pipe is ``\\\\.\\pipe\\mpvsocket``."""
    sock = load_config().get("mpv_socket")
    if sock:
        from saitenka.mpvio.ipc import is_windows_pipe_path, normalize_ipc_path

        normalized = normalize_ipc_path(str(sock))
        if sys.platform == "win32" and not is_windows_pipe_path(normalized):
            return Check(
                "mpv-socket",
                "warn",
                f"mpv_socket is not a Windows named pipe ({sock}); use "
                r"'\\.\pipe\mpvsocket' or omit it for mpv.net's default",
            )
        if normalized != sock:
            return Check(
                "mpv-socket",
                "warn",
                f"mpv_socket contains locale/path separators; Saitenka will normalize it to "
                f"{normalized}. Rewrite it as a single-quoted TOML string.",
            )
        return Check("mpv-socket", "ok", f"mpv_socket set ({sock}) — bare `attach` connects here")
    if sys.platform == "win32":
        from saitenka.mpvio.ipc import MPVNET_DEFAULT_PIPE

        return Check(
            "mpv-socket",
            "ok",
            f"no mpv_socket — bare `attach` uses mpv.net's default ({MPVNET_DEFAULT_PIPE})",
            info=True,
        )
    return Check(
        "mpv-socket",
        "ok",
        "no mpv_socket — plugin mode auto-passes its own; to attach to YOUR already-running mpv set "
        "mpv_socket in overlay.toml (for example /tmp/mpv-socket)",
        info=True,
    )


def run_checks(deck: str | None = None, model: str | None = None) -> Report:
    # Resolve the mining deck/model from config when the caller doesn't override (report.py / the
    # wizards pass nothing) — else the anki check validates the hardcoded Lapis default and mislabels
    # any other note type as missing.
    if deck is None or model is None:
        from saitenka.app.mining_config import mine_config_from

        mc = mine_config_from(load_config().get("mine") or {})
        deck = deck if deck is not None else mc.deck
        model = model if model is not None else mc.model
    checks: list[Check] = [
        check_version(),
        check_python(),
        check_windows(),
        check_powershell(),
        check_mpv(),
        check_ffmpeg(),
        check_resync(),
        check_free_threading(),
        check_config(),
        *check_dict_db(),
        *check_profiles(),
        check_legacy_files(),
        check_sub_auto(),
        check_sub_font(),
        check_subtitle_options(),
        check_fonts(),
        check_tts(),
        check_deinflect(),
        check_anki(deck, model),
        check_mine_mapping(),
        check_deeplink_id(),
        check_known(),
        check_subtitle_geometry(),
        check_mpv_ipc(),
        check_mpv_socket(),
        check_plugin(),
        check_subminer_conflict(),
        check_jimaku(),
        check_crashes(),
        check_recent_errors(),
        check_stale_overlay(),
        check_telemetry(),
    ]
    return Report(checks)


# On Windows keep it PLAIN ASCII — no ANSI colours, no ✓/✗ glyphs. The classic console mangles both,
# and forcing a UTF-8 codepage to render them breaks interactive typing. POSIX terminals get the
# coloured version.
_WIN = sys.platform == "win32"
_GLYPH = (
    {"ok": "[ok] ", "warn": "[!]  ", "fail": "[x]  "}
    if _WIN
    else {"ok": "\033[32m✓\033[0m", "warn": "\033[33m!\033[0m", "fail": "\033[31m✗\033[0m"}
)


def _shown_checks(report: Report, *, summary: bool, verbose: bool) -> list[Check]:
    """The checks to print at each density: ``summary`` → only ``!``/``✗``; ``verbose`` → all;
    default → everything but the purely-informational ``info`` lines."""
    if summary:
        return [c for c in report.checks if c.status != "ok"]
    if verbose:
        return report.checks
    return [c for c in report.checks if not c.info]


def _print_footer(report: Report) -> None:  # pragma: no cover — formatting/IO
    s = report.counts
    if _WIN:
        print(f"\nSummary: {s['ok']} ok / {s['warn']} warn / {s['fail']} fail")
    else:
        print(
            f"\nSummary: \033[32m{s['ok']} ok\033[0m · "
            f"\033[33m{s['warn']} warn\033[0m · \033[31m{s['fail']} fail\033[0m"
        )
    if report.exit_code == 0:
        print("Healthy" if _WIN else "Healthy ✅")
    else:
        print("Problems found - see [x] above" if _WIN else "Problems found — see ✗ above ❌")
        print("Tip: `saitenka report --diagnostic-detail` bundles this + logs locally.")
        print("Detail can contain private text and paths; review before sharing.")


def print_report(
    report: Report, *, summary: bool = False, verbose: bool = False
) -> None:  # pragma: no cover — formatting/IO
    """Print the report. Three densities: ``summary`` shows only ``!``/``✗`` (installer/setup, which
    re-run doctor); default hides purely-informational ``info`` lines (platform, unset sockets, the
    full dict list) so a healthy run is short but every problem still shows verbatim; ``verbose``
    shows everything. ``--json`` always carries the full set."""
    print("[saitenka doctor]" if _WIN else "\033[1;36m[saitenka doctor]\033[0m")
    shown = _shown_checks(report, summary=summary, verbose=verbose)
    for c in shown:
        print(f"  {_GLYPH.get(c.status, '?')} {c.detail}")
    if summary and not shown:  # nothing but ✓ — one reassuring line instead of the full list
        print(f"  {_GLYPH['ok']} all {report.counts['ok']} checks passed")
    hidden = sum(1 for c in report.checks if c.info)
    if not summary and not verbose and hidden:  # make the collapsed lines discoverable
        print(f"  {_GLYPH['ok']} +{hidden} informational checks hidden — `--verbose` to show")
    _print_footer(report)
