"""Execution resource and command policies.

A container session owns long-lived resource constraints. Individual commands
have their own deadlines and output budgets. ``ExecutionPolicy`` remains as a
backwards-compatible policy for the original one-shot API.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from enum import StrEnum


class ExecutionProfile(StrEnum):
    TEST = "test"
    BUILD = "build"
    ANALYSIS = "analysis"


_MEMORY_LIMIT_RE = re.compile(r"^[1-9][0-9]*(?:b|k|kb|m|mb|g|gb|t|tb)?$", re.IGNORECASE)
MAX_COMMAND_TIMEOUT_SECONDS = 86_400
MAX_COMMAND_OUTPUT_BYTES = 67_108_864
MAX_SESSION_LIFETIME_SECONDS = 86_400
MAX_TMPFS_SIZE_BYTES = 4_294_967_296


def _validate_positive_finite_number(value: object, name: str) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(f"{name} must be finite and positive.")


def _validate_memory_limit(value: str) -> None:
    if (
        not isinstance(value, str)
        or value != value.strip()
        or not _MEMORY_LIMIT_RE.fullmatch(value)
    ):
        raise ValueError("Memory limit must be a positive Docker memory value, e.g. '512m' or '1g'.")


@dataclass(frozen=True, slots=True)
class SessionPolicy:
    """Constraints applied once when a persistent container is created."""

    memory_limit: str
    nano_cpus: int
    pids_limit: int
    network_disabled: bool = True
    read_only_rootfs: bool = True
    tmpfs_size_bytes: int = 536_870_912
    idle_timeout_seconds: float = 1_800
    max_lifetime_seconds: float = 21_600
    # Start the session in a *setup* phase with outbound network access, then
    # switch it off in place with ``ExecutionEngine.lock_network``. Only a
    # trusted orchestrator should enable this. It requires ``network_disabled``
    # because the end state of the session is "no external network".
    setup_network_enabled: bool = False

    def __post_init__(self) -> None:
        _validate_memory_limit(self.memory_limit)
        if (
            isinstance(self.nano_cpus, bool)
            or not isinstance(self.nano_cpus, int)
            or not 0 < self.nano_cpus <= 64_000_000_000
        ):
            raise ValueError("CPU limit must be between 1 and 64 CPUs.")
        if (
            isinstance(self.pids_limit, bool)
            or not isinstance(self.pids_limit, int)
            or not 0 < self.pids_limit <= 32_768
        ):
            raise ValueError("PID limit must be between 1 and 32768.")
        if not isinstance(self.network_disabled, bool):
            raise ValueError("network_disabled must be a boolean.")
        if not isinstance(self.read_only_rootfs, bool):
            raise ValueError("read_only_rootfs must be a boolean.")
        if not isinstance(self.setup_network_enabled, bool):
            raise ValueError("setup_network_enabled must be a boolean.")
        if self.setup_network_enabled and not self.network_disabled:
            raise ValueError(
                "setup_network_enabled requires network_disabled=True: the session "
                "ends its setup phase with no external network."
            )
        if (
            isinstance(self.tmpfs_size_bytes, bool)
            or not isinstance(self.tmpfs_size_bytes, int)
            or not 0 < self.tmpfs_size_bytes <= MAX_TMPFS_SIZE_BYTES
        ):
            raise ValueError(
                f"tmpfs_size_bytes must be between 1 and {MAX_TMPFS_SIZE_BYTES}."
            )
        _validate_positive_finite_number(
            self.idle_timeout_seconds, "idle_timeout_seconds"
        )
        _validate_positive_finite_number(
            self.max_lifetime_seconds, "max_lifetime_seconds"
        )
        if self.max_lifetime_seconds > MAX_SESSION_LIFETIME_SECONDS:
            raise ValueError(
                f"max_lifetime_seconds cannot exceed {MAX_SESSION_LIFETIME_SECONDS}."
            )
        if self.idle_timeout_seconds > self.max_lifetime_seconds:
            raise ValueError("Idle timeout cannot exceed maximum session lifetime.")


@dataclass(frozen=True, slots=True)
class CommandPolicy:
    """Limits for one process executed inside a persistent session."""

    timeout_seconds: float = 60
    max_output_bytes: int = 2_097_152

    def __post_init__(self) -> None:
        _validate_positive_finite_number(self.timeout_seconds, "Command timeout")
        if self.timeout_seconds > MAX_COMMAND_TIMEOUT_SECONDS:
            raise ValueError(
                f"Command timeout cannot exceed {MAX_COMMAND_TIMEOUT_SECONDS} seconds."
            )
        if (
            isinstance(self.max_output_bytes, bool)
            or not isinstance(self.max_output_bytes, int)
            or not 0 < self.max_output_bytes <= MAX_COMMAND_OUTPUT_BYTES
        ):
            raise ValueError(
                f"max_output_bytes must be between 1 and {MAX_COMMAND_OUTPUT_BYTES}."
            )


@dataclass(frozen=True, slots=True)
class ExecutionPolicy:
    """Legacy combined policy used by the one-shot container API.

    New code should use :class:`SessionPolicy` and :class:`CommandPolicy`.
    The class is intentionally retained so existing Engineering MCP callers
    do not need to change immediately.
    """

    timeout_seconds: float
    memory_limit: str
    nano_cpus: int
    pids_limit: int
    network_disabled: bool = True
    max_output_bytes: int = 2_097_152

    def __post_init__(self) -> None:
        _validate_positive_finite_number(self.timeout_seconds, "Timeout")
        if self.timeout_seconds > MAX_COMMAND_TIMEOUT_SECONDS:
            raise ValueError(
                f"Timeout cannot exceed {MAX_COMMAND_TIMEOUT_SECONDS} seconds."
            )
        _validate_memory_limit(self.memory_limit)
        if (
            isinstance(self.nano_cpus, bool)
            or not isinstance(self.nano_cpus, int)
            or not 0 < self.nano_cpus <= 64_000_000_000
        ):
            raise ValueError("CPU limit must be between 1 and 64 CPUs.")
        if (
            isinstance(self.pids_limit, bool)
            or not isinstance(self.pids_limit, int)
            or not 0 < self.pids_limit <= 32_768
        ):
            raise ValueError("Process limit must be between 1 and 32768.")
        if not isinstance(self.network_disabled, bool):
            raise ValueError("network_disabled must be a boolean.")
        if (
            isinstance(self.max_output_bytes, bool)
            or not isinstance(self.max_output_bytes, int)
            or not 0 < self.max_output_bytes <= MAX_COMMAND_OUTPUT_BYTES
        ):
            raise ValueError(
                f"max_output_bytes must be between 1 and {MAX_COMMAND_OUTPUT_BYTES}."
            )

    def to_session_policy(self) -> SessionPolicy:
        """Convert legacy container constraints into session constraints."""
        return SessionPolicy(
            memory_limit=self.memory_limit,
            nano_cpus=self.nano_cpus,
            pids_limit=self.pids_limit,
            network_disabled=self.network_disabled,
        )

    def to_command_policy(self) -> CommandPolicy:
        return CommandPolicy(
            timeout_seconds=self.timeout_seconds,
            max_output_bytes=self.max_output_bytes,
        )


DEFAULT_POLICIES: dict[ExecutionProfile, ExecutionPolicy] = {
    ExecutionProfile.TEST: ExecutionPolicy(
        timeout_seconds=60,
        memory_limit="512m",
        nano_cpus=1_000_000_000,
        pids_limit=128,
    ),
    ExecutionProfile.BUILD: ExecutionPolicy(
        timeout_seconds=180,
        memory_limit="1g",
        nano_cpus=2_000_000_000,
        pids_limit=256,
    ),
    ExecutionProfile.ANALYSIS: ExecutionPolicy(
        timeout_seconds=90,
        memory_limit="768m",
        nano_cpus=1_000_000_000,
        pids_limit=128,
    ),
}

DEFAULT_SESSION_POLICIES: dict[ExecutionProfile, SessionPolicy] = {
    profile: policy.to_session_policy()
    for profile, policy in DEFAULT_POLICIES.items()
}

DEFAULT_COMMAND_POLICIES: dict[ExecutionProfile, CommandPolicy] = {
    profile: policy.to_command_policy()
    for profile, policy in DEFAULT_POLICIES.items()
}
