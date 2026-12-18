# Changelog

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
