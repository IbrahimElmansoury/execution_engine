import pytest

from execution_engine.policies import (
    CommandPolicy,
    DEFAULT_COMMAND_POLICIES,
    DEFAULT_POLICIES,
    DEFAULT_SESSION_POLICIES,
    ExecutionProfile,
    SessionPolicy,
)


def test_default_profiles_have_separate_session_and_command_policies():
    assert set(DEFAULT_SESSION_POLICIES) == set(ExecutionProfile)
    assert set(DEFAULT_COMMAND_POLICIES) == set(ExecutionProfile)
    assert DEFAULT_SESSION_POLICIES[ExecutionProfile.TEST].memory_limit == "512m"
    assert DEFAULT_COMMAND_POLICIES[ExecutionProfile.BUILD].timeout_seconds == 180
    assert DEFAULT_POLICIES[ExecutionProfile.ANALYSIS].network_disabled is True


def test_legacy_policy_converts_to_new_policy_types():
    legacy = DEFAULT_POLICIES[ExecutionProfile.TEST]
    assert legacy.to_session_policy().memory_limit == legacy.memory_limit
    assert legacy.to_command_policy().timeout_seconds == legacy.timeout_seconds


@pytest.mark.parametrize(
    "kwargs",
    [
        {"memory_limit": "0m", "nano_cpus": 1, "pids_limit": 1},
        {"memory_limit": "512m", "nano_cpus": 0, "pids_limit": 1},
        {"memory_limit": "512m", "nano_cpus": 1, "pids_limit": 0},
        {"memory_limit": "512m", "nano_cpus": True, "pids_limit": 1},
        {"memory_limit": "512m", "nano_cpus": 1, "pids_limit": 1, "idle_timeout_seconds": 20, "max_lifetime_seconds": 10},
    ],
)
def test_session_policy_rejects_invalid_limits(kwargs):
    defaults = {
        "memory_limit": "512m",
        "nano_cpus": 1,
        "pids_limit": 1,
    }
    defaults.update(kwargs)
    with pytest.raises(ValueError):
        SessionPolicy(**defaults)


def test_command_policy_rejects_invalid_timeout_and_output_limit():
    with pytest.raises(ValueError):
        CommandPolicy(timeout_seconds=0)
    with pytest.raises(ValueError):
        CommandPolicy(max_output_bytes=0)


@pytest.mark.parametrize("timeout", [float("nan"), float("inf"), -float("inf"), True, "5"])
def test_command_policy_rejects_non_finite_or_non_numeric_timeout(timeout):
    with pytest.raises(ValueError):
        CommandPolicy(timeout_seconds=timeout)


@pytest.mark.parametrize("timeout", [float("nan"), float("inf"), True, "10"])
def test_session_policy_rejects_invalid_lifetime_values(timeout):
    with pytest.raises(ValueError):
        SessionPolicy(
            memory_limit="512m",
            nano_cpus=1,
            pids_limit=10,
            idle_timeout_seconds=timeout,
            max_lifetime_seconds=100,
        )


def test_command_policy_caps_timeout_and_output_budget():
    with pytest.raises(ValueError, match="cannot exceed"):
        CommandPolicy(timeout_seconds=86_401)
    with pytest.raises(ValueError, match="max_output_bytes"):
        CommandPolicy(max_output_bytes=67_108_865)


def test_session_policy_caps_lifetime_and_tmpfs():
    with pytest.raises(ValueError, match="cannot exceed"):
        SessionPolicy("512m", 1, 10, max_lifetime_seconds=86_401)
    with pytest.raises(ValueError, match="tmpfs_size_bytes"):
        SessionPolicy("512m", 1, 10, tmpfs_size_bytes=4_294_967_297)
