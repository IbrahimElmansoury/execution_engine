"""Engine-level behaviour: custom environment specs, phases, background processes."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_engine import FakeRuntime as EngineFakeRuntime

from execution_engine import (
    ContainerResult,
    EnvironmentSpec,
    ExecutionEngine,
    ExecutionEnvironment,
    ExecutionProfile,
    ProcessError,
    ReadyCheck,
    SessionError,
    WorkspaceManager,
    builtin_environments,
)


class ScriptedRuntime(EngineFakeRuntime):
    """Engine fake whose exec results come from a queue and are recorded."""

    def __init__(self):
        super().__init__()
        self.results = []
        self.calls = []

    def execute_in_container(self, **kwargs):
        self.calls.append(kwargs)
        if self.results:
            return self.results.pop(0)
        return ContainerResult(0, "", "")


def _engine(tmp_path: Path, environments=None):
    source = tmp_path / "submission"
    source.mkdir()
    (source / "app.py").write_text("print('hi')", encoding="utf-8")
    manager = WorkspaceManager(root_dir=tmp_path / "workspaces")
    runtime = ScriptedRuntime()
    engine = ExecutionEngine(
        runtime=runtime, workspace_manager=manager, environments=environments
    )
    return engine, runtime, source


def _session(engine, source, env=ExecutionEnvironment.PYTHON_314):
    workspace = engine.create_workspace(source)
    return engine.create_session(workspace.workspace_id, env, ExecutionProfile.TEST)


# ------------------------------------------------------- environment specs


def test_custom_spec_without_tools_runs_and_reports_string_environment(tmp_path):
    registry = builtin_environments()
    registry.register(EnvironmentSpec(key="node-22", image_ref="node-image"))
    engine, runtime, source = _engine(tmp_path, registry)
    session = _session(engine, source, "node-22")
    assert session.environment == "node-22"
    report = engine.execute_in_session(session.session_id, ["node", "-v"])
    assert report.environment == "node-22"  # not a builtin enum member
    inspection = engine.inspect_session(session.session_id)
    assert inspection.tools == ()  # spec declares no tools → nothing to probe


def test_builtin_environment_still_reports_enum(tmp_path):
    engine, _runtime, source = _engine(tmp_path)
    session = _session(engine, source)
    report = engine.execute_in_session(session.session_id, ["python", "-V"])
    assert report.environment is ExecutionEnvironment.PYTHON_314


def test_unknown_environment_is_rejected(tmp_path):
    engine, _runtime, source = _engine(tmp_path)
    workspace = engine.create_workspace(source)
    with pytest.raises(ValueError):
        engine.create_session(workspace.workspace_id, "does-not-exist")
    with pytest.raises(ValueError):
        engine.shared_cache_path("does-not-exist", "m2")


def test_shared_cache_path_is_operator_populated_location(tmp_path):
    engine, _runtime, _source = _engine(tmp_path)
    path = engine.shared_cache_path(ExecutionEnvironment.SPRING_JDK21, "m2")
    assert path.parts[-3:] == ("shared", "spring-jdk21", "m2")


def test_legacy_class_attributes_still_exposed():
    assert ExecutionEngine.IMAGE_REGISTRY[ExecutionEnvironment.PYTHON_314]
    assert ExecutionEngine.TOOL_CATALOG[ExecutionEnvironment.PYTHON_314]


# ----------------------------------------------------------------- phases


def test_lock_network_passes_through_and_requires_open_engine(tmp_path):
    engine, _runtime, source = _engine(tmp_path)
    session = _session(engine, source)
    with pytest.raises(SessionError):  # session was not created with a setup phase
        engine.lock_network(session.session_id)
    engine.close()
    with pytest.raises(RuntimeError, match="closed"):
        engine.lock_network(session.session_id)


# ------------------------------------------------------------- processes


def test_start_process_passes_user_data_only_as_positional_arguments(tmp_path):
    engine, runtime, source = _engine(tmp_path)
    session = _session(engine, source)
    runtime.results = [
        ContainerResult(1, "", ""),  # status: not running yet
        ContainerResult(0, "", ""),  # start script
        ContainerResult(0, "", ""),  # status: running
    ]
    status = engine.start_process(
        session.session_id,
        "api",
        ["uvicorn", "app:app", "--port", "8000"],
        environment={"PORT": "8000"},
    )
    assert status.running is True and status.name == "api"
    start_call = runtime.calls[1]
    cmd = start_call["command"]
    assert cmd[:2] == ["sh", "-c"]
    assert cmd[-6:] == ["nextcommit-proc", "api", "uvicorn", "app:app", "--port", "8000"]
    assert "uvicorn" not in cmd[2] and "api" not in cmd[2].replace("nextcommit", "")  # script is static
    assert start_call["environment"] == {"PORT": "8000"}


def test_start_process_rejects_duplicates_bad_names_and_failed_start(tmp_path):
    engine, runtime, source = _engine(tmp_path)
    session = _session(engine, source)
    for bad in ("", "Api", "a b", "../x", "1api", "a;rm", "x" * 40):
        with pytest.raises(ValueError):
            engine.start_process(session.session_id, bad, ["true"])
    assert runtime.calls == []  # nothing reached the container

    runtime.results = [ContainerResult(0, "", "")]  # status says: running
    with pytest.raises(ProcessError, match="already running"):
        engine.start_process(session.session_id, "api", ["true"])

    runtime.results = [ContainerResult(1, "", ""), ContainerResult(1, "", "boom")]
    with pytest.raises(ProcessError, match="boom"):
        engine.start_process(session.session_id, "api", ["true"])


def test_stop_process_and_logs(tmp_path):
    engine, runtime, source = _engine(tmp_path)
    session = _session(engine, source)
    runtime.results = [ContainerResult(0, "", ""), ContainerResult(1, "", "")]
    status = engine.stop_process(session.session_id, "api")
    assert status.running is False
    assert "kill" in runtime.calls[0]["command"][2]

    runtime.results = [ContainerResult(0, "line1\nline2\n", "")]
    assert engine.process_logs(session.session_id, "api", tail_bytes=100) == "line1\nline2\n"
    assert runtime.calls[-1]["command"][-2:] == ["api", "100"]
    for bad in (0, -1, 2_000_000, True, "5"):
        with pytest.raises(ValueError):
            engine.process_logs(session.session_id, "api", tail_bytes=bad)


def test_wait_until_ready_succeeds_after_retries(tmp_path):
    engine, runtime, source = _engine(tmp_path)
    session = _session(engine, source)
    runtime.results = [ContainerResult(1, "", ""), ContainerResult(1, "", ""), ContainerResult(0, "", "")]
    engine.wait_until_ready(
        session.session_id, ReadyCheck(("true",), timeout_seconds=5, interval_seconds=0.01)
    )
    assert len(runtime.calls) == 3


def test_wait_until_ready_times_out(tmp_path):
    engine, runtime, source = _engine(tmp_path)
    session = _session(engine, source)

    runtime.results = [ContainerResult(1, "", "")] * 500
    with pytest.raises(ProcessError, match="Not ready"):
        engine.wait_until_ready(
            session.session_id, ReadyCheck(("false",), timeout_seconds=0.05, interval_seconds=0.01)
        )


def test_wait_until_ready_fails_fast_when_process_died_and_shows_logs(tmp_path):
    engine, runtime, source = _engine(tmp_path)
    session = _session(engine, source)
    runtime.results = [
        ContainerResult(1, "", ""),  # probe fails
        ContainerResult(1, "", ""),  # process status: dead
        ContainerResult(0, "Traceback: ImportError\n", ""),  # logs
    ]
    with pytest.raises(ProcessError, match="ImportError"):
        engine.wait_until_ready(
            session.session_id,
            ReadyCheck(("curl", "-f", "http://localhost:8000"), timeout_seconds=30, interval_seconds=0.01),
            process="api",
        )
    assert len(runtime.calls) == 3  # did not wait out the 30 s timeout
    with pytest.raises(ValueError):
        engine.wait_until_ready(session.session_id, ("true",))  # type: ignore[arg-type]
