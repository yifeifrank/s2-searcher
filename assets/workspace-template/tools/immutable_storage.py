"""Small filesystem primitives for immutable page bodies and locked metadata.

Only new content-addressed source pages use sharing. Mutable logs, requests and
legacy URL-keyed captures must never be passed as a shared source.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import stat
import time
import uuid


CHUNK_BYTES = 64 * 1024


class StorageIntegrityError(ValueError):
    """A cached object violates its immutable identity; do not refetch silently."""


def writer_platform() -> str:
    return os.name


def claim_writer_platform(namespace: Path, *, trusted_root: Path, create: bool = True) -> None:
    """Fail closed before different kernels use incompatible metadata locks.

    The immutable marker uses atomic create, not either platform's advisory lock.
    An incomplete marker gets a bounded read retry; ownership is never stolen.
    """
    marker = contained(trusted_root, namespace / ".writer-platform.json")
    if marker.is_symlink():
        raise StorageIntegrityError(f"Writer platform marker must not be a symlink: {marker}")
    if not create and not marker.exists():
        return  # Historical read-only indexes predate platform ownership.
    if create:
        namespace.mkdir(parents=True, exist_ok=True)
        if marker.is_symlink():
            raise StorageIntegrityError(f"Writer platform marker must not be a symlink: {marker}")
        value = {"format": "research-writer-platform-v1", "platform": writer_platform()}
        try:
            descriptor = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write((json.dumps(value, sort_keys=True) + "\n").encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            marker.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
            return
    for _ in range(100):
        if marker.is_symlink():
            raise StorageIntegrityError(f"Writer platform marker must not be a symlink: {marker}")
        try:
            if marker.stat().st_size > 4096:
                raise StorageIntegrityError(f"Invalid writer platform marker: {marker}")
            value = json.loads(marker.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            time.sleep(0.01)
            continue
        if not isinstance(value, dict) or value.get("format") != "research-writer-platform-v1":
            raise StorageIntegrityError(f"Invalid writer platform marker: {marker}")
        if value.get("platform") != writer_platform():
            raise StorageIntegrityError(
                f"Cache namespace belongs to writer platform {value.get('platform')!r}, "
                f"not {writer_platform()!r}: {namespace}. Use a separate run/cache namespace; "
                "Windows and WSL must not share metadata locks."
            )
        return
    raise StorageIntegrityError(f"Incomplete writer platform marker; ownership was not changed: {marker}")


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def resolved_path(path: Path) -> Path:
    r"""Normalize Win32 long-path transport prefixes after resolving links.

    Windows may add \\?\ only to the longer/nonexistent member of a pair of
    otherwise equal paths, especially while another process creates parents.
    """
    value = str(path.resolve())
    if os.name == "nt":
        if value.startswith("\\\\?\\UNC\\"):
            value = "\\\\" + value[8:]
        elif value.startswith("\\\\?\\"):
            value = value[4:]
    return Path(value)


def contained(root: Path, path: Path) -> Path:
    """Reject an escaping path/junction before either reading or publishing."""
    resolved_path(path).relative_to(resolved_path(root))
    return path


@contextmanager
def metadata_lock(path: Path, timeout: float = 60.0):
    """OS-released process lock; never unlink a lock file and split ownership."""
    lock = path.with_name(path.name + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    if lock.is_symlink():
        raise StorageIntegrityError(f"Metadata lock must not be a symlink: {lock}")
    with lock.open("a+b") as stream:
        if stream.seek(0, 2) == 0:
            stream.write(b"\0")
            stream.flush()
        deadline = time.monotonic() + timeout
        while True:
            try:
                stream.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (OSError, BlockingIOError):
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for metadata lock: {path}")
                time.sleep(0.01)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def append_record(path: Path, value: dict, *, locked: bool = False) -> None:
    def append():
        path.parent.mkdir(parents=True, exist_ok=True)
        # One complete, flushed record under the cooperating-process lock.
        with path.open("a+b") as stream:
            if stream.seek(0, 2):
                stream.seek(-1, 2)
                if stream.read(1) != b"\n":
                    # Isolate a crash-interrupted tail; never join the next
                    # committed capture onto an incomplete JSON record.
                    stream.seek(0, 2)
                    stream.write(b"\n")
            stream.write((json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
    if locked:
        append()
    else:
        with metadata_lock(path):
            append()


def readonly(path: Path) -> bool:
    return not bool(path.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))


def verify_body(path: Path, expected: str) -> None:
    if file_sha256(path) != expected:
        raise StorageIntegrityError(f"Cached page SHA256 mismatch: {path}")


def publish_bytes(path: Path, data: bytes, *, immutable: bool = True) -> None:
    """Atomic new-file publication. Never replace different existing bytes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with metadata_lock(path):
        if path.is_symlink():
            raise StorageIntegrityError(f"Immutable object must not be a symlink: {path}")
        if path.exists():
            verify_body(path, hashlib.sha256(data).hexdigest())
            if immutable and not readonly(path):
                raise StorageIntegrityError(f"Existing immutable object is writable: {path}")
            return
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with temporary.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            if immutable:
                temporary.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
            os.replace(temporary, path)
        finally:
            if temporary.exists():
                # This is a private temporary file, never a hardlinked object.
                temporary.chmod(stat.S_IRUSR | stat.S_IWUSR)
                temporary.unlink()


def materialize(source: Path, target: Path, expected: str, *, share: bool) -> str:
    """Link only verified readonly v2 objects; otherwise make a verified copy."""
    if source.is_symlink():
        raise StorageIntegrityError(f"Shared source must not be a symlink: {source}")
    verify_body(source, expected)
    if share and not readonly(source):
        raise StorageIntegrityError(f"Refusing to hardlink a mutable source: {source}")
    target.parent.mkdir(parents=True, exist_ok=True)
    with metadata_lock(target):
        if target.is_symlink():
            raise StorageIntegrityError(f"Materialized target must not be a symlink: {target}")
        if target.exists():
            verify_body(target, expected)
            if share and not readonly(target):
                raise StorageIntegrityError(f"Existing immutable target is writable: {target}")
            return "existing"
        if share:
            try:
                # A hardlink is an atomic publication of already-complete bytes.
                os.link(source, target)
                return "hardlink"
            except OSError:
                # Unsupported filesystems, cross-volume paths and denied links
                # still retain the same immutable-byte contract using a copy.
                if target.exists():
                    verify_body(target, expected)
                    return "existing"
        temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        try:
            digest = hashlib.sha256()
            with source.open("rb") as incoming, temporary.open("xb") as outgoing:
                while chunk := incoming.read(CHUNK_BYTES):
                    digest.update(chunk)
                    outgoing.write(chunk)
                outgoing.flush()
                os.fsync(outgoing.fileno())
            if digest.hexdigest() != expected:
                raise StorageIntegrityError(f"Source changed while copying: {source}")
            temporary.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
            os.replace(temporary, target)
            verify_body(target, expected)
            return "copy"
        finally:
            if temporary.exists():
                temporary.chmod(stat.S_IRUSR | stat.S_IWUSR)
                temporary.unlink()
