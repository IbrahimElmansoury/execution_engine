"""DockerRuntime networking, sidecar and cache-mount behaviour against fake docker-py."""

from __future__ import annotations

import pytest
from docker.errors import NotFound
from test_docker_runtime import FakeAPI, FakeClient

from execution_engine.docker_runtime import DockerRuntime, DockerRuntimeError
from execution_engine.environments import ReadyCheck, ServiceSpec
from execution_engine.policies import SessionPolicy

SESSION = "a" * 32
OWNER = "e" * 32


class FakeNetwork:
    def __init__(self, name, labels, internal):
        self.name = name
        self.attrs = {"Labels": labels, "Internal": internal}
        self.connected = []
        self.disconnected = []
        self.removed = False

    def reload(self):
        return None

    def connect(self, container):
        self.connected.append(container)

    def disconnect(self, container, force=False):
        self.disconnected.append((container, force))

    def remove(self):
        self.removed = True


class FakeNetworks:
    def __init__(self):
        self.items = {}
        self.create_kwargs = []

    def create(self, name, **kwargs):
        self.create_kwargs.append({"name": name, **kwargs})
        self.items[name] = FakeNetwork(name, kwargs["labels"], kwargs["internal"])
        return self.items[name]

    def get(self, name):
        if name not in self.items:
            raise NotFound("no such network")
        return self.items[name]

    def list(self, filters=None):
        return list(self.items.values())


def _runtime(api=None):
    client = FakeClient(api=api)
    client.networks = FakeNetworks()
    return DockerRuntime(client=client), client


def _create_session_container(runtime, workspace, **extra):
    return runtime.create_session_container(
        image_ref="img",
        workspace_path=workspace,
        session_id=SESSION,
        workspace_id="b" * 32,
        environment="python-3.14",
        policy=SessionPolicy("512m", 1_000_000_000, 128),
        profile="test",
        owner_id=OWNER,
        **extra,
    )


def test_network_option_replaces_network_disabled(tmp_path):
    workspace = tmp_path / "w"
    workspace.mkdir()
    runtime, client = _runtime()
    _create_session_container(runtime, workspace, network="nextcommit-net-aaaaaaaaaaaa-internal")
    options = client.containers.last_options
    assert options["network"] == "nextcommit-net-aaaaaaaaaaaa-internal"
    assert "network_disabled" not in options  # docker rejects the combination


def test_extra_volumes_and_environment_are_merged(tmp_path):
    workspace = tmp_path / "w"
    workspace.mkdir()
    cache = tmp_path / "cache"
    cache.mkdir()
    runtime, client = _runtime()
    _create_session_container(
        runtime,
        workspace,
        extra_volumes={str(cache): {"bind": "/cache/m2", "mode": "rw"}},
        extra_environment={"MAVEN_ARGS": "-Dmaven.repo.local=/cache/m2"},
    )
    options = client.containers.last_options
    assert options["volumes"][str(cache)] == {"bind": "/cache/m2", "mode": "rw"}
    assert str(workspace.resolve()) in options["volumes"]  # workspace mount is kept
    assert options["environment"]["MAVEN_ARGS"] == "-Dmaven.repo.local=/cache/m2"
    assert options["environment"]["HOME"] == DockerRuntime.BASE_ENVIRONMENT["HOME"]
    assert options["network_disabled"] is True  # default stays locked down


def test_create_network_is_labeled_and_validates_names():
    runtime, client = _runtime()
    name = DockerRuntime.network_name(SESSION, "internal")
    runtime.create_network(name=name, internal=True, session_id=SESSION, owner_id=OWNER)
    call = client.networks.create_kwargs[0]
    assert call["internal"] is True and call["driver"] == "bridge"
    assert call["labels"][DockerRuntime.MANAGED_LABEL] == "true"
    assert call["labels"][DockerRuntime.OWNER_LABEL] == OWNER
    assert call["labels"][DockerRuntime.SESSION_LABEL] == SESSION
    for bad in ("bridge", "host", "nextcommit-net-xyz-internal", "nextcommit-net-aaaaaaaaaaaa-1"):
        with pytest.raises(ValueError):
            runtime.create_network(name=bad, internal=True, session_id=SESSION, owner_id=OWNER)
    with pytest.raises(ValueError):
        runtime.create_network(name=name, internal=True, session_id="nope", owner_id=OWNER)


def test_disconnect_forces_and_tolerates_missing_network():
    runtime, client = _runtime()
    name = DockerRuntime.network_name(SESSION, "egress")
    runtime.create_network(name=name, internal=False, session_id=SESSION, owner_id=OWNER)
    runtime.connect_network("c1", name)
    runtime.disconnect_network("c1", name)
    assert client.networks.items[name].connected == ["c1"]
    assert client.networks.items[name].disconnected == [("c1", True)]
    runtime.disconnect_network("c1", "nextcommit-net-bbbbbbbbbbbb-egress")  # NotFound is fine
    with pytest.raises(DockerRuntimeError):
        runtime.connect_network("c1", "nextcommit-net-bbbbbbbbbbbb-egress")


def test_container_networks_reads_attached_networks():
    runtime, client = _runtime()
    container = client.containers.run(image="i", command=DockerRuntime.KEEPALIVE_COMMAND, labels={})
    container.attrs["NetworkSettings"] = {"Networks": {"b": {}, "a": {}}}
    assert runtime.container_networks(container.id) == ("a", "b")
    container.attrs["NetworkSettings"] = {"Networks": {}}
    assert runtime.container_networks(container.id) == ()


def test_remove_network_checks_labels_and_owner():
    runtime, client = _runtime()
    mine = DockerRuntime.network_name(SESSION, "internal")
    runtime.create_network(name=mine, internal=True, session_id=SESSION, owner_id=OWNER)
    with pytest.raises(DockerRuntimeError, match="another Engine"):
        runtime.remove_network(mine, expected_owner_id="f" * 32)
    assert client.networks.items[mine].removed is False
    runtime.remove_network(mine, expected_owner_id=OWNER)
    assert client.networks.items[mine].removed is True

    foreign = FakeNetwork("some-user-net", {}, False)
    client.networks.items["some-user-net"] = foreign
    with pytest.raises(DockerRuntimeError, match="not created by this"):
        runtime.remove_network("some-user-net")
    assert foreign.removed is False
    runtime.remove_network("missing-net")  # harmless


def test_list_managed_networks_is_owner_scoped():
    runtime, client = _runtime()
    runtime.create_network(
        name=DockerRuntime.network_name(SESSION, "internal"),
        internal=True,
        session_id=SESSION,
        owner_id=OWNER,
    )
    other = "c" * 32
    runtime.create_network(
        name=DockerRuntime.network_name(other, "internal"),
        internal=True,
        session_id=other,
        owner_id="d" * 32,
    )
    names = [n.name for n in runtime.list_managed_networks(owner_id=OWNER)]
    assert names == [DockerRuntime.network_name(SESSION, "internal")]


def test_service_container_is_hardened_and_labeled():
    runtime, client = _runtime()
    spec = ServiceSpec(
        name="db",
        image_ref="postgres:16",
        environment={"POSTGRES_PASSWORD": "pw"},
        user="postgres",
        read_only=True,
        tmpfs={"/var/run/postgresql": "rw,size=1m"},
        ready=ReadyCheck(("pg_isready",)),
    )
    network = DockerRuntime.network_name(SESSION, "internal")
    runtime.create_service_container(
        spec=spec, session_id=SESSION, owner_id=OWNER, network=network, environment={"X": "1"}
    )
    options = client.containers.last_options
    assert options["name"] == f"nextcommit-exec-{SESSION[:12]}-db"
    assert options["network"] == network
    assert options["cap_drop"] == ["ALL"]
    assert options["security_opt"] == ["no-new-privileges:true"]
    assert options["read_only"] is True
    assert options["user"] == "postgres"
    assert options["environment"] == {"POSTGRES_PASSWORD": "pw", "X": "1"}
    assert "/tmp" in options["tmpfs"] and "/var/run/postgresql" in options["tmpfs"]
    assert "volumes" not in options and "ports" not in options  # no host mounts, no published ports
    assert "privileged" not in options
    assert options["labels"][DockerRuntime.KIND_LABEL] == "service"
    assert options["labels"][DockerRuntime.SERVICE_LABEL] == "db"
    assert options["labels"][DockerRuntime.OWNER_LABEL] == OWNER


def test_run_check_returns_exit_code_or_none_on_timeout():
    runtime, client = _runtime(api=FakeAPI(running=False))
    container = client.containers.run(image="i", command=DockerRuntime.KEEPALIVE_COMMAND, labels={})
    assert runtime.run_check(container.id, ["true"], timeout_seconds=1) == 0
    assert client.api.last_exec_options["cmd"][:3] == ["sh", "-c", 'exec "$@"']
    assert client.api.last_exec_options["cmd"][-1] == "true"

    runtime, client = _runtime(api=FakeAPI(running=True))
    container = client.containers.run(image="i", command=DockerRuntime.KEEPALIVE_COMMAND, labels={})
    assert runtime.run_check(container.id, ["sleep", "9"], timeout_seconds=0.05) is None

    container.attrs["State"]["Status"] = "exited"
    with pytest.raises(DockerRuntimeError, match="not running"):
        runtime.run_check(container.id, ["true"], timeout_seconds=1)
