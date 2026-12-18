from __future__ import annotations

from pathlib import Path

import pytest

from execution_engine.workspace import WorkspaceManager


@pytest.fixture

def workspace_factory(tmp_path: Path):
    """Create a non-root workspace manager under the test user's temp dir."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "main.py").write_text("print('hello')\n", encoding="utf-8")
    manager = WorkspaceManager(root_dir=tmp_path / "workspaces")
    info = manager.create_workspace(source)
    return manager, source, info
