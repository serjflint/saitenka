"""Stage 17b: the `saitenka setup` wizard — installer logic in Python, not shell.

Fully unit-tested with MOCKED package managers and fake home dirs; the shell stubs only bootstrap uv
and hand off to this. Non-destructive: inventory-first, confirm-first, ``--yes``/``--dry-run``,
resumable (re-run skips satisfied steps). No real installs, no network.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from saitenka.app import setup_wizard as sw

# --- package-manager selection ---------------------------------------------------------------


def test_macos_uses_brew(monkeypatch):
    monkeypatch.setattr(sw.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(
        sw.shutil, "which", lambda n: "/opt/homebrew/bin/brew" if n == "brew" else None
    )
    plan = sw.install_plan(["mpv", "ffmpeg"])
    assert plan.manager == "brew"
    assert plan.commands and all(c[:2] == ["brew", "install"] for c in plan.commands)


def test_windows_prefers_winget_then_choco_then_scoop(monkeypatch):
    monkeypatch.setattr(sw.platform, "system", lambda: "Windows")
    present = {"scoop"}
    monkeypatch.setattr(sw.shutil, "which", lambda n: "x" if n in present else None)
    assert sw.install_plan(["mpv"]).manager == "scoop"
    present.add("choco")
    assert sw.install_plan(["mpv"]).manager == "choco"
    present.add("winget")
    assert sw.install_plan(["mpv"]).manager == "winget"


def test_linux_prints_hints_no_autoinstall(monkeypatch):
    monkeypatch.setattr(sw.platform, "system", lambda: "Linux")
    monkeypatch.setattr(sw.shutil, "which", lambda _n: None)
    plan = sw.install_plan(["mpv", "ffmpeg"])
    assert plan.manager is None  # Linux: never auto-install
    assert plan.commands == []
    assert plan.hint and "mpv" in plan.hint


def test_no_manager_available(monkeypatch):
    monkeypatch.setattr(sw.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(sw.shutil, "which", lambda _n: None)
    plan = sw.install_plan(["mpv"])
    assert plan.manager is None
    assert plan.hint  # tells the user how to get brew


# --- inventory -------------------------------------------------------------------------------


def test_full_wizard_installs_only_missing_tools(monkeypatch, capsys):
    monkeypatch.setattr(sw, "_present", lambda tool: tool != "ffmpeg")
    monkeypatch.setattr(sw.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(sw.shutil, "which", lambda name: "/bin/brew" if name == "brew" else None)
    installs = []
    monkeypatch.setattr(sw, "_run_cmd", installs.append)
    monkeypatch.setattr(sw, "ensure_mpv_path", lambda _confirm: None)
    for name in ("_run_init", "_offer_anki", "_offer_import", "_offer_plugin"):
        monkeypatch.setattr(sw, name, lambda _confirm: None)
    monkeypatch.setattr(sw, "_run_doctor", lambda: SimpleNamespace(exit_code=0))

    assert sw.run_setup(yes=True, dry_run=False) == 0
    assert installs == [["brew", "install", "ffmpeg"]]
    output = capsys.readouterr().out
    assert f"{sw._OK} mpv" in output and f"{sw._FAIL} ffmpeg" in output


def test_present_mpv_routes_through_find_mpv(monkeypatch):
    """mpv presence uses find_mpv (knows C:\\mpv / mpv.net / registry), not bare PATH — the fix for the
    winget-crash loop when mpv is installed off-PATH."""
    from saitenka.mpvio import discover

    monkeypatch.setattr(sw.shutil, "which", lambda _n: None)  # nothing on PATH
    monkeypatch.setattr(discover, "find_mpv", lambda _config_path=None: "C:\\mpv\\mpv.exe")
    assert sw._present("mpv") is True
    monkeypatch.setattr(discover, "find_mpv", lambda _config_path=None: None)
    assert sw._present("mpv") is False


# --- step running (mocked subprocess boundary) -----------------------------------------------


def test_run_install_dry_run_executes_nothing(monkeypatch):
    calls = []
    monkeypatch.setattr(sw, "_present", lambda _t: False)  # force both tools "missing"
    monkeypatch.setattr(sw, "_run_cmd", lambda cmd: calls.append(cmd))
    monkeypatch.setattr(sw.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(sw.shutil, "which", lambda n: "/bin/brew" if n == "brew" else None)
    n = sw.do_install(["mpv", "ffmpeg"], dry_run=True, confirm=lambda _p: True)
    assert calls == []  # dry-run runs nothing
    assert n == 2  # but reports what it WOULD install


def test_run_install_declined_executes_nothing(monkeypatch):
    calls = []
    monkeypatch.setattr(sw, "_present", lambda _t: False)
    monkeypatch.setattr(sw, "_run_cmd", lambda cmd: calls.append(cmd))
    monkeypatch.setattr(sw.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(sw.shutil, "which", lambda n: "/bin/brew" if n == "brew" else None)
    n = sw.do_install(["mpv"], dry_run=False, confirm=lambda _p: False)
    assert calls == []
    assert n == 0


def test_run_install_confirmed_invokes_manager(monkeypatch):
    calls = []
    monkeypatch.setattr(sw, "_present", lambda _t: False)
    monkeypatch.setattr(sw, "_run_cmd", lambda cmd: calls.append(cmd))
    monkeypatch.setattr(sw.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(sw.shutil, "which", lambda n: "/bin/brew" if n == "brew" else None)
    sw.do_install(["mpv"], dry_run=False, confirm=lambda _p: True)
    assert calls == [["brew", "install", "mpv"]]


def test_do_install_continues_and_survives_a_failed_manager(monkeypatch):
    """A package manager exiting non-zero (winget already-installed / declined) must NOT crash setup —
    the other tools still install and the count reflects only the successes."""
    monkeypatch.setattr(sw, "_present", lambda _t: False)
    monkeypatch.setattr(sw.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(sw.shutil, "which", lambda n: "/bin/brew" if n == "brew" else None)

    def _run(cmd):
        if "mpv" in cmd:
            raise sw.subprocess.CalledProcessError(1, cmd)  # mpv install fails
        # ffmpeg succeeds

    monkeypatch.setattr(sw, "_run_cmd", _run)
    n = sw.do_install(["mpv", "ffmpeg"], dry_run=False, confirm=lambda _p: True)
    assert n == 1  # ffmpeg installed; the mpv failure was swallowed, not raised


def test_setup_dry_run_stops_before_configuration(monkeypatch, capsys):
    monkeypatch.setattr(sw, "_present", lambda _tool: True)
    for step in ("_run_init", "_offer_anki", "_offer_import", "_offer_plugin", "_run_doctor"):
        monkeypatch.setattr(sw, step, lambda *_: pytest.fail("dry run entered setup"))

    assert sw.run_setup(yes=True, dry_run=True) == 0
    assert "plugin" in capsys.readouterr().out


@pytest.mark.parametrize("status", [0, 1])
def test_full_wizard_resumable_skips_satisfied(monkeypatch, status):
    """Everything already present → the wizard installs nothing and still reaches doctor/init."""
    monkeypatch.setattr(sw.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(sw, "_present", lambda _t: True)  # all tools present
    installs = []
    monkeypatch.setattr(sw, "_run_cmd", lambda cmd: installs.append(cmd))
    ran = {"doctor": False, "init": False}

    def _fake_doctor():  # the wizard branches on the returned report's exit_code
        ran["doctor"] = True
        return SimpleNamespace(exit_code=status)

    monkeypatch.setattr(sw, "_run_doctor", _fake_doctor)
    monkeypatch.setattr(
        sw,
        "_run_init",
        lambda _confirm: ran.__setitem__("init", True),  # noqa: FBT003  # dict.__setitem__'s own signature
    )
    monkeypatch.setattr(sw, "_offer_anki", lambda _confirm: None)
    monkeypatch.setattr(sw, "_offer_import", lambda _confirm: None)
    monkeypatch.setattr(sw, "_offer_plugin", lambda _confirm: None)
    rc = sw.run_setup(yes=True, dry_run=False)
    assert rc == status
    assert installs == []  # nothing to install
    assert ran["doctor"] and ran["init"]


def test_anki_config_fragment():
    """The wizard's Anki choices → config: [known] deck→field (coloring), [mine] merged over existing."""
    from saitenka.app.setup_wizard import anki_config_fragment as f

    frag = f("Known", "Entry", "My::Mine", "Lapis", existing_mine={"key": "Ctrl+m"})
    assert frag == {
        "known": {"Known": ["Entry"]},
        # existing key preserved; card_kind defaults to word-and-sentence
        "mine": {
            "key": "Ctrl+m",
            "deck": "My::Mine",
            "model": "Lapis",
            "card_kind": "word-and-sentence",
        },
    }
    # no deck → no [known]; an explicit card_kind is written through
    assert f("", "", "D", "M", card_kind="sentence") == {
        "mine": {"deck": "D", "model": "M", "card_kind": "sentence"}
    }
    assert f("K", "", "D", "M")["known"] == {"K": ["Expression"]}  # blank field → default


def test_anki_config_fragment_writes_guided_field_map():
    """The guided [mine].fields map is written through; None leaves any existing map untouched."""
    from saitenka.app.setup_wizard import anki_config_fragment as f

    fields = {"expression": "Front", "reading": "Reading"}
    frag = f("", "", "D", "Basic Yomi", card_kind="none", fields=fields)
    assert frag["mine"]["fields"] == fields
    # None → don't clobber an existing map carried in existing_mine
    keep = f("", "", "D", "M", existing_mine={"fields": {"expression": "Front"}}, fields=None)
    assert keep["mine"]["fields"] == {"expression": "Front"}


def test_default_field_for_prefers_existing_then_name_match_then_first():
    """Re-setup shows the current mapping as the default; a fresh map name-matches (Reading->Reading,
    audio->SentenceAudio) and pins the mandatory expression to the first field so it's never empty."""
    from saitenka.app.setup_wizard import _default_field_for as d

    real = ["Front", "Back", "Sentence", "Reading", "Picture", "SentenceAudio"]
    # existing (valid) mapping wins — the "current values as defaults on re-setup" contract
    assert d("expression", real, {"expression": "Back"}, first=True) == "Back"
    # fresh: name match
    assert d("reading", real, {}, first=False) == "Reading"
    assert d("audio", real, {}, first=False) == "SentenceAudio"  # substring match
    # mandatory expression with no match → the first field (never empty → Anki won't reject)
    assert d("expression", real, {}, first=True) == "Front"
    # skippable with no match → "" (offers skip)
    assert d("glossary", ["Front", "Reading"], {}, first=False) == ""
    # a stale existing target no longer on the note type is ignored, not returned
    assert d("reading", real, {"reading": "Gone"}, first=False) == "Reading"


def test_prompt_card_kind_defaults_none_for_non_preset(monkeypatch):
    """A non-preset note type has no IsXxxCard flag field, so writing one blocks the add — default the
    kind to 'none'; a preset keeps word-and-sentence; an existing choice always wins."""
    seen = {}

    def _fake_select(_msg, _choices, *, default=""):
        seen["default"] = default
        return default

    monkeypatch.setattr(sw.prompt, "select", _fake_select)
    sw._prompt_card_kind({}, "Basic (optional reversed card) Yomi")
    assert seen["default"] == "none"
    sw._prompt_card_kind({}, "Lapis")
    assert seen["default"] == "word-and-sentence"
    sw._prompt_card_kind({"card_kind": "sentence"}, "Basic Yomi")  # existing wins
    assert seen["default"] == "sentence"


def test_resolve_mpv_input_accepts_exe_strips_quotes_and_scans_dir(tmp_path):
    exe = tmp_path / ("mpv.exe" if sw.sys.platform == "win32" else "mpv")
    exe.write_text("")
    exe.chmod(0o755)
    assert sw._resolve_mpv_input(str(exe)) == str(exe)  # direct path
    assert sw._resolve_mpv_input(f'"{exe}"') == str(exe)  # Windows "Copy as path" quotes stripped
    assert sw._resolve_mpv_input(str(tmp_path)) == str(exe)  # a DIR → finds the binary inside
    assert sw._resolve_mpv_input("") is None
    assert sw._resolve_mpv_input(str(tmp_path / "nope")) is None  # non-existent → None


def test_rank_decks_biggest_first():
    from saitenka.app.setup_wizard import rank_decks

    assert rank_decks(["A", "B", "C"], {"A": 10, "B": 500, "C": 0}) == ["B", "A", "C"]
    assert rank_decks(["z", "a"], {}) == ["a", "z"]  # unknown sizes → alphabetical


def test_default_known_deck_prefers_saitenka_known_then_largest():
    from saitenka.app.setup_wizard import default_known_deck as d

    # Saitenka::Known wins even when empty (it's the config convention)
    assert d(["Big", "Saitenka::Known"], {"Big": 999, "Saitenka::Known": 0}) == "Saitenka::Known"
    # any ::Known leaf is next
    assert d(["Big", "JP::Known"], {"Big": 999, "JP::Known": 3}) == "JP::Known"
    # else the largest non-empty, non-Default deck
    assert d(["Default", "Vocab", "Small"], {"Default": 5, "Vocab": 800, "Small": 10}) == "Vocab"
    # nothing qualifies → '' so the caller offers skip
    assert d(["Default"], {"Default": 5}) == ""
    assert d(["Empty"], {"Empty": 0}) == ""


def test_intersect_default_only_keeps_available():
    from saitenka.app.setup_wizard import intersect_default as pick

    assert pick("Lapis", ["Lapis", "Basic"]) == "Lapis"  # preferred exists → kept
    assert pick("Lapis", ["Basic", "Cloze"]) == "Basic"  # absent → first real note type
    assert pick("Lapis", []) == ""  # nothing installed → no default


def test_default_known_deck_prefers_mining_deck_over_largest():
    from saitenka.app.setup_wizard import default_known_deck as d

    # a single-deck user's mining deck becomes the known default, even when a bigger deck exists
    assert d(["Mine", "Big"], {"Mine": 3, "Big": 999}, prefer="Mine") == "Mine"
    # a real ::Known deck still wins over the mining deck
    assert d(["Mine", "JP::Known"], {"Mine": 3, "JP::Known": 1}, prefer="Mine") == "JP::Known"
    # prefer that isn't an actual deck is ignored → falls through to the largest
    assert d(["Big", "Small"], {"Big": 9, "Small": 1}, prefer="Ghost") == "Big"


def test_guided_remap_clears_skipped_field(tmp_path, monkeypatch):
    from saitenka.app import anki, prompt
    from saitenka.app.config import load_config
    from saitenka.app.mining_config import mine_config_from

    cfg = tmp_path / "overlay.toml"
    cfg.write_text(
        '[known]\nKeep = ["Word"]\n[mine]\ndeck = "Deck"\nmodel = "Custom"\nkey = "Ctrl+m"\n'
        '[mine.fields]\nexpression = "Word" # keep me\nreading = "Original"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("SAITENKA_CONFIG", str(cfg))

    class FakeAnki:
        def _call(self, action, **_params):
            return {
                "deckNames": ["Deck"],
                "modelNames": ["Custom"],
                "deckNamesAndIds": {},
                "getDeckStats": {},
                "modelFieldNames": ["Word", "Original"],
            }[action]

    monkeypatch.setattr(anki, "Anki", FakeAnki)
    monkeypatch.setattr(anki, "anki_reachable", lambda: True)
    monkeypatch.setattr(prompt, "autocomplete", lambda *_args, default: default)
    monkeypatch.setattr(
        prompt,
        "select",
        lambda label, _choices, default: "(skip)" if label.strip() == "reading?" else default,
    )

    sw._offer_anki(lambda question: "Configure" in question)

    saved = load_config(cfg)
    assert mine_config_from(saved["mine"]).fields == {"expression": "Word"}
    assert "# keep me" in cfg.read_text()
    assert saved["mine"]["key"] == "Ctrl+m"
    assert saved["known"] == {"Keep": ["Word"]}


def test_setup_respects_configured_mpv(tmp_path, monkeypatch):
    from saitenka.mpvio import discover

    cfg = tmp_path / "overlay.toml"
    cfg.write_text('mpv_path = "/custom/mpv"')
    monkeypatch.setenv("SAITENKA_CONFIG", str(cfg))
    monkeypatch.setattr(discover, "find_mpv", lambda path=None: path)
    assert sw.missing_tools(["mpv"]) == []
