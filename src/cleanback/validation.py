from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from cleanback.deletion import Identity, identity_by, opened


@dataclass(frozen=True)
class ValidationResult:
    subdir: Path
    ok: bool
    returncode: int
    stderr: str
    stdout: str
    identity: Optional[Identity] = None


def run_dirval_validate(
    backups_root: Path, subdir: Path, dirval_cmd: str, timeout: float
) -> ValidationResult:
    """
    Execute dirval on the opened directory, so that no folder put in its place
    meanwhile can be judged for it:
        <dirval_cmd> /proc/self/fd/<descriptor> --validate
    Return ValidationResult with ok = (returncode == 0).
    """
    try:
        with opened(backups_root, subdir) as own:
            return _ask_dirval(own, subdir, dirval_cmd, timeout)
    except OSError as error:
        return ValidationResult(
            subdir=subdir,
            ok=False,
            returncode=4,
            stderr=f"the directory cannot be opened: {error}",
            stdout="",
        )


def _ask_dirval(
    own: int, subdir: Path, dirval_cmd: str, timeout: float
) -> ValidationResult:
    identity = identity_by(own)
    cmd = [dirval_cmd, f"/proc/self/fd/{own}", "--validate"]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            text=True,
            errors="backslashreplace",
            timeout=timeout,
            pass_fds=(own,),
        )
        return ValidationResult(
            subdir=subdir,
            ok=(proc.returncode == 0),
            returncode=proc.returncode,
            stderr=(proc.stderr or "").strip(),
            stdout=(proc.stdout or "").strip(),
            identity=identity,
        )
    except subprocess.TimeoutExpired:
        return ValidationResult(
            subdir=subdir,
            ok=False,
            returncode=124,
            stderr=f"dirval timed out after {timeout}s",
            stdout="",
        )
    except OSError as error:
        return ValidationResult(
            subdir=subdir,
            ok=False,
            returncode=127,
            stderr=f"dirval cannot be started (dirval-cmd: {dirval_cmd}): {error}",
            stdout="",
        )
