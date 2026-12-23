"""Windowed in-mpv subtitle sidebar and deferred-capture backlog surface."""

from __future__ import annotations

import sqlite3
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from heapq import merge
from typing import TYPE_CHECKING

from saitenka_tokenize.languages import SECOND_LANG

from saitenka import otel_metrics
from saitenka.app import study_text
from saitenka.app.features.analysis.episode_analysis import cue_result
from saitenka.app.overlay_ids import OverlayId
from saitenka.app.study_text import DISABLED, StudyRules
from saitenka.app.subnav_policy import seek_position
from saitenka.app.subtitles import SidebarAction, SidebarRow, render_sidebar
from saitenka.model import in_rect
from saitenka.runtime import events
from saitenka.runtime.sidebar import MANUAL_SCROLL_HOLD, SidebarState

if TYPE_CHECKING:
    from collections.abc import Callable

    from saitenka_subtitles import Cue, CueIndex

    from saitenka.app.backlog import BacklogEntry, BacklogStore, MediaRecord
    from saitenka.app.features.mining import mined_store
    from saitenka.app.features.mining.mined_store import MinedCard
    from saitenka.app.lifecycle_surfaces import LifecycleSurfaces
    from saitenka.runtime.interaction_slice import SidebarStore

SIDEBAR_ID = OverlayId.SIDEBAR
PLAIN = (236, 241, 247, 255)


@dataclass
class SidebarPanel:
    """What the sidebar's last paint left behind: where it landed, what it hit-tests to, how many
    rows it measured, and the per-cue colouring it memoised.

    None of it is in the slice. The first three describe one paint on one screen — the same cut the
    picker makes — and `style_cache` is a memo rather than a fact: a reducer carrying it would be
    threading a cache through a state transition, and the state would then differ from itself
    depending on what had been drawn.
    """

    rect: tuple[int, int, int, int] | None = None
    hits: tuple = ()
    #: Rows the last draw measured. The wheel clamps against it, so it is read back — but it is an
    #: output of rendering, which is why it rides on `SidebarScrolled` rather than living in the slice.
    total: int = 0
    style_cache: dict = field(default_factory=dict)


def _format_time(seconds: float) -> str:
    total = max(0, int(seconds))
    return f"{total // 60:02d}:{total % 60:02d}"


def _capacity(osd: tuple[int, int], scale: float) -> int:
    """How many rows fit, from the screen and the chrome scale alone."""
    height = max(180, round(osd[1] * 0.84))
    return max(1, (height - round(52 * scale) - round(28 * scale)) // round(54 * scale))


@dataclass(frozen=True, slots=True)
class SidebarView:
    """Everything the sidebar renders from, cut by contract rather than by call chain.

    The groups are the sanctioned contracts and nothing else: the surface's own state, the cue
    identity it highlights, presentation, the media path, mining, and the dictionary. No member
    reaches a sixth thing, which is what keeps this from being the host under a new name.

    `backlog` and `mined` are factories rather than stores because drawing must not materialise a
    database — two of the three views guard on the file existing first, and building the stores
    when the view is built would defeat both guards.

    `active` is located once per operation instead of per call. `update` used to compare against
    one `_active_index` and then redraw against a second, freshly read one; a redraw that drew a
    different cue than the comparison decided on is a bug shape, not a feature.
    """

    store: SidebarStore
    panel: SidebarPanel
    active: int
    index: CueIndex | None
    language: str
    osd: tuple[int, int]
    chrome_scale: float
    surfaces: LifecycleSurfaces
    video: str | None
    backlog: Callable[[], BacklogStore]
    mined: Callable[[], mined_store.MinedCardStore]
    mined_exists: bool
    #: Same shape and same reason as `mined_exists`: a view that could answer this by asking the
    #: store would have had to open one, which is exactly what the guard exists to prevent.
    backlog_exists: bool
    scorer: object
    tokenizer: object
    analysis: object
    can_mine: bool
    study_rules: StudyRules = DISABLED
    subtitle_delay: float | None = 0.0

    @property
    def state(self) -> SidebarState:
        """Read through to the slice, never snapshotted onto the view.

        The view is built once per operation and `show`/`scroll`/`follow` all dispatch and *then*
        draw — so a captured state would have the draw render the state from before the event that
        prompted it, which for `show` means drawing a sidebar that is still closed.
        """
        return self.store.current

    @property
    def capacity(self) -> int:
        return _capacity(self.osd, self.chrome_scale)

    @property
    def active_cue(self) -> Cue | None:
        if self.index is None or self.active < 0:
            return None
        return self.index.cues[self.active]


def _active_index(index: CueIndex | None, text: str, *, sub_start, time_pos, preferred: int) -> int:
    """Which cue the sidebar highlights: the one matching `text`, disambiguated by timing.

    Pure, and takes the facts rather than the host — the whole body was already a `locate` over
    four values the caller reads anyway, so holding the SessionController only made it untestable without one.
    """
    if index is None:
        return -1
    return index.locate(text=text, sub_start=sub_start, time_pos=time_pos, preferred=preferred)


def _cue_parts(
    cache: dict,
    cue_index: int,
    cue: Cue,
    *,
    language: str,
    scorer,
    tokenizer,
    rules: StudyRules = DISABLED,
) -> tuple[tuple[str, tuple], ...]:
    """Coloured spans for one cue, memoised in ``cache``.

    The key carries the scorer's identity as well as the language: the same line scores differently
    once the known-word set changes, and a cache keyed only on text would keep serving the colours
    from before.
    """
    if language == SECOND_LANG or scorer is None:
        return ((cue.text.replace("\n", " "), PLAIN),)
    key = (language, cue_index, cue.text, id(scorer), rules)
    cached = cache.get(key)
    if cached is not None:
        return cached
    text = cue.text.replace("\\N", "\n").replace("\r", "")
    tokens = study_text.tokenize_text(text, tokenizer, rules)
    styles = scorer.score_line(tokens)
    parts = tuple((token.surface, style.color) for token, style in zip(tokens, styles, strict=True))
    if rules.enabled:
        parts = _authored_parts(text, tokens, styles)
    cache[key] = parts
    return parts


def _authored_parts(text, tokens, styles) -> tuple[tuple[str, tuple], ...]:
    parts = []
    end = 0
    for token, style in zip(tokens, styles, strict=True):
        if token.start > end:
            parts.append((text[end : token.start].replace("\n", " "), PLAIN))
        parts.append((token.surface.replace("\n", " "), style.color))
        end = token.end
    if end < len(text):
        parts.append((text[end:].replace("\n", " "), PLAIN))
    return tuple(parts)


@dataclass(frozen=True, slots=True)
class _CaptureResolver:
    """Prefer exact authored spans; tolerate persisted rounding only for one study owner."""

    authored: dict[tuple[float, float], set[int]]
    logical: dict[tuple[float, float], set[int]]
    spans: tuple[tuple[float, float], ...]
    starts: tuple[float, ...]

    @classmethod
    def from_index(cls, index: CueIndex | None) -> _CaptureResolver:
        authored: defaultdict[tuple[float, float], set[int]] = defaultdict(set)
        logical: defaultdict[tuple[float, float], set[int]] = defaultdict(set)
        if index is not None:
            for owner, cue in zip(index.authored_study_positions, index.authored.cues, strict=True):
                authored[cue.start, cue.end].add(owner)
            for owner, cue in enumerate(index.cues):
                logical[cue.start, cue.end].add(owner)
        # Span keys inherit each index's start order.
        spans = tuple(dict.fromkeys(merge(authored, logical, key=lambda span: span[0])))
        return cls(authored, logical, spans, tuple(span[0] for span in spans))

    def resolve(self, start: float, end: float) -> int | None:
        for owners in (self.authored.get((start, end)), self.logical.get((start, end))):
            if owners:
                return next(iter(owners)) if len(owners) == 1 else None
        owners = set()
        for span in self.spans[
            bisect_left(self.starts, start - 0.05) : bisect_right(self.starts, start + 0.05)
        ]:
            if abs(span[0] - start) < 0.05 and abs(span[1] - end) < 0.05:
                owners.update(self.authored.get(span, ()))
                owners.update(self.logical.get(span, ()))
        return next(iter(owners)) if len(owners) == 1 else None


def _cue_statuses(index: CueIndex, video: str, store: BacklogStore) -> dict[int, str]:
    """Mined status per cue index, for the Mine column.

    Takes the three facts rather than the host. The store stays lazily built by the caller: opening
    the tab for a session with no video must not materialise an empty backlog, which is why this
    asks for a store instead of reaching for one.
    """
    entries = store.entries_for_path(video)
    resolve = _CaptureResolver.from_index(index).resolve
    statuses: dict[int, str] = {}
    for entry in entries:
        cue_index = resolve(entry.cue_start, entry.cue_end)
        if cue_index is not None:
            statuses[cue_index] = entry.status
    return statuses


def _analysis_status(analysis, cue_index: int) -> str | None:
    result = cue_result(analysis, cue_index)
    if result is None:
        return None
    labels = []
    for label, count in (("N+1", result.n_plus_one_count), ("N+2", result.n_plus_two_count)):
        if count:
            labels.append(label if count == 1 else f"{label} ×{count}")
    return " · ".join(labels) or None


def _track_rows(view: SidebarView, first: int, capacity: int) -> tuple[list[SidebarRow], int]:
    index = view.index
    if index is None:
        return [], 0
    video = view.video
    statuses = _cue_statuses(index, video, view.backlog()) if video else {}
    active = view.active
    rows: list[SidebarRow] = []
    for cue_index in range(first, min(len(index), first + capacity)):
        cue = index.cues[cue_index]
        actions: tuple[SidebarAction, ...] = ()
        if cue_index == active:
            actions = (SidebarAction("B", "bookmark", cue_index),)
            if view.can_mine:
                actions += (SidebarAction("+", "mine", cue_index),)
        status = " · ".join(
            label
            for label in (statuses.get(cue_index), _analysis_status(view.analysis, cue_index))
            if label
        )
        rows.append(
            SidebarRow(
                value=cue_index,
                timestamp=_format_time(cue.start),
                text=cue.text,
                parts=_cue_parts(
                    view.panel.style_cache,
                    cue_index,
                    cue,
                    language=view.language,
                    scorer=view.scorer,
                    tokenizer=view.tokenizer,
                    rules=view.study_rules,
                ),
                status=status or None,
                active=cue_index == active,
                click_kind="seek",
                actions=actions,
            )
        )
    return rows, len(index)


def _status_groups(store: BacklogStore) -> dict[int, list[str]]:
    grouped: dict[int, list[str]] = defaultdict(list)
    for item in store.summary():
        media_id = item["id"]
        if isinstance(media_id, int) and item["status"]:
            grouped[media_id].append(f"{item['status']} {item['count']}")
    return grouped


def _candidate_rows(store: BacklogStore, video: str | None) -> list[SidebarRow]:
    if not video:
        return []
    match = store.match(video)
    if match.confirmed or not match.choices:
        return []
    label = "Possible match" if match.kind == "candidate" else "Choose same-name media"
    return [
        SidebarRow(
            value=choice.id,
            timestamp="link",
            text=f"{label}: {choice.original_basename}",
            parts=((f"{label}: {choice.original_basename}", PLAIN),),
            actions=(SidebarAction("✓", "relink", choice.id),),
        )
        for choice in match.choices
    ]


def _media_row(record: MediaRecord, statuses: list[str]) -> SidebarRow:
    status = " · ".join(statuses) or "empty"
    count = sum(int(item.split()[-1]) for item in statuses)
    return SidebarRow(
        value=record.id,
        timestamp=str(count),
        text=record.original_basename,
        parts=((record.original_basename, PLAIN),),
        status=status,
    )


def _entry_text(entry: BacklogEntry, language: str) -> str:
    """The side of a bookmark the reader's current language wants, falling back to the other."""
    if language == SECOND_LANG:
        return entry.en_text or entry.jp_text
    return entry.jp_text or entry.en_text


def _entry_row(entry: BacklogEntry, *, active: bool, language: str) -> SidebarRow:
    text = _entry_text(entry, language)
    return SidebarRow(
        value=entry.id,
        timestamp=_format_time(entry.cue_start),
        text=text,
        parts=((text.replace("\n", " "), PLAIN),),
        status=entry.status,
        active=active,
        click_kind="backlog-seek",
    )


def _matched_entry_rows(
    active: int, index, language: str, store: BacklogStore, video: str | None
) -> list[SidebarRow]:
    if not video:
        return []
    resolve = _CaptureResolver.from_index(index).resolve
    return [
        _entry_row(
            entry, active=resolve(entry.cue_start, entry.cue_end) == active, language=language
        )
        for entry in store.entries_for_path(video)
    ]


def _summary_rows(view: SidebarView) -> list[SidebarRow]:
    store = view.backlog()
    grouped = _status_groups(store)
    video = view.video
    candidates = _candidate_rows(store, video)
    matched = _matched_entry_rows(view.active, view.index, view.language, store, video)
    return (
        candidates
        + matched
        + [_media_row(record, grouped.get(record.id, [])) for record in store.all_media()]
    )


def _mined_row(card: MinedCard, *, active: bool) -> SidebarRow:
    text = f"{card.expression}（{card.reading}）" if card.reading else card.expression
    return SidebarRow(
        value=card.note_id,
        timestamp=_format_time(card.cue_start) if card.media_start is not None else "",
        text=text,
        parts=((text.replace("\n", " "), PLAIN),),
        status="mined",
        active=active,
        click_kind="mine-open",
    )


def _mine_rows(view: SidebarView) -> list[SidebarRow]:
    """This episode's mined cards (#253), newest cue order, each openable in the card preview. Never
    materialises an empty store just by opening the tab (mirrors ``mark_active_mined``'s guard)."""
    if not view.video or not view.mined_exists:
        return []
    store = view.mined()
    resolve = _CaptureResolver.from_index(view.index).resolve
    return [
        _mined_row(
            card,
            active=card.media_start is not None
            and resolve(card.cue_start, card.cue_end) == view.active,
        )
        for card in store.for_path(view.video)
    ]


def draw(view: SidebarView) -> None:
    state = view.state
    if not state.open:
        return
    scale = view.chrome_scale
    margin = round(18 * scale)
    target_width = min(
        round(620 * scale),
        max(round(360 * scale), round(view.osd[0] * 0.4 * scale)),
    )
    width = max(320, min(target_width, view.osd[0] - margin * 2))
    height = max(180, round(view.osd[1] * 0.84))
    x, y = view.osd[0] - width - margin, round(view.osd[1] * 0.08)
    capacity = view.capacity
    unavailable = None
    try:
        if state.view == "track":
            rows, total = _track_rows(view, state.scroll, capacity)
            if view.index is None or len(view.index) == 0:
                unavailable = "Subtitle cue index unavailable"
        elif state.view == "mine":
            all_rows = _mine_rows(view)
            total = len(all_rows)
            rows = all_rows[state.scroll : state.scroll + capacity]
            if not rows:
                unavailable = "No mined cards for this episode"
        else:
            all_rows = _summary_rows(view)
            total = len(all_rows)
            rows = all_rows[state.scroll : state.scroll + capacity]
            if not rows:
                unavailable = "Backlog is empty"
    except (OSError, sqlite3.Error, ValueError) as exc:
        rows, total, unavailable = [], 0, f"{state.view.title()} unavailable: {exc}"
    rendered = render_sidebar(
        rows,
        width=width,
        height=height,
        view=state.view,
        total=total,
        first=state.scroll,
        unavailable=unavailable,
        scale=scale,
    )
    panel = view.panel
    panel.rect = (x, y, width, height)
    panel.hits = rendered.hitboxes
    panel.total = total
    view.surfaces.present(rendered.image, x, y, oid=SIDEBAR_ID)


def _drive(view: SidebarView, event) -> bool:
    """Reduce one sidebar event and carry out the redraw it decided on, if it decided on one."""
    if not view.store.dispatch(event):
        return False
    draw(view)
    return True


def show(view: SidebarView) -> None:
    """Open the sidebar, centred on the active row."""
    _drive(view, events.SidebarShown(view.active, view.capacity))


def hide(view: SidebarView) -> None:
    view.store.dispatch(events.SidebarHidden())
    view.surfaces.remove(SIDEBAR_ID)
    view.panel.rect = None
    view.panel.hits = ()


def index_changed(view: SidebarView) -> None:
    view.panel.style_cache.clear()
    _drive(view, events.SidebarReindexed())


def contains(state: SidebarState, panel: SidebarPanel, x: float, y: float) -> bool:
    """Whether ``(x, y)`` is inside the shown sidebar."""
    if not (state.open and panel.rect):
        return False
    return in_rect(panel.rect, x, y)


def wheel(view: SidebarView, steps: int, pointer, *, hold: Callable[[float], bool]) -> bool:
    if not view.state.open:
        return False
    at = pointer or {}
    if not contains(view.state, view.panel, at.get("x", -1), at.get("y", -1)):
        return False
    # `hold` is armed here and its answer carried, not assumed: the reducer decides what a refusal
    # means, and a hold that could never be released would suppress auto-follow for the rest of the
    # session — worse than a manual scroll the next cue scrolls away from.
    _drive(
        view,
        events.SidebarScrolled(
            steps, max(0, view.panel.total - view.capacity), hold(MANUAL_SCROLL_HOLD)
        ),
    )
    return True


def follow(view: SidebarView) -> None:
    """Offer the sidebar a chance to re-centre on the active row; the slice decides whether it does."""
    _drive(
        view,
        events.SidebarFollowed(
            view.active,
            view.capacity,
            (view.osd, id(view.index), view.language, id(view.scorer)),
        ),
    )


@dataclass(frozen=True, slots=True)
class SidebarActions:
    """What a sidebar click can ask the session to do — the counterpart to `SidebarView`.

    Four members, one per owner the click reaches: PLAYBACK seeks, the mining feature bookmarks,
    mines and opens a mined card. In the target each is an event that owner reduces; this is the
    port that lets the click chain stop taking the host before those slices exist.
    """

    seek: Callable[[str, float], None]
    bookmark: Callable[[], None]
    mine: Callable[[], None]
    open_mined: Callable[[int], None]
    announce: Callable[[str], None] = lambda _message: None


def _seek_hit(view: SidebarView, actions: SidebarActions, hit) -> bool:
    if hit.kind == "seek" and view.index is not None:
        at = (
            seek_position(view.index.cues[hit.value], view.subtitle_delay)
            if view.subtitle_delay is not None
            else None
        )
        if at is None:
            actions.announce("cannot seek cue: unsupported subtitle timing or bounds")
        else:
            actions.seek("sidebar-seek-cue", at)
        return True
    if hit.kind == "backlog-seek":
        actions.seek("sidebar-seek-backlog", view.backlog().entry(hit.value).media_start)
        return True
    return False


def activate_hit(view: SidebarView, actions: SidebarActions, hit) -> None:
    if hit.kind.startswith("view:"):
        view.store.dispatch(events.SidebarViewSelected(hit.kind.split(":", 1)[1]))
    elif _seek_hit(view, actions, hit):
        return
    elif hit.kind == "bookmark":
        # No active-index re-check: the B/+ actions render ONLY on the active row, so re-gating on
        # `hit.value == _active_index` at click time just DROPS the click when playback drifted a cue
        # between redraw and click (#252) — the silent no-op the ungated Alt+b never had. Both paths now
        # act on the live cue; capture_current toasts if there genuinely isn't one.
        actions.bookmark()
    elif hit.kind == "mine":
        actions.mine()
    elif hit.kind == "mine-open":
        actions.open_mined(hit.value)
    elif hit.kind == "relink" and view.video:
        view.backlog().relink(hit.value, view.video)


def click(view: SidebarView, actions: SidebarActions, x: float, y: float) -> bool:
    panel = view.panel
    if not contains(view.state, panel, x, y) or panel.rect is None:
        return False
    local_x, local_y = x - panel.rect[0], y - panel.rect[1]
    hit = next((box for box in panel.hits if box.contains(local_x, local_y)), None)
    if hit is None:
        return True
    # Was blind: a sidebar click can mine / bookmark / relink (main-thread SQLite) + a full redraw. Span
    # it (kind = the action) so a report shows whether a click stutters — the surface #293 left uncovered.
    with otel_metrics.traced("sidebar_click", kind=hit.kind):
        activate_hit(view, actions, hit)
        draw(view)
    return True


def mine_active(view: SidebarView) -> None:
    """Mark the backlog entries covering the active cue as mined, then redraw."""
    cue = view.active_cue
    if not view.video or cue is None or not view.backlog_exists:
        return
    resolve = _CaptureResolver.from_index(view.index).resolve
    try:
        store = view.backlog()
        with otel_metrics.traced("backlog_write", op="set_status"):  # main-thread SQLite on a mine
            for entry in store.entries_for_path(view.video):
                if resolve(entry.cue_start, entry.cue_end) == view.active:
                    store.set_status(entry.id, "mined")
    except (OSError, sqlite3.Error, ValueError, KeyError):
        return
    draw(view)
