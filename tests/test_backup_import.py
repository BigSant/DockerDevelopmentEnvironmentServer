"""bin/backup-import: a handed-over dump stored as an environment's fresh backup (only in a temporary root)."""

import hermetic  # noqa: F401  first: no test touches the installed server (tests/hermetic.py)
import gzip
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class BackupImportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        app = self.tmp / "projects/demo/app"
        (app / "env").mkdir(parents=True)
        (app / "Makefile").write_text("")

    def run_import(self, *arguments):
        return subprocess.run([sys.executable, str(ROOT / "bin/backup-import"), "--check", *arguments], capture_output=True,
                              text=True, env={**{key: value for key, value in os.environ.items() if not key.startswith("SETUP_SERVER_")},
                                   "SETUP_SERVER_ROOT": str(self.tmp)})

    def dump(self, name, content, compress=True):
        path = self.tmp / name
        path.write_bytes(gzip.compress(content) if compress else content)
        return path

    def test_a_sql_dump_is_accepted_and_named_as_a_fresh_backup(self):
        path = self.dump("stage.sql.gz", b"-- MySQL dump 10.13\nCREATE TABLE `ps_shop` (`id` int);\n")
        done = self.run_import("--project", "demo", "--env", "stage", "--time", "20261202T120000", str(path))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("fresh-stage-20261202T120000Z.sql.gz", done.stdout)

    def test_what_is_not_a_complete_sql_gzip_is_refused(self):
        for path in (self.dump("plain.sql.gz", b"CREATE TABLE x (a int);", compress=False),
                     self.dump("text.sql.gz", b"hello world"),
                     self.dump("cut.sql.gz", gzip.compress(b"CREATE TABLE x (a int);" * 1000)[:40], compress=False)):
            self.assertEqual(self.run_import("--project", "demo", "--env", "stage", str(path)).returncode, 2, path)
        path = self.dump("ok.sql.gz", b"CREATE TABLE x (a int);")
        self.assertEqual(self.run_import("--project", "nope", "--env", "stage", str(path)).returncode, 2)
        self.assertEqual(self.run_import("--project", "demo", "--env", "../x", str(path)).returncode, 2)


if __name__ == "__main__":
    unittest.main()
