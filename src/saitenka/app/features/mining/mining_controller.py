"""Bounded owner of the effective mining target, deck state, and transactions."""

from __future__ import annotations

import json
import logging
import sqlite3
import tempfile
import threading
import time
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from saitenka.app.anki import AnkiError
from saitenka.app.capabilities import CapabilityProbe
from saitenka.app.features.mining import (
    mined_seed,
    mined_store,
    miner,
    mining_operation,
    preview_access,
)
from saitenka.app.features.mining.merge_offer import MergeOffer
from saitenka.app.features.mining.mined_set import MinedSet
from saitenka.app.features.mining.scratch import ScratchArtifacts
from saitenka.runtime import EffectFinished, EffectOutcome, Owner

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from PIL.Image import Image as PILImage
    from saitenka_card import CardData, MineConfig
    from saitenka_tokenize.japanese import Token

    from saitenka.app.anki import Anki
    from saitenka.app.config import MiningOptions
    from saitenka.app.features.mining.mined_store import MinedCardStore
    from saitenka.app.lifecycle_timers import LifecycleTimers
    from saitenka.runtime.jobs import JobSubmitter


@dataclass(frozen=True, slots=True)
class MiningIdentity:
    profile: str
    generation: int


@dataclass(frozen=True, slots=True)
class MiningSpec:
    """Desired local mining policy, before an Anki client is prepared."""

    identity: MiningIdentity
    config: dict | None
    reason: str | None = None

    @property
    def enabled(self) -> bool:
        return self.config is not None

    @property
    def target_key(self) -> tuple[object, ...] | None:
        if self.config is None:
            return None
        return (
            self.identity.profile,
            self.identity.generation,
            self.config.get("deck"),
            self.config.get("model") or self.config.get("preset"),
        )

    @classmethod
    def disabled(cls, identity: MiningIdentity, reason: str | None = None) -> MiningSpec:
        return cls(identity, None, reason)


@dataclass(frozen=True, slots=True)
class MiningTarget:
    """Prepared target installed only when it matches the desired spec generation."""

    identity: MiningIdentity
    anki: Anki
    config: MineConfig

    @property
    def key(self) -> tuple[object, ...]:
        return (
            self.identity.profile,
            self.identity.generation,
            self.config.deck,
            self.config.model,
        )


class SeedStatus(StrEnum):
    EMPTY = "empty"
    PENDING = "pending"
    READY = "ready"
    DEGRADED = "degraded"


@dataclass(frozen=True, slots=True)
class MiningIndexSnapshot:
    target_key: tuple[object, ...] | None
    revision: int
    generation: int
    seed_status: SeedStatus
    values: frozenset[str]

    def __contains__(self, expression: object) -> bool:
        return expression in self.values

    def __iter__(self) -> Iterator[str]:
        return iter(self.values)

    def __len__(self) -> int:
        return len(self.values)

    def snapshot(self) -> frozenset[str]:
        return self.values


@dataclass(slots=True)
class MiningIndexState:
    target_key: tuple[object, ...] | None
    revision: int
    seed_status: SeedStatus
    values: MinedSet


@dataclass(frozen=True, slots=True)
class MiningPreviewAccess:
    """Immutable target facts plus named retrieval acts for presentation."""

    deck: str | None
    model: str | None
    fields: tuple[tuple[str, str], ...]
    note_info: Callable[[int], dict | None]
    fetch_image: Callable[[str], PILImage | None]
    fetch_media: Callable[[str], Path | None]


@dataclass(frozen=True, slots=True)
class ForceDuplicate:
    token: Token | None


@dataclass(frozen=True, slots=True)
class MiningLifecycle:
    seed_submit: JobSubmitter | None
    capability_submit: JobSubmitter | None
    schedule_retry: Callable[[float, Callable[[], None]], bool]
    cancel_retry: Callable[[], object]
    stopped: Callable[[], bool]
    operation_submit: JobSubmitter | None = None


@dataclass(frozen=True, slots=True)
class MiningSessionAssembly:
    ipc: object
    capability_submit: JobSubmitter | None
    timers: LifecycleTimers
    stopped: Callable[[], bool]
    settings: MiningOptions
    encounter: Callable[[], miner.MiningEncounter]
    apply: Callable[[], miner.MiningApply]


class MiningController:
    """One writer for mining environment, deck-derived state, and admission policy."""

    def __init__(
        self,
        spec: MiningSpec,
        lifecycle: MiningLifecycle,
        *,
        settings: MiningOptions,
        encounter: Callable[[], miner.MiningEncounter],
        apply: Callable[[], miner.MiningApply],
    ) -> None:
        self._mining_spec = spec
        self._mining_target: MiningTarget | None = None
        self._lifecycle = lifecycle
        self._settings = settings
        self._encounter = encounter
        self._apply = apply
        self._mined_seed = mined_seed.MinedSeedLane()
        self._anki_probe: CapabilityProbe | None = None
        self._scratch_dir = Path(tempfile.mkdtemp(prefix="saitenka-mine-"))
        self._artifacts = ScratchArtifacts(self._scratch_dir)
        self._mined_store: MinedCardStore | None = None
        self._operation_issued = 0
        self._operation_generation = 0
        self._operation_inflight: int | None = None
        self._operation_cancelled: threading.Event | None = None
        self._operation_journal: mining_operation.MiningActionJournal | None = None
        self._operation_apply: miner.MiningApply | None = None
        self._closed = False
        self._merge_offer: MergeOffer | None = None
        self._merge_target: MiningTarget | None = None
        self._merge_cancelled: threading.Event | None = None
        self._mined_index = MiningIndexState(spec.target_key, 0, SeedStatus.EMPTY, MinedSet())

    @classmethod
    def for_session(
        cls,
        identity: MiningIdentity,
        anki: Anki | None,
        config: MineConfig | None,
        assembly: MiningSessionAssembly,
    ) -> MiningController:
        """Assemble mining's lanes and lifecycle without exposing their bookkeeping to the session."""
        from saitenka.app.lifecycle_timers import LifecycleTimerKind

        spec = (
            MiningSpec(identity, {"deck": config.deck, "model": config.model})
            if anki is not None and config is not None
            else MiningSpec.disabled(identity)
        )
        controller = cls(
            spec,
            MiningLifecycle(
                seed_submit=mined_seed.configure_runtime_job(assembly.ipc),
                capability_submit=assembly.capability_submit,
                schedule_retry=lambda delay, due: assembly.timers.schedule(
                    LifecycleTimerKind.MINED_SEED_RETRY, delay, due
                ),
                cancel_retry=lambda: assembly.timers.cancel(LifecycleTimerKind.MINED_SEED_RETRY),
                stopped=assembly.stopped,
                operation_submit=mining_operation.configure_runtime_job(assembly.ipc),
            ),
            settings=assembly.settings,
            encounter=assembly.encounter,
            apply=assembly.apply,
        )
        if anki is not None and config is not None:
            controller.publish_mining_target(MiningTarget(identity, anki, config))
        return controller

    @property
    def desired_spec(self) -> MiningSpec:
        return self._mining_spec

    @property
    def active_target(self) -> MiningTarget | None:
        target = self._mining_target
        return (
            target if target is not None and target.identity == self._mining_spec.identity else None
        )

    @property
    def configured(self) -> bool:
        return self.active_target is not None

    @property
    def max_bulk(self) -> int:
        return self._settings.max_bulk

    @property
    def play_audio(self) -> bool:
        return self._settings.play_audio

    @property
    def show_preview(self) -> bool:
        return self._settings.show_preview

    @property
    def target_available(self) -> bool:
        target = self.active_target
        return bool(
            target is not None and (self._anki_probe is None or self._anki_probe.value is not False)
        )

    @property
    def seed_lane(self) -> mined_seed.MinedSeedLane:
        """Read-only compatibility observation for tests and telemetry."""
        return self._mined_seed

    def index_snapshot(self) -> MiningIndexSnapshot:
        return MiningIndexSnapshot(
            self._mined_index.target_key,
            self._mined_index.revision,
            self._mined_index.values.generation,
            self._mined_index.seed_status,
            self._mined_index.values.snapshot(),
        )

    def record_mined_expression(self, expression: str) -> bool:
        """Record one current-target expression through the sole mutation seam."""
        return self._mined_index.values.add(expression)

    @property
    def store_exists(self) -> bool:
        return self._mined_store is not None or mined_store.db_path().exists()

    @property
    def store(self) -> MinedCardStore:
        if self._mined_store is None:
            from saitenka.app.features.mining.mined_store import MinedCardStore

            self._mined_store = MinedCardStore()
        return self._mined_store

    def select_mining_spec(self, spec: MiningSpec) -> None:
        """Make old target membership invisible before returning to command processing."""
        target = self.active_target
        if (
            target is not None
            and target.identity == spec.identity
            and spec.config is not None
            and target.config.deck == spec.config.get("deck")
            and target.config.model == (spec.config.get("model") or spec.config.get("preset"))
        ):
            self._mining_spec = spec
            return
        self._retire_target_lifecycle()
        self._mining_spec = spec
        self._mining_target = None
        self._mined_index.target_key = spec.target_key
        self._mined_index.revision += 1
        self._mined_index.seed_status = SeedStatus.EMPTY
        self._mined_index.values.replace(())

    def publish_mining_target(self, target: MiningTarget) -> bool:
        """Install the sole active target path, refusing late profile work."""
        config = self._mining_spec.config
        if (
            self._closed
            or target.identity != self._mining_spec.identity
            or config is None
            or target.config.deck != config.get("deck")
            or target.config.model != (config.get("model") or config.get("preset"))
        ):
            return False
        self._retire_target_lifecycle()
        self._mining_target = target
        self._mined_index.target_key = target.key
        self._mined_index.seed_status = SeedStatus.PENDING
        self._start_probe()
        if self._lifecycle.seed_submit is None:
            self._mined_index.seed_status = SeedStatus.DEGRADED
        return True

    def clear_mining_target(self, identity: MiningIdentity) -> bool:
        """Settle a matching bundle without mining into an explicit unavailable target."""
        if self._closed or identity != self._mining_spec.identity:
            return False
        self._retire_target_lifecycle()
        self._mining_target = None
        self._mined_index.target_key = self._mining_spec.target_key
        self._mined_index.revision += 1
        self._mined_index.seed_status = (
            SeedStatus.DEGRADED if self._mining_spec.enabled else SeedStatus.EMPTY
        )
        self._mined_index.values.replace(())
        return True

    def _start_probe(self) -> None:
        target = self.active_target
        if target is None:
            return
        from saitenka.app.anki import anki_reachable

        self._anki_probe = CapabilityProbe(
            lambda: anki_reachable(timeout=self._settings.anki_ping_timeout),
            name="anki",
            ttl=self._settings.anki_ok_ttl,
            retry=min(self._settings.anki_ok_ttl, 1.0),
            timeout=max(self._settings.anki_ping_timeout * 2, 0.1),
            max_retry=max(self._settings.anki_ok_ttl, 8.0),
            submit=self._lifecycle.capability_submit,
        )
        self._anki_probe.request(force=True)

    def refresh_capability(self) -> None:
        if self._anki_probe is None:
            return
        if self._anki_probe.value:
            self.request_seed()
        self._anki_probe.request()

    def request_seed(self) -> None:
        target = self.active_target
        submit = self._lifecycle.seed_submit
        if target is None or submit is None or not self._mined_seed.idle:
            return
        self._mined_seed.inflight = True
        identity = (target.identity, self._mined_seed.generation, self._mined_index.revision)
        accepted = submit(
            owner=Owner.SESSION,
            identity=identity,
            lane="mined-seed",
            request=mined_seed.MinedSeedRequest(target.anki, target.config),
            on_finished=self._finish_seed,
        )
        if not accepted:
            self._seed_failed()

    def _finish_seed(self, completion: EffectFinished) -> None:
        target = self.active_target
        expected = (
            None
            if target is None
            else (target.identity, self._mined_seed.generation, self._mined_index.revision)
        )
        if completion.identity != expected or self._lifecycle.stopped():
            return
        self._mined_seed.inflight = False
        values = completion.result if completion.outcome is EffectOutcome.SUCCEEDED else None
        if not isinstance(values, set):
            self._seed_failed()
            return
        self._mined_seed.done = True
        self._mined_seed.failures = 0
        self._mined_index.seed_status = SeedStatus.READY
        self._mined_index.values.update(values)

    def _seed_failed(self) -> None:
        self._mined_seed.inflight = False
        self._mined_seed.failures += 1
        self._mined_index.seed_status = SeedStatus.DEGRADED
        self._arm_seed_retry(self._mined_seed.backoff_delay())

    def _arm_seed_retry(self, delay: float) -> None:
        def due() -> None:
            self._mined_seed.retry_pending = False
            self.request_seed()

        self._mined_seed.retry_pending = self._lifecycle.schedule_retry(delay, due)

    def capture_encounter(self) -> miner.MiningEncounter:
        return self._encounter()

    def mine_target(self, encounter: miner.MiningEncounter | None = None) -> int | None:
        if not self.configured:
            return None
        return miner.mine_target((encounter or self._encounter()).cue)

    def mine_index(
        self,
        index: int,
        *,
        animated: bool | None = None,
        encounter: miner.MiningEncounter | None = None,
    ) -> None:
        context = self._operation(encounter)
        if context is None or index < 0 or index >= len(context.encounter.cue.tokens):
            return
        token = context.encounter.cue.tokens[index]
        cards = (
            context.encounter.dict_set.cards_for(token, extra_terms=context.encounter.hovered_terms)
            if (
                context.encounter.dict_set
                and index == context.encounter.cue.hover
                and context.encounter.hovered_terms
            )
            else []
        )
        self._dispatch_operation(
            context,
            mining_operation.OperationKind.WORD,
            token=token,
            card=cards[0] if cards else None,
            animated=animated,
        )

    def mine_token(
        self, token: Token, *, card=None, dictionary_revision: str | None = None
    ) -> None:
        from saitenka import otel_metrics

        with otel_metrics.traced("anki_mine", source="nested"):
            context = self._operation()
            if context is not None:
                context = replace(
                    context,
                    encounter=replace(context.encounter, dictionary_revision=dictionary_revision),
                )
                self._dispatch_operation(
                    context, mining_operation.OperationKind.WORD, token=token, card=card
                )

    def force_duplicate(self, request: ForceDuplicate) -> None:
        context = self._operation()
        if context is not None and request.token is not None:
            self._dispatch_operation(
                context, mining_operation.OperationKind.WORD, token=request.token, force=True
            )

    @property
    def merge_offer(self) -> MergeOffer | None:
        return self._merge_offer if self.active_target is self._merge_target else None

    def cancel_merge(self, offer: object | None = None) -> None:
        if offer is not None and offer is not self._merge_offer:
            return
        self._merge_offer = None
        self._merge_target = None
        if self._merge_cancelled is not None:
            self._merge_cancelled.set()

    @property
    def merge_pending(self) -> bool:
        return self.operation_pending and self._merge_cancelled is not None

    def cancel_merge_preparation(self) -> None:
        if self._merge_cancelled is not None:
            self._merge_cancelled.set()

    def merge_duplicate(self, offer: object) -> None:
        if not isinstance(offer, MergeOffer) or offer is not self.merge_offer:
            return
        context = self._operation(offer.encounter)
        if context is not None:
            self._dispatch_operation(context, mining_operation.OperationKind.MERGE, card=offer)

    def bulk_mine(self, encounter: miner.MiningEncounter | None = None) -> None:
        context = self._operation(encounter)
        if context is not None:
            snapshot = replace(
                context.encounter,
                dictionary_revision=getattr(context.encounter.dict_set, "revision", ""),
            )
            self._dispatch_operation(
                replace(context, encounter=snapshot), mining_operation.OperationKind.BULK
            )

    @property
    def operation_pending(self) -> bool:
        return self._operation_inflight is not None

    def _dispatch_operation(
        self,
        context: miner.MiningTransaction,
        kind: mining_operation.OperationKind,
        *,
        token: object | None = None,
        force: bool = False,
        card: object | None = None,
        animated: bool | None = None,
    ) -> None:
        external = context.apply
        if self.operation_pending:
            external.toast("mining already in progress", "warn")
            return
        if kind is not mining_operation.OperationKind.MERGE:
            self.cancel_merge()
        base = f"saitenka_{time.time_ns()}"
        cancelled = threading.Event()
        self._merge_cancelled = cancelled if kind is mining_operation.OperationKind.MERGE else None
        request = mining_operation.MiningOperationRequest(
            context,
            kind,
            mining_operation.OperationStage.PREFLIGHT,
            cancelled,
            token=token,
            force=force,
            card=card,
        )
        submit = self._lifecycle.operation_submit
        if submit is None:
            self._run_operation_sync(request, external, base, animated=animated)
            return
        self._start_operation_async(request, external, base, submit, animated=animated)

    def _run_operation_sync(
        self,
        request: mining_operation.MiningOperationRequest,
        external: miner.MiningApply,
        base: str,
        *,
        animated: bool | None,
    ) -> None:
        outcome = mining_operation.run_operation(request, threading.Event())
        assert isinstance(outcome, mining_operation.MiningOutcome)
        mining_operation.apply_outcome(outcome, external)
        if outcome.plan is None:
            return
        prepared = (
            None
            if request.kind is mining_operation.OperationKind.MERGE
            else miner.prepare_capture(request.transaction, base, animated=animated)
        )
        commit = mining_operation.MiningOperationRequest(
            request.transaction,
            request.kind,
            mining_operation.OperationStage.COMMIT,
            request.cancelled,
            plan=outcome.plan,
            prepared=prepared,
            card=request.card,
            base=base,
        )
        committed = mining_operation.run_operation(commit, threading.Event())
        assert isinstance(committed, mining_operation.MiningOutcome)
        mining_operation.apply_outcome(committed, external)
        if request.kind is mining_operation.OperationKind.MERGE:
            self._merge_cancelled = None
            external.merge_finished()

    def _start_operation_async(
        self,
        request: mining_operation.MiningOperationRequest,
        external: miner.MiningApply,
        base: str,
        submit: JobSubmitter,
        *,
        animated: bool | None,
    ) -> None:
        self._operation_issued += 1
        identity = self._operation_issued
        journal = mining_operation.MiningActionJournal()
        request = replace(request, journal=journal)
        self._operation_inflight = identity
        self._operation_cancelled = request.cancelled
        self._operation_journal = journal
        self._operation_apply = external

        def finished(completion: EffectFinished) -> None:
            self._complete_operation_async(
                completion,
                identity,
                request,
                external,
                base,
                submit,
                finished,
                animated=animated,
            )

        accepted = self._submit_operation_stage(submit, identity, request, finished)
        if accepted:
            external.toast("mining…", "ok")
        else:
            self._finish_operation(identity)
            external.toast("mining queue unavailable", "err")

    @staticmethod
    def _submit_operation_stage(
        submit: JobSubmitter,
        identity: int,
        request: mining_operation.MiningOperationRequest,
        finished: Callable[[EffectFinished], None],
    ) -> bool:
        return submit(
            owner=Owner.SESSION,
            identity=(identity, request.stage),
            lane=mining_operation.LANE,
            request=request,
            on_finished=finished,
        )

    def _complete_operation_async(
        self,
        completion: EffectFinished,
        identity: int,
        request: mining_operation.MiningOperationRequest,
        external: miner.MiningApply,
        base: str,
        submit: JobSubmitter,
        finished: Callable[[EffectFinished], None],
        *,
        animated: bool | None,
    ) -> None:
        stage = self._completion_stage(completion, identity)
        assert request.journal is not None
        actions = request.journal.drain()
        if self._lifecycle.stopped() or completion.outcome is EffectOutcome.CANCELLED:
            self._finish_operation(identity)
            return
        outcome = (
            completion.result
            if completion.outcome is EffectOutcome.SUCCEEDED
            and isinstance(completion.result, mining_operation.MiningOutcome)
            else None
        )
        if outcome is None:
            actions = tuple(action for action in actions if action.name == "commit_mined")
        mining_operation.apply_outcome(mining_operation.MiningOutcome(actions), external)
        if stage is None:
            return
        if outcome is None:
            self._finish_operation(identity)
            external.toast("mine failed unexpectedly", "err")
            return
        if (
            stage is mining_operation.OperationStage.COMMIT
            or outcome.plan is None
            or request.cancelled.is_set()
        ):
            self._finish_operation(identity)
            return
        commit = mining_operation.MiningOperationRequest(
            replace(request.transaction, retain_capture=self._artifacts.retain),
            request.kind,
            mining_operation.OperationStage.COMMIT,
            request.cancelled,
            plan=outcome.plan,
            card=request.card,
            journal=request.journal,
            base=base,
            animated=animated,
            artifacts=self._artifacts,
        )
        if not self._submit_operation_stage(submit, identity, commit, finished):
            self._finish_operation(identity)
            external.toast("mining queue unavailable", "err")

    def _completion_stage(
        self, completion: EffectFinished, identity: int
    ) -> mining_operation.OperationStage | None:
        completion_identity = completion.identity
        if (
            not isinstance(completion_identity, tuple)
            or len(completion_identity) != 2
            or completion_identity[0] != identity
            or not isinstance(completion_identity[1], mining_operation.OperationStage)
            or self._operation_inflight != identity
        ):
            return None
        return completion_identity[1]

    def _finish_operation(self, identity: int) -> None:
        if self._operation_inflight == identity:
            if self._merge_cancelled is not None and self._operation_apply is not None:
                self._operation_apply.merge_finished()
            self._merge_cancelled = None
            self._operation_inflight = None
            self._operation_cancelled = None
            self._operation_journal = None
            self._operation_apply = None

    def _operation(
        self, encounter: miner.MiningEncounter | None = None
    ) -> miner.MiningTransaction | None:
        if self._closed:
            return None
        target = self.active_target
        if target is None:
            return None
        encounter = encounter or self._encounter()
        if encounter.timing_error:
            self._apply().toast(f"mine failed: {encounter.timing_error}", "warn")
            return None
        cue = miner.MineCue(
            encounter.cue.tokens,
            encounter.cue.styles,
            encounter.cue.hover,
            encounter.cue.tokenizer,
            self._settings.max_bulk,
        )
        encounter = replace(encounter, cue=cue)
        external = self._apply()

        admitted_identity = target.identity
        admitted_generation = self._operation_generation

        def current() -> bool:
            active = self.active_target
            return (
                active is not None
                and active.identity == admitted_identity
                and admitted_generation == self._operation_generation
            )

        def current_call(call):
            return lambda *args: call(*args) if current() else None

        def mark(expression: str) -> None:
            if current():
                self.record_mined_expression(expression)
                external.mark_mined(expression)

        store_path = mined_store.db_path()

        def record_link(
            note_id: int,
            video_path: str,
            cue_start: float,
            cue_end: float,
            expression: str,
            reading: str,
            deck: str,
        ) -> bool:
            from saitenka import otel_metrics

            try:
                with (
                    otel_metrics.traced("mined_store_write"),
                    mined_store.MinedCardStore(store_path) as store,
                ):
                    store.record(
                        note_id=note_id,
                        video_path=video_path,
                        cue_start=cue_start,
                        cue_end=cue_end,
                        expression=expression,
                        reading=reading,
                        deck=deck,
                        subtitle_delay=encounter.subtitle_delay,
                    )
            except (OSError, sqlite3.Error, ValueError):
                return False
            return True

        def commit_mined(_note_id: int, card: CardData, _video: object) -> None:
            external.record_mined(1)
            mark(card.expression)

        apply = miner.MiningApply(
            current_call(external.toast),
            current_call(external.reset_capture),
            current_call(external.captured_image),
            current_call(external.captured_audio),
            mark,
            current_call(external.mined_here),
            current_call(external.remember_duplicate),
            current_call(external.preview_existing),
            current_call(external.preview_mined),
            external.record_mined,
            record_link,
            commit_mined,
            current_call(lambda offer: self._remember_merge_offer(target, offer)),
            current_call(external.merge_finished),
        )
        return miner.MiningTransaction(
            target.anki, target.config, self._scratch_dir, encounter, apply
        )

    def _remember_merge_offer(self, target: MiningTarget, offer: MergeOffer | None) -> None:
        self._merge_offer = offer
        self._merge_target = target if offer is not None else None

    def preview_access(self) -> MiningPreviewAccess:
        target = self.active_target
        if target is None:
            return MiningPreviewAccess(
                None, None, (), lambda _id: None, lambda _n: None, lambda _n: None
            )

        def note_info(note_id: int) -> dict | None:
            try:
                rows = target.anki.notes_info([note_id])
            except (OSError, AnkiError, json.JSONDecodeError):
                return None
            return rows[0] if rows else None

        return MiningPreviewAccess(
            target.config.deck,
            target.config.model,
            tuple(target.config.fields.items()),
            note_info,
            lambda name: preview_access.media_image(target.anki, name),
            lambda name: preview_access.media_tempfile(target.anki, name, self._scratch_dir),
        )

    def _retire_target_lifecycle(self) -> None:
        self._operation_generation += 1
        if self._operation_cancelled is not None:
            self._operation_cancelled.set()
        self._lifecycle.cancel_retry()
        self._mined_seed.restart()
        if self._anki_probe is not None:
            self._anki_probe.close()
            self._anki_probe = None

    def close_capability(self) -> None:
        """Retire mining's probe and seed policy in the capability close phase."""
        self._retire_target_lifecycle()

    def invalidate(self) -> None:
        """Refuse in-flight seed publication before the fallible close ledger starts."""
        self._mined_seed.invalidate()
        self.cancel_operation()

    def cancel_operation(self) -> None:
        self.cancel_merge()
        self._operation_generation += 1
        if self._operation_cancelled is not None:
            self._operation_cancelled.set()
        if self._operation_journal is not None and self._operation_apply is not None:
            mining_operation.apply_outcome(
                mining_operation.MiningOutcome(self._operation_journal.drain()),
                self._operation_apply,
            )
        self._operation_inflight = None
        self._operation_cancelled = None
        self._operation_journal = None
        self._operation_apply = None

    def close_store(self) -> None:
        if self._mined_store is not None:
            self._mined_store.close()

    def retire_artifacts(self, delegate: Callable[[str], bool] | None = None) -> None:
        try:
            self._artifacts.retire(delegate)
        finally:
            self._closed = True

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._retire_target_lifecycle()
        self.close_store()
        self.retire_artifacts()
