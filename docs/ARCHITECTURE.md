# Architecture and lifecycle

## Session policy vs command policy

A Docker container's resource controls are configured at container creation. They cannot safely be changed per `docker exec` command.

`SessionPolicy` therefore controls:

- memory limit;
- CPU quota (`nano_cpus`);
- PID limit;
- network-disabled setting;
- read-only root filesystem;
- bounded tmpfs size;
- idle timeout and maximum session lifetime.

`CommandPolicy` controls:

- command timeout;
- combined stdout/stderr byte budget.

The legacy `ExecutionPolicy` still combines the resource and timeout settings for `run_container()` and `ExecutionEngine.execute()`.

## Persistent process execution

A session container starts a fixed internal keep-alive process. User commands are started with the Docker Exec API using an argv list, working directory, and optional environment overrides. A fixed internal `sh -c 'exec "$@"'` wrapper preserves argument boundaries; user input is passed only as positional arguments and is never interpolated into shell source. This also turns a missing executable into a normal process exit (126/127) rather than a Docker API failure.

Each command is serialized per session. Concurrent commands against one workspace are intentionally not supported by the current manager because they can race while modifying the same working tree and package environment.

## Timeout semantics

Docker Exec does not provide a reliable portable primitive for killing an arbitrary process tree while guaranteeing that every descendant is gone but the container remains safe. The first release therefore kills the whole session container on command timeout. The persistent workspace remains mounted on the host and can be opened in a new session.

## Recovery

Workspace and session metadata live under:

```text
<workspace-root>/
  <workspace-id>/                 # submission copy and agent changes
  .nextcommit-state/
    workspaces/<workspace-id>.json
    sessions/<session-id>.json
```

Metadata writes use temp files plus atomic replace. Session containers are labeled with the session, workspace, environment, profile, and a stable owner ID associated with the private state root. On Engine startup, known running containers are reattached only after label validation; stale/orphan containers owned by that state root are removed. One-shot containers created through `ExecutionEngine.execute()` are also owner-labeled, allowing crash leftovers to be collected. Containers not carrying the Engine's managed label and matching owner ID are never removed by that manager. Independent state roots can safely share a Docker daemon without cross-cleaning each other's containers.

The manager is thread-safe within one Python process. It is **not a multi-process distributed coordinator**. Run one Engine-owning process per state directory. For horizontal scale, assign each execution worker a separate state root and Docker daemon/worker host, or introduce a shared transactional coordinator before sharing session state across workers.

## Environments, phases, services (0.3.0)

- `EnvironmentRegistry` maps a key to an `EnvironmentSpec`; the engine and session manager resolve everything (image, tools, env, caches, services) from it.
- Session phases: `SETUP` (egress network attached, `setup_env` merged into each command) and `RUN` (egress detached and removed). `lock_network` is the only transition and is fail-closed.
- Resources per session (private network, optional egress network, sidecar containers) are recorded in the session metadata so recovery can reattach, or tear everything down when any piece is missing.
- Provisioning (images, networks, sidecars, readiness waits) happens outside the manager-wide lock; the slot and workspace are reserved first and fully rolled back on failure.
- Background processes are implemented over `execute_in_session` with static shell scripts that receive user data only as positional parameters.

