"""The one event that belongs to no owner: an episode ending.

Subtitle navigation resets its facts by rebinding. An owner slot is
session-lived and has no such guarantee — so the reset is an event, and these are the assertions
that make the procedural guarantee as good as the structural one it replaced.
"""

from __future__ import annotations

import pytest
from saitenka_subtitles import Cue
from util import FakeIPC, await_ready, bare_gateway

from saitenka.app import bindings as app_bindings
from saitenka.app.config import ReaderOptions
from saitenka.app.overlay_ids import OverlayId
from saitenka.app.session.routes import install_session_reactor
from saitenka.runtime.events import (
    EpisodeRetired,
    HoverConfigured,
    HoverObserved,
    SubtitleStartupConfigured,
    TranslationDrawn,
    TranslationHeld,
)
from saitenka.runtime.hover import HoverDelays, HoverObservation
from saitenka.runtime.interaction_slice import HoverStore
from saitenka.runtime.presentation import TranslationState
from saitenka.runtime.presentation_slice import TranslationStore
from saitenka.runtime.subtitle import SubtitleTrackState
from saitenka.runtime.subtitle_slice import SubtitleTrackStore


def test_the_dwell_lengths_survive_because_they_are_the_sessions_not_the_episodes() -> None:
    delays = HoverDelays(scan=0.1, hide=0.2, switch=0.3)
    store = HoverStore(FakeIPC())
    store.dispatch(HoverConfigured(delays))

    store.dispatch(EpisodeRetired())

    assert store.current.delays == delays


def test_the_drawn_translation_goes_but_the_manual_hold_stays() -> None:
    """The hold is the user's standing preference; the drawn line belonged to the old cue."""
    store = TranslationStore(FakeIPC())
    store.dispatch(TranslationHeld(held=True))
    store.dispatch(TranslationDrawn("a line"))

    assert store.dispatch(EpisodeRetired()) == TranslationState(held=True, drawn=None)


def test_one_event_reaches_every_slice_when_a_reactor_owns_them(request) -> None:
    """One routed retirement turn reaches every owner.

    Routed through one store on purpose — the reactor fans out, so the caller must not have to
    send it four times and hope each reducer is idempotent.
    """
    ipc = FakeIPC()
    gateway = bare_gateway(ipc)
    request.addfinalizer(gateway.close)
    install_session_reactor(gateway)
    subtitle, hover = SubtitleTrackStore(ipc), HoverStore(ipc)
    translation = TranslationStore(ipc)
    subtitle.dispatch(SubtitleStartupConfigured(1, 2, "jp", "ja,jpn,jp"))
    hover.dispatch(HoverConfigured(HoverDelays(scan=0.1, hide=0.2, switch=0.3)))
    hover.dispatch(HoverObserved(HoverObservation(hover=0, word=1)))
    translation.dispatch(TranslationDrawn("a line"))
    assert subtitle.current != SubtitleTrackState()
    assert hover.current.hysteresis.word_target == 1
    assert translation.current.drawn == "a line"

    subtitle.dispatch(EpisodeRetired())  # ONE store, not four

    assert subtitle.current == SubtitleTrackState()
    assert hover.current.hysteresis.word_target is None
    assert translation.current.drawn is None


def test_an_owner_with_no_per_episode_facts_is_not_counted_as_an_unrouted_gap(request) -> None:
    """`Owner.SESSION` registers no route for this event, and that is an answer.

    Broadcast fan-out offers the event to every owner; lacking per-episode facts is not an unrouted
    event and must not pollute the routing census.
    """
    ipc = FakeIPC()
    gateway = bare_gateway(ipc)
    request.addfinalizer(gateway.close)
    install_session_reactor(gateway)
    SubtitleTrackStore(ipc).dispatch(EpisodeRetired())

    assert not [
        key
        for key in gateway.runtime_census()
        if key.startswith("unrouted:") and key.endswith("EpisodeRetired")
    ]


def test_rebinding_the_episode_retires_the_slots_with_the_container(
    request, monkeypatch, make_session
) -> None:
    """Both halves move together or the slots keep the last episode's facts — silently, because
    nothing at the seam reads them until the next cue arrives."""

    ipc = FakeIPC()
    ipc.props["secondary-sub-text"] = "old line"
    gateway = bare_gateway(ipc)
    request.addfinalizer(gateway.close)
    install_session_reactor(gateway)
    reader = make_session(ipc, options=ReaderOptions().with_overrides(prefetch=False))
    request.addfinalizer(reader.close)
    removed: list[int] = []
    monkeypatch.setattr(reader.graph.lifecycle_surfaces, "remove", removed.append)
    reader.command(app_bindings.TRANS_MSG)
    reader.graph.subtitle_tracks.dispatch(SubtitleStartupConfigured(1, 2, "jp", "ja,jpn,jp"))
    hover = HoverStore(ipc)
    hover.dispatch(HoverConfigured(HoverDelays(scan=0.1, hide=0.2, switch=0.3)))
    hover.dispatch(HoverObserved(HoverObservation(hover=0, word=1)))
    reader.graph.mining.record_mined_expression("読む")
    backlog = object()
    reader.graph.history.replace_backlog(backlog)  # type: ignore[arg-type]
    history_before = reader.graph.history
    navigation = reader.graph.track_commands.navigation.current
    navigation.nav_idx = 9
    navigation.sub_settle = navigation.sub_settle.begin()
    navigation.geometry_cue_hint = Cue(1.0, 2.0, "犬")
    assert reader.graph.subtitle_tracks.current != SubtitleTrackState()
    assert hover.current.hysteresis.word_target == 1
    assert reader.graph.translation.state.drawn == "old line"
    assert navigation.sub_settle.open
    removed.clear()

    reader.graph.reslot.rebind_episode()

    assert reader.graph.subtitle_tracks.current == SubtitleTrackState()
    assert hover.current.hysteresis.word_target is None
    assert reader.graph.translation.state.held  # the hold is session-lived
    assert reader.graph.translation.state.drawn is None
    assert reader.graph.history is history_before
    assert reader.graph.history.backlog is backlog
    assert "読む" in reader.graph.mining.index_snapshot()
    current = reader.graph.track_commands.navigation.current
    assert current.nav_idx == -1
    assert not current.sub_settle.open
    assert current.geometry_cue_hint is None
    assert removed == [OverlayId.PREVIEW, OverlayId.TRANS]


@pytest.mark.parametrize(
    ("boundary", "cue_event", "fresh_text"),
    [
        (boundary, event, fresh)
        for boundary in ("path", "track", "episode")
        for event, fresh in (("queued", None), ("queued", "鳥"), ("timing", None), ("timing", "猫"))
    ]
    + [
        ("idle-attach", "timing", "鳥"),
        ("late-path", "timing", "鳥"),
        ("early-track", "queued", "犬"),
        ("replay", "timing", "鳥"),
        ("early-text", "timing", "鳥"),
        ("late-read", "timing", "鳥"),
    ],
)
def test_cue_observations_respect_the_retirement_boundary(
    make_session, monkeypatch, boundary, cue_event, fresh_text
):
    from pathlib import Path

    from saitenka.app.session.factory import SessionInfrastructure
    from saitenka.app.subtitle_render import NullRenderer
    from saitenka.runtime import EffectFinished, EffectId, EffectOutcome, Owner

    class RecordingRenderer(NullRenderer):
        def __init__(self):
            self.drawn = []

        def draw(self, request, *_args, **_ports):
            self.drawn.append(request.text)

    ipc = FakeIPC()
    ipc.props.update({"path": "/old.mkv", "sid": 1})
    renderer = RecordingRenderer()
    reader = make_session(
        ipc,
        options=ReaderOptions().with_overrides(prefetch=False),
        infrastructure=SessionInfrastructure(renderer=renderer),
    )
    graph = reader.graph
    graph.playback.install_seed(ipc.props)
    late_path = boundary == "late-path"
    if boundary in {"idle-attach", "late-path"}:
        boundary = "early-text"
    else:
        graph.episode_watch.install_reslot_hook(
            lambda _path: graph.reslot.rebind_episode(), initial=Path("/old.mkv")
        )
    ipc.set_prop("sub-start", 1.0)
    ipc.set_prop("sub-end", 2.0)
    ipc.set_prop("sub-text", "猫")
    assert reader.pump()
    assert renderer.drawn == ["猫"]
    renderer.drawn.clear()

    if cue_event == "queued":
        ipc.set_prop("sub-text", "犬")
    if boundary == "path":
        ipc.set_prop("path", "/new.mkv")
    elif boundary in {"track", "early-track"}:
        ipc.set_prop("sid", 2)
        # A queued observation can belong to either track. The new snapshot decides.
        ipc.props["sub-text"] = "犬" if boundary == "early-track" else ""
    elif boundary in {"episode", "early-text", "late-read"}:
        pending = []
        if boundary == "late-read":
            submit = ipc.submit_runtime_mpv

            def hold(**request):
                if request["command"] == ("get_property", "sub-text"):
                    pending.append(request["on_finished"])
                    return True
                return submit(**request)

            monkeypatch.setattr(ipc, "submit_runtime_mpv", hold)
        if boundary == "early-text":
            ipc.set_prop("sub-text", fresh_text)
            if not late_path:
                ipc.set_prop("path", "/new.mkv")
        ipc.props["path"] = "/new.mkv"
        ipc.props["sub-text"] = fresh_text if boundary == "early-text" else ""
        ipc.emit({"event": "file-loaded"})
        if late_path:
            ipc.set_prop("path", "/new.mkv")
    else:
        ipc.set_prop("path", "/new.mkv")
        ipc.set_prop("sid", 2)
        ipc.set_prop("sub-text", fresh_text)
        ipc.emit({"event": "file-loaded"})
    if boundary == "replay":
        assert reader.pump()
        assert renderer.drawn == [fresh_text]
        renderer.drawn.clear()
        ipc.set_prop("sub-start", 1.25)
    elif cue_event == "timing" and boundary != "early-text":
        assert reader.pump()
        assert renderer.drawn == []
        ipc.set_prop("sub-start", 1.25)
    if fresh_text is not None and boundary not in {"replay", "early-text", "early-track"}:
        ipc.set_prop("sub-text", fresh_text)
    assert reader.pump()
    if boundary in {"early-text", "early-track"}:
        await_ready(lambda: bool(renderer.drawn), "Missing initial cue", pump=reader.pump)
    if boundary == "late-read":
        pending[0](
            EffectFinished(
                EffectId(1),
                Owner.SUBTITLE,
                "refresh-loaded-cue",
                EffectOutcome.SUCCEEDED,
                result="犬",
            )
        )
        assert reader.pump()

    view = graph.annotation.view
    assert (
        view.identity.normalized_text if view.identity and not view.retired else None
    ) == fresh_text
    assert renderer.drawn == ([fresh_text] if fresh_text else [])
