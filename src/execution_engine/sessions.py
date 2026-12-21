"""Persistent execution-session lifecycle and recovery."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path
from uuid import uuid4

from execution_engine.docker_runtime import ContainerResult, DockerRuntime, DockerRuntimeError
from execution_engine.environments import (
    CacheScope,
    EnvironmentRegistry,
    EnvironmentSpec,
    ReadyCheck,
)
from execution_engine.policies import (
    CommandPolicy,
    ExecutionProfile,
    SessionPolicy,
)
from execution_engine.workspace import WorkspaceError, WorkspaceManager


logger = logging.getLogger(__name__)


class SessionError(Exception):
    """Raised for execution-session lifecycle failures."""


class SessionNotFoundError(SessionError):
    pass


class SessionUnavailableError(SessionError):
    pass


class SessionStatus(StrEnum):
    RUNNING = "running"
    CLOSED = "closed"
    EXPIRED = "expired"
    TIMED_OUT = "timed_out"
    FAILED = "failed"


class SessionPhase(StrEnum):
    """Network phase of a session.

    ``SETUP`` sessions have outbound network access (dependency installation).
    ``lock_network`` moves them to ``RUN``, where only the private session
    network (sidecar services) is reachable.
    """

    SETUP = "setup"
    RUN = "run"


@dataclass(frozen=True, slots=True)
class ExecutionSessionInfo:
    session_id: str
    workspace_id: str
    environment: str
    image_ref: str
    profile: ExecutionProfile
    container_id: str
    created_at: str
    last_activity_at: str
    status: SessionStatus = SessionStatus.RUNNING
    failure_reason: str | None = None
    phase: SessionPhase = SessionPhase.RUN
    # Hostname other containers on the session network use to reach this one.
    network_host: str | None = None
    services: tuple[str, ...] = ()

    def to_public_dict(self) -> dict:
        """Return safe session metadata without Docker container internals."""
        return {
            "session_id": self.session_id,
            "workspace_id": self.workspace_id,
            "environment": self.environment,
            "image_ref": self.image_ref,
            "profile": self.profile.value,
            "created_at": self.created_at,
            "last_activity_at": self.last_activity_at,
            "status": self.status.value,
            "failure_reason": self.failure_reason,
            "phase": self.phase.value,
            "network_host": self.network_host,
            "services": list(self.services),
        }


@dataclass(slots=True)
class _SessionResources:
    """Docker objects owned by a session besides its main container."""

    networks: dict[str, str] = field(default_factory=dict)  # kind -> network name
    services: dict[str, str] = field(default_factory=dict)  # service name -> container id

    def __bool__(self) -> bool:
        return bool(self.networks or self.services)


@dataclass(slots=True)
class _SessionRecord:
    info: ExecutionSessionInfo
    policy: SessionPolicy
    lock: threading.RLock
    command_in_progress: bool = False
    resources: _SessionResources = field(default_factory=_SessionResources)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.chmod(0o600)
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)


class RuntimeSessionManager:
    """Own persistent runtime containers associated with workspaces.

    Session metadata is persisted alongside workspace metadata. On startup,
    running containers can be reattached using Docker labels and stored IDs.
    The manager is thread-safe within one Python process. Multi-process sharing
    of the same state directory requires an external coordinator and is not
    supported by this in-process implementation.
    """

    def __init__(
        self,
        *,
        runtime: DockerRuntime,
        workspace_manager: WorkspaceManager,
        image_registry: dict | None = None,
        default_session_policies: dict[ExecutionProfile, SessionPolicy],
        max_active_sessions: int = 8,
        environments: EnvironmentRegistry | None = None,
    ):
        if environments is None and image_registry is None:
            raise ValueError("Provide environments or a legacy image_registry.")
        self._runtime = runtime
        self._workspace_manager = workspace_manager
        self._owner_id = workspace_manager.owner_id
        self._environments = environments or EnvironmentRegistry.from_image_registry(
            image_registry
        )
        self._default_session_policies = default_session_policies
        self._provisioning = 0
        self._provisioning_workspaces: set[str] = set()
        if (
            isinstance(max_active_sessions, bool)
            or not isinstance(max_active_sessions, int)
            or max_active_sessions <= 0
        ):
            raise ValueError("max_active_sessions must be a positive integer.")
        self._max_active_sessions = max_active_sessions
        self._metadata_dir = workspace_manager.session_metadata_dir
        self._metadata_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._metadata_dir.chmod(0o700)
        self._lock = threading.RLock()
        self._sessions: dict[str, _SessionRecord] = {}
        self._load_records()
        self.recover_sessions()

    def _metadata_path(self, session_id: str) -> Path:
        return self._metadata_dir / f"{session_id}.json"

    def _serialize(self, record: _SessionRecord) -> dict:
        info = record.info
        return {
            "schema_version": 1,
            "session": {
                "session_id": info.session_id,
                "workspace_id": info.workspace_id,
                "environment": info.environment,
                "image_ref": info.image_ref,
                "profile": info.profile.value,
                "container_id": info.container_id,
                "created_at": info.created_at,
                "last_activity_at": info.last_activity_at,
                "status": info.status.value,
                "failure_reason": info.failure_reason,
                "phase": info.phase.value,
            },
            "policy": asdict(record.policy),
            "command_in_progress": record.command_in_progress,
            "resources": {
                "networks": dict(record.resources.networks),
                "services": dict(record.resources.services),
            },
        }

    def _persist(self, record: _SessionRecord) -> None:
        _atomic_write_json(
            self._metadata_path(record.info.session_id),
            self._serialize(record),
        )

    def _load_records(self) -> None:
        """Load session records before trying to reconnect to Docker."""
        with self._lock:
            for path in self._metadata_dir.glob("*.json"):
                try:
                    payload = json.loads(path.read_text(encoding="utf-8"))
                    data = payload["session"]
                    session_id = str(data["session_id"])
                    if (
                        path.name != f"{session_id}.json"
                        or not re.fullmatch(r"[0-9a-f]{32}", session_id)
                    ):
                        continue
                    profile = ExecutionProfile(data["profile"])
                    status = SessionStatus(data["status"])
                    environment = str(data["environment"])
                    image_ref = str(data["image_ref"])
                    workspace_id = str(data["workspace_id"])
                    if not re.fullmatch(r"[0-9a-f]{32}", workspace_id):
                        raise ValueError("Invalid workspace ID in session metadata.")
                    if environment not in self._environments:
                        raise ValueError("Unknown environment in session metadata.")
                    if image_ref != self._environments.get(environment).image_ref:
                        raise ValueError("Session image does not match the environment registry.")
                    _parse_timestamp(str(data["created_at"]))
                    _parse_timestamp(str(data["last_activity_at"]))
                    if not str(data["container_id"]).strip():
                        raise ValueError("Container ID is missing from session metadata.")
                    if payload.get("schema_version") != 1:
                        raise ValueError("Unsupported session metadata schema version.")
                    policy = SessionPolicy(**payload["policy"])
                    phase = SessionPhase(data.get("phase", SessionPhase.RUN.value))
                    resources = self._load_resources(payload.get("resources"))
                    info = ExecutionSessionInfo(
                        session_id=session_id,
                        workspace_id=workspace_id,
                        environment=environment,
                        image_ref=image_ref,
                        profile=profile,
                        container_id=str(data["container_id"]),
                        created_at=str(data["created_at"]),
                        last_activity_at=str(data["last_activity_at"]),
                        status=status,
                        failure_reason=data.get("failure_reason"),
                        phase=phase,
                        network_host=(
                            DockerRuntime.session_container_name(session_id)
                            if resources.networks
                            else None
                        ),
                        services=tuple(resources.services),
                    )
                    command_in_progress = payload.get("command_in_progress", False)
                    if not isinstance(command_in_progress, bool):
                        raise ValueError("Invalid command_in_progress metadata.")
                    self._sessions[session_id] = _SessionRecord(
                        info=info,
                        policy=policy,
                        lock=threading.RLock(),
                        command_in_progress=command_in_progress,
                        resources=resources,
                    )
                except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
                    logger.warning("Ignoring invalid session metadata: %s", path)

    @staticmethod
    def _load_resources(payload: object) -> _SessionResources:
        resources = _SessionResources()
        if payload is None:
            return resources
        if not isinstance(payload, dict):
            raise ValueError("Invalid resources metadata.")
        for kind, name in dict(payload.get("networks") or {}).items():
            if kind not in {"internal", "egress"} or not re.fullmatch(
                r"nextcommit-net-[0-9a-f]{12}-[a-z]+", str(name)
            ):
                raise ValueError("Invalid network metadata.")
            resources.networks[str(kind)] = str(name)
        for service, container_id in dict(payload.get("services") or {}).items():
            if not re.fullmatch(r"[a-z][a-z0-9-]{0,30}", str(service)) or not str(container_id):
                raise ValueError("Invalid service metadata.")
            resources.services[str(service)] = str(container_id)
        return resources

    def _teardown_resources(self, record: _SessionRecord) -> bool:
        """Remove sidecar containers and networks; returns True when nothing is left."""
        resources = record.resources
        if not resources:
            return True
        clean = True
        for service, container_id in list(resources.services.items()):
            try:
                self._runtime.remove_container(container_id, expected_owner_id=self._owner_id)
                del resources.services[service]
            except DockerRuntimeError:
                clean = False
                logger.exception(
                    "Could not remove service %s of session %s", service, record.info.session_id
                )
        if resources.services:
            return False  # networks cannot be removed while endpoints remain
        for kind in ("egress", "internal"):
            name = resources.networks.get(kind)
            if name is None:
                continue
            try:
                self._runtime.remove_network(name, expected_owner_id=self._owner_id)
                del resources.networks[kind]
            except DockerRuntimeError:
                clean = False
                logger.exception(
                    "Could not remove network %s of session %s", name, record.info.session_id
                )
        return clean

    def recover_sessions(self) -> list[ExecutionSessionInfo]:
        """Reattach running sessions and remove orphaned managed containers."""
        recovered: list[ExecutionSessionInfo] = []
        known_container_ids: set[str] = set()
        pending_container_ids: set[str] = set()
        pending_session_ids: set[str] = set()
        known_session_ids: set[str] = set()

        with self._lock:
            records = list(self._sessions.values())

        for record in records:
            with record.lock:
                info = record.info
                if info.status != SessionStatus.RUNNING:
                    continue

                try:
                    self._workspace_manager.get_workspace_path(info.workspace_id)
                except WorkspaceError:
                    try:
                        self._runtime.remove_container(info.container_id, expected_owner_id=self._owner_id)
                    except DockerRuntimeError:
                        logger.exception("Could not remove session with missing workspace %s", info.session_id)
                    self._teardown_resources(record)
                    record.info = replace(
                        info,
                        status=SessionStatus.FAILED,
                        failure_reason="Associated workspace was unavailable during recovery.",
                    )
                    self._persist(record)
                    continue

                try:
                    container_details = self._runtime.inspect_container(info.container_id)
                except DockerRuntimeError:
                    # Docker may be restarting or temporarily unreachable. Keep
                    # the durable record and avoid treating the container as an orphan.
                    logger.warning(
                        "Could not inspect persisted execution session %s; recovery remains pending",
                        info.session_id,
                        exc_info=True,
                    )
                    pending_container_ids.add(info.container_id)
                    pending_container_ids.update(record.resources.services.values())
                    pending_session_ids.add(info.session_id)
                    continue

                labels = container_details.get("labels", {})
                if record.command_in_progress:
                    # A process may have survived a web/worker restart inside the
                    # persistent container. Docker Exec has no durable job lease,
                    # so do not reattach a session whose command outcome is unknown.
                    try:
                        self._runtime.remove_container(info.container_id, expected_owner_id=self._owner_id)
                    except DockerRuntimeError:
                        logger.exception(
                            "Could not terminate session with an in-flight command: %s",
                            info.session_id,
                        )
                    self._teardown_resources(record)
                    record.command_in_progress = False
                    record.info = replace(
                        info,
                        status=SessionStatus.FAILED,
                        failure_reason=(
                            "The service restarted while a command was in progress; "
                            "the session was terminated because command state was uncertain."
                        ),
                    )
                    self._persist(record)
                    continue
                try:
                    services_running = all(
                        self._runtime.container_is_running(container_id)
                        for container_id in record.resources.services.values()
                    )
                except DockerRuntimeError:
                    logger.warning(
                        "Could not inspect services of session %s; recovery remains pending",
                        info.session_id,
                        exc_info=True,
                    )
                    pending_container_ids.add(info.container_id)
                    pending_container_ids.update(record.resources.services.values())
                    pending_session_ids.add(info.session_id)
                    continue
                is_valid_session_container = (
                    services_running
                    and container_details.get("status") == "running"
                    and labels.get(DockerRuntime.SESSION_LABEL) == info.session_id
                    and labels.get(DockerRuntime.WORKSPACE_LABEL) == info.workspace_id
                    and labels.get(DockerRuntime.ENVIRONMENT_LABEL) == info.environment
                    and labels.get("nextcommit.execution_engine.profile") == info.profile.value
                    and labels.get(DockerRuntime.MANAGED_LABEL) == "true"
                    and labels.get(DockerRuntime.OWNER_LABEL) == self._owner_id
                    and container_details.get("image_ref") == info.image_ref
                )
                if is_valid_session_container:
                    known_container_ids.add(info.container_id)
                    known_container_ids.update(record.resources.services.values())
                    known_session_ids.add(info.session_id)
                    recovered.append(info)
                else:
                    # Remove only containers explicitly labeled as this session.
                    if (
                        labels.get(DockerRuntime.SESSION_LABEL) == info.session_id
                        and labels.get(DockerRuntime.OWNER_LABEL) == self._owner_id
                    ):
                        try:
                            self._runtime.remove_container(info.container_id, expected_owner_id=self._owner_id)
                        except DockerRuntimeError:
                            logger.exception("Could not remove invalid session container %s", info.session_id)
                    self._teardown_resources(record)
                    record.info = replace(
                        info,
                        status=SessionStatus.FAILED,
                        failure_reason="Session container was missing, stopped, or failed label validation during recovery.",
                    )
                    self._persist(record)

        # Remove containers that were created but not committed to the registry,
        # or whose metadata is missing/corrupt/terminal. Do not touch records
        # whose Docker inspection is pending because the daemon is unavailable.
        try:
            for container in self._runtime.list_managed_containers(owner_id=self._owner_id):
                labels = getattr(container, "labels", None) or {}
                is_managed = labels.get(DockerRuntime.MANAGED_LABEL) == "true"
                container_id = getattr(container, "id", None)
                if (
                    is_managed
                    and container_id not in known_container_ids
                    and container_id not in pending_container_ids
                ):
                    try:
                        self._runtime.remove_container(container_id, expected_owner_id=self._owner_id)
                    except DockerRuntimeError:
                        logger.exception("Could not clean orphaned execution container %s", container_id)
        except DockerRuntimeError:
            # Docker may become available after application construction. A
            # later explicit recover_sessions() call can retry recovery.
            logger.warning("Could not scan Docker for orphaned sessions during startup", exc_info=True)

        # Networks of sessions that are neither live nor pending are orphans.
        try:
            for network in self._runtime.list_managed_networks(owner_id=self._owner_id):
                labels = (getattr(network, "attrs", None) or {}).get("Labels") or {}
                session_label = labels.get(DockerRuntime.SESSION_LABEL)
                if session_label in known_session_ids or session_label in pending_session_ids:
                    continue
                try:
                    self._runtime.remove_network(
                        network.name, expected_owner_id=self._owner_id
                    )
                except DockerRuntimeError:
                    logger.exception("Could not clean orphaned execution network %s", network.name)
        except DockerRuntimeError:
            logger.warning("Could not scan Docker for orphaned networks during startup", exc_info=True)

        return recovered

    def create_session(
        self,
        *,
        workspace_id: str,
        environment: str,
        profile: ExecutionProfile,
        session_policy: SessionPolicy | None = None,
    ) -> ExecutionSessionInfo:
        """Create and persist one long-lived container for a workspace."""
        try:
            workspace_path = self._workspace_manager.get_workspace_path(workspace_id)
        except WorkspaceError as exc:
            raise SessionError(str(exc)) from exc

        try:
            profile = ExecutionProfile(profile)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"Unsupported execution profile: {profile}") from exc

        spec = self._environments.get(environment)
        policy = session_policy or self._default_session_policies[profile]
        if not isinstance(policy, SessionPolicy):
            raise ValueError("session_policy must be a SessionPolicy.")

        # Expire stale sessions and retry removal of terminal/orphaned
        # containers before allocating another resource-heavy container.
        self.cleanup_expired_sessions()

        with self._lock:
            # A terminal session may have left a container behind if a prior
            # cleanup attempt failed. Retry removal before allowing a new one.
            for previous in self._sessions.values():
                if (
                    previous.info.workspace_id == workspace_id
                    and previous.info.status != SessionStatus.CLOSED
                ):
                    if previous.info.status == SessionStatus.RUNNING:
                        try:
                            still_running = self._runtime.container_is_running(previous.info.container_id)
                        except DockerRuntimeError as exc:
                            raise SessionError(
                                "Could not verify the previous execution session for this workspace."
                            ) from exc
                        if still_running:
                            raise SessionError(
                                f"Workspace already has an active execution session: {previous.info.session_id}"
                            )
                        previous.info = replace(
                            previous.info,
                            status=SessionStatus.FAILED,
                            failure_reason="Previous session container had stopped before a replacement was requested.",
                        )
                        self._persist(previous)
                    try:
                        self._runtime.remove_container(previous.info.container_id, expected_owner_id=self._owner_id)
                    except DockerRuntimeError as exc:
                        raise SessionError(
                            "A previous session for this workspace could not be cleaned up."
                        ) from exc
                    if not self._teardown_resources(previous):
                        raise SessionError(
                            "A previous session for this workspace could not be cleaned up."
                        )
                    previous.info = replace(
                        previous.info,
                        status=SessionStatus.CLOSED,
                        last_activity_at=_utc_now().isoformat(),
                    )
                    self._persist(previous)

            if workspace_id in self._provisioning_workspaces:
                raise SessionError("A session for this workspace is already being created.")
            active_sessions = [
                item
                for item in self._sessions.values()
                if item.info.status == SessionStatus.RUNNING
            ]
            if len(active_sessions) + self._provisioning >= self._max_active_sessions:
                raise SessionError(
                    f"Active execution session limit reached ({self._max_active_sessions})."
                )
            # Reserve the slot, then provision outside the manager-wide lock so
            # waiting for a database sidecar never blocks other sessions.
            self._provisioning += 1
            self._provisioning_workspaces.add(workspace_id)

        try:
            session_id = uuid4().hex
            now = _utc_now().isoformat()
            container_id, resources, phase = self._provision(
                spec=spec,
                policy=policy,
                profile=profile,
                session_id=session_id,
                workspace_id=workspace_id,
                workspace_path=workspace_path,
            )
            info = ExecutionSessionInfo(
                session_id=session_id,
                workspace_id=workspace_id,
                environment=spec.key,
                image_ref=spec.image_ref,
                profile=profile,
                container_id=container_id,
                created_at=now,
                last_activity_at=now,
                phase=phase,
                network_host=(
                    DockerRuntime.session_container_name(session_id) if resources.networks else None
                ),
                services=tuple(resources.services),
            )
            record = _SessionRecord(
                info=info, policy=policy, lock=threading.RLock(), resources=resources
            )
            try:
                self._persist(record)
            except OSError as exc:
                try:
                    self._runtime.remove_container(container_id, expected_owner_id=self._owner_id)
                except DockerRuntimeError:
                    logger.exception("Could not remove container after session metadata failure")
                self._teardown_resources(record)
                raise SessionError("Could not persist execution session metadata.") from exc
            with self._lock:
                self._sessions[session_id] = record
            return info
        finally:
            with self._lock:
                self._provisioning -= 1
                self._provisioning_workspaces.discard(workspace_id)

    def _provision(
        self,
        *,
        spec: EnvironmentSpec,
        policy: SessionPolicy,
        profile: ExecutionProfile,
        session_id: str,
        workspace_id: str,
        workspace_path: Path,
    ) -> tuple[str, _SessionResources, SessionPhase]:
        """Create caches, networks, sidecars and the session container.

        Any failure removes everything created so far.
        """
        resources = _SessionResources()
        container_id: str | None = None
        try:
            extra_volumes: dict[str, dict[str, str]] = {}
            for cache in spec.caches:
                if cache.scope == CacheScope.WORKSPACE:
                    host = self._workspace_manager.workspace_cache_path(workspace_id, cache.name)
                    mode = "rw"
                else:
                    host = self._workspace_manager.shared_cache_path(spec.key, cache.name)
                    mode = "ro"
                extra_volumes[str(host)] = {"bind": cache.mount_path, "mode": mode}

            use_networks = bool(spec.services) or policy.setup_network_enabled
            internal = None
            if use_networks:
                internal = DockerRuntime.network_name(session_id, "internal")
                self._runtime.create_network(
                    name=internal, internal=True, session_id=session_id, owner_id=self._owner_id
                )
                resources.networks["internal"] = internal
                if policy.setup_network_enabled or not policy.network_disabled:
                    egress = DockerRuntime.network_name(session_id, "egress")
                    self._runtime.create_network(
                        name=egress, internal=False, session_id=session_id, owner_id=self._owner_id
                    )
                    resources.networks["egress"] = egress

            hosts: dict[str, str] = {}
            for service in spec.services:
                resources.services[service.name] = self._runtime.create_service_container(
                    spec=service,
                    session_id=session_id,
                    owner_id=self._owner_id,
                    network=internal,
                )
                hosts[service.name] = DockerRuntime.service_container_name(session_id, service.name)
            for service in spec.services:
                if service.ready is not None:
                    self._wait_ready(resources.services[service.name], service.ready, service.name)

            extra_environment = spec.resolve_env(hosts)
            if use_networks:
                extra_environment["NEXTCOMMIT_SESSION_HOST"] = DockerRuntime.session_container_name(
                    session_id
                )
            container_id = self._runtime.create_session_container(
                image_ref=spec.image_ref,
                workspace_path=workspace_path,
                session_id=session_id,
                workspace_id=workspace_id,
                environment=spec.key,
                policy=policy,
                profile=profile.value,
                owner_id=self._owner_id,
                network=internal,
                extra_volumes=extra_volumes or None,
                extra_environment=extra_environment or None,
            )
            phase = SessionPhase.RUN
            egress_name = resources.networks.get("egress")
            if egress_name is not None:
                self._runtime.connect_network(container_id, egress_name)
                if policy.setup_network_enabled:
                    phase = SessionPhase.SETUP
            return container_id, resources, phase
        except BaseException:
            if container_id is not None:
                try:
                    self._runtime.remove_container(container_id, expected_owner_id=self._owner_id)
                except DockerRuntimeError:
                    logger.exception("Could not remove container after provisioning failure")
            cleanup = _SessionRecord(
                info=ExecutionSessionInfo(
                    session_id=session_id,
                    workspace_id=workspace_id,
                    environment=spec.key,
                    image_ref=spec.image_ref,
                    profile=profile,
                    container_id=container_id or "",
                    created_at="",
                    last_activity_at="",
                ),
                policy=policy,
                lock=threading.RLock(),
                resources=resources,
            )
            self._teardown_resources(cleanup)
            raise

    def _wait_ready(self, container_id: str, check: ReadyCheck, label: str) -> None:
        deadline = time.monotonic() + check.timeout_seconds
        while True:
            try:
                code = self._runtime.run_check(
                    container_id,
                    list(check.command),
                    timeout_seconds=min(10.0, max(0.1, deadline - time.monotonic())),
                    workdir=None,
                )
            except DockerRuntimeError as exc:
                raise SessionError(f"Service {label} stopped before it became ready.") from exc
            if code == 0:
                return
            if time.monotonic() + check.interval_seconds >= deadline:
                raise SessionError(
                    f"Service {label} was not ready after {check.timeout_seconds:g} seconds."
                )
            time.sleep(check.interval_seconds)

    def get_session(self, session_id: str) -> ExecutionSessionInfo:
        with self._lock:
            record = self._sessions.get(session_id)
            if record is None:
                raise SessionNotFoundError(f"Execution session not found: {session_id}")
            return record.info

    def list_sessions(
        self,
        *,
        workspace_id: str | None = None,
    ) -> tuple[ExecutionSessionInfo, ...]:
        with self._lock:
            records = [record.info for record in self._sessions.values()]
        if workspace_id is not None:
            records = [item for item in records if item.workspace_id == workspace_id]
        return tuple(sorted(records, key=lambda item: item.created_at))

    def _expire_record(self, record: _SessionRecord, status: SessionStatus, reason: str) -> None:
        info = record.info
        try:
            self._runtime.remove_container(info.container_id, expected_owner_id=self._owner_id)
        except DockerRuntimeError as exc:
            record.command_in_progress = False
            record.info = replace(
                info,
                status=SessionStatus.FAILED,
                failure_reason=f"{reason} Container cleanup also failed: {exc}",
                last_activity_at=_utc_now().isoformat(),
            )
            self._persist(record)
            raise SessionError(str(exc)) from exc
        self._teardown_resources(record)
        record.command_in_progress = False
        record.info = replace(
            info,
            status=status,
            failure_reason=reason,
            last_activity_at=_utc_now().isoformat(),
        )
        self._persist(record)

    def execute(
        self,
        *,
        session_id: str,
        command: list[str],
        command_policy: CommandPolicy,
        cwd: str = ".",
        environment: dict[str, str] | None = None,
    ) -> ContainerResult:
        """Execute one command inside a persistent session."""
        if not isinstance(command_policy, CommandPolicy):
            raise ValueError("command_policy must be a CommandPolicy.")
        DockerRuntime._validate_command(command)
        DockerRuntime._validated_exec_environment(environment)

        with self._lock:
            record = self._sessions.get(session_id)
        if record is None:
            raise SessionNotFoundError(f"Execution session not found: {session_id}")

        with record.lock:
            info = record.info
            if info.status != SessionStatus.RUNNING:
                raise SessionUnavailableError(
                    f"Execution session is not running (status={info.status.value})."
                )

            now = _utc_now()
            created_at = _parse_timestamp(info.created_at)
            last_activity = _parse_timestamp(info.last_activity_at)
            if now - created_at >= timedelta(seconds=record.policy.max_lifetime_seconds):
                self._expire_record(
                    record,
                    SessionStatus.EXPIRED,
                    "Maximum execution session lifetime exceeded.",
                )
                raise SessionUnavailableError("Execution session expired.")
            if now - last_activity >= timedelta(seconds=record.policy.idle_timeout_seconds):
                self._expire_record(
                    record,
                    SessionStatus.EXPIRED,
                    "Execution session idle timeout exceeded.",
                )
                raise SessionUnavailableError("Execution session expired due to inactivity.")

            remaining_lifetime = max(
                0.001,
                record.policy.max_lifetime_seconds - (now - created_at).total_seconds(),
            )
            lifetime_limited = remaining_lifetime < command_policy.timeout_seconds
            effective_command_policy = CommandPolicy(
                timeout_seconds=min(command_policy.timeout_seconds, remaining_lifetime),
                max_output_bytes=command_policy.max_output_bytes,
            )

            try:
                workspace_path = self._workspace_manager.get_workspace_path(info.workspace_id)
            except WorkspaceError as exc:
                try:
                    self._expire_record(
                        record,
                        SessionStatus.FAILED,
                        "Associated workspace is unavailable.",
                    )
                except SessionError:
                    logger.exception("Could not close session with missing workspace")
                raise SessionUnavailableError("Associated workspace is unavailable.") from exc

            working_directory = self._resolve_cwd(workspace_path, cwd)
            spec = self._environments.get(info.environment)
            exec_environment = environment
            if info.phase == SessionPhase.SETUP and spec.setup_env:
                hosts = {
                    name: DockerRuntime.service_container_name(info.session_id, name)
                    for name in record.resources.services
                }
                exec_environment = {**spec.resolve_setup_env(hosts), **(environment or {})}
            record.info = replace(info, last_activity_at=now.isoformat())
            record.command_in_progress = True
            try:
                self._persist(record)
            except OSError as exc:
                record.command_in_progress = False
                raise SessionError(
                    "Could not persist command state before execution; command was not started."
                ) from exc

            try:
                result = self._runtime.execute_in_container(
                    container_id=info.container_id,
                    command=command,
                    policy=effective_command_policy,
                    workdir=working_directory,
                    environment=exec_environment,
                )
            except Exception as exc:
                # A runtime failure leaves process state uncertain. Fail closed
                # and terminate the complete session to avoid orphan processes.
                try:
                    self._expire_record(
                        record,
                        SessionStatus.FAILED,
                        f"Execution failed: {exc}",
                    )
                except SessionError:
                    logger.exception("Could not fully clean failed session %s", info.session_id)
                raise SessionError(str(exc)) from exc

            try:
                workspace_usage = self._workspace_manager.measure_workspace_usage(
                    info.workspace_id
                )
            except WorkspaceError as exc:
                try:
                    self._expire_record(
                        record,
                        SessionStatus.FAILED,
                        "Workspace could not be measured after command execution.",
                    )
                except SessionError:
                    logger.exception("Could not clean session after workspace inspection failure")
                raise SessionUnavailableError(
                    "Workspace could not be inspected after execution."
                ) from exc

            limit_violations: list[str] = []
            if workspace_usage.total_bytes > self._workspace_manager.max_workspace_bytes:
                limit_violations.append("total workspace bytes")
            if workspace_usage.file_count > self._workspace_manager.max_files:
                limit_violations.append("workspace file count")
            if workspace_usage.directory_count > self._workspace_manager.max_directories:
                limit_violations.append("workspace directory count")
            if workspace_usage.largest_file_bytes > self._workspace_manager.max_file_bytes:
                limit_violations.append("per-file size")
            if any(cache.scope == CacheScope.WORKSPACE for cache in spec.caches):
                try:
                    cache_bytes = self._workspace_manager.measure_workspace_cache_bytes(
                        info.workspace_id
                    )
                except OSError:
                    cache_bytes = 0
                if cache_bytes > self._workspace_manager.max_cache_bytes:
                    limit_violations.append("cache size")
            if limit_violations:
                reason = (
                    "Workspace exceeded configured limits after command execution: "
                    + ", ".join(limit_violations)
                    + "."
                )
                try:
                    self._expire_record(record, SessionStatus.FAILED, reason)
                except SessionError:
                    logger.exception("Could not clean session after workspace limits were exceeded")
                raise SessionUnavailableError(
                    reason + " The execution session was terminated."
                )

            if result.timed_out:
                timeout_status = (
                    SessionStatus.EXPIRED if lifetime_limited else SessionStatus.TIMED_OUT
                )
                timeout_reason = (
                    "Maximum execution session lifetime was reached during a command; "
                    "the session container was terminated."
                    if lifetime_limited
                    else "A command timed out; the session container was terminated."
                )
                try:
                    self._expire_record(
                        record,
                        timeout_status,
                        timeout_reason,
                    )
                except SessionError:
                    logger.exception("Could not fully clean timed-out execution session")
            else:
                # Refresh activity and clear the durable in-flight marker only
                # after Docker confirms that this command has completed.
                record.command_in_progress = False
                record.info = replace(
                    record.info,
                    last_activity_at=_utc_now().isoformat(),
                )
                try:
                    self._persist(record)
                except OSError as exc:
                    # If completion cannot be durably recorded, stop the
                    # container. On restart, stale in-flight metadata also
                    # triggers fail-closed cleanup.
                    record.command_in_progress = True
                    try:
                        self._expire_record(
                            record,
                            SessionStatus.FAILED,
                            "Could not persist command completion state.",
                        )
                    except SessionError:
                        logger.exception(
                            "Could not clean session after command metadata failure"
                        )
                    raise SessionError(
                        "Command completed but session state could not be persisted."
                    ) from exc
            return result

    def lock_network(self, session_id: str) -> ExecutionSessionInfo:
        """End the setup phase: detach the session from outbound networking.

        The container keeps running and keeps its private network (sidecar
        services). If the detachment cannot be confirmed the session is
        terminated rather than left with unexpected network access.
        """
        with self._lock:
            record = self._sessions.get(session_id)
        if record is None:
            raise SessionNotFoundError(f"Execution session not found: {session_id}")
        with record.lock:
            info = record.info
            if info.status != SessionStatus.RUNNING:
                raise SessionUnavailableError(
                    f"Execution session is not running (status={info.status.value})."
                )
            egress = record.resources.networks.get("egress")
            if info.phase != SessionPhase.SETUP or egress is None:
                raise SessionError("Session is not in its network setup phase.")

            failure: str | None = None
            try:
                self._runtime.disconnect_network(info.container_id, egress)
                if egress in self._runtime.container_networks(info.container_id):
                    failure = "The session was still attached to the outbound network."
            except DockerRuntimeError as exc:
                failure = f"Could not detach the outbound network: {exc}"
            if failure is not None:
                try:
                    self._expire_record(
                        record,
                        SessionStatus.FAILED,
                        f"Network lock failed; session terminated. {failure}",
                    )
                except SessionError:
                    logger.exception("Could not clean session after network lock failure")
                raise SessionError(failure)

            try:
                self._runtime.remove_network(egress, expected_owner_id=self._owner_id)
                del record.resources.networks["egress"]
            except DockerRuntimeError:
                # The session is already isolated; the janitor retries removal.
                logger.exception("Could not remove outbound network %s", egress)
            record.info = replace(
                info, phase=SessionPhase.RUN, last_activity_at=_utc_now().isoformat()
            )
            try:
                self._persist(record)
            except OSError as exc:
                raise SessionError("Network was locked but session state could not be saved.") from exc
            return record.info

    @staticmethod
    def _resolve_cwd(workspace_path: Path, cwd: str) -> str:
        if not isinstance(cwd, str) or not cwd or "\x00" in cwd:
            raise ValueError("cwd must be a non-empty workspace-relative path.")
        relative = Path(cwd)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("cwd must stay inside the workspace and cannot be absolute or contain '..'.")
        try:
            target = (workspace_path / relative).resolve(strict=True)
        except (FileNotFoundError, OSError) as exc:
            raise ValueError(f"Working directory does not exist: {cwd}") from exc
        if not target.is_relative_to(workspace_path) or not target.is_dir():
            raise ValueError("Working directory must be an existing directory inside the workspace.")
        relative_posix = target.relative_to(workspace_path).as_posix()
        return "/workspace" if relative_posix == "." else f"/workspace/{relative_posix}"

    def close_session(self, session_id: str) -> ExecutionSessionInfo:
        with self._lock:
            record = self._sessions.get(session_id)
        if record is None:
            raise SessionNotFoundError(f"Execution session not found: {session_id}")
        with record.lock:
            if record.info.status != SessionStatus.CLOSED:
                try:
                    self._runtime.remove_container(record.info.container_id, expected_owner_id=self._owner_id)
                except DockerRuntimeError as exc:
                    raise SessionError(str(exc)) from exc
            if not self._teardown_resources(record):
                self._persist(record)
                raise SessionError("Session services or networks could not be removed.")
            record.info = replace(
                record.info,
                status=SessionStatus.CLOSED,
                last_activity_at=_utc_now().isoformat(),
            )
            self._persist(record)
            return record.info

    def close_workspace_sessions(self, workspace_id: str) -> None:
        session_ids = [
            info.session_id
            for info in self.list_sessions(workspace_id=workspace_id)
            if info.status != SessionStatus.CLOSED
        ]
        failures: list[str] = []
        for session_id in session_ids:
            try:
                self.close_session(session_id)
            except SessionError as exc:
                failures.append(str(exc))
        if failures:
            raise SessionError("Could not close all workspace sessions: " + "; ".join(failures))

    def cleanup_expired_sessions(self) -> tuple[ExecutionSessionInfo, ...]:
        """Terminate expired sessions without blocking active command threads."""
        now = _utc_now()
        expired: list[ExecutionSessionInfo] = []
        with self._lock:
            records = list(self._sessions.values())

        for record in records:
            # A running command owns the record lock. The janitor must never
            # block behind that command; its own command deadline is enforced
            # by DockerRuntime and the next janitor tick can revisit the record.
            if not record.lock.acquire(blocking=False):
                continue
            try:
                if record.info.status == SessionStatus.CLOSED:
                    continue
                if record.info.status != SessionStatus.RUNNING:
                    # A prior shutdown/timeout may have failed to remove the
                    # container. Retry terminal-session cleanup periodically.
                    try:
                        self._runtime.remove_container(
                            record.info.container_id,
                            expected_owner_id=self._owner_id,
                        )
                    except DockerRuntimeError:
                        logger.exception(
                            "Could not retry cleanup for terminal session %s",
                            record.info.session_id,
                        )
                    else:
                        if record.resources and self._teardown_resources(record):
                            self._persist(record)
                    continue

                try:
                    container_running = self._runtime.container_is_running(
                        record.info.container_id
                    )
                except DockerRuntimeError:
                    logger.exception(
                        "Could not inspect execution session %s",
                        record.info.session_id,
                    )
                    continue

                if not container_running:
                    try:
                        self._runtime.remove_container(
                            record.info.container_id,
                            expected_owner_id=self._owner_id,
                        )
                    except DockerRuntimeError:
                        logger.exception(
                            "Could not remove unexpectedly stopped session %s",
                            record.info.session_id,
                        )
                    self._teardown_resources(record)
                    record.info = replace(
                        record.info,
                        status=SessionStatus.FAILED,
                        failure_reason="Session container stopped unexpectedly.",
                    )
                    self._persist(record)
                    continue

                age = now - _parse_timestamp(record.info.created_at)
                idle = now - _parse_timestamp(record.info.last_activity_at)
                if (
                    age >= timedelta(seconds=record.policy.max_lifetime_seconds)
                    or idle >= timedelta(seconds=record.policy.idle_timeout_seconds)
                ):
                    reason = (
                        "Maximum execution session lifetime exceeded."
                        if age >= timedelta(seconds=record.policy.max_lifetime_seconds)
                        else "Execution session idle timeout exceeded."
                    )
                    try:
                        self._expire_record(record, SessionStatus.EXPIRED, reason)
                        expired.append(record.info)
                    except SessionError:
                        logger.exception(
                            "Failed to clean expired session %s",
                            record.info.session_id,
                        )
            finally:
                record.lock.release()

        return tuple(expired)

    def prune_terminal_sessions(
        self,
        *,
        retention_seconds: float = 604_800,
    ) -> tuple[str, ...]:
        """Remove terminal session metadata older than the retention window.

        Workspaces are intentionally retained; the backend owns their lifecycle.
        Containers are removed before metadata is deleted so a transient Docker
        failure cannot turn a known resource into an untracked orphan.
        """
        if (
            isinstance(retention_seconds, bool)
            or not isinstance(retention_seconds, (int, float))
            or retention_seconds <= 0
            or retention_seconds > 7_776_000
        ):
            raise ValueError("retention_seconds must be between 0 and 90 days.")

        cutoff = _utc_now() - timedelta(seconds=retention_seconds)
        with self._lock:
            records = list(self._sessions.values())

        pruned: list[str] = []
        for record in records:
            if not record.lock.acquire(blocking=False):
                continue
            try:
                info = record.info
                if info.status == SessionStatus.RUNNING:
                    continue
                if _parse_timestamp(info.last_activity_at) > cutoff:
                    continue

                try:
                    self._runtime.remove_container(
                        info.container_id,
                        expected_owner_id=self._owner_id,
                    )
                except DockerRuntimeError:
                    logger.exception(
                        "Could not remove container while pruning session %s",
                        info.session_id,
                    )
                    continue

                if not self._teardown_resources(record):
                    continue

                try:
                    self._metadata_path(info.session_id).unlink(missing_ok=True)
                except OSError:
                    logger.exception(
                        "Could not remove metadata while pruning session %s",
                        info.session_id,
                    )
                    continue

                with self._lock:
                    if self._sessions.get(info.session_id) is record:
                        del self._sessions[info.session_id]
                        pruned.append(info.session_id)
            finally:
                record.lock.release()

        return tuple(pruned)

    def close_all(self) -> None:
        failures: list[str] = []
        for info in self.list_sessions():
            if info.status != SessionStatus.CLOSED:
                try:
                    self.close_session(info.session_id)
                except SessionError as exc:
                    failures.append(str(exc))
        if failures:
            raise SessionError("Some execution sessions could not be closed: " + "; ".join(failures))
