"""Private, workspace-scoped evidence with process-held ownership locks.

Callers must use Run.write() for bounded writes, or check_quota() while supervising
external writers. Disk manifests are evidence only, never execution capabilities.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
import threading
from uuid import UUID, uuid4

from platformdirs import user_cache_path, user_data_path

from .workspace import OperationError

RUN_BYTES = 512 * 1024 * 1024
WORKSPACE_BYTES = 2 * 1024 * 1024 * 1024
MANIFEST_RESERVE = 64 * 1024
TERMINAL_RUNS = 20
TERMINAL = frozenset({"completed", "failed", "cancelled", "interrupted", "stopped"})


def default_cache() -> Path:
    """Honor explicit cache selection, then an existing legacy cache, without copying."""
    override = os.environ.get("WPILIB_AGENT_CACHE")
    if override:
        return Path(override).expanduser()
    previous = Path.home() / ".cache" / "wpilib-agent"
    return previous if previous.exists() else user_cache_path("wpilib-agent")


def default_data() -> Path:
    return user_data_path("wpilib-agent")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe(path: Path) -> Path:
    path = Path(os.path.abspath(path.expanduser()))
    for part in (*reversed(path.parents), path):
        try:
            if stat.S_ISLNK(part.lstat().st_mode):
                raise OperationError("SECURITY_DENIAL", "Symlink in artifact path", path=str(part))
        except FileNotFoundError:
            continue
    return path


def _mkdir(path: Path) -> None:
    _safe(path).mkdir(parents=True, exist_ok=True, mode=0o700)
    if not path.is_dir():
        raise OperationError("SECURITY_DENIAL", "Artifact directory is not a directory")


def _uuid(value: str) -> str:
    try:
        parsed = str(UUID(value))
    except (ValueError, TypeError, AttributeError) as error:
        raise OperationError("INVALID_ARGUMENT", "Invalid run UUID") from error
    if parsed != value:
        raise OperationError("INVALID_ARGUMENT", "Run UUID must use canonical spelling")
    return parsed


class _Lock:
    def __init__(self, path: Path):
        _safe(path)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        self.fd = os.open(path, flags, 0o600)
        if not stat.S_ISREG(os.fstat(self.fd).st_mode):
            os.close(self.fd)
            raise OperationError("SECURITY_DENIAL", "Lock must be a regular file")
        if os.fstat(self.fd).st_size == 0:
            os.write(self.fd, b"\0")
        self.held = False

    def acquire(self, blocking: bool = False) -> bool:
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(self.fd, 0, os.SEEK_SET)
                msvcrt.locking(self.fd, msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            self.held = True
            return True
        except (BlockingIOError, PermissionError):
            return False
        except OSError as error:
            if error.errno in (11, 13, 36):
                return False
            raise

    def close(self) -> None:
        if self.fd < 0:
            return
        if self.held:
            if os.name == "nt":
                import msvcrt
                os.lseek(self.fd, 0, os.SEEK_SET)
                msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)
        self.fd = -1


def _atomic(path: Path, value: dict) -> None:
    data = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    if len(data) > MANIFEST_RESERVE:
        raise OperationError("QUOTA_EXCEEDED", "Manifest exceeds reserved space")
    _safe(path)
    temporary = path.with_name(".manifest-" + uuid4().hex)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def _files(path: Path):
    for item in path.iterdir():
        mode = item.lstat().st_mode
        if stat.S_ISDIR(mode):
            yield from _files(item)
        elif stat.S_ISREG(mode):
            yield item
        else:
            raise OperationError("SECURITY_DENIAL", "Non-regular artifact", path=str(item))


class ArtifactStore:
    def __init__(self, root: Path, *, data_dir: Path | None = None):
        self.root = Path(root).expanduser().resolve(strict=True)
        if not self.root.is_dir():
            raise OperationError("INVALID_ARGUMENT", "Workspace must be a directory")
        key = hashlib.sha256(os.fsencode(self.root)).hexdigest()
        self.directory = _safe((data_dir if data_dir is not None else default_data()) / "workspaces" / key)
        self.runs_dir = self.directory / "runs"
        _mkdir(self.runs_dir)
        self._mutex = threading.RLock()
        self._owned: dict[str, Run] = {}
        with self._guard():
            self._recover()
            self._retain()

    @contextmanager
    def _guard(self):
        with self._mutex:
            lock = _Lock(self.directory / ".retention.lock")
            try:
                if not lock.acquire(blocking=True):
                    raise OperationError("BUSY", "Artifact store is being updated")
                yield
            finally:
                lock.close()

    def _path(self, run_id: str) -> Path:
        return _safe(self.runs_dir / _uuid(run_id))

    def _manifest(self, path: Path) -> dict:
        manifest = _safe(path / "run_manifest.json")
        try:
            metadata = manifest.lstat()
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > MANIFEST_RESERVE:
                raise ValueError("Invalid manifest file")
            value = json.loads(manifest.read_text(encoding="utf-8"))
            if value.get("schema_version") != 1 or value.get("run_id") != path.name:
                raise ValueError("Invalid manifest identity")
            return value
        except (OSError, ValueError, AttributeError) as error:
            raise OperationError("ARTIFACT_NOT_FOUND", "Missing or invalid run manifest", run_id=path.name) from error

    def _runs(self):
        for path in self.runs_dir.iterdir():
            _uuid(path.name)
            _safe(path)
            if not stat.S_ISDIR(path.lstat().st_mode):
                raise OperationError("SECURITY_DENIAL", "Run path is not a directory")
            yield path

    def _recover(self):
        for path in self._runs():
            lock = _Lock(path / ".active.lock")
            try:
                if not lock.acquire():
                    continue
                if not (path / "run_manifest.json").exists():
                    value = {"schema_version": 1, "run_id": path.name, "created_at": _now(), "artifacts": [], "metadata": {}}
                else:
                    value = self._manifest(path)
                    if value.get("state") in TERMINAL:
                        continue
                value.update(state="interrupted", finished_at=_now(), partial=True,
                             error={"code": "INTERRUPTED", "message": "Owner lock was released before finalization"})
                _atomic(path / "run_manifest.json", value)
            finally:
                lock.close()

    def _size(self, path: Path) -> int:
        return sum(file.stat().st_size for file in _files(path))

    def _remove(self, path: Path):
        # Enumerate and validate the complete tree before removing anything.
        files = list(_files(path))
        for file in files:
            _safe(file).unlink()
        for base, dirs, _ in os.walk(path, topdown=False, followlinks=False):
            for name in dirs:
                _safe(Path(base) / name).rmdir()
        path.rmdir()

    def _retain(self, *, all_terminal=False) -> dict:
        paths = list(self._runs())
        total = sum(self._size(path) for path in paths)
        candidates = []
        for path in paths:
            value = self._manifest(path)
            if value.get("state") in TERMINAL:
                candidates.append((value.get("finished_at", value.get("created_at", "")), path))
        candidates.sort(key=lambda item: (item[0], item[1].name))
        count = len(candidates)
        removed = []
        for _, path in candidates:
            if not all_terminal and count <= TERMINAL_RUNS and total < WORKSPACE_BYTES:
                break
            lock = _Lock(path / ".active.lock")
            try:
                if not lock.acquire():
                    continue
                size = self._size(path)
                # Windows cannot unlink an open lock file. The workspace lock
                # excludes all store operations while this terminal tree is removed.
                lock.close()
                self._remove(path)
                total -= size
                count -= 1
                removed.append(path.name)
            finally:
                lock.close()
        return {"purged_run_ids": removed, "bytes_remaining": total}

    def create(self, *, kind: str = "run", metadata: dict | None = None) -> Run:
        with self._guard():
            self._retain()
            if sum(self._size(p) for p in self._runs()) + MANIFEST_RESERVE >= WORKSPACE_BYTES:
                raise OperationError("QUOTA_EXCEEDED", "Workspace artifact quota exhausted")
            run_id = str(uuid4())
            path = self._path(run_id)
            path.mkdir(mode=0o700)
            lock = _Lock(path / ".active.lock")
            try:
                if not lock.acquire():
                    raise OperationError("BUSY", "New run could not be locked")
                value = {"schema_version": 1, "run_id": run_id, "workspace": str(self.root),
                         "kind": kind, "state": "active", "created_at": _now(), "finished_at": None,
                         "partial": False, "metadata": metadata or {}, "artifacts": []}
                _atomic(path / "run_manifest.json", value)
                run = Run(self, run_id, path, value, lock)
                self._owned[run_id] = run
                return run
            except BaseException:
                lock.close()
                raise

    def list(self, run_id: str, offset=0, limit=50) -> dict:
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 200:
            raise OperationError("INVALID_ARGUMENT", "Invalid artifact page")
        with self._guard():
            path = self._path(run_id)
            value = self._manifest(path)
            entries = []
            for entry in value.get("artifacts", []):
                file = _safe(path / entry["path"])
                if not file.is_relative_to(path):
                    raise OperationError("SECURITY_DENIAL", "Artifact escapes run directory")
                try:
                    mode = file.lstat().st_mode
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(mode):
                    raise OperationError("SECURITY_DENIAL", "Artifact must be a regular file", path=str(file))
                entries.append(entry)
            return {"run_id": run_id, "state": value["state"], "partial": value.get("partial", False),
                    "artifacts": entries[offset:offset + limit], "total": len(entries),
                    "offset": offset, "limit": limit,
                    "next_offset": offset + limit if offset + limit < len(entries) else None,
                    "run_manifest_path": str(path / "run_manifest.json")}

    def resolve_file(self, value: str | Path) -> Path:
        """Resolve existing evidence only below the workspace or this owned store."""
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            candidate = self.root / candidate
        candidate = _safe(candidate)
        if not (candidate.is_relative_to(self.root) or candidate.is_relative_to(self.runs_dir)):
            raise OperationError("SECURITY_DENIAL", "File is outside approved evidence roots")
        try:
            if not stat.S_ISREG(candidate.lstat().st_mode):
                raise OperationError("SECURITY_DENIAL", "Evidence must be a regular file")
        except FileNotFoundError as error:
            raise OperationError("ARTIFACT_NOT_FOUND", "Evidence file does not exist") from error
        return candidate


    def purge(self) -> dict:
        with self._guard():
            self._recover()
            return self._retain(all_terminal=True)

    def close(self):
        for run in list(self._owned.values()):
            run.finish("interrupted", partial=True)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class Run:
    """Live process-local capability; never reconstructed from a saved manifest."""
    def __init__(self, store, run_id, path, manifest, lock):
        self.store, self.run_id, self.path = store, run_id, path
        self._manifest, self._lock = manifest, lock
        self._closed = False

    def _live(self):
        if (self._closed or self.store._owned.get(self.run_id) is not self
                or self._lock.fd < 0 or not self._lock.held):
            raise OperationError("RUN_NOT_OWNED", "Run is not active in this host")

    def file(self, relative: str) -> Path:
        self._live()
        name = Path(relative)
        if name.is_absolute() or not name.parts or any(part in ("..", ".") for part in name.parts):
            raise OperationError("INVALID_ARGUMENT", "Artifact must use a relative in-run path")
        if name.parts[0].startswith(".") or name.name == "run_manifest.json":
            raise OperationError("INVALID_ARGUMENT", "Reserved artifact path")
        path = _safe(self.path / name)
        _mkdir(path.parent)
        return path

    def update(self, **metadata) -> dict:
        self._live()
        with self.store._guard():
            value = dict(self._manifest, metadata={**self._manifest["metadata"], **metadata})
            _atomic(self.path / "run_manifest.json", value)
            self._manifest = value
            return value.copy()

    def check_quota(self, additional_bytes: int = 0) -> None:
        self._live()
        if type(additional_bytes) is not int or additional_bytes < 0:
            raise OperationError("INVALID_ARGUMENT", "Invalid quota reservation")
        with self.store._guard():
            run_size = self.store._size(self.path)
            total = sum(self.store._size(path) for path in self.store._runs())
            if run_size + additional_bytes >= RUN_BYTES - MANIFEST_RESERVE or total + additional_bytes >= WORKSPACE_BYTES - MANIFEST_RESERVE:
                value = dict(self._manifest, partial=True,
                             error={"code": "QUOTA_EXCEEDED", "message": "Artifact quota exhausted"})
                _atomic(self.path / "run_manifest.json", value)
                self._manifest = value
                raise OperationError("QUOTA_EXCEEDED", "Stop active writers: artifact quota exhausted", run_id=self.run_id)

    def register(self, relative: str, *, media_type: str = "application/octet-stream") -> dict:
        self._live()
        path = self.file(relative)
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError as error:
            raise OperationError("ARTIFACT_NOT_FOUND", "Artifact does not exist") from error
        if not stat.S_ISREG(mode):
            raise OperationError("SECURITY_DENIAL", "Artifact must be a regular file")
        self.check_quota()
        entry = {"artifact_id": str(uuid4()), "path": path.relative_to(self.path).as_posix(),
                 "size_bytes": path.stat().st_size, "media_type": media_type}
        with self.store._guard():
            entries = [item for item in self._manifest["artifacts"] if item["path"] != entry["path"]]
            value = dict(self._manifest, artifacts=[*entries, entry])
            _atomic(self.path / "run_manifest.json", value)
            self._manifest = value
        return entry

    def write(self, relative: str, content: bytes | str, *, media_type: str = "application/octet-stream") -> dict:
        data = content.encode("utf-8") if isinstance(content, str) else content
        self.check_quota(len(data))
        path = self.file(relative)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        return self.register(relative, media_type=media_type)

    def finish(self, state: str = "completed", *, partial: bool = False, error: dict | None = None) -> dict:
        self._live()
        if state not in TERMINAL:
            raise OperationError("INVALID_ARGUMENT", "Invalid terminal run state")
        with self.store._guard():
            value = dict(self._manifest, state=state, finished_at=_now(),
                         partial=partial or self._manifest.get("partial", False))
            if error is not None:
                value["error"] = error
            _atomic(self.path / "run_manifest.json", value)
            self._manifest = value
            self._closed = True
            self.store._owned.pop(self.run_id)
            self._lock.close()
            self.store._retain()
            return value.copy()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        if not self._closed:
            self.finish("failed" if exc_type else "completed", partial=exc_type is not None)
