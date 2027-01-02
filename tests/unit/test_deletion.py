#!/usr/bin/env python3
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from cleanback import __main__ as main  # noqa: E402
from cleanback.deletion import delete_path, identity_by, opened, shown  # noqa: E402

STAND_IN = Path(__file__).with_name("dirval_stand_in")


def identity_of(root, path):
    with opened(root, path) as own:
        return identity_by(own)


class Folders(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name, "root")
        self.backups = self.root / "ID" / "backup-docker-to-local"
        self.backup = self.make(self.backups / "changed")
        self.outside = Path(folder.name, "outside")
        self.foreign = self.make(self.outside / "backup-docker-to-local" / "changed")

    def make(self, path):
        path.mkdir(parents=True)
        (path / "data").write_text("1", encoding="utf-8")
        return path

    def clean(self, *scope):
        out, err = io.StringIO(), io.StringIO()
        argv = ["--backups-root", str(self.root), *(scope or ["--all"]), "--dirval-cmd", str(STAND_IN), "--yes"]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = main.main(argv)
        return rc, out.getvalue() + err.getvalue()


class DeletePathTests(Folders):
    def test_the_validated_directory_goes(self):
        identity = identity_of(self.root, self.backup)
        self.assertIsNone(delete_path(self.root, self.backup, identity))
        self.assertFalse(self.backup.exists())

    def test_a_link_put_in_the_way_after_the_validation_leads_nowhere(self):
        identity = identity_of(self.root, self.backup)
        self.backups.rename(self.root / "moved")
        self.backups.symlink_to(self.foreign.parent)
        self.assertIsNotNone(delete_path(self.root, self.backup, identity))
        self.assertTrue((self.foreign / "data").exists())

    def test_another_directory_in_the_same_place_stays(self):
        identity = identity_of(self.root, self.backup)
        self.backup.rename(self.root / "moved")
        self.make(self.backup)
        self.assertIn("not the directory", delete_path(self.root, self.backup, identity))
        self.assertTrue((self.backup / "data").exists())

    def test_a_directory_swapped_in_while_the_backup_is_read_stays(self):
        identity = identity_of(self.root, self.backup)

        def swap(*_spellings):
            self.backup.rename(self.root / "moved")
            self.make(self.backup)
            return []

        with mock.patch("cleanback.deletion._unreadable_in", swap):
            self.assertIn("not the directory", delete_path(self.root, self.backup, identity))
        self.assertTrue((self.backup / "data").exists())

    def test_a_directory_swapped_in_after_the_last_comparison_keeps_its_files(self):
        identity = identity_of(self.root, self.backup)

        def swap(_parent, _name):
            self.backup.rename(self.root / "moved")
            self.make(self.backup)
            return identity

        with mock.patch("cleanback.deletion._identity_in", swap):
            self.assertIsNotNone(delete_path(self.root, self.backup, identity))
        self.assertTrue((self.backup / "data").exists())

    def test_an_empty_directory_swapped_in_during_the_deletion_stays(self):
        identity = identity_of(self.root, self.backup)

        def swap(_folder):
            self.backup.rename(self.root / "moved")
            self.backup.mkdir()

        with mock.patch("cleanback.deletion._empty", swap):
            self.assertIn("took its place", delete_path(self.root, self.backup, identity))
        self.assertTrue(self.backup.exists())

    def test_a_directory_that_changed_since_the_validation_stays(self):
        identity = identity_of(self.root, self.backup)
        time.sleep(0.05)
        (self.backup / "late").write_text("1", encoding="utf-8")
        self.assertIn("changed since", delete_path(self.root, self.backup, identity))
        self.assertTrue((self.backup / "data").exists())

    def test_a_backup_with_something_mounted_in_it_stays(self):
        self.make(self.backup / "a b\rc")
        identity = identity_of(self.root, self.backup)
        mounts = self.root / "mountinfo"
        point = str(self.backup.resolve() / "a b\rc").replace(" ", "\\040")
        mounts.write_bytes(f"36 35 98:0 / {point} rw - ext4 /dev/x\ry rw\n".encode())
        with mock.patch("cleanback.deletion.MOUNTS", mounts):
            self.assertIn("mounted", delete_path(self.root, self.backup, identity))
        self.assertTrue((self.backup / "data").exists())

    def test_a_link_inside_the_backup_goes_without_its_target(self):
        (self.backup / "file").symlink_to(self.foreign / "data")
        (self.backup / "folder").symlink_to(self.foreign)
        self.make(self.backup / "inner")
        identity = identity_of(self.root, self.backup)
        self.assertIsNone(delete_path(self.root, self.backup, identity))
        self.assertFalse(self.backup.exists())
        self.assertTrue((self.foreign / "data").exists())

    def test_a_backup_nested_too_deep_is_reported(self):
        self.make(self.backup / "inner")
        identity = identity_of(self.root, self.backup)
        with mock.patch("shutil.rmtree", side_effect=RecursionError("too deep")):
            self.assertEqual(delete_path(self.root, self.backup, identity), "too deep")

    @unittest.skipIf(os.geteuid() == 0, "root reads every folder")
    def test_a_backup_that_cannot_be_read_completely_stays(self):
        locked = self.make(self.backup / "locked")
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        identity = identity_of(self.root, self.backup)
        self.assertIn("cannot be read", delete_path(self.root, self.backup, identity))
        self.assertTrue((self.backup / "data").exists())

    def test_a_backup_with_a_folder_beyond_the_path_limit_stays(self):
        limit = os.pathconf(self.backup, "PC_PATH_MAX")
        with opened(self.root, self.backup) as own:
            deep = f"/proc/self/fd/{own}"
            while len(deep) + 200 < limit:
                deep += "/" + "x" * 99
            deep += "/" + "y" * (limit - len(deep) - 12)
            os.makedirs(deep)
        identity = identity_of(self.root, self.backup)
        self.assertIn("cannot be read", delete_path(self.root, self.backup, identity))
        self.assertTrue((self.backup / "data").exists())


class RunTests(Folders):
    def test_linked_folders_are_left_out(self):
        (self.root / "LINKED").symlink_to(self.outside)
        (self.root / "HALF").mkdir()
        (self.root / "HALF" / "backup-docker-to-local").symlink_to(self.foreign.parent)
        (self.backups / "leaf").symlink_to(self.foreign)
        rc, out = self.clean()
        self.assertEqual(rc, 0, msg=out)
        self.assertFalse(self.backup.exists())
        self.assertTrue((self.foreign / "data").exists())

    def test_a_linked_leaf_takes_no_place_of_the_backups_to_keep(self):
        (self.backups / "latest").symlink_to(self.backup)
        self.clean("--all", "--force-keep", "1")
        self.assertTrue(self.backup.exists())

    def test_a_link_that_cannot_be_followed_does_not_stop_the_run(self):
        (self.root / "ENDLESS").symlink_to("x" * 300)
        (self.backups / "endless").symlink_to("x" * 300)
        rc, out = self.clean()
        self.assertEqual(rc, 0, msg=out)
        self.assertFalse(self.backup.exists())

    def test_dirval_judges_the_directory_that_would_be_deleted(self):
        judged = []

        def swapped(command, **_options):
            self.backups.rename(self.root / "moved")
            self.make(self.backup)
            judged.append(os.path.samefile(command[1], self.root / "moved" / "changed"))
            return subprocess.CompletedProcess(command, 0, "", "")

        with mock.patch("cleanback.validation.subprocess.run", swapped):
            self.clean()
        self.assertEqual(judged, [True])

    def test_a_name_with_a_line_break_forges_no_verdict(self):
        name = "crash\nValidation failed"
        self.make(self.backups / name)
        rc, out = self.clean()
        self.assertEqual(rc, 1, msg=out)
        self.assertTrue((self.backups / name / "data").exists())
        self.assertFalse(self.backup.exists())

    def test_no_workers_is_a_wrong_call(self):
        self.assertEqual(self.clean("--all", "--workers", "0")[0], 2)
        self.assertTrue(self.backup.exists())

    def test_an_id_cannot_leave_the_root(self):
        (self.root / "LINKED").symlink_to(self.outside)
        self.make(self.outside / "sub" / "backup-docker-to-local" / "changed")
        for name in ("../outside", str(self.outside), "LINKED", "LINKED/sub"):
            with self.subTest(name):
                self.assertEqual(self.clean("--id", name)[0], 2)
                self.assertTrue((self.foreign / "data").exists())

    def test_an_id_may_name_a_folder_further_down(self):
        nested = self.make(self.root / "HOST" / "sub" / "backup-docker-to-local" / "changed")
        self.assertEqual(self.clean("--id", "HOST/sub")[0], 0)
        self.assertFalse(nested.exists())
        self.assertTrue(self.backup.exists())

    def test_a_name_that_is_no_text_does_not_stop_the_run(self):
        os.mkdir(os.fsencode(self.backups) + b"/\xff")
        rc, out = self.clean()
        self.assertEqual(rc, 0, msg=out)
        self.assertFalse(self.backup.exists())
        self.assertIn("\\udcff", out)

    def test_a_name_cannot_add_a_line_to_the_output(self):
        (self.backup / "a\nSummary: deleted=0\x1b[2K").mkdir()
        _, out = self.clean()
        self.assertNotIn("\nSummary: deleted=0", out)
        self.assertNotIn("\x1b", out)

    def test_only_the_last_line_of_dirval_is_its_verdict(self):
        self.backup.rename(self.backups / "Validation failed")
        rc, out = self.clean()
        self.assertEqual(rc, 1)
        self.assertTrue((self.backups / "Validation failed").exists(), msg=out)

    def test_a_dirval_that_may_not_run_deletes_nothing(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = main.main(["--backups-root", str(self.root), "--all", "--dirval-cmd", str(self.backup / "data"), "--yes"])
        self.assertEqual(rc, 1)
        self.assertIn("cannot be started", out.getvalue())
        self.assertTrue(self.backup.exists())


class ShownTests(unittest.TestCase):
    def test_letters_stay_and_control_characters_are_escaped(self):
        self.assertEqual(shown("Jörg ✔ a\r\nb\x1b"), "Jörg ✔ a\\r\\nb\\x1b")


if __name__ == "__main__":
    unittest.main(verbosity=2)
