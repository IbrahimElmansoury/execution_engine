"""Public orchestration API for the NextCommit execution engine."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from uuid import uuid4

from execution_engine.docker_runtime import DockerRuntime
from execution_engine.environments import (
    EnvironmentRegistry,
    EnvironmentSpec,
    ReadyCheck,
    ToolCategory,
    builtin_environments,
)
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
    SessionError,
    SessionStatus,
    SessionUnavailableError,
)
from execution_engine.workspace import WorkspaceInfo, WorkspaceManager, staged_workspace


class ExecutionEnvironment(str, Enum):
    PYTHON_314 = "python-3.14"
    SPRING_JDK21 = "spring-jdk21"


@dataclass(frozen=True, slots=True)
class ToolAvailability:
    name: str
    category: ToolCategory
    available: bool
    path: str | None = None


@dataclass(frozen=True, slots=True)
class EnvironmentInspection:
    environment: ExecutionEnvironment | str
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
    environment: ExecutionEnvironment | str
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


_BUILTINS = builtin_environments()


class ProcessError(SessionError):
    """A background process could not be started, stopped or became ready."""


@dataclass(frozen=True, slots=True)
class ProcessStatus:
    name: str
    running: bool


_PROCESS_NAME_RE = re.compile(r"[a-z][a-z0-9-]{0,30}")
_PROCESS_DIR = "/tmp/.nextcommit-proc"  # tmpfs: gone with the container

# Every script receives user data only as positional parameters, never as source.
_START_SCRIPT = f"""
n=$1; shift; d={_PROCESS_DIR}
mkdir -p "$d" || exit 1
ulimit -f 65536 2>/dev/null
if command -v setsid >/dev/null 2>&1; then set -- setsid "$@"; fi
( exec "$@" </dev/null >>"$d/$n.log" 2>&1 ) &
echo $! >"$d/$n.pid"
"""
_STATUS_SCRIPT = f"""
p=$(cat "{_PROCESS_DIR}/$1.pid" 2>/dev/null) && [ -n "$p" ] && kill -0 "$p" 2>/dev/null
"""
_STOP_SCRIPT = f"""
p=$(cat "{_PROCESS_DIR}/$1.pid" 2>/dev/null) || exit 0
[ -n "$p" ] || exit 0
kill -TERM -- "-$p" 2>/dev/null || kill -TERM "$p" 2>/dev/null
i=0
while kill -0 "$p" 2>/dev/null && [ "$i" -lt 50 ]; do sleep 0.1; i=$((i+1)); done
kill -KILL -- "-$p" 2>/dev/null || kill -KILL "$p" 2>/dev/null
exit 0
"""
_LOG_SCRIPT = f"""
tail -c "$2" "{_PROCESS_DIR}/$1.log" 2>/dev/null; exit 0
"""


class ExecutionEngine:
    """Orchestrate workspaces, isolated Docker sessions and command execution.

    ``execute`` is retained as the original one-shot API. New Agent workflows
    should create one persistent session per workspace and call
    ``execute_in_session`` for subsequent commands.
    """

    # Built-in environments, kept for backward compatibility. Use
    # ``ExecutionEngine.environments`` to see (and extend) the live registry.
    IMAGE_REGISTRY = {
        ExecutionEnvironment(key): _BUILTINS.get(key).image_ref for key in _BUILTINS.keys()
    }
    TOOL_CATALOG = {
        ExecutionEnvironment(key): dict(_BUILTINS.get(key).tools) for key in _BUILTINS.keys()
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
        environments: EnvironmentRegistry | None = None,
    ):
        self._runtime = runtime or DockerRuntime()
        self._workspace_manager = workspace_manager or WorkspaceManager()
        self._environments = environments if environments is not None else builtin_environments()
        self._session_manager = RuntimeSessionManager(
            runtime=self._runtime,
            workspace_manager=self._workspace_manager,
            environments=self._environments,
            default_session_policies=DEFAULT_SESSION_POLICIES,
            max_active_sessions=max_active_sessions,
        )
        self._closed = False

    @property
    def environments(self) -> EnvironmentRegistry:
        """The trusted registry of environment specs this engine can start."""
        return self._environments

    def _spec(self, value: ExecutionEnvironment | str) -> EnvironmentSpec:
        return self._environments.get(value)

    @staticmethod
    def _report_environment(key: str) -> ExecutionEnvironment | str:
        try:
            return ExecutionEnvironment(key)
        except ValueError:
            return key

    def shared_cache_path(self, environment: ExecutionEnvironment | str, name: str) -> Path:
        """Host directory of a read-only shared cache, for trusted operators to populate."""
        spec = self._spec(environment)
        return self._workspace_manager.shared_cache_path(spec.key, name)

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
        spec = self._spec(environment)
        resolved_profile = self._profile(profile)
        return self._session_manager.create_session(
            workspace_id=workspace_id,
            environment=spec.key,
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
            environment=self._report_environment(session.environment),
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

    # ------------------------------------------------------------------
    # Network phases and background processes
    # ------------------------------------------------------------------

    def lock_network(self, session_id: str) -> ExecutionSessionInfo:
        """End a session's setup phase by removing its outbound network access.

        Typical flow for a trusted orchestrator::

            policy = replace(DEFAULT_SESSION_POLICIES[BUILD], setup_network_enabled=True)
            session = engine.create_session(ws, env, session_policy=policy)
            engine.execute_in_session(session.session_id, ["uv", "sync"])   # network on
            engine.lock_network(session.session_id)                          # network off
            engine.execute_in_session(session.session_id, ["pytest", "-q"])  # offline

        The decision to enable setup networking belongs to the backend, never
        to an LLM.
        """
        self._ensure_open()
        return self._session_manager.lock_network(session_id)

    @staticmethod
    def _process_name(name: str) -> str:
        if not isinstance(name, str) or not _PROCESS_NAME_RE.fullmatch(name):
            raise ValueError("Process name must match [a-z][a-z0-9-]{0,30}.")
        return name

    def process_status(self, session_id: str, name: str) -> ProcessStatus:
        """Whether a background process started with ``start_process`` is alive."""
        name = self._process_name(name)
        report = self.execute_in_session(
            session_id,
            ["sh", "-c", _STATUS_SCRIPT, "nextcommit-proc", name],
            command_policy=CommandPolicy(timeout_seconds=10, max_output_bytes=4_096),
        )
        return ProcessStatus(name=name, running=report.exit_code == 0)

    def start_process(
        self,
        session_id: str,
        name: str,
        command: list[str],
        *,
        cwd: str = ".",
        environment: dict[str, str] | None = None,
    ) -> ProcessStatus:
        """Start a long-running process (for example the application under test).

        The process keeps running between ``execute_in_session`` calls until
        ``stop_process`` or until the session ends. Output goes to a bounded
        log file; read it with ``process_logs``. The process dies with its
        container, including when any command times out.
        """
        name = self._process_name(name)
        if self.process_status(session_id, name).running:
            raise ProcessError(f"Process already running: {name}")
        report = self.execute_in_session(
            session_id,
            ["sh", "-c", _START_SCRIPT, "nextcommit-proc", name, *command],
            command_policy=CommandPolicy(timeout_seconds=15, max_output_bytes=16_384),
            cwd=cwd,
            environment=environment,
        )
        if not report.success:
            raise ProcessError(f"Could not start process {name}: {report.stderr.strip()}")
        return ProcessStatus(name=name, running=self.process_status(session_id, name).running)

    def stop_process(self, session_id: str, name: str) -> ProcessStatus:
        name = self._process_name(name)
        self.execute_in_session(
            session_id,
            ["sh", "-c", _STOP_SCRIPT, "nextcommit-proc", name],
            command_policy=CommandPolicy(timeout_seconds=15, max_output_bytes=4_096),
        )
        return self.process_status(session_id, name)

    def process_logs(self, session_id: str, name: str, *, tail_bytes: int = 16_384) -> str:
        """Return the last ``tail_bytes`` of a background process's output."""
        name = self._process_name(name)
        if isinstance(tail_bytes, bool) or not isinstance(tail_bytes, int) or not 0 < tail_bytes <= 1_048_576:
            raise ValueError("tail_bytes must be between 1 and 1048576.")
        report = self.execute_in_session(
            session_id,
            ["sh", "-c", _LOG_SCRIPT, "nextcommit-proc", name, str(tail_bytes)],
            command_policy=CommandPolicy(timeout_seconds=10, max_output_bytes=tail_bytes + 1_024),
        )
        return report.stdout

    def wait_until_ready(
        self,
        session_id: str,
        check: ReadyCheck,
        *,
        process: str | None = None,
    ) -> None:
        """Poll ``check`` inside the session until it succeeds or times out.

        If ``process`` is given, fail early (with its log tail) when that
        process exits before becoming ready.
        """
        if not isinstance(check, ReadyCheck):
            raise ValueError("check must be a ReadyCheck.")
        if process is not None:
            process = self._process_name(process)
        deadline = time.monotonic() + check.timeout_seconds
        while True:
            report = self.execute_in_session(
                session_id,
                list(check.command),
                command_policy=CommandPolicy(timeout_seconds=10, max_output_bytes=16_384),
            )
            if report.exit_code == 0:
                return
            if process is not None and not self.process_status(session_id, process).running:
                tail = self.process_logs(session_id, process, tail_bytes=4_096).strip()
                raise ProcessError(f"Process {process} exited before it was ready:\n{tail}")
            if time.monotonic() + check.interval_seconds >= deadline:
                raise ProcessError(f"Not ready after {check.timeout_seconds:g} seconds.")
            time.sleep(check.interval_seconds)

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
        spec = self._spec(environment)
        resolved_profile = self._profile(profile)
        if workspace_id is not None and submission_path is not None:
            raise ValueError("Provide workspace_id or submission_path, not both.")
        policy: ExecutionPolicy = DEFAULT_POLICIES[resolved_profile]
        image_ref = spec.image_ref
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
            environment=self._report_environment(spec.key),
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
        spec = self._spec(environment)
        catalog = dict(spec.tools)
        if not catalog:
            return EnvironmentInspection(
                environment=self._report_environment(spec.key),
                image_ref=spec.image_ref,
                tools=(),
            )
        report = self.execute(
            environment=spec.key,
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
            environment=self._report_environment(spec.key),
            image_ref=spec.image_ref,
            tools=self._parse_discovery_output(report.stdout, catalog),
        )

    def inspect_session(self, session_id: str) -> SessionInspection:
        """Inspect tool availability inside the actual persistent session."""
        session = self._session_manager.get_session(session_id)
        if session.status != SessionStatus.RUNNING:
            raise SessionUnavailableError(
                f"Execution session is not running (status={session.status.value})."
            )
        catalog = dict(self._spec(session.environment).tools)
        if not catalog:
            return SessionInspection(session=session, tools=())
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
