from pathlib import Path

import pytest

from execution_engine.workspace import WorkspaceError, WorkspaceManager


def test_workspace_persists_and_is_recovered_after_manager_restart(tmp_path: Path):
    source = tmp_path / "submission"
    source.mkdir()
    (source / "app.py").write_text("print('hi')\n", encoding="utf-8")
    workspace_root = tmp_path / "state" / "workspaces"

    first = WorkspaceManager(root_dir=workspace_root)
    info = first.create_workspace(source)
    workspace_path = first.get_workspace_path(info.workspace_id)
    (workspace_path / "agent-created.txt").write_text("persisted", encoding="utf-8")

    second = WorkspaceManager(root_dir=workspace_root)
    recovered = second.get_workspace(info.workspace_id)
    assert recovered.workspace_id == info.workspace_id
    assert (second.get_workspace_path(info.workspace_id) / "agent-created.txt").read_text() == "persisted"


def test_workspace_rejects_symlinks(tmp_path: Path):
    source = tmp_path / "submission"
    source.mkdir()
    (source / "outside-link").symlink_to(tmp_path, target_is_directory=True)
    manager = WorkspaceManager(root_dir=tmp_path / "state")

    with pytest.raises(WorkspaceError, match="Symbolic links"):
        manager.create_workspace(source)


def test_workspace_enforces_total_size_limit(tmp_path: Path):
    source = tmp_path / "submission"
    source.mkdir()
    (source / "large.bin").write_bytes(b"x" * 128)
    manager = WorkspaceManager(
        root_dir=tmp_path / "state",
        max_workspace_bytes=64,
    )

    with pytest.raises(WorkspaceError, match="exceeds"):
        manager.create_workspace(source)


def test_workspace_close_removes_data_and_metadata(workspace_factory):
    manager, _source, info = workspace_factory
    path = manager.get_workspace_path(info.workspace_id)
    manager.close_workspace(info.workspace_id)

    assert not path.exists()
    with pytest.raises(WorkspaceError):
        manager.get_workspace(info.workspace_id)


def test_workspace_usage_counts_regular_files_without_following_symlinks(workspace_factory, tmp_path):
    manager, _source, info = workspace_factory
    path = manager.get_workspace_path(info.workspace_id)
    (path / "nested").mkdir()
    (path / "nested" / "more.txt").write_bytes(b"12345")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    (path / "outside-link").symlink_to(outside)

    usage = manager.measure_workspace_usage(info.workspace_id)

    assert usage.file_count == 3
    assert usage.directory_count == 1
    assert usage.total_bytes == len("print('hello')\n") + 5
    assert usage.largest_file_bytes == len("print('hello')\n")
    assert usage.symlink_count == 1


def test_engine_owner_id_is_stable_per_state_root_and_unique_across_roots(tmp_path):
    source = tmp_path / "submission"
    source.mkdir()
    first_root = tmp_path / "first-state"
    second_root = tmp_path / "second-state"

    first = WorkspaceManager(root_dir=first_root)
    recovered = WorkspaceManager(root_dir=first_root)
    other = WorkspaceManager(root_dir=second_root)

    assert first.owner_id == recovered.owner_id
    assert first.owner_id != other.owner_id
    assert len(first.owner_id) == 32


def test_workspace_enforces_directory_limit(tmp_path: Path):
    source = tmp_path / "submission"
    source.mkdir()
    (source / "one").mkdir()
    (source / "two").mkdir()
    manager = WorkspaceManager(root_dir=tmp_path / "state", max_directories=1)

    with pytest.raises(WorkspaceError, match="directories"):
        manager.create_workspace(source)
