"""Real-Docker smoke test for a persistent execution session."""

from __future__ import annotations

import argparse
from pathlib import Path

from execution_engine import (
    CommandPolicy,
    ExecutionEngine,
    ExecutionEnvironment,
    ExecutionProfile,
    WorkspaceManager,
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("submission", type=Path)
    parser.add_argument(
        "--environment",
        choices=[item.value for item in ExecutionEnvironment],
        default=ExecutionEnvironment.PYTHON_314.value,
    )
    parser.add_argument(
        "--workspace-root",
        type=Path,
        default=Path("/tmp") / f"nextcommit-smoke-workspaces-{__import__('os').getuid()}",
    )
    args = parser.parse_args()

    workspace_manager = WorkspaceManager(root_dir=args.workspace_root)
    engine = ExecutionEngine(workspace_manager=workspace_manager)
    workspace = None
    session = None
    try:
        workspace = engine.create_workspace(args.submission)
        session = engine.create_session(
            workspace_id=workspace.workspace_id,
            environment=args.environment,
            profile=ExecutionProfile.TEST,
        )

        version_command = (
            ["python", "--version"]
            if args.environment == ExecutionEnvironment.PYTHON_314.value
            else ["java", "--version"]
        )
        for command in (version_command, ["pwd"]):
            report = engine.execute_in_session(
                session.session_id,
                list(command),
                command_policy=CommandPolicy(timeout_seconds=15, max_output_bytes=64_000),
            )
            print(f"$ {command}")
            print(report.stdout, end="")
            if report.stderr:
                print(report.stderr, end="")
            print(
                f"exit={report.exit_code} timed_out={report.timed_out} "
                f"truncated={report.output_truncated}"
            )
            if not report.success:
                return 1

        return 0
    finally:
        if session is not None:
            try:
                engine.close_session(session.session_id)
            except Exception:
                print(f"WARNING: could not close session {session.session_id}")
        if workspace is not None:
            try:
                engine.close_workspace(workspace.workspace_id)
            except Exception:
                print(f"WARNING: could not close workspace {workspace.workspace_id}")
        engine.close()


if __name__ == "__main__":
    raise SystemExit(main())
