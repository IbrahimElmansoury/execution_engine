"""Public orchestration API for the NextCommit execution engine."""

from __future__ import annotations

import time
from dataclasses import dataclass
from enum import Enum, StrEnum
from pathlib import Path
from uuid import uuid4

from execution_engine.docker_runtime import DockerRuntime
from execution_engine.policies import (
    CommandPolicy,
    DEFAULT_COMMAND_POLICIES,
    DEFAULT_POLICIES,
    DEFAULT_SESSION_POLICIES,
    ExecutionPolicy,
    ExecutionProfile,
    SessionPolicy,
)
from execution_engine.sessions import (
    ExecutionSessionInfo,
    RuntimeSessionManager,
    SessionStatus,
    SessionUnavailableError,
)
from execution_engine.workspace import WorkspaceInfo, WorkspaceManager, staged_workspace


class ExecutionEnvironment(str, Enum):
    PYTHON_314 = "python-3.14"
    SPRING_JDK21 = "spring-jdk21"


class ToolCategory(StrEnum):
    RUNTIME = "runtime"
    PACKAGE_MANAGER = "package_manager"
    TESTING = "testing"
    BUILD = "build"
    CODE_QUALITY = "code_quality"
    TYPE_CHECKING = "type_checking"
    SECURITY = "security"
    AUTOMATION = "automation"
    PERFORMANCE = "performance"
    DIAGNOSTICS = "diagnostics"


@dataclass(frozen=True, slots=True)
class ToolAvailability:
    name: str
    category: ToolCategory
    available: bool
    path: str | None = None


@dataclass(frozen=True, slots=True)
class EnvironmentInspection:
    environment: ExecutionEnvironment
    image_ref: str
    tools: tuple[ToolAvailability, ...]

    @property
    def available_tools(self) -> tuple[ToolAvailability, ...]:
        return tuple(tool for tool in self.tools if tool.available)


@dataclass(frozen=True, slots=True)
class SessionInspection:
    session: ExecutionSessionInfo
    tools: tuple[ToolAvailability, ...]

    @property
    def available_tools(self) -> tuple[ToolAvailability, ...]:
        return tuple(tool for tool in self.tools if tool.available)

    def to_public_dict(self) -> dict:
        """Serialize inspection without exposing the Docker container ID."""
        return {
            "session": self.session.to_public_dict(),
            "tools": [
                {
                    "name": tool.name,
                    "category": tool.category.value,
                    "available": tool.available,
                    "path": tool.path,
                }
                for tool in self.tools
            ],
        }


@dataclass(frozen=True, slots=True)
class ExecutionReport:
    execution_id: str
    environment: ExecutionEnvironment
    profile: ExecutionProfile
    image_ref: str
    command: tuple[str, ...]
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    duration_seconds: float
    output_truncated: bool = False
    session_id: str | None = None

    @property
    def success(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


class ExecutionEngine:
    """Orchestrate workspaces, isolated Docker sessions and command execution.

    ``execute`` is retained as the original one-shot API. New Agent workflows
    should create one persistent session per workspace and call
    ``execute_in_session`` for subsequent commands.
    """

    IMAGE_REGISTRY = {
        ExecutionEnvironment.PYTHON_314: "nextcommit/python-runner:3.14",
        ExecutionEnvironment.SPRING_JDK21: "nextcommit/spring-runner:jdk21",
    }

    TOOL_CATALOG = {
        ExecutionEnvironment.PYTHON_314: {
            "python": ToolCategory.RUNTIME,
            "pip": ToolCategory.PACKAGE_MANAGER,
            "uv": ToolCategory.PACKAGE_MANAGER,
            "poetry": ToolCategory.PACKAGE_MANAGER,
            "pipenv": ToolCategory.PACKAGE_MANAGER,
            "pdm": ToolCategory.PACKAGE_MANAGER,
            "pytest": ToolCategory.TESTING,
            "coverage": ToolCategory.TESTING,
            "mutmut": ToolCategory.TESTING,
            "ruff": ToolCategory.CODE_QUALITY,
            "flake8": ToolCategory.CODE_QUALITY,
            "pylint": ToolCategory.CODE_QUALITY,
            "mypy": ToolCategory.TYPE_CHECKING,
            "bandit": ToolCategory.SECURITY,
            "tox": ToolCategory.AUTOMATION,
            "nox": ToolCategory.AUTOMATION,
            "locust": ToolCategory.PERFORMANCE,
        },
        ExecutionEnvironment.SPRING_JDK21: {
            "java": ToolCategory.RUNTIME,
            "javac": ToolCategory.RUNTIME,
            "mvn": ToolCategory.BUILD,
            "gradle": ToolCategory.BUILD,
            "jcmd": ToolCategory.DIAGNOSTICS,
            "jstack": ToolCategory.DIAGNOSTICS,
            "jmap": ToolCategory.DIAGNOSTICS,
            "jfr": ToolCategory.DIAGNOSTICS,
        },
    }

    DISCOVERY_COMMAND = """
for tool in "$@"; do
    if tool_path=$(command -v "$tool" 2>/dev/null); then
        printf '%s\\t%s\\n' "$tool" "$tool_path"
    else
        printf '%s\\t\\n' "$tool"
    fi
done
"""

    def __init__(
        self,
        runtime: DockerRuntime | None = None,
        workspace_manager: WorkspaceManager | None = None,
        *,
        max_active_sessions: int = 8,
    ):
        self._runtime = runtime or DockerRuntime()
        self._workspace_manager = workspace_manager or WorkspaceManager()
        self._session_manager = RuntimeSessionManager(
            runtime=self._runtime,
            workspace_manager=self._workspace_manager,
            image_registry=self.IMAGE_REGISTRY,
            default_session_policies=DEFAULT_SESSION_POLICIES,
            max_active_sessions=max_active_sessions,
        )
        self._closed = False

    @staticmethod
    def _environment(value: ExecutionEnvironment | str) -> ExecutionEnvironment:
        try:
            return ExecutionEnvironment(value)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"Unsupported execution environment: {value}") from exc

    @staticmethod
    def _profile(value: ExecutionProfile | str) -> ExecutionProfile:
        try:
            return ExecutionProfile(value)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"Unsupported execution profile: {value}") from exc

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("ExecutionEngine is closed.")

    # ------------------------------------------------------------------
    # Workspace operations
    # ------------------------------------------------------------------

    def create_workspace(self, submission_path: str | Path) -> WorkspaceInfo:
        self._ensure_open()
        return self._workspace_manager.create_workspace(submission_path)

    def get_workspace(self, workspace_id: str) -> WorkspaceInfo:
        self._ensure_open()
        return self._workspace_manager.get_workspace(workspace_id)

    def close_workspace(self, workspace_id: str) -> None:
        self._ensure_open()
        self._session_manager.close_workspace_sessions(workspace_id)
        self._workspace_manager.close_workspace(workspace_id)

    # ------------------------------------------------------------------
    # Persistent session operations
    # ------------------------------------------------------------------

    def create_session(
        self,
        workspace_id: str,
        environment: ExecutionEnvironment | str,
        profile: ExecutionProfile | str = ExecutionProfile.TEST,
        session_policy: SessionPolicy | None = None,
    ) -> ExecutionSessionInfo:
        """Create a persistent container attached to an existing workspace."""
        self._ensure_open()
        resolved_environment = self._environment(environment)
        resolved_profile = self._profile(profile)
        return self._session_manager.create_session(
            workspace_id=workspace_id,
            environment=resolved_environment.value,
            profile=resolved_profile,
            session_policy=session_policy,
        )

    def get_session(self, session_id: str) -> ExecutionSessionInfo:
        self._ensure_open()
        return self._session_manager.get_session(session_id)

    def list_sessions(
        self,
        *,
        workspace_id: str | None = None,
    ) -> tuple[ExecutionSessionInfo, ...]:
        self._ensure_open()
        return self._session_manager.list_sessions(workspace_id=workspace_id)

    def close_session(self, session_id: str) -> ExecutionSessionInfo:
        self._ensure_open()
        return self._session_manager.close_session(session_id)

    def execute_in_session(
        self,
        session_id: str,
        command: list[str],
        *,
        command_policy: CommandPolicy | None = None,
        cwd: str = ".",
        environment: dict[str, str] | None = None,
    ) -> ExecutionReport:
        """Execute a command in a persistent session.

        Commands are passed as argv arrays through a fixed, non-interpolating
        wrapper. Shell behavior requires the caller to explicitly invoke a shell.
        A timeout kills and invalidates the complete session container to avoid
        leaving child/background processes running unnoticed.
        """
        self._ensure_open()
        session = self._session_manager.get_session(session_id)
        if session.status != SessionStatus.RUNNING:
            raise SessionUnavailableError(
                f"Execution session is not running (status={session.status.value})."
            )
        policy = command_policy or DEFAULT_COMMAND_POLICIES[session.profile]
        if not isinstance(policy, CommandPolicy):
            raise ValueError("command_policy must be a CommandPolicy.")

        started_at = time.monotonic()
        result = self._session_manager.execute(
            session_id=session_id,
            command=command,
            command_policy=policy,
            cwd=cwd,
            environment=environment,
        )
        duration = time.monotonic() - started_at

        return ExecutionReport(
            execution_id=uuid4().hex,
            environment=self._environment(session.environment),
            profile=session.profile,
            image_ref=session.image_ref,
            command=tuple(command),
            exit_code=result.exit_code,
            stdout=result.stdout,
            stderr=result.stderr,
            timed_out=result.timed_out,
            duration_seconds=round(duration, 3),
            output_truncated=result.output_truncated,
            session_id=session_id,
        )

    def cleanup_expired_sessions(self) -> tuple[ExecutionSessionInfo, ...]:
        """Terminate sessions whose idle or absolute lifetime has elapsed.

        Server applications should call this periodically (typically every
        30-60 seconds) from their own scheduler.
        """
        self._ensure_open()
        return self._session_manager.cleanup_expired_sessions()

    def prune_terminal_sessions(
        self,
        *,
        retention_seconds: float = 604_800,
    ) -> tuple[str, ...]:
        """Prune terminal session records while retaining workspaces."""
        self._ensure_open()
        return self._session_manager.prune_terminal_sessions(
            retention_seconds=retention_seconds
        )

    def recover_sessions(self) -> list[ExecutionSessionInfo]:
        """Retry reattaching persistent sessions after Docker becomes available."""
        self._ensure_open()
        return self._session_manager.recover_sessions()

    # ------------------------------------------------------------------
    # Backwards-compatible one-shot execution
    # ------------------------------------------------------------------

    def execute(
        self,
        environment: ExecutionEnvironment | str,
        command: list[str],
        profile: ExecutionProfile | str = ExecutionProfile.TEST,
        submission_path: str | Path | None = None,
        *,
        workspace_id: str | None = None,
    ) -> ExecutionReport:
        """Execute a single process in a temporary container.

        Existing Engineering MCP operations can continue to use this method.
        New Agent sessions should prefer ``create_session`` plus
        ``execute_in_session``.
        """
        self._ensure_open()
        resolved_environment = self._environment(environment)
        resolved_profile = self._profile(profile)
        if workspace_id is not None and submission_path is not None:
            raise ValueError("Provide workspace_id or submission_path, not both.")
        policy: ExecutionPolicy = DEFAULT_POLICIES[resolved_profile]
        image_ref = self.IMAGE_REGISTRY[resolved_environment]
        started_at = time.monotonic()

        if workspace_id is not None:
            workspace_path = self._workspace_manager.get_workspace_path(workspace_id)
            result = self._runtime.run_container(
                image_ref=image_ref,
                command=command,
                policy=policy,
                workspace_path=workspace_path,
                owner_id=self._workspace_manager.owner_id,
            )
        elif submission_path is not None:
            with staged_workspace(submission_path) as workspace:
                result = self._runtime.run_container(
                    image_ref=image_ref,
                    command=command,
                    policy=policy,
                    workspace_path=workspace,
                    owner_id=self._workspace_manager.owner_id,
                )
        else:
            result = self._runtime.run_container(
                image_ref=image_ref,
                command=command,
                policy=policy,
                owner_id=self._workspace_manager.owner_id,
            )

        return ExecutionReport(
            execution_id=uuid4().hex,
            environment=resolved_environment,
            profile=resolved_profile,
            image_ref=image_ref,
            command=tuple(command),
            exit_code=result.exit_code,
            stdout=result.stdout,
            stderr=result.stderr,
            timed_out=result.timed_out,
            duration_seconds=round(time.monotonic() - started_at, 3),
            output_truncated=result.output_truncated,
        )

    # ------------------------------------------------------------------
    # Runtime inspection
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_discovery_output(stdout: str, catalog: dict) -> tuple[ToolAvailability, ...]:
        discovered: dict[str, str | None] = {}
        for line in stdout.splitlines():
            name, separator, path = line.partition("\t")
            if separator and name:
                discovered[name] = path or None
        return tuple(
            ToolAvailability(
                name=name,
                category=category,
                available=discovered.get(name) is not None,
                path=discovered.get(name),
            )
            for name, category in catalog.items()
        )

    def inspect_environment(
        self,
        environment: ExecutionEnvironment | str,
    ) -> EnvironmentInspection:
        """Inspect tools baked into an image using a one-shot container."""
        resolved_environment = self._environment(environment)
        catalog = self.TOOL_CATALOG[resolved_environment]
        report = self.execute(
            environment=resolved_environment,
            command=[
                "sh",
                "-c",
                self.DISCOVERY_COMMAND,
                "sh",
                *list(catalog),
            ],
            profile=ExecutionProfile.TEST,
        )
        if not report.success:
            raise RuntimeError(f"Environment inspection failed: {report.stderr}")
        return EnvironmentInspection(
            environment=resolved_environment,
            image_ref=self.IMAGE_REGISTRY[resolved_environment],
            tools=self._parse_discovery_output(report.stdout, catalog),
        )

    def inspect_session(self, session_id: str) -> SessionInspection:
        """Inspect tool availability inside the actual persistent session."""
        session = self._session_manager.get_session(session_id)
        if session.status != SessionStatus.RUNNING:
            raise SessionUnavailableError(
                f"Execution session is not running (status={session.status.value})."
            )
        environment = self._environment(session.environment)
        catalog = self.TOOL_CATALOG[environment]
        report = self.execute_in_session(
            session_id,
            ["sh", "-c", self.DISCOVERY_COMMAND, "sh", *list(catalog)],
            command_policy=CommandPolicy(timeout_seconds=20, max_output_bytes=256_000),
        )
        if not report.success:
            raise RuntimeError(f"Session inspection failed: {report.stderr}")
        return SessionInspection(
            session=self._session_manager.get_session(session_id),
            tools=self._parse_discovery_output(report.stdout, catalog),
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def close(self, *, preserve_sessions: bool = False) -> None:
        """Shut down the manager.

        By default, all containers and workspaces are removed. Set
        ``preserve_sessions=True`` for a graceful application restart: the
        Docker containers and persistent workspaces are left intact, their
        metadata remains on disk, and a new Engine instance can recover them.
        """
        if self._closed:
            return
        failure: Exception | None = None

        if not preserve_sessions:
            sessions_closed = False
            try:
                self._session_manager.close_all()
                sessions_closed = True
            except Exception as exc:  # keep mounted workspaces if containers remain
                failure = exc

            if sessions_closed:
                try:
                    self._workspace_manager.close_all()
                except Exception as exc:
                    failure = failure or exc

        try:
            self._runtime.close()
        except Exception as exc:
            failure = failure or exc
        self._closed = True
        if failure is not None:
            raise RuntimeError("ExecutionEngine shutdown was not fully clean.") from failure

    def __enter__(self) -> "ExecutionEngine":
        self._ensure_open()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()
