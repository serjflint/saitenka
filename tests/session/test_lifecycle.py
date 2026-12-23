"""Non-destructive reinstall (preserve extras) + destructive uninstall (remove saitenka's data, never
mpv/ffmpeg). Path lookups + plugin removal are behind seams monkeypatched to tmp dirs — hermetic."""

from __future__ import annotations

import os
import stat

import pytest

import saitenka.app.lifecycle as lc
from saitenka.app.init_wizard import DEFAULT_CONFIG, write_config


def test_detect_extras_reads_importable_markers(monkeypatch):
    present = {"saitenka_deinflect", "jamdict"}  # telemetry (opentelemetry) absent
    monkeypatch.setattr(
        lc.importlib.util, "find_spec", lambda m: object() if m in present else None
    )
    assert lc.detect_extras() == ["deinflect", "jmdict"]  # sorted, telemetry dropped


def test_reinstall_attempts_ordering_by_source_and_ref():
    install = ["uv", "tool", "install", "--reinstall"]

    auto = lc.reinstall_attempts(
        ["telemetry", "deinflect"], github_ref="v0.5.0"
    )  # PyPI first, then GitHub@tag
    assert auto == [
        [*install, "saitenka[deinflect,telemetry]"],
        [
            *install,
            "saitenka[deinflect,telemetry] @ git+https://github.com/serjflint/saitenka.git@v0.5.0",
        ],
    ]
    assert lc.reinstall_attempts([], source="pypi") == [[*install, "saitenka"]]
    assert lc.reinstall_attempts([], source="github") == [
        [*install, "saitenka @ git+https://github.com/serjflint/saitenka.git"]
    ]


def test_update_command_is_uv_tool_upgrade():
    # upgrade (not install --reinstall) preserves the recorded extras/constraints automatically.
    assert lc.update_command() == ["uv", "tool", "upgrade", "saitenka"]


def test_resolve_uv_prefers_which_falls_back_to_bare_name(monkeypatch):
    monkeypatch.setattr(lc.shutil, "which", lambda _n: "/opt/uv/bin/uv")
    assert lc.resolve_uv() == "/opt/uv/bin/uv"
    monkeypatch.setattr(lc.shutil, "which", lambda _n: None)  # not on PATH → bare name
    assert lc.resolve_uv() == "uv"


def test_handoff_script_waits_on_pid_chains_attempts_and_self_deletes():
    attempts = [["uv", "tool", "upgrade", "saitenka"], ["uv", "tool", "install", "saitenka[x] @ y"]]
    script = lc.handoff_script(attempts, pid=4321)
    assert 'tasklist /fi "PID eq 4321"' in script and "goto wait" in script  # waits for us to exit
    # each attempt is fully quoted (the github spec has spaces) and they fall back with ||
    assert '"uv" "tool" "upgrade" "saitenka"' in script
    assert '"uv" "tool" "install" "saitenka[x] @ y"' in script
    assert " || " in script
    assert 'del "%~f0"' in script  # cleans up the temp script
    assert script.endswith("\r\n") and "\r\n" in script  # CRLF for cmd.exe


def test_latest_release_tag_parses_api_or_returns_none(monkeypatch):
    import io
    import json
    import urllib.request

    class _Resp(io.BytesIO):  # a urlopen() result usable as a context manager
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *_a, **_k: _Resp(json.dumps({"tag_name": "v0.5.0"}).encode()),
    )
    assert lc.latest_release_tag() == "v0.5.0"

    def _boom(*_a, **_k):
        raise OSError("offline")

    monkeypatch.setattr(urllib.request, "urlopen", _boom)
    assert lc.latest_release_tag() is None  # offline → None (caller falls back to main)


def _fake_dirs(monkeypatch, root):
    """Point every saitenka data dir at a distinct child of ``root`` and create them."""
    monkeypatch.setattr("saitenka.app.plugin.all_scripts_dirs", lambda: [root / "scripts"])
    dirs = {}
    for name in ("config", "data", "cache", "crash"):
        d = root / f"app-{name}"
        d.mkdir()
        dirs[name] = d
    import saitenka.app.crashlog as cl
    from saitenka.app import paths

    monkeypatch.setattr(paths, "config_dir", lambda: dirs["config"])
    monkeypatch.setattr(paths, "data_dir", lambda: dirs["data"])
    monkeypatch.setattr(paths, "cache_dir", lambda: dirs["cache"])
    monkeypatch.setenv("SAITENKA_CONFIG", str(dirs["config"] / "overlay.toml"))
    monkeypatch.setattr(cl, "crash_dir", lambda: dirs["crash"])
    return dirs


def test_uninstall_removes_all_saitenka_dirs_but_not_mpv(tmp_path, monkeypatch):
    dirs = _fake_dirs(monkeypatch, tmp_path)
    from saitenka.app import plugin

    script = plugin.install_plugin()
    removed = lc.uninstall(lambda _p: True)
    assert set(removed) == {*dirs.values(), script}
    assert all(not d.exists() for d in removed)


def test_uninstall_preserves_a_link_between_app_roots(tmp_path, monkeypatch):
    dirs = _fake_dirs(monkeypatch, tmp_path)
    dirs["config"].rmdir()
    dirs["config"].symlink_to(dirs["data"], target_is_directory=True)

    lc.uninstall(lambda _: True)
    assert dirs["config"].samefile(dirs["data"])


def test_uninstall_declined_removes_nothing(tmp_path, monkeypatch):
    dirs = _fake_dirs(monkeypatch, tmp_path)
    monkeypatch.setattr("saitenka.app.plugin.uninstall_plugin", lambda: None)
    removed = lc.uninstall(lambda _p: False)  # user says no
    assert removed == []
    assert all(d.exists() for d in dirs.values())  # nothing deleted


def test_uninstall_keep_dicts_preserves_the_data_dir(tmp_path, monkeypatch):
    dirs = _fake_dirs(monkeypatch, tmp_path)
    monkeypatch.setattr("saitenka.app.plugin.uninstall_plugin", lambda: None)
    removed = lc.uninstall(lambda _p: True, keep_dicts=True)
    assert dirs["data"] not in removed and dirs["data"].exists()  # dict DB kept
    assert not dirs["config"].exists() and not dirs["cache"].exists()  # the rest gone


@pytest.mark.parametrize(
    ("setting", "flags"), [("yes=true", []), ("yes=false", ["--yes"]), ("", [])]
)
def test_uninstall_requires_current_consent(tmp_path, monkeypatch, setting, flags):
    from saitenka.app import cli, plugin, prompt

    dirs = _fake_dirs(monkeypatch, tmp_path)
    script = tmp_path / "saitenka.lua"
    plugin.install_plugin(tmp_path)
    monkeypatch.setattr(plugin, "all_scripts_dirs", lambda: [tmp_path])
    monkeypatch.setattr(prompt, "confirm", lambda _: False)
    cfg = dirs["config"] / "overlay.toml"
    write_config(DEFAULT_CONFIG, lambda _: True, cfg)
    with cfg.open("a") as stream:
        stream.write(f"\n{setting}\n")
    monkeypatch.setenv("SAITENKA_CONFIG", str(cfg))
    cli.create_app()(["uninstall", *flags], exit_on_error=False, result_action="return_value")
    assert script.exists() == cfg.exists() == (not flags)


def test_setup_still_accepts_configured_yes(tmp_path, monkeypatch):
    from saitenka.app import cli

    cfg = _fake_dirs(monkeypatch, tmp_path)["config"] / "overlay.toml"
    cfg.write_text("yes = true")
    _, bound, _ = cli.create_app().parse_args(["setup"])
    assert bound.arguments["yes"] is True


def test_uninstall_shared_root_keeps_unrelated_files(tmp_path, monkeypatch):
    dirs = _fake_dirs(monkeypatch, tmp_path)
    other = dirs["config"] / "other.txt"
    other.write_text("unrelated")
    log = dirs["cache"] / "overlay.log"
    log.write_text("unrelated log")
    cfg = dirs["config"] / "overlay.toml"
    write_config(DEFAULT_CONFIG, lambda _: True, cfg)
    monkeypatch.setenv("SAITENKA_CONFIG", str(cfg))
    retained = []
    lc.uninstall(lambda _: True, remove_plugin=False, report=retained.append)
    assert log.read_text() == "unrelated log"
    assert any(str(log.parent) in line for line in retained)
    assert other.read_text() == "unrelated"
    assert not cfg.exists()


@pytest.mark.parametrize("owned", [True, False])
def test_uninstall_checks_the_selected_custom_config(tmp_path, monkeypatch, owned):
    _fake_dirs(monkeypatch, tmp_path)
    cfg = tmp_path / "custom.toml"
    monkeypatch.setenv("SAITENKA_CONFIG", str(cfg))
    if not owned:
        cfg.write_text('title = "shared"')
    write_config(DEFAULT_CONFIG, lambda _: True)
    retained = []

    lc.uninstall(lambda _: True, report=retained.append)

    assert cfg.exists() is not owned
    if not owned:
        assert any(str(cfg) in message for message in retained)


def test_uninstall_preserves_foreign_replacements(tmp_path, monkeypatch, capsys):
    import sqlite3
    from contextlib import closing

    from saitenka_dict import DictionaryDatabase

    from saitenka.app import cli, plugin

    dirs = _fake_dirs(monkeypatch, tmp_path)
    cfg = dirs["config"] / "overlay.toml"
    monkeypatch.setenv("SAITENKA_CONFIG", str(cfg))
    write_config(DEFAULT_CONFIG, lambda _: True, cfg)
    cfg.write_text('slang="term variants"\ntip_height=0.4\n[stream]\nbitrate=1000')
    db = dirs["data"] / "dictionaries.sqlite"
    DictionaryDatabase(db).initialize()
    db.unlink()
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE dictionaries(import_order, revision)")
        conn.execute("INSERT INTO dictionaries VALUES (1, 'other')")
        conn.commit()
    script = plugin.install_plugin()
    script.write_text('local SAITENKA_BIN = "custom"')
    report = dirs["crash"] / "crash-other.log"
    report.write_text("saitenka notes")
    original = {p: p.read_bytes() for p in (db, cfg, script, report)}

    cli.create_app()(["uninstall", "--yes"], exit_on_error=False, result_action="return_value")

    for path, content in original.items():
        assert path.read_bytes() == content
    output = capsys.readouterr().out
    assert all(str(p.parent) in output for p in original)


def test_uninstall_rejects_another_marked_config_at_the_confirmed_path(tmp_path, monkeypatch):
    cfg = _fake_dirs(monkeypatch, tmp_path)["config"] / "overlay.toml"
    other = tmp_path / "other.toml"
    write_config(DEFAULT_CONFIG, lambda _: True, cfg)
    write_config(DEFAULT_CONFIG, lambda _: True, other)

    def replace_before_confirming(_prompt):
        other.replace(cfg)
        return True

    with pytest.raises(OSError, match="targets changed"):
        lc.uninstall(replace_before_confirming)
    assert cfg.exists()


def test_keep_dicts_checks_route_again_after_confirmation(tmp_path, monkeypatch):
    dirs = _fake_dirs(monkeypatch, tmp_path)
    cfg = dirs["config"] / "overlay.toml"
    write_config(DEFAULT_CONFIG, lambda _: True, cfg)
    route = dirs["data"] / "dictionaries.sqlite"

    def redirect_before_confirming(_prompt):
        route.symlink_to(cfg)
        return True

    with pytest.raises(OSError, match="targets changed"):
        lc.uninstall(redirect_before_confirming, keep_dicts=True)
    assert route.is_file()


@pytest.mark.integration
@pytest.mark.timeout(5)
@pytest.mark.parametrize("existing", [False, True])
def test_uninstall_cli_leaves_shared_cache_untouched(tmp_path, existing):
    import os
    import subprocess
    import sys

    cache = tmp_path / "shared"
    if existing:
        (cache / "crashes").mkdir(parents=True)
    env = dict(
        os.environ,
        SAITENKA_CONFIG=str(tmp_path / "config.toml"),
        SAITENKA_HOME=str(tmp_path / "home"),
        SAITENKA_DATA_DIR=str(tmp_path / "data"),
        SAITENKA_CACHE_DIR=str(cache),
        MPV_HOME=str(tmp_path / "mpv"),
        APPDATA=str(tmp_path),
    )
    subprocess.run(
        [sys.executable, "-m", "saitenka.app.cli", "uninstall", "--yes"], env=env, check=True
    )
    assert list(cache.rglob("*")) == ([cache / "crashes"] if existing else [])


def test_uninstall_rechecks_ownership_after_confirmation(tmp_path, monkeypatch):
    from saitenka.app import plugin

    dirs = _fake_dirs(monkeypatch, tmp_path)
    cfg = dirs["config"] / "overlay.toml"
    monkeypatch.setenv("SAITENKA_CONFIG", str(cfg))
    write_config(DEFAULT_CONFIG, lambda _: True, cfg)
    script = plugin.install_plugin()

    def replace_before_confirming(_prompt):
        cfg.write_text('title = "other"')
        return True

    with pytest.raises(OSError, match="targets changed"):
        lc.uninstall(replace_before_confirming)
    assert script.exists() and cfg.read_text() == 'title = "other"'


def test_updating_existing_files_does_not_claim_ownership(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    from saitenka.app.session_stats import SessionStore

    dirs = _fake_dirs(monkeypatch, tmp_path)
    cfg = dirs["config"] / "overlay.toml"
    monkeypatch.setenv("SAITENKA_CONFIG", str(cfg))
    cfg.write_text('title = "other"')
    write_config(DEFAULT_CONFIG, lambda _: True, cfg)
    db = dirs["data"] / "sessions.sqlite"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE unrelated(value)")
    SessionStore(db).close()

    lc.uninstall(lambda _: True, remove_plugin=False)

    assert cfg.exists() and db.exists()


def test_uninstall_keeps_stores_initialized_over_existing_empty_files(tmp_path, monkeypatch):
    from saitenka_dict import DictionaryDatabase

    from saitenka.app.session_stats import SessionStore

    data = _fake_dirs(monkeypatch, tmp_path)["data"]
    sessions = data / "sessions.sqlite"
    dictionary = data / "dictionaries.sqlite"
    sessions.touch()
    dictionary.touch()
    SessionStore(sessions).close()
    DictionaryDatabase(dictionary).initialize()

    lc.uninstall(lambda _: True)
    assert sessions.exists() and dictionary.exists()


def test_uninstall_preserves_database_with_dangling_sidecar(tmp_path, monkeypatch):
    from saitenka.app.session_stats import SessionStore

    data = _fake_dirs(monkeypatch, tmp_path)["data"]
    db = data / "sessions.sqlite"
    SessionStore(db).close()
    (data / "sessions.sqlite-wal").symlink_to(tmp_path / "offline")
    lc.uninstall(lambda _: True)
    assert db.exists()


def test_uninstall_removes_closed_application_stores(tmp_path, monkeypatch):
    from saitenka.app import crashlog
    from saitenka.app.backlog import BacklogStore
    from saitenka.app.features.mining.mined_store import MinedCardStore
    from saitenka.app.render_cache import RenderCache
    from saitenka.app.session_stats import SessionStore
    from saitenka.mask_atlas import MaskAtlas

    dirs = _fake_dirs(monkeypatch, tmp_path)
    BacklogStore(dirs["data"] / "backlog.sqlite").close()
    MinedCardStore(dirs["data"] / "mined.sqlite").close()
    SessionStore(dirs["data"] / "sessions.sqlite").close()
    RenderCache(dirs["cache"] / "render-cache.sqlite", max_bytes=1024).close()
    MaskAtlas(dirs["cache"] / "mask-atlas.sqlite").close()
    crashlog.write_report("test", "example")

    lc.uninstall(lambda _: True, remove_plugin=False)

    assert all(not d.exists() for d in dirs.values())


def test_keep_dicts_preserves_aliased_store(tmp_path, monkeypatch):
    from saitenka.app.backlog import BacklogStore

    data = _fake_dirs(monkeypatch, tmp_path)["data"]
    store = data / "backlog.sqlite"
    BacklogStore(store).close()
    alias = data / "BACKLOG.SQLITE"
    if not alias.exists():
        alias.hardlink_to(store)
    route = data / "dictionaries.sqlite"
    route.symlink_to(alias)

    lc.uninstall(lambda _: True, keep_dicts=True)
    assert route.samefile(store)


@pytest.mark.parametrize(("linked", "keep"), [(False, True), (True, True), (False, False)])
def test_keep_dicts_preserves_nested_route(tmp_path, monkeypatch, linked, keep):
    import dicthelp
    from saitenka_dict import DictionaryDatabase

    from saitenka.app.dictdb import DictionaryDb
    from saitenka.app.dictionary import DictionarySet

    dirs = _fake_dirs(monkeypatch, tmp_path)
    route = dirs["config"] / "nested"
    if linked:
        route.symlink_to(dirs["data"], target_is_directory=True)
    else:
        route.mkdir()
    dirs["data"] = route
    path = route / "dictionaries.sqlite"
    archive = dicthelp.term_zip(tmp_path / "D.zip", "D", [("猫", "ねこ", ["cat"])])
    # App initialization precedes package import. A later read-only lookup can leave WAL sidecars.
    db = DictionaryDb.open(path)
    DictionaryDatabase(db.path).import_dictionary(archive)

    lc.uninstall(lambda _: True, keep_dicts=keep, remove_plugin=False)

    assert path.exists() == keep
    if keep:
        assert DictionarySet.from_db(DictionaryDb.open(path), ["D"]).has_term("猫")
    assert dirs["cache"].exists() == linked


def test_plugin_only_uninstall_reports_removal(tmp_path, monkeypatch):
    from saitenka.app import plugin

    dirs = _fake_dirs(monkeypatch, tmp_path)
    for root in dirs.values():
        root.rmdir()
    monkeypatch.setattr(plugin, "all_scripts_dirs", lambda: [tmp_path / "mpv" / "scripts"])
    script = plugin.install_plugin()
    assert lc.uninstall(lambda _: True) == [script]
    assert not script.exists()


@pytest.mark.parametrize("target", ["config", "plugin"])
def test_uninstall_preserves_replacement_during_backup(tmp_path, monkeypatch, target):
    from saitenka.app import paths, plugin

    cfg = _fake_dirs(monkeypatch, tmp_path)["config"] / "overlay.toml"
    write_config(DEFAULT_CONFIG, lambda _: True, cfg)
    script = plugin.install_plugin()
    replaced = cfg if target == "config" else script
    backup = paths.write_backup

    def save_during_backup(source, directory, timestamp):
        copy = backup(source, directory, timestamp)
        replacement = tmp_path / "edited"
        replacement.write_text("custom")
        replacement.replace(replaced)
        return copy

    monkeypatch.setattr(paths, "write_backup", save_during_backup)
    with pytest.raises(OSError, match="changed"):
        lc.uninstall(lambda _: True)
    assert replaced.read_text() == "custom"


def test_uninstall_keeps_unreadable_config_and_reports_launcher_backup(tmp_path, monkeypatch):
    from pathlib import Path

    from saitenka.app import plugin

    cfg = _fake_dirs(monkeypatch, tmp_path)["config"] / "overlay.toml"
    cfg.write_text("custom")
    script = plugin.install_plugin()
    original = Path.open

    def deny_config(path, *args, **kwargs):
        if path == cfg:
            raise PermissionError("private")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_config)
    messages = []
    lc.uninstall(lambda _: True, report=messages.append)
    assert cfg.exists() and not script.exists()
    (backup,) = (tmp_path / "saitenka-backups").glob("*.bak")
    assert all(any(str(p) in line for line in messages) for p in (backup, cfg))


def test_uninstall_reports_dangling_launcher(tmp_path, monkeypatch):
    from saitenka.app import plugin

    _fake_dirs(monkeypatch, tmp_path)
    script = plugin.install_plugin()
    script.unlink()
    script.symlink_to(tmp_path / "missing")
    retained = []
    lc.uninstall(lambda _: True, report=retained.append)
    assert script.is_symlink() and any(str(script) in entry for entry in retained)


def test_uninstall_with_malformed_config_still_removes_launcher(tmp_path, monkeypatch):
    from saitenka.app import cli, plugin

    cfg = _fake_dirs(monkeypatch, tmp_path)["config"] / "overlay.toml"
    cfg.write_text("invalid = [")
    script = plugin.install_plugin()
    cli.create_app()(["uninstall", "--yes"], exit_on_error=False, result_action="return_value")
    assert cfg.exists() and not script.exists()


@pytest.mark.parametrize("command", ["uninstall", "uninstall-plugin"])
def test_inaccessible_launcher_directory_reports_incomplete(tmp_path, monkeypatch, capsys, command):
    import os

    from saitenka.app import cli, plugin

    _fake_dirs(monkeypatch, tmp_path)
    script = plugin.install_plugin()

    def deny_launcher(original):
        def guarded(path, *args, **kwargs):
            if str(path) == str(script):
                raise PermissionError("scripts inaccessible")
            return original(path, *args, **kwargs)

        return guarded

    args = [command, "--yes"] if command == "uninstall" else [command]
    with monkeypatch.context() as denied:
        denied.setattr(os, "stat", deny_launcher(os.stat))
        denied.setattr(os, "lstat", deny_launcher(os.lstat))
        result = cli.create_app()(args, exit_on_error=False, result_action="return_value")
    assert result == 1 and "scripts inaccessible" in capsys.readouterr().err
    assert script.exists()


def test_uninstall_reports_filesystem_failure(tmp_path, monkeypatch, capsys):
    from saitenka.app import plugin
    from saitenka.app.commands.lifecycle import uninstall

    _fake_dirs(monkeypatch, tmp_path)
    script = plugin.install_plugin()

    def refuse(_directory, **_kwargs):
        raise PermissionError("backup refused")

    monkeypatch.setattr(plugin, "uninstall_plugin", refuse)
    assert uninstall(yes=True) != 0
    assert script.exists()
    assert "backup refused" in capsys.readouterr().err


def test_uninstall_preserves_ambiguous_config_and_expanded_root(tmp_path, monkeypatch):
    dirs = _fake_dirs(monkeypatch, tmp_path)
    monkeypatch.setenv("PARENT", str(tmp_path))
    monkeypatch.setenv("SAITENKA_CACHE_DIR", "$PARENT/app-cache")
    cfg = dirs["config"] / "overlay.toml"
    cfg.write_text("[profiles.stream]\nbitrate=1000")
    monkeypatch.setenv("SAITENKA_CONFIG", str(cfg))
    lc.uninstall(lambda _: True, remove_plugin=False)
    assert cfg.exists() and dirs["cache"].is_dir()


def test_uninstall_preserves_traversal_to_explicit_data_directory(tmp_path, monkeypatch):
    dirs = _fake_dirs(monkeypatch, tmp_path)
    dirs["data"] = dirs["config"] / ".." / dirs["data"].name
    monkeypatch.setenv("SAITENKA_DATA_DIR", str(dirs["data"]))
    lc.uninstall(lambda _: True, remove_plugin=False)
    assert dirs["data"].is_dir()


def test_keep_dicts_preserves_empty_directory_traversed_by_data_path(tmp_path, monkeypatch):
    from saitenka_dict import DictionaryDatabase

    dirs = _fake_dirs(monkeypatch, tmp_path)
    dirs["data"] = dirs["crash"] / ".."
    path = dirs["data"] / "dictionaries.sqlite"
    DictionaryDatabase(path).initialize()

    lc.uninstall(lambda _: True, keep_dicts=True, remove_plugin=False)
    assert path.is_file()


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory sync")
def test_launcher_survives_backup_directory_sync_failure(tmp_path, monkeypatch):
    from saitenka.app import plugin

    scripts = tmp_path / "scripts"
    launcher = plugin.install_plugin(scripts)
    original = launcher.read_bytes()
    sync = os.fsync

    def fail_directory_sync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("directory sync failed")
        sync(fd)

    monkeypatch.setattr(os, "fsync", fail_directory_sync)
    with pytest.raises(OSError, match="directory sync failed"):
        plugin.uninstall_plugin(scripts)
    assert launcher.read_bytes() == original


def test_reinstall_preserves_native_extras(monkeypatch):
    modules = {"resvg_py", "taffylite", "libasslite", "libasslite_bundle"}
    monkeypatch.setattr(
        lc.importlib.util, "find_spec", lambda name: True if name in modules else None
    )
    assert set(lc.detect_extras()) == {
        "images",
        "layout-engine",
        "subtitle-geometry",
        "subtitle-geometry-bundle",
    }


def test_reinstall_prefers_recorded_request_to_imports(tmp_path, monkeypatch):
    import sys

    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    (tmp_path / "uv-receipt.toml").write_text(
        '[tool]\nrequirements = [{name="saitenka", extras=["full", "linux-keyring"]}]'
    )
    monkeypatch.setattr(lc.importlib.util, "find_spec", lambda _: None)
    for command in lc.reinstall_attempts(lc.detect_extras()):
        assert command[-1].startswith("saitenka[full,linux-keyring]")


def test_receiptless_linux_reinstall_keeps_optional_keyring(monkeypatch, tmp_path):
    monkeypatch.setattr(lc.sys, "prefix", str(tmp_path))
    monkeypatch.setattr(lc.sys, "platform", "linux")
    monkeypatch.setattr(lc.sys, "version_info", (3, 15))
    monkeypatch.setattr(
        lc.importlib.util, "find_spec", lambda name: True if name == "keyring" else None
    )
    assert lc.detect_extras() == ["linux-keyring"]
