from __future__ import annotations

import os
import re
import shutil
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

Identity = Tuple[int, int, int]

FOLDER = os.O_RDONLY | os.O_DIRECTORY
MOUNTS = Path("/proc/self/mountinfo")


def shown(text: object) -> str:
    """
    Returns:
        The text in one line that every terminal and log can print: what
        could steer a terminal, break the line or not be encoded is escaped.
    """
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    printable = str(text).encode(encoding, "backslashreplace").decode(encoding)
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
        for char in printable
    )


@contextmanager
def _parent_of(backups_root: Path, subdir: Path) -> Iterator[int]:
    """
    Yields:
        A descriptor of the folder that holds subdir. No folder between
        backups_root and subdir may be a link, else OSError.
    """
    held = os.open(backups_root, FOLDER)
    try:
        for part in subdir.relative_to(backups_root).parts[:-1]:
            inner = os.open(part, FOLDER | os.O_NOFOLLOW, dir_fd=held)
            os.close(held)
            held = inner
        yield held
    finally:
        os.close(held)


@contextmanager
def opened(backups_root: Path, subdir: Path) -> Iterator[int]:
    """
    Yields:
        A descriptor of subdir, reached without following a link, else OSError.
    """
    with _parent_of(backups_root, subdir) as parent, _held(parent, subdir.name) as own:
        yield own


def identity_by(descriptor: int) -> Identity:
    """
    Returns:
        Device, inode and last change of the directory behind the descriptor.
    """
    return _identity(os.fstat(descriptor))


def _identity(found: os.stat_result) -> Identity:
    # A new directory can get the inode number of a deleted one, the time of its last change it cannot.
    return found.st_dev, found.st_ino, found.st_ctime_ns


def _identity_in(parent: int, name: str) -> Identity:
    return _identity(os.stat(name, dir_fd=parent, follow_symlinks=False))


def delete_path(
    backups_root: Path, path: Path, identity: Optional[Identity]
) -> Optional[str]:
    """
    Args:
        backups_root: Folder the deletion must not leave.
        path: Directory below it.
        identity: What identity_by() said of the directory that was validated.

    Returns:
        None when the directory is gone, else why it is still there.
    """
    try:
        with _parent_of(backups_root, path) as parent, _held(parent, path.name) as own:
            # A folder beyond the path limit is missing in a stamp made by the real path, yet the shorter /proc path reaches it.
            unread = _unreadable_in(f"/proc/self/fd/{own}", os.path.abspath(path))
            # Reading a large backup takes long, so the name is compared only after it.
            if identity is None or not (
                identity_by(own) == _identity_in(parent, path.name) == identity
            ):
                return "it is not the directory that was validated, or it changed since"
            if unread:
                return f"it cannot be read completely, so the verdict proves nothing: {unread[0]}"
            mounted = _mounted_in(own)
            if mounted:
                return f"something is mounted in it: {mounted[0]}"
            _empty(own)
            if _identity_in(parent, path.name)[:2] != identity[:2]:
                return "another directory took its place while it was deleted"
            os.rmdir(path.name, dir_fd=parent)
    except (OSError, RecursionError) as error:
        return str(error)
    return None


@contextmanager
def _held(parent: int, name: str) -> Iterator[int]:
    held = os.open(name, FOLDER | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield held
    finally:
        os.close(held)


def _mounted_in(folder: int) -> List[str]:
    """
    Returns:
        Every mount point at or below the folder. The kernel writes space,
        tab, newline and backslash of a path in octal, and all else as it is.
    """
    here = os.path.join(os.readlink(f"/proc/self/fd/{folder}"), "")
    points = [
        os.fsdecode(re.sub(rb"\\([0-7]{3})", lambda code: bytes([int(code[1], 8)]), line.split(b" ")[4]))
        for line in MOUNTS.read_bytes().split(b"\n")[:-1]
    ]
    return [point for point in points if os.path.join(point, "").startswith(here)]


def _empty(folder: int) -> None:
    with os.scandir(folder) as entries:
        content = [(entry.name, entry.is_dir(follow_symlinks=False)) for entry in entries]
    for name, is_folder in content:
        if is_folder:
            shutil.rmtree(f"/proc/self/fd/{folder}/{name}")
        else:
            os.unlink(name, dir_fd=folder)


def _unreadable_in(*spellings: str) -> List[OSError]:
    """
    Args:
        spellings: Paths that lead to the same folder.
    """
    errors: List[OSError] = []
    for folder in spellings:
        for _ in os.walk(folder, onerror=errors.append):
            pass
    return errors
