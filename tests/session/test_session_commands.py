"""The owner-thread command seam and its transport admission policy."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from util import FakeIPC, bare_gateway

from saitenka.app.config import ReaderOptions
from saitenka.app.runtime import merge_command_handlers
from saitenka.app.session.factory import SessionInfrastructure
from saitenka.app.session.routes import install_session_reactor
from saitenka.app.subtitle_render import NullRenderer
from saitenka.runtime.events import ConnectionLost


def test_command_families_cannot_replace_each_other_at_the_shell() -> None:
    with pytest.raises(ValueError, match="already registered"):
        merge_command_handlers({"same": lambda: None}, {"same": lambda: None})


@pytest.mark.timeout(5)
def test_profile_cycle_from_ipc_waits_for_the_session_thread(make_session):
    from saitenka.app.bindings import PROFILE_CYCLE_MSG
    from saitenka.app.features.mining.mining_controller import MiningSpec
    from saitenka.app.profiles import DEFAULT_PROFILE, resolve_profile

    ipc = FakeIPC()
    reader = make_session(ipc, infrastructure=SessionInfrastructure(renderer=NullRenderer()))
    session = reader.graph.profile
    target = resolve_profile({"profiles": {"fr": {"language": "fr"}}, "active_profile": "fr"})
    owner = threading.get_ident()
    observed = []

    def observe(profile):
        observed.append((threading.get_ident(), profile, session.profile.profile))

    session.configure(
        [DEFAULT_PROFILE, target],
        dependency_builder_for=None,
        mining_spec_for=lambda _, identity: MiningSpec.disabled(identity, "no deck"),
        dict_scoper=observe,
        environment_select=observe,
    )
    with ThreadPoolExecutor(max_workers=1) as worker:
        worker.submit(ipc.emit, {"event": "client-message", "args": [PROFILE_CYCLE_MSG]}).result()
    assert session.profile.profile == DEFAULT_PROFILE and not observed
    reader.pump()
    assert observed == [(owner, target, DEFAULT_PROFILE), (owner, target, target)]
    assert session.profile.profile_index == 1
    assert session.profile.tokenizer.name == target.tokenizer


@pytest.mark.parametrize("transport_lost", [False, True])
@pytest.mark.timeout(5)
def test_the_transport_decides_whether_a_command_runs(
    monkeypatch, transport_lost, make_session
) -> None:
    ipc = FakeIPC()
    gateway = bare_gateway(ipc)
    install_session_reactor(gateway, startup_hint=False)
    reader = make_session(
        ipc,
        infrastructure=SessionInfrastructure(
            renderer=NullRenderer(),
        ),
        options=ReaderOptions().with_overrides(
            prefetch=False,
        ),
    )
    reader.start()
    handled: list[str] = []
    monkeypatch.setattr(
        reader.graph.commands, "handle", lambda command: handled.append(command.name)
    )
    try:
        if transport_lost:
            gateway.publish_session_event(ConnectionLost(0))
        ipc.emit({"event": "client-message", "args": ["saitenka-help"]})
        reader.pump()
        outcomes = gateway.snapshot.command_outcomes
    finally:
        reader.close()
        gateway.close()

    assert handled == ([] if transport_lost else ["saitenka-help"])
    assert outcomes == (1 if transport_lost else 0)
