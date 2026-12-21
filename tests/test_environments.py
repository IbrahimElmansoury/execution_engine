from __future__ import annotations

import pytest

from execution_engine import (
    CacheScope,
    CacheSpec,
    EnvironmentRegistry,
    EnvironmentSpec,
    ExecutionEnvironment,
    ReadyCheck,
    ServiceSpec,
    SessionPolicy,
    ToolCategory,
    builtin_environments,
)


def test_builtin_registry_matches_legacy_enum_and_has_workspace_caches():
    registry = builtin_environments()
    assert set(registry.keys()) == {e.value for e in ExecutionEnvironment}
    assert registry.get(ExecutionEnvironment.PYTHON_314).image_ref == "nextcommit/python-runner:3.14"
    spring = registry.get("spring-jdk21")
    assert spring.env["MAVEN_ARGS"] == "-Dmaven.repo.local=/cache/m2"
    assert {c.mount_path for c in spring.caches} == {"/cache/m2", "/cache/gradle"}
    assert all(c.scope is CacheScope.WORKSPACE for c in spring.caches)
    assert spring.tools["mvn"] is ToolCategory.BUILD


def test_registry_rejects_unknown_duplicate_and_non_spec():
    registry = EnvironmentRegistry([EnvironmentSpec(key="a", image_ref="img")])
    with pytest.raises(ValueError, match="Unsupported execution environment"):
        registry.get("missing")
    with pytest.raises(ValueError, match="already registered"):
        registry.register(EnvironmentSpec(key="a", image_ref="other"))
    registry.register(EnvironmentSpec(key="a", image_ref="other"), replace=True)
    assert registry.get("a").image_ref == "other"
    with pytest.raises(ValueError):
        registry.register("not a spec")  # type: ignore[arg-type]
    assert "a" in registry and "b" not in registry and 3 not in registry


def test_legacy_image_registry_becomes_minimal_specs():
    registry = EnvironmentRegistry.from_image_registry({"python-3.14": "python-image"})
    spec = registry.get("python-3.14")
    assert spec.image_ref == "python-image"
    assert spec.caches == () and spec.services == () and not spec.needs_private_network


@pytest.mark.parametrize("key", ["", "Upper", "../x", "a b", "x" * 65])
def test_environment_key_is_validated(key):
    with pytest.raises(ValueError):
        EnvironmentSpec(key=key, image_ref="img")


def test_env_names_values_and_limits_are_validated():
    with pytest.raises(ValueError):
        EnvironmentSpec(key="a", image_ref="i", env={"1BAD": "x"})
    with pytest.raises(ValueError):
        EnvironmentSpec(key="a", image_ref="i", env={"OK": "x\x00"})
    with pytest.raises(ValueError):
        EnvironmentSpec(key="a", image_ref="i", env={"OK": "x" * 5000})
    with pytest.raises(ValueError):
        EnvironmentSpec(key="a", image_ref="i", env={f"V{i}": "1" for i in range(65)})


def test_cache_names_must_be_unique_and_safe():
    with pytest.raises(ValueError):
        CacheSpec("../etc")
    with pytest.raises(ValueError):
        EnvironmentSpec(key="a", image_ref="i", caches=(CacheSpec("m2"), CacheSpec("m2")))
    assert CacheSpec("m2").mount_path == "/cache/m2"
    assert CacheSpec("m2", "shared_readonly").scope is CacheScope.SHARED_READONLY


def test_service_references_are_resolved_and_checked():
    db = ServiceSpec(name="db", image_ref="postgres:16", environment={"POSTGRES_PASSWORD": "x"})
    spec = EnvironmentSpec(
        key="a",
        image_ref="i",
        env={"DB_URL": "jdbc:postgresql://{service:db}:5432/app"},
        services=(db,),
    )
    assert spec.needs_private_network
    assert spec.resolve_env({"db": "host-db"}) == {"DB_URL": "jdbc:postgresql://host-db:5432/app"}
    with pytest.raises(ValueError, match="unknown service"):
        EnvironmentSpec(key="a", image_ref="i", env={"X": "{service:nope}"})
    with pytest.raises(ValueError):
        EnvironmentSpec(key="a", image_ref="i", services=(db, db))


def test_service_spec_validation():
    with pytest.raises(ValueError):
        ServiceSpec(name="Bad_Name", image_ref="img")
    with pytest.raises(ValueError):
        ServiceSpec(name="db", image_ref="")
    with pytest.raises(ValueError):
        ServiceSpec(name="db", image_ref="img", memory_limit="lots")
    with pytest.raises(ValueError):
        ServiceSpec(name="db", image_ref="img", tmpfs={"relative": "rw"})
    with pytest.raises(ValueError):
        ServiceSpec(name="db", image_ref="img", user="root; rm -rf /")


def test_ready_check_http_builds_a_curl_probe():
    check = ReadyCheck.http(8080, "/actuator/health", timeout_seconds=5)
    assert check.command[0] == "curl"
    assert check.command[-1] == "http://127.0.0.1:8080/actuator/health"
    with pytest.raises(ValueError):
        ReadyCheck.http(0)
    with pytest.raises(ValueError):
        ReadyCheck.http(80, "no-slash")
    with pytest.raises(ValueError):
        ReadyCheck(command=())
    with pytest.raises(ValueError):
        ReadyCheck(command=("true",), timeout_seconds=0)


def test_setup_network_requires_network_disabled_end_state():
    SessionPolicy("512m", 1_000_000_000, 128, setup_network_enabled=True)
    with pytest.raises(ValueError, match="network_disabled"):
        SessionPolicy(
            "512m", 1_000_000_000, 128, network_disabled=False, setup_network_enabled=True
        )
