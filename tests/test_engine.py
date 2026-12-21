from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from execution_engine import (
    ContainerResult,
    ExecutionEngine,
    ExecutionEnvironment,
    ExecutionProfile,
    SessionStatus,
    WorkspaceManager,
)


class FakeRuntime:
    def __init__(self):
        self.containers = {}
        self.removed = []
        self.closed = False
        self.one_shot_calls = []

    def run_container(self, **kwargs):
        call = dict(kwargs)
        workspace_path = kwargs.get("workspace_path")
        if workspace_path is not None:
            call["workspace_file_content"] = (
                Path(workspace_path) / "app.py"
            ).read_text(encoding="utf-8")
        self.one_shot_calls.append(call)
        return ContainerResult(0, "legacy-ok", "")

    def list_managed_networks(self, *, owner_id):
        return []

    def list_managed_containers(self, *, owner_id=None):
        return [
            SimpleNamespace(id=container_id, labels=entry["labels"])
            for container_id, entry in self.containers.items()
            if owner_id is None or entry["labels"].get("nextcommit.execution_engine.owner_id") == owner_id
        ]

    def create_session_container(self, **kwargs):
        session_id = kwargs["session_id"]
        container_id = f"container-{session_id}"
        self.containers[container_id] = {
            "running": True,
            "labels": {
                "nextcommit.execution_engine.managed": "true",
                "nextcommit.execution_engine.owner_id": kwargs["owner_id"],
                "nextcommit.execution_engine.profile": kwargs["profile"],
                "nextcommit.execution_engine.session_id": session_id,
                "nextcommit.execution_engine.workspace_id": kwargs["workspace_id"],
                "nextcommit.execution_engine.environment": kwargs["environment"],
            },
        }
        return container_id

    def container_is_running(self, container_id):
        return self.containers.get(container_id, {}).get("running", False)

    def inspect_container(self, container_id):
        item = self.containers[container_id]
        return {
            "container_id": container_id,
            "status": "running" if item["running"] else "exited",
            "labels": item["labels"],
            "image_ref": "nextcommit/python-runner:3.14",
        }

    def execute_in_container(self, **kwargs):
        return ContainerResult(0, "3.14.0\n", "")

    def remove_container(self, container_id, timeout=5, expected_owner_id=None):
        self.removed.append(container_id)
        if container_id in self.containers:
            self.containers[container_id]["running"] = False

    def close(self):
        self.closed = True


def _engine(tmp_path: Path):
    source = tmp_path / "submission"
    source.mkdir()
    (source / "app.py").write_text("print('hi')", encoding="utf-8")
    manager = WorkspaceManager(root_dir=tmp_path / "workspaces")
    runtime = FakeRuntime()
    engine = ExecutionEngine(runtime=runtime, workspace_manager=manager)
    return engine, runtime


def test_engine_persistent_session_api_and_inspection(tmp_path):
    engine, runtime = _engine(tmp_path)
    workspace = engine.create_workspace(tmp_path / "submission")
    session = engine.create_session(
        workspace.workspace_id,
        ExecutionEnvironment.PYTHON_314,
        ExecutionProfile.TEST,
    )
    report = engine.execute_in_session(
        session.session_id,
        ["python", "--version"],
    )

    assert report.success is True
    assert report.session_id == session.session_id
    assert report.environment == ExecutionEnvironment.PYTHON_314
    assert report.stdout == "3.14.0\n"

    closed = engine.close_session(session.session_id)
    assert closed.status == SessionStatus.CLOSED
    engine.close_workspace(workspace.workspace_id)
    engine.close()
    assert runtime.closed is True


def test_engine_preserve_sessions_on_graceful_restart(tmp_path):
    engine, runtime = _engine(tmp_path)
    workspace = engine.create_workspace(tmp_path / "submission")
    session = engine.create_session(
        workspace.workspace_id,
        ExecutionEnvironment.PYTHON_314,
    )

    engine.close(preserve_sessions=True)

    assert runtime.closed is True
    assert runtime.removed == []
    assert (tmp_path / "workspaces" / workspace.workspace_id).exists()
    assert session.status == SessionStatus.RUNNING


def test_legacy_execute_keeps_submission_path_as_fourth_positional_argument(tmp_path):
    engine, runtime = _engine(tmp_path)
    source = tmp_path / "submission"
    (source / "app.py").write_text("print('legacy')", encoding="utf-8")

    # Original API: execute(environment, command, profile, submission_path).
    report = engine.execute(
        ExecutionEnvironment.PYTHON_314,
        ["python", "app.py"],
        ExecutionProfile.TEST,
        source,
    )

    assert report.success
    assert report.stdout == "legacy-ok"
    assert len(runtime.one_shot_calls) == 1
    call = runtime.one_shot_calls[0]
    assert call["command"] == ["python", "app.py"]
    assert call["workspace_file_content"] == "print('legacy')"
    assert not call["workspace_path"].exists()  # staged workspace is cleaned after the call
    assert call["owner_id"] == engine._workspace_manager.owner_id
    engine.close()
