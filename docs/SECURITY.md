# Security model and operational boundaries

The Engine is designed to reduce risk when executing repository code. It is not, by itself, a hardened hostile-code sandbox.

## Controls implemented

- The service process and workspace root must be non-root and owned by the service UID.
- Submission copies reject symlinks and special files before copying. The executed code can create new symlinks later; filesystem tools that inspect a workspace must resolve paths and refuse any target outside the workspace root.
- Submission creation enforces total-byte, file-count, directory-count, and per-file limits. After commands, workspace measurement stops as soon as one of those configured bounds is exceeded, instead of continuing to scan an oversized tree. The copy preserves links during the copy step and validates the resulting workspace snapshot before registering it, avoiding accidental traversal if a source entry changes between validation and copy.
- Each session container mounts only its dedicated workspace at `/workspace`.
- Container root filesystem is read-only by default; `/tmp` and `/var/tmp` are bounded tmpfs mounts.
- On a conventional rootful Docker daemon, the container process runs as the workspace owner UID/GID. In rootless Docker, the Engine detects rootless mode and uses container UID 0, which maps to the non-root daemon account through the user namespace; capabilities are still dropped and `no-new-privileges` is enabled.
- All Linux capabilities are dropped; `no-new-privileges` is enabled; Docker's default seccomp profile remains in effect.
- Memory, CPU, PID, network, session lifetime, command timeout, and output budgets are constrained.
- Network is disabled by default.
- Commands are passed as argv lists through a fixed internal shell wrapper using quoted positional arguments; caller text is never interpolated into shell source. The wrapper does not interpret shell metacharacters in individual arguments.
- Timed-out commands terminate the complete container to avoid unattended child processes.
- Session containers carry labels and are recovered or cleaned after process restart.

## Important limitations

1. **Docker daemon access is privileged.** A compromised process with unrestricted Docker socket access can often gain host-level control. Never expose the daemon socket to an Agent or user. Only the trusted Engine process should access it.
2. **Containers are not a strong security boundary for hostile multi-tenant code.** For public submissions or adversarial users, use dedicated isolated worker VMs or stronger runtimes such as gVisor, Kata Containers, or microVM-based execution. Keep execution hosts free of application secrets.
3. **UID mapping matters.** The bind-mounted workspace is writable by the numeric host UID/GID of the service account. Use a dedicated account with no valuable host permissions. Prefer rootless Docker where compatible. Rootful `userns-remap` is detected and rejected in this release because bind-mount ownership is not safely mapped yet.
4. **Disk quotas are host responsibilities.** A bind mount cannot be capped by Docker's container memory/CPU flags. Use filesystem/project quotas or per-job volumes. The Engine checks file sizes after commands, but that is detection, not a hard real-time quota.
5. **Network policy is not an LLM decision.** The backend/orchestrator must decide whether any session receives outbound access. Use egress controls and restrict access to cloud metadata endpoints and private network ranges.
6. **No multi-process coordinator is included.** Do not point multiple independent Engine processes at the same state directory. Use one process or add a shared transactional session/workspace coordinator.
7. **Filesystem access is a separate boundary.** The Engine should receive only a trusted workspace ID. Never accept arbitrary host paths from MCP tool arguments or expose the host path stored in WorkspaceManager.

8. **Setup networking is a deliberate hole.** `setup_network_enabled=True` gives student code outbound access until `lock_network`. Only the backend may set it. Egress filtering (proxy/mirror, blocking metadata and private ranges) is the operator's job; the Engine does not enforce an allowlist.
9. **Environment specs are trusted input.** Never construct `EnvironmentSpec`/`ServiceSpec` from student-controlled files or from LLM output. A spec chooses images, env vars and mounts.
10. **Caches.** Workspace caches are private and quota-limited. Shared caches are mounted read-only; populating them is an operator action. Do not mount a writable cache shared between students.
11. **Sidecars run unprivileged** (cap_drop ALL, no-new-privileges, no host mounts or published ports) but share the private network with student code, so use throwaway credentials. Images that need extra privileges (for example some database images) may need `user`/`tmpfs` overrides in their `ServiceSpec`.
12. **Not yet verified on a real Docker daemon:** phase switching, internal networks, sidecar hardening, process-group kill and cache ownership are covered by unit tests with a fake Docker client only. Run the integration suite on the target host before relying on them.

## Recommended production posture

- Dedicated worker host/VM or isolated worker pool.
- Dedicated non-root execution user and minimal host filesystem access.
- Rootless Docker or user namespace remapping where supported.
- No secrets in runner images or inherited environment variables.
- Network disabled except for explicitly approved setup stages.
- Filesystem quotas and host disk alerts.
- Log session creation, environment/profile selection, command metadata, exit status, timeout, output truncation, and cleanup outcomes. Avoid logging secrets or full untrusted output indiscriminately.
- Regularly rebuild runner images and update the Docker Engine/SDK.
