"""Immutable playback projection: ordered mpv observations become typed deltas.

The projection is the sole interpreter of raw mpv property observations. Callers hand it one
observation at a time and receive replaced state plus typed deltas; nothing downstream parses mpv
dictionaries or compares raw property values.

"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping


@dataclass(frozen=True, slots=True, order=True)
class Revision:
    """Explicit monotonic revision; identity components are values, never mutable counters."""

    value: int = 0

    def __post_init__(self) -> None:
        if self.value < 0:
            raise ValueError("revisions must be non-negative")

    def advance(self) -> Revision:
        return Revision(self.value + 1)


class FactDomain(StrEnum):
    """The projection's ownership units."""

    CONNECTION = "connection"
    MEDIA = "media"
    TRACK = "track"
    CUE = "cue"
    RENDER_SPACE = "render-space"
    TIMING = "timing"
    POINTER = "pointer"
    PAUSE = "pause"
    EOF = "eof"
    PRESENTATION = "presentation"


class RetireReason(StrEnum):
    CUE_TEXT = "cue-text"
    CUE_START = "cue-start"
    CUE_END = "cue-end"
    TRACK = "track"
    SOURCE = "source"
    CONNECTION = "connection"
    ROLE = "role"


# Raw mpv property names, grouped by the domain that owns their interpretation.
CUE_PROPERTIES = frozenset({"sub-text", "sub-start", "sub-end"})
SOURCE_PROPERTIES = ("track-list", "aid", "sub-start", "sub-end", "time-pos")
AUTHORED_PROPERTIES = frozenset({"sub-text/ass-full", "secondary-sub-text"})
TRACK_PROPERTIES = frozenset({"sid"})
TIMING_PROPERTIES = frozenset({"sub-delay", "time-pos"})
POINTER_PROPERTIES = frozenset({"mouse-pos"})
PAUSE_PROPERTIES = frozenset({"pause"})
EOF_PROPERTIES = frozenset({"eof-reached"})
RENDER_SPACE_PROPERTIES = frozenset(
    {
        "osd-dimensions",
        "video-out-params",
        "options/sub-ass-override",
        "options/sub-ass-scale-with-window",
        "options/sub-scale",
        "options/sub-pos",
        "options/sub-use-margins",
        "options/sub-ass-force-margins",
        "options/sub-ass-video-aspect-override",
        "options/sub-ass-use-video-data",
        "options/sub-ass-style-overrides",
        "options/sub-ass-styles",
        "options/sub-scale-with-window",
        "options/sub-scale-by-window",
        "options/blend-subtitles",
        "options/sub-filter-sdh",
        "options/sub-filter-regex-enable",
        "options/sub-filter-regex",
        "options/sub-filter-jsre",
        "options/sub-font-provider",
        "options/embeddedfonts",
        "options/sub-fonts-dir",
        "options/sub-font",
        "options/osd-fonts-dir",
        "options/osd-font-provider",
        "options/osd-font",
        "options/osd-justify",
        # `converted.STYLE_OPTIONS` — the style mpv applies to a track it converted. Observed so
        # `_render_inputs` does not block on them per cue, and counted a render-space input so a
        # mid-episode change re-measures the boxes it just moved.
        "options/sub-font-size",
        "options/sub-color",
        "options/sub-outline-color",
        "options/sub-back-color",
        "options/sub-border-style",
        "options/sub-outline-size",
        "options/sub-shadow-offset",
        "options/sub-spacing",
        "options/sub-margin-x",
        "options/sub-margin-y",
        "options/sub-align-x",
        "options/sub-align-y",
        "options/sub-blur",
        "options/sub-bold",
        "options/sub-italic",
        "options/sub-justify",
        "options/video-crop",
        "options/video-rotate",
        # Renderer state, not document style: mpv sets each on the libass renderer, so a
        # mid-episode change moves the boxes without touching the track.
        "options/sub-shaper",
        "options/osd-shaper",
        "options/sub-ass-justify",
        "options/sub-line-spacing",
        "options/sub-hinting",
        "options/sub-scale-signs",
    }
)
# A changed authored-text input invalidates the cached ``sub-text/ass-full`` probe.
_AUTHORED_STALE_PROPERTIES = frozenset({"sub-text"}) | TRACK_PROPERTIES
#: Every observation a geometry request is derived from — the render space plus the authored cue
#: rows and their timing. Wider than the render space: a new cue changes the geometry inputs
#: without changing the space they are laid out in.
GEOMETRY_INPUT_PROPERTIES = RENDER_SPACE_PROPERTIES | {
    "options/sub-fix-timing",
    "options/sub-speed",
    "options/sub-fps",
    "options/play-direction",
    "sub-text/ass-full",
    "sub-start",
    "sub-end",
    "subtitle-layout-revision",
    "options/subtitle-layout",
    "playlist",
}

_RETIRE_ON_CHANGE = {
    "sub-text": RetireReason.CUE_TEXT,
    "sub-start": RetireReason.CUE_START,
    "sub-end": RetireReason.CUE_END,
    "sid": RetireReason.TRACK,
}
# sub-start/sub-end only conflict against an installed identity's own observed timing; a bare
# None or a value equal to what was installed is not evidence that the cue changed.
_TIMED_RETIREMENT = {"sub-start": "start", "sub-end": "end"}


@dataclass(frozen=True, slots=True)
class InstalledCue:
    """Timing the owning reducer recorded when it installed the current cue identity."""

    start: object = None
    end: object = None


@dataclass(frozen=True, slots=True)
class ConnectionFacts:
    epoch: int = 0
    ready: bool = True


@dataclass(frozen=True, slots=True)
class MediaFacts:
    source: Revision = Revision()
    path: object = None


@dataclass(frozen=True, slots=True)
class TrackFacts:
    track: Revision = Revision()
    sid: object = None
    role: str = ""


@dataclass(frozen=True, slots=True)
class CueFacts:
    cue: Revision = Revision()
    text: str = ""
    start: object = None
    end: object = None
    installed: InstalledCue | None = None
    authored_stale: bool = True
    awaiting_text: bool = False


class PlaybackCueView(Protocol):
    """The immutable playback fact shared with cue-consuming features."""

    @property
    def cue(self) -> CueFacts: ...


@dataclass(frozen=True, slots=True)
class RenderSpaceFacts:
    render_space: Revision = Revision()


@dataclass(frozen=True, slots=True)
class TimingFacts:
    delay: object = None
    position: object = None


@dataclass(frozen=True, slots=True)
class PointerFacts:
    position: object = None


@dataclass(frozen=True, slots=True)
class ObservedCue:
    """Semantic cue identity. Identical text under a new source/track/role/cue is a new value."""

    source: Revision
    track: Revision
    role: str
    text: str
    start: object
    end: object
    cue: Revision


# --- deltas -----------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SourceChanged:
    source: Revision


@dataclass(frozen=True, slots=True)
class MediaPathChanged:
    path: object


@dataclass(frozen=True, slots=True)
class SubtitleSelectionChanged:
    track: Revision
    sid: object
    role: str


@dataclass(frozen=True, slots=True)
class SubtitleTracksChanged:
    pass


@dataclass(frozen=True, slots=True)
class CueObservationChanged:
    cue: ObservedCue


@dataclass(frozen=True, slots=True)
class CueIdentityRetired:
    reason: RetireReason


@dataclass(frozen=True, slots=True)
class AuthoredCueStale:
    """The cached authored-ASS probe no longer matches the observed cue."""


@dataclass(frozen=True, slots=True)
class RenderSpaceChanged:
    render_space: Revision
    property_name: str


@dataclass(frozen=True, slots=True)
class GeometryInputChanged:
    """An input a geometry request is derived from changed; the cached hit map is stale."""

    property_name: str


@dataclass(frozen=True, slots=True)
class SubtitleTimingChanged:
    delay: object


@dataclass(frozen=True, slots=True)
class PointerMoved:
    position: object


@dataclass(frozen=True, slots=True)
class PauseChanged:
    paused: bool


@dataclass(frozen=True, slots=True)
class EndOfFileChanged:
    """Playback reached, or left, the end of the file.

    A delta *is* the edge — it exists only when the value changed — so a consumer needs no
    seen-it-already flag to keep mpv sitting paused at EOF from re-triggering it.
    """

    reached: bool


@dataclass(frozen=True, slots=True)
class SecondaryTextChanged:
    """The secondary subtitle text used by the translation reveal changed."""

    value: object


@dataclass(frozen=True, slots=True)
class ConnectionChanged:
    epoch: int
    ready: bool


type PlaybackDelta = (
    SourceChanged
    | MediaPathChanged
    | SubtitleSelectionChanged
    | SubtitleTracksChanged
    | CueObservationChanged
    | CueIdentityRetired
    | AuthoredCueStale
    | RenderSpaceChanged
    | GeometryInputChanged
    | SubtitleTimingChanged
    | PointerMoved
    | PauseChanged
    | EndOfFileChanged
    | SecondaryTextChanged
    | ConnectionChanged
)

_DELTA_DOMAIN: dict[type, FactDomain] = {
    SourceChanged: FactDomain.MEDIA,
    MediaPathChanged: FactDomain.MEDIA,
    SubtitleSelectionChanged: FactDomain.TRACK,
    SubtitleTracksChanged: FactDomain.TRACK,
    CueObservationChanged: FactDomain.CUE,
    CueIdentityRetired: FactDomain.CUE,
    AuthoredCueStale: FactDomain.CUE,
    RenderSpaceChanged: FactDomain.RENDER_SPACE,
    GeometryInputChanged: FactDomain.RENDER_SPACE,
    SubtitleTimingChanged: FactDomain.TIMING,
    PointerMoved: FactDomain.POINTER,
    PauseChanged: FactDomain.PAUSE,
    EndOfFileChanged: FactDomain.EOF,
    SecondaryTextChanged: FactDomain.PRESENTATION,
    ConnectionChanged: FactDomain.CONNECTION,
}

_EMPTY_PROPERTIES: Mapping[str, object] = MappingProxyType({})


@dataclass(frozen=True, slots=True)
class PlaybackState:
    """One immutable projection of every observed playback fact."""

    connection: ConnectionFacts = ConnectionFacts()
    media: MediaFacts = MediaFacts()
    track: TrackFacts = TrackFacts()
    cue: CueFacts = CueFacts()
    render_space: RenderSpaceFacts = RenderSpaceFacts()
    timing: TimingFacts = TimingFacts()
    pointer: PointerFacts = PointerFacts()
    paused: bool = False
    cue_text_unconfirmed: bool = False
    sid_observations: int = 0
    pending_source: frozenset[str] = frozenset()
    properties: Mapping[str, object] = _EMPTY_PROPERTIES

    def value(self, name: str) -> object:
        return self.properties.get(name)

    def observes(self, name: str) -> bool:
        return name in self.properties

    def identity(self) -> ObservedCue:
        """The cue identity implied by the current facts."""
        return ObservedCue(
            self.media.source,
            self.track.track,
            self.track.role,
            self.cue.text,
            self.cue.start,
            self.cue.end,
            self.cue.cue,
        )

    def _with_property(self, name: str, data: object) -> PlaybackState:
        properties = dict(self.properties)
        properties[name] = data
        return replace(self, properties=MappingProxyType(properties))


@dataclass(frozen=True, slots=True)
class Projected:
    state: PlaybackState
    deltas: tuple[PlaybackDelta, ...] = ()


class PlaybackProjection:
    """Pure reducer over ordered mpv observations; performs no I/O and holds no state."""

    def _publish(self, deltas: Iterable[PlaybackDelta]) -> tuple[PlaybackDelta, ...]:
        return tuple(deltas)

    def observe(
        self,
        state: PlaybackState,
        name: str,
        data: object,
        *,
        connection_epoch: int | None = None,
    ) -> Projected:
        """Reduce one ordered property observation. An older epoch cannot change state."""
        if connection_epoch is not None and connection_epoch != state.connection.epoch:
            return Projected(state)
        if not name:
            return Projected(state)
        if name in state.pending_source:
            # Even an unavailable observation supersedes a pending snapshot reply.
            state = replace(state, pending_source=state.pending_source - {name})
        changed = not state.observes(name) or state.value(name) != data
        if name == "sid":
            state = replace(state, sid_observations=state.sid_observations + 1)
        confirming = name == "sub-text" and state.cue_text_unconfirmed
        if confirming:
            state = replace(state, cue_text_unconfirmed=False)
        if not changed and not (name == "sub-text" and state.cue.awaiting_text):
            # An observed echo confirms an optimistically installed navigation target.
            if confirming:
                return Projected(state, (CueObservationChanged(state.identity()),))
            return Projected(state)
        state, deltas = self._interpret(state, name, data)
        return Projected(state._with_property(name, data), self._publish(deltas))

    def seed(self, state: PlaybackState, name: str, data: object) -> PlaybackState:
        """Record an initial observer snapshot. A seed establishes facts, it observes no change."""
        return self.observe(state, name, data).state

    def seed_all(self, state: PlaybackState, values: Mapping[str, object]) -> PlaybackState:
        for name, data in values.items():
            state = self.seed(state, name, data)
        return state

    def _interpret(
        self, state: PlaybackState, name: str, data: object
    ) -> tuple[PlaybackState, tuple[PlaybackDelta, ...]]:
        deltas: list[PlaybackDelta] = []
        state, retired = self._retire_conflict(state, name, data)
        deltas.extend(retired)
        if name in _AUTHORED_STALE_PROPERTIES:
            state = replace(state, cue=replace(state.cue, authored_stale=True))
            deltas.append(AuthoredCueStale())
        state, domain_deltas = self._apply_domain(state, name, data)
        deltas.extend(domain_deltas)
        if name in GEOMETRY_INPUT_PROPERTIES:
            deltas.append(GeometryInputChanged(name))
        return state, tuple(deltas)

    def _begin_source(self, state: PlaybackState) -> PlaybackState:
        if not state.observes("path"):
            return state
        state = self._await_cue_text(state)
        # Keep the slots observed so admission cannot query a different instant.
        return replace(
            state,
            cue=replace(state.cue, start=None, end=None),
            timing=replace(state.timing, position=None),
            pending_source=frozenset(SOURCE_PROPERTIES),
            properties=MappingProxyType({**state.properties, **dict.fromkeys(SOURCE_PROPERTIES)}),
        )

    def _apply_domain(
        self, state: PlaybackState, name: str, data: object
    ) -> tuple[PlaybackState, tuple[PlaybackDelta, ...]]:
        if name == "path":
            return self._begin_source(state), (MediaPathChanged(data),)
        if name == "track-list":
            return state, (SubtitleTracksChanged(),)
        if name in TRACK_PROPERTIES:
            track = replace(state.track, track=state.track.track.advance(), sid=data)
            state = replace(state, track=track)
            return state, (SubtitleSelectionChanged(track.track, data, track.role),)
        if name in CUE_PROPERTIES:
            # One delta per changed cue fact, carrying the identity that fact implies. The reducer
            # sees one observation at a time and has no batch, so coalescing a split burst
            # (sub-start, sub-text, sub-end) is the drain's job, by ObservedCue equality.
            return self._apply_cue(state, name, data)
        if name in RENDER_SPACE_PROPERTIES:
            render_space = RenderSpaceFacts(state.render_space.render_space.advance())
            state = replace(state, render_space=render_space)
            return state, (RenderSpaceChanged(render_space.render_space, name),)
        if name in TIMING_PROPERTIES:
            field = "delay" if name == "sub-delay" else "position"
            state = replace(state, timing=replace(state.timing, **{field: data}))
            if name != "sub-delay":
                return state, ()
            return state, (SubtitleTimingChanged(data),)
        if name in POINTER_PROPERTIES:
            state = replace(state, pointer=PointerFacts(data))
            return state, (PointerMoved(data),)
        if name in PAUSE_PROPERTIES:
            paused = bool(data)
            state = replace(state, paused=paused)
            return state, (PauseChanged(paused),)
        if name in EOF_PROPERTIES:
            return state, (EndOfFileChanged(bool(data)),)
        if name == "secondary-sub-text":
            return state, (SecondaryTextChanged(data),)
        return state, ()

    def _apply_cue(
        self, state: PlaybackState, name: str, data: object
    ) -> tuple[PlaybackState, tuple[PlaybackDelta, ...]]:
        if name == "sub-text":
            cue = replace(
                state.cue, text=str(data or ""), cue=state.cue.cue.advance(), awaiting_text=False
            )
        elif name == "sub-start":
            cue = replace(state.cue, start=data)
        else:
            cue = replace(state.cue, end=data)
        state = replace(state, cue=cue)
        return state, () if cue.awaiting_text else (CueObservationChanged(state.identity()),)

    def _retire_conflict(
        self, state: PlaybackState, name: str, data: object
    ) -> tuple[PlaybackState, tuple[PlaybackDelta, ...]]:
        reason = _RETIRE_ON_CHANGE.get(name)
        if reason is RetireReason.TRACK and state.observes(name):
            return self.retire(state, reason)
        if reason is RetireReason.TRACK:
            return state, ()
        if reason is None or state.cue.installed is None:
            return state, ()
        timed = _TIMED_RETIREMENT.get(name)
        if timed is not None and (data is None or data == getattr(state.cue.installed, timed)):
            return state, ()
        if timed is not None and getattr(state.cue.installed, timed) is None:
            installed = replace(state.cue.installed, **{timed: data})
            return replace(state, cue=replace(state.cue, installed=installed)), ()
        return self.retire(state, reason)

    # --- identity lifecycle, owned by the projection ------------------------------------------

    def _await_cue_text(self, state: PlaybackState) -> PlaybackState:
        return replace(
            state, cue=replace(state.cue, text="", awaiting_text=True), cue_text_unconfirmed=False
        )

    def install(self, state: PlaybackState, *, start: object, end: object) -> PlaybackState:
        """Record the timing the owning reducer bound to the cue identity it just installed."""
        return replace(state, cue=replace(state.cue, installed=InstalledCue(start, end)))

    def retire(
        self, state: PlaybackState, reason: RetireReason, *, preserve_cue_text: bool = False
    ) -> tuple[PlaybackState, tuple[PlaybackDelta, ...]]:
        """Retire the installed identity. Idempotent: a second conflict emits nothing."""
        if not preserve_cue_text and reason in {RetireReason.SOURCE, RetireReason.TRACK}:
            state = self._await_cue_text(state)
        if state.cue.installed is None:
            return state, ()
        state = replace(state, cue=replace(state.cue, installed=None))
        return state, (CueIdentityRetired(reason),)

    # --- lifecycle observations ---------------------------------------------------------------

    def cue_replaced(self, state: PlaybackState, text: str) -> PlaybackState:
        """Record a cue the owning reducer chose itself rather than observed from mpv.

        A SessionController-side cue change — a language or track switch clearing the line — is a statement
        about the very fact ``sub-text`` names. Without it the projection keeps mpv's last text and
        the next changed cue fact reconciles that back over the SessionController's, so the cleared cue
        returns: two representations of one fact, which is what invariant 13 forbids.

        The observed value moves with it, so a later mpv observation of the *old* text is a change
        again and republishes. Emitting no delta is deliberate — the caller is the one making the
        decision, and handing it back would only invite it to act on its own write.
        """
        if text == state.cue.text:
            return state
        cue = replace(state.cue, text=text, cue=state.cue.cue.advance())
        return replace(state, cue=cue, cue_text_unconfirmed=True)._with_property("sub-text", text)

    def source_replaced(
        self, state: PlaybackState, path: object = None, *, preserve_cue_text: bool = False
    ) -> Projected:
        """A new media source is live: bump the source revision and retire the old identity."""
        media = MediaFacts(state.media.source.advance(), path)
        state, retired = self.retire(
            replace(state, media=media), RetireReason.SOURCE, preserve_cue_text=preserve_cue_text
        )
        state = replace(state, cue=replace(state.cue, authored_stale=True))
        return Projected(state, self._publish((SourceChanged(media.source), *retired)))

    def role_changed(self, state: PlaybackState, role: str) -> Projected:
        """A same-SID subtitle role change retires the old semantic identity."""
        if role == state.track.role:
            return Projected(state)
        track = replace(state.track, track=state.track.track.advance(), role=role)
        state, retired = self.retire(replace(state, track=track), RetireReason.ROLE)
        return Projected(
            state,
            self._publish((SubtitleSelectionChanged(track.track, track.sid, role), *retired)),
        )

    def connection_changed(self, state: PlaybackState, *, epoch: int, ready: bool) -> Projected:
        """Apply a connection transition. A replacement epoch retires cue identity first."""
        if epoch < state.connection.epoch:
            return Projected(state)
        replaced = epoch > state.connection.epoch
        state = replace(state, connection=ConnectionFacts(epoch, ready))
        deltas: tuple[PlaybackDelta, ...] = ()
        if replaced or not ready:
            state, deltas = self.retire(state, RetireReason.CONNECTION)
        # Observed values survive a replacement on purpose: the gateway replays every observer, and
        # a replayed identical value is not evidence that the cue changed.
        return Projected(state, self._publish((*deltas, ConnectionChanged(epoch, ready))))
