# Deployment guide

This package is a Python execution-engine library intended to be embedded in the Engineering MCP server or an execution worker. It is not itself an HTTP server.

## Host preparation

1. Use a dedicated Linux VM or worker host for untrusted code execution. Do not run the execution worker on a machine containing production application secrets.
2. Create a dedicated non-root service account and persistent state directory. The Engine refuses to run as UID 0.
3. Configure Docker access for that service account. Prefer a rootless Docker daemon owned by the service account. The Engine detects rootless mode and maps container UID 0 to the non-root daemon account so the workspace bind mount remains writable. Membership in the traditional `docker` group is effectively root-equivalent and should be treated as such.
4. Build or pull the runner images before accepting jobs.
5. Keep the Docker API/socket private. Never publish an unauthenticated Docker TCP endpoint.

Example state directory preparation (adjust to your service account):

```bash
sudo useradd --system --create-home --home-dir /var/lib/nextcommit nextcommit
sudo install -d -o nextcommit -g nextcommit -m 0700 \
  /var/lib/nextcommit/execution/workspaces
```

## Engine configuration

Use a persistent path such as `/var/lib/nextcommit/execution/workspaces`, not the default temporary directory:

```python
from execution_engine import ExecutionEngine, WorkspaceManager

workspace_manager = WorkspaceManager(
    root_dir="/var/lib/nextcommit/execution/workspaces",
    max_workspace_bytes=512 * 1024 * 1024,
    max_files=30_000,
    max_file_bytes=128 * 1024 * 1024,
    max_directories=10_000,
)
engine = ExecutionEngine(
    workspace_manager=workspace_manager,
    max_active_sessions=8,
)
```

Run one Engine-owning process per state directory. The current manager coordinates threads in one process but does not coordinate independent worker processes. A stable owner ID is stored in `<root>/.nextcommit-state/owner_id` and added to managed container labels; this scopes startup orphan cleanup to the matching state root even when multiple independent Engine roots share one Docker daemon. Rootful Docker user-namespace remapping (`userns-remap`) is detected and rejected by this release because safe workspace bind-mount ownership needs idmapped mounts. Use rootless Docker or a conventional rootful daemon without remapping until idmapped-mount support is added.

## Periodic cleanup

Call the following from the server's background scheduler every 30-60 seconds:

```python
engine.cleanup_expired_sessions()

# Run daily (or at your chosen retention cadence).
engine.prune_terminal_sessions(retention_seconds=7 * 24 * 60 * 60)
```

The scheduler should log the returned session records and alert on repeated cleanup failures. Terminal session metadata is retained for seven days by default before pruning; pruning never deletes workspaces. Always close a session when a task is complete; idle expiry is a safety net, not the normal lifecycle.

For graceful process restarts where active sessions should survive:

```python
engine.close(preserve_sessions=True)
```

The next Engine instance, created with the same persistent workspace root and Docker daemon, attempts to recover them. For a full teardown:

```python
engine.close()
```

The full teardown closes all managed sessions and workspaces.

## Capacity planning

The default active-session cap is eight. Every active container reserves its configured memory/CPU/PID budget at the Docker level and consumes host disk for workspace data and any data written to container tmpfs. Set `max_active_sessions` based on host capacity, not on expected average concurrency. Monitor Docker memory, CPU, PID usage, host disk usage, and session counts.

Workspace copy limits apply at creation, and the Engine checks total bytes, file count, and largest file after each completed command. These post-command checks are detection and cleanup safeguards, not hard real-time quotas: a command can temporarily consume host disk or inodes before the check. Production hosts should put workspace roots on a filesystem with per-project quotas or isolated volumes, and maintain host-level free-space/inode alerts. Docker containers also receive a bounded tmpfs for temporary files and rotated json-file logs (10 MB per file, two files).

## Network access

Network access is disabled by default. Network policy applies for the entire session lifetime; it cannot be toggled for one command. Dependency installation may require outbound connectivity, so the trusted backend may explicitly create a short-lived setup session with `SessionPolicy(network_disabled=False)`. Do not let the model set this option. If build/test execution must be offline, put project-local artifacts such as a Python `.venv` inside `/workspace`, close the network-enabled session, and then create a new network-disabled session. Caches in `/tmp` are session-local and are discarded when the setup container is removed. Prefer egress filtering, a package mirror, or a controlled proxy rather than unrestricted outbound network access.

## Real-host smoke test

After installing the package and building the images, run the example:

```bash
uv run python examples/session_workflow.py /path/to/a/python/project
```

It creates a workspace and persistent session, runs `python --version`, runs it again in the same container, prints the reports, then closes the session/workspace. For Python and Spring, run the example once per selected image.

The included automated tests use fake Docker clients. The opt-in Docker integration test can be run with:

```bash
NEXTCOMMIT_RUN_DOCKER_INTEGRATION=1 uv run pytest -m docker_integration -q
```

Before production, also test real image startup, workspace bind-mount ownership, read-only rootfs/tmpfs compatibility, memory and swap limits, process timeout, large output/log rotation, network-disabled behavior, restart recovery (including restart during a running command), and graceful shutdown on the exact Linux/Docker configuration you will deploy.

## ASGI / FastAPI integration

The Engine API is synchronous because the Docker SDK is synchronous. Do not call
long-running Engine methods directly on an async event loop. Offload execution
and cleanup to a worker thread (or place the Engine behind a dedicated job
worker/queue):

```python
import asyncio

from execution_engine import CommandPolicy

async def run_agent_command(engine, session_id: str):
    return await asyncio.to_thread(
        engine.execute_in_session,
        session_id,
        ["pytest", "-q"],
        command_policy=CommandPolicy(timeout_seconds=120),
    )
```

A server lifespan should own one Engine instance, run periodic expiry cleanup,
and preserve sessions on a graceful process restart. The example below is a
pattern, not a complete HTTP API:

```python
import asyncio
from contextlib import asynccontextmanager
from fastapi import FastAPI

from execution_engine import ExecutionEngine, WorkspaceManager

@asynccontextmanager
async def lifespan(app: FastAPI):
    engine = ExecutionEngine(
        workspace_manager=WorkspaceManager(
            root_dir="/var/lib/nextcommit/execution/workspaces"
        ),
        max_active_sessions=8,
    )
    app.state.execution_engine = engine

    async def janitor():
        while True:
            await asyncio.to_thread(engine.cleanup_expired_sessions)
            await asyncio.sleep(30)

    janitor_task = asyncio.create_task(janitor())
    try:
        yield
    finally:
        janitor_task.cancel()
        try:
            await janitor_task
        except asyncio.CancelledError:
            pass
        # The ASGI server should first stop accepting requests and drain
        # in-flight handlers before this lifespan shutdown executes.
        await asyncio.to_thread(engine.close, preserve_sessions=True)

app = FastAPI(lifespan=lifespan)
```

**Worker topology matters:** do not start multiple Uvicorn/Gunicorn workers
against the same workspace state directory. Each process would construct its
own in-memory locks and session registry, while the current Engine only
coordinates threads within one process. Use one Engine-owning process per
state root; for horizontal scaling, route jobs to separate execution workers
with separate state roots, or add a distributed transactional coordinator.

For stronger isolation between the public API and the Docker socket, keep the
Engine in a separate worker service and let the API communicate with it through
a private authenticated queue or RPC channel. Never pass arbitrary host paths
or raw Docker options from an API request or LLM tool call.
