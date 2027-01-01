#!/usr/bin/env python3
"""
Cleanup Failed Docker Backups — parallel validator (using dirval)
with optional "keep last N backups" behavior in --all mode.

Validates backup subdirectories under:
- <BACKUPS_ROOT>/<ID>/backup-docker-to-local          (when --id is used)
- <BACKUPS_ROOT>/*/backup-docker-to-local             (when --all is used)

For each subdirectory:
- Runs `dirval <subdir> --validate`.
- If dirval says that the validation failed, it lists the contents and asks
  whether to delete. Any other answer of dirval deletes nothing.
- With --yes, deletions happen automatically (no prompt).

Parallelism:
- Validation runs in parallel (thread pool). Deletions are performed afterwards
  sequentially (to keep prompts sane).
"""

from __future__ import annotations

import argparse
import multiprocessing
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

from cleanback.deletion import Identity, delete_path, identity_of, shown


@dataclass(frozen=True)
class ValidationResult:
    subdir: Path
    ok: bool
    returncode: int
    stderr: str
    stdout: str


def _sorted_timestamp_subdirs(path: Path) -> List[Path]:
    # Timestamp-like folder names sort correctly lexicographically.
    # We keep it simple: sort by name.
    return sorted([p for p in path.iterdir() if _is_own_dir(p)], key=lambda p: p.name)


def _is_own_dir(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def _apply_force_keep(subdirs: List[Path], force_keep: int) -> List[Path]:
    if force_keep <= 0:
        return subdirs
    if len(subdirs) <= force_keep:
        return []
    return subdirs[:-force_keep]


def discover_target_subdirs(
    backups_root: Path, backup_id: Optional[str], all_mode: bool, force_keep: int
) -> List[Path]:
    """
    Return a list of subdirectories to validate:
      - If backup_id is given: <root>/<id>/backup-docker-to-local/* (dirs only)
      - If --all: for each <root>/* that has backup-docker-to-local, include its subdirs
    force_keep:
      - Skips the last N timestamp subdirectories inside each backup-docker-to-local folder.
    Links below the root are never followed.
    """
    targets: List[Path] = []
    if force_keep < 0:
        raise ValueError("--force-keep must be >= 0")

    if not backups_root.is_dir():
        raise FileNotFoundError(f"Backups root does not exist: {backups_root}")

    if all_mode:
        backup_folders = sorted(
            [p for p in backups_root.iterdir() if _is_own_dir(p)],
            key=lambda p: p.name,
        )
        for backup_folder in backup_folders:
            candidate = backup_folder / "backup-docker-to-local"
            if _is_own_dir(candidate):
                subdirs = _sorted_timestamp_subdirs(candidate)
                subdirs = _apply_force_keep(subdirs, force_keep)
                targets.extend(subdirs)
    else:
        if not backup_id:
            raise ValueError("Either --id or --all must be provided.")
        if Path(backup_id).is_absolute() or ".." in Path(backup_id).parts:
            raise ValueError("--id must name a folder below the backups root")
        below = Path(backup_id, "backup-docker-to-local")
        base = backups_root / below
        folders = [below, *list(below.parents)[:-1]]
        if not all(_is_own_dir(backups_root / folder) for folder in folders):
            raise FileNotFoundError(f"Directory does not exist or is a link: {base}")
        subdirs = _sorted_timestamp_subdirs(base)
        subdirs = _apply_force_keep(subdirs, force_keep)
        targets = subdirs

    return targets


def run_dirval_validate(
    subdir: Path, dirval_cmd: str, timeout: float
) -> ValidationResult:
    """
    Execute dirval:
        <dirval_cmd> "<SUBDIR>" --validate
    Return ValidationResult with ok = (returncode == 0).
    """
    cmd = [dirval_cmd, str(subdir.absolute()), "--validate"]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            text=True,
            errors="backslashreplace",
            timeout=timeout,
        )
        return ValidationResult(
            subdir=subdir,
            ok=(proc.returncode == 0),
            returncode=proc.returncode,
            stderr=(proc.stderr or "").strip(),
            stdout=(proc.stdout or "").strip(),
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


def parallel_validate(
    subdirs: List[Path], dirval_cmd: str, workers: int, timeout: float
) -> List[ValidationResult]:
    results: List[ValidationResult] = []
    if not subdirs:
        return results

    print(
        f"Validating {len(subdirs)} directories with {workers} workers (dirval: {dirval_cmd})..."
    )
    start = time.time()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        future_map = {
            pool.submit(run_dirval_validate, sd, dirval_cmd, timeout): sd
            for sd in subdirs
        }
        for fut in as_completed(future_map):
            res = fut.result()
            status = "ok" if res.ok else "error"
            print(f"[{status}] {shown(res.subdir)}")
            results.append(res)

    elapsed = time.time() - start
    print(f"Validation finished in {elapsed:.2f}s")
    return results


def print_dir_listing(path: Path, max_items: int = 50) -> None:
    try:
        entries = sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except Exception as e:
        print(f"  (unable to list: {shown(e)})")
        return

    for i, entry in enumerate(entries):
        typ = "<DIR>" if entry.is_dir() else "     "
        print(f"  {typ} {shown(entry.name)}")
        if i + 1 >= max_items and len(entries) > i + 1:
            print(f"  ... (+{len(entries) - (i + 1)} more)")
            break


def confirm(prompt: str) -> bool:
    try:
        return input(prompt).strip().lower() in {"y", "yes"}
    except EOFError:
        return False


def process_deletions(
    failures: List[ValidationResult],
    assume_yes: bool,
    backups_root: Path,
    identities: Dict[Path, Optional[Identity]],
) -> int:
    deleted_count = 0
    for res in failures:
        print("\n" + "=" * 80)
        print(f"Validation failed for: {shown(res.subdir)}")
        if res.stderr:
            print(f"stderr: {shown(res.stderr)}")
        if res.stdout:
            print(f"stdout: {shown(res.stdout)}")
        print("Contents:")
        print_dir_listing(res.subdir)

        should_delete = assume_yes or confirm("Delete this subdirectory? [y/N]: ")
        if not should_delete:
            continue

        print(f"Deleting: {shown(res.subdir)}")
        reason = delete_path(backups_root, res.subdir, identities[res.subdir])
        if reason is None:
            print(f"Deleted: {shown(res.subdir)}")
            deleted_count += 1
        else:
            print(f"Failed to delete {shown(res.subdir)}: {shown(reason)}")

    return deleted_count


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Validate (and optionally delete) failed backup subdirectories in parallel using dirval."
    )

    parser.add_argument(
        "--backups-root",
        required=True,
        type=Path,
        help="Root directory containing backup folders (required).",
    )

    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument(
        "--id", dest="backup_id", help="Backup folder name under backups root."
    )
    scope.add_argument(
        "--all",
        dest="all_mode",
        action="store_true",
        help="Scan all backups root/* folders.",
    )

    parser.add_argument(
        "--dirval-cmd",
        default="dirval",
        help="dirval executable/command to run (default: 'dirval').",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=max(2, multiprocessing.cpu_count()),
        help="Number of parallel validator workers (default: CPU count).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=300.0,
        help="Per-directory dirval timeout in seconds (supports floats; default: 300).",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Do not prompt; delete failing directories automatically.",
    )
    parser.add_argument(
        "--force-keep",
        type=int,
        default=0,
        help="Keep (skip) the last N timestamp subdirectories inside each backup-docker-to-local folder (default: 0).",
    )
    return parser.parse_args(argv)


def _is_timeout(res: ValidationResult) -> bool:
    return res.returncode == 124


def _is_dirval_missing(res: ValidationResult) -> bool:
    return res.returncode == 127


def _is_invalid(res: ValidationResult) -> bool:
    return res.returncode == 1 and any(
        line.startswith("Validation failed") for line in res.stdout.splitlines()[-1:]
    )


def _is_unstamped(res: ValidationResult) -> bool:
    return res.returncode == 3


def _is_crash(res: ValidationResult) -> bool:
    return not (
        res.ok
        or _is_invalid(res)
        or _is_unstamped(res)
        or _is_timeout(res)
        or _is_dirval_missing(res)
    )


def _print_kept(title: str, label: str, kept: List[ValidationResult]) -> None:
    """
    title: What happened to the directories.
    label: Word in front of each directory.
    kept: Results of the directories that stay.
    """
    if not kept:
        return
    print(f"- {title}: {len(kept)} (will NOT delete these)")
    for res in kept[:10]:
        print(f"  {label}: {shown(res.subdir)}")
    if len(kept) > 10:
        print(f"  ... (+{len(kept) - 10} more)")


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)

    try:
        subdirs = discover_target_subdirs(
            args.backups_root,
            args.backup_id,
            bool(args.all_mode),
            int(args.force_keep),
        )
    except Exception as e:
        print(f"ERROR: {shown(e)}", file=sys.stderr)
        return 2

    if not subdirs:
        print("No subdirectories to validate. Nothing to do.")
        return 0

    identities = {subdir: identity_of(args.backups_root, subdir) for subdir in subdirs}
    results = parallel_validate(subdirs, args.dirval_cmd, args.workers, args.timeout)

    invalids = [r for r in results if _is_invalid(r)]
    timeouts = [r for r in results if _is_timeout(r)]
    missing = [r for r in results if _is_dirval_missing(r)]
    unstamped = [r for r in results if _is_unstamped(r)]
    crashed = [r for r in results if _is_crash(r)]

    deleted = 0
    if invalids:
        print(f"\n{len(invalids)} directory(ies) are invalid (dirval rc=1).")
        deleted = process_deletions(
            invalids, args.yes, args.backups_root, identities
        )

    ok_count = sum(1 for r in results if r.ok)
    summary = f"\nSummary: deleted={deleted}, invalid={len(invalids)}, ok={ok_count}"

    if unstamped:
        print("\nBackups that nobody can validate:")
        _print_kept("without a usable stamp", "no stamp", unstamped)
        summary += f", unstamped={len(unstamped)}"

    if timeouts or missing or crashed:
        print("\nERROR: validation infrastructure problem detected.")
        _print_kept("timeouts", "timeout", timeouts)
        _print_kept("dirval missing", "missing", missing)
        _print_kept("dirval crashed", "crash", crashed)
        for text in sorted({(r.stderr or r.stdout).splitlines()[-1] for r in timeouts + missing + crashed if r.stderr or r.stdout}):
            print(f"  dirval says: {shown(text)}")

        print(
            f"{summary}, timeouts={len(timeouts)}, missing={len(missing)}, crashed={len(crashed)}"
        )
        return 1

    if not invalids and not unstamped:
        print("\nAll directories validated successfully. No action required.")
        return 0

    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
