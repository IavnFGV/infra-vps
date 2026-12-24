import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
# A stand-in for rclone: the remote `gdrive:` is a local folder.
RCLONE = r'''#!/usr/bin/env python3
import os, shutil, sys
from pathlib import Path
root = Path(os.environ["FAKE_DRIVE"])
def p(x): return root / x.split(":", 1)[1] if x.startswith("gdrive:") else Path(x)
a = [x for x in sys.argv[1:] if not x.startswith("--") and x != "-R" and not x.isdigit()]
if os.environ.get("FAKE_FAIL") == a[0]: sys.exit(5)
if a[0] == "listremotes": print("gdrive:")
elif a[0] == "mkdir": p(a[1]).mkdir(parents=True, exist_ok=True)
elif a[0] == "lsf":
    d = p(a[1])
    if "--dirs-only" in sys.argv: [print(f"{x.relative_to(d)}/") for x in d.rglob("*") if x.is_dir()]
    else: [print(x.name) for x in d.iterdir() if x.is_file()]
elif a[0] == "cat": print(p(a[1]).read_text(), end="")
elif a[0] == "copyto": shutil.copy(p(a[1]), p(a[2]))
elif a[0] == "copy": shutil.copytree(p(a[1]), p(a[2]), dirs_exist_ok=True)
elif a[0] == "sync": shutil.rmtree(p(a[2])); shutil.copytree(p(a[1]), p(a[2]))
'''


class DriveSyncTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        (self.tmp / "rclone").write_text(RCLONE)
        (self.tmp / "rclone").chmod(0o755)
        self.drive = self.tmp / "drive"
        self.remote = self.drive / "files"
        self.remote.mkdir(parents=True)

    def node(self, name, with_data):
        root = self.tmp / name
        root.mkdir()
        (self.tmp / f"{name}.id").write_text(name)
        if with_data:
            (root / "services/bot").mkdir(parents=True)
            (root / "services/bot/db").write_text("data")

    def push(self, name, *args, **extra):
        env = dict(os.environ, ENV_FILE="/nonexistent", RCLONE_BIN=str(self.tmp / "rclone"),
                   DRIVE_REMOTE="gdrive", DRIVE_PATH="files", LOCAL_SYNC_ROOT=str(self.tmp / name),
                   MACHINE_ID_FILE=str(self.tmp / f"{name}.id"), LOCK_FILE=str(self.tmp / "lock"),
                   FAKE_DRIVE=str(self.drive), **extra)
        return subprocess.run(["bash", str(ROOT / "scripts/drive-sync-push.sh"), *args],
                              env=env, capture_output=True, text=True)

    def saved(self):
        return (self.remote / "services/bot/db").exists()

    def test_existing_server_adopts_the_remote_and_keeps_pushing(self):
        self.node("old", True)
        (self.remote / "services/bot").mkdir(parents=True)   # before the marker existed
        self.assertEqual(self.push("old").returncode, 0)
        self.assertEqual(self.push("old").returncode, 0)
        self.assertTrue(self.saved())

    def test_empty_new_server_does_not_wipe_backups(self):
        self.node("old", True)
        self.push("old")
        self.node("new", False)
        for args in ([], ["--claim"]):
            result = self.push("new", *args)
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn("--restore", result.stderr)
            self.assertTrue(self.saved())

    def test_empty_server_without_marker_does_not_wipe_backups(self):
        (self.remote / "services/bot").mkdir(parents=True)
        (self.remote / "services/bot/db").write_text("data")
        self.node("new", False)
        self.assertEqual(self.push("new").returncode, 1)
        self.assertTrue(self.saved())

    def test_move_restore_claim_then_old_server_stops(self):
        self.node("old", True)
        self.push("old")
        self.node("new", False)
        self.assertEqual(self.push("new", "--restore").returncode, 0)
        self.assertEqual(self.push("new").returncode, 1)   # restored, not claimed yet
        self.assertEqual(self.push("new", "--claim").returncode, 0)
        self.assertEqual(self.push("new").returncode, 0)
        self.assertEqual(self.push("old").returncode, 1)
        self.assertTrue(self.saved())

    def test_remote_listing_failure_stops_the_push(self):
        self.node("old", True)
        self.push("old")
        self.node("new", False)
        self.assertNotEqual(self.push("new", FAKE_FAIL="lsf").returncode, 0)
        self.assertTrue(self.saved())

    def test_second_push_skips_while_first_runs(self):
        self.node("old", True)
        holder = subprocess.Popen(["flock", str(self.tmp / "lock"), "sh", "-c", "echo held; sleep 30"],
                                  stdout=subprocess.PIPE, text=True, start_new_session=True)
        try:
            holder.stdout.readline()
            result = self.push("old")
        finally:
            os.killpg(holder.pid, 15)
            holder.wait()
            holder.stdout.close()
        self.assertEqual(result.returncode, 0)
        self.assertIn("still running", result.stdout)
        self.assertFalse(self.saved())


if __name__ == "__main__":
    unittest.main()
