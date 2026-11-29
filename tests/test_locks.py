import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from jarvis_orchestrator.locks import FileLock


class FileLockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="jarvis-lock-test-")
        self.root = Path(self.temp.name)
        self.path = self.root / "coordinator.lock"

    def tearDown(self):
        self.temp.cleanup()

    def test_separate_handles_in_same_process_are_exclusive(self):
        self.path.write_text("keep this evidence", encoding="utf-8")
        with FileLock(self.path) as owner:
            self.assertGreaterEqual(owner.fileno(), 0)
            with self.assertRaises(BlockingIOError):
                FileLock(self.path).acquire()
        with FileLock(self.path):
            pass
        self.assertEqual(self.path.read_text(encoding="utf-8"), "keep this evidence")

    def test_context_exception_and_repeated_release_are_safe(self):
        owner = FileLock(self.path)
        with self.assertRaisesRegex(RuntimeError, "simulated"):
            with owner:
                raise RuntimeError("simulated")
        owner.release()
        with self.assertRaises(ValueError):
            owner.fileno()
        with FileLock(self.path):
            pass

    def test_blocking_acquire_waits_until_previous_owner_closes(self):
        acquired = threading.Event()
        failures = []
        owner = FileLock(self.path).acquire()

        def wait_for_lock():
            try:
                with FileLock(self.path, blocking=True):
                    acquired.set()
            except BaseException as error:
                failures.append(error)

        thread = threading.Thread(target=wait_for_lock, daemon=True)
        thread.start()
        try:
            self.assertFalse(acquired.wait(0.1))
        finally:
            owner.release()
        self.assertTrue(acquired.wait(3))
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [])

    def test_cross_process_lock_is_released_on_owner_death(self):
        ready = self.root / "ready"
        script = (
            "from jarvis_orchestrator.locks import FileLock; from pathlib import Path; import time; "
            f"lock=FileLock({str(self.path)!r}).acquire(); Path({str(ready)!r}).touch(); time.sleep(30)"
        )
        child = subprocess.Popen([sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[1],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 5
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(ready.exists(), "lock holder did not become ready")
            with self.assertRaises(BlockingIOError):
                FileLock(self.path).acquire()
            child.kill()
            child.communicate(timeout=5)
            with FileLock(self.path):
                pass
        finally:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=5)

    def test_symlink_lock_path_is_rejected_without_changing_target(self):
        target = self.root / "target"
        target.write_text("keep", encoding="utf-8")
        try:
            self.path.symlink_to(target)
        except OSError as error:
            if os.name == "nt" and getattr(error, "winerror", None) == 1314:
                self.skipTest("Creating symlinks requires Windows Developer Mode or privileges")
            raise
        with self.assertRaises(OSError):
            FileLock(self.path).acquire()
        self.assertEqual(target.read_text(encoding="utf-8"), "keep")
        self.assertTrue(self.path.is_symlink())

    def test_directory_is_not_a_lock_file(self):
        self.path.mkdir()
        with self.assertRaises(OSError):
            FileLock(self.path).acquire()
        self.assertTrue(self.path.is_dir())

    @unittest.skipIf(os.name == "nt", "Windows locks do not transfer through handle inheritance")
    def test_explicitly_inherited_descriptor_preserves_posix_launch_lock(self):
        owner = FileLock(self.path).acquire()
        child = subprocess.Popen([sys.executable, "-c", "import sys; print('ready',flush=True); sys.stdin.read()"],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 pass_fds=(owner.fileno(),))
        try:
            self.assertEqual(child.stdout.readline(), b"ready\n")
            owner.release()
            with self.assertRaises(BlockingIOError):
                FileLock(self.path).acquire()
            child.communicate(timeout=5)
            with FileLock(self.path):
                pass
        finally:
            owner.release()
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=5)


if __name__ == "__main__":
    unittest.main()
