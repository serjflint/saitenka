"""One bounded mining operation and its owner-thread publication."""

from __future__ import annotations

import threading
from dataclasses import dataclass, fields, replace
from enum import StrEnum
from typing import TYPE_CHECKING

from saitenka.app.features.mining import miner
from saitenka.runtime.jobs import JobLanePolicy, JobSubmitter, configure_lane

if TYPE_CHECKING:
    from collections.abc import Callable

    from saitenka.app.features.mining.scratch import ScratchArtifacts

LANE = "mining-operation"


class OperationKind(StrEnum):
    WORD = "word"
    BULK = "bulk"
    MERGE = "merge"


class OperationStage(StrEnum):
    PREFLIGHT = "preflight"
    COMMIT = "commit"


@dataclass(frozen=True, slots=True)
class MiningAction:
    name: str
    args: tuple[object, ...]


@dataclass(frozen=True, slots=True)
class MiningOutcome:
    actions: tuple[MiningAction, ...]
    plan: object | None = None


class MiningActionJournal:
    """Transfer completed worker effects without waiting for the terminal."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._actions: list[MiningAction] = []

    def record(self, name: str, args: tuple[object, ...]) -> None:
        with self._lock:
            self._actions.append(MiningAction(name, args))

    def drain(self) -> tuple[MiningAction, ...]:
        with self._lock:
            actions = tuple(self._actions)
            self._actions.clear()
        return actions


@dataclass(frozen=True, slots=True)
class MiningOperationRequest:
    transaction: miner.MiningTransaction
    kind: OperationKind
    stage: OperationStage
    cancelled: threading.Event
    token: object | None = None
    force: bool = False
    card: object | None = None
    plan: object | None = None
    prepared: miner.PreparedCapture | None = None
    journal: MiningActionJournal | None = None
    base: str = ""
    animated: bool | None = None
    artifacts: ScratchArtifacts | None = None


_ACTION_NAMES = tuple(field.name for field in fields(miner.MiningApply))


def _recording_apply(
    journal: MiningActionJournal, *, record_link: Callable[..., bool | None] | None = None
) -> miner.MiningApply:
    def callback(name: str) -> Callable[..., None]:
        return lambda *args: journal.record(name, args)

    return miner.MiningApply(
        toast=callback("toast"),
        reset_capture=callback("reset_capture"),
        captured_image=callback("captured_image"),
        captured_audio=callback("captured_audio"),
        mark_mined=callback("mark_mined"),
        mined_here=callback("mined_here"),
        remember_duplicate=callback("remember_duplicate"),
        preview_existing=callback("preview_existing"),
        preview_mined=callback("preview_mined"),
        record_mined=callback("record_mined"),
        record_link=record_link or callback("record_link"),
        commit_mined=callback("commit_mined"),
        offer_merge=callback("offer_merge"),
        merge_finished=callback("merge_finished"),
    )


def run_operation(request: object, cancelled: threading.Event) -> object:
    if not isinstance(request, MiningOperationRequest):
        raise TypeError("invalid mining operation request")
    release = request.artifacts.retain() if request.artifacts is not None else lambda: None
    try:
        return _run_operation(request, cancelled)
    finally:
        release()


def _run_operation(request: MiningOperationRequest, cancelled: threading.Event) -> object:
    if cancelled.is_set() or request.cancelled.is_set():
        return MiningOutcome(())
    shared_journal = request.journal is not None
    journal = request.journal or MiningActionJournal()

    def outcome(plan: object | None = None) -> MiningOutcome:
        actions = () if shared_journal else journal.drain()
        return MiningOutcome(actions, plan)

    def is_cancelled() -> bool:
        return cancelled.is_set() or request.cancelled.is_set()

    transaction = replace(
        request.transaction,
        apply=_recording_apply(journal, record_link=request.transaction.apply.record_link),
        cancelled=is_cancelled,
    )
    if request.kind is OperationKind.MERGE:
        from saitenka.app.features.mining.merge_encounter import MergeOffer, commit_merge

        assert isinstance(request.card, MergeOffer)
        if request.stage is OperationStage.PREFLIGHT:
            return outcome(request.card)
        commit_merge(transaction, request.card, request.base)
        return outcome()
    if request.stage is OperationStage.PREFLIGHT:
        plan = _preflight(transaction, request)
        return outcome(plan)
    assert request.plan is not None
    prepared = request.prepared or miner.prepare_capture(
        transaction, request.base, animated=request.animated
    )
    if is_cancelled():
        return outcome()
    if request.kind is OperationKind.BULK:
        assert isinstance(request.plan, miner.BulkMinePlan)
        miner.commit_bulk(transaction, request.plan, prepared)
    else:
        assert isinstance(request.plan, miner.TokenMinePlan)
        miner.commit_token(transaction, request.plan, prepared)
    return outcome()


def _preflight(transaction: miner.MiningTransaction, request: MiningOperationRequest):
    if request.kind is OperationKind.BULK:
        return miner.preflight_bulk(transaction)
    assert request.token is not None
    return miner.preflight_token(transaction, request.token, force=request.force, card=request.card)


def apply_outcome(outcome: MiningOutcome, apply: miner.MiningApply) -> None:
    callbacks = {name: getattr(apply, name) for name in _ACTION_NAMES}
    for action in outcome.actions:
        callbacks[action.name](*action.args)


def configure_runtime_job(ipc) -> JobSubmitter | None:
    return configure_lane(ipc, LANE, JobLanePolicy(capacity=1), run_operation)
