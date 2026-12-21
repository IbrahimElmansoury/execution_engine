"""Session behaviour that depends on an EnvironmentSpec: phases, services, caches."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from test_sessions import FakeRuntime

from execution_engine import (
    CacheScope,
    CacheSpec,
    EnvironmentRegistry,
    EnvironmentSpec,
    ExecutionProfile,
    ReadyCheck,
    ServiceSpec,
    SessionError,
    SessionPhase,
    SessionStatus,
    WorkspaceManager,
)
from execution_engine.policies import DEFAULT_SESSION_POLICIES
from execution_engine.sessions import RuntimeSessionManager

SETUP_POLICY = replace(
    DEFAULT_SESSION_POLICIES[ExecutionProfile.BUILD], setup_network_enabled=True
)


def _build(tmp_path: Path, runtime: FakeRuntime, spec: EnvironmentSpec, **manager_kwargs):
    source = tmp_path / "submission"
    source.mkdir(exist_ok=True)
    (source / "main.py").write_text("print('hi')", encoding="utf-8")
    workspace_manager = WorkspaceManager(root_dir=tmp_path / "workspaces", **manager_kwargs)
    workspace = workspace_manager.create_workspace(source)

    def make_manager():
        return RuntimeSessionManager(
            runtime=runtime,
            workspace_manager=workspace_manager,
            environments=EnvironmentRegistry([spec]),
            default_session_policies=DEFAULT_SESSION_POLICIES,
        )

    return workspace_manager, workspace, make_manager


def _spec(**overrides) -> EnvironmentSpec:
    values = dict(
        key="web",
        image_ref="python-image",
        env={"STATIC": "1"},
        setup_env={"HTTPS_PROXY": "http://proxy.internal:3128"},
    )
    values.update(overrides)
    return EnvironmentSpec(**values)


# ---------------------------------------------------------------- phases


def test_setup_session_starts_with_egress_and_locks_in_place(tmp_path):
    runtime = FakeRuntime()
    _wm, workspace, make_manager = _build(tmp_path, runtime, _spec())
    manager = make_manager()
    session = manager.create_session(
        workspace_id=workspace.workspace_id,
        environment="web",
        profile=ExecutionProfile.BUILD,
        session_policy=SETUP_POLICY,
    )
    assert session.phase is SessionPhase.SETUP
    assert session.network_host == f"nextcommit-exec-{session.session_id[:12]}"
    created = runtime.created_kwargs[-1]
    internal = f"nextcommit-net-{session.session_id[:12]}-internal"
    egress = f"nextcommit-net-{session.session_id[:12]}-egress"
    assert created["network"] == internal
    assert created["extra_environment"]["STATIC"] == "1"
    assert runtime.networks[internal]["internal"] is True
    assert runtime.networks[egress]["internal"] is False
    assert runtime.container_networks(session.container_id) == tuple(sorted([internal, egress]))

    # setup_env is applied per command, only during the setup phase
    manager.execute(
        session_id=session.session_id,
        command=["pip", "install", "x"],
        command_policy=_policy(),
        environment={"EXTRA": "1"},
    )
    assert runtime.last_exec["environment"] == {
        "HTTPS_PROXY": "http://proxy.internal:3128",
        "EXTRA": "1",
    }

    locked = manager.lock_network(session.session_id)
    assert locked.phase is SessionPhase.RUN
    assert runtime.container_networks(session.container_id) == (internal,)
    assert egress not in runtime.networks  # outbound network removed

    manager.execute(
        session_id=session.session_id, command=["pytest"], command_policy=_policy()
    )
    assert runtime.last_exec["environment"] is None  # no setup_env after the lock

    with pytest.raises(SessionError, match="setup phase"):
        manager.lock_network(session.session_id)


def test_locked_phase_and_resources_survive_manager_restart(tmp_path):
    runtime = FakeRuntime()
    _wm, workspace, make_manager = _build(tmp_path, runtime, _spec())
    manager = make_manager()
    session = manager.create_session(
        workspace_id=workspace.workspace_id,
        environment="web",
        profile=ExecutionProfile.BUILD,
        session_policy=SETUP_POLICY,
    )
    reopened = make_manager()  # recover_sessions runs in the constructor
    assert reopened.get_session(session.session_id).phase is SessionPhase.SETUP
    reopened.lock_network(session.session_id)
    again = make_manager()
    info = again.get_session(session.session_id)
    assert info.phase is SessionPhase.RUN
    assert info.status is SessionStatus.RUNNING
    assert any(n.endswith("-internal") for n in runtime.networks)  # kept for a live session


@pytest.mark.parametrize("mode", ["disconnect_error", "still_attached"])
def test_lock_network_fails_closed(tmp_path, mode):
    runtime = FakeRuntime()
    _wm, workspace, make_manager = _build(tmp_path, runtime, _spec())
    manager = make_manager()
    session = manager.create_session(
        workspace_id=workspace.workspace_id,
        environment="web",
        profile=ExecutionProfile.BUILD,
        session_policy=SETUP_POLICY,
    )
    if mode == "disconnect_error":
        runtime.fail_disconnect = True
    else:
        runtime.leave_egress_attached = True
    with pytest.raises(SessionError):
        manager.lock_network(session.session_id)
    info = manager.get_session(session.session_id)
    assert info.status is SessionStatus.FAILED
    assert runtime.networks == {}  # nothing left behind
    assert session.container_id in runtime.removed


def test_lock_network_rejects_sessions_without_setup_phase(tmp_path):
    runtime = FakeRuntime()
    _wm, workspace, make_manager = _build(tmp_path, runtime, _spec())
    manager = make_manager()
    session = manager.create_session(
        workspace_id=workspace.workspace_id, environment="web", profile=ExecutionProfile.TEST
    )
    assert session.phase is SessionPhase.RUN and session.network_host is None
    assert runtime.created_kwargs[-1]["network"] is None  # legacy path: network_disabled
    with pytest.raises(SessionError):
        manager.lock_network(session.session_id)


# -------------------------------------------------------------- services


def _db_spec(**service_overrides) -> EnvironmentSpec:
    db = ServiceSpec(
        name="db",
        image_ref="postgres:16",
        ready=ReadyCheck(("pg_isready",), timeout_seconds=5, interval_seconds=0.01),
        **service_overrides,
    )
    return _spec(env={"DB_HOST": "{service:db}"}, setup_env={}, services=(db,))


def test_service_sidecar_is_created_waited_for_and_torn_down(tmp_path):
    runtime = FakeRuntime()
    runtime.ready_codes = [1, 1, 0]
    _wm, workspace, make_manager = _build(tmp_path, runtime, _db_spec())
    manager = make_manager()
    session = manager.create_session(
        workspace_id=workspace.workspace_id, environment="web", profile=ExecutionProfile.TEST
    )
    sid = session.session_id
    internal = f"nextcommit-net-{sid[:12]}-internal"
    assert session.services == ("db",)
    assert runtime.service_kwargs[0]["network"] == internal
    assert runtime.created_kwargs[-1]["network"] == internal
    assert runtime.created_kwargs[-1]["extra_environment"]["DB_HOST"] == f"nextcommit-exec-{sid[:12]}-db"
    assert runtime.created_kwargs[-1]["extra_environment"]["NEXTCOMMIT_SESSION_HOST"] == (
        f"nextcommit-exec-{sid[:12]}"
    )
    assert runtime.ready_codes == []  # all three probes were consumed

    manager.close_session(sid)
    assert f"service-{sid}-db" in runtime.removed
    assert runtime.networks == {}


def test_service_that_never_becomes_ready_rolls_everything_back(tmp_path):
    runtime = FakeRuntime()
    runtime.ready_codes = [1] * 1000
    spec = _db_spec()
    spec = replace(
        spec,
        services=(replace(spec.services[0], ready=ReadyCheck(("false",), timeout_seconds=0.05, interval_seconds=0.01)),),
    )
    _wm, workspace, make_manager = _build(tmp_path, runtime, spec)
    manager = make_manager()
    with pytest.raises(SessionError, match="not ready"):
        manager.create_session(
            workspace_id=workspace.workspace_id, environment="web", profile=ExecutionProfile.TEST
        )
    assert runtime.networks == {}
    assert runtime.created_kwargs == []  # the main container was never started
    assert any(r.startswith("service-") for r in runtime.removed)
    assert manager.list_sessions() == ()
    # the workspace is not stuck in "provisioning"
    runtime.ready_codes = [0]
    manager.create_session(
        workspace_id=workspace.workspace_id, environment="web", profile=ExecutionProfile.TEST
    )


def test_services_and_networks_survive_restart_and_orphans_are_swept(tmp_path):
    runtime = FakeRuntime()
    _wm, workspace, make_manager = _build(tmp_path, runtime, _db_spec())
    manager = make_manager()
    session = manager.create_session(
        workspace_id=workspace.workspace_id, environment="web", profile=ExecutionProfile.TEST
    )
    # an orphan network from a crashed provisioning attempt
    orphan = "nextcommit-net-" + "f" * 12 + "-internal"
    runtime.create_network(name=orphan, internal=True, session_id="f" * 32, owner_id=_wm.owner_id)

    reopened = make_manager()
    assert reopened.get_session(session.session_id).status is SessionStatus.RUNNING
    assert orphan not in runtime.networks
    assert f"service-{session.session_id}-db" not in runtime.removed  # not treated as orphan
    assert any(n.endswith("-internal") for n in runtime.networks)


def test_session_fails_recovery_when_its_service_died(tmp_path):
    runtime = FakeRuntime()
    _wm, workspace, make_manager = _build(tmp_path, runtime, _db_spec())
    session = make_manager().create_session(
        workspace_id=workspace.workspace_id, environment="web", profile=ExecutionProfile.TEST
    )
    runtime.containers[f"service-{session.session_id}-db"]["running"] = False
    reopened = make_manager()
    assert reopened.get_session(session.session_id).status is SessionStatus.FAILED
    assert runtime.networks == {}


# ---------------------------------------------------------------- caches


def test_cache_mounts_are_scoped_and_removed_with_the_workspace(tmp_path):
    runtime = FakeRuntime()
    spec = _spec(
        setup_env={},
        caches=(CacheSpec("m2"), CacheSpec("seed", CacheScope.SHARED_READONLY)),
    )
    wm, workspace, make_manager = _build(tmp_path, runtime, spec)
    session = make_manager().create_session(
        workspace_id=workspace.workspace_id, environment="web", profile=ExecutionProfile.TEST
    )
    volumes = runtime.created_kwargs[-1]["extra_volumes"]
    private = wm.workspace_cache_path(workspace.workspace_id, "m2")
    shared = wm.shared_cache_path("web", "seed")
    assert volumes[str(private)] == {"bind": "/cache/m2", "mode": "rw"}
    assert volumes[str(shared)] == {"bind": "/cache/seed", "mode": "ro"}
    assert private.is_dir() and oct(private.stat().st_mode & 0o777) == "0o700"
    assert session.session_id

    wm.close_workspace(workspace.workspace_id)
    assert not private.exists() and shared.exists()  # shared caches outlive workspaces


def test_cache_over_quota_terminates_the_session(tmp_path):
    runtime = FakeRuntime()
    spec = _spec(setup_env={}, caches=(CacheSpec("m2"),))
    wm, workspace, make_manager = _build(tmp_path, runtime, spec, max_cache_bytes=100)
    manager = make_manager()
    session = manager.create_session(
        workspace_id=workspace.workspace_id, environment="web", profile=ExecutionProfile.TEST
    )
    (wm.workspace_cache_path(workspace.workspace_id, "m2") / "big.jar").write_bytes(b"x" * 500)
    with pytest.raises(Exception, match="cache size"):
        manager.execute(
            session_id=session.session_id, command=["mvn", "package"], command_policy=_policy()
        )
    assert manager.get_session(session.session_id).status is SessionStatus.FAILED


def test_orphan_workspace_cache_is_removed_on_startup(tmp_path):
    root = tmp_path / "workspaces"
    wm = WorkspaceManager(root_dir=root)
    leftover = wm.workspace_cache_path("a" * 32, "m2")
    assert leftover.exists()
    WorkspaceManager(root_dir=root)  # restart: workspace "aaaa..." has no metadata
    assert not leftover.exists()


def _policy():
    from execution_engine import CommandPolicy

    return CommandPolicy(timeout_seconds=5)
