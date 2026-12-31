from __future__ import annotations

import os
import shutil
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

Identity = Tuple[int, int]

FOLDER = os.O_RDONLY | os.O_DIRECTORY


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


def _identity_in(parent: int, name: str) -> Identity:
    found = os.stat(name, dir_fd=parent, follow_symlinks=False)
    return found.st_dev, found.st_ino


def identity_of(backups_root: Path, subdir: Path) -> Optional[Identity]:
    """
    Returns:
        Device and inode of the directory; None when it cannot be reached
        without following a link.
    """
    try:
        with _parent_of(backups_root, subdir) as parent:
            return _identity_in(parent, subdir.name)
    except OSError:
        return None


def delete_path(
    backups_root: Path, path: Path, identity: Optional[Identity]
) -> Optional[str]:
    """
    Args:
        backups_root: Folder the deletion must not leave.
        path: Directory below it.
        identity: What identity_of() said before the validation.

    Returns:
        None when the directory is gone, else why it is still there.
    """
    try:
        with _parent_of(backups_root, path) as parent:
            # The descriptor keeps the way to the directory, whatever its path means by now.
            held = f"/proc/self/fd/{parent}/{path.name}"
            unread = _unreadable_in(held)
            # Reading a large backup takes long, so the identity is compared only after it.
            if identity is None or _identity_in(parent, path.name) != identity:
                return "it is not the directory that was validated"
            if unread:
                return f"it cannot be read completely, so the verdict proves nothing: {unread[0]}"
            shutil.rmtree(held)
    except (OSError, RecursionError) as error:
        return str(error)
    return None


def _unreadable_in(folder: str) -> List[OSError]:
    errors: List[OSError] = []
    for _ in os.walk(folder, onerror=errors.append):
        pass
    return errors
