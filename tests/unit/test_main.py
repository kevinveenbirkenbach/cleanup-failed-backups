#!/usr/bin/env python3
import io
import sys
import time
import tempfile
import unittest
import contextlib
from pathlib import Path
from unittest.mock import patch

# Import cleanback package entrypoint
ROOT = Path(__file__).resolve().parents[2]  # repo root
sys.path.insert(0, str(ROOT / "src"))
from cleanback import __main__ as main  # noqa: E402

# Keep tests snappy but reliable:
# - "timeout" dirs sleep far longer in fake dirval than any timeout
# - the others have --timeout seconds to start, also on a busy machine
FAKE_TIMEOUT_SLEEP = 60
SHORT_TIMEOUT = "3"

FAKE_DIRVAL = f"""#!/usr/bin/env python3
import sys, time, argparse, pathlib

def main():
    p = argparse.ArgumentParser()
    p.add_argument("path")
    p.add_argument("--validate", action="store_true")
    args = p.parse_args()

    d = pathlib.Path(args.path).resolve()
    name = d.name.lower()

    # Simulate a slow validation for timeout* dirs
    if "timeout" in name:
        time.sleep({FAKE_TIMEOUT_SLEEP})
        print("Simulated long run...")
        return 0

    # VALID file -> success
    if (d / "VALID").exists():
        print("ok")
        return 0

    # otherwise -> fail
    print("Validation failed. The hash value does not match.")
    return 1

if __name__ == "__main__":
    sys.exit(main())
"""


class CleanupBackupsUsingDirvalTests(unittest.TestCase):
    def setUp(self):
        # temp /Backups root
        self.tmpdir = tempfile.TemporaryDirectory()
        self.backups_root = Path(self.tmpdir.name)

        # fake dirval on disk
        self.dirval = self.backups_root / "dirval"
        self.dirval.write_text(FAKE_DIRVAL, encoding="utf-8")
        self.dirval.chmod(0o755)

        # structure:
        # /Backups/ID1/backup-docker-to-local/{goodA, badB, timeoutC}
        # /Backups/ID2/backup-docker-to-local/{goodX, badY}
        self.id1 = self.backups_root / "ID1" / "backup-docker-to-local"
        self.id2 = self.backups_root / "ID2" / "backup-docker-to-local"
        for p in [self.id1, self.id2]:
            p.mkdir(parents=True, exist_ok=True)

        self.goodA = self.id1 / "goodA"
        self.badB = self.id1 / "badB"
        self.timeoutC = self.id1 / "timeoutC"
        self.goodX = self.id2 / "goodX"
        self.badY = self.id2 / "badY"
        for p in [self.goodA, self.badB, self.timeoutC, self.goodX, self.badY]:
            p.mkdir(parents=True, exist_ok=True)

        # mark valids
        (self.goodA / "VALID").write_text("1", encoding="utf-8")
        (self.goodX / "VALID").write_text("1", encoding="utf-8")

        # Capture stdout/stderr
        self._stdout = io.StringIO()
        self._stderr = io.StringIO()
        self.stdout_cm = contextlib.redirect_stdout(self._stdout)
        self.stderr_cm = contextlib.redirect_stderr(self._stderr)
        self.stdout_cm.__enter__()
        self.stderr_cm.__enter__()

    def tearDown(self):
        self.stdout_cm.__exit__(None, None, None)
        self.stderr_cm.__exit__(None, None, None)
        self.tmpdir.cleanup()

    def run_main(self, argv):
        start = time.time()
        rc = main.main(argv)
        out = self._stdout.getvalue()
        err = self._stderr.getvalue()
        dur = time.time() - start
        self._stdout.seek(0)
        self._stdout.truncate(0)
        self._stderr.seek(0)
        self._stderr.truncate(0)
        return rc, out, err, dur

    def test_id_mode_yes_deletes_failures(self):
        rc, out, err, _ = self.run_main(
            [
                "--backups-root",
                str(self.backups_root),
                "--id",
                "ID1",
                "--dirval-cmd",
                str(self.dirval),
                "--workers",
                "4",
                "--timeout",
                SHORT_TIMEOUT,
                "--yes",
            ]
        )
        self.assertEqual(rc, 1, msg=err or out)
        self.assertTrue(self.goodA.exists(), "goodA should remain")
        self.assertFalse(self.badB.exists(), "badB should be deleted")
        self.assertTrue(
            self.timeoutC.exists(),
            "timeoutC should NOT be deleted (timeout is infra error)",
        )
        self.assertIn("Summary:", out)

    def test_all_mode(self):
        rc, out, err, _ = self.run_main(
            [
                "--backups-root",
                str(self.backups_root),
                "--all",
                "--dirval-cmd",
                str(self.dirval),
                "--workers",
                "4",
                "--timeout",
                SHORT_TIMEOUT,
                "--yes",
            ]
        )
        self.assertEqual(rc, 1, msg=err or out)
        self.assertTrue(self.goodA.exists())
        self.assertFalse(self.badB.exists())
        self.assertTrue(self.timeoutC.exists())
        self.assertTrue(self.goodX.exists())
        self.assertFalse(self.badY.exists())

    def test_all_mode_force_keep_skips_last_timestamp_subdir_per_backup_folder(self):
        # Subdirs are sorted by name.
        # --force-keep 1 skips the last subdir inside each backup-docker-to-local folder.
        rc, out, err, _ = self.run_main(
            [
                "--backups-root",
                str(self.backups_root),
                "--all",
                "--force-keep",
                "1",
                "--dirval-cmd",
                str(self.dirval),
                "--workers",
                "4",
                "--timeout",
                SHORT_TIMEOUT,
                "--yes",
            ]
        )
        self.assertEqual(rc, 0, msg=err or out)

        # ID1 sorted: badB, goodA, timeoutC -> timeoutC is skipped, others processed
        self.assertTrue(self.goodA.exists(), "goodA should remain")
        self.assertFalse(self.badB.exists(), "badB should be deleted")
        self.assertTrue(self.timeoutC.exists(), "timeoutC should be skipped (kept)")

        # ID2 sorted: badY, goodX -> goodX is skipped, badY processed
        self.assertTrue(self.goodX.exists(), "goodX should be skipped (kept)")
        self.assertFalse(self.badY.exists(), "badY should be processed and deleted")

    def test_dirval_missing_errors(self):
        rc, out, err, _ = self.run_main(
            [
                "--backups-root",
                str(self.backups_root),
                "--id",
                "ID1",
                "--dirval-cmd",
                str(self.backups_root / "nope-dirval"),
                "--timeout",
                SHORT_TIMEOUT,
                "--yes",
            ]
        )
        self.assertEqual(rc, 1, msg=err or out)
        self.assertIn("dirval missing", out + err)

    def test_no_targets_message(self):
        empty = self.backups_root / "EMPTY" / "backup-docker-to-local"
        empty.mkdir(parents=True, exist_ok=True)
        rc, out, err, _ = self.run_main(
            [
                "--backups-root",
                str(self.backups_root),
                "--id",
                "EMPTY",
                "--dirval-cmd",
                str(self.dirval),
                "--timeout",
                SHORT_TIMEOUT,
            ]
        )
        self.assertEqual(rc, 0)
        self.assertIn("No subdirectories to validate. Nothing to do.", out)

    def test_interactive_keeps_when_no(self):
        with patch("builtins.input", return_value=""):
            rc, out, err, _ = self.run_main(
                [
                    "--backups-root",
                    str(self.backups_root),
                    "--id",
                    "ID2",
                    "--dirval-cmd",
                    str(self.dirval),
                    "--workers",
                    "1",
                    "--timeout",
                    SHORT_TIMEOUT,
                ]
            )
        self.assertEqual(rc, 0, msg=err or out)
        self.assertTrue(self.badY.exists(), "badY should be kept without confirmation")
        self.assertTrue(self.goodX.exists())

    def test_interactive_yes_deletes(self):
        with patch("builtins.input", return_value="y"):
            rc, out, err, _ = self.run_main(
                [
                    "--backups-root",
                    str(self.backups_root),
                    "--id",
                    "ID2",
                    "--dirval-cmd",
                    str(self.dirval),
                    "--workers",
                    "1",
                    "--timeout",
                    SHORT_TIMEOUT,
                ]
            )
        self.assertEqual(rc, 0, msg=err or out)
        self.assertFalse(self.badY.exists(), "badY should be deleted")
        self.assertTrue(self.goodX.exists())


class AnswersOfDirvalTests(unittest.TestCase):
    def clean(self, *names):
        """
        names: Backups to create; dirval_stand_in answers by the name.
        """
        with tempfile.TemporaryDirectory() as folder:
            backups = Path(folder) / "ID" / "backup-docker-to-local"
            for name in names:
                (backups / name).mkdir(parents=True)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = main.main(
                    [
                        "--backups-root",
                        folder,
                        "--all",
                        "--dirval-cmd",
                        str(Path(__file__).with_name("dirval_stand_in")),
                        "--yes",
                    ]
                )
            return rc, out.getvalue(), sorted(path.name for path in backups.iterdir())

    def test_a_backup_stays_when_dirval_crashes(self):
        rc, out, left = self.clean("crash", "changed", "good")
        self.assertEqual(left, ["crash", "good"])
        self.assertEqual(rc, 1)
        self.assertIn("dirval crashed: 1", out)
        self.assertIn("RuntimeError: no answer", out)

    def test_a_killed_dirval_is_reported(self):
        rc, out, left = self.clean("killed")
        self.assertEqual(left, ["killed"])
        self.assertEqual(rc, 1)
        self.assertIn("dirval crashed: 1", out)

    def test_a_backup_that_cannot_be_read_stays_and_the_reason_is_shown(self):
        rc, out, left = self.clean("unreadable")
        self.assertEqual(left, ["unreadable"])
        self.assertEqual(rc, 1)
        self.assertIn("dirval says: Directory cannot be read: no answer from the disk\n", out)

    def test_the_reason_is_shown_when_it_reads_like_a_missing_dirval(self):
        rc, out, left = self.clean("diskless")
        self.assertEqual(left, ["diskless"])
        self.assertEqual(rc, 1)
        self.assertIn("dirval says: RuntimeError: disk not found\n", out)

    def test_a_backup_without_a_stamp_is_listed_and_stays(self):
        rc, out, left = self.clean("good", "unstamped")
        self.assertEqual(left, ["good", "unstamped"])
        self.assertEqual(rc, 0)
        self.assertRegex(out, r"no stamp: .*/unstamped\n")
        self.assertNotIn("All directories validated successfully", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
