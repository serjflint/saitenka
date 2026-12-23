"""The live in-overlay profile switcher (#254 phase 5, D8): a keybind cycles the active reading profile
mid-session, re-resolving the reader's identity (tokenizer + languages + provider gating) atomically. The
default single-profile path is inert. The swap coordinates with the background episode-warm so a worker
mid-tokenize with the OLD tokenizer can't land a stale-language entry after the cache was cleared.

Default tier: the only boundary crossed is the in-process FakeIPC (the project's `integration` marker is
for a real subprocess/socket/filesystem — none touched here; mirrors test_tokenizer / test_episode_warm).
"""

from __future__ import annotations

from concurrent.futures import Future

import pytest
from dicthelp import load_set, term_zip
from saitenka_subtitles import CueIndex, parse_srt
from saitenka_tokenize.japanese import Token
from saitenka_tokenize.languages import MAIN_LANG, ReaderLanguages
from saitenka_tokenize.registry import register_tokenizer
from session_builder import TestSession, build_session
from util import (
    FakeIPC,
    await_ready,
    keybind_registry,
    overlay_frame,
    press,
    session_gateway,
)

from saitenka.app import bindings as app_bindings
from saitenka.app.config import ReaderOptions
from saitenka.app.features.profiles.profile_controller import (
    ProfileAftermath,
    ProfileController,
    ProfileInvalidation,
    ProfileSubtitles,
    ProfileSwitchStatus,
)
from saitenka.app.features.tooltip.tooltip_panel import entry_for_tok
from saitenka.app.overlay_ids import OverlayId
from saitenka.app.profiles import DEFAULT_PROFILE, Profile
from saitenka.app.session.factory import (
    SessionIdentity,
    SessionInfrastructure,
    SessionServices,
)
from saitenka.app.subtitle_providers import enabled_providers_for, register_provider
from saitenka.app.subtitle_render import NullRenderer
from saitenka.mpvio.ipc import IPCRequest
from saitenka.runtime.events import SubtitleLanguageChanged

_FR = Profile(name="fr", langs=ReaderLanguages(main="fr", second="en"), tokenizer="latin")
# A real French profile carries its own slang (resolve_profile derives "fr" from the language) — that is
# what makes a live cycle re-select the fr subtitle track. The bare _FR above (slang=None) keeps the
# ambient track, so the identity-focused tests above stay track-agnostic.
_FR_SUBS = Profile(
    name="fr", langs=ReaderLanguages(main="fr", second="en"), tokenizer="latin", slang="fr"
)
_FR_DE_SUBS = Profile(
    name="fr-de", langs=ReaderLanguages(main="fr", second="de"), tokenizer="latin", slang="fr"
)
_JP_DE_SUBS = Profile(
    name="jp-de", langs=ReaderLanguages(main="jp", second="de"), tokenizer="unidic"
)
_BROKEN = Profile(name="de", langs=ReaderLanguages(main="de", second="en"), tokenizer="nonexistent")
_JA_FR_TRACKS = [{"type": "sub", "id": 1, "lang": "jpn"}, {"type": "sub", "id": 6, "lang": "fr"}]


class _MinimalTokenizer:
    """A no-morphology strategy identifiable by ``name``; one content token per line so a warmed cue is
    a non-empty (hence cacheable) entry."""

    def __init__(self, name: str) -> None:
        self.name = name

    def tokenize(self, line, *, strip_furigana=True, merge=True):  # noqa: ARG002
        surface = line or self.name
        return [Token(surface=surface, lemma=surface, reading="", pos="名詞", start=0, end=1)]

    def is_content(self, _token):
        return True

    def is_skippable(self, token):
        return not token.surface.strip()

    def query_token(self, _query):
        return None

    def inflected_in(self, tokens, index):
        return tokens[index].surface

    def phrase_terms(self, _tokens, _index, _has_term):
        return None

    def merge_dict_compounds(self, tokens, _exists):
        return tokens


class _TaggedTokenizer(_MinimalTokenizer):
    def tokenize(self, line, *, strip_furigana=True, merge=True):  # noqa: ARG002
        return [Token(surface=line, lemma=self.name, reading="", pos="名詞", start=0, end=1)]


@pytest.fixture
def _restore_tokenizer_registry():
    import saitenka_tokenize.registry as mod

    saved = dict(mod._FACTORIES)
    yield
    mod._FACTORIES.clear()
    mod._FACTORIES.update(saved)


def _headless(request, profile=None, profiles=None, *, ipc=None) -> TestSession:
    """A headless SessionController with a gateway behind it, both closed when the test ends.

    Takes `request` because the helper builds the resources, so the helper registers their teardown
    — nine call sites each remembering to close two things is nine chances to leak a session, and a
    leaked session is threads that outlive the test and exhaust the pool at `-n auto`.
    """
    ipc = ipc if ipc is not None else FakeIPC()
    gateway = session_gateway(ipc)  # selection issues correlated commands
    request.addfinalizer(gateway.close)
    reader = build_session(
        ipc,
        infrastructure=SessionInfrastructure(renderer=NullRenderer()),
        identity=SessionIdentity(
            profile=profile,
        ),
    )
    request.addfinalizer(
        reader.close
    )  # LIFO: the SessionController closes before the gateway it publishes to
    if profiles is not None:
        reader.graph.profile.profile.configure_cycle(profiles)
    reader.graph.screen.osd = (1280, 720)
    return reader


@pytest.mark.parametrize("filtered", [True, False])
def test_profile_switch_replaces_warm_study_tokens_sentence_and_analysis_identity(
    request, filtered
):
    from saitenka.app.features.analysis.episode_analysis import analysis_key
    from saitenka.app.features.mining.mining_encounter import MiningEncounterSource
    from saitenka.app.profiles import resolve_profile

    def profile(name, enabled):
        return resolve_profile(
            {
                "profiles": {
                    name: {"preprocess_speaker_labels": enabled, "preprocess_annotations": enabled}
                },
                "active_profile": name,
            }
        )

    first, target = profile("initial", not filtered), profile("target", filtered)
    reader = _headless(request, profile=first, profiles=[first, target])
    graph = reader.graph
    graph.profile.profile.replace_dictionary_set(_ExistsDS())
    raw = "太郎：［雷鳴］本を読む。"
    index = CueIndex(parse_srt("1\n00:00:00,000 --> 00:00:02,000\n" + raw))
    graph.track_commands.navigation.current.sub_index = index
    graph.playback.observe("sub-start", 0.0)
    graph.playback.observe("sub-end", 2.0)
    graph.playback.observe("sub-text", raw)
    graph.cue.settle()
    before = graph.annotation.token_generation
    old_key = analysis_key(index, first.study_rules)

    reader.command(app_bindings.PROFILE_CYCLE_MSG)

    cue = graph.subtitle_presentation.cue.current
    expected = "本を読む。" if filtered else raw
    assert cue.sentence_lines() == [expected]
    assert ("太郎" in {token.surface for token in cue.tokens}) is not filtered
    assert graph.playback.cue.text == raw
    assert graph.annotation.token_generation > before
    assert analysis_key(index, target.study_rules) != old_key
    encounter = MiningEncounterSource(
        graph.ipc,
        graph.subtitle_presentation.cue,
        graph.tooltip,
        graph.profile.profile,
        graph.playback,
        10,
    ).capture()
    assert encounter.sentence_html == expected
    warmed = graph.annotation.lookahead_captured(raw, graph.cue.annotation_inputs)
    assert warmed.tokens == cue.tokens
    assert warmed.study_lines == cue.study_lines


def test_profile_cycle_key_is_registered_even_on_the_default_path(make_session):
    """Always-register: the switcher binding exists regardless of how many profiles are configured, so
    the handler (not the registration) is what no-ops."""
    ipc = FakeIPC()
    options = ReaderOptions()
    reader = make_session(
        ipc,
        infrastructure=SessionInfrastructure(renderer=NullRenderer()),
        options=options,
    )
    reader.graph.commands.install_input()
    assert keybind_registry(ipc).get(options.keys.profile_cycle_key) == "saitenka-cycle-profile"


# --- cycling: the key rotates the identity observably (tokenizer + langs + provider gating) ---------


@pytest.mark.usefixtures("_restore_tokenizer_registry")
def test_pressing_the_key_cycles_the_reading_identity(monkeypatch, make_session):
    """Two configured profiles → the key flips tokenizer AND language, and wraps back. Driven through
    the REAL keybind dispatch (press → _handle → the command table → cycle_profile), so it proves the wire, not
    just the method. Provider gating follows ``reader.langs.main`` (the D5 capability gate)."""
    import saitenka.app.subtitle_providers as prov

    monkeypatch.setattr(prov, "_REGISTRY", {})
    register_provider(_stub_provider("jimaku", frozenset({"jp"})))
    register_provider(_stub_provider("universal", frozenset()))  # language-agnostic
    register_tokenizer("latin", lambda: _MinimalTokenizer("latin"))
    flags = (("jimaku", True), ("universal", True))

    ipc = FakeIPC()
    options = ReaderOptions()
    reader = make_session(
        ipc,
        infrastructure=SessionInfrastructure(renderer=NullRenderer()),
        options=options,
        identity=SessionIdentity(
            profile=DEFAULT_PROFILE,
        ),
    )
    reader.graph.profile.profile.configure_cycle([DEFAULT_PROFILE, _FR])
    reader.graph.screen.osd = (1280, 720)
    reader.graph.commands.install_input()
    assert (
        reader.graph.profile.profile.tokenizer.name == "unidic"
        and reader.graph.profile.profile.langs.main == "jp"
    )
    assert enabled_providers_for(reader.graph.profile.profile.langs.main, flags) == (
        "jimaku",
        "universal",
    )

    press(reader, ipc, options.keys.profile_cycle_key)  # → fr

    assert (
        reader.graph.profile.profile.tokenizer.name == "latin"
        and reader.graph.profile.profile.langs.main == "fr"
    )
    assert reader.graph.profile.profile.profile is _FR
    assert enabled_providers_for(reader.graph.profile.profile.langs.main, flags) == (
        "universal",
    )  # jp-only dropped

    press(reader, ipc, options.keys.profile_cycle_key)  # wraps → back to the JP default

    assert (
        reader.graph.profile.profile.tokenizer.name == "unidic"
        and reader.graph.profile.profile.langs.main == "jp"
    )
    assert enabled_providers_for(reader.graph.profile.profile.langs.main, flags) == (
        "jimaku",
        "universal",
    )


@pytest.mark.usefixtures("_restore_tokenizer_registry")
def test_cycle_clears_the_token_cache_so_stale_segmentation_cannot_leak(request):
    """A profile swap must not serve the previous language's cached tokenization."""
    register_tokenizer("latin", lambda: _TaggedTokenizer("new"))
    reader = _headless(request, profile=DEFAULT_PROFILE, profiles=[DEFAULT_PROFILE, _FR])
    reader.graph.profile.profile.replace_dictionary_set(_ExistsDS())
    reader.graph.profile.profile.use_tokenizer(_TaggedTokenizer("old"))
    reader.graph.cue.set_subtitle("本")

    reader.command(app_bindings.PROFILE_CYCLE_MSG)

    assert reader.graph.subtitle_presentation.cue.current.tokens[0].lemma == "new"


def test_dictionary_replacement_retires_tooltip_work_and_cached_panels(request):
    reader = _headless(request)
    reader.graph.profile.profile.replace_dictionary_set(_ExistsDS())
    reader.graph.profile_integration.dependencies_changed()
    reader.graph.tooltip.cache_setdefault(("same-token",), object())  # type: ignore[arg-type]
    generation = reader.graph.tooltip_preparation.generation

    reader.graph.profile.profile.replace_dictionary_set(_ExistsDS())
    reader.graph.profile_integration.dependencies_changed()

    assert reader.graph.tooltip_preparation.generation > generation
    assert reader.graph.tooltip.cache_totals() == (0, 0)


@pytest.mark.usefixtures("_restore_tokenizer_registry")
def test_degraded_cycle_preserves_the_actual_secondary_primary(request, monkeypatch):
    register_tokenizer("latin", lambda: _MinimalTokenizer("latin"))
    reader = _headless(request, profile=DEFAULT_PROFILE, profiles=[DEFAULT_PROFILE, _FR_DE_SUBS])
    reader.graph.ipc.props["track-list"] = [
        {"type": "sub", "id": 1, "lang": "jpn"},
        {"type": "sub", "id": 7, "lang": "eng"},
        {"type": "sub", "id": 8, "lang": "deu"},
    ]
    reader.graph.profile_integration.select_subtitle_track("ja,jpn,jp", "en")
    reader.graph.track_commands.declare(SubtitleLanguageChanged("en"))
    reader.graph.ipc.props["sid"] = 7
    reader.graph.ipc.commands.clear()
    notices = []
    monkeypatch.setattr(
        reader.graph.notifications,
        "show",
        lambda text, kind="ok", _seconds=2.8: notices.append((text, kind)),
    )

    outcome = reader.graph.profile.profile.switch_to(1)

    tracks = reader.graph.track_commands.current()
    assert (outcome.status, tracks.slang, tracks.language, tracks.primary_sid) == (
        ProfileSwitchStatus.DEGRADED,
        "fr",
        "en",
        8,
    )
    assert ("set_property", "sid", 8) in reader.graph.ipc.commands

    reader.graph.ipc.props["sid"] = 8
    reader.graph.playback.observe_event({"name": "sid", "data": 8})
    reader.graph.ipc.commands.clear()
    reader.command(app_bindings.SUBTITLE_LANGUAGE_MSG)

    assert [cmd for cmd in reader.graph.ipc.commands if cmd[:2] == ("set_property", "sid")] == []
    assert ("FR subtitles unavailable", "warn") in notices


@pytest.mark.usefixtures("_restore_tokenizer_registry")
@pytest.mark.parametrize(
    ("initial", "target", "secondary_sid"),
    [(DEFAULT_PROFILE, _FR_SUBS, 7), (DEFAULT_PROFILE, _FR_DE_SUBS, 8), (_FR_SUBS, _FR_DE_SUBS, 8)],
    ids=["primary-changes", "both-languages-change", "secondary-changes"],
)
def test_cycle_that_switches_tracks_clears_the_translation_secondary_mirror(
    request, initial, target, secondary_sid
):
    register_tokenizer("latin", lambda: _MinimalTokenizer("latin"))
    reader = _headless(request, profile=initial, profiles=[initial, target])
    ipc = reader.graph.ipc
    ipc.props["track-list"] = [
        *_JA_FR_TRACKS,
        {"type": "sub", "id": 7, "lang": "eng"},
        {"type": "sub", "id": 8, "lang": "deu"},
    ]
    reader.graph.profile_integration.select_subtitle_track(initial.slang or "ja,jpn,jp", "en")
    ipc.set_prop("sid", 1 if initial is DEFAULT_PROFILE else 6)
    reader.pump()
    reader.command(app_bindings.TRANS_MSG)
    ipc.set_prop("secondary-sid", 7)
    reader.pump()
    ipc.commands.clear()

    outcome = reader.graph.profile.profile.switch_to(1)
    ipc.set_prop("sid", 6)
    reader.pump()

    tracks = reader.graph.track_commands.current()
    secondary = [cmd[2] for cmd in ipc.commands if cmd[:2] == ("set_property", "secondary-sid")]
    assert (
        outcome.status,
        reader.graph.profile.profile.langs.second,
        tracks.second_slang,
        tracks.primary_sid,
        tracks.translation_sid,
        tracks.secondary_sid,
    ) == (
        ProfileSwitchStatus.PENDING,
        target.langs.second,
        target.langs.second,
        6,
        secondary_sid,
        secondary_sid,
    )
    assert secondary[-1] == secondary_sid


# --- atomicity: an unresolvable profile leaves the old one intact ----------------------------------


@pytest.mark.usefixtures("_restore_tokenizer_registry")
@pytest.mark.parametrize("failure", ["tokenizer", "dictionary"])
def test_failed_profile_preflight_preserves_the_reading_identity(request, failure):
    register_tokenizer("latin", lambda: _MinimalTokenizer("latin"))
    reader = _headless(request, profile=DEFAULT_PROFILE)
    original_dicts = object()
    reader.graph.profile.profile.replace_dictionary_set(original_dicts)

    def fail_scope(_profile):
        raise RuntimeError("broken dictionary")

    target = _BROKEN if failure == "tokenizer" else _FR
    scope = fail_scope if failure == "dictionary" else None
    reader.graph.profile.profile.configure_cycle([DEFAULT_PROFILE, target], scope)

    reader.command(app_bindings.PROFILE_CYCLE_MSG)

    active = reader.graph.profile.profile
    assert (
        active.profile,
        active.tokenizer.name,
        active.langs.main,
        active.dict_set,
        active.profile_index,
    ) == (
        DEFAULT_PROFILE,
        "unidic",
        "jp",
        original_dicts,
        0,
    )


@pytest.mark.usefixtures("_restore_tokenizer_registry")
@pytest.mark.parametrize("return_to_launch_profile", [False, True])
def test_late_dependency_result_cannot_overwrite_selected_profile(
    request, return_to_launch_profile
):
    from saitenka.app.features.mining.mining_controller import MiningSpec
    from saitenka.app.features.profiles.dependencies import DependencyBundle

    register_tokenizer("latin", lambda: _MinimalTokenizer("latin"))
    reader = _headless(request, profile=DEFAULT_PROFILE)
    session = reader.graph.profile
    launch = session.identity
    active_dicts = object()
    late_launch_dicts = object()
    session.configure(
        [DEFAULT_PROFILE, _FR],
        dependency_builder_for=None,
        mining_spec_for=lambda _profile, identity: MiningSpec.disabled(identity, "no deck"),
        dict_scoper=lambda _p: active_dicts,
    )
    reader.command(app_bindings.PROFILE_CYCLE_MSG)
    if return_to_launch_profile:
        reader.command(app_bindings.PROFILE_CYCLE_MSG)

    session.accept(DependencyBundle(launch, dictionaries=late_launch_dicts))

    assert session.profile.profile is (DEFAULT_PROFILE if return_to_launch_profile else _FR)
    assert session.profile.dict_set is active_dicts


@pytest.mark.usefixtures("_restore_tokenizer_registry")
def test_profile_environment_refuses_out_of_order_dependency_publication(request, monkeypatch):
    from saitenka_card import MineConfig

    from saitenka.app.bindings import MINE_MSG
    from saitenka.app.features.mining import miner
    from saitenka.app.features.mining.mining_controller import (
        MiningIdentity,
        MiningSpec,
        MiningTarget,
    )
    from saitenka.app.features.profiles.dependencies import DependencyBundle

    register_tokenizer("latin", lambda: _MinimalTokenizer("latin"))
    reader = _headless(request, profile=DEFAULT_PROFILE)
    submissions: list[tuple[object, object]] = []

    def load(_port, cfg, _build, *, identity, **_kwargs):
        submissions.append((identity, cfg))

    monkeypatch.setattr("saitenka.app.features.profiles.dependencies.load_deps_async", load)

    def spec_for(profile, identity):
        return MiningSpec(
            identity,
            {"deck": f"Deck::{profile.name}", "model": "Lapis"},
        )

    reader.graph.profile.configure(
        [DEFAULT_PROFILE, _FR],
        dependency_builder_for=lambda profile, _identity: (
            {"profile": profile.name},
            lambda: (),
        ),
        mining_spec_for=spec_for,
    )

    reader.command(app_bindings.PROFILE_CYCLE_MSG)

    selected = reader.graph.mining.desired_spec.identity
    assert selected.profile == _FR.name
    assert reader.graph.mining.active_target is None
    assert submissions == [(selected, {"profile": _FR.name})]

    stale = MiningTarget(
        MiningIdentity(DEFAULT_PROFILE.name, 0),
        object(),
        MineConfig(deck=f"Deck::{DEFAULT_PROFILE.name}"),
    )
    reader.graph.profile.accept(DependencyBundle(stale.identity, mining=stale))

    assert submissions == [(selected, {"profile": _FR.name})]
    assert reader.graph.mining.active_target is None

    class Anki:
        def __init__(self) -> None:
            self.added: list[dict] = []

        def find_notes(self, _query):
            return []

        def can_add(self, _note):
            return True

        def add_note(self, note):
            self.added.append(note)
            return 41

        def store_media(self, name, _path):
            return name

    anki = Anki()
    target = MiningTarget(selected, anki, MineConfig(deck=f"Deck::{_FR.name}"))
    reader.graph.profile.accept(DependencyBundle(selected, mining=target))

    assert reader.graph.mining.active_target is target
    reader.graph.profile.accept(DependencyBundle(stale.identity, mining=stale))
    assert submissions == [(selected, {"profile": _FR.name})]
    assert reader.graph.mining.active_target is target
    monkeypatch.setattr(miner, "capture_media", lambda *_args, **_kwargs: ("", ""))
    reader.graph.cue.set_subtitle("chat")

    reader.command(MINE_MSG)
    await_ready(
        lambda: not reader.graph.mining.operation_pending,
        "mining operation did not finish",
        pump=reader.pump,
    )

    assert anki.added[0]["deckName"] == f"Deck::{_FR.name}"


@pytest.mark.usefixtures("_restore_tokenizer_registry")
def test_profile_session_publishes_each_committed_profile_to_the_environment(request, monkeypatch):
    from saitenka.app.features.mining.mining_controller import MiningSpec

    register_tokenizer("latin", lambda: _MinimalTokenizer("latin"))
    reader = _headless(request, profile=DEFAULT_PROFILE)
    monkeypatch.setattr(
        "saitenka.app.features.profiles.dependencies.load_deps_async",
        lambda *_args, **_kwargs: None,
    )
    selected = []
    reader.graph.profile.configure(
        [DEFAULT_PROFILE, _FR],
        dependency_builder_for=lambda profile, _identity: (
            {"profile": profile.name},
            lambda: (),
        ),
        mining_spec_for=lambda _profile, identity: MiningSpec.disabled(identity),
        environment_select=selected.append,
    )

    reader.command(app_bindings.PROFILE_CYCLE_MSG)

    assert selected == [_FR]


@pytest.mark.usefixtures("_restore_tokenizer_registry")
def test_invalid_profile_mining_spec_disables_the_old_target(request, make_session):
    from saitenka_card import MineConfig

    from saitenka.app.features.mining.mining_controller import MiningSpec

    register_tokenizer("latin", lambda: _MinimalTokenizer("latin"))
    config = MineConfig(deck="Deck::default")
    ipc = FakeIPC()
    gateway = session_gateway(ipc)
    request.addfinalizer(gateway.close)
    reader = make_session(
        ipc,
        services=SessionServices(
            anki=object(),
            mining=config,
        ),
        infrastructure=SessionInfrastructure(
            renderer=NullRenderer(),
        ),
        identity=SessionIdentity(
            profile=DEFAULT_PROFILE,
        ),
    )
    request.addfinalizer(reader.close)

    def spec_for(profile, identity):
        if profile is _FR:
            raise ValueError("invalid profile mining config")
        return MiningSpec(identity, {"deck": config.deck, "model": config.model})

    reader.graph.profile.configure(
        [DEFAULT_PROFILE, _FR],
        dependency_builder_for=lambda _profile, _identity: ({}, lambda: ()),
        mining_spec_for=spec_for,
    )
    assert reader.graph.mining.active_target is not None

    reader.command(app_bindings.PROFILE_CYCLE_MSG)

    assert reader.graph.profile.profile.profile is _FR
    assert reader.graph.mining.desired_spec.enabled is False
    assert reader.graph.mining.active_target is None
    assert reader.graph.mining.index_snapshot().values == set()


def test_matching_failed_dependency_bundle_clears_the_active_mining_target(request, make_session):
    from saitenka_card import MineConfig

    from saitenka.app.features.mining.mining_controller import SeedStatus
    from saitenka.app.features.profiles.dependencies import DependencyBundle

    ipc = FakeIPC()
    gateway = session_gateway(ipc)
    request.addfinalizer(gateway.close)
    reader = make_session(
        ipc,
        services=SessionServices(
            anki=object(),
            mining=MineConfig(deck="Deck::default"),
        ),
        infrastructure=SessionInfrastructure(
            renderer=NullRenderer(),
        ),
    )
    request.addfinalizer(reader.close)
    identity = reader.graph.mining.desired_spec.identity
    reader.graph.mining.record_mined_expression("old")

    reader.graph.profile.accept(DependencyBundle(identity, failed=True))

    snapshot = reader.graph.mining.index_snapshot()
    assert reader.graph.mining.active_target is None
    assert snapshot.values == set()
    assert snapshot.seed_status is SeedStatus.DEGRADED


# --- the cache-clear vs episode-warm race (the carried P2) -----------------------------------------

_SRT = (
    "1\n00:00:01,000 --> 00:00:03,000\nAAA\n\n"
    "2\n00:00:04,000 --> 00:00:06,000\nBBB\n\n"
    "3\n00:00:10,000 --> 00:00:12,000\nCCC\n"
)


class _ExistsDS:
    def terms_exist(self, _forms):
        return set()


class _ImmediateThread:
    def __init__(self, *, target, args=(), **_kwargs) -> None:
        self._target = target
        self._args = args

    def start(self) -> None:
        self._target(*self._args)


class _SwapMidWarmTokenizer(_MinimalTokenizer):
    """Reproduces the race deterministically: while tokenizing the FIRST warmed cue it performs the
    profile swap (``use_tokenizer``), so the warm's ``put`` for that cue lands AFTER the cache was
    cleared+bumped — exactly the window a background worker hits."""

    def __init__(self, reader: TestSession, replacement) -> None:
        super().__init__("old")
        self._reader, self._replacement, self._swapped = reader, replacement, False

    def tokenize(self, line, *, strip_furigana=True, merge=True):
        toks = super().tokenize(line, strip_furigana=strip_furigana, merge=merge)
        if not self._swapped:
            self._swapped = True
            self._reader.graph.profile.profile.use_tokenizer(
                self._replacement
            )  # the swap lands mid-warm
        return toks


def _warm_reader(request) -> TestSession:
    reader = _headless(request)
    reader.graph.profile.profile.replace_dictionary_set(_ExistsDS())
    reader.graph.track_commands.navigation.current.sub_index = CueIndex(parse_srt(_SRT))
    return reader


def test_swap_during_warm_drops_the_stale_language_entry(request, monkeypatch):
    """The P2 guard: a worker mid-tokenize with the OLD tokenizer, when the swap clears+bumps
    the cache before its ``put``, must NOT leave a stale entry behind — the generation gate drops it.
    Without the gate this cue's put would survive (len == 1), so this asserts the guard has teeth."""
    reader = _warm_reader(request)
    new = _TaggedTokenizer("new")
    reader.graph.profile.profile.use_tokenizer(_SwapMidWarmTokenizer(reader, new))  # active = OLD
    monkeypatch.setattr(
        "saitenka.app.features.annotation.annotation_controller.threading.Thread",
        _ImmediateThread,
    )

    reader.graph.profile_integration.warm_episode()  # swaps to NEW mid-loop
    reader.graph.cue.set_subtitle("AAA")

    assert reader.graph.profile.profile.tokenizer is new  # the swap took effect
    assert reader.graph.subtitle_presentation.cue.current.tokens[0].lemma == "new"


def test_warm_under_the_new_generation_stores_cleanly_after_a_swap(request, monkeypatch):
    """Positive control: once the swap has settled, warming under the current generation caches every
    cue normally — the generation gate drops only the stale in-flight put, not all future work."""
    reader = _warm_reader(request)
    reader.graph.profile.profile.use_tokenizer(_TaggedTokenizer("new"))  # settled generation
    monkeypatch.setattr(
        "saitenka.app.features.annotation.annotation_controller.threading.Thread",
        _ImmediateThread,
    )

    reader.graph.profile_integration.warm_episode()
    monkeypatch.setattr(
        reader.graph.profile.profile.tokenizer,
        "tokenize",
        lambda _line, **_kwargs: (_ for _ in ()).throw(AssertionError("re-tokenized")),
    )
    reader.graph.cue.set_subtitle("BBB")

    assert reader.graph.subtitle_presentation.cue.current.tokens[0].lemma == "new"


def _stub_provider(name, languages):
    from saitenka.app.subtitle_providers import ProviderContext, SubtitleProvider

    def candidates(_video, _ctx: ProviderContext):
        return [], []

    def fetch_attempt(_video, _ctx: ProviderContext):
        return lambda: (None, f"{name}: stub")

    return SubtitleProvider(
        name=name, languages=languages, candidates=candidates, fetch_attempt=fetch_attempt
    )


@pytest.mark.usefixtures("_restore_tokenizer_registry")
@pytest.mark.parametrize(
    ("initial", "profiles", "message"),
    [
        (DEFAULT_PROFILE, [DEFAULT_PROFILE, _FR_SUBS], "profile: fr (fr)"),
        (_FR_SUBS, [_FR_SUBS, DEFAULT_PROFILE], "profile: default (jp)"),
        (_FR_SUBS, [_FR_SUBS, _FR_DE_SUBS], "profile: fr-de (fr)"),
    ],
)
def test_committed_profile_cycle_reports_the_selected_language(request, initial, profiles, message):
    register_tokenizer("latin", lambda: _MinimalTokenizer("latin"))
    reference = _headless(request, profile=profiles[1])
    reference.graph.notifications.show(message)
    expected = overlay_frame(reference.graph.ipc, OverlayId.TOAST)
    assert expected is not None
    reader = _headless(request, profile=initial, profiles=profiles)
    reader.graph.ipc.props["track-list"] = _JA_FR_TRACKS
    reader.graph.commands.install_input()

    press(reader, reader.graph.ipc, ReaderOptions().keys.profile_cycle_key)

    await_ready(
        lambda: overlay_frame(reader.graph.ipc, OverlayId.TOAST) is not None,
        "Profile selection notice did not appear",
        pump=reader.pump,
    )
    frame = overlay_frame(reader.graph.ipc, OverlayId.TOAST)
    assert frame is not None
    assert frame[0].size == expected[0].size
    assert frame[0].tobytes() == expected[0].tobytes()
    assert frame[1:] == expected[1:]


def test_cycle_is_a_noop_with_a_single_profile(request):
    """The default path (no ``[profiles.*]``): the key is registered (always-register), but pressing it
    changes nothing — same tokenizer, same languages, same profile. Byte-identical to pre-#254."""
    reader = _headless(request)  # profiles defaults to (DEFAULT_PROFILE,)
    reader.graph.commands.install_input()
    before = (
        reader.graph.profile.profile.tokenizer.name,
        reader.graph.profile.profile.langs.main,
        reader.graph.profile.profile.profile,
    )

    reader.command(app_bindings.PROFILE_CYCLE_MSG)

    assert (
        reader.graph.profile.profile.tokenizer.name,
        reader.graph.profile.profile.langs.main,
        reader.graph.profile.profile.profile,
    ) == before
    assert overlay_frame(reader.graph.ipc, OverlayId.TOAST) is None


@pytest.mark.parametrize(("observed", "expected"), [(_JA_FR_TRACKS, [6]), ([], [])])
def test_profile_cycle_uses_observed_tracks_without_round_trip(request, observed, expected):
    ipc = FakeIPC()
    reader = _headless(request, DEFAULT_PROFILE, [DEFAULT_PROFILE, _FR_SUBS], ipc=ipc)
    reader.graph.playback.install_seed({"track-list": observed, "sid": 1})
    reader.command(app_bindings.TRANS_MSG)
    ipc.props["track-list"] = [] if observed else _JA_FR_TRACKS
    ipc.commands.clear()

    reader.command(app_bindings.PROFILE_CYCLE_MSG)

    assert ("get_property", "track-list") not in ipc.commands
    assert [cmd[2] for cmd in ipc.commands if cmd[:2] == ("set_property", "sid")] == expected


@pytest.mark.usefixtures("_restore_tokenizer_registry")
def test_cycle_selects_the_new_profiles_language_track(request, monkeypatch):
    """The reported bug: cycling to French swapped the engine but left mpv on the JP track, so lookups
    missed. A profile with its own slang now re-selects THAT language's track (into the target slot, so
    it colors + scans) exactly as a ``--profile french`` launch does."""
    register_tokenizer("latin", lambda: _MinimalTokenizer("latin"))
    reader = _headless(request, profile=DEFAULT_PROFILE, profiles=[DEFAULT_PROFILE, _FR_SUBS])
    reader.graph.ipc.props["track-list"] = _JA_FR_TRACKS
    retokenized: list[bool] = []
    monkeypatch.setattr(
        type(reader.graph.profile_integration),
        "retokenize_current_cue",
        lambda _self: retokenized.append(True),
    )

    reader.command(app_bindings.PROFILE_CYCLE_MSG)  # → fr

    assert ("set_property", "sid", 6) in reader.graph.ipc.commands  # the fr track is now primary
    await_ready(
        lambda: reader.graph.track_commands.current().slang == "fr",
        "French subtitle selection did not settle",
        pump=reader.pump,
    )
    assert reader.graph.track_commands.current().slang == "fr"
    assert (
        reader.graph.track_commands.current().language == MAIN_LANG
    )  # target role → colored + scanned, not the secondary
    assert retokenized == []


@pytest.mark.usefixtures("_restore_tokenizer_registry")
def test_cycle_to_a_language_without_a_track_keeps_the_current_track_and_swaps_the_engine(
    request, monkeypatch
):
    """No tagged track for the new language → keep the current track (don't grab an unrelated one via the
    untagged fallback) and warn, while the reading engine still switches. select_initial is never reached,
    so no ``sid`` is set."""
    register_tokenizer("latin", lambda: _MinimalTokenizer("latin"))
    reader = _headless(request, profile=DEFAULT_PROFILE, profiles=[DEFAULT_PROFILE, _FR_SUBS])
    reader.graph.ipc.props["track-list"] = [{"type": "sub", "id": 1, "lang": "jpn"}]
    retokenized: list[bool] = []
    notices: list[tuple[str, str]] = []
    monkeypatch.setattr(
        type(reader.graph.profile_integration),
        "retokenize_current_cue",
        lambda _self: retokenized.append(True),
    )
    monkeypatch.setattr(
        reader.graph.notifications,
        "show",
        lambda text, kind="ok", _seconds=2.8: notices.append((text, kind)),
    )

    outcome = reader.graph.profile.profile.switch_to(1)  # fr, but the file has no fr track

    assert reader.graph.profile.profile.langs.main == "fr"  # the engine switched
    assert reader.graph.track_commands.current().slang == "fr"  # the committed criterion follows it
    assert not any(cmd[:2] == ("set_property", "sid") for cmd in reader.graph.ipc.commands)
    assert retokenized == [True]
    assert outcome.status is ProfileSwitchStatus.DEGRADED
    text, kind = notices[-1]
    assert "no 'fr' subtitle track" in text and kind == "warn"


class _HeldFrenchSid(FakeIPC):
    def __init__(self):
        super().__init__()
        self.reply: Future[dict] = Future()
        self.japanese_reply: Future[dict] | None = None
        self.props.update({"sid": 1, "pause": True, "track-list": _JA_FR_TRACKS})

    def command_async(self, *args, expected_connection_epoch=None):
        request = super().command_async(*args, expected_connection_epoch=expected_connection_epoch)
        if args == ("set_property", "sid", 6):
            return IPCRequest(request.request_id, request.connection_epoch, self.reply)
        if args == ("set_property", "sid", 1) and self.japanese_reply is not None:
            return IPCRequest(request.request_id, request.connection_epoch, self.japanese_reply)
        return request


def test_rejected_primary_switch_warns_and_preserves_lookup_on_the_paused_cue(
    request, monkeypatch, tmp_path
):
    ipc = _HeldFrenchSid()
    reader = _headless(request, DEFAULT_PROFILE, [DEFAULT_PROFILE, _FR_SUBS], ipc=ipc)
    graph = reader.graph
    dictionary = load_set(
        [term_zip(tmp_path / "target.zip", "Target", [("bonjour", "", ["target definition"])])]
    )
    graph.profile.profile.configure_cycle(
        [DEFAULT_PROFILE, _FR_SUBS], lambda profile: dictionary if profile is _FR_SUBS else None
    )
    notices = []
    monkeypatch.setattr(
        graph.notifications,
        "show",
        lambda text, kind="ok", _seconds=2.8: notices.append((text, kind)),
    )
    for name, value in [
        ("sid", 1),
        ("pause", True),
        ("sub-start", 0.0),
        ("sub-end", 2.0),
        ("sub-text", "Bonjour"),
    ]:
        graph.playback.observe(name, value)
    graph.cue.settle()

    reader.command(app_bindings.PROFILE_CYCLE_MSG)
    ipc.reply.set_result({"error": "error setting property"})
    await_ready(lambda: bool(notices), "Missing profile switch feedback", pump=reader.pump)

    assert notices[-1] == ("profile: fr (fr) · subtitle track change failed", "warn")
    assert ipc.props["sid"] == graph.track_commands.current().primary_sid == 1
    assert graph.playback.cue.text == "Bonjour"
    assert graph.profile.profile.tokenizer.name == "latin"
    token = graph.subtitle_presentation.cue.current.tokens[0]
    entry = entry_for_tok(
        token,
        token.surface,
        dict_set=graph.tooltip.word_lookup.dict_set,
        scorer=graph.profile.scorer,
    )
    assert any("target definition" in definition.content for definition in entry.defs)


@pytest.mark.usefixtures("_restore_tokenizer_registry")
def test_late_primary_rejection_leaves_the_newer_profile_alone(request, monkeypatch):
    register_tokenizer("latin", lambda: _TaggedTokenizer("latin"))
    ipc = _HeldFrenchSid()
    reader = _headless(request, DEFAULT_PROFILE, [DEFAULT_PROFILE, _FR_SUBS], ipc=ipc)
    graph = reader.graph
    notices = []
    monkeypatch.setattr(
        graph.notifications,
        "show",
        lambda text, kind="ok", _seconds=2.8: notices.append((text, kind)),
    )
    reader.command(app_bindings.PROFILE_CYCLE_MSG)
    reader.command(app_bindings.PROFILE_CYCLE_MSG)
    await_ready(
        lambda: any(text == "profile: default (jp)" for text, _ in notices),
        "Newer profile did not settle",
        pump=reader.pump,
    )
    before = list(notices)

    ipc.reply.set_result({"error": "error setting property"})
    reader.pump()

    assert graph.profile.profile.profile is DEFAULT_PROFILE
    assert graph.track_commands.current().primary_sid == 1
    assert notices == before


def test_latest_profile_accepts_its_sid_when_the_older_sid_echo_arrives_first(request, monkeypatch):
    ipc = _HeldFrenchSid()
    ipc.japanese_reply = Future()
    reader = _headless(request, DEFAULT_PROFILE, [DEFAULT_PROFILE, _FR_SUBS], ipc=ipc)
    graph = reader.graph
    notices = []
    monkeypatch.setattr(
        graph.notifications,
        "show",
        lambda text, kind="ok", _seconds=2.8: notices.append((text, kind)),
    )
    graph.playback.observe("sid", 1)
    reader.command(app_bindings.PROFILE_CYCLE_MSG)
    reader.command(app_bindings.PROFILE_CYCLE_MSG)
    assert ("set_property", "sid", 1) in ipc.commands
    ipc.set_prop("sid", 6)
    ipc.reply.set_result({"error": "success"})
    reader.pump()
    ipc.props["sid"] = 1

    ipc.japanese_reply.set_result({"error": "success"})
    await_ready(
        lambda: ("profile: default (jp)", "ok") in notices,
        "Latest profile did not settle after SID verification",
        pump=reader.pump,
    )

    assert graph.track_commands.current().primary_sid == 1
    assert notices[-1] == ("profile: default (jp)", "ok")


@pytest.mark.parametrize("retained_sid", [1, 9], ids=["original", "manual"])
def test_missing_profile_supersedes_a_pending_primary_write(request, retained_sid):
    class AppliedFrenchSid(_HeldFrenchSid):
        def command(self, *args):
            if args[:2] == ("set_property", "sid"):
                self.set_prop("sid", args[2])
            return super().command(*args)

    german = Profile(
        name="de", langs=ReaderLanguages(main="de", second="en"), tokenizer="latin", slang="de"
    )
    ipc = AppliedFrenchSid()
    ipc.props["track-list"] = [*_JA_FR_TRACKS, {"type": "sub", "id": 9, "lang": "jpn"}]
    reader = _headless(request, DEFAULT_PROFILE, [DEFAULT_PROFILE, _FR_SUBS, german], ipc=ipc)
    graph = reader.graph
    graph.playback.observe("sid", 1)
    reader.command(app_bindings.PROFILE_CYCLE_MSG)
    if retained_sid == 9:
        ipc.set_prop("sid", 9)
        reader.pump()

    reader.command(app_bindings.PROFILE_CYCLE_MSG)
    ipc.reply.set_result({"error": "success"})
    reader.pump()

    assert graph.track_commands.current().slang == "de"
    assert ipc.props["sid"] == graph.track_commands.current().primary_sid == retained_sid


@pytest.mark.parametrize(
    "reply", [{"error": "property unavailable"}, {"error": "success", "data": 9}]
)
def test_failed_primary_verification_warns_after_conflicting_sid(request, monkeypatch, reply):
    class ConflictingSid(_HeldFrenchSid):
        def command_async(self, *args, expected_connection_epoch=None):
            if args == ("get_property", "sid"):
                verification: Future[dict] = Future()
                verification.set_result(reply)
                return IPCRequest(0, 0, verification)
            return super().command_async(*args, expected_connection_epoch=expected_connection_epoch)

    ipc = ConflictingSid()
    ipc.props["track-list"] = [*_JA_FR_TRACKS, {"type": "sub", "id": 9, "lang": "jpn"}]
    reader = _headless(request, DEFAULT_PROFILE, [_FR_SUBS, DEFAULT_PROFILE], ipc=ipc)
    graph = reader.graph
    notices = []
    monkeypatch.setattr(
        graph.notifications,
        "show",
        lambda text, kind="ok", _seconds=2.8: notices.append((text, kind)),
    )
    graph.playback.observe("sid", 1)
    outcome = graph.profile.profile.switch_to(0)
    assert outcome.status is ProfileSwitchStatus.PENDING
    graph.playback.observe("sid", 9)
    ipc.reply.set_result({"error": "success"})

    await_ready(
        lambda: any("subtitle track change failed" in text for text, _ in notices),
        "Missing profile switch failure notice",
        pump=reader.pump,
    )
    assert notices[-1] == ("profile: fr (fr) · subtitle track change failed", "warn")


@pytest.mark.parametrize(
    ("name", "value"), [("path", "/new-episode.mkv"), ("sid", 9)], ids=["episode", "track"]
)
def test_late_primary_acceptance_leaves_the_newer_playback_selection_alone(request, name, value):
    ipc = _HeldFrenchSid()
    ipc.props["track-list"] = [*_JA_FR_TRACKS, {"type": "sub", "id": 9, "lang": "jpn"}]
    reader = _headless(request, DEFAULT_PROFILE, [_FR_SUBS, DEFAULT_PROFILE], ipc=ipc)
    graph = reader.graph
    graph.playback.observe("path", "/original-episode.mkv")
    graph.playback.observe("sid", 1)
    reader.command(app_bindings.PROFILE_CYCLE_MSG)
    assert ("set_property", "sid", 6) in ipc.commands
    graph.playback.observe(name, value)
    current_sid = graph.track_commands.current().primary_sid

    ipc.reply.set_result({"error": "success"})
    reader.pump()

    assert graph.track_commands.current().primary_sid == current_sid
    assert graph.track_commands.current().slang != "fr"


@pytest.mark.usefixtures("_restore_tokenizer_registry")
def test_same_primary_profile_switch_reestablishes_an_open_translation(request):
    register_tokenizer("latin", lambda: _MinimalTokenizer("latin"))
    reader = _headless(request, profile=_FR_SUBS, profiles=[_FR_SUBS, _FR_DE_SUBS])
    reader.graph.ipc.props["track-list"] = [
        {"type": "sub", "id": 6, "lang": "fra"},
        {"type": "sub", "id": 7, "lang": "eng"},
        {"type": "sub", "id": 8, "lang": "deu"},
    ]
    reader.graph.profile_integration.select_subtitle_track("fr", "en")
    reader.graph.ipc.props["sid"] = 6
    reader.command(app_bindings.TRANS_MSG)
    reader.graph.ipc.commands.clear()

    outcome = reader.graph.profile.profile.switch_to(1)
    await_ready(
        lambda: reader.graph.track_commands.current().second_slang == "de",
        "German translation selection did not settle",
        pump=reader.pump,
    )

    tracks = reader.graph.track_commands.current()
    assert (outcome.status, tracks.second_slang, tracks.secondary_sid) == (
        ProfileSwitchStatus.PENDING,
        "de",
        8,
    )
    assert ("set_property", "secondary-sid", 8) in reader.graph.ipc.commands


def test_legacy_profile_callback_retokenizes_a_second_only_change():
    selected = []
    retokenized = []

    def nothing():
        return None

    controller = ProfileController(
        DEFAULT_PROFILE,
        None,
        ProfileInvalidation(nothing, nothing, nothing),
        ProfileSubtitles(
            lambda: "ja,jpn,jp",
            lambda _slang: True,
            selected.append,
            lambda: retokenized.append(True),
            current_second_slang=lambda: "en",
        ),
        ProfileAftermath(nothing, lambda _text, _kind: None),
    )
    controller.configure_cycle([DEFAULT_PROFILE, _JP_DE_SUBS])

    outcome = controller.switch_to(1)

    assert (outcome.status, selected, retokenized) == (
        ProfileSwitchStatus.COMMITTED,
        ["ja,jpn,jp"],
        [True],
    )


@pytest.mark.usefixtures("_restore_tokenizer_registry")
def test_cycle_back_to_the_default_reselects_its_track_via_base_slang(request, make_session):
    """Wrapping back to the slang-less JP default re-selects its track using the launcher's base slang,
    proving that the fallback is not hard-coded to the default string."""
    register_tokenizer("latin", lambda: _MinimalTokenizer("latin"))
    ipc = FakeIPC()
    gateway = session_gateway(ipc)  # selection issues correlated commands
    request.addfinalizer(gateway.close)
    reader = make_session(
        ipc,
        infrastructure=SessionInfrastructure(renderer=NullRenderer()),
        identity=SessionIdentity(
            profile=DEFAULT_PROFILE,
        ),
    )
    request.addfinalizer(reader.close)
    reader.graph.profile.profile.configure_cycle([DEFAULT_PROFILE, _FR_SUBS], base_slang="jpn")
    reader.graph.screen.osd = (1280, 720)
    reader.graph.ipc.props["track-list"] = _JA_FR_TRACKS

    reader.command(app_bindings.PROFILE_CYCLE_MSG)  # → fr (sid 6)
    await_ready(
        lambda: reader.graph.track_commands.current().slang == "fr",
        "French subtitle selection did not settle",
        pump=reader.pump,
    )
    assert reader.graph.track_commands.current().slang == "fr"

    reader.command(
        app_bindings.PROFILE_CYCLE_MSG
    )  # wraps → JP default; effective slang = base_slang "jpn" → the jpn track
    await_ready(
        lambda: reader.graph.track_commands.current().slang == "jpn",
        "Japanese subtitle selection did not settle",
        pump=reader.pump,
    )
    assert reader.graph.track_commands.current().slang == "jpn"
    assert ("set_property", "sid", 1) in reader.graph.ipc.commands
