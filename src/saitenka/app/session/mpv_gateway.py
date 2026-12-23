"""Typed mpv adapter: wire messages in, correlated runtime outcomes out."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from typing import TYPE_CHECKING

from saitenka.app.query_evidence import QueryEvidence
from saitenka.runtime import (
    CloseRequested,
    CommandHandled,
    ConnectionLost,
    ConnectionReady,
    ConnectionReplaced,
    EffectError,
    EffectFinished,
    EffectOutcome,
    EventOrigin,
    ExpireEffect,
    FileLoaded,
    MailboxFull,
    Owner,
    PropertyObserved,
    RawMpvEvent,
    RuntimeEvent,
    SendMpvCommand,
    SessionMailbox,
    SurfaceTransaction,
    TrafficClass,
    UserCommand,
)
from saitenka.runtime.jobs import JobBroker, JobLanePolicy
from saitenka.runtime.loop import SessionLoop

if TYPE_CHECKING:
    from collections.abc import Callable

    from saitenka.mpvio.ipc import IPCRequest, MpvIPC
    from saitenka.runtime.correlator import EffectCorrelator
    from saitenka.runtime.diagnostics import RuntimeLedger
    from saitenka.runtime.reactor import SessionReactor


@dataclass(frozen=True, slots=True)
class GatewaySnapshot:
    connection_epoch: int
    pending: int
    stale_outcomes: int
    inbound_overloads: int
    command_outcomes: int


@dataclass(frozen=True, slots=True)
class ReconnectRetry:
    connection_epoch: int
    attempt: int


class ConnectionPhase(StrEnum):
    READY = "ready"
    LOST = "lost"
    CONNECTING = "connecting"
    REPLAYING = "replaying"
    CLOSED = "closed"


_CANDIDATE_EVENT_LIMIT = 256
# Layout extensions can be absent, and a secondary track may arrive after reconnect.
_OPTIONAL_SNAPSHOTS = {"subtitle-layout-revision", "options/subtitle-layout", "secondary-sub-text"}
_ABSENT_PROPERTY_ERRORS = (
    "property not found",
    "unknown property",
    "property unavailable",
    "property is unavailable",
)


class MpvGateway:
    def __init__(
        self,
        ipc: MpvIPC,
        mailbox: SessionMailbox,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ipc = ipc
        self._query_evidence = QueryEvidence()
        self._mailbox = mailbox
        self._clock = clock
        self._lock = threading.Lock()
        self._surface_lock = threading.Lock()
        self._surface_revisions: dict[str, int] = {}
        self._pending: dict[int, tuple[SendMpvCommand, IPCRequest]] = {}
        self._connection_epoch = 0
        self._connection_phase = ConnectionPhase.READY
        self._candidate_events: list[dict] = []
        self._next_command_id = 0
        self._stale_outcomes = 0
        self._inbound_overloads = 0
        self._command_outcomes = 0
        self._observers: tuple[str, ...] = ()
        self._reconnect_thread: threading.Thread | None = None
        self._reconnect_epoch: int | None = None
        self._reconnect_attempt = 0
        self._closed = False
        self._ready = False
        #: Session resources whose *lifetime* the runtime owns, by name. Deliberately opaque:
        #: `mpvio` must not import `app`, and only the app-side dispatcher knows what a name
        #: means. An owner hands its resource over at construction and stops closing it itself.
        self.session_resources: dict[str, object] = {}
        #: The session's runtime census, set by whoever installs a reactor. Here rather than on the
        #: reactor because the loop that counts unrouted events is not the reactor's to expose,
        #: and the gateway is the one handle every entrypoint already holds.
        self.session_ledger: RuntimeLedger | None = None
        #: The session's reactor, once one is installed. Held because close is a *state transition*
        #: the reactor owns (`StopSession` -> `close()`, and the reject-new-work latch behind it),
        #: and a handle nobody keeps is a transition nothing can reach — which is why that path has
        #: been implemented and unreachable since it landed.
        self.session_reactor: object | None = None
        from saitenka.runtime.correlator import EffectCorrelator

        self._jobs = JobBroker(mailbox)
        self._correlator = EffectCorrelator(
            mailbox,
            self,
            job_adapter=self._jobs,
            clock=clock,
        )
        self._loop = loop = SessionLoop(mailbox, self._correlator, clock=clock)
        ipc.install_runtime_ingress(
            self._publish_observation,
            self._publish_connection,
            loop,
            self,
        )
        with self._lock:
            self._ready = True
        self._start_pending_reconnect()

    @property
    def mailbox(self) -> SessionMailbox:
        """The session's mailbox. Exposed for an observer to be constructed against — a consumer
        must still go through `observe`, since the loop is the only sanctioned consumer."""
        return self._mailbox

    def routing_census(self) -> dict[str, tuple[int, int]]:
        """What fraction of this session's envelopes the reactor owned — see the loop's copy."""
        return self._loop.routing_census()

    def runtime_census(self) -> dict[str, int]:
        """A snapshot of runtime diagnostics without exposing the mutable ledger."""
        ledger = self.session_ledger
        return {} if ledger is None else ledger.counts

    def record_projection(self, envelope, outcome: str) -> None:
        from saitenka.runtime.events import PropertySeeded

        payload = envelope.payload
        if not isinstance(payload, (PropertyObserved, PropertySeeded)):
            return
        mailbox = envelope.connection_epoch is not None
        self._query_evidence.ingress(
            {"event": "property-change", "name": payload.name},
            envelope.connection_epoch if mailbox else self.connection_epoch,
            "reduced" if outcome == "reduced" else f"projection-{outcome}",
            source="projection-mailbox" if mailbox else "projection-direct",
            mailbox_sequence=envelope.sequence if mailbox else None,
        )

    def observe(
        self, reactor: SessionReactor, claims: Callable[[RuntimeEvent], bool] | None = None
    ) -> None:
        """Let a `SessionReactor` see the session, and own the part of it `claims` accepts.

        The gateway owns the mailbox's sole consumer, so this is the only place an observer can be
        attached without splitting the envelope stream. See `SessionLoop.observe` for what
        claiming means and why it is declared rather than derived.
        """
        self._loop.observe(reactor, claims)

    def publish_session_event(self, event: RuntimeEvent) -> bool:
        """Put a session-lifecycle fact on the mailbox for the reactor to route.

        Lifecycle traffic, not normal: these are session-shaped announcements ("we are ready"),
        and the normal lane is sized for the mpv event stream that can flood it.
        """
        with self._lock:
            if self._closed:
                return False
        try:
            self._mailbox.publish(
                event,
                origin=EventOrigin.LIFECYCLE,
                traffic=TrafficClass.LIFECYCLE,
                connection_epoch=self.connection_epoch,
            )
        except MailboxFull:
            return False
        return True

    def deliver_session_event(self, event: RuntimeEvent) -> bool:
        """Hand a session fact straight to the observing reactor, bypassing the mailbox.

        For facts that arise *after* the session loop has stopped — close, above all. Publishing
        one would need someone to drain it, and a drain during teardown runs a full domain turn
        (cue settlement, reconcile) against half-closed collaborators. `handle` reads nothing but
        the envelope, so this is the whole cost.
        """
        return self._loop.announce(event, self._clock(), self.connection_epoch)

    def dispatch_effect(self, effect) -> bool:
        """Perform one reactor-issued core effect."""
        if isinstance(effect, SendMpvCommand):
            return self.dispatch(effect)
        return False

    @property
    def connection_epoch(self) -> int:
        with self._lock:
            return self._connection_epoch

    @property
    def correlator(self) -> EffectCorrelator:
        return self._correlator

    def submit_mpv(self, **kwargs) -> bool:
        """Submit one correlated mpv command through the session effect lifecycle."""
        return self._correlator.submit_mpv(**kwargs)

    def schedule_timer(self, **kwargs) -> bool:
        return self._correlator.schedule_timer(**kwargs)

    def cancel_timer(self, timer: str) -> bool:
        return self._correlator.cancel_timer(timer)

    def register_job_lane(self, name: str, policy: JobLanePolicy, handler) -> None:
        self._jobs.register(name, policy, handler)

    def submit_job(self, **kwargs) -> bool:
        return self._correlator.submit_job(**kwargs)

    def close_job_lane(self, name: str, timeout: float = 2.0) -> bool:
        return self._jobs.close_lane(name, timeout)

    def register_observers(self, names: tuple[str, ...]) -> dict[str, dict]:
        """Own observer IDs and initial snapshots; reconnect replays the same closed set."""
        with self._lock:
            if self._closed:
                return {}
            self._observers = tuple(names)
            epoch = self._connection_epoch
        replies: dict[str, dict] = {}
        for observer_id, name in enumerate(names, 1):
            self._query_evidence.command(
                self._ipc.command, "observe_property", observer_id, name, epoch=epoch
            )
            replies[name] = self._query_evidence.command(
                self._ipc.command, "get_property", name, epoch=epoch
            )
        return replies

    def close(self) -> None:
        self._jobs.close()
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._query_evidence.close()
            self._connection_phase = ConnectionPhase.CLOSED
            self._candidate_events.clear()
            thread = self._reconnect_thread
        self._correlator.cancel_timer("mpv-reconnect")
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.5)

    @property
    def snapshot(self) -> GatewaySnapshot:
        with self._lock:
            return GatewaySnapshot(
                self._connection_epoch,
                len(self._pending),
                self._stale_outcomes,
                self._inbound_overloads,
                self._command_outcomes,
            )

    def dispatch(self, effect: SendMpvCommand) -> bool:
        identity = effect.identity
        if isinstance(identity, SurfaceTransaction):
            # Serialize admission through command_async so an older revision can never be queued
            # behind a newer write for the same stable mpv overlay slot.
            with self._surface_lock:
                latest = self._surface_revisions.get(identity.slot, 0)
                if identity.revision <= latest:
                    self._publish_terminal(effect, EffectOutcome.SUPERSEDED)
                    return True
                self._surface_revisions[identity.slot] = identity.revision
                return self._dispatch_current(effect)
        return self._dispatch_current(effect)

    def _dispatch_current(self, effect: SendMpvCommand) -> bool:
        with self._lock:
            if (
                self._connection_phase is not ConnectionPhase.READY
                or effect.connection_epoch != self._connection_epoch
            ):
                return False
            if effect.effect_id.value in self._pending:
                return False
        request = self._ipc.command_async(
            *effect.command,
            expected_connection_epoch=effect.connection_epoch,
        )
        if not request.accepted:
            return False
        with self._lock:
            self._pending[effect.effect_id.value] = (effect, request)
        request.future.add_done_callback(lambda future: self._reply(effect.effect_id.value, future))
        return True

    def expire(self, control: ExpireEffect) -> None:
        with self._lock:
            pending = self._pending.pop(control.target_effect_id.value, None)
        if pending is None:
            self._record_stale()
            return
        effect, _request = pending
        self._publish_terminal(effect, EffectOutcome.FAILED, EffectError.TIMEOUT)

    def _reply(self, effect_value: int, future) -> None:
        with self._lock:
            pending = self._pending.pop(effect_value, None)
        if pending is None:
            self._record_stale()
            return
        effect, _request = pending
        reply = future.result()
        if self._clock() > effect.deadline:
            self._publish_terminal(effect, EffectOutcome.FAILED, EffectError.TIMEOUT)
            return
        error = reply.get("error")
        if error == "success":
            self._publish_terminal(effect, EffectOutcome.SUCCEEDED, result=reply.get("data"))
            return
        code = {
            "disconnected": EffectError.DISCONNECTED,
            "timeout": EffectError.TIMEOUT,
            "overloaded": EffectError.OVERLOADED,
        }.get(error, EffectError.INVALID_RESULT)
        self._publish_terminal(effect, EffectOutcome.FAILED, code)

    def _publish_observation(self, message: dict, connection_epoch: int) -> None:
        with self._lock:
            if self._closed:
                self._query_evidence.ingress(message, connection_epoch, "closed")
                return
            if connection_epoch != self._connection_epoch:
                self._query_evidence.ingress(message, connection_epoch, "stale-epoch")
                return
            if self._connection_phase is ConnectionPhase.REPLAYING:
                if len(self._candidate_events) >= _CANDIDATE_EVENT_LIMIT:
                    self._inbound_overloads += 1
                    self._query_evidence.ingress(message, connection_epoch, "candidate-full")
                    overloaded = True
                else:
                    self._candidate_events.append(dict(message))
                    self._query_evidence.ingress(message, connection_epoch, "buffered")
                    overloaded = False
                if not overloaded:
                    return
            elif self._connection_phase is not ConnectionPhase.READY:
                self._query_evidence.ingress(message, connection_epoch, "not-ready")
                return
            else:
                overloaded = False
        if overloaded:
            self._request_close(connection_epoch)
            return
        self._publish_ready_observation(message, connection_epoch)

    def _publish_ready_observation(
        self,
        message: dict,
        connection_epoch: int,
        *,
        lock_held: bool = False,
        source: str = "wire",
    ) -> None:
        payload = self._observation_payload(message, lock_held=lock_held)
        outcome, sequence = "exception", None
        try:
            sequence = self._publish_observation_payload(payload, connection_epoch)
            outcome = "queued"
        except MailboxFull:
            outcome = "mailbox-full"
            self._record_inbound_overload(lock_held=lock_held)
            self._mailbox.publish(
                CloseRequested("runtime-overloaded"),
                origin=EventOrigin.LIFECYCLE,
                traffic=TrafficClass.LIFECYCLE,
                connection_epoch=connection_epoch,
            )
        finally:
            self._query_evidence.ingress(
                message, connection_epoch, outcome, source=source, mailbox_sequence=sequence
            )

    def _observation_payload(self, message: dict, *, lock_held: bool) -> RuntimeEvent:
        name = str(message.get("event", "unknown"))
        if name == "property-change":
            # No epoch on the payload: `_publish_observation` has already dropped anything from a
            # connection that is not the current one, and the projection applies its own fence.
            return PropertyObserved(str(message.get("name", "")), message.get("data"))
        if name == "file-loaded":
            return FileLoaded()
        if name == "client-message":
            args = message.get("args")
            if lock_held:
                command_id = self._next_command_id
                self._next_command_id += 1
            else:
                with self._lock:
                    command_id = self._next_command_id
                    self._next_command_id += 1
            if isinstance(args, list | tuple) and args and isinstance(args[0], str):
                return UserCommand(args[0], tuple(args[1:]), command_id)
            return UserCommand("", command_id=command_id)
        return RawMpvEvent(name, message)

    def _publish_observation_payload(self, payload: RuntimeEvent, connection_epoch: int) -> int:
        if isinstance(payload, UserCommand):
            envelope = self._mailbox.publish_command(
                payload,
                origin=EventOrigin.MPV,
                connection_epoch=connection_epoch,
            )
        else:
            envelope = self._mailbox.publish(
                payload,
                origin=EventOrigin.MPV,
                traffic=TrafficClass.NORMAL,
                connection_epoch=connection_epoch,
            )
        return envelope.sequence

    def _record_inbound_overload(self, *, lock_held: bool) -> None:
        if lock_held:
            self._inbound_overloads += 1
        else:
            with self._lock:
                self._inbound_overloads += 1

    def publish_command_outcome(self, outcome: CommandHandled) -> None:
        """Publish a synchronous command result into the ordered runtime stream."""

        if outcome.command_id is None:
            self._mailbox.publish(
                outcome,
                origin=EventOrigin.USER,
                traffic=TrafficClass.NORMAL,
                connection_epoch=self.connection_epoch,
            )
        else:
            published = self._mailbox.publish_command_terminal(
                outcome,
                origin=EventOrigin.USER,
                connection_epoch=self.connection_epoch,
            )
            with self._lock:
                if published:
                    self._command_outcomes += 1
                else:
                    self._stale_outcomes += 1

    def _publish_connection(self, state: str, connection_epoch: int) -> None:
        lost = state == "lost"
        with self._lock:
            if self._closed:
                return
            if state == "replaced":
                self._connection_epoch = connection_epoch
                self._reconnect_epoch = connection_epoch
                self._connection_phase = ConnectionPhase.REPLAYING
                self._candidate_events.clear()
                return
            was_ready = self._connection_phase is ConnectionPhase.READY
            self._connection_phase = ConnectionPhase.LOST
            self._candidate_events.clear()
        if was_ready:
            self._mailbox.publish(
                ConnectionLost(connection_epoch),
                origin=EventOrigin.LIFECYCLE,
                traffic=TrafficClass.LIFECYCLE,
                connection_epoch=connection_epoch,
            )
        if lost:
            self._request_reconnect(connection_epoch)

    def _commit_replacement(self, connection_epoch: int, replay: tuple[dict, ...]) -> bool:
        with self._lock:
            if (
                self._closed
                or self._connection_phase is not ConnectionPhase.REPLAYING
                or connection_epoch != self._connection_epoch
                or self._ipc.disconnected
            ):
                return False
            candidate = tuple(self._candidate_events)
            self._candidate_events.clear()
            self._mailbox.publish(
                ConnectionReplaced(connection_epoch),
                origin=EventOrigin.LIFECYCLE,
                traffic=TrafficClass.LIFECYCLE,
                connection_epoch=connection_epoch,
            )
            for message in replay:
                self._publish_ready_observation(
                    message, connection_epoch, lock_held=True, source="replay-read"
                )
            for message in ({"event": "file-loaded"}, *candidate):
                self._publish_ready_observation(message, connection_epoch, lock_held=True)
            self._mailbox.publish(
                ConnectionReady(connection_epoch),
                origin=EventOrigin.LIFECYCLE,
                traffic=TrafficClass.LIFECYCLE,
                connection_epoch=connection_epoch,
            )
            self._connection_phase = ConnectionPhase.READY
            return True

    def _start_pending_reconnect(self) -> None:
        with self._lock:
            epoch = self._reconnect_epoch
        if epoch is not None:
            self._request_reconnect(epoch)

    def _request_reconnect(self, connection_epoch: int) -> None:
        with self._lock:
            if self._closed or connection_epoch != self._connection_epoch:
                return
            if not self._ready:
                self._reconnect_epoch = connection_epoch
                return
            if self._reconnect_thread is not None and self._reconnect_thread.is_alive():
                self._reconnect_epoch = connection_epoch
                return
            self._reconnect_epoch = connection_epoch
            self._connection_phase = ConnectionPhase.CONNECTING
            thread = threading.Thread(
                target=self._reconnect,
                name="mpv-reconnect",
                daemon=True,
            )
            self._reconnect_thread = thread
        thread.start()

    def _reconnect(self) -> None:
        if self._ipc.reconnect_once() and self._finish_reconnect():
            return
        self._handle_reconnect_failure()

    def _finish_reconnect(self) -> bool:
        epoch = self.connection_epoch
        replay = self._replay_observers(epoch)
        if replay is None or not self._commit_replacement(epoch, replay):
            return False
        with self._lock:
            self._reconnect_attempt = 0
            pending_epoch = self._reconnect_epoch
            self._reconnect_thread = None
            restart = self._connection_phase is ConnectionPhase.LOST
            if not restart and pending_epoch == epoch:
                self._reconnect_epoch = None
        if restart and pending_epoch is not None:
            self._request_reconnect(pending_epoch)
        return True

    def _handle_reconnect_failure(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._connection_phase = ConnectionPhase.LOST
            self._candidate_events.clear()
            self._reconnect_thread = None
            retry_epoch = self._connection_epoch
            self._reconnect_attempt += 1
            attempt = self._reconnect_attempt
        if self._ipc.reconnects_left <= 0:
            self._request_close(retry_epoch)
            return
        self._schedule_reconnect_retry(retry_epoch, attempt)

    def _schedule_reconnect_retry(self, retry_epoch: int, attempt: int) -> None:
        def retry(completion: EffectFinished) -> None:
            if completion.outcome is EffectOutcome.SUCCEEDED:
                self._request_reconnect(retry_epoch)
            elif completion.outcome is EffectOutcome.REJECTED:
                self._request_close(retry_epoch)

        if not self._correlator.schedule_timer(
            owner=Owner.SESSION,
            identity=ReconnectRetry(retry_epoch, attempt),
            timer="mpv-reconnect",
            due_at=self._clock() + min(0.25, 0.05 * attempt),
            on_finished=retry,
        ):
            self._request_close(retry_epoch)

    def _snapshot_received(self, epoch: int, name: str) -> None:
        # Only the reader knows which changes preceded this property's reply.
        with self._lock:
            if (
                epoch != self._connection_epoch
                or self._connection_phase is not ConnectionPhase.REPLAYING
            ):
                return
            self._candidate_events = [
                event
                for event in self._candidate_events
                if event.get("event") != "property-change" or event.get("name") != name
            ]

    def _replay_observers(self, connection_epoch: int) -> tuple[dict, ...] | None:
        with self._lock:
            names = self._observers
            if (
                self._closed
                or self._connection_phase is not ConnectionPhase.REPLAYING
                or connection_epoch != self._connection_epoch
            ):
                return None
        replay: list[dict] = []
        for observer_id, name in enumerate(names, 1):
            if (
                self._query_evidence.command(
                    self._ipc.command, "observe_property", observer_id, name, epoch=connection_epoch
                ).get("error")
                != "success"
            ):
                return None
            read = partial(
                self._ipc.command,
                on_wire_reply=partial(self._snapshot_received, connection_epoch, name),
            )
            reply = self._query_evidence.command(read, "get_property", name, epoch=connection_epoch)
            error = reply.get("error")
            if name in _OPTIONAL_SNAPSHOTS and error in _ABSENT_PROPERTY_ERRORS:
                data = None
            elif error == "success":
                data = reply.get("data")
            else:
                return None
            replay.append({"event": "property-change", "name": name, "data": data})
        return tuple(replay)

    def _request_close(self, connection_epoch: int) -> None:
        self._mailbox.publish(
            CloseRequested("mpv-disconnected"),
            origin=EventOrigin.LIFECYCLE,
            traffic=TrafficClass.LIFECYCLE,
            connection_epoch=connection_epoch,
        )

    def _publish_terminal(
        self,
        effect: SendMpvCommand,
        outcome: EffectOutcome,
        error: EffectError | None = None,
        *,
        result: object = None,
    ) -> None:
        completion = EffectFinished(
            effect.effect_id,
            effect.owner,
            effect.identity,
            outcome,
            result,
            error,
        )
        if not self._mailbox.publish_terminal(
            completion,
            origin=EventOrigin.MPV,
            connection_epoch=effect.connection_epoch,
        ):
            self._record_stale()

    def _record_stale(self) -> None:
        with self._lock:
            self._stale_outcomes += 1


def install_gateway(ipc: MpvIPC) -> MpvGateway:
    return MpvGateway(ipc, SessionMailbox())


def register_observer_set(ipc, names: tuple[str, ...]) -> dict[str, dict]:
    """Register through the gateway when installed, or through a minimal test/pre-run adapter."""
    register = getattr(ipc, "register_runtime_observers", None)
    if register is not None:
        return register(names)
    replies: dict[str, dict] = {}
    for observer_id, name in enumerate(names, 1):
        ipc.command("observe_property", observer_id, name)
        replies[name] = ipc.command("get_property", name)
    return replies
