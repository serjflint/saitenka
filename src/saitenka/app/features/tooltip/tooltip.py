"""The base tooltip: hover a subtitle word → look up its dictionary entry → show a scrollable panel
anchored to the word, with a header ⊕ (mine) / 🔊 (speak). Owns the hover-hysteresis state machine
(word switches need a brief dwell; leaving the tooltip/nested-popup area lingers before hiding), the
click routing, and link navigation. Building, placing and compositing a panel is
:mod:`saitenka.app.features.tooltip.tooltip_panel`, which both this module and the nested popup render through.

Host-free: every entry takes the values its feature needs (`TipPorts`, `PanelPorts`, `WordLookup`,
`HoverInputs`, `HoverActions`, `ShowActions`, `ClickPorts`), built as `SessionController` properties.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from saitenka import otel_metrics
from saitenka.app import study_text
from saitenka.app.features.tooltip import nested_popup, tooltip_engaged
from saitenka.app.features.tooltip.hover_metadata import HoverMetadataKey
from saitenka.app.features.tooltip.popups import (
    ClickPorts,
    HoverActions,
    HoverInputs,
    HoverMetadata,
    Panel,
    PopupView,
    ShowActions,
    TipPorts,
    WordLookup,
    hovered_meta,
)
from saitenka.app.features.tooltip.tooltip_panel import (
    PanelKey,
    PanelPorts,
    compose_kind,
    decorate_and_upload,
    dispatch_hover,
    entry_for_tok,
    group_mined_of,
    is_mined,
    link_hit_at,
    panel_for,
    panel_key,
    place_tip,
    render_view,
    rows_panel,
    scroll_view,
    visible_scan_hit,
)
from saitenka.app.lifecycle_timers import LifecycleTimerKind
from saitenka.app.media import copy_clipboard, speak
from saitenka.app.mpv_egress import send_correlated
from saitenka.app.overlay_ids import OverlayId
from saitenka.app.perf import timed
from saitenka.app.subtitles import box_for_token
from saitenka.model import in_rect
from saitenka.panel import header_add_rect, header_speaker_rect
from saitenka.runtime import Owner, events
from saitenka.runtime import hover as hover_machine

if TYPE_CHECKING:
    from collections.abc import Callable

    from saitenka.app.features.tooltip.prefetch import TipScale
    from saitenka.app.features.tooltip.tooltip_panel import PanelStyle

_HIT_TEST_SAMPLE_EVERY = 8  # OTel hit-test histogram samples 1-in-N poll ticks (unlike perf.timed,
# which is an unconditional deque append and stays on every tick)
log = logging.getLogger(__name__)


# --- hover -----------------------------------------------------------------------------------------


def update_hover(ports: TipPorts, actions: HoverActions, inputs: HoverInputs) -> None:
    """Hover with hysteresis across the popup stack: keep each level alive while the cursor is on
    its trigger OR on the popup itself, lingering ``hide_delay`` after leaving both. Hovering a
    word *inside* the tooltip opens a nested scan popup."""
    tip = ports.tip
    with timed("hover_hit_test"):
        previous_mouse = tip.last_mouse
        failed = tip.failed_metadata
        # Sampled, not every tick: this runs at poll cadence (~40Hz).
        tip.hit_test_tick = (tip.hit_test_tick + 1) % _HIT_TEST_SAMPLE_EVERY
        if tip.hit_test_tick == 0:
            word = update_hover_instrumented(ports, actions, inputs)
        else:
            word = update_hover_impl(ports, actions, inputs)
        if (
            failed is not None
            and failed is tip.failed_metadata
            and word >= 0
            and word == inputs.hover()
            and tip.last_mouse != previous_mouse
        ):
            actions.show_word(word)


def _hover_targets(mx: float, my: float, *, inside: bool, tip_rect, nest_rect, hit):
    """Which of (subtitle word, base tooltip, nested popup) the cursor is currently over.

    ``hit`` is the subtitle hit-test, called only when no popup claims the point — the occlusion
    rule below is the reason it is a callable rather than a precomputed index.
    """
    over_tip = inside and tip_rect is not None and in_rect(tip_rect, mx, my)
    over_nest = inside and nest_rect is not None and in_rect(nest_rect, mx, my)
    # The popups are drawn ON TOP of the subtitle, so a hit on a popup occludes the word beneath it:
    # keep the lease on the open tooltip instead of switching to the word it happens to cover (e.g. the
    # tooltip for the lower line, drawn up over the upper line of a two-line cue). Without this the base
    # hit-test still sees that covered word and `hover_switch_delay` only *delays* the hijack.
    over_word = hit(mx, my) if (inside and not (over_tip or over_nest)) else -1
    return over_word, over_tip, over_nest


def route_hover(ports: TipPorts, actions: HoverActions, event) -> None:
    """Route one interaction observation to `Owner.INTERACTION` and perform what it decided.

    The decisions are drained and performed immediately, in order, where the call was — the outbox
    pattern, for the same reason playback's deltas use it: a hover decision that arrived a turn
    later would act on a cursor position that has moved.
    """
    for decision in dispatch_hover(ports, event):
        # Counted before performing: a poll that decides *nothing* as the cursor leaves is a
        # different failure from one that decides to hide and the hide never lands, and downstream
        # both look like a tooltip that stayed up.
        if otel_metrics.hover_route_decisions is not None:
            otel_metrics.hover_route_decisions.add(1, {"decision": type(decision).__name__})
        _perform(ports, actions, decision)


#: The machine names its own dwells; this is the one place they meet the session's named deadlines.
_TIMER_OF = {
    hover_machine.Dwell.SWITCH: LifecycleTimerKind.HOVER_SWITCH,
    hover_machine.Dwell.HIDE_TIP: LifecycleTimerKind.TOOLTIP_HIDE,
    hover_machine.Dwell.OPEN_SCAN: LifecycleTimerKind.SCAN_OPEN,
    hover_machine.Dwell.HIDE_NESTED: LifecycleTimerKind.NESTED_HIDE,
}


def _perform(ports: TipPorts, actions: HoverActions, decision: hover_machine.Decision) -> None:
    match decision:
        case hover_machine.Cancel(dwell):
            actions.cancel(_TIMER_OF[dwell])
        case hover_machine.Arm(dwell, delay, intent):
            if not actions.arm(_TIMER_OF[dwell], delay, intent):
                route_hover(ports, actions, events.HoverDwellRefused(intent))
        case hover_machine.ShowWord(index):
            actions.show_word(index)
        case hover_machine.RetireWord():
            actions.retire_word()
        case hover_machine.OpenNested(scan):
            actions.open_nested(scan)
        case hover_machine.CloseNested():
            nested_popup.hide_nested(ports)


def _dwell_elapsed(ports: TipPorts, actions: HoverActions, intent: hover_machine.Intent) -> None:
    tail = ports.tip.nest.tail
    if (
        isinstance(intent, hover_machine.OpenScan)
        and intent.scan.subtitle != ports.tip.nest.subtitle
    ):
        tail = None
    route_hover(ports, actions, events.HoverDwellElapsed(intent, tail))


def _target_outcome(
    *, tokens: bool, boxes: bool, inside: bool, over_word: int, over_popup: bool
) -> str:
    """Why this poll found no word, when it found none.

    `no-geometry` is the one that matters: the cue had words but no measured boxes, so the hit test
    could not have hit anything however carefully the user aimed. Split from `no-tokens` (no cue at
    all) and from `no-word` (a real miss) because only the first is a defect. Popups are checked
    first: an occluded word is a deliberate lease, not a miss.
    """
    if not inside:
        return "outside"
    if over_popup:
        return "popup"
    if over_word >= 0:
        return "word"
    if not tokens:
        return "no-tokens"
    return "no-word" if boxes else "no-geometry"


def observe_hover(ports: TipPorts, inputs: HoverInputs, mx: float, my: float, *, inside: bool):
    """What the cursor is over, as the machine's input. Returns the observation and the raw target
    triple, which the instrumented path labels its span with.

    The scan cell is link-filtered here: a cross-reference LINK is click-to-open, NOT hover-scan, so
    reading past one must not spawn scan popups that clutter the panel.
    """
    over_word, over_tip, over_nest = _hover_targets(
        mx,
        my,
        inside=inside,
        tip_rect=ports.tip.view.rect,
        nest_rect=ports.tip.nest.rect,
        hit=lambda x, y: inputs.hit(x, y) if inputs.tokens else -1,
    )
    can_scan = not over_nest and (over_tip or (over_word >= 0 and over_word == inputs.hover()))
    scan = (
        visible_scan_hit(ports.tip, ports.scale.raster, mx, my, subtitle=inputs)
        if can_scan
        else None
    )
    if (
        scan is not None
        and over_tip
        and link_hit_at(ports.tip, ports.scale.raster, mx, my, nested=False)
    ):
        scan = None
    if otel_metrics.hover_target_outcomes is not None:
        outcome = _target_outcome(
            tokens=bool(inputs.tokens),
            boxes=bool(inputs.boxes),
            inside=inside,
            over_word=over_word,
            over_popup=over_tip or over_nest,
        )
        otel_metrics.hover_target_outcomes.add(1, {"outcome": outcome})
    return (
        hover_machine.HoverObservation(
            hover=inputs.hover(),
            word=over_word,
            over_tip=over_tip,
            over_nest=over_nest,
            scan=scan,
            nest_open=ports.tip.nest.state is not None,
            nest_tail=(
                ports.tip.nest.tail
                if scan is None or scan.subtitle == ports.tip.nest.subtitle
                else None
            ),
        ),
        (over_word, over_tip, over_nest),
    )


def _read_mouse(ports: TipPorts, actions: HoverActions, inputs: HoverInputs):
    mp = inputs.mouse_pos() or {}
    inside = bool(mp.get("hover"))
    actions.publish_engagement(inside)
    mx, my = mp.get("x", -1), mp.get("y", -1)
    ports.tip.last_mouse = (mx, my)
    return mx, my, inside


def update_hover_impl(ports: TipPorts, actions: HoverActions, inputs: HoverInputs) -> int:
    mx, my, inside = _read_mouse(ports, actions, inputs)
    obs, (over_word, _tip, _nest) = observe_hover(ports, inputs, mx, my, inside=inside)
    actions.reveal_annotation(over_word >= 0)
    route_hover(ports, actions, events.HoverObserved(obs))
    return over_word


def update_hover_instrumented(ports: TipPorts, actions: HoverActions, inputs: HoverInputs) -> int:
    """Sampled split between pure target lookup and transition/tooltip work."""
    mx, my, inside = _read_mouse(ports, actions, inputs)
    with otel_metrics.traced("hover_target_lookup") as lookup:
        obs, (over_word, over_tip, over_nest) = observe_hover(ports, inputs, mx, my, inside=inside)
        lookup.set(
            "region",
            "nested"
            if over_nest
            else "base"
            if over_tip
            else "subtitle"
            if over_word >= 0
            else "none",
        )
        lookup.set("token_count", min(len(inputs.tokens), 64))
        lookup.set("box_count", min(len(inputs.boxes), 64))
    with otel_metrics.traced("hover_transition") as transition:
        previous = inputs.hover()
        actions.reveal_annotation(over_word >= 0)
        route_hover(ports, actions, events.HoverObserved(obs))
        transition.set("changed", previous != inputs.hover())
        transition.set("cue_state", inputs.cue_state())
    return over_word


def resolve_hover(ports: TipPorts, lookup: WordLookup, inputs: HoverInputs, index: int) -> None:
    """Set the hovered word's stacked phrase terms + highlight span. Multi-token dictionary terms
    starting at ``index`` (数ある over 数) are looked up as extra terms on the hovered word, so the
    tooltip stacks them above the bare word and the underline spans the longest. Runs before the
    subtitle redraw so the highlight covers the span on the first paint."""
    terms: tuple[str, ...] = ()
    span: tuple[int, int] | None = None
    has_term = getattr(
        lookup.dict_set, "has_term", None
    )  # phrase merge is an optional dict capability
    if has_term is not None:
        got = study_text.phrase_terms(
            lookup.tokenizer, inputs.tokens, index, has_term, lookup.boundaries
        )
        if got is not None:
            term_list, start, end = got
            terms, span = tuple(term_list), (start, end)
    ports.word_store.dispatch(
        events.HoverWordResolved(
            HoverMetadata(
                terms=terms,
                span=span,
                mined=is_mined(inputs.tokens[index], lookup.mined),
                group_mined=group_mined_of(
                    inputs.tokens[index], lookup.mined, lookup.dict_set, extra_terms=terms
                ),
            )
        )
    )


def hover_key(ports: TipPorts, lookup: WordLookup, index: int) -> HoverMetadataKey:
    """The identity a hover-metadata result has to still match to be worth applying.

    One definition. The request built this tuple and the completion rebuilt it field for field, so
    a field added to one and not the other would read as a stale result — a silently dropped
    tooltip, with nothing failing at the seam.
    """
    return HoverMetadataKey(
        lookup.interaction_generation,
        lookup.dependency_gen,
        lookup.mined.generation,
        lookup.cue_identity,
        index,
        ports.tip.view.job_id,
        getattr(lookup.dict_set, "revision", ""),
    )


def _request_hover_metadata(
    ports: TipPorts, lookup: WordLookup, inputs: HoverInputs, index: int
) -> None:
    from saitenka.app.features.tooltip.hover_metadata import HoverMetadataRequest

    key = hover_key(ports, lookup, index)
    if not lookup.submit(
        HoverMetadataRequest(
            key,
            lookup.tokenizer.name,
            tuple(inputs.tokens),
            lookup.dict_set,
            lookup.mined.snapshot(),
            lookup.boundaries,
        )
    ):
        ports.tip.failed_metadata = key
        ports.tip.jobs.finish("tooltip", "failed")


def apply_hover_metadata(
    ports: TipPorts,
    panel: PanelPorts,
    lookup: WordLookup,
    inputs: HoverInputs,
    show: ShowActions,
    result,
) -> None:
    key = result.key
    current = hover_key(ports, lookup, inputs.hover())
    if result.error:
        if current.same_target(key):
            ports.tip.failed_metadata = key
            ports.tip.jobs.finish("tooltip", "failed")
        return
    if current != key:
        if current.same_target(key):
            _request_hover_metadata(ports, lookup, inputs, key.index)
        return
    ports.word_store.dispatch(
        events.HoverWordResolved(
            HoverMetadata(
                terms=result.phrase_terms,
                span=result.phrase_span,
                mined=result.mined,
                group_mined=result.group_mined,
            )
        )
    )
    show.draw_cue()
    if show_tooltip(ports, panel, inputs, show, key.index):
        show.record_lookup()
        show.sync_translation()


def retire_hover(ports: TipPorts, inputs: HoverInputs, show: ShowActions) -> None:
    """Nothing is hovered any more: clear the metadata, redraw the cue, tear the tip down.

    Split from `set_hover` because every caller of the old `set_hover(-1)` meant exactly this and
    nothing else — a sidebar taking the pointer, a picker opening, the mouse leaving the cue. One
    function that both retires and builds makes a caller wanting the teardown inherit the build
    chain, and in the target this teardown is a fact the tooltip feature reduces, not a call.
    """
    if inputs.hover() < 0:
        return
    show.select(-1)
    ports.word_store.dispatch(events.HoverWordForgotten())
    show.draw_cue()
    show.teardown()  # hide OverlayId.TIP/OverlayId.NESTED, reset all state, release pause


def set_hover(
    ports: TipPorts,
    panel: PanelPorts,
    lookup: WordLookup,
    inputs: HoverInputs,
    show: ShowActions,
    index: int,
) -> None:
    """Show the tooltip for one word. `index` is a word, so a negative one is a caller's bug.

    It used to mean "nothing hovered" and forward to `retire_hover`, which is what let a caller
    wanting only the teardown reach the build chain through a sentinel. The machine has emitted
    `ShowWord` and `RetireWord` separately since the hover decision got its own home, so the
    sentinel had no production caller left — and refusing it is what stops the next one appearing.
    """
    if index < 0:
        msg = f"set_hover({index}): nothing-hovered is retire_hover, not a negative index"
        raise ValueError(msg)
    failed = ports.tip.failed_metadata
    if index == inputs.hover() and (
        failed is None or not hover_key(ports, lookup, index).same_target(failed)
    ):
        return
    ports.tip.failed_metadata = None
    show.select(index)
    ports.tip.view.job_id = ports.tip.jobs.begin("tooltip")
    ports.tip.view.job_kind = "tooltip"
    if lookup.deferred:
        # Retire the previous tooltip's logical identity immediately. Its acknowledged pixels may stay
        # until the replacement paints, but stale nested/open results can no longer attach to it.
        nested_popup.hide_nested(ports)
        ports.nav_store.dispatch(events.TipNavCleared())
        ports.tip.view.state = None
        ports.tip.view.rect = None
        ports.word_store.dispatch(events.HoverWordForgotten())
        show.draw_cue()
        _request_hover_metadata(ports, lookup, inputs, index)
        return
    resolve_hover(ports, lookup, inputs, index)  # deterministic demo/test path
    show.draw_cue()
    if not show_tooltip(ports, panel, inputs, show, index):
        return
    show.record_lookup()
    show.sync_translation()  # hovering a word → auto-reveal the translation


def spoken_form(token, hover_reading: str) -> str:
    """What TTS should say for a hovered word: the DICTIONARY-form reading (習う → ならう), not the
    kanji surface (say reads 習 as しゅう → "shuuwa") nor the bare stem reading ならわ. Falls back to
    the token's own reading, then its surface."""
    return hover_reading or token.reading or token.surface


def copy_hovered(toast: Callable[..., object], tokens, hover: int) -> None:
    """Copy the hovered token, if one is hovered. Takes the three facts, like `copy_token` beside it:
    the host was only ever reached for the cue's tokens and the acknowledgement."""
    if 0 <= hover < len(tokens):
        copy_token(toast, tokens[hover])


def token_clip(t) -> str:
    return f"{t.surface}【{t.reading}】" if t.reading else t.surface


def copy_token(toast: Callable[..., object], t) -> None:
    """Copy a token and say so. Takes the toast, not the host: the clipboard write is the whole
    behaviour and the host was only ever reached for the acknowledgement."""
    copy_clipboard(token_clip(t))
    toast(f"copied {t.surface}", "ok", 1.2)


def flash(ports: TipPorts, oid: int) -> None:
    """Pulse a "copied" highlight border on a popup as copy feedback, retired by a named deadline.

    Fails closed: a pulse that cannot be retired is a border stuck on the popup until the next
    redraw happens to clear it, which reads as a rendering bug rather than as missing feedback. So
    the highlight is only drawn once its own expiry is armed.
    """
    armed = ports.schedule_flash_expiry()
    for decision in ports.pulse_store.dispatch(events.CopyPulsed(oid, armed=armed)):
        view = ports.tip.nest if decision.overlay == OverlayId.NESTED else ports.tip.view
        render_view(ports, view)


def copy_click(ports: TipPorts, click: ClickPorts, inputs: HoverInputs) -> None:
    """Right-click — copy the word under the cursor (the inner scanned word if over the nested
    popup, else the hovered/pointed subtitle word), with a brief highlight flash."""
    mp = click.cursor() or {}
    x, y = mp.get("x", -1), mp.get("y", -1)
    if ports.tip.nest.rect is not None and in_rect(ports.tip.nest.rect, x, y):
        if ports.tip.nest.token is not None:
            copy_token(ports.toast, ports.tip.nest.token)
            flash(ports, OverlayId.NESTED)
        return
    if ports.tip.view.rect is not None and in_rect(ports.tip.view.rect, x, y):
        copy_hovered(ports.toast, inputs.tokens, inputs.hover())
        flash(ports, OverlayId.TIP)
        return
    idx = inputs.hit(x, y) if inputs.tokens else -1  # not over a popup → the subtitle word, if any
    if idx >= 0:
        copy_token(ports.toast, inputs.tokens[idx])


# --- header hit-testing (⊕ / 🔊, shared by base tooltip and nested popup) -------------------------


def hit_header_region(
    x: float, y: float, prect, xy, scroll: int, view_h: int, *, scale: float
) -> bool:
    """Is (x, y) on a header button (panel-space ``prect``)? Only while it's inside the scrolled
    viewport (the header scrolls off). Shared by the base tooltip and the nested popup."""
    px, py, pw, ph = prect
    top = py - scroll
    if top < 0 or top + ph > view_h:  # header scrolled out of the viewport (all in reference px)
        return False
    sx, sy = xy
    s = scale  # panel-space rect → display px (origin is already display px)
    return in_rect((sx + px * s, sy + top * s, pw * s, ph * s), x, y)


def hit_header_add(chrome: HeaderChrome, x: float, y: float) -> bool:
    """The ⊕ button of whichever popup `chrome` describes."""
    if chrome.view.state is None or not chrome.anki:  # ⊕ only when Anki is reachable now
        return False
    return hit_header_region(
        x,
        y,
        header_add_rect(chrome.width, speak_button=chrome.tts),
        chrome.view.xy,
        chrome.view.scroll,
        chrome.view.view_h,
        scale=chrome.scale,
    )


@dataclass(frozen=True, slots=True)
class HeaderChrome:
    """What the tooltip header's buttons need to hit-test: the panel and its on-screen geometry,
    plus whether each button is shown at all.

    One value because the hit-tests need the same five things and a mismatched set puts a button
    where it is not drawn — `add_rect` shifts depending on whether 🔊 is present, so `tts` is
    geometry here, not only a capability.

    Carries the *view*, not the tooltip state, which is what lets the base tooltip and the nested
    popup share one pair of hit-tests: they were four functions differing only in which `PopupView`
    they read, and `PopupView` is where `xy`, `scroll`, `view_h` and `state` live for both.
    """

    view: PopupView
    width: int
    scale: float
    tts: bool
    anki: bool


def chrome_for(view: PopupView, *, scale: TipScale, style: PanelStyle) -> HeaderChrome:
    """A popup's header port. One function for both popups: the caller says which view.

    Both buttons come off `PanelStyle` rather than being re-derived here. Whether a popup can offer
    to mine is `anki_ok(anki, capability)`, and computing it in two places is how the header and the
    panel it sits on end up disagreeing about the same word.
    """
    return HeaderChrome(view, style.width, scale.raster, style.speak_button, style.add_button)


def hit_header_speaker(chrome: HeaderChrome, x: float, y: float) -> bool:
    """The 🔊 button of whichever popup `chrome` describes."""
    if chrome.view.state is None or not chrome.tts:  # 🔊 hidden when no JA TTS voice
        return False
    return hit_header_region(
        x,
        y,
        header_speaker_rect(chrome.width),
        chrome.view.xy,
        chrome.view.scroll,
        chrome.view.view_h,
        scale=chrome.scale,
    )


def _mine_link(dict_set, terms, mine_token, lb, tok, *, dictionary_revision=None) -> bool:
    """A stacked entry's ⊕ arrives as a ``LinkBox('mine:<card_index>')`` (it rides the normal link
    hit-test). Mine that exact entry via ``cards_for(tok)[i]`` and report handled, so the caller does
    not treat it as a cross-reference navigation. Not a mine link → False.

    `terms` is the hovered word's extra terms, passed rather than read: the card list has to be the
    one the stacked panel was built from, so the ⊕'s index aligns with the group it sits on.
    """
    idx = mine_index(getattr(lb, "query", None))
    if tok is None or idx is None:
        return False
    revision = getattr(dict_set, "revision", "")
    if dictionary_revision is not None and revision != dictionary_revision:
        mine_token(tok, dictionary_revision=dictionary_revision)
        return True
    cards = dict_set.cards_for(tok, extra_terms=terms) if dict_set else []
    if 0 <= idx < len(cards):
        mine_token(tok, card=cards[idx], dictionary_revision=revision)
    return True


def mine_index(query: object) -> int | None:
    """The card index in a stacked entry's ``mine:<i>`` ⊕ link, or None when it is an ordinary
    cross-reference.

    The ⊕ rides the normal link hit-test, so this runs on EVERY link click — a malformed suffix has
    to read as "not a mine link" rather than raise, or one bad dictionary entry breaks navigation
    for every link in the panel.
    """
    if not isinstance(query, str) or not query.startswith("mine:"):
        return None
    try:
        return int(query[len("mine:") :])
    except ValueError:
        return None


def _click_nested(
    ports: TipPorts, panel: PanelPorts, click: ClickPorts, x: float, y: float
) -> bool:
    """Handle a click landing on the nested popup. Returns True if it did (regardless of what, if
    anything, it hit) so the caller doesn't fall through to the base tooltip underneath."""
    nest = ports.tip.nest
    if nest.rect is None or not in_rect(nest.rect, x, y):
        return False
    chrome = chrome_for(nest, scale=ports.scale, style=panel.style)
    lb = link_hit_at(ports.tip, ports.scale.raster, x, y, nested=True)
    terms = nest.key.phrase_terms if isinstance(nest.key, PanelKey) else ()
    if (
        hit_header_add(chrome, x, y)
        and nest.token is not None
        and not (lb and lb.query.startswith("mine:"))
    ):
        dictionaries = panel.style.dict_set
        revision = getattr(dictionaries, "revision", "")
        displayed_revision = getattr(nest.key, "dictionary_revision", revision)
        cards = (
            dictionaries.cards_for(nest.token, extra_terms=terms)
            if dictionaries and displayed_revision == revision
            else []
        )
        click.mine_token(
            nest.token, card=cards[0] if cards else None, dictionary_revision=displayed_revision
        )
    elif hit_header_speaker(chrome, x, y) and nest.state:
        speak(nest.state.reading)  # 🔊 → read the inner word aloud
    elif lb is not None and not _mine_link(
        panel.style.dict_set,
        terms,
        click.mine_token,
        lb,
        nest.token,
        dictionary_revision=getattr(nest.key, "dictionary_revision", None),
    ):
        nested_popup.open_link(ports, panel, lb, nest.xy, nest.scroll)  # cross-ref → navigate
    return True


def _click_tip(
    ports: TipPorts,
    panel: PanelPorts,
    click: ClickPorts,
    inputs: HoverInputs,
    x: float,
    y: float,
) -> bool:
    """Handle a click landing on the base tooltip. Returns True if it did."""
    if ports.tip.view.rect is None or not in_rect(ports.tip.view.rect, x, y):
        return False
    chrome = chrome_for(
        ports.tip.view, scale=ports.scale, style=panel.style
    )  # one snapshot: both buttons, same geometry
    lb = link_hit_at(ports.tip, ports.scale.raster, x, y, nested=False)
    if hit_header_add(chrome, x, y) and not (lb and lb.query.startswith("mine:")):
        click.mine_current()  # ⊕ → mine the hovered word into Anki
        return True
    if hit_header_speaker(chrome, x, y):
        click.speak_hovered()  # 🔊 → hear the word (TTS)
        return True
    if lb is not None:
        hovered = inputs.hover()
        tok = inputs.tokens[hovered] if 0 <= hovered < len(inputs.tokens) else None
        # stacked entry ⊕ → mine that entry
        terms = hovered_meta(ports.word_store).terms
        if _mine_link(
            panel.style.dict_set,
            terms,
            click.mine_token,
            lb,
            tok,
            dictionary_revision=getattr(ports.tip.view.key, "dictionary_revision", None),
        ):
            log.debug("tip click → mine link %r", lb.query)
        else:
            # A headword kanji (``kanji:<ch>``) and a cross-reference both navigate the base tooltip IN
            # PLACE (Yomitan; Esc/back returns). A click must NEVER spawn a nested popup — that popup is
            # hover-governed, so it dismisses itself unless the cursor chases it into it.
            log.debug("tip click → navigate %r", lb.query)
            navigate_tip(ports, panel, lb.query)
    else:
        # No link under the cursor: a single-ideograph scan cell opens its kanji entry. If this fires on
        # a headword kanji click, the headword's kanji LinkBox was MISSED by the base link hit-test (geometry).
        log.debug("tip click → no link at (%.0f,%.0f); kanji fallback", x, y)
        nested_popup.click_kanji_fallback(ports, panel, x, y)
    return True


def on_click(
    ports: TipPorts, panel: PanelPorts, click: ClickPorts, inputs: HoverInputs, x: float, y: float
) -> None:
    # Left-click drives buttons only — the card preview's ✕/screenshot/▶, and each popup's ⊕/🔊.
    # Clicking an empty area does NOTHING: audio must not fire on a stray body click.
    in_tip = ports.tip.view.rect is not None and in_rect(ports.tip.view.rect, x, y)
    if click.click_preview(x, y):
        captured = "preview"
    elif _click_nested(ports, panel, click, x, y):  # the nested popup sits on top → test it first
        captured = "nested"
    elif _click_tip(ports, panel, click, inputs, x, y):
        captured = "tip"
    else:
        captured = "none"  # fell through — nothing under the click
    # Diagnostic: correlate a click with whether it landed on the tip rect and the pause lease, so the
    # report shows if a click while paused misses _tip_rect (mouse-pos↔OSD mismatch) or tears the tip down.
    log.debug(
        "click at (%.0f,%.0f) in_tip=%s captured=%s tip_rect=%s hover_paused=%s mpv_pause=%s",
        x,
        y,
        in_tip,
        captured,
        ports.tip.view.rect,
        ports.pause_store.current.held,
        click.paused(),
    )


# --- panel building ----------------------------------------------------------------------------


# --- showing / placing / rendering the base tooltip ---------------------------------------------


def show_tooltip(
    ports: TipPorts, panel: PanelPorts, inputs: HoverInputs, show: ShowActions, index: int
) -> bool:
    # "tooltip_show" is the end-to-end hover→drawn span (symmetric with scroll_frame/sub_seek); the
    # perf ring buffer stays for doctor/crashlog. Metrics recorded outside the spans so the kind
    # label (cold vs warm) — only known after impl builds/hits the panel — can split the histogram.
    tip = ports.tip
    start = time.perf_counter()
    with (
        otel_metrics.traced("tooltip_show", layout_backend=panel.style.layout_engine) as span,
        timed("show_tooltip"),
    ):
        shown = show_tooltip_impl(ports, panel, inputs, show, index)
        # Attribute a slow (usually cold) hover: whether it was a panel build vs a cache hit, the word
        # length + panel height (a tall multi-dict entry is the coldest), and bands rastered on the
        # first paint. All low-cardinality — no raw word surface. Sort spans by dur → read the why.
        span.set("anchored", shown)
        span.set(
            "outcome",
            "unanchored"
            if not shown
            else "deferred-worker"
            if tip.view.state is None
            else "painted-precomposed"
            if tip.tip_show_cold
            else "painted-cache",
        )
        if shown:
            st = tip.view.state
            span.set("cold", tip.tip_show_cold)
            span.set("chars", len(inputs.tokens[index].surface))
            if st is not None:
                span.set("full_h", st.full_height)
                span.set("bands", st.last_frame_rasters)
    if shown:
        _record_show_metrics((time.perf_counter() - start) * 1000.0, cold=tip.tip_show_cold)
    return shown


def _record_show_metrics(elapsed_ms: float, *, cold: bool) -> None:
    """Live percentiles + the cold-first-paint overshoot count for one base-tooltip show. The
    overshoot counter fires only on a COLD show past the budget — a warm cache-hit show over budget
    isn't a first-paint miss, so it must not pollute the signal viewport-first rendering is judged by."""
    if otel_metrics.show_tooltip_duration_ms is not None:
        otel_metrics.show_tooltip_duration_ms.record(
            elapsed_ms, {"kind": "cold" if cold else "warm"}
        )
    if (
        cold
        and elapsed_ms > otel_metrics.COLD_FIRST_PAINT_BUDGET_MS
        and otel_metrics.cold_first_paint_overshoot is not None
    ):
        otel_metrics.cold_first_paint_overshoot.add(1)


def _freeze_frame(ipc, prop, *, enabled: bool, already_paused: bool) -> bool:
    """Pause playback for a hover. Returns whether THIS call paused, so the caller records it.

    Host-free and separated because it must run before the panel build: a hover has to pause
    instantly, and the cue cannot be allowed to advance while the tooltip is still rendering. Its
    own span keeps the IPC cost attributable — ~5ms of round-trips against a build it now precedes.
    """
    # One `return False` covered three different answers, and the count of *sends* is what separates
    # "we paused six times" from "we paused twice and something re-applied it" — the two readings the
    # last report could not tell apart. `already-paused` (the claim's own view) and `observed-paused`
    # (mpv's) are also split: they disagreeing is its own bug.
    refusal = (
        "policy-off"
        if not enabled
        else "already-paused"
        if already_paused
        else "observed-paused"
        if prop("pause")
        else ""
    )
    if otel_metrics.hover_pause_claim is not None:
        otel_metrics.hover_pause_claim.add(1, {"outcome": refusal or "sent"})
    if refusal:
        return False
    send_correlated(
        ipc,
        "hover-pause",
        "set_property",
        "pause",
        True,  # noqa: FBT003  # mpv IPC wire value
        owner=Owner.PLAYBACK,
    )
    return True


def release_frame(pause_store) -> bool:
    """Ask the claim whether a resume is owed, and record the answer. `_freeze_frame`'s other half.

    Host-free for the same reason that one is, and counted here rather than at the send: "the resume
    never reached mpv" and "no resume was ever owed" are the same silence downstream, and only this
    call knows which it was.
    """
    owed = bool(pause_store.dispatch(events.HoverPauseReleased()))
    if otel_metrics.hover_pause_release is not None:
        otel_metrics.hover_pause_release.add(1, {"outcome": "resumed" if owed else "nothing-owed"})
    return owed


def show_tooltip_impl(
    ports: TipPorts, panel: PanelPorts, inputs: HoverInputs, show: ShowActions, index: int
) -> bool:
    tip = ports.tip
    view = tip.view
    nested_popup.hide_nested(ports)  # switching the base word drops any stale scan popup
    ports.nav_store.dispatch(events.TipNavCleared())  # a new word abandons the back-history
    tok = inputs.tokens[index]
    b = box_for_token(inputs.boxes, index)
    if b is None:
        log.debug("tooltip anchor disappeared for token index %d", index)
        show.select(-1)
        ports.word_store.dispatch(events.HoverWordForgotten())
        ports.tip.jobs.finish("tooltip", "failed")
        show.teardown()
        return False
    inflected = show.inflected(index)
    cap = ports.scale.cap
    with otel_metrics.traced("pause_ipc"):
        held = ports.pause_store.current.held
        ports.pause_store.dispatch(
            events.HoverPauseClaimed(paused=show.freeze(already_paused=held))
        )
    # Viewport-first: warm + measure only the head that fills the viewport now (placement); the
    # windowed engine composites the rest on scroll with overscan look-ahead.
    # jamdict card_for on the main thread (not worker-safe) — untraced until now; a suspect for the
    # tooltip_show self-time under --mine, where reader._mined is populated so this actually looks up.
    meta = hovered_meta(ports.word_store)
    key = panel_key(
        panel,
        tok,
        inflected,
        mined=meta.mined,
        phrase=meta.terms,
        group_mined=meta.group_mined,
    )
    tip.tip_show_cold = key not in tip.panel_cache  # cold = a panel build, not a cache hit
    ox, oy = inputs.sub_origin
    anchor = (ox + b.x, oy + b.y, b.h)

    # Direct paint (#149): a COLD pathological hover the persistent cache has → place by the cached
    # full_h + decorate + upload the cached pixels NOW, skipping the whole build+measure+raster pipeline
    # so the user sees the tooltip in ~upload-time. The real interactive Panel is built right after (its
    # pixels are identical), off this paint's critical path — the reaction-latency window covers it.
    painted = _paint_from_cache(ports, key, cap, anchor) if tip.tip_show_cold else False

    # Cold miss (nothing in the panel cache AND tier-2 direct-paint missed): do NOT build/raster on the
    # main thread — that synchronous build is what balloons tooltip_show p95+. Enqueue a TOP-priority
    # bounded compose and show NOTHING; the typed completion re-invokes this once the panel is warm,
    # when it becomes an ordinary cache-hit show. If admission is unavailable, build synchronously.
    if tip.tip_show_cold and not painted:
        request = tooltip_engaged.HoverRequest(
            tok,
            inflected,
            meta.mined,
            tuple(key),
            cap,
            tuple(meta.terms),
            job_id=view.job_id,
            panels=panel,
        )
        if ports.request_engaged_tooltip(request):
            return True

    st = panel_for(
        panel,
        tok,
        inflected,
        min_h=cap,
        mined=meta.mined,
        extra_terms=meta.terms,
        group_mined=meta.group_mined,
    )
    # Direct-paint hit built a fresh interactive panel — seed its first viewport from tier-2 (RAM inflate,
    # no disk on the main thread) so scrolling back to 0 later re-blits warm.
    if tip.tip_show_cold and st.windowed.first_view is None:
        show.seed_precomposed(st, key, cap)
    view.state, view.key = st, key
    ports.word_store.dispatch(events.HoverWordRead(st.reading))
    log.debug(
        "tooltip shown: word=%r phrases=%r reading=%r mined=%s painted_from_cache=%s",
        tok.surface,
        list(meta.terms),
        st.reading,
        meta.mined,
        painted,
    )

    if not painted:
        place_tip(
            view,
            st.width,
            st.full_height,
            cap,
            anchor,
            scale=ports.scale.raster,
            osd=ports.osd,
        )
        render_view(ports, ports.tip.view)
    show.bind_keys()  # UP/DOWN/ESC live only while the tip shows
    # One panel: the blit above painted soft (instant) if the native viewport wasn't warm yet — the
    # direct-paint (#149) path is soft too. Ask the raster lane to warm the native bands; its completion
    # upgrades soft→crisp. Keep the source token for scroll warms.
    tip.tip_tok, tip.tip_inflected = tok, inflected
    if painted:
        view.crisp_pending = True  # direct-paint is soft → poll upgrades once bands warm
    ports.request_render_ahead(view, 1)
    return True


def _paint_from_cache(ports: TipPorts, key, cap: int, anchor) -> bool:
    """Paint a cold hover DIRECTLY from the persistent render cache (#149): place by the cached ``full_h``
    and decorate + upload the cached premul-BGRA first viewport, skipping the entire build+measure+raster
    pipeline. Sets ``_tip_xy``/``_tip_view_h``/``_tip_scroll``/``_tip_rect`` so the real Panel built right
    after slots in without a re-blit. ``True`` when it painted (the caller then skips the re-render).

    The array is copied because ``decorate_and_upload`` mutates it in place (scrollbar/flash) and the
    disk-backed buffer is read-only. Same content ⇒ the real panel's geometry matches this placement."""
    loaded = ports.peek_render_cache(key)
    if loaded is None:
        if otel_metrics.render_cache_misses is not None:
            otel_metrics.render_cache_misses.add(
                1
            )  # cold hover, nothing cached → full build follows
        return False
    if otel_metrics.render_cache_hits is not None:
        otel_metrics.render_cache_hits.add(1)  # cold hover served straight from disk (the #149 win)
    tip = ports.tip
    full_h = loaded.full_h
    xy = place_tip(
        tip.view,
        loaded.array.shape[1],
        full_h,
        cap,
        anchor,
        scale=ports.scale.raster,
        osd=ports.osd,
    )
    with otel_metrics.traced(
        "tip_compose",
        cached="1",
        kind=compose_kind(OverlayId.TIP, navigated=ports.nav_store.current.can_go_back),
    ):
        pixels = loaded.array.copy()
    tip.view.rect = decorate_and_upload(ports, pixels, 0, full_h, xy, OverlayId.TIP, cached_key=key)
    return True


def apply_engaged_open(
    ports: TipPorts, panel: PanelPorts, result: tooltip_engaged.OpenReady
) -> None:
    """Place a worker-warmed clicked/keyed nested open, iff still valid: same generation, and the base
    tip is still up and is the SAME one that was showing at click time (``origin``). REPLACES any current
    nested popup (an explicit open/`k`-cycle wins over a hover-scan popup — newest-wins on the slot keeps
    only the latest intent). Re-selects the (now-warm) cached panel via the shared builder and
    ``place_nested``s it at the carried anchor — a cache hit whose bands the worker rastered, no getmask2."""
    if ports.tip.view.state is None:
        return
    if id(ports.tip.view.state) != result.origin:
        return  # the base tooltip switched under us — don't open onto the new word
    built = nested_popup._engaged_open_panel(
        ports, panel, result.source, result.query
    )  # main thread → recompute mined
    if built is None:
        return
    st, key, token, word, _mined = built
    nested_popup.place_nested(ports, st, key, token, word, nested_popup.Anchor(*result.anchor))


def apply_engaged_nav(ports: TipPorts, result: tooltip_engaged.NavigateReady) -> None:
    """Swap in a worker-built navigated panel (clicked cross-ref), iff still valid: same generation, a
    tooltip is still up, and it's the SAME tooltip that was showing at click time (``origin`` = its
    ``id``) — a word switch in the defer window must not be hijacked into the clicked target. The bands
    are worker-warmed, so the swap's blit is a cheap assemble, not a raster."""
    if result.panel is None or ports.tip.view.state is None:
        return
    if id(ports.tip.view.state) != result.origin:
        return  # the tooltip changed under us — don't hijack the new one
    _install_navigated(ports, result.panel)


def _apply_engaged_base(
    ports: TipPorts,
    panel: PanelPorts,
    lookup: WordLookup,
    inputs: HoverInputs,
    show: ShowActions,
    key: tuple,
) -> None:
    """Re-enter the current hover after a composed cold-miss head (generation already checked)."""
    if ports.tip.view.state is not None:
        return  # a warm hover raced ahead — a tooltip is already up
    i = inputs.hover()
    if not (0 <= i < len(inputs.tokens)):
        return  # not hovering a word anymore
    if PanelKey(*key).dictionary_revision != getattr(lookup.dict_set, "revision", ""):
        if lookup.deferred:
            _request_hover_metadata(ports, lookup, inputs, i)
            return
        resolve_hover(ports, lookup, inputs, i)
        show.draw_cue()
    # Capability state is part of PanelKey and may publish while the worker is composing.  Re-entering
    # the regular path on a mismatch queues the current key instead of stranding the accepted hover.
    show_tooltip(ports, panel, inputs, show, i)


def _apply_engaged_nested(
    ports: TipPorts, panel_ports: PanelPorts, lookup: WordLookup, tail: str, inputs: HoverInputs
) -> None:
    """Show the nested scan popup for a composed cold-miss head, iff the cursor still rests on the same
    inner word — re-run the scan hit-test at the current mouse and match its tail. This re-derives a fresh
    anchor (the inner cell may have scrolled) and re-opens through the (now-warm, worker-composed) panel:
    a cache hit whose bands the worker already rastered, so no getmask2 lands on this tick."""
    if ports.tip.nest.state is not None:
        return  # a nested popup already showing
    sb = visible_scan_hit(ports.tip, ports.scale.raster, *ports.tip.last_mouse, subtitle=inputs)
    if sb is None or sb.text != tail:
        return  # cursor left the inner word — never flash a stale nested popup
    ports.tip.nest.subtitle = sb.subtitle
    key, token = ports.tip.nest.key, ports.tip.nest.token
    if isinstance(key, PanelKey) and key.dictionary_revision != getattr(
        lookup.dict_set, "revision", ""
    ):
        nested_popup.show_nested(ports, panel_ports, lookup, sb)
        return
    panel = None if key is None else ports.tip.panel_cache.get(key)
    if panel is None or token is None:
        return
    sx, sy = ports.tip.view.xy
    anchor = nested_popup.Anchor(sx + sb.x, sy + (sb.y - ports.tip.view.scroll), sb.h)
    nested_popup.place_nested(
        ports,
        panel,
        key,
        token,
        token.surface,
        anchor,
        tail,
    )


def apply_engaged_hover(
    ports: TipPorts,
    panel: PanelPorts,
    inputs: HoverInputs,
    show: ShowActions,
    result: tooltip_engaged.HoverReady,
    *,
    lookup: WordLookup,
) -> None:
    popup = ports.tip.nest if result.nested else ports.tip.view
    if popup.job_id != result.job_id:
        return
    if result.nested:
        _apply_engaged_nested(ports, panel, lookup, result.tail, inputs)
    else:
        _apply_engaged_base(ports, panel, lookup, inputs, show, result.key)


def _capture_tip_view(ports: TipPorts) -> tuple:
    """Snapshot the base tooltip's renderable view for the link-navigation back-stack. Includes the
    source token so a restored HOVERED view can still re-request crisp band-warming on scroll.

    Takes the port, not the host: seven of the eight fields live on the tooltip's own state and
    the reading is the slice's. The snapshot is of one feature and says so.
    """
    tip = ports.tip
    return (
        tip.view.state,
        tip.view.key,
        ports.word_store.current.reading,
        tip.view.view_h,
        tip.view.xy,
        tip.view.scroll,
        tip.tip_tok,
        tip.tip_inflected,
    )


def _restore_tip_view(ports: TipPorts, view: tuple) -> None:
    """Put back what `_capture_tip_view` took. Same order, so the pair reads as one round trip
    rather than two lists of names that have to be diffed to be trusted."""
    tip = ports.tip
    reading: str
    (
        tip.view.state,
        tip.view.key,
        reading,
        tip.view.view_h,
        tip.view.xy,
        tip.view.scroll,
        tip.tip_tok,
        tip.tip_inflected,
    ) = view
    ports.word_store.dispatch(events.HoverWordRead(reading))
    tip.view.desired_scroll = tip.view.scroll


def _navigated_panel(style: PanelStyle, query: str) -> Panel | None:
    """The read-only reference Panel for a navigation target: a wildcard/prefix query → search results,
    else the exact term. Built at 1× like every panel; the one-panel blit composites it natively at
    the display scale."""
    # The dictionary and the tokenizer travel together — `SessionController.panel_style` reads both off one host,
    # and a navigated query is looked up whole by one and rendered by the other.
    if style.dict_set is None or style.tokenizer is None:
        return None
    if query.startswith("kanji:"):  # a headword kanji click → the kanji entry, navigated in place
        entry = style.dict_set.kanji_for(
            query[len("kanji:") :], stroke_order=style.kanji_stroke_order
        )
        if entry is None:
            return None
        reading = getattr(entry, "reading", "") or ""
    elif any(c in query for c in "*?＊？"):
        entry = style.dict_set.search(query)
        reading = ""
    else:
        # the WHOLE query as one term — never tokenize a link target
        tok = style.tokenizer.query_token(query)
        if tok is None:
            return None
        entry = entry_for_tok(tok, tok.surface, dict_set=style.dict_set, scorer=style.scorer)
        reading = getattr(entry, "reading", "") or tok.reading
    return rows_panel(style, entry, reading)


def navigate_tip(ports: TipPorts, panel: PanelPorts, query: str) -> None:
    """Replace the base tooltip's content with the entry for ``query`` (a clicked cross-reference),
    pushing the current view onto the back-stack (Esc/back returns). The popup stays put — same anchor,
    same TIP slot — so this reads as an in-place navigation, not a new floating popup.

    Deferred off the main thread (tier-3): building + rastering the navigated panel's first viewport on
    the click tick is a synchronous getmask2 raster (the ``tip_compose[clicked]`` tail). With a worker
    running, enqueue it — the worker builds + warms the bands, the tick swaps from warm bands (a cheap
    assemble, no raster). No worker → the synchronous path (unchanged)."""
    if panel.style.dict_set is None:
        return
    if ports.tip.view.state is not None:
        request = tooltip_engaged.NavigateRequest(
            query,
            id(ports.tip.view.state),
            dictionary_revision=getattr(panel.style.dict_set, "revision", ""),
        )
        if ports.request_engaged_tooltip(request):
            return
    st = _navigated_panel(panel.style, query)
    if st is None:
        return
    st.render_head(ports.scale.cap)  # warm the head so full_height sizes the viewport correctly
    _install_navigated(ports, st)


def _install_navigated(ports: TipPorts, st: Panel) -> None:
    """Swap ``st`` in as the base tooltip's content: hide the stale scan popup, push the current view
    onto the back-stack, and blit. Shared by the synchronous nav and the deferred (worker-built) swap."""
    nested_popup.hide_nested(ports)  # the old content's scan popup is stale
    ports.nav_store.dispatch(events.TipNavPushed(_capture_tip_view(ports)))
    ports.tip.view.state = st
    # A navigated view is keyless (not a subtitle token) — the one panel composites native from its own
    # reference panel, so no synthetic key is needed. _tip_tok=None so scroll won't rebuild from a token.
    ports.tip.view.key = None
    ports.tip.tip_tok = ports.tip.tip_inflected = None
    ports.word_store.dispatch(events.HoverWordRead(st.reading))
    ports.tip.view.scroll = 0
    ports.tip.view.desired_scroll = 0
    ports.tip.view.view_h = min(st.full_height, ports.scale.cap)
    render_view(ports, ports.tip.view)


def tip_back(ports: TipPorts) -> bool:
    """Pop one link-navigation step, restoring the previous base view.

    Returns False when there is no history. `interaction_intents` makes that decision from
    `SessionController.tip_can_go_back` now, so the return is for callers that still ask-and-act in one go.
    """
    restored = ports.nav_store.dispatch(events.TipNavPopped())
    if not restored:
        return False
    captured = restored[0].view
    assert isinstance(captured, tuple)  # opaque to the slice; narrowed once, here, on the way back
    _restore_tip_view(ports, captured)
    render_view(ports, ports.tip.view)
    return True


def scroll_tip(ports: TipPorts, actions: HoverActions, delta: int) -> None:
    # route the wheel to whichever popup the cursor is over (nested sits on top)
    if ports.tip.nest.rect is not None and (
        ports.tip.nest.subtitle or in_rect(ports.tip.nest.rect, *ports.tip.last_mouse)
    ):
        scroll_view(ports, ports.tip.nest, delta)
        return
    if scroll_view(ports, ports.tip.view, delta):
        # Scrolling counts as interacting. Through the machine, not as a field write: the
        # hysteresis has one writer, and a second one leaves the next tick deciding against a state
        # it does not hold.
        route_hover(ports, actions, events.HoverScrolled(nested=False))


# --- nested scanning: hover a word INSIDE the tooltip → its own popup ---------------------------
