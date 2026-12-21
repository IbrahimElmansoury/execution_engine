# Migration from the one-shot Execution Engine

Version `0.2.0` keeps the original one-shot call available:

```python
# Positional compatibility is preserved: the fourth positional argument
# remains submission_path.
report = engine.execute(
    ExecutionEnvironment.PYTHON_314,
    ["pytest", "-q"],
    ExecutionProfile.TEST,
    submission_path,
)

# The persistent-workspace form uses the new workspace_id keyword.
report = engine.execute(
    ExecutionEnvironment.PYTHON_314,
    ["pytest", "-q"],
    ExecutionProfile.TEST,
    workspace_id=workspace_id,
)
```

For a multi-command Agent workflow, use a persistent session:

```python
workspace = engine.create_workspace(submission_path)
session = engine.create_session(
    workspace_id=workspace.workspace_id,
    environment=ExecutionEnvironment.PYTHON_314,
    profile=ExecutionProfile.TEST,
)

setup = engine.execute_in_session(
    session.session_id,
    ["uv", "sync"],
    command_policy=CommandPolicy(timeout_seconds=300),
)
tests = engine.execute_in_session(
    session.session_id,
    ["uv", "run", "pytest", "-q"],
)

engine.close_session(session.session_id)
# Keep or delete the workspace according to the backend submission lifecycle.
```

The example's dependency command is illustrative. The trusted backend must
choose the environment and network policy; do not allow the LLM to provide raw
host paths, Docker options, or privileged policy changes. Network access, when
enabled, applies to the complete session lifetime; see the Deployment guide
for an offline follow-up session pattern.

## Important behavior differences

- `ExecutionEngine.execute()` remains one-shot and preserves the original
  positional `submission_path` parameter. `workspace_id` is keyword-only.
- `create_session()` creates one long-lived container for a workspace. Commands
  in that session are serialized and share container-local installs and caches.
- A command timeout stops the entire session container. Workspace files remain
  and can be used to create a replacement session.
- `ExecutionPolicy` remains for the one-shot API. New sessions use `SessionPolicy`
  for container resources and `CommandPolicy` for each command.
- `close()` fully removes sessions and workspaces by default. Use
  `close(preserve_sessions=True)` only after the server has stopped accepting
  work and drained in-flight requests; a restart during a command is treated as
  an uncertain result and that session is terminated during recovery.

## Migrating to 0.3.0

No code changes are required. Optional: register an `EnvironmentSpec` instead of extending the enum, use `setup_network_enabled` + `lock_network` instead of creating a second network-disabled session after dependency installation, and use caches instead of `/tmp`. `ExecutionEnvironment.TOOL_CATALOG`/`IMAGE_REGISTRY` remain as read-only views of the built-in specs.

