"""Low-level Docker operations for one-shot and persistent execution."""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import docker
from docker.client import DockerClient
from docker.errors import DockerException, ImageNotFound, NotFound
from requests.exceptions import RequestException

from execution_engine.environments import ServiceSpec
from execution_engine.policies import CommandPolicy, ExecutionPolicy, SessionPolicy


logger = logging.getLogger(__name__)


class DockerRuntimeError(Exception):
    """Raised when a Docker runtime operation fails."""


@dataclass(frozen=True, slots=True)
class ContainerResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False
    output_truncated: bool = False


class _OutputCollector:
    """Thread-safe bounded stdout/stderr collector for Docker exec streams."""

    def __init__(self, max_bytes: int):
        self.max_bytes = max_bytes
        self.stdout = bytearray()
        self.stderr = bytearray()
        self.truncated = False
        self.lock = threading.Lock()

    def add(self, stdout: bytes | None, stderr: bytes | None) -> None:
        stdout = stdout or b""
        stderr = stderr or b""
        with self.lock:
            for target, chunk in ((self.stdout, stdout), (self.stderr, stderr)):
                if not chunk:
                    continue
                remaining = self.max_bytes - len(self.stdout) - len(self.stderr)
                if remaining > 0:
                    target.extend(chunk[:remaining])
                if len(chunk) > max(remaining, 0):
                    self.truncated = True

    def result(self) -> tuple[str, str, bool]:
        with self.lock:
            return (
                self.stdout.decode("utf-8", errors="replace"),
                self.stderr.decode("utf-8", errors="replace"),
                self.truncated,
            )


class DockerRuntime:
    """Provides controlled access to a Docker Engine.

    Persistent containers are kept alive and commands are started through the
    Docker Exec API. Commands are argv arrays forwarded through a fixed internal
    shell wrapper using quoted positional parameters; caller input is never
    interpolated into shell source.
    """

    POLL_INTERVAL = 0.1
    KILL_GRACE_PERIOD = 5.0
    STREAM_JOIN_TIMEOUT = 10.0
    MANAGED_LABEL = "nextcommit.execution_engine.managed"
    SESSION_LABEL = "nextcommit.execution_engine.session_id"
    WORKSPACE_LABEL = "nextcommit.execution_engine.workspace_id"
    ENVIRONMENT_LABEL = "nextcommit.execution_engine.environment"
    OWNER_LABEL = "nextcommit.execution_engine.owner_id"
    KIND_LABEL = "nextcommit.execution_engine.kind"
    SERVICE_LABEL = "nextcommit.execution_engine.service"

    KEEPALIVE_COMMAND = ["sh", "-c", "while :; do sleep 3600; done"]
    CONTAINER_LOG_CONFIG = {
        "type": "json-file",
        "config": {"max-size": "10m", "max-file": "2"},
    }
    BASE_ENVIRONMENT = {
        "HOME": "/tmp",
        "TMPDIR": "/tmp",
        "XDG_CACHE_HOME": "/tmp/.cache",
        "PIP_CACHE_DIR": "/tmp/.cache/pip",
        "UV_CACHE_DIR": "/tmp/.cache/uv",
        "MAVEN_CONFIG": "/tmp/.m2",
        "GRADLE_USER_HOME": "/tmp/.gradle",
        "PYTHONDONTWRITEBYTECODE": "1",
    }

    def __init__(
        self,
        client: DockerClient | None = None,
        *,
        rootless_daemon: bool | None = None,
    ):
        try:
            self._client = client or docker.from_env()
        except (DockerException, RequestException) as exc:
            raise DockerRuntimeError("Could not connect to Docker Engine.") from exc
        if rootless_daemon is not None and not isinstance(rootless_daemon, bool):
            raise ValueError("rootless_daemon must be True, False, or None.")
        self._rootless_daemon = rootless_daemon
        self._userns_remapped: bool | None = None

    def _is_rootless_daemon(self) -> bool:
        """Detect Docker rootless mode so bind-mount ownership maps correctly."""
        if self._rootless_daemon is not None:
            return self._rootless_daemon
        try:
            info = self._client.info()
        except (DockerException, RequestException) as exc:
            raise DockerRuntimeError("Could not inspect Docker daemon security mode.") from exc
        security_options = info.get("SecurityOptions", [])
        self._rootless_daemon = any(
            "rootless" in str(option).lower() for option in security_options
        )
        return self._rootless_daemon


    def _is_userns_remapped(self) -> bool:
        """Detect rootful Docker userns-remap, which needs idmapped mounts."""
        if self._userns_remapped is not None:
            return self._userns_remapped
        try:
            security_options = self._client.info().get("SecurityOptions", [])
        except (DockerException, RequestException) as exc:
            raise DockerRuntimeError(
                "Could not inspect Docker daemon user-namespace configuration."
            ) from exc
        self._userns_remapped = any(
            "userns" in str(option).lower()
            and "rootless" not in str(option).lower()
            for option in security_options
        )
        return self._userns_remapped

    def ping(self) -> bool:
        try:
            return bool(self._client.ping())
        except (DockerException, RequestException) as exc:
            raise DockerRuntimeError("Docker Engine is not responding.") from exc

    def image_exists(self, image_ref: str) -> bool:
        if not isinstance(image_ref, str) or not image_ref.strip():
            raise ValueError("image_ref must be a non-empty string.")
        try:
            self._client.images.get(image_ref)
            return True
        except ImageNotFound:
            return False
        except (DockerException, RequestException) as exc:
            raise DockerRuntimeError(f"Could not inspect Docker image: {image_ref}") from exc

    @staticmethod
    def _validate_command(command: list[str]) -> None:
        if (
            not isinstance(command, list)
            or not command
            or len(command) > 256
            or not all(isinstance(arg, str) for arg in command)
        ):
            raise ValueError("Command must be a non-empty list of at most 256 strings.")
        total_length = 0
        for argument in command:
            if "\x00" in argument:
                raise ValueError("Command arguments cannot contain NUL characters.")
            if len(argument.encode("utf-8")) > 32_768:
                raise ValueError("A command argument exceeds the 32 KiB limit.")
            total_length += len(argument.encode("utf-8"))
        if total_length > 131_072:
            raise ValueError("The command exceeds the 128 KiB argument limit.")

    def _workspace_mount(self, workspace_path: str | Path | None):
        if workspace_path is None:
            return None, None
        try:
            workspace = Path(workspace_path).expanduser().resolve(strict=True)
        except (FileNotFoundError, OSError) as exc:
            raise ValueError(f"Workspace does not exist: {workspace_path}") from exc
        if not workspace.is_dir():
            raise ValueError("Workspace must be a directory.")

        workspace_stat = workspace.stat()
        if workspace_stat.st_uid == 0:
            raise DockerRuntimeError(
                "Workspace must not be owned by root. Run the Execution Engine "
                "using a dedicated non-root service account."
            )

        volumes = {
            str(workspace): {"bind": "/workspace", "mode": "rw"}
        }
        rootless = self._is_rootless_daemon()
        if not rootless and self._is_userns_remapped():
            raise DockerRuntimeError(
                "Rootful Docker userns-remap is not supported by this release because "
                "workspace bind-mount ownership cannot be mapped safely. Use rootless "
                "Docker or disable userns-remap until idmapped mounts are implemented."
            )

        # With rootless Docker, container UID 0 maps to the non-root host user
        # running the daemon. Using the host numeric UID inside the container
        # would map to a subordinate UID and lose write access to the bind mount.
        user = "0:0" if rootless else f"{workspace_stat.st_uid}:{workspace_stat.st_gid}"
        return volumes, user

    def _base_container_options(
        self,
        *,
        image_ref: str,
        command: list[str],
        policy: SessionPolicy,
        workspace_path: str | Path,
        labels: dict[str, str],
        name: str,
        network: str | None = None,
        extra_volumes: Mapping[str, Mapping[str, str]] | None = None,
        extra_environment: Mapping[str, str] | None = None,
    ) -> dict:
        volumes, user = self._workspace_mount(workspace_path)
        if extra_volumes:
            volumes = {**volumes, **{k: dict(v) for k, v in extra_volumes.items()}}
        environment = {**DockerRuntime.BASE_ENVIRONMENT, **(extra_environment or {})}
        tmpfs_options = f"rw,nosuid,nodev,size={policy.tmpfs_size_bytes}"
        options = {
            "image": image_ref,
            "command": command,
            "working_dir": "/workspace",
            "detach": True,
            "name": name,
            "volumes": volumes,
            "user": user,
            "environment": environment,
            "mem_limit": policy.memory_limit,
            # Setting swap equal to the memory cap prevents Docker's default
            # memory+swap allowance from silently doubling the effective cap.
            "memswap_limit": policy.memory_limit,
            "nano_cpus": policy.nano_cpus,
            "pids_limit": policy.pids_limit,
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "read_only": policy.read_only_rootfs,
            "tmpfs": {
                "/tmp": tmpfs_options,
                "/var/tmp": tmpfs_options,
            },
            "labels": labels,
            "init": True,
            "restart_policy": {"Name": "no"},
            "log_config": {
                "type": DockerRuntime.CONTAINER_LOG_CONFIG["type"],
                "config": dict(DockerRuntime.CONTAINER_LOG_CONFIG["config"]),
            },
        }
        if network is None:
            options["network_disabled"] = policy.network_disabled
        else:
            # Docker rejects network_disabled together with a named network.
            options["network"] = network
        return options

    def create_session_container(
        self,
        *,
        image_ref: str,
        workspace_path: str | Path,
        session_id: str,
        workspace_id: str,
        environment: str,
        policy: SessionPolicy,
        profile: str,
        owner_id: str,
        network: str | None = None,
        extra_volumes: Mapping[str, Mapping[str, str]] | None = None,
        extra_environment: Mapping[str, str] | None = None,
    ) -> str:
        """Create a long-lived, isolated container for a workspace session.

        ``network`` attaches the container to an existing user-defined network
        (created with :meth:`create_network`) instead of disabling networking.
        ``extra_volumes`` are additional bind mounts (for caches) and
        ``extra_environment`` is merged over the base container environment.
        """
        if not self.image_exists(image_ref):
            raise DockerRuntimeError(f"Docker image not found: {image_ref}")
        if not re.fullmatch(r"[0-9a-f]{32}", session_id):
            raise ValueError("Invalid session ID.")
        if not re.fullmatch(r"[0-9a-f]{32}", workspace_id):
            raise ValueError("Invalid workspace ID.")
        if not isinstance(owner_id, str) or not re.fullmatch(r"[0-9a-f]{32}", owner_id):
            raise ValueError("Invalid Engine owner ID.")

        labels = {
            self.MANAGED_LABEL: "true",
            self.OWNER_LABEL: owner_id,
            self.SESSION_LABEL: session_id,
            self.WORKSPACE_LABEL: workspace_id,
            self.ENVIRONMENT_LABEL: environment,
            "nextcommit.execution_engine.profile": profile,
            "nextcommit.execution_engine.schema_version": "1",
        }
        options = self._base_container_options(
            image_ref=image_ref,
            command=list(self.KEEPALIVE_COMMAND),
            policy=policy,
            workspace_path=workspace_path,
            labels=labels,
            name=self.session_container_name(session_id),
            network=network,
            extra_volumes=extra_volumes,
            extra_environment=extra_environment,
        )

        container = None
        try:
            container = self._client.containers.run(**options)
            container.reload()
            status = container.attrs.get("State", {}).get("Status")
            if status != "running":
                raise DockerRuntimeError(
                    f"Persistent container did not enter running state (status={status!r})."
                )
            return str(container.id)
        except (DockerException, RequestException) as exc:
            if container is not None:
                try:
                    container.remove(force=True)
                except (DockerException, RequestException):
                    logger.exception("Failed to remove partially-created session container")
            raise DockerRuntimeError(
                f"Could not create persistent container for image: {image_ref}"
            ) from exc
        except Exception:
            if container is not None:
                try:
                    container.remove(force=True)
                except (DockerException, RequestException):
                    logger.exception("Failed to remove partially-created session container")
            raise

    # ------------------------------------------------------------------
    # Names, networks and sidecar services
    # ------------------------------------------------------------------

    @staticmethod
    def session_container_name(session_id: str) -> str:
        """DNS name other containers on the session network use to reach it."""
        return f"nextcommit-exec-{session_id[:12]}"

    @staticmethod
    def service_container_name(session_id: str, service: str) -> str:
        return f"nextcommit-exec-{session_id[:12]}-{service}"

    @staticmethod
    def network_name(session_id: str, kind: str) -> str:
        return f"nextcommit-net-{session_id[:12]}-{kind}"

    def _network_labels(self, session_id: str, owner_id: str) -> dict[str, str]:
        return {
            self.MANAGED_LABEL: "true",
            self.OWNER_LABEL: owner_id,
            self.SESSION_LABEL: session_id,
        }

    def create_network(
        self,
        *,
        name: str,
        internal: bool,
        session_id: str,
        owner_id: str,
    ) -> str:
        """Create a labeled bridge network. ``internal`` networks have no egress."""
        if not re.fullmatch(r"[0-9a-f]{32}", session_id):
            raise ValueError("Invalid session ID.")
        if not re.fullmatch(r"[0-9a-f]{32}", owner_id):
            raise ValueError("Invalid Engine owner ID.")
        if not re.fullmatch(r"nextcommit-net-[0-9a-f]{12}-[a-z]+", name):
            raise ValueError("Invalid network name.")
        try:
            self._client.networks.create(
                name,
                driver="bridge",
                internal=bool(internal),
                labels=self._network_labels(session_id, owner_id),
                check_duplicate=True,
            )
        except (DockerException, RequestException) as exc:
            raise DockerRuntimeError(f"Could not create Docker network: {name}") from exc
        return name

    def connect_network(self, container_id: str, network: str) -> None:
        try:
            self._client.networks.get(network).connect(container_id)
        except (DockerException, RequestException) as exc:
            raise DockerRuntimeError(f"Could not connect container to network: {network}") from exc

    def disconnect_network(self, container_id: str, network: str) -> None:
        try:
            self._client.networks.get(network).disconnect(container_id, force=True)
        except NotFound:
            return
        except (DockerException, RequestException) as exc:
            raise DockerRuntimeError(
                f"Could not disconnect container from network: {network}"
            ) from exc

    def container_networks(self, container_id: str) -> tuple[str, ...]:
        """Names of the networks a container is currently attached to."""
        try:
            container = self._client.containers.get(container_id)
            container.reload()
            networks = container.attrs.get("NetworkSettings", {}).get("Networks") or {}
            return tuple(sorted(networks))
        except NotFound:
            return ()
        except (DockerException, RequestException) as exc:
            raise DockerRuntimeError(f"Could not inspect container networks: {container_id}") from exc

    def remove_network(self, network: str, *, expected_owner_id: str | None = None) -> None:
        """Remove a managed network; a missing network is harmless."""
        try:
            handle = self._client.networks.get(network)
        except NotFound:
            return
        except (DockerException, RequestException) as exc:
            raise DockerRuntimeError(f"Could not retrieve network for removal: {network}") from exc
        try:
            handle.reload()
            labels = dict((handle.attrs or {}).get("Labels") or {})
            if labels.get(self.MANAGED_LABEL) != "true":
                raise DockerRuntimeError(
                    "Refusing to remove a network not created by this Execution Engine."
                )
            if expected_owner_id is not None and labels.get(self.OWNER_LABEL) != expected_owner_id:
                raise DockerRuntimeError(
                    "Refusing to remove a network owned by another Engine state root."
                )
            handle.remove()
        except NotFound:
            return
        except (DockerException, RequestException) as exc:
            raise DockerRuntimeError(f"Could not remove network: {network}") from exc

    def list_managed_networks(self, *, owner_id: str) -> list:
        if not re.fullmatch(r"[0-9a-f]{32}", owner_id):
            raise ValueError("Invalid Engine owner ID.")
        try:
            networks = self._client.networks.list(
                filters={"label": f"{self.MANAGED_LABEL}=true"}
            )
        except (DockerException, RequestException) as exc:
            raise DockerRuntimeError("Could not list managed execution networks.") from exc
        return [
            item
            for item in networks
            if ((getattr(item, "attrs", None) or {}).get("Labels") or {}).get(self.OWNER_LABEL)
            == owner_id
        ]

    def create_service_container(
        self,
        *,
        spec: ServiceSpec,
        session_id: str,
        owner_id: str,
        network: str,
        environment: Mapping[str, str] | None = None,
    ) -> str:
        """Start a hardened sidecar container on a session network."""
        if not re.fullmatch(r"[0-9a-f]{32}", session_id):
            raise ValueError("Invalid session ID.")
        if not re.fullmatch(r"[0-9a-f]{32}", owner_id):
            raise ValueError("Invalid Engine owner ID.")
        if not self.image_exists(spec.image_ref):
            raise DockerRuntimeError(f"Docker image not found: {spec.image_ref}")
        tmpfs = {"/tmp": "rw,nosuid,nodev,size=268435456", **dict(spec.tmpfs)}
        options = {
            "image": spec.image_ref,
            "command": list(spec.command) if spec.command else None,
            "name": self.service_container_name(session_id, spec.name),
            "detach": True,
            "network": network,
            "environment": {**spec.environment, **(environment or {})},
            "mem_limit": spec.memory_limit,
            "memswap_limit": spec.memory_limit,
            "nano_cpus": spec.nano_cpus,
            "pids_limit": spec.pids_limit,
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "read_only": spec.read_only,
            "tmpfs": tmpfs,
            "init": True,
            "restart_policy": {"Name": "no"},
            "labels": {
                self.MANAGED_LABEL: "true",
                self.OWNER_LABEL: owner_id,
                self.SESSION_LABEL: session_id,
                self.KIND_LABEL: "service",
                self.SERVICE_LABEL: spec.name,
            },
            "log_config": {
                "type": self.CONTAINER_LOG_CONFIG["type"],
                "config": dict(self.CONTAINER_LOG_CONFIG["config"]),
            },
        }
        if spec.user is not None:
            options["user"] = spec.user
        if options["command"] is None:
            del options["command"]
        container = None
        try:
            container = self._client.containers.run(**options)
            return str(container.id)
        except (DockerException, RequestException) as exc:
            if container is not None:
                try:
                    container.remove(force=True)
                except (DockerException, RequestException):
                    logger.exception("Failed to remove partially-created service container")
            raise DockerRuntimeError(f"Could not start service container: {spec.name}") from exc

    def run_check(
        self,
        container_id: str,
        command: list[str],
        *,
        timeout_seconds: float,
        workdir: str | None = None,
    ) -> int | None:
        """Run a short readiness probe in a container and return its exit code.

        Returns ``None`` if the probe is still running after ``timeout_seconds``.
        Probes must be short and self-terminating (for example ``curl --max-time``);
        a stuck probe is abandoned, not killed, and disappears with the container.
        """
        self._validate_command(command)
        container = self.get_container(container_id)
        try:
            container.reload()
            if container.attrs.get("State", {}).get("Status") != "running":
                raise DockerRuntimeError("Container is not running.")
            created = self._client.api.exec_create(
                container.id,
                cmd=["sh", "-c", 'exec "$@"', "nextcommit-check", *command],
                stdout=False,
                stderr=False,
                stdin=False,
                tty=False,
                workdir=workdir,
            )
            exec_id = created["Id"]
            self._client.api.exec_start(exec_id, detach=True, tty=False)
            deadline = time.monotonic() + timeout_seconds
            while True:
                state = self._client.api.exec_inspect(exec_id)
                if not state.get("Running", False):
                    exit_code = state.get("ExitCode")
                    return None if exit_code is None else int(exit_code)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                time.sleep(min(self.POLL_INTERVAL, remaining))
        except (DockerException, RequestException) as exc:
            raise DockerRuntimeError("Could not run readiness probe.") from exc

    def get_container(self, container_id: str):
        try:
            return self._client.containers.get(container_id)
        except NotFound as exc:
            raise DockerRuntimeError(f"Container not found: {container_id}") from exc
        except (DockerException, RequestException) as exc:
            raise DockerRuntimeError(f"Could not retrieve container: {container_id}") from exc

    def container_is_running(self, container_id: str) -> bool:
        try:
            container = self._client.containers.get(container_id)
            container.reload()
            return container.attrs.get("State", {}).get("Status") == "running"
        except NotFound:
            return False
        except (DockerException, RequestException) as exc:
            raise DockerRuntimeError(f"Could not inspect container: {container_id}") from exc

    def inspect_container(self, container_id: str) -> dict:
        """Return selected runtime metadata for an existing container."""
        try:
            container = self._client.containers.get(container_id)
            container.reload()
            return {
                "container_id": str(container.id),
                "status": container.attrs.get("State", {}).get("Status"),
                "labels": dict(getattr(container, "labels", {}) or {}),
                "image_id": container.attrs.get("Image"),
                "image_ref": container.attrs.get("Config", {}).get("Image"),
                "networks": sorted(
                    container.attrs.get("NetworkSettings", {}).get("Networks") or {}
                ),
            }
        except NotFound:
            return {
                "container_id": container_id,
                "status": "missing",
                "labels": {},
                "image_id": None,
                "image_ref": None,
                "networks": [],
            }
        except (DockerException, RequestException) as exc:
            raise DockerRuntimeError(f"Could not inspect container: {container_id}") from exc

    def list_managed_containers(self, *, owner_id: str | None = None) -> list:
        """List this Engine's containers, optionally scoped to one state root."""
        if owner_id is not None and not re.fullmatch(r"[0-9a-f]{32}", owner_id):
            raise ValueError("Invalid Engine owner ID.")
        try:
            containers = self._client.containers.list(
                all=True,
                filters={"label": f"{self.MANAGED_LABEL}=true"},
            )
            if owner_id is None:
                return containers
            return [
                container
                for container in containers
                if (getattr(container, "labels", None) or {}).get(self.OWNER_LABEL) == owner_id
            ]
        except (DockerException, RequestException) as exc:
            raise DockerRuntimeError("Could not list managed execution containers.") from exc

    def remove_container(
        self,
        container_id: str,
        *,
        timeout: int = 5,
        expected_owner_id: str | None = None,
    ) -> None:
        """Stop and remove a managed container; missing containers are harmless."""
        if expected_owner_id is not None and not re.fullmatch(r"[0-9a-f]{32}", expected_owner_id):
            raise ValueError("Invalid Engine owner ID.")
        try:
            container = self._client.containers.get(container_id)
        except NotFound:
            return
        except (DockerException, RequestException) as exc:
            raise DockerRuntimeError(f"Could not retrieve container for removal: {container_id}") from exc

        try:
            container.reload()
            labels = dict(getattr(container, "labels", {}) or {})
            if labels.get(self.MANAGED_LABEL) != "true":
                raise DockerRuntimeError(
                    "Refusing to remove a container not created by this Execution Engine."
                )
            if (
                expected_owner_id is not None
                and labels.get(self.OWNER_LABEL) != expected_owner_id
            ):
                raise DockerRuntimeError(
                    "Refusing to remove a container owned by another Engine state root."
                )
            status = container.attrs.get("State", {}).get("Status")
            if status == "running":
                try:
                    container.stop(timeout=timeout)
                except NotFound:
                    return
            container.remove(force=True)
        except NotFound:
            return
        except (DockerException, RequestException) as exc:
            raise DockerRuntimeError(f"Could not stop/remove container: {container_id}") from exc

    @staticmethod
    def _validated_exec_environment(environment: dict[str, str] | None) -> dict[str, str] | None:
        if environment is None:
            return None
        if not isinstance(environment, dict):
            raise ValueError("environment must be a dictionary of string keys and values.")
        if len(environment) > 128:
            raise ValueError("At most 128 environment variables may be supplied per command.")
        validated: dict[str, str] = {}
        for key, value in environment.items():
            if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                raise ValueError(f"Invalid environment variable name: {key!r}")
            if not isinstance(value, str) or "\x00" in value:
                raise ValueError(f"Invalid value for environment variable: {key}")
            if len(value.encode("utf-8")) > 16_384:
                raise ValueError(f"Environment variable {key} exceeds 16 KiB.")
            validated[key] = value
        return validated

    def execute_in_container(
        self,
        *,
        container_id: str,
        command: list[str],
        policy: CommandPolicy,
        workdir: str = "/workspace",
        environment: dict[str, str] | None = None,
    ) -> ContainerResult:
        """Run one argv command in an existing persistent container.

        A command timeout kills the whole container, not merely the exec
        process. This intentionally invalidates the session until process-tree
        isolation can be proven stronger than Docker's basic Exec API.
        """
        self._validate_command(command)
        if not isinstance(policy, CommandPolicy):
            raise ValueError("A valid CommandPolicy is required.")
        if (
            not isinstance(workdir, str)
            or not (workdir == "/workspace" or workdir.startswith("/workspace/"))
        ):
            raise ValueError("workdir must be inside /workspace.")
        if "\x00" in workdir or ".." in Path(workdir).parts:
            raise ValueError("Invalid working directory.")
        exec_environment = self._validated_exec_environment(environment)

        container = self.get_container(container_id)
        try:
            container.reload()
            if container.attrs.get("State", {}).get("Status") != "running":
                raise DockerRuntimeError("Execution session container is not running.")

            # Invoke commands through a fixed shell wrapper using "$@". This
            # preserves argv boundaries (no interpolation) while converting
            # missing executables into ordinary exit codes 126/127 instead
            # of a Docker API error that would unnecessarily destroy a session.
            wrapped_command = ["sh", "-c", 'exec "$@"', "nextcommit-exec", *command]
            created = self._client.api.exec_create(
                container.id,
                cmd=wrapped_command,
                stdout=True,
                stderr=True,
                stdin=False,
                tty=False,
                environment=exec_environment,
                workdir=workdir,
            )
            exec_id = created["Id"]
            stream = self._client.api.exec_start(
                exec_id,
                detach=False,
                tty=False,
                stream=True,
                demux=True,
            )
        except (DockerException, RequestException) as exc:
            raise DockerRuntimeError("Could not start command in execution session.") from exc

        collector = _OutputCollector(policy.max_output_bytes)
        stream_errors: list[BaseException] = []

        def drain_stream() -> None:
            try:
                for frame in stream:
                    if isinstance(frame, tuple):
                        stdout_chunk, stderr_chunk = frame
                    else:
                        stdout_chunk, stderr_chunk = frame, None
                    collector.add(stdout_chunk, stderr_chunk)
            except BaseException as exc:  # preserve stream failures for caller
                stream_errors.append(exc)

        reader = threading.Thread(
            target=drain_stream,
            name=f"docker-exec-output-{exec_id[:8]}",
            daemon=True,
        )
        reader.start()
        deadline = time.monotonic() + policy.timeout_seconds
        timed_out = False
        inspect_state: dict | None = None

        try:
            while True:
                inspect_state = self._client.api.exec_inspect(exec_id)
                if not inspect_state.get("Running", False):
                    break

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    try:
                        container.kill()
                    except (DockerException, RequestException):
                        logger.warning(
                            "Could not kill timed-out execution container %s",
                            container_id,
                            exc_info=True,
                        )
                    try:
                        self._wait_until_stopped(
                            container,
                            time.monotonic() + self.KILL_GRACE_PERIOD,
                        )
                    except (DockerException, RequestException):
                        logger.warning("Could not confirm timed-out container shutdown", exc_info=True)
                    break

                time.sleep(min(self.POLL_INTERVAL, remaining))
        except (DockerException, RequestException) as exc:
            try:
                container.kill()
            except (DockerException, RequestException):
                logger.exception("Failed to kill container after exec inspection failure")
            raise DockerRuntimeError("Could not monitor command execution.") from exc

        reader.join(timeout=self.STREAM_JOIN_TIMEOUT)
        if reader.is_alive():
            try:
                close = getattr(stream, "close", None)
                if callable(close):
                    close()
            except Exception:
                logger.debug("Could not close Docker exec stream", exc_info=True)
            try:
                container.kill()
            except (DockerException, RequestException):
                logger.exception("Could not stop container with stuck output stream")
            raise DockerRuntimeError("Docker exec output stream did not close in time.")

        if stream_errors and not timed_out:
            raise DockerRuntimeError("Failed while collecting command output.") from stream_errors[0]

        stdout, stderr, truncated = collector.result()
        if timed_out:
            timeout_message = f"Command timed out after {policy.timeout_seconds:g} seconds; session container was stopped."
            stderr = f"{stderr.rstrip()}\n{timeout_message}".strip()
            return ContainerResult(
                exit_code=124,
                stdout=stdout,
                stderr=stderr,
                timed_out=True,
                output_truncated=truncated,
            )

        try:
            final_state = self._client.api.exec_inspect(exec_id)
        except (DockerException, RequestException) as exc:
            raise DockerRuntimeError("Could not retrieve command exit status.") from exc
        exit_code = final_state.get("ExitCode")
        if exit_code is None:
            raise DockerRuntimeError("Docker did not provide an exit code for the completed command.")

        return ContainerResult(
            exit_code=int(exit_code),
            stdout=stdout,
            stderr=stderr,
            timed_out=False,
            output_truncated=truncated,
        )

    @staticmethod
    def _wait_until_stopped(container, deadline: float):
        while True:
            container.reload()
            state = container.attrs.get("State", {})
            if state.get("Status") in {"exited", "dead"}:
                return state
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                container.reload()
                state = container.attrs.get("State", {})
                if state.get("Status") in {"exited", "dead"}:
                    return state
                return None
            time.sleep(min(DockerRuntime.POLL_INTERVAL, remaining))

    @staticmethod
    def _collect_logs_limited(container, max_output_bytes: int) -> tuple[str, str, bool]:
        collector = _OutputCollector(max_output_bytes)
        stream_errors: list[BaseException] = []

        def drain(stdout: bool, stderr: bool) -> None:
            try:
                stream = container.logs(
                    stdout=stdout,
                    stderr=stderr,
                    stream=True,
                    follow=False,
                )
                for chunk in stream:
                    collector.add(chunk if stdout else None, chunk if stderr else None)
            except BaseException as exc:
                stream_errors.append(exc)

        readers = [
            threading.Thread(target=drain, args=(True, False), daemon=True),
            threading.Thread(target=drain, args=(False, True), daemon=True),
        ]
        for reader in readers:
            reader.start()
        for reader in readers:
            reader.join(timeout=DockerRuntime.STREAM_JOIN_TIMEOUT)
        if any(reader.is_alive() for reader in readers):
            raise DockerRuntimeError(
                "Docker log stream did not close within the configured join timeout."
            )

        if stream_errors:
            error = stream_errors[0]
            if isinstance(error, (DockerException, RequestException)):
                raise DockerRuntimeError("Could not collect container output.") from error
            raise DockerRuntimeError("Unexpected error while collecting container output.") from error
        return collector.result()

    def run_container(
        self,
        image_ref: str,
        command: list[str],
        policy: ExecutionPolicy,
        workspace_path: str | Path | None = None,
        *,
        owner_id: str | None = None,
    ) -> ContainerResult:
        """Legacy one-shot execution API; the container is removed afterwards."""
        self._validate_command(command)
        if not isinstance(policy, ExecutionPolicy):
            raise ValueError("A valid ExecutionPolicy is required.")
        if not self.image_exists(image_ref):
            raise DockerRuntimeError(f"Docker image not found: {image_ref}")
        if owner_id is not None and not re.fullmatch(r"[0-9a-f]{32}", owner_id):
            raise ValueError("Invalid Engine owner ID.")

        volumes = None
        container_user = None
        if workspace_path is not None:
            volumes, container_user = self._workspace_mount(workspace_path)

        container = None
        try:
            container = self._client.containers.run(
                image=image_ref,
                command=command,
                working_dir="/workspace" if workspace_path is not None else "/tmp",
                detach=True,
                volumes=volumes,
                user=container_user,
                environment=dict(self.BASE_ENVIRONMENT),
                mem_limit=policy.memory_limit,
                memswap_limit=policy.memory_limit,
                nano_cpus=policy.nano_cpus,
                pids_limit=policy.pids_limit,
                network_disabled=policy.network_disabled,
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
                read_only=True,
                tmpfs={
                    "/tmp": "rw,nosuid,nodev,size=536870912",
                    "/var/tmp": "rw,nosuid,nodev,size=536870912",
                },
                init=True,
                labels={
                    **(
                        {self.MANAGED_LABEL: "true", self.OWNER_LABEL: owner_id}
                        if owner_id is not None
                        else {}
                    ),
                    "nextcommit.execution_engine.kind": "oneshot",
                },
                log_config={
                    "type": self.CONTAINER_LOG_CONFIG["type"],
                    "config": dict(self.CONTAINER_LOG_CONFIG["config"]),
                },
            )
            deadline = time.monotonic() + policy.timeout_seconds
            state = self._wait_until_stopped(container, deadline)
            timed_out = state is None

            if timed_out:
                try:
                    container.kill()
                except (DockerException, RequestException):
                    logger.warning("Could not kill timed-out one-shot container", exc_info=True)
                try:
                    self._wait_until_stopped(
                        container,
                        time.monotonic() + self.KILL_GRACE_PERIOD,
                    )
                except (DockerException, RequestException):
                    logger.warning("Could not confirm one-shot container shutdown", exc_info=True)

            stdout, stderr, truncated = self._collect_logs_limited(
                container,
                policy.max_output_bytes,
            )
            if timed_out:
                stderr = (
                    f"{stderr.rstrip()}\nExecution timed out after "
                    f"{policy.timeout_seconds:g} seconds."
                ).strip()
                return ContainerResult(124, stdout, stderr, True, truncated)
            return ContainerResult(
                int(state.get("ExitCode", 1)), stdout, stderr, False, truncated
            )
        except (DockerException, RequestException) as exc:
            raise DockerRuntimeError(f"Container execution failed: {image_ref}") from exc
        finally:
            if container is not None:
                try:
                    container.remove(force=True)
                except NotFound:
                    pass
                except (DockerException, RequestException):
                    logger.exception(
                        "Failed to remove one-shot container %s; it may require janitor cleanup",
                        getattr(container, "id", "unknown"),
                    )

    def close(self) -> None:
        """Close the Docker client connection."""
        try:
            self._client.close()
        except (DockerException, RequestException) as exc:
            raise DockerRuntimeError("Could not close Docker client connection.") from exc
