# Changelog

## 0.3.0 - Environment specs, setup/run network phases, services, background processes

Compatible with 0.2.0 callers: the `ExecutionEnvironment` enum, `IMAGE_REGISTRY`,
`TOOL_CATALOG`, `execute()` and all existing policies behave as before. Session
metadata written by 0.2.0 loads unchanged.

- Added `EnvironmentSpec` / `EnvironmentRegistry` (a devcontainer-like, but
  **trusted, platform-owned** description of an environment: image, tools, env,
  caches, services). Environments are no longer limited to a hard-coded enum;
  string keys are accepted everywhere. Specs are never read from a student repo.
- Added a setup -> run network phase switch inside one session:
  `SessionPolicy(setup_network_enabled=True)` starts the session with outbound
  access and `engine.lock_network(session_id)` removes it. Fail-closed: if the
  detach cannot be confirmed the session is terminated.
- Added per-session private (`internal`) networks and sidecar services
  (`ServiceSpec`, `ReadyCheck`), reachable by `{service:<name>}` templates and
  `NEXTCOMMIT_SESSION_HOST`; services are torn down with the session, and
  orphaned networks are swept at startup.
- Added dependency caches (`CacheSpec`): per-workspace private read-write caches
  with a byte quota, and operator-populated read-only shared caches
  (`CacheScope.SHARED_READONLY`) so one student cannot poison another's cache.
- Added background processes: `start_process`, `stop_process`, `process_status`,
  `process_logs`, `wait_until_ready`.
- Removed committed `__pycache__` files; added `.gitignore`.
- Fixed duplicated "Testing Tools" header in the Python image Dockerfile.
- Tests: 54 -> 101 (fake Docker client). **Not yet exercised against a real
  Docker daemon**; see docs/SECURITY.md.

## 0.2.0 - Persistent execution sessions

- Added persistent Docker execution sessions with multiple serial commands per
  session and retained the legacy one-shot execution API.
- Separated container/session resource policies from per-command timeout and
  output policies.
- Added bounded command output, working-directory validation, and per-command
  environment overrides.
- Added session lifecycle metadata, startup recovery, in-flight command
  fail-closed recovery, idle/max-lifetime cleanup, terminal-session retention,
  and owner-scoped orphan-container cleanup.
- Added workspace copy and post-command usage limits, including total bytes,
  file count, directory count, and per-file size.
- Added read-only container root filesystems, bounded tmpfs mounts, memory+swap
  caps, dropped capabilities, no-new-privileges, and rotated container logs.
- Added architecture, security, deployment, and real-Docker smoke-test guidance.
