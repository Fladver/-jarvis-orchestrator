"""Fail-closed Darwin inspection tests plus native experimental macOS checks."""
import errno
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from jarvis_orchestrator import macos_process as macos
from jarvis_orchestrator import process


def fake_psutil():
    class Error(Exception):
        pass

    class NoSuchProcess(Error):
        pass

    class ZombieProcess(NoSuchProcess):
        pass

    class AccessDenied(Error):
        pass

    return SimpleNamespace(
        Error=Error, NoSuchProcess=NoSuchProcess, ZombieProcess=ZombieProcess,
        AccessDenied=AccessDenied, STATUS_ZOMBIE="zombie", STATUS_DEAD="dead",
        Process=Mock(), pids=Mock(return_value=[4321]),
    )


def inspected(created=1000.0, status="running"):
    return SimpleNamespace(create_time=Mock(return_value=created), status=Mock(return_value=status))


class MacOSInspectionTests(unittest.TestCase):
    def setUp(self):
        self.api = fake_psutil()
        self.api.Process.return_value = inspected()
        self.psutil_patch = patch.object(macos, "_psutil", return_value=self.api)
        self.psutil_patch.start()
        self.addCleanup(self.psutil_patch.stop)

    def child(self, token=None, returncode=None):
        return SimpleNamespace(pid=4321, returncode=returncode,
                               _jarvis_start_token=token or "darwin:" + float(1000).hex(),
                               poll=Mock(side_effect=AssertionError("must not reap")),
                               wait=Mock(side_effect=AssertionError("must not reap")))

    def test_missing_optional_dependency_is_actionable(self):
        self.psutil_patch.stop()
        with patch.dict(sys.modules, {"psutil": None}):
            with self.assertRaisesRegex(process.ProcessError, r"experimental.*jarvis-orchestrator\[macos\]"):
                macos.require_macos()

    def test_each_token_uses_fresh_creation_identity(self):
        self.api.Process.side_effect = [inspected(1000.0), inspected(1000.00001)]
        first = macos.process_start_token(4321)
        second = macos.process_start_token(4321)
        self.assertNotEqual(first, second)
        self.assertTrue(first.startswith("darwin:"))
        self.assertEqual(self.api.Process.call_count, 2)

    def test_access_denied_is_uncertain_not_absent(self):
        self.api.Process.side_effect = self.api.AccessDenied()
        with self.assertRaisesRegex(OSError, "Cannot inspect"):
            macos.proc_info(4321)
        self.assertIsNone(macos.process_start_token(4321))

    def test_confirmed_missing_process_is_absent(self):
        self.api.Process.side_effect = self.api.NoSuchProcess()
        self.assertIsNone(macos.proc_info(4321))

    def test_zombie_exception_does_not_alias_missing_process(self):
        self.api.Process.side_effect = self.api.ZombieProcess()
        with self.assertRaisesRegex(OSError, "zombie"):
            macos.proc_info(4321)

    def test_inspectable_zombie_keeps_identity(self):
        self.api.Process.return_value = inspected(status="zombie")
        with patch.object(macos.os, "getpgid", return_value=4321, create=True), \
             patch.object(macos.os, "getsid", return_value=4321, create=True):
            self.assertEqual(macos.proc_info(4321), ("Z", 4321, 4321, float(1000).hex()))

    def test_pid_reuse_during_group_inspection_fails_closed(self):
        self.api.Process.side_effect = [inspected(1000.0), inspected(1001.0)]
        with patch.object(macos.os, "getpgid", return_value=4321, create=True), \
             patch.object(macos.os, "getsid", return_value=4321, create=True):
            with self.assertRaisesRegex(OSError, "identity changed"):
                macos.proc_info(4321)

    def test_unreadable_owned_group_member_prevents_empty_confirmation(self):
        self.api.Process.side_effect = self.api.AccessDenied()
        with patch.object(macos, "_group_exists", return_value=True), \
             patch.object(macos.os, "getpgid", return_value=4321, create=True):
            self.assertTrue(macos.group_has_live_members(4321))

    def test_failed_process_enumeration_does_not_confirm_empty_group(self):
        self.api.pids.side_effect = self.api.AccessDenied()
        with patch.object(macos, "_group_exists", return_value=True):
            self.assertTrue(macos.group_has_live_members(4321))

    def test_only_zombies_do_not_count_as_live_group_members(self):
        self.api.Process.return_value = inspected(status="zombie")
        with patch.object(macos, "_group_exists", return_value=True), \
             patch.object(macos.os, "getpgid", return_value=4321, create=True):
            self.assertFalse(macos.group_has_live_members(4321))

    def test_permission_error_for_zombie_only_group_does_not_require_reaping(self):
        self.api.Process.return_value = inspected(status="zombie")
        with patch.object(macos.os, "killpg", side_effect=PermissionError(errno.EPERM, "Operation not permitted"), create=True), \
             patch.object(macos.os, "getpgid", return_value=4321, create=True):
            macos.signal_group(4321, signal.SIGTERM)
        self.api.pids.assert_called_once_with()

    def test_permission_error_for_live_group_is_not_suppressed(self):
        with patch.object(macos.os, "killpg", side_effect=PermissionError(errno.EPERM, "Operation not permitted"), create=True), \
             patch.object(macos.os, "getpgid", return_value=4321, create=True):
            with self.assertRaises(PermissionError):
                macos.signal_group(4321, signal.SIGTERM)

    def test_permission_error_for_unreadable_group_is_not_suppressed(self):
        self.api.Process.side_effect = self.api.AccessDenied()
        with patch.object(macos.os, "killpg", side_effect=PermissionError(errno.EPERM, "Operation not permitted"), create=True), \
             patch.object(macos.os, "getpgid", return_value=4321, create=True):
            with self.assertRaises(PermissionError):
                macos.signal_group(4321, signal.SIGTERM)

    def test_failed_enumeration_cannot_suppress_permission_error(self):
        self.api.pids.side_effect = self.api.AccessDenied()
        with patch.object(macos.os, "killpg", side_effect=PermissionError(errno.EPERM, "Operation not permitted"), create=True):
            with self.assertRaises(PermissionError):
                macos.signal_group(4321, signal.SIGTERM)

    def test_other_signal_errors_are_not_suppressed(self):
        with patch.object(macos.os, "killpg", side_effect=OSError(errno.EINVAL, "Invalid argument"), create=True):
            with self.assertRaisesRegex(OSError, "Invalid argument"):
                macos.signal_group(4321, signal.SIGTERM)
        self.api.pids.assert_not_called()

    def test_observing_zombie_does_not_reap_it(self):
        self.api.Process.return_value = inspected(status="zombie")
        child = self.child()
        self.assertEqual(macos.exit_status_without_reaping(child), 0)
        child.poll.assert_not_called()
        child.wait.assert_not_called()

    def test_completion_of_reused_pid_is_not_owned_completion(self):
        self.api.Process.return_value = inspected(created=1001.0, status="zombie")
        with self.assertRaisesRegex(process.ProcessError, "identity|ownership|changed"):
            macos.exit_status_without_reaping(self.child())

    def test_identity_change_while_reading_status_is_rejected(self):
        self.api.Process.side_effect = [inspected(1000.0, "zombie"), inspected(1001.0, "zombie")]
        with self.assertRaisesRegex(process.ProcessError, "identity|ownership|changed"):
            macos.exit_status_without_reaping(self.child())

    def test_external_reaping_is_reported_before_group_signals(self):
        self.api.Process.side_effect = self.api.NoSuchProcess()
        with self.assertRaisesRegex(process.ProcessError, "reaped outside"):
            macos.exit_status_without_reaping(self.child())
        self.api.Process.reset_mock(side_effect=True)
        self.api.Process.return_value = inspected(status="zombie")
        with self.assertRaisesRegex(process.ProcessError, "identity|reaped outside"):
            macos.exit_status_without_reaping(self.child(returncode=0))

    def test_unreadable_completion_is_never_reported_as_exit_zero(self):
        self.api.Process.side_effect = self.api.AccessDenied()
        with self.assertRaises(process.ProcessError):
            macos.exit_status_without_reaping(self.child())


@unittest.skipUnless(sys.platform == "darwin", "Requires actual macOS process groups and psutil")
class NativeMacOSProcessTests(unittest.TestCase):
    def setUp(self):
        # A macOS CI without its declared optional dependency must fail, not
        # quietly skip all the experimental runtime's native evidence.
        macos.require_macos()
        temporary = tempfile.TemporaryDirectory(prefix="jarvis macos runtime ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def invoke(self, script, **kwargs):
        return process.run_process([sys.executable, "-c", script], cwd=self.root, env={},
                                   log_dir=self.root / kwargs.pop("logs", "logs"),
                                   timeout=kwargs.pop("timeout", 5), **kwargs)

    def test_missing_dependency_prevents_any_process_launch(self):
        with patch.dict(sys.modules, {"psutil": None}), patch.object(process.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(process.ProcessError, "experimental"):
                self.invoke("raise RuntimeError('must not run')")
            spawn.assert_not_called()

    def test_gate_preserves_argv_stdin_and_cwd_after_receipt(self):
        receipt = self.root / "receipt"
        executed = self.root / "executed"

        def persisted(pid, token):
            self.assertTrue(token.startswith("darwin:"))
            self.assertEqual(process.process_start_token(pid), token)
            time.sleep(0.05)
            self.assertFalse(executed.exists())
            receipt.touch()

        script = (
            "from pathlib import Path; import json,os,sys; "
            "assert Path('receipt').exists(); Path('executed').touch(); "
            "print(json.dumps({'input':sys.stdin.read(),'cwd':os.getcwd()}))"
        )
        result = self.invoke(script, stdin_text="input with spaces\n", on_spawn=persisted)
        self.assertEqual(result.returncode, 0)
        observed = json.loads(result.stdout_tail)
        self.assertEqual(observed["input"], "input with spaces\n")
        self.assertEqual(Path(observed["cwd"]).resolve(), self.root.resolve())

    def test_nonzero_exit_and_final_json_event_survive_completion_sentinel(self):
        events = []
        result = self.invoke("import sys; print('{\"usage\":{\"total_tokens\":11}}'); sys.exit(7)",
                             on_json_event=events.append, strict_json=True)
        self.assertEqual(result.returncode, 7)
        self.assertEqual(events, [{"usage": {"total_tokens": 11}}])

    def test_cleanup_of_zombie_only_group_keeps_leader_pinned_until_wait(self):
        child = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", "import sys; sys.stdin.buffer.read(1)"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            token = macos.process_start_token(child.pid)
            self.assertIsNotNone(token)
            child._jarvis_start_token = token
            child.stdin.close()
            deadline = time.monotonic() + 5
            while macos.exit_status_without_reaping(child) is None:
                if time.monotonic() >= deadline:
                    self.fail("Child did not reach zombie state")
                time.sleep(0.01)
            self.assertIsNone(child.returncode)
            self.assertEqual(macos.process_start_token(child.pid), token)
            # Darwin may reject killpg with EPERM when the only member is
            # this zombie. Cleanup must inspect it, not reap it to avoid EPERM.
            self.assertTrue(process._finish_managed_group(child.pid))
            self.assertIsNone(child.returncode)
            self.assertEqual(macos.process_start_token(child.pid), token)
            self.assertEqual(child.wait(timeout=5), 0)
        finally:
            if child.returncode is None:
                try:
                    child.kill()
                except ProcessLookupError:
                    pass
                child.wait(timeout=5)
            if child.stdin is not None:
                child.stdin.close()

    def test_spawn_callback_failure_does_not_release_target(self):
        marker = self.root / "unexpected"
        identities = []

        def reject(pid, token):
            identities.append((pid, token))
            raise RuntimeError("receipt failed")

        with self.assertRaisesRegex(RuntimeError, "receipt failed"):
            self.invoke(f"from pathlib import Path; Path({str(marker)!r}).touch()", on_spawn=reject)
        self.assertFalse(marker.exists())
        self.assertIsNone(process.process_start_token(identities[0][0]))

    def test_timeout_kills_descendant_that_ignores_term(self):
        marker = self.root / "survived"
        child = ("import signal,time; from pathlib import Path; signal.signal(signal.SIGTERM,signal.SIG_IGN); "
                 f"time.sleep(1); Path({str(marker)!r}).touch()")
        script = ("import subprocess,sys,time; "
                  f"subprocess.Popen([sys.executable,'-c',{child!r}],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); time.sleep(30)")
        result = self.invoke(script, timeout=0.3)
        self.assertTrue(result.timed_out)
        self.assertNotEqual(result.returncode, 0)
        time.sleep(0.7)
        self.assertFalse(marker.exists())

    def test_normal_parent_exit_also_stops_background_descendant(self):
        marker = self.root / "background"
        child = f"import time; from pathlib import Path; time.sleep(.7); Path({str(marker)!r}).touch()"
        result = self.invoke("import subprocess,sys; "
                             f"subprocess.Popen([sys.executable,'-c',{child!r}],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)")
        self.assertEqual(result.returncode, 0)
        time.sleep(0.8)
        self.assertFalse(marker.exists())

    def test_large_input_and_both_outputs_remain_bounded_and_live(self):
        result = self.invoke("import sys; sys.stdout.write('o'*200000); sys.stdout.flush(); "
                             "sys.stderr.write('e'*200000); sys.stderr.flush(); print(len(sys.stdin.read()))",
                             stdin_text="i" * 1000000)
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.stdout_tail.rstrip().endswith("1000000"))
        self.assertLessEqual(len(result.stdout_tail.encode()), 64 * 1024)
        self.assertLessEqual(len(result.stderr_tail.encode()), 64 * 1024)

    def test_deadline_and_cancel_during_receipt_keep_target_gated(self):
        marker = self.root / "unexpected"
        result = self.invoke(f"from pathlib import Path; Path({str(marker)!r}).touch()", timeout=0.05,
                             on_spawn=lambda _pid, _token: time.sleep(0.1))
        self.assertTrue(result.timed_out)
        self.assertFalse(marker.exists())
        cancelled = []
        result = self.invoke(f"from pathlib import Path; Path({str(marker)!r}).touch()", logs="cancel",
                             cancel=lambda: bool(cancelled), on_spawn=lambda _pid, _token: cancelled.append(True))
        self.assertTrue(result.cancelled)
        self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
