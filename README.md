# NextCommit Execution Engine

`nextcommit-execution-engine` provides isolated workspaces and Docker-backed execution for engineering agents. Version `0.2.0` added **persistent execution sessions** and `0.3.0` adds **environment specs, setup/run network phases, sidecar services, caches and background processes** while keeping the original one-shot `execute()` API available for existing MCP operations.

## What changed in 0.2.0

- Persistent Docker container per workspace session; multiple commands run in the same container.
- Docker Exec API used for argv-based process execution (no implicit shell invocation).
- Separate `SessionPolicy` (container resources/security/lifetime) and `CommandPolicy` (per-command timeout/output budget).
- Per-command working directory and environment overrides.
- Bounded stdout/stderr collection and explicit `output_truncated` reporting.
- A command timeout kills the complete session container. The session is marked `timed_out`; the workspace remains available for diagnosis or a new session.
- Session metadata and workspace metadata are written atomically with private file permissions and can be recovered after an application restart.
- Startup recovery reattaches to known containers and removes orphaned engine-managed containers. If the service restarted while a command was in progress, recovery terminates that session because its process outcome is uncertain. Container cleanup is scoped by a stable owner ID for each private state root, so independent Engine deployments sharing a Docker daemon do not clean one another's containers. One-shot containers created through `ExecutionEngine.execute()` carry the same owner label and are removed during recovery if left behind by a hard process crash.
- Idle timeout, maximum session lifetime, active-session cap, workspace input size/file/directory limits, and post-command workspace byte/file-count/directory-count/per-file checks.
- Container memory+swap are capped together, and Docker's json-file logs have rotation limits.
- Read-only container root filesystem, writable workspace mount, bounded tmpfs, dropped Linux capabilities, and `no-new-privileges`.
- Existing one-shot `ExecutionEngine.execute()` and `DockerRuntime.run_container()` remain available.

## Architecture

```text
Submission snapshot
       |
       v
WorkspaceManager ------ persistent host directory
       |
       v
ExecutionEngine.create_session()
       |
       v
RuntimeSessionManager -- metadata, lifecycle, recovery, expiry
       |
       v
DockerRuntime.create_session_container()
       |
       v
Long-lived isolated container
       |
       +---- execute_in_session(argv)
       +---- execute_in_session(argv)
       +---- execute_in_session(argv)
       |
       v
close_session() / idle expiry / max lifetime
```

A workspace persists independently from a container. A session container mounts only its workspace at `/workspace`. `/tmp` and `/var/tmp` are bounded tmpfs mounts that persist for the lifetime of that container. Package caches and system-level modifications survive between commands in one session, but are discarded when that session container is removed. Files written under `/workspace` survive session removal.

## Requirements

- Python 3.11 or newer.
- Docker Engine reachable by the service account.
- The service must run as a dedicated **non-root** Linux user.
- The runner images must exist locally (or be pullable by the configured Docker daemon).

Build the included images from the repository root:

```bash
docker build -t nextcommit/python-runner:3.14 -f images/python/Dockerfile .
docker build -t nextcommit/spring-runner:jdk21 -f images/spring/Dockerfile .
```

Install the package:

```bash
uv sync --extra dev
```

## Persistent session quick start

```python
from pathlib import Path

from execution_engine import (
    CommandPolicy,
    ExecutionEngine,
    ExecutionEnvironment,
    ExecutionProfile,
    SessionPolicy,
    WorkspaceManager,
)

# Use a persistent data directory on a server, not /tmp.
workspace_manager = WorkspaceManager(
    root_dir="/var/lib/nextcommit/execution/workspaces",
    max_workspace_bytes=512 * 1024 * 1024,
    max_files=30_000,
    max_directories=10_000,
)
engine = ExecutionEngine(
    workspace_manager=workspace_manager,
    max_active_sessions=8,
)

workspace = engine.create_workspace("/path/to/submission-snapshot")
session = engine.create_session(
    workspace_id=workspace.workspace_id,
    environment=ExecutionEnvironment.PYTHON_314,
    profile=ExecutionProfile.TEST,
)

# Every command below runs in the same persistent container.
version_report = engine.execute_in_session(
    session.session_id,
    ["python", "--version"],
    command_policy=CommandPolicy(timeout_seconds=15),
)

# Run project-specific commands after the trusted backend has selected an
# appropriate dependency/network policy and the required dependencies exist.
test_report = engine.execute_in_session(
    session.session_id,
    ["pytest", "-q"],
    command_policy=CommandPolicy(timeout_seconds=120),
)

# Keep the workspace after closing the runtime, if desired.
engine.close_session(session.session_id)
engine.close_workspace(workspace.workspace_id)
engine.close()
```

Commands must be argv lists, for example `['pytest', '-q']`. The Runtime uses a fixed internal `sh -c 'exec "$@"'` wrapper to preserve argument boundaries and produce normal 126/127 exit codes for missing executables; it never interpolates caller-provided text into shell source. Shell behavior still requires the caller to explicitly invoke a shell in the argv list and should normally be restricted by the MCP/tool policy layer for untrusted agents.

### Allowing dependency downloads

All built-in session profiles disable networking by default. This is intentional. Network policy is applied to the whole container session, not to an individual command: a network-enabled setup session remains network-enabled until it is closed. A trusted orchestrator may explicitly create such a session for dependency installation:

```python
from dataclasses import replace
from execution_engine import DEFAULT_SESSION_POLICIES, ExecutionProfile

networked_setup_policy = replace(
    DEFAULT_SESSION_POLICIES[ExecutionProfile.BUILD],
    network_disabled=False,
)
session = engine.create_session(
    workspace_id=workspace.workspace_id,
    environment=ExecutionEnvironment.PYTHON_314,
    profile=ExecutionProfile.BUILD,
    session_policy=networked_setup_policy,
)
```

Do not let an untrusted model choose this setting directly. The backend/orchestrator should decide whether network access is permitted for a submission and task. If policy requires tests/builds to run offline, install project-local dependencies in a short-lived network-enabled setup session, close it, then create a new network-disabled session. Project-local artifacts (for example, a Python `.venv` inside `/workspace`) survive because the workspace is persistent; container-local caches under `/tmp` do not. Consider a restricted egress proxy or package mirror in production.

## Environment specs, phases, services and processes (0.3.0)

An `EnvironmentSpec` plays the role a `devcontainer.json` plays in Codespaces, with one
important difference: **it is trusted platform configuration.** Never build a spec from
files inside a student's repository.

```python
from dataclasses import replace

from execution_engine import (
    DEFAULT_SESSION_POLICIES, CacheSpec, EnvironmentSpec, ExecutionEngine,
    ExecutionProfile, ReadyCheck, ServiceSpec,
)

engine = ExecutionEngine()
engine.environments.register(
    EnvironmentSpec(
        key="fastapi-pg",
        image_ref="nextcommit/python-runner:3.14",
        env={"DATABASE_URL": "postgresql://app:app@{service:db}:5432/app"},
        setup_env={"PIP_INDEX_URL": "http://mirror.internal/simple"},  # setup phase only
        caches=(CacheSpec("uv"),),
        services=(
            ServiceSpec(
                name="db",
                image_ref="postgres:16",
                environment={"POSTGRES_USER": "app", "POSTGRES_PASSWORD": "app", "POSTGRES_DB": "app"},
                ready=ReadyCheck(("pg_isready", "-U", "app")),
            ),
        ),
    )
)
```

Typical trusted-orchestrator flow:

```python
policy = replace(DEFAULT_SESSION_POLICIES[ExecutionProfile.BUILD], setup_network_enabled=True)
session = engine.create_session(ws.workspace_id, "fastapi-pg", ExecutionProfile.BUILD, policy)
engine.execute_in_session(session.session_id, ["uv", "sync"])      # outbound network on
engine.lock_network(session.session_id)                             # outbound network off
engine.start_process(session.session_id, "api", ["uv", "run", "uvicorn", "app:app", "--port", "8000"])
engine.wait_until_ready(session.session_id, ReadyCheck.http(8000, "/health"), process="api")
engine.execute_in_session(session.session_id, ["uv", "run", "pytest", "-q"])
```

Notes: the private network is `internal` (no egress) for the whole session; the egress network exists only
until `lock_network`. Shared caches must be populated by an operator at `engine.shared_cache_path(env, name)`.
Egress during setup is as open as the Docker host allows; restrict it with a proxy/mirror and firewall rules.

## Session lifecycle

- One active session is allowed per workspace.
- The default global active-session cap is 8; override `max_active_sessions` deliberately for the capacity of the host.
- Default idle timeout is 30 minutes; default maximum lifetime is 6 hours.
- `cleanup_expired_sessions()` terminates expired sessions. A server application should call it every 30-60 seconds using its scheduler.
- `prune_terminal_sessions()` removes old terminal session metadata after a default seven-day retention period; it does not delete workspaces. Call it periodically (for example, daily) after your application has persisted any audit information it needs.
- `close_session()` removes a session container but leaves its workspace.
- `close_workspace()` first closes any active session, then deletes workspace files.
- `close()` removes sessions and workspaces by default.
- `close(preserve_sessions=True)` is available for a graceful application restart. It closes the Docker client connection but leaves session containers, workspaces, and metadata in place. A new Engine instance recovers them on startup.
- If a command times out, the entire session container is terminated to avoid orphan child/background processes. The workspace is retained. Create a new session to continue.
- If the service restarts during a command, the session is marked failed and the container is removed during recovery; this avoids leaving an unmonitored command running after its worker disappears.

## Inspecting the actual runtime

`inspect_environment()` checks tools baked into an image using a one-shot container. `inspect_session(session_id)` checks tools inside the actual persistent session, after any dependency setup and environment-specific changes.

## Backwards compatibility

Existing code can continue to use:

```python
report = engine.execute(
    environment=ExecutionEnvironment.PYTHON_314,
    command=["pytest", "-q"],
    profile=ExecutionProfile.TEST,
    workspace_id=workspace.workspace_id,
)
```

This remains one-shot: it starts a temporary container, runs one command, collects output, and removes the container. New Agent workflows should use `create_session()` and `execute_in_session()`.

## Tests

```bash
uv run pytest -q
```

The unit suite uses fake Docker clients for deterministic lifecycle, output, timeout, workspace-limit, cleanup, and recovery tests. A real Docker integration test still needs to be run on the target host; see [Deployment](docs/DEPLOYMENT.md).

## Deployment and security

Read [Deployment](docs/DEPLOYMENT.md) and [Security](docs/SECURITY.md) before exposing this engine to submissions or untrusted users. In particular, Docker socket access is highly privileged and Docker alone is not a strong multi-tenant security boundary for hostile code.

For ASGI/FastAPI deployment, including safe thread offloading, janitor scheduling,
graceful restart, and worker topology, see [Deployment](docs/DEPLOYMENT.md#asgi--fastapi-integration).

When upgrading an existing `engineering_mcp` integration, see [Migration](docs/MIGRATION.md). The original positional `submission_path` argument to `execute()` is preserved.
