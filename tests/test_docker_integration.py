"""Opt-in real Docker test; run with NEXTCOMMIT_RUN_DOCKER_INTEGRATION=1."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from execution_engine import (
    CommandPolicy,
    DockerRuntime,
    ExecutionEngine,
    ExecutionEnvironment,
    ExecutionProfile,
    WorkspaceManager,
)


@pytest.mark.docker_integration
@pytest.mark.skipif(
    os.getenv("NEXTCOMMIT_RUN_DOCKER_INTEGRATION") != "1",
    reason="Set NEXTCOMMIT_RUN_DOCKER_INTEGRATION=1 to run against a real Docker daemon.",
)
def test_persistent_container_keeps_tmpfs_and_workspace_state(tmp_path: Path):
    try:
        runtime = DockerRuntime()
    except Exception as exc:
        pytest.skip(f"Docker daemon is unavailable: {exc}")
    engine = None
    try:
        try:
            if not runtime.ping():
                pytest.skip("Docker daemon is unavailable.")
        except Exception as exc:
            pytest.skip(f"Docker daemon is unavailable: {exc}")
        if not runtime.image_exists("nextcommit/python-runner:3.14"):
            pytest.skip("Build nextcommit/python-runner:3.14 before this test.")

        source = tmp_path / "submission"
        source.mkdir()
        (source / "main.py").write_text("print('hello')\n", encoding="utf-8")
        manager = WorkspaceManager(root_dir=tmp_path / "engine-state")
        engine = ExecutionEngine(runtime=runtime, workspace_manager=manager)
        workspace = engine.create_workspace(source)
        session = engine.create_session(
            workspace.workspace_id,
            ExecutionEnvironment.PYTHON_314,
            ExecutionProfile.TEST,
        )
        try:
            first = engine.execute_in_session(
                session.session_id,
                [
                    "python",
                    "-c",
                    "from pathlib import Path; Path('/tmp/session-marker').write_text('alive'); Path('/workspace/agent-file.txt').write_text('persisted')",
                ],
                command_policy=CommandPolicy(timeout_seconds=10),
            )
            assert first.success

            second = engine.execute_in_session(
                session.session_id,
                [
                    "python",
                    "-c",
                    "from pathlib import Path; print(Path('/tmp/session-marker').read_text()); print(Path('/workspace/agent-file.txt').read_text())",
                ],
                command_policy=CommandPolicy(timeout_seconds=10),
            )
            assert second.success
            assert "alive" in second.stdout
            assert "persisted" in second.stdout
        finally:
            engine.close_session(session.session_id)
            engine.close_workspace(workspace.workspace_id)
    finally:
        if engine is not None:
            engine.close()
        else:
            runtime.close()


@pytest.mark.docker_integration
@pytest.mark.skipif(
    os.getenv("NEXTCOMMIT_RUN_DOCKER_INTEGRATION") != "1",
    reason="Set NEXTCOMMIT_RUN_DOCKER_INTEGRATION=1 to run against a real Docker daemon.",
)
def test_setup_phase_lock_network_and_background_process(tmp_path: Path):
    """Exercises 0.3.0 features that unit tests can only cover with fakes.

    Needs: a Docker daemon, the nextcommit/python-runner:3.14 image, and
    outbound network access from the setup phase (it connects to a public host).
    """
    from dataclasses import replace

    from execution_engine import DEFAULT_SESSION_POLICIES, ReadyCheck

    try:
        runtime = DockerRuntime()
        if not runtime.ping():
            pytest.skip("Docker daemon is unavailable.")
    except Exception as exc:
        pytest.skip(f"Docker daemon is unavailable: {exc}")
    if not runtime.image_exists("nextcommit/python-runner:3.14"):
        pytest.skip("Build nextcommit/python-runner:3.14 before this test.")

    source = tmp_path / "submission"
    source.mkdir()
    (source / "main.py").write_text("print('hello')\n", encoding="utf-8")
    manager = WorkspaceManager(root_dir=tmp_path / "engine-state")
    engine = ExecutionEngine(runtime=runtime, workspace_manager=manager)
    probe = [
        "python",
        "-c",
        "import socket,sys\n"
        "try:\n"
        "    socket.create_connection(('1.1.1.1', 443), timeout=3).close(); print('online')\n"
        "except OSError:\n"
        "    print('offline')\n",
    ]
    try:
        workspace = engine.create_workspace(source)
        policy = replace(
            DEFAULT_SESSION_POLICIES[ExecutionProfile.BUILD], setup_network_enabled=True
        )
        session = engine.create_session(
            workspace.workspace_id, ExecutionEnvironment.PYTHON_314, ExecutionProfile.BUILD, policy
        )
        try:
            before = engine.execute_in_session(session.session_id, probe)
            assert "online" in before.stdout  # setup phase has outbound access

            engine.lock_network(session.session_id)
            after = engine.execute_in_session(session.session_id, probe)
            assert "offline" in after.stdout  # the point of the whole feature

            status = engine.start_process(
                session.session_id,
                "web",
                ["python", "-m", "http.server", "8000", "--bind", "127.0.0.1"],
            )
            assert status.running
            engine.wait_until_ready(
                session.session_id, ReadyCheck.http(8000, "/"), process="web"
            )
            assert engine.stop_process(session.session_id, "web").running is False
        finally:
            engine.close_session(session.session_id)
            engine.close_workspace(workspace.workspace_id)
    finally:
        engine.close()
