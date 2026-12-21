from __future__ import annotations

from pathlib import Path
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Event, Thread
from time import monotonic
from types import SimpleNamespace

import pytest

from execution_engine.docker_runtime import ContainerResult, DockerRuntimeError
from execution_engine.policies import (
    CommandPolicy,
    DEFAULT_SESSION_POLICIES,
    ExecutionProfile,
    SessionPolicy,
)
from execution_engine.sessions import (
    RuntimeSessionManager,
    SessionError,
    SessionStatus,
    SessionUnavailableError,
)
from execution_engine.workspace import WorkspaceManager


class FakeRuntime:
    def __init__(self):
        self.containers = {}
        self.removed = []
        self.last_exec = None
        self.next_result = ContainerResult(0, "ok", "")
        self.raise_inspect = False
        self.workspace_path = None
        self.create_file_after_exec = None
        self.execute_started = Event()
        self.execute_release = Event()
        self.block_execution = False
        self.networks = {}  # name -> {"internal": bool, "labels": dict}
        self.container_networks_map = {}  # container id -> set of network names
        self.created_kwargs = []
        self.service_kwargs = []
        self.ready_codes = []  # exit codes returned by successive run_check calls
        self.fail_disconnect = False
        self.leave_egress_attached = False

    # --- networks / services -------------------------------------------------
    def create_network(self, *, name, internal, session_id, owner_id):
        self.networks[name] = {
            "internal": internal,
            "labels": {
                "nextcommit.execution_engine.managed": "true",
                "nextcommit.execution_engine.owner_id": owner_id,
                "nextcommit.execution_engine.session_id": session_id,
            },
        }
        return name

    def list_managed_networks(self, *, owner_id):
        return [
            SimpleNamespace(name=name, attrs={"Labels": item["labels"]})
            for name, item in self.networks.items()
            if item["labels"]["nextcommit.execution_engine.owner_id"] == owner_id
        ]

    def remove_network(self, name, expected_owner_id=None):
        self.networks.pop(name, None)

    def connect_network(self, container_id, network):
        self.container_networks_map.setdefault(container_id, set()).add(network)

    def disconnect_network(self, container_id, network):
        if self.fail_disconnect:
            raise DockerRuntimeError("disconnect failed")
        if self.leave_egress_attached:
            return
        self.container_networks_map.get(container_id, set()).discard(network)

    def container_networks(self, container_id):
        return tuple(sorted(self.container_networks_map.get(container_id, set())))

    def create_service_container(self, *, spec, session_id, owner_id, network, environment=None):
        self.service_kwargs.append({"spec": spec, "network": network})
        container_id = f"service-{session_id}-{spec.name}"
        self.containers[container_id] = {
            "running": True,
            "labels": {
                "nextcommit.execution_engine.managed": "true",
                "nextcommit.execution_engine.owner_id": owner_id,
                "nextcommit.execution_engine.session_id": session_id,
                "nextcommit.execution_engine.kind": "service",
            },
        }
        self.container_networks_map[container_id] = {network}
        return container_id

    def run_check(self, container_id, command, *, timeout_seconds, workdir=None):
        if self.ready_codes:
            return self.ready_codes.pop(0)
        return 0

    def create_session_container(self, **kwargs):
        self.created_kwargs.append(kwargs)
        if kwargs.get("network") is not None:
            self.container_networks_map[f"container-{kwargs['session_id']}"] = {kwargs["network"]}
        self.workspace_path = Path(kwargs["workspace_path"])
        container_id = f"container-{kwargs['session_id']}"
        self.containers[container_id] = {
            "running": True,
            "labels": {
                "nextcommit.execution_engine.session_id": kwargs["session_id"],
                "nextcommit.execution_engine.workspace_id": kwargs["workspace_id"],
                "nextcommit.execution_engine.environment": kwargs["environment"],
                "nextcommit.execution_engine.profile": kwargs["profile"],
                "nextcommit.execution_engine.managed": "true",
                "nextcommit.execution_engine.owner_id": kwargs["owner_id"],
            },
        }
        return container_id

    def container_is_running(self, container_id):
        return self.containers.get(container_id, {}).get("running", False)

    def inspect_container(self, container_id):
        if self.raise_inspect:
            raise DockerRuntimeError("Docker daemon temporarily unavailable")
        item = self.containers[container_id]
        return {
            "container_id": container_id,
            "status": "running" if item["running"] else "exited",
            "labels": item["labels"],
            "image_ref": "python-image",
        }

    def list_managed_containers(self, *, owner_id=None):
        return [
            SimpleNamespace(id=container_id, labels=item["labels"])
            for container_id, item in self.containers.items()
            if owner_id is None or item["labels"].get("nextcommit.execution_engine.owner_id") == owner_id
        ]

    def remove_container(self, container_id, timeout=5, expected_owner_id=None):
        self.removed.append(container_id)
        if container_id in self.containers:
            self.containers[container_id]["running"] = False

    def execute_in_container(self, **kwargs):
        self.last_exec = kwargs
        if self.block_execution:
            self.execute_started.set()
            if not self.execute_release.wait(timeout=5):
                raise RuntimeError("test execution release timed out")
        if self.create_file_after_exec is not None:
            relative_path, content = self.create_file_after_exec
            (self.workspace_path / relative_path).write_text(content, encoding="utf-8")
            self.create_file_after_exec = None
        if self.next_result.timed_out:
            self.containers[kwargs["container_id"]]["running"] = False
        return self.next_result


def _make_manager(tmp_path: Path, runtime: FakeRuntime):
    source = tmp_path / "submission"
    source.mkdir(exist_ok=True)
    (source / "src").mkdir(exist_ok=True)
    (source / "src" / "main.py").write_text("print('hi')", encoding="utf-8")
    workspace_root = tmp_path / "workspaces"
    workspace_manager = WorkspaceManager(root_dir=workspace_root)
    info = workspace_manager.create_workspace(source)
    manager = RuntimeSessionManager(
        runtime=runtime,
        workspace_manager=workspace_manager,
        image_registry={"python-3.14": "python-image"},
        default_session_policies=DEFAULT_SESSION_POLICIES,
    )
    return workspace_root, workspace_manager, info, manager


def test_create_execute_and_close_persistent_session(tmp_path):
    runtime = FakeRuntime()
    _root, _workspaces, workspace, manager = _make_manager(tmp_path, runtime)
    session = manager.create_session(
        workspace_id=workspace.workspace_id,
        environment="python-3.14",
        profile=ExecutionProfile.TEST,
    )
    result = manager.execute(
        session_id=session.session_id,
        command=["python", "--version"],
        command_policy=CommandPolicy(timeout_seconds=5),
        cwd="src",
        environment={"EXPERIMENT": "yes"},
    )

    assert result.stdout == "ok"
    assert runtime.last_exec["workdir"] == "/workspace/src"
    assert runtime.last_exec["environment"] == {"EXPERIMENT": "yes"}
    closed = manager.close_session(session.session_id)
    assert closed.status == SessionStatus.CLOSED
    assert runtime.removed == [session.container_id]


def test_workspace_cannot_have_two_active_sessions(tmp_path):
    runtime = FakeRuntime()
    _root, _workspaces, workspace, manager = _make_manager(tmp_path, runtime)
    manager.create_session(
        workspace_id=workspace.workspace_id,
        environment="python-3.14",
        profile=ExecutionProfile.TEST,
    )
    with pytest.raises(SessionError, match="already has an active"):
        manager.create_session(
            workspace_id=workspace.workspace_id,
            environment="python-3.14",
            profile=ExecutionProfile.TEST,
        )


def test_session_metadata_is_recovered_after_manager_restart(tmp_path):
    runtime = FakeRuntime()
    workspace_root, _workspaces, workspace, first = _make_manager(tmp_path, runtime)
    session = first.create_session(
        workspace_id=workspace.workspace_id,
        environment="python-3.14",
        profile=ExecutionProfile.TEST,
    )

    recovered_workspaces = WorkspaceManager(root_dir=workspace_root)
    second = RuntimeSessionManager(
        runtime=runtime,
        workspace_manager=recovered_workspaces,
        image_registry={"python-3.14": "python-image"},
        default_session_policies=DEFAULT_SESSION_POLICIES,
    )
    recovered = second.get_session(session.session_id)
    assert recovered.status == SessionStatus.RUNNING
    assert recovered.container_id == session.container_id


def test_timeout_invalidates_and_removes_session(tmp_path):
    runtime = FakeRuntime()
    _root, _workspaces, workspace, manager = _make_manager(tmp_path, runtime)
    session = manager.create_session(
        workspace_id=workspace.workspace_id,
        environment="python-3.14",
        profile=ExecutionProfile.TEST,
    )
    runtime.next_result = ContainerResult(124, "", "timed out", True)

    result = manager.execute(
        session_id=session.session_id,
        command=["sleep", "50"],
        command_policy=CommandPolicy(timeout_seconds=0.01),
    )
    assert result.timed_out is True
    assert manager.get_session(session.session_id).status == SessionStatus.TIMED_OUT
    assert session.container_id in runtime.removed
    with pytest.raises(SessionUnavailableError):
        manager.execute(
            session_id=session.session_id,
            command=["echo", "again"],
            command_policy=CommandPolicy(),
        )


def test_cwd_cannot_escape_workspace(tmp_path):
    runtime = FakeRuntime()
    _root, _workspaces, workspace, manager = _make_manager(tmp_path, runtime)
    session = manager.create_session(
        workspace_id=workspace.workspace_id,
        environment="python-3.14",
        profile=ExecutionProfile.TEST,
    )
    with pytest.raises(ValueError, match="inside the workspace"):
        manager.execute(
            session_id=session.session_id,
            command=["pwd"],
            command_policy=CommandPolicy(),
            cwd="../",
        )


def test_active_session_limit_is_enforced(tmp_path):
    runtime = FakeRuntime()
    source = tmp_path / "source-one"
    source.mkdir()
    (source / "one.py").write_text("pass", encoding="utf-8")
    source_two = tmp_path / "source-two"
    source_two.mkdir()
    (source_two / "two.py").write_text("pass", encoding="utf-8")
    workspace_manager = WorkspaceManager(root_dir=tmp_path / "workspaces")
    one = workspace_manager.create_workspace(source)
    two = workspace_manager.create_workspace(source_two)
    manager = RuntimeSessionManager(
        runtime=runtime,
        workspace_manager=workspace_manager,
        image_registry={"python-3.14": "python-image"},
        default_session_policies=DEFAULT_SESSION_POLICIES,
        max_active_sessions=1,
    )
    manager.create_session(
        workspace_id=one.workspace_id,
        environment="python-3.14",
        profile=ExecutionProfile.TEST,
    )

    with pytest.raises(SessionError, match="limit reached"):
        manager.create_session(
            workspace_id=two.workspace_id,
            environment="python-3.14",
            profile=ExecutionProfile.TEST,
        )


def test_idle_session_cleanup_terminates_container(tmp_path):
    import time

    runtime = FakeRuntime()
    _root, _workspaces, workspace, manager = _make_manager(tmp_path, runtime)
    short_policy = SessionPolicy(
        memory_limit="512m",
        nano_cpus=1,
        pids_limit=10,
        idle_timeout_seconds=0.05,
        max_lifetime_seconds=0.2,
    )
    session = manager.create_session(
        workspace_id=workspace.workspace_id,
        environment="python-3.14",
        profile=ExecutionProfile.TEST,
        session_policy=short_policy,
    )
    time.sleep(0.07)

    expired = manager.cleanup_expired_sessions()

    assert len(expired) == 1
    assert expired[0].session_id == session.session_id
    assert expired[0].status == SessionStatus.EXPIRED
    assert session.container_id in runtime.removed


def test_unexpected_container_exit_is_marked_failed(tmp_path):
    runtime = FakeRuntime()
    _root, _workspaces, workspace, manager = _make_manager(tmp_path, runtime)
    session = manager.create_session(
        workspace_id=workspace.workspace_id,
        environment="python-3.14",
        profile=ExecutionProfile.TEST,
    )
    runtime.containers[session.container_id]["running"] = False

    manager.cleanup_expired_sessions()

    assert manager.get_session(session.session_id).status == SessionStatus.FAILED


def test_recovery_preserves_records_when_docker_is_temporarily_unavailable(tmp_path):
    runtime = FakeRuntime()
    workspace_root, _workspaces, workspace, first = _make_manager(tmp_path, runtime)
    session = first.create_session(
        workspace_id=workspace.workspace_id,
        environment="python-3.14",
        profile=ExecutionProfile.TEST,
    )

    runtime.raise_inspect = True
    recovered_workspaces = WorkspaceManager(root_dir=workspace_root)
    second = RuntimeSessionManager(
        runtime=runtime,
        workspace_manager=recovered_workspaces,
        image_registry={"python-3.14": "python-image"},
        default_session_policies=DEFAULT_SESSION_POLICIES,
    )
    assert second.get_session(session.session_id).status == SessionStatus.RUNNING

    runtime.raise_inspect = False
    recovered = second.recover_sessions()
    assert recovered[0].session_id == session.session_id


def test_recovery_terminates_session_if_service_restarted_during_command(tmp_path):
    runtime = FakeRuntime()
    workspace_root, _workspaces, workspace, first = _make_manager(tmp_path, runtime)
    session = first.create_session(
        workspace_id=workspace.workspace_id,
        environment="python-3.14",
        profile=ExecutionProfile.TEST,
    )

    # Simulate a worker crash after persisting the command-start marker.
    record = first._sessions[session.session_id]
    record.command_in_progress = True
    first._persist(record)

    recovered_workspaces = WorkspaceManager(root_dir=workspace_root)
    second = RuntimeSessionManager(
        runtime=runtime,
        workspace_manager=recovered_workspaces,
        image_registry={"python-3.14": "python-image"},
        default_session_policies=DEFAULT_SESSION_POLICIES,
    )

    recovered = second.get_session(session.session_id)
    assert recovered.status == SessionStatus.FAILED
    assert "restarted while a command was in progress" in recovered.failure_reason
    assert session.container_id in runtime.removed


def test_terminal_session_cleanup_is_retried_by_janitor(tmp_path):
    runtime = FakeRuntime()
    _root, _workspaces, workspace, manager = _make_manager(tmp_path, runtime)
    session = manager.create_session(
        workspace_id=workspace.workspace_id,
        environment="python-3.14",
        profile=ExecutionProfile.TEST,
    )
    record = manager._sessions[session.session_id]
    record.info = replace(
        record.info,
        status=SessionStatus.FAILED,
        failure_reason="previous cleanup failed",
    )
    manager._persist(record)
    runtime.removed.clear()

    manager.cleanup_expired_sessions()

    assert session.container_id in runtime.removed


def test_post_command_file_count_limit_terminates_session(tmp_path):
    runtime = FakeRuntime()
    source = tmp_path / "submission"
    source.mkdir()
    (source / "main.py").write_text("pass", encoding="utf-8")
    workspace_manager = WorkspaceManager(
        root_dir=tmp_path / "workspaces",
        max_files=1,
    )
    workspace = workspace_manager.create_workspace(source)
    manager = RuntimeSessionManager(
        runtime=runtime,
        workspace_manager=workspace_manager,
        image_registry={"python-3.14": "python-image"},
        default_session_policies=DEFAULT_SESSION_POLICIES,
    )
    session = manager.create_session(
        workspace_id=workspace.workspace_id,
        environment="python-3.14",
        profile=ExecutionProfile.TEST,
    )
    runtime.create_file_after_exec = ("extra.txt", "too many")

    with pytest.raises(SessionUnavailableError, match="file count"):
        manager.execute(
            session_id=session.session_id,
            command=["python", "-c", "pass"],
            command_policy=CommandPolicy(),
        )

    assert manager.get_session(session.session_id).status == SessionStatus.FAILED
    assert session.container_id in runtime.removed


def test_command_timeout_is_capped_by_remaining_session_lifetime(tmp_path):
    import time

    runtime = FakeRuntime()
    _root, _workspaces, workspace, manager = _make_manager(tmp_path, runtime)
    short_policy = SessionPolicy(
        memory_limit="512m",
        nano_cpus=1,
        pids_limit=10,
        idle_timeout_seconds=0.9,
        max_lifetime_seconds=1.0,
    )
    session = manager.create_session(
        workspace_id=workspace.workspace_id,
        environment="python-3.14",
        profile=ExecutionProfile.TEST,
        session_policy=short_policy,
    )
    record = manager._sessions[session.session_id]
    record.info = replace(
        record.info,
        created_at=(datetime.now(timezone.utc) - timedelta(seconds=0.35)).isoformat(),
    )
    manager._persist(record)
    runtime.next_result = ContainerResult(124, "", "timed out", True)

    result = manager.execute(
        session_id=session.session_id,
        command=["sleep", "10"],
        command_policy=CommandPolicy(timeout_seconds=10),
    )

    assert runtime.last_exec["policy"].timeout_seconds < 1.0
    assert result.timed_out is True
    assert manager.get_session(session.session_id).status == SessionStatus.EXPIRED


def test_janitor_does_not_block_behind_running_command(tmp_path):
    runtime = FakeRuntime()
    runtime.block_execution = True
    _root, _workspaces, workspace, manager = _make_manager(tmp_path, runtime)
    session = manager.create_session(
        workspace_id=workspace.workspace_id,
        environment="python-3.14",
        profile=ExecutionProfile.TEST,
    )
    errors = []

    def execute_command():
        try:
            manager.execute(
                session_id=session.session_id,
                command=["python", "-c", "pass"],
                command_policy=CommandPolicy(timeout_seconds=5),
            )
        except Exception as exc:  # pragma: no cover - asserted below if reached
            errors.append(exc)

    thread = Thread(target=execute_command, daemon=True)
    thread.start()
    assert runtime.execute_started.wait(timeout=1)

    started = monotonic()
    manager.cleanup_expired_sessions()
    elapsed = monotonic() - started

    runtime.execute_release.set()
    thread.join(timeout=2)

    assert elapsed < 0.25
    assert not thread.is_alive()
    assert errors == []
    assert manager.get_session(session.session_id).status == SessionStatus.RUNNING


def test_prune_terminal_sessions_removes_metadata_but_preserves_workspace(tmp_path):
    runtime = FakeRuntime()
    _root, workspaces, workspace, manager = _make_manager(tmp_path, runtime)
    session = manager.create_session(
        workspace_id=workspace.workspace_id,
        environment="python-3.14",
        profile=ExecutionProfile.TEST,
    )
    record = manager._sessions[session.session_id]
    record.info = replace(
        record.info,
        status=SessionStatus.CLOSED,
        last_activity_at=(datetime.now(timezone.utc) - timedelta(days=10)).isoformat(),
    )
    manager._persist(record)
    metadata_path = manager._metadata_path(session.session_id)

    pruned = manager.prune_terminal_sessions(retention_seconds=7 * 24 * 60 * 60)

    assert pruned == (session.session_id,)
    assert not metadata_path.exists()
    assert session.session_id not in manager._sessions
    assert workspaces.get_workspace(workspace.workspace_id).workspace_id == workspace.workspace_id
    assert session.container_id in runtime.removed
