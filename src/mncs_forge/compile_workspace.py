"""Local compiler scratch lifetime, including recovery after owner death."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

PREFIX = ".mncs-native-artifact-"
MARKER = ".compile-owner.json"
LEASE = ".compile-lease"
SCHEMA = "mncs.forge.compile-workspace/1"
FILES = {MARKER, LEASE, "backend.json", "result.json"}


@contextmanager
def _root_lock(root: Path) -> Iterator[os.stat_result]:
    # Keep scratch coordination out of the checkout-directory lock namespace.
    # Environment holds a directory flock across provider execution, so taking
    # that same lock from a native compile invoked by a test deadlocks the
    # provider against its child. The ignored MNCS cache file still serializes
    # Forge scratch creation and pruning within this exact checkout.
    resolved = root.resolve(strict=True)
    opened_root = resolved.stat()
    if not stat.S_ISDIR(opened_root.st_mode):
        raise ValueError("compiler scratch root must be a directory")
    mncs_directory = resolved / ".mncs"
    cache_directory = mncs_directory / "cache"
    for directory in (mncs_directory, cache_directory):
        directory.mkdir(mode=0o700, exist_ok=True)
        metadata = directory.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid():
            raise ValueError("compiler scratch coordination cache is not an owned directory")
    lock_path = cache_directory / "forge-compile-workspace.lock"
    descriptor = os.open(
        lock_path,
        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
        0o600,
    )
    try:
        lock_metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(lock_metadata.st_mode)
            or lock_metadata.st_uid != os.getuid()
            or lock_metadata.st_mode & 0o077
            or lock_metadata.st_nlink != 1
        ):
            raise ValueError("compiler scratch coordination lock is not a private owned file")
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        current_root = resolved.stat()
        if (opened_root.st_dev, opened_root.st_ino) != (
            current_root.st_dev,
            current_root.st_ino,
        ):
            raise ValueError("compiler scratch root changed while acquiring its lock")
        yield current_root
    finally:
        os.close(descriptor)


def _owner(directory: Path, parent: os.stat_result) -> dict[str, int | str]:
    metadata = directory.lstat()
    return {
        "schema_version": SCHEMA,
        "device": metadata.st_dev,
        "inode": metadata.st_ino,
        "parent_device": parent.st_dev,
        "parent_inode": parent.st_ino,
        "uid": os.getuid(),
    }


def _in_use(name: str) -> bool:
    """Also retain an orphan compiler child whose parent no longer holds a lease."""
    if not Path("/proc").is_dir():
        return True
    for process in Path("/proc").iterdir():
        if not process.name.isdigit() or int(process.name) == os.getpid():
            continue
        try:
            if process.stat().st_uid != os.getuid():
                continue
            command = (process / "cmdline").read_bytes()
            # The random directory component is stable across Control mount
            # aliases; the compiler's fixed argv always names --output-dir.
            if name.encode() in command:
                return True
            try:
                links = [process / "cwd", process / "exe", *(process / "fd").iterdir()]
                for link in links:
                    try:
                        if name in os.readlink(link):
                            return True
                    except OSError:
                        pass
            except OSError:
                pass
        except FileNotFoundError:
            continue
        except OSError:
            # An unreadable command line cannot disprove a surviving writer.
            return True
    return False


def _prune(root: Path, parent: os.stat_result) -> int:
    removed = 0
    for directory in root.glob(PREFIX + "*"):
        descriptor = None
        try:
            metadata = directory.lstat()
            if (
                not stat.S_ISDIR(metadata.st_mode)
                or metadata.st_uid != os.getuid()
                or metadata.st_mode & 0o077
            ):
                continue
            marker_fd = os.open(directory / MARKER, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(marker_fd) as stream:
                if os.fstat(stream.fileno()).st_size > 4096 or json.load(stream) != _owner(
                    directory, parent
                ):
                    continue
            if any(
                child.name not in FILES or not stat.S_ISREG(child.lstat().st_mode)
                for child in directory.iterdir()
            ):
                continue
            tracked = subprocess.run(
                ["git", "-C", str(root), "ls-files", "-z", "--", str(directory)],
                capture_output=True,
                timeout=3,
            )
            git_metadata = any(
                metadata.is_file() or (metadata.is_dir() and (metadata / "HEAD").is_file())
                for metadata in (ancestor / ".git" for ancestor in (root, *root.parents))
            )
            if tracked.stdout or (tracked.returncode and git_metadata):
                continue
            descriptor = os.open(directory / LEASE, os.O_RDWR | os.O_NOFOLLOW)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            if _in_use(directory.name):
                continue
            shutil.rmtree(directory)
            removed += 1
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
        finally:
            if descriptor is not None:
                os.close(descriptor)
    return removed


def prune_inactive(root: Path) -> int:
    with _root_lock(root) as parent:
        return _prune(root, parent)


@contextmanager
def workspace(root: Path) -> Iterator[Path]:
    temporary = None
    descriptor = None
    try:
        with _root_lock(root) as parent:
            _prune(root, parent)
            temporary = tempfile.TemporaryDirectory(prefix=PREFIX, dir=root)
            directory = Path(temporary.name)
            descriptor = os.open(
                directory / LEASE, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600
            )
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            (directory / MARKER).write_text(json.dumps(_owner(directory, parent), sort_keys=True))
        yield directory
    finally:
        try:
            if temporary is not None:
                temporary.cleanup()
        finally:
            if descriptor is not None:
                os.close(descriptor)
