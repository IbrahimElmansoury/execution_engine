"""Persistent, submission-scoped workspace management."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import stat
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from shutil import copytree
from uuid import uuid4


logger = logging.getLogger(__name__)


class WorkspaceError(Exception):
    """Raised when a workspace cannot be created or managed safely."""


@dataclass(frozen=True, slots=True)
class WorkspaceInfo:
    """Public metadata describing an active workspace."""

    workspace_id: str
    created_at: str
    status: str = "active"


@dataclass(frozen=True, slots=True)
class WorkspaceUsage:
    """Measured workspace usage without following symlinks."""

    file_count: int
    directory_count: int
    total_bytes: int
    largest_file_bytes: int
    symlink_count: int = 0
    special_file_count: int = 0


@dataclass(slots=True)
class WorkspaceRecord:
    info: WorkspaceInfo
    path: Path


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


def _make_container_writable(workspace: Path) -> None:
    """Ensure the host service user can modify copied submission files."""
    for current_dir, directories, files in os.walk(
        workspace,
        topdown=True,
        followlinks=False,
    ):
        current_path = Path(current_dir)
        current_mode = stat.S_IMODE(current_path.stat().st_mode)
        current_path.chmod(current_mode | 0o700)

        for directory in directories:
            directory_path = current_path / directory
            if directory_path.is_symlink():
                continue
            current_mode = stat.S_IMODE(directory_path.stat().st_mode)
            directory_path.chmod(current_mode | 0o700)

        for filename in files:
            file_path = current_path / filename
            if file_path.is_symlink():
                continue
            file_stat = file_path.stat(follow_symlinks=False)
            if stat.S_ISREG(file_stat.st_mode):
                current_mode = stat.S_IMODE(file_stat.st_mode)
                file_path.chmod(current_mode | 0o600)


def _validate_submission_tree(
    source: Path,
    *,
    max_total_bytes: int,
    max_files: int,
    max_file_bytes: int,
    max_directories: int,
) -> None:
    """Reject links/special files and enforce basic disk-exhaustion limits."""
    total_bytes = 0
    total_files = 0
    total_directories = 0

    for current_dir, directories, files in os.walk(
        source,
        topdown=True,
        followlinks=False,
    ):
        current_path = Path(current_dir)

        for directory in directories:
            candidate = current_path / directory
            if candidate.is_symlink():
                raise WorkspaceError(
                    f"Symbolic links are not supported in submissions: {candidate}"
                )
            if not candidate.is_dir():
                raise WorkspaceError(
                    f"Submission contains a non-directory entry: {candidate}"
                )
            total_directories += 1
            if total_directories > max_directories:
                raise WorkspaceError(
                    f"Submission contains more than {max_directories} directories."
                )

        for filename in files:
            candidate = current_path / filename
            if candidate.is_symlink():
                raise WorkspaceError(
                    f"Symbolic links are not supported in submissions: {candidate}"
                )

            try:
                file_stat = candidate.stat(follow_symlinks=False)
            except OSError as exc:
                raise WorkspaceError(
                    f"Could not inspect submission entry: {candidate}"
                ) from exc

            if not stat.S_ISREG(file_stat.st_mode):
                raise WorkspaceError(
                    f"Submission contains an unsupported special file: {candidate}"
                )

            total_files += 1
            total_bytes += file_stat.st_size

            if file_stat.st_size > max_file_bytes:
                raise WorkspaceError(
                    f"Submission file exceeds the per-file limit: {candidate}"
                )
            if total_files > max_files:
                raise WorkspaceError(
                    f"Submission contains more than {max_files} files."
                )
            if total_bytes > max_total_bytes:
                raise WorkspaceError(
                    f"Submission exceeds the {max_total_bytes}-byte workspace limit."
                )


class WorkspaceManager:
    """Manage persistent workspace copies and recover them after restart.

    The manager intentionally requires a dedicated non-root service account.
    Workspace data and registry metadata are stored below ``root_dir``.
    """

    def __init__(
        self,
        root_dir: str | Path | None = None,
        *,
        max_workspace_bytes: int = 536_870_912,
        max_files: int = 30_000,
        max_file_bytes: int = 134_217_728,
        max_directories: int = 10_000,
        max_cache_bytes: int = 2_147_483_648,
    ):
        limits = (
            max_workspace_bytes,
            max_files,
            max_file_bytes,
            max_directories,
            max_cache_bytes,
        )
        if any(
            isinstance(value, bool) or not isinstance(value, int) or value <= 0
            for value in limits
        ):
            raise ValueError("Workspace size and entry limits must be positive integers.")

        if root_dir is None:
            root_dir = (
                Path(tempfile.gettempdir())
                / f"nextcommit-workspaces-{os.getuid()}"
            )

        self._root = Path(root_dir).expanduser().resolve()
        self._root.mkdir(parents=True, exist_ok=True, mode=0o700)
        root_stat = self._root.stat()

        if not self._root.is_dir():
            raise WorkspaceError("Workspace root must be a directory.")
        if root_stat.st_uid != os.getuid():
            raise WorkspaceError("Workspace root must be owned by the current user.")
        if os.getuid() == 0:
            raise WorkspaceError(
                "Workspace Manager must run as a dedicated non-root user."
            )

        self._root.chmod(0o700)
        self._state_root = self._root / ".nextcommit-state"
        self._workspace_metadata_dir = self._state_root / "workspaces"
        self._session_metadata_dir = self._state_root / "sessions"
        self._workspace_cache_dir = self._state_root / "caches" / "workspace"
        self._shared_cache_dir = self._state_root / "caches" / "shared"
        self._workspace_metadata_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._session_metadata_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._workspace_cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._shared_cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._state_root.chmod(0o700)
        self._workspace_metadata_dir.chmod(0o700)
        self._session_metadata_dir.chmod(0o700)
        self._state_root.joinpath("caches").chmod(0o700)
        self._workspace_cache_dir.chmod(0o700)
        self._shared_cache_dir.chmod(0o700)
        self._owner_id = self._load_or_create_owner_id()

        self._max_workspace_bytes = max_workspace_bytes
        self._max_files = max_files
        self._max_file_bytes = max_file_bytes
        self._max_directories = max_directories
        self._max_cache_bytes = max_cache_bytes
        self._lock = threading.RLock()
        self._workspaces: dict[str, WorkspaceRecord] = {}
        self._recover_workspaces()
        self._cleanup_orphan_workspace_directories()

    @property
    def root_dir(self) -> Path:
        return self._root

    @property
    def session_metadata_dir(self) -> Path:
        return self._session_metadata_dir

    @property
    def max_cache_bytes(self) -> int:
        return self._max_cache_bytes

    # ------------------------------------------------------------------
    # Caches (outside the workspace, so they never end up in a submission)
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_cache_name(name: str) -> None:
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,30}", name):
            raise ValueError("Invalid cache name.")

    def workspace_cache_path(self, workspace_id: str, name: str) -> Path:
        """Return (creating it) the private writable cache directory of a workspace."""
        self._validate_id(workspace_id)
        self._validate_cache_name(name)
        path = self._workspace_cache_dir / workspace_id / name
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.parent.chmod(0o700)
        path.chmod(0o700)
        return path

    def shared_cache_path(self, environment_key: str, name: str) -> Path:
        """Return (creating it) a trusted-operator-populated, read-only-mounted cache."""
        if not isinstance(environment_key, str) or not re.fullmatch(
            r"[a-z0-9][a-z0-9._-]{0,63}", environment_key
        ):
            raise ValueError("Invalid environment key.")
        self._validate_cache_name(name)
        path = self._shared_cache_dir / environment_key / name
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.parent.chmod(0o700)
        path.chmod(0o700)
        return path

    def measure_workspace_cache_bytes(self, workspace_id: str) -> int:
        """Total size of a workspace's caches, stopping early above the limit."""
        self._validate_id(workspace_id)
        root = self._workspace_cache_dir / workspace_id
        total = 0
        if not root.is_dir():
            return 0
        for current_dir, _directories, files in os.walk(root, followlinks=False):
            for filename in files:
                try:
                    entry = (Path(current_dir) / filename).stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISREG(entry.st_mode):
                    total += entry.st_size
                if total > self._max_cache_bytes:
                    return total
        return total

    @property
    def owner_id(self) -> str:
        """Stable identifier for this private Engine state root."""
        return self._owner_id

    def _load_or_create_owner_id(self) -> str:
        owner_path = self._state_root / "owner_id"
        if owner_path.is_symlink():
            raise WorkspaceError("Engine owner metadata must not be a symbolic link.")
        if owner_path.exists():
            try:
                owner_stat = owner_path.stat(follow_symlinks=False)
                if not stat.S_ISREG(owner_stat.st_mode) or owner_stat.st_uid != os.getuid():
                    raise WorkspaceError("Engine owner metadata has unexpected type or ownership.")
                owner_id = owner_path.read_text(encoding="ascii").strip()
            except OSError as exc:
                raise WorkspaceError("Could not read Engine owner metadata.") from exc
            if not re.fullmatch(r"[0-9a-f]{32}", owner_id):
                raise WorkspaceError("Engine owner metadata is invalid; refusing to rotate ownership.")
            owner_path.chmod(0o600)
            return owner_id

        owner_id = uuid4().hex
        try:
            descriptor = os.open(
                owner_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            with os.fdopen(descriptor, "w", encoding="ascii") as stream:
                stream.write(owner_id + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            directory_fd = os.open(
                self._state_root,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
            )
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            return owner_id
        except FileExistsError:
            # A second initializer may have created the file concurrently.
            return self._load_or_create_owner_id()
        except OSError as exc:
            raise WorkspaceError("Could not create Engine owner metadata.") from exc

    @property
    def max_workspace_bytes(self) -> int:
        return self._max_workspace_bytes

    @property
    def max_files(self) -> int:
        return self._max_files

    @property
    def max_file_bytes(self) -> int:
        return self._max_file_bytes

    @property
    def max_directories(self) -> int:
        return self._max_directories

    @staticmethod
    def _validate_id(workspace_id: str) -> None:
        if (
            not isinstance(workspace_id, str)
            or not re.fullmatch(r"[0-9a-f]{32}", workspace_id)
        ):
            raise WorkspaceError("Invalid workspace ID.")

    def _metadata_path(self, workspace_id: str) -> Path:
        return self._workspace_metadata_dir / f"{workspace_id}.json"

    def _recover_workspaces(self) -> None:
        """Restore valid workspace records from private metadata files."""
        with self._lock:
            for metadata_path in self._workspace_metadata_dir.glob("*.json"):
                try:
                    payload = json.loads(metadata_path.read_text(encoding="utf-8"))
                    workspace_id = payload["workspace_id"]
                    self._validate_id(workspace_id)
                    if metadata_path.name != f"{workspace_id}.json":
                        continue
                    workspace_path = (self._root / workspace_id).resolve(strict=True)
                    if workspace_path.parent != self._root or not workspace_path.is_dir():
                        continue
                    if workspace_path.stat().st_uid != os.getuid():
                        continue
                    info = WorkspaceInfo(
                        workspace_id=workspace_id,
                        created_at=str(payload["created_at"]),
                        status="active",
                    )
                    self._workspaces[workspace_id] = WorkspaceRecord(
                        info=info,
                        path=workspace_path,
                    )
                except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
                    # Corrupt metadata is ignored; no untrusted path is adopted.
                    continue

    def _cleanup_orphan_workspace_directories(self) -> None:
        """Remove UUID workspace directories without valid registry metadata."""
        for candidate in self._root.iterdir():
            if not re.fullmatch(r"[0-9a-f]{32}", candidate.name):
                continue
            if candidate.is_symlink():
                try:
                    candidate.unlink()
                except OSError:
                    logger.exception("Could not remove orphan workspace symlink %s", candidate)
                continue
            if not candidate.is_dir():
                continue
            if candidate.name in self._workspaces:
                continue
            try:
                # The root directory is private to this service account and
                # metadata recovery has completed before this orphan sweep.
                shutil.rmtree(candidate)
                logger.warning("Removed orphan workspace directory %s", candidate.name)
            except OSError:
                logger.exception("Could not remove orphan workspace directory %s", candidate)
        # Caches of workspaces that no longer exist (crash between the two removals).
        for cache_dir in self._workspace_cache_dir.iterdir():
            if cache_dir.name in self._workspaces:
                continue
            try:
                if cache_dir.is_dir() and not cache_dir.is_symlink():
                    shutil.rmtree(cache_dir)
                else:
                    cache_dir.unlink()
            except OSError:
                logger.exception("Could not remove orphan workspace cache %s", cache_dir)

    def create_workspace(self, source_path: str | Path) -> WorkspaceInfo:
        """Create an isolated persistent copy of a submission snapshot."""
        source = Path(source_path).expanduser()
        try:
            source = source.resolve(strict=True)
        except (FileNotFoundError, OSError) as exc:
            raise WorkspaceError(f"Submission path does not exist: {source}") from exc

        if not source.is_dir():
            raise WorkspaceError("Submission path must be a directory.")
        if (
            source == self._root
            or source.is_relative_to(self._root)
            or self._root.is_relative_to(source)
        ):
            raise WorkspaceError("Submission and workspace root must be separate.")

        _validate_submission_tree(
            source,
            max_total_bytes=self._max_workspace_bytes,
            max_files=self._max_files,
            max_file_bytes=self._max_file_bytes,
            max_directories=self._max_directories,
        )

        with self._lock:
            workspace_id = uuid4().hex
            destination = self._root / workspace_id
            created_at = datetime.now(timezone.utc).isoformat()
            metadata_path = self._metadata_path(workspace_id)

            try:
                # Preserve links while copying so a source mutation between
                # pre-validation and copy cannot make copytree follow a link
                # outside the submission. Validate the copied snapshot itself.
                copytree(source, destination, symlinks=True)
                _validate_submission_tree(
                    destination,
                    max_total_bytes=self._max_workspace_bytes,
                    max_files=self._max_files,
                    max_file_bytes=self._max_file_bytes,
                    max_directories=self._max_directories,
                )
                _make_container_writable(destination)
                _atomic_write_json(
                    metadata_path,
                    {
                        "workspace_id": workspace_id,
                        "created_at": created_at,
                        "schema_version": 1,
                    },
                )
            except (OSError, WorkspaceError) as exc:
                if destination.exists():
                    shutil.rmtree(destination, ignore_errors=True)
                metadata_path.unlink(missing_ok=True)
                raise WorkspaceError(f"Could not create workspace: {exc}") from exc

            info = WorkspaceInfo(workspace_id=workspace_id, created_at=created_at)
            self._workspaces[workspace_id] = WorkspaceRecord(
                info=info,
                path=destination,
            )
            return info

    def get_workspace(self, workspace_id: str) -> WorkspaceInfo:
        """Return metadata for a currently registered workspace."""
        self._validate_id(workspace_id)
        with self._lock:
            record = self._workspaces.get(workspace_id)
            if record is None:
                raise WorkspaceError(f"Workspace not found: {workspace_id}")
            if not record.path.is_dir():
                raise WorkspaceError(f"Workspace directory is missing: {workspace_id}")
            return record.info

    def get_workspace_path(self, workspace_id: str) -> Path:
        """Resolve an internal host path; do not expose it to untrusted clients."""
        self._validate_id(workspace_id)
        with self._lock:
            self.get_workspace(workspace_id)
            return self._workspaces[workspace_id].path

    def measure_workspace_usage(self, workspace_id: str) -> WorkspaceUsage:
        """Measure files without following symlinks or traversing symlink dirs."""
        workspace = self.get_workspace_path(workspace_id)
        file_count = 0
        directory_count = 0
        total_bytes = 0
        largest_file_bytes = 0
        symlink_count = 0
        special_file_count = 0

        def snapshot() -> WorkspaceUsage:
            return WorkspaceUsage(
                file_count=file_count,
                directory_count=directory_count,
                total_bytes=total_bytes,
                largest_file_bytes=largest_file_bytes,
                symlink_count=symlink_count,
                special_file_count=special_file_count,
            )

        for current_dir, directories, files in os.walk(
            workspace,
            topdown=True,
            followlinks=False,
        ):
            current_path = Path(current_dir)

            for directory in list(directories):
                candidate = current_path / directory
                try:
                    entry_stat = candidate.stat(follow_symlinks=False)
                except OSError as exc:
                    raise WorkspaceError(
                        f"Could not inspect workspace entry: {candidate}"
                    ) from exc
                if stat.S_ISLNK(entry_stat.st_mode):
                    symlink_count += 1
                    directory_count += 1
                    directories.remove(directory)
                elif stat.S_ISDIR(entry_stat.st_mode):
                    directory_count += 1
                else:
                    special_file_count += 1
                    directories.remove(directory)

                if directory_count > self._max_directories:
                    return snapshot()

            for filename in files:
                candidate = current_path / filename
                try:
                    file_stat = candidate.stat(follow_symlinks=False)
                except OSError as exc:
                    raise WorkspaceError(
                        f"Could not inspect workspace file: {candidate}"
                    ) from exc

                if stat.S_ISREG(file_stat.st_mode):
                    file_count += 1
                    total_bytes += file_stat.st_size
                    largest_file_bytes = max(largest_file_bytes, file_stat.st_size)
                elif stat.S_ISLNK(file_stat.st_mode):
                    symlink_count += 1
                    file_count += 1
                else:
                    special_file_count += 1
                    file_count += 1

                if (
                    file_count > self._max_files
                    or total_bytes > self._max_workspace_bytes
                    or largest_file_bytes > self._max_file_bytes
                ):
                    return snapshot()

        return snapshot()

    def measure_workspace_bytes(self, workspace_id: str) -> int:
        """Backward-compatible total-byte measurement."""
        return self.measure_workspace_usage(workspace_id).total_bytes

    def close_workspace(self, workspace_id: str) -> None:
        """Delete workspace contents and its metadata."""
        self._validate_id(workspace_id)
        with self._lock:
            record = self._workspaces.get(workspace_id)
            if record is None:
                raise WorkspaceError(f"Workspace not found: {workspace_id}")

            try:
                shutil.rmtree(record.path)
                shutil.rmtree(self._workspace_cache_dir / workspace_id, ignore_errors=True)
                self._metadata_path(workspace_id).unlink(missing_ok=True)
            except OSError as exc:
                raise WorkspaceError(f"Could not remove workspace: {exc}") from exc

            del self._workspaces[workspace_id]

    def close_all(self) -> None:
        """Remove all workspaces owned by this manager."""
        failures: list[str] = []
        for workspace_id in list(self._workspaces):
            try:
                self.close_workspace(workspace_id)
            except WorkspaceError as exc:
                failures.append(str(exc))
        if failures:
            raise WorkspaceError("Some workspaces could not be closed: " + "; ".join(failures))


@contextmanager
def staged_workspace(source_path: str | Path) -> Iterator[Path]:
    """Temporary workspace compatibility helper for existing operations."""
    source = Path(source_path).expanduser()
    try:
        source = source.resolve(strict=True)
    except (FileNotFoundError, OSError) as exc:
        raise WorkspaceError(f"Submission directory does not exist: {source}") from exc

    if not source.is_dir():
        raise WorkspaceError(f"Submission path is not a directory: {source}")

    _validate_submission_tree(
        source,
        max_total_bytes=536_870_912,
        max_files=30_000,
        max_file_bytes=134_217_728,
        max_directories=10_000,
    )

    with tempfile.TemporaryDirectory(prefix="nextcommit-workspace-") as temporary_directory:
        workspace = Path(temporary_directory) / "workspace"
        try:
            copytree(source, workspace, symlinks=True)
            _validate_submission_tree(
                workspace,
                max_total_bytes=536_870_912,
                max_files=30_000,
                max_file_bytes=134_217_728,
                max_directories=10_000,
            )
            _make_container_writable(workspace)
        except OSError as exc:
            raise WorkspaceError(f"Could not prepare submission workspace: {exc}") from exc
        yield workspace
