"""Declarative execution environments.

An :class:`EnvironmentSpec` describes *what a session looks like* the way a
``devcontainer.json`` does: which image, which tools are expected, extra
environment variables, persistent caches, and optional sidecar services.

Specs are **trusted platform configuration**. They must never be loaded from a
submission repository, because a spec controls images, mounts and commands that
run next to untrusted code. Register specs in the backend at start-up and refer
to them by key.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

KEY_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
NAME_RE = re.compile(r"[a-z][a-z0-9-]{0,30}")
ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
CACHE_PATH_RE = re.compile(r"/cache/[a-z][a-z0-9-]{0,30}")
SERVICE_REF_RE = re.compile(r"\{service:([a-z][a-z0-9-]{0,30})\}")
MAX_ENV_VARS = 64
MAX_ENV_VALUE_BYTES = 4_096


class ToolCategory(StrEnum):
    RUNTIME = "runtime"
    PACKAGE_MANAGER = "package_manager"
    TESTING = "testing"
    BUILD = "build"
    CODE_QUALITY = "code_quality"
    TYPE_CHECKING = "type_checking"
    SECURITY = "security"
    AUTOMATION = "automation"
    PERFORMANCE = "performance"
    DIAGNOSTICS = "diagnostics"


class CacheScope(StrEnum):
    """Where a cache lives and who may write to it.

    ``WORKSPACE`` caches are writable and private to one workspace, so a
    submission can only poison its own cache. They survive closing and
    re-creating sessions for that workspace and are deleted with it.

    ``SHARED_READONLY`` caches are mounted read-only into every session of the
    environment. Only a trusted operator populates them (see
    ``ExecutionEngine.shared_cache_path``). They are never writable by
    submissions, which prevents one student's code from tampering with the
    dependencies another student's run will load.
    """

    WORKSPACE = "workspace"
    SHARED_READONLY = "shared_readonly"


def _validate_env(mapping: Mapping[str, str], label: str) -> dict[str, str]:
    if not isinstance(mapping, Mapping):
        raise ValueError(f"{label} must be a mapping of strings.")
    if len(mapping) > MAX_ENV_VARS:
        raise ValueError(f"{label} may contain at most {MAX_ENV_VARS} variables.")
    cleaned: dict[str, str] = {}
    for name, value in mapping.items():
        if not isinstance(name, str) or not ENV_NAME_RE.fullmatch(name):
            raise ValueError(f"Invalid environment variable name in {label}: {name!r}")
        if not isinstance(value, str) or "\x00" in value:
            raise ValueError(f"Invalid value for {name} in {label}.")
        if len(value.encode("utf-8")) > MAX_ENV_VALUE_BYTES:
            raise ValueError(f"Value for {name} in {label} is too large.")
        cleaned[name] = value
    return cleaned


def _validate_argv(command: Iterable[str], label: str) -> tuple[str, ...]:
    argv = tuple(command)
    if not argv or len(argv) > 64 or not all(isinstance(a, str) and a for a in argv):
        raise ValueError(f"{label} must be a non-empty argv list of non-empty strings.")
    if any("\x00" in a for a in argv):
        raise ValueError(f"{label} cannot contain NUL characters.")
    return argv


@dataclass(frozen=True, slots=True)
class ReadyCheck:
    """A command that exits 0 once a process or service is ready.

    The command runs inside the container being checked. Use :meth:`http` for
    the common "does this port answer over HTTP" case; it relies on ``curl``,
    which the bundled runner images include.
    """

    command: tuple[str, ...]
    timeout_seconds: float = 60.0
    interval_seconds: float = 1.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "command", _validate_argv(self.command, "ReadyCheck.command"))
        for label, value, upper in (
            ("timeout_seconds", self.timeout_seconds, 600),
            ("interval_seconds", self.interval_seconds, 60),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not 0 < value <= upper
            ):
                raise ValueError(f"{label} must be between 0 and {upper} seconds.")

    @classmethod
    def http(
        cls,
        port: int,
        path: str = "/",
        *,
        timeout_seconds: float = 60.0,
        interval_seconds: float = 1.0,
    ) -> ReadyCheck:
        if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65_536:
            raise ValueError("port must be between 1 and 65535.")
        if not isinstance(path, str) or not path.startswith("/") or "\x00" in path:
            raise ValueError("path must start with '/'.")
        return cls(
            command=(
                "curl", "-fsS", "-o", "/dev/null", "--max-time", "2",
                f"http://127.0.0.1:{port}{path}",
            ),
            timeout_seconds=timeout_seconds,
            interval_seconds=interval_seconds,
        )


@dataclass(frozen=True, slots=True)
class CacheSpec:
    """A persistent cache directory mounted below ``/cache``."""

    name: str
    scope: CacheScope = CacheScope.WORKSPACE

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not NAME_RE.fullmatch(self.name):
            raise ValueError("Cache name must match [a-z][a-z0-9-]{0,30}.")
        object.__setattr__(self, "scope", CacheScope(self.scope))

    @property
    def mount_path(self) -> str:
        return f"/cache/{self.name}"


@dataclass(frozen=True, slots=True)
class ServiceSpec:
    """A sidecar container (database, message broker...) for one session.

    Sidecars live on the session's private ``internal`` network and are
    reachable from the session container by their generated container name.
    Reference that name from environment values with ``{service:<name>}``.
    They get the same hardening as session containers (capabilities dropped,
    no-new-privileges, memory/CPU/PID limits, read-only rootfs) unless the spec
    explicitly relaxes ``read_only``/``user``/``tmpfs`` for an image that needs it.
    """

    name: str
    image_ref: str
    environment: Mapping[str, str] = field(default_factory=dict)
    command: tuple[str, ...] | None = None
    ready: ReadyCheck | None = None
    memory_limit: str = "512m"
    nano_cpus: int = 1_000_000_000
    pids_limit: int = 256
    user: str | None = None
    read_only: bool = True
    tmpfs: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not NAME_RE.fullmatch(self.name):
            raise ValueError("Service name must match [a-z][a-z0-9-]{0,30}.")
        if not isinstance(self.image_ref, str) or not self.image_ref.strip():
            raise ValueError("Service image_ref must be a non-empty string.")
        object.__setattr__(
            self, "environment", _validate_env(self.environment, "ServiceSpec.environment")
        )
        if self.command is not None:
            object.__setattr__(self, "command", _validate_argv(self.command, "ServiceSpec.command"))
        # Reuse the session policy validators for resource limits.
        from execution_engine.policies import SessionPolicy

        SessionPolicy(self.memory_limit, self.nano_cpus, self.pids_limit)
        if self.user is not None and (
            not isinstance(self.user, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+(:[A-Za-z0-9_.-]+)?", self.user)
        ):
            raise ValueError("Service user must be a name or uid[:gid] value.")
        if not isinstance(self.read_only, bool):
            raise ValueError("read_only must be a boolean.")
        tmpfs = {}
        for path, options in dict(self.tmpfs).items():
            if not isinstance(path, str) or not path.startswith("/") or ".." in path.split("/"):
                raise ValueError("Service tmpfs paths must be absolute container paths.")
            if not isinstance(options, str) or "\x00" in options:
                raise ValueError("Service tmpfs options must be strings.")
            tmpfs[path] = options
        object.__setattr__(self, "tmpfs", tmpfs)


@dataclass(frozen=True, slots=True)
class EnvironmentSpec:
    """Everything the engine needs to build one kind of session."""

    key: str
    image_ref: str
    tools: Mapping[str, ToolCategory] = field(default_factory=dict)
    env: Mapping[str, str] = field(default_factory=dict)
    setup_env: Mapping[str, str] = field(default_factory=dict)
    caches: tuple[CacheSpec, ...] = ()
    services: tuple[ServiceSpec, ...] = ()
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not KEY_RE.fullmatch(self.key):
            raise ValueError("Environment key must match [a-z0-9][a-z0-9._-]{0,63}.")
        if not isinstance(self.image_ref, str) or not self.image_ref.strip():
            raise ValueError("image_ref must be a non-empty string.")
        object.__setattr__(self, "env", _validate_env(self.env, "EnvironmentSpec.env"))
        object.__setattr__(
            self, "setup_env", _validate_env(self.setup_env, "EnvironmentSpec.setup_env")
        )
        object.__setattr__(
            self, "tools", {str(n): ToolCategory(c) for n, c in dict(self.tools).items()}
        )
        object.__setattr__(self, "caches", tuple(self.caches))
        object.__setattr__(self, "services", tuple(self.services))
        names = [cache.name for cache in self.caches]
        if len(set(names)) != len(names) or not all(isinstance(c, CacheSpec) for c in self.caches):
            raise ValueError("Cache names must be unique CacheSpec entries.")
        if len(self.caches) > 8 or len(self.services) > 4:
            raise ValueError("At most 8 caches and 4 services per environment.")
        service_names = [s.name for s in self.services]
        if len(set(service_names)) != len(service_names) or not all(
            isinstance(s, ServiceSpec) for s in self.services
        ):
            raise ValueError("Service names must be unique ServiceSpec entries.")
        for value in [*self.env.values(), *self.setup_env.values()]:
            for ref in SERVICE_REF_RE.findall(value):
                if ref not in service_names:
                    raise ValueError(f"Environment references unknown service: {ref}")

    @property
    def needs_private_network(self) -> bool:
        return bool(self.services)

    def resolve_env(self, service_hosts: Mapping[str, str]) -> dict[str, str]:
        """Return ``env`` with ``{service:name}`` replaced by container hostnames."""
        return {
            name: SERVICE_REF_RE.sub(lambda m: service_hosts[m.group(1)], value)
            for name, value in self.env.items()
        }

    def resolve_setup_env(self, service_hosts: Mapping[str, str]) -> dict[str, str]:
        return {
            name: SERVICE_REF_RE.sub(lambda m: service_hosts[m.group(1)], value)
            for name, value in self.setup_env.items()
        }


class EnvironmentRegistry:
    """A mutable collection of trusted environment specs, looked up by key."""

    def __init__(self, specs: Iterable[EnvironmentSpec] = ()):
        self._specs: dict[str, EnvironmentSpec] = {}
        for spec in specs:
            self.register(spec)

    def register(self, spec: EnvironmentSpec, *, replace: bool = False) -> None:
        if not isinstance(spec, EnvironmentSpec):
            raise ValueError("Only EnvironmentSpec instances can be registered.")
        if spec.key in self._specs and not replace:
            raise ValueError(f"Environment already registered: {spec.key}")
        self._specs[spec.key] = spec

    def get(self, key: object) -> EnvironmentSpec:
        # str(Enum) subclasses compare equal to their values, so enum members work.
        text = key.value if hasattr(key, "value") else key
        spec = self._specs.get(text) if isinstance(text, str) else None
        if spec is None:
            raise ValueError(f"Unsupported execution environment: {key}")
        return spec

    def __contains__(self, key: object) -> bool:
        text = key.value if hasattr(key, "value") else key
        return isinstance(text, str) and text in self._specs

    def keys(self) -> tuple[str, ...]:
        return tuple(self._specs)

    def image_registry(self) -> dict[str, str]:
        return {key: spec.image_ref for key, spec in self._specs.items()}

    @classmethod
    def from_image_registry(cls, images: Mapping[object, str]) -> EnvironmentRegistry:
        """Build a minimal registry from the legacy ``{key: image}`` mapping."""
        registry = cls()
        for key, image in images.items():
            text = key.value if hasattr(key, "value") else key
            registry.register(EnvironmentSpec(key=str(text), image_ref=image))
        return registry


PYTHON_TOOLS = {
    "python": ToolCategory.RUNTIME,
    "pip": ToolCategory.PACKAGE_MANAGER,
    "uv": ToolCategory.PACKAGE_MANAGER,
    "poetry": ToolCategory.PACKAGE_MANAGER,
    "pipenv": ToolCategory.PACKAGE_MANAGER,
    "pdm": ToolCategory.PACKAGE_MANAGER,
    "pytest": ToolCategory.TESTING,
    "coverage": ToolCategory.TESTING,
    "mutmut": ToolCategory.TESTING,
    "ruff": ToolCategory.CODE_QUALITY,
    "flake8": ToolCategory.CODE_QUALITY,
    "pylint": ToolCategory.CODE_QUALITY,
    "mypy": ToolCategory.TYPE_CHECKING,
    "bandit": ToolCategory.SECURITY,
    "tox": ToolCategory.AUTOMATION,
    "nox": ToolCategory.AUTOMATION,
    "locust": ToolCategory.PERFORMANCE,
}

SPRING_TOOLS = {
    "java": ToolCategory.RUNTIME,
    "javac": ToolCategory.RUNTIME,
    "mvn": ToolCategory.BUILD,
    "gradle": ToolCategory.BUILD,
    "jcmd": ToolCategory.DIAGNOSTICS,
    "jstack": ToolCategory.DIAGNOSTICS,
    "jmap": ToolCategory.DIAGNOSTICS,
    "jfr": ToolCategory.DIAGNOSTICS,
}


def builtin_environments() -> EnvironmentRegistry:
    """The two environments shipped with the engine, with workspace caches.

    Dependency downloads land in ``/cache/*`` (a per-workspace directory on the
    host) instead of the 512 MiB RAM-backed ``/tmp``. A trusted orchestrator
    runs the install/resolve step in a setup-phase session (network allowed),
    calls ``lock_network``, and the offline test/build commands then reuse the
    same cache in the same session or in a later one.
    """
    return EnvironmentRegistry(
        [
            EnvironmentSpec(
                key="python-3.14",
                image_ref="nextcommit/python-runner:3.14",
                tools=PYTHON_TOOLS,
                env={"UV_CACHE_DIR": "/cache/uv", "PIP_CACHE_DIR": "/cache/pip"},
                caches=(CacheSpec("uv"), CacheSpec("pip")),
                description="CPython 3.14 with pytest, coverage, ruff, mypy and friends.",
            ),
            EnvironmentSpec(
                key="spring-jdk21",
                image_ref="nextcommit/spring-runner:jdk21",
                tools=SPRING_TOOLS,
                env={
                    "MAVEN_ARGS": "-Dmaven.repo.local=/cache/m2",
                    "GRADLE_USER_HOME": "/cache/gradle",
                },
                caches=(CacheSpec("m2"), CacheSpec("gradle")),
                description="Temurin JDK 21 with Maven and Gradle.",
            ),
        ]
    )
