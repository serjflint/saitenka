"""Cross-feature consequences of replacing the active reading profile."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from saitenka_tokenize.languages import SECOND_LANG

from saitenka.app import subtitle_modes
from saitenka.app.mpv_egress import send_correlated
from saitenka.app.subtitle_selection import discover, initial
from saitenka.runtime import EffectFinished, EffectOutcome, Owner

if TYPE_CHECKING:
    from collections.abc import Callable

    from saitenka.app.features.analysis.analysis_controller import AnalysisCommandEndpoint
    from saitenka.app.features.annotation.annotation_controller import (
        AnnotationInputs,
        AnnotationTransition,
        CueAnnotationController,
    )
    from saitenka.app.features.profiles.profile_controller import ProfileController
    from saitenka.app.features.subtitle.colored_track_controller import ColoredTrackController
    from saitenka.app.features.subtitle.navigation_state import NavigationStore
    from saitenka.app.features.tooltip.preparation import TooltipPreparationController
    from saitenka.app.features.tooltip.tooltip_controller import TooltipController
    from saitenka.app.subtitle_presentation import SubtitlePresentation
    from saitenka.app.subtitle_selection import SubtitleStartup
    from saitenka.mpvio.ipc import MpvIPC
    from saitenka.runtime.playback import PlaybackState, TrackFacts
    from saitenka.runtime.subtitle_slice import SubtitleTrackStore


@dataclass(slots=True)
class ProfileIntegration:
    """Apply one profile generation to the owners whose derived facts depend on it."""

    ipc: MpvIPC
    profile: ProfileController
    annotation: CueAnnotationController
    analysis: AnalysisCommandEndpoint
    preparation: TooltipPreparationController
    tooltip: TooltipController
    presentation: SubtitlePresentation
    tracks: SubtitleTrackStore
    navigation: NavigationStore
    cue_text: Callable[[], str]
    playback_state: Callable[[], PlaybackState]
    annotation_inputs: Callable[[], AnnotationInputs]
    apply_annotation: Callable[[AnnotationTransition], None]
    teardown_tooltip: Callable[[], None]
    retire_cue: Callable[[str], None]
    configure_subtitle_mode: Callable[[SubtitleStartup, str, str], None]
    rebuild_index: Callable[[], None]
    track_ports: Callable[[], subtitle_modes.TrackPorts]
    colored_track: ColoredTrackController
    retire_preview: Callable[[], None]
    _requested_primary: tuple[int | str, PlaybackState, int | None] | None = field(
        default=None, init=False
    )

    def enable_async_annotation(self) -> None:
        self.annotation.enable_async()

    def dependencies_changed(self) -> None:
        self.presentation.invalidate_timed("annotation-dependencies")
        self.analysis.invalidate(vocabulary_changed=True)
        self.invalidate_dictionary()
        transition = self.annotation.dependencies_changed(
            self.cue_text(),
            self.annotation_inputs(),
        )
        self.presentation.invalidate_geometry()
        # After the annotation owner: the copy is keyed on the generation it just moved to.
        self.colored_track.dependencies_changed()
        if transition is None:
            return
        self.teardown_tooltip()
        self.tooltip.retire_selection()
        self.presentation.cue.reset()
        self.apply_annotation(transition)

    def warm_episode(self) -> None:
        self.colored_track.request()
        index = self.navigation.current.sub_index
        if index is None or not self.preparation.config.enabled or self.profile.dict_set is None:
            return
        self.annotation.start_episode_warm(index, self.annotation_inputs())

    def invalidate_tokenizer(self) -> None:
        self.retire_preview()
        self.presentation.invalidate_geometry()
        self.annotation.invalidate_tokenizer()
        self.colored_track.dependencies_changed()

    def invalidate_dictionary(self) -> None:
        self.preparation.invalidate_dependencies(self.tooltip)

    def reset_episode_warm(self) -> None:
        self.annotation.retire_episode_warm()

    def _sub_tracks(self) -> list[dict]:
        return subtitle_modes.sub_tracks(
            self.ipc, observed=self.playback_state().value("track-list")
        )

    def has_subtitle_track(self, slang: str) -> bool:
        return subtitle_modes.has_track_for_slang(self._sub_tracks(), slang)

    def select_subtitle_track(
        self,
        new_slang: str,
        second_slang: str,
        finished: Callable[[EffectOutcome], None] | None = None,
    ) -> bool:
        current = self.tracks.current
        tracks = self._sub_tracks()
        discovered = discover(tracks, new_slang, second_slang)
        same_target = discovered.jp_sid is not None and discovered.jp_sid == current.jp_sid
        preferred_role = current.language if same_target else None
        startup = initial(
            tracks,
            new_slang,
            second_slang,
            preferred_role=preferred_role,
        )
        sid = subtitle_modes.selected_sid(startup)
        if finished is None:
            if sid is not None:
                send_correlated(
                    self.ipc, "select-primary", "set_property", "sid", sid, owner=Owner.SUBTITLE
                )
            self._apply_subtitle_selection(startup, new_slang, second_slang)
            return sid != current.primary_sid
        if sid is None:
            self._apply_subtitle_selection(startup, new_slang, second_slang)
            return False

        def accepted() -> None:
            self._apply_subtitle_selection(startup, new_slang, second_slang)
            if sid == current.primary_sid or str(sid) == str(self.playback_state().track.sid):
                self.retokenize_current_cue()

        self._request_primary_selection(sid, accepted, finished)
        return True

    def _request_primary_selection(
        self,
        sid: int | str,
        accepted: Callable[[], None],
        finished: Callable[[EffectOutcome], None],
    ) -> None:
        generation = self.profile.generation
        before = self.playback_state()
        pending = (sid, before, self.tracks.current.primary_sid)
        self._requested_primary = pending
        settled = False

        def settle(outcome: EffectOutcome) -> None:
            nonlocal settled
            if settled:
                return
            settled = True
            if self._requested_primary is pending:
                self._requested_primary = None
            if self.profile.generation != generation:
                return
            after = self.playback_state()
            if not _same_source(before, after):
                finished(EffectOutcome.SUPERSEDED)
                return
            if outcome is EffectOutcome.SUCCEEDED:
                accepted()
            finished(outcome)

        def on_finished(outcome: EffectFinished) -> None:
            observed = self.playback_state().track
            if (
                outcome.outcome is not EffectOutcome.SUCCEEDED
                or observed.track == before.track.track
                or str(observed.sid) == str(sid)
            ):
                settle(outcome.outcome)
                return

            self._verify_primary_selection(sid, observed, settle)

        if not self.ipc.submit_runtime_mpv(
            owner=Owner.SUBTITLE,
            identity="select-profile-primary",
            command=("set_property", "sid", sid),
            timeout_s=10.0,
            on_finished=on_finished,
        ):
            settle(EffectOutcome.REJECTED)

    def _verify_primary_selection(
        self, sid: int | str, observed: TrackFacts, settle: Callable[[EffectOutcome], None]
    ) -> None:
        def on_verified(reply: EffectFinished) -> None:
            latest = self.playback_state().track
            if reply.outcome is not EffectOutcome.SUCCEEDED:
                settle(reply.outcome)
            elif str(reply.result) == str(sid) and (
                latest.track == observed.track or str(latest.sid) == str(sid)
            ):
                settle(EffectOutcome.SUCCEEDED)
            else:
                settle(EffectOutcome.REJECTED)

        if not self.ipc.submit_runtime_mpv(
            owner=Owner.SUBTITLE,
            identity="verify-profile-primary",
            command=("get_property", "sid"),
            timeout_s=10.0,
            on_finished=on_verified,
        ):
            settle(EffectOutcome.REJECTED)

    def _apply_subtitle_selection(
        self, startup: SubtitleStartup, new_slang: str, second_slang: str
    ) -> None:
        self.configure_subtitle_mode(startup, new_slang, second_slang)
        ports = self.track_ports()
        if ports.translation_visible():
            subtitle_modes.setup_secondary(ports)
        self.navigation.current.sub_index = None
        self.rebuild_index()

    def select_translation_track(
        self, slang: str, second_slang: str, *, preserve_primary: bool = False
    ) -> None:
        if preserve_primary and self._requested_primary is not None:
            requested, before, previous_sid = self._requested_primary
            self._requested_primary = None
            after = self.playback_state()
            if _same_source(before, after):
                observed = after.track.sid
                sid = before.track.sid if str(observed) == str(requested) else observed
                if not isinstance(sid, int | str):
                    sid = previous_sid if previous_sid is not None else "no"
                # mpv executes the writes in order even while the previous reply is pending.
                send_correlated(
                    self.ipc,
                    "retain-profile-primary",
                    "set_property",
                    "sid",
                    sid,
                    owner=Owner.SUBTITLE,
                )
        found = discover(self._sub_tracks(), slang, second_slang)
        subtitle_modes.select_translation(self.track_ports(), found, slang, second_slang)

    def retokenize_current_cue(self) -> None:
        text = self.cue_text()
        if not text.strip() or self.tracks.current.language == SECOND_LANG:
            return
        if self.annotation.view.async_enabled:
            self.retire_cue("profile")
        transition = self.annotation.retokenize(text, self.annotation_inputs())
        if transition is not None:
            self.apply_annotation(transition)


def _same_source(before: PlaybackState, after: PlaybackState) -> bool:
    return (
        after.media.source == before.media.source
        and after.value("path") == before.value("path")
        and after.connection == before.connection
    )
