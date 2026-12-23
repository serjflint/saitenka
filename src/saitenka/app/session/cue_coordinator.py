"""Named cross-owner transactions for one cue and one episode slot."""

from __future__ import annotations

import hashlib
import logging
from copy import deepcopy
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING

from saitenka_tokenize.languages import SECOND_LANG

from saitenka import otel_metrics
from saitenka.app import (
    colored_subs,
    native_subtitles,
    subnav_settle,
    subtitle_modes,
    subtitle_raster,
)
from saitenka.app.cue_transition_diagnostics import transition_probe
from saitenka.app.features.annotation.annotation_controller import AnnotationInputs
from saitenka.app.overlay_ids import OverlayId
from saitenka.app.runtime import CueCommandState
from saitenka.app.session_stats import SessionCue
from saitenka.app.subtitle_geometry_diagnostics import cue_digest
from saitenka.app.subtitle_render import DrawRequest, SubtitleTarget
from saitenka.app.token_cache import cue_key
from saitenka.app.track_preparation import TrackPreparation
from saitenka.runtime import events, playback

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from saitenka.app.features.analysis.analysis_controller import AnalysisCommandEndpoint
    from saitenka.app.features.annotation.annotation_controller import (
        AnnotationTransition,
        CueAnnotationController,
    )
    from saitenka.app.features.help.help_controller import ScreenState
    from saitenka.app.features.history.history_owner import HistoryOwner
    from saitenka.app.features.picker.picker_controller import PickerController
    from saitenka.app.features.preview.preview_endpoint import PreviewCommandEndpoint
    from saitenka.app.features.profiles.profile_session import ProfileSession
    from saitenka.app.features.subtitle import SubtitleAcquisitionController
    from saitenka.app.features.subtitle.colored_track_controller import ColoredTrackController
    from saitenka.app.features.tooltip.tooltip_controller import TooltipController
    from saitenka.app.features.translation import TranslationController
    from saitenka.app.lifecycle_surfaces import LifecycleSurfaces
    from saitenka.app.session.playback_observation import PlaybackObservationController
    from saitenka.app.subtitle_adapter import (
        SubtitleNavigationCoordinator,
        SubtitleTrackCoordinator,
    )
    from saitenka.app.subtitle_ownership import SelectedSid
    from saitenka.app.subtitle_pipeline import SubtitleModeCoordinator
    from saitenka.app.subtitle_presentation import SubtitlePresentation
    from saitenka.mpvio.ipc import MpvIPC
    from saitenka.mpvio.osd import Overlay
    from saitenka.runtime.subtitle_slice import SubtitleTrackStore

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class CueOwners:
    """The bounded owners participating in cue and episode transactions."""

    ipc: MpvIPC
    overlay: Overlay
    surfaces: LifecycleSurfaces
    screen: ScreenState
    playback: PlaybackObservationController
    presentation: SubtitlePresentation
    annotation: CueAnnotationController
    tooltip: TooltipController
    preview: PreviewCommandEndpoint
    history: HistoryOwner
    tracks: SubtitleTrackStore
    track_commands: SubtitleTrackCoordinator
    navigation: SubtitleNavigationCoordinator
    profile: ProfileSession
    analysis: AnalysisCommandEndpoint
    picker: PickerController
    acquisition: SubtitleAcquisitionController
    translation: TranslationController
    colored_track: ColoredTrackController
    cancel_mining: Callable[[], None]
    recheck_hover: Callable[[], None]


class CueCoordinator:
    """Own cue application and the ordering that spans cue and episode owners."""

    def __init__(self, owners: CueOwners) -> None:
        self._o = owners
        self._pending: playback.ObservedCue | None = None
        self._identity_ever_installed = False
        self._settled_hooks: list[Callable[[], None]] = []
        self._settling = False
        self._cue_start_ms: int | None = None
        self._hover_restore: int | None = None
        self._track_preparation = TrackPreparation(
            owners.ipc,
            self._track_properties,
            self._adopt_track,
            self._track_failed,
        )

    def _track_failed(self, properties: dict) -> None:
        sid = properties.get("sid")
        track = next(
            (
                t
                for t in properties.get("track-list") or []
                if isinstance(t, dict) and t.get("id") == sid
            ),
            None,
        )
        if track is not None:
            subtitle_modes.on_primary_changed(self._o.track_commands.ports(), sid, prepared=track)

    def _adopt_track(self, prepared) -> None:
        # Installing the index retires an active hover without another pointer observation.
        hovered = (
            self._o.tooltip.observation().selected >= 0 or self._hover_restore == self.revision
        )
        self._hover_restore = None
        self._o.colored_track.source_prepared(prepared)
        self._o.navigation.load_index(prepared.path, prepared=prepared)
        state = self._o.tracks.current
        if prepared.sid not in {state.jp_sid, state.en_sid}:
            subtitle_modes.on_primary_changed(
                self._o.track_commands.ports(), prepared.sid, prepared=prepared.track
            )
        if hovered:
            self._hover_restore = self.revision
            self.restore_hover()

    def restore_hover(self) -> None:
        if self._hover_restore is None:
            return
        if self._hover_restore != self.revision:
            self._hover_restore = None
            return
        if not self._o.presentation.cue.current.boxes:
            return
        self._hover_restore = None
        self._o.recheck_hover()

    def cancel_hover_restore(self) -> None:
        self._hover_restore = None

    def _track_properties(self) -> dict:
        from saitenka.app.subtitle_fonts import FONT_OPTIONS

        state = self._o.playback.state
        names = ("path", "sid", "track-list", *(f"options/{name}" for name in FONT_OPTIONS))
        return deepcopy(
            {
                "_epoch": state.connection.epoch,
                "_geometry": self._o.presentation.native is not None,
                **{name: state.value(name) for name in names if state.observes(name)},
            }
        )

    def on_settled(self, hook: Callable[[], None]) -> None:
        """Run `hook` after a cue observation has been reconciled — the cue-driven boundary for
        anything that follows the active line (the sidebar), instead of a check on every turn."""
        self._settled_hooks.append(hook)

    @property
    def revision(self) -> int:
        return self._o.playback.state.cue.cue.value

    def command_state(self, *, retired: bool) -> CueCommandState:
        if not retired:
            return CueCommandState.ACTIVE
        if self._identity_ever_installed:
            return CueCommandState.RETIRED_AFTER_ACTIVE
        return CueCommandState.NEVER_INSTALLED

    def mark_identity_installed(self) -> None:
        self._identity_ever_installed = True

    def observe(self, cue: playback.ObservedCue) -> None:
        self._pending = cue

    def retire_observation(self) -> None:
        self._pending = None

    def settle(self) -> None:
        o = self._o
        cue, self._pending = self._pending, None
        if cue is None:
            self._refine_cue_identity()
            otel_metrics.record_cue_settle("no-observation")
            return
        if self._restore_navigation_transient(cue.text):
            otel_metrics.record_cue_settle("navigation-transient")
            return
        before = o.playback.cue.text
        self._settling = True
        try:
            _track_color_wait(cue.text)
            with otel_metrics.traced(
                "cue_reconcile", cue_revision=str(self.revision), cue=cue_digest(cue.text)
            ) as span:
                o.navigation.reconcile(
                    cue.text, confirmed=not o.playback.state.cue_text_unconfirmed
                )
                settled = "adopted" if o.playback.cue.text != before else "reinstalled"
                otel_metrics.record_cue_settle(settled, span)
        finally:
            self._settling = False
        self._refine_cue_identity()
        self._run_settled_hooks()

    def _refine_cue_identity(self) -> None:
        o = self._o
        if (
            self._cue_start_ms is None
            and o.playback.cue.text.strip()
            and not o.track_commands.navigation.current.sub_settle.open
        ):
            self._update_cue_identity(o.playback.cue.text, provisional=False)

    def _run_settled_hooks(self) -> None:
        for hook in self._settled_hooks:
            hook()

    def set_subtitle(
        self,
        text: str,
        *,
        revise_session_cue: bool = False,
        provisional_navigation: bool = False,
    ) -> None:
        o = self._o
        if provisional_navigation:
            o.track_commands.navigation.current.nav_provisional_cue_counted = False
        log.debug(
            "sub-text change: %d chars, paused=%s", len(text.strip()), o.playback.value("pause")
        )
        _track_color_wait(text)
        history_start = self._update_cue_identity(text, provisional=provisional_navigation)
        if text.strip():
            self._record_session_cue(
                text,
                history_start,
                revise=revise_session_cue,
                provisional_navigation=provisional_navigation,
            )
        with otel_metrics.instrumented(
            otel_metrics.cue_redraw_duration_ms, "cue_redraw", cue=cue_digest(text)
        ):
            self._set_subtitle_inner(text)
        if not self._settling:
            # A cue installed by the session itself — navigation's pre-armed target, a track
            # switch — moves the active line as much as an observed one does. Inside a settle the
            # reconcile's own hook run follows.
            self._run_settled_hooks()

    def _set_subtitle_inner(self, text: str) -> None:
        o = self._o
        # Identity, not an unconditional bump: mpv publishes `sub-text` for the blank gap between
        # cues and re-publishes an unchanged line, and each one used to move the fence that every
        # speculation and in-flight render is checked against.
        o.presentation.pipeline.invalidate(
            (
                text,
                o.playback.value("sub-start"),
                o.playback.value("sub-end"),
                o.playback.value("sid"),
            )
        )
        o.presentation.pipeline.cue_changed(o.presentation.target(), nonempty=bool(text.strip()))
        with transition_probe() as mark:
            with otel_metrics.traced("teardown_tip"):
                mark("teardown_span_enter")
                o.tooltip.teardown()
                mark("teardown_body")
            mark("teardown_span_exit")
            o.tooltip.retire_selection()
            mark("selection_retire")
            o.playback.dispatch(events.CueTextReplaced(text))
            mark("text_replace")
            self.clear_identity()
            mark("identity_clear")
            o.track_commands.navigation.current.nav_idx = -1
            mark("navigation_reset")
            with otel_metrics.traced("hide_preview"):
                mark("preview_span_enter")
                o.preview.retire_cue()
                mark("preview_body")
            mark("preview_span_exit")
        if not text.strip():
            o.presentation.cue.reset()
            if o.presentation.native is not None:
                o.presentation.native.mark_empty()
            o.presentation.pipeline.clear(o.surfaces, o.ipc)
            o.presentation.pipeline.flush_focus(o.presentation.target())
            hide = getattr(o.overlay, "hide_interactive", o.overlay.hide)
            hide(OverlayId.TIP)
            return
        o.presentation.cue.reset()
        transition = o.annotation.replace(text, self.annotation_inputs())
        self.apply_annotation_transition(transition, draw=True)
        o.presentation.pipeline.flush_focus(o.presentation.target())

    def _update_cue_identity(self, text: str, *, provisional: bool) -> int | None:
        o = self._o
        tracker = o.presentation.color_telemetry
        if not text.strip():
            self._cue_start_ms = None
            tracker.retire("blank")
            return None
        navigation = o.track_commands.navigation.current
        hint = navigation.geometry_cue_hint
        start = hint.start if hint is not None else o.playback.value("sub-start")
        ambiguous = False
        if hint is None and navigation.sub_index is not None:
            index = navigation.sub_index
            delay = float(o.playback.value("sub-delay") or 0)
            position = o.playback.value("time-pos")
            candidates = [
                index.cues[active.position].start
                for timestamp in (start, position)
                if timestamp is not None
                and (active := index.active_at(float(timestamp) - delay)).located
                and index.frame_text(active.position) == text
            ]
            # History prefers a matching sub-start when time-pos still points at a repeated line.
            start = candidates[0] if candidates else None
            ambiguous = len(set(candidates)) > 1
        state = o.playback.state
        history_start = None if start is None else round(float(start) * 1000)
        self._cue_start_ms = None if ambiguous else history_start
        tracker.bind(
            (
                state.connection.epoch,
                state.media.source,
                state.track.track,
                state.track.role,
                self._cue_start_ms,
                hashlib.blake2s(text.encode(), digest_size=16).hexdigest(),
            ),
            reconcile=(not provisional and navigation.sub_settle.open),
        )
        return history_start

    def _record_session_cue(
        self, text: str, history_start: int | None, *, revise: bool, provisional_navigation: bool
    ) -> None:
        o = self._o
        recorder = o.history.recorder
        if recorder is None:
            return
        navigation = o.track_commands.navigation.current
        identity = SessionCue(
            o.tracks.current.language,
            text,
            (o.playback.value("sub-start"), o.playback.value("sub-end")),
            indexed=navigation.sub_index is not None,
            start_ms=history_start,
        )
        if revise:
            recorder.revise_cue(identity)
            return
        counted = recorder.record_cue(identity)
        if provisional_navigation:
            navigation.nav_provisional_cue_counted = counted

    def annotation_inputs(self) -> AnnotationInputs:
        o = self._o
        dictionaries = o.profile.profile.dict_set
        navigation = o.track_commands.navigation.current
        return AnnotationInputs(
            source_epoch=o.playback.state.media.source.value,
            track_identity=o.playback.value("sid"),
            subtitle_role=o.tracks.current.language,
            observed_start=o.playback.value("sub-start"),
            observed_end=o.playback.value("sub-end"),
            source_order=navigation.nav_idx if navigation.nav_idx >= 0 else None,
            tokenizer=o.profile.profile.tokenizer,
            terms_exist=getattr(dictionaries, "terms_exist", None),
            scorer=o.profile.scorer,
            selected_dictionaries=len(getattr(dictionaries, "dicts", ())),
            dependencies_ready=dictionaries is not None,
            annotate=o.tracks.current.language != SECOND_LANG,
            sub_index=navigation.sub_index,
            study_rules=o.profile.profile.profile.study_rules,
        )

    def apply_annotation_transition(self, transition: AnnotationTransition, *, draw: bool) -> None:
        o = self._o
        if transition.identity is not None:
            o.playback.dispatch(
                events.CueIdentityInstalled(
                    transition.identity.observed_start,
                    transition.identity.observed_end,
                )
            )
            self.mark_identity_installed()
        if transition.cue is not None:
            o.presentation.cue.install_tokenized(transition.cue)
        if transition.schedule_geometry and o.presentation.native is not None:
            o.presentation.cue.replace_geometry(boxes=[])
            o.presentation.native.schedule(self.geometry_observation(), redraw=False)
        if o.presentation.layout is not None:
            o.presentation.refresh.arm()
        if draw:
            o.presentation.draw()

    def geometry_observation(self) -> native_subtitles.GeometryObservation:
        o = self._o
        navigation = o.track_commands.navigation.current
        return native_subtitles.GeometryObservation(
            prop=o.playback.value,
            osd=o.screen.osd,
            text=o.playback.cue.text,
            tokens=o.presentation.cue.current.tokens,
            lines=o.presentation.cue.current.lines,
            index=navigation.sub_index,
            normalise=cue_key,
            nav_index=navigation.nav_idx,
            cue_hint=navigation.geometry_cue_hint,
            cue_revision=self.revision,
            is_skippable=o.profile.profile.tokenizer.is_skippable,
        )

    def build_target(
        self,
        pipeline: SubtitleModeCoordinator,
        geometry: native_subtitles.NativeSubtitleGeometry | None,
    ) -> SubtitleTarget:
        o = self._o
        return SubtitleTarget(
            ipc=o.ipc,
            get=o.playback.query,
            prop=o.playback.value,
            surfaces=o.surfaces,
            refresh=(
                o.presentation.refresh.arm
                if o.presentation.layout is not None
                else _noop
                if geometry is None
                else partial(self._refresh_geometry, geometry)
            ),
            draw_request=self.draw_request,
            source=None if geometry is None else geometry.source_path,
            native_unsupported=(
                not o.presentation.using_layout
                and geometry is not None
                and geometry.source_unsupported
            ),
            legacy_forced=pipeline.legacy_forced,
        )

    def _refresh_geometry(self, geometry: native_subtitles.NativeSubtitleGeometry) -> None:
        geometry.refresh(self.geometry_observation())

    def draw_request(self) -> DrawRequest:
        o = self._o
        view = o.annotation.view
        tooltip = o.tooltip.observation()
        return DrawRequest(
            preserve_raw=o.presentation.cue.current.study_lines is not None,
            text=o.playback.cue.text,
            lines=o.presentation.cue.current.lines,
            osd=o.screen.osd,
            sub_size=o.presentation.visual.size(o.screen.osd[1]),
            bg_opacity=o.presentation.visual.background_opacity,
            bottom_margin=o.presentation.visual.bottom_margin(o.screen.osd[1]),
            secondary_role=o.tracks.current.language == SECOND_LANG,
            upgrade_pending=view.pending_text is not None,
            annotation_degraded=view.degraded,
            annotation_visible=subtitle_raster.annotation_visible(
                mode=view.mode,
                hover_annotation=view.hover_revealed,
            ),
            hover=tooltip.selected,
            hover_span=tooltip.metadata.span,
            styles=o.presentation.cue.current.styles,
            boxes=o.presentation.cue.current.boxes,
            paint_allowed=o.presentation.paint_allowed,
            paint_boxes=o.presentation.paint_boxes,
            coloring=o.presentation.coloring,
            track_colored=colored_subs.track_paints(o.playback.value),
            record_whole_cue=o.presentation.pipeline.record_whole_cue,
            whole_cue_identity=(
                hashlib.blake2s(o.playback.cue.text.encode(), digest_size=16).hexdigest(),
                self._cue_start_ms,
                o.presentation.pipeline.generation,
            ),
            whole_cue=(
                o.presentation.pipeline.current.whole_cue
                if o.presentation.pipeline.current is not None
                else None
            ),
            osd_shaper=str(o.playback.value("options/osd-shaper")),
            whole_cue_origin=(
                o.presentation.native.paint_origin if o.presentation.native is not None else (0, 0)
            ),
            owed_color=None
            if o.presentation.native is None
            else o.presentation.native.eligible_tokens,
            paused=bool(o.playback.value("pause")),
            color_telemetry=o.presentation.color_telemetry,
            paint_reason=o.presentation.paint_reason,
            color_token_indices=(
                o.presentation.native.eligible_token_indices
                if o.presentation.native is not None
                else None
            ),
            color_occurrence=(
                o.presentation.color_telemetry.current.occurrence
                if o.presentation.color_telemetry.current is not None
                else None
            ),
        )

    def configure_subtitle_mode(
        self,
        startup: subtitle_modes.SubtitleStartup,
        *,
        slang: str = "ja,jpn,jp",
        second_slang: str = "en",
    ) -> None:
        o = self._o
        subtitle_modes.configure(
            startup,
            slang=slang,
            second_slang=second_slang,
            declare=o.track_commands.declare,
            activate=self._activate_mode,
            secondary_sid=o.playback.query("secondary-sid"),
            ipc=o.ipc,
            invalidate=o.analysis.invalidate,
        )

    def _activate_mode(self, sid: SelectedSid) -> None:
        presentation = self._o.presentation
        presentation.pipeline.activate(presentation.target(), sid, draw=presentation.draw)

    def rebuild_sub_index(self) -> None:
        if self._o.playback.observing:
            self._track_preparation.request()

    def clear_identity(self) -> None:
        self._o.annotation.retire_cue()
        self._request_playback_retirement()

    def retire(self, reason: str) -> None:
        self.retire_observation()
        self.cancel_hover_restore()
        if reason in {
            "connection-lost",
            playback.RetireReason.SOURCE.value,
            playback.RetireReason.CONNECTION.value,
            playback.RetireReason.TRACK.value,
        }:
            self._track_preparation.cancel()
            self._o.track_commands.navigation.current.sub_index = None
            self._o.preview.hide()
            if reason in {
                "connection-lost",
                playback.RetireReason.CONNECTION.value,
                playback.RetireReason.SOURCE.value,
            }:
                self._o.cancel_mining()
        o = self._o
        transient = reason == playback.RetireReason.CUE_TEXT.value and self._mid_seek_transient()
        if o.presentation.layout is not None:
            o.presentation.layout.invalidate(shared=not transient)
        if not o.annotation.retire_cue():
            self._request_playback_retirement()
            return
        log.debug("cue interaction retired: %s", reason)
        self._request_playback_retirement()
        if transient:
            # Our own sub-seek pre-armed the target cue's surfaces; mpv reports an empty (or the
            # pre-nav) `sub-text` while the seek is in flight. The identity is retired like any
            # other — the reconcile that adopts the landed cue keys off it — but the surfaces
            # stay: resetting them on the blip cost the first frame after every seek its color.
            log.debug("cue surfaces kept across a mid-seek transient")
            return
        o.tooltip.teardown()
        o.tooltip.retire_selection()
        o.presentation.cue.reset()
        if not o.playback.cue.text.strip():
            # The line is gone, and this is the only place its pixels come down: the reconcile
            # treats a blank as already retired, and the geometry refresh — which used to pay this
            # by accident, on an observation it could not key — now waits for one it can.
            if o.presentation.native is not None:
                o.presentation.native.mark_empty()
            o.presentation.pipeline.clear(o.surfaces, o.ipc)

    def _restore_navigation_transient(self, text: str) -> bool:
        navigation = self._o.navigation.navigation.current
        index = navigation.sub_index
        if index is None or navigation.nav_idx < 0:
            return False
        target = index.frame_text(navigation.nav_idx)
        if text == target or not self._mid_seek_transient(text):
            return False
        self._o.playback.dispatch(events.CueTextReplaced(target))
        return True

    def _mid_seek_transient(self, text: str | None = None) -> bool:
        current = self._o.navigation.navigation.current
        return subnav_settle.swallows(
            current.sub_settle,
            text=self._o.playback.cue.text if text is None else text,
            nav_prev_text=current.nav_prev_text,
            superseded_texts=current.nav_superseded_texts,
            identity_reinstall=False,
        )

    def replace_source(self, path: object = None, *, reason: str) -> None:
        o = self._o
        o.preview.hide()
        self._cue_start_ms = None
        o.presentation.invalidate_timed("source-replaced")
        o.presentation.color_telemetry.retire("source-changed")
        o.navigation.retire_settle()
        o.playback.dispatch(
            events.SourceReplaced(path, preserve_cue_text=reason == "subtitle-index")
        )
        self.retire(reason)

    def replace_episode(self, path: Path, raw_path: object, reslot: Callable[[Path], None]) -> None:
        playback_observation = self._o.playback
        before = playback_observation.state
        if before.value("path") != raw_path:
            playback_observation.observe("path", raw_path)
        self.replace_source(path, reason="file-loaded")
        reslot(path)
        after = playback_observation.state
        # A replay can publish the new file's text before file-loaded.
        if (
            before.value("path") == raw_path
            and before.observes("sub-text")
            and not before.cue.awaiting_text
            and not before.cue_text_unconfirmed
            and after.cue.awaiting_text
            and after.track == before.track
        ):
            playback_observation.observe("sub-text", before.value("sub-text"))

    def rebind_episode(self) -> None:
        self.retire_observation()
        o = self._o
        o.cancel_mining()
        o.preview.hide()
        o.presentation.color_telemetry.retire("episode-changed")
        o.picker.close()
        o.acquisition.retire_episode()
        o.colored_track.retire_episode()
        o.annotation.retire_episode_warm()
        o.translation.retire_episode()
        o.playback.retire_episode()
        if not o.playback.routed:
            o.tracks.dispatch(events.EpisodeRetired())
            o.tooltip.retire_episode()
        o.track_commands.navigation.replace()
        o.presentation.cue.reset()
        o.annotation.retire_cue()

    def _request_playback_retirement(self) -> None:
        self._o.playback.dispatch(events.CueIdentityRetireRequested(playback.RetireReason.CUE_TEXT))


def _track_color_wait(text: str) -> None:
    """Open (or keep) the color wait for *text*, or end it when the line owes no color.

    A blank cue is the gap between lines, not a line waiting to be colored — starting a clock there
    would leave one running until the next cue displaced it, and every such gap would then report
    the following cue's wait as longer than it was.
    """
    if text.strip():
        otel_metrics.record_cue_arrival(cue_digest(text))
    else:
        otel_metrics.forget_color_wait()


def _noop() -> None:
    pass
