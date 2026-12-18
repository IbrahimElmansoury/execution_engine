from __future__ import annotations

import pytest

from execution_engine.docker_runtime import DockerRuntime, DockerRuntimeError
from execution_engine.policies import CommandPolicy, ExecutionPolicy, SessionPolicy


class FakeContainer:
    def __init__(self, container_id="container-1"):
        self.id = container_id
        self.attrs = {"State": {"Status": "running"}}
        self.labels = {}
        self.removed = False
        self.killed = False
        self.stopped = False
        self.run_options = None

    def reload(self):
        return None

    def kill(self):
        self.killed = True
        self.attrs["State"]["Status"] = "exited"

    def stop(self, timeout=5):
        self.stopped = True
        self.attrs["State"]["Status"] = "exited"

    def remove(self, force=False):
        self.removed = True

    def logs(self, stdout=True, stderr=False, stream=False, follow=False):
        if stdout:
            return iter([b"out"]) if stream else b"out"
        return iter([b"err"]) if stream else b"err"


class FakeContainers:
    def __init__(self):
        self.items = {}
        self.last_options = None

    def run(self, **options):
        self.last_options = options
        container = FakeContainer()
        container.run_options = options
        container.labels = options.get("labels", {})
        if options.get("command") != DockerRuntime.KEEPALIVE_COMMAND:
            container.attrs["State"] = {"Status": "exited", "ExitCode": 0}
        self.items[container.id] = container
        return container

    def get(self, container_id):
        return self.items[container_id]

    def list(self, all=False, filters=None):
        return list(self.items.values())


class FakeAPI:
    def __init__(self, *, running=False, frames=None):
        self.running = running
        self.frames = frames or [(b"hello", b"warning")]
        self.last_exec_options = None

    def exec_create(self, container, **kwargs):
        self.last_exec_options = kwargs
        return {"Id": "exec-1"}

    def exec_start(self, exec_id, **kwargs):
        return iter(self.frames)

    def exec_inspect(self, exec_id):
        return {"Running": self.running, "ExitCode": None if self.running else 0}


class FakeImages:
    def get(self, image_ref):
        return {"image": image_ref}


class FakeClient:
    def __init__(self, api=None, security_options=None):
        self.api = api or FakeAPI()
        self.containers = FakeContainers()
        self.images = FakeImages()
        self.security_options = security_options or []

    def info(self):
        return {"SecurityOptions": self.security_options}

    def ping(self):
        return True

    def close(self):
        return None


def _fake_runtime(api=None, security_options=None):
    client = FakeClient(api=api, security_options=security_options)
    return DockerRuntime(client=client), client


def test_create_persistent_container_applies_security_and_resource_options(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime, client = _fake_runtime()

    container_id = runtime.create_session_container(
        image_ref="nextcommit/python-runner:3.14",
        workspace_path=workspace,
        session_id="a" * 32,
        workspace_id="b" * 32,
        environment="python-3.14",
        policy=SessionPolicy("512m", 1_000_000_000, 128),
        profile="test",
        owner_id="e" * 32,
    )

    options = client.containers.last_options
    assert container_id == "container-1"
    assert options["detach"] is True
    assert options["read_only"] is True
    assert options["cap_drop"] == ["ALL"]
    assert options["network_disabled"] is True
    assert options["mem_limit"] == "512m"
    assert options["memswap_limit"] == "512m"
    assert options["log_config"]["type"] == "json-file"
    assert options["log_config"]["config"]["max-size"] == "10m"
    assert options["pids_limit"] == 128
    assert options["volumes"][str(workspace.resolve())]["bind"] == "/workspace"
    assert options["labels"][DockerRuntime.MANAGED_LABEL] == "true"


def test_execute_in_container_collects_separate_streams(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime, client = _fake_runtime()
    runtime.create_session_container(
        image_ref="image",
        workspace_path=workspace,
        session_id="a" * 32,
        workspace_id="b" * 32,
        environment="python-3.14",
        policy=SessionPolicy("512m", 1, 10),
        profile="test",
        owner_id="e" * 32,
    )

    result = runtime.execute_in_container(
        container_id="container-1",
        command=["python", "--version"],
        policy=CommandPolicy(timeout_seconds=2, max_output_bytes=1024),
        workdir="/workspace",
    )

    assert result.exit_code == 0
    assert result.stdout == "hello"
    assert result.stderr == "warning"
    assert result.timed_out is False
    assert client.api.last_exec_options["workdir"] == "/workspace"
    assert client.api.last_exec_options["cmd"] == [
        "sh", "-c", 'exec "$@"', "nextcommit-exec", "python", "--version"
    ]


def test_execute_in_container_caps_output(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime, _client = _fake_runtime(FakeAPI(frames=[(b"abcdefgh", b"12345678")]))
    runtime.create_session_container(
        image_ref="image",
        workspace_path=workspace,
        session_id="a" * 32,
        workspace_id="b" * 32,
        environment="python-3.14",
        policy=SessionPolicy("512m", 1, 10),
        profile="test",
        owner_id="e" * 32,
    )
    result = runtime.execute_in_container(
        container_id="container-1",
        command=["echo", "large"],
        policy=CommandPolicy(timeout_seconds=2, max_output_bytes=10),
    )
    assert len(result.stdout.encode()) + len(result.stderr.encode()) <= 10
    assert result.output_truncated is True


def test_execute_in_container_timeout_kills_container(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime, client = _fake_runtime(FakeAPI(running=True, frames=[]))
    runtime.create_session_container(
        image_ref="image",
        workspace_path=workspace,
        session_id="a" * 32,
        workspace_id="b" * 32,
        environment="python-3.14",
        policy=SessionPolicy("512m", 1, 10),
        profile="test",
        owner_id="e" * 32,
    )
    result = runtime.execute_in_container(
        container_id="container-1",
        command=["sleep", "30"],
        policy=CommandPolicy(timeout_seconds=0.05, max_output_bytes=100),
    )
    assert result.timed_out is True
    assert result.exit_code == 124
    assert client.containers.items["container-1"].killed is True


def test_run_container_remains_backward_compatible(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime, client = _fake_runtime()
    result = runtime.run_container(
        image_ref="image",
        command=["python", "--version"],
        policy=ExecutionPolicy(2, "512m", 1, 10),
        workspace_path=workspace,
    )
    container = client.containers.items["container-1"]
    assert result.exit_code == 0
    assert result.stdout == "out"
    assert result.stderr == "err"
    assert container.removed is True


def test_command_validation_rejects_empty_and_nul_arguments(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime, _client = _fake_runtime()
    with pytest.raises(ValueError):
        runtime.execute_in_container(
            container_id="container-1",
            command=[],
            policy=CommandPolicy(),
        )
    with pytest.raises(ValueError):
        runtime.execute_in_container(
            container_id="container-1",
            command=["echo", "bad\x00arg"],
            policy=CommandPolicy(),
        )


def test_remove_container_refuses_unmanaged_container():
    runtime, client = _fake_runtime()
    container = FakeContainer("foreign-container")
    container.labels = {"owner": "other-service"}
    client.containers.items[container.id] = container

    with pytest.raises(DockerRuntimeError, match="not created by this Execution Engine"):
        runtime.remove_container(container.id)

    assert container.removed is False


def test_rootless_docker_uses_container_root_mapped_to_service_user(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime, client = _fake_runtime(security_options=["name=rootless", "name=seccomp"])

    container_id = runtime.create_session_container(
        image_ref="nextcommit/python-runner:3.14",
        workspace_path=workspace,
        session_id="c" * 32,
        workspace_id="d" * 32,
        environment="python-3.14",
        policy=SessionPolicy("512m", 1_000_000_000, 128),
        profile="test",
        owner_id="e" * 32,
    )

    assert container_id == "container-1"
    assert client.containers.last_options["user"] == "0:0"


def test_remove_container_refuses_container_owned_by_another_engine():
    runtime, client = _fake_runtime()
    container = FakeContainer("foreign-engine-container")
    container.labels = {
        DockerRuntime.MANAGED_LABEL: "true",
        DockerRuntime.OWNER_LABEL: "a" * 32,
    }
    client.containers.items[container.id] = container

    with pytest.raises(DockerRuntimeError, match="another Engine state root"):
        runtime.remove_container(container.id, expected_owner_id="b" * 32)

    assert container.removed is False


def test_rootful_userns_remap_is_rejected_instead_of_failing_bind_mount_silently(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime, _client = _fake_runtime(security_options=["name=userns"] )

    with pytest.raises(DockerRuntimeError, match="userns-remap is not supported"):
        runtime.create_session_container(
            image_ref="image",
            workspace_path=workspace,
            session_id="f" * 32,
            workspace_id="e" * 32,
            environment="python-3.14",
            policy=SessionPolicy("512m", 1, 10),
            profile="test",
            owner_id="d" * 32,
        )
