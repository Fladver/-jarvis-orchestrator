"""Native Windows regression suite; these tests must run on windows-latest.

Every command is a local Python fixture, with no model call or user credentials.
Linux skipping this module is not evidence of Windows support.
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from jarvis_orchestrator.process import ProcessError, process_start_token, run_process, stop_owned_process


@unittest.skipUnless(os.name == "nt", "Requires actual Windows Job Objects and native pipe handles")
class WindowsProcessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="jarvis windows runtime ")
        self.root = Path(self.temp.name)
        self.env = {key: value for key, value in os.environ.items()
                    if key.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "TEMP", "TMP"}}
        self.env["PYTHONIOENCODING"] = "utf-8"

    def tearDown(self):
        self.temp.cleanup()

    def invoke(self, script, **kwargs):
        return run_process([sys.executable, "-c", script], cwd=self.root, env=self.env,
                           log_dir=kwargs.pop("log_dir", self.root / "logs"),
                           timeout=kwargs.pop("timeout", 5), **kwargs)

    def wait_absent(self, pid):
        deadline = time.monotonic() + 3
        while process_start_token(pid) is not None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIsNone(process_start_token(pid))

    def test_events_and_nonzero_return_are_preserved(self):
        events = []
        result = self.invoke(
            "import json,sys; print(json.dumps({'type':'turn.completed','usage':{'total_tokens':19}}),flush=True); sys.exit(7)",
            on_json_event=events.append, strict_json=True,
        )
        self.assertEqual(result.returncode, 7)
        self.assertEqual(events, [{"type": "turn.completed", "usage": {"total_tokens": 19}}])
        self.assertIn("turn.completed", (self.root / "logs/stdout.log").read_text(encoding="utf-8"))

    def test_empty_job_does_not_finish_until_pinned_leader_is_signalled(self):
        from jarvis_orchestrator import windows_process as runtime
        with patch.object(runtime, "_active_processes", return_value=0), \
                patch.object(runtime, "_exit_code", side_effect=[None, 7]) as status, \
                patch.object(runtime.time, "sleep") as pause:
            self.assertTrue(runtime._finish_job(123, 456))
        self.assertEqual(status.call_count, 2)
        status.assert_called_with(456)
        pause.assert_called_once_with(0.01)

    def test_suspended_target_runs_only_after_durable_spawn_callback(self):
        receipt = self.root / "receipt.json"
        target = self.root / "target"
        identities = []

        def record(pid, token):
            time.sleep(0.08)
            self.assertFalse(target.exists())
            self.assertRegex(token, r"^winjob:[0-9]+:[a-f0-9]{32}$")
            self.assertEqual(process_start_token(pid), "win:" + token.split(":")[1])
            receipt.write_text(json.dumps([pid, token]), encoding="utf-8")
            identities.append((pid, token))

        result = self.invoke(
            f"from pathlib import Path; assert Path({str(receipt)!r}).exists(); Path({str(target)!r}).write_text('ran')",
            on_spawn=record,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(target.read_text(), "ran")
        self.wait_absent(identities[0][0])
        self.assertTrue(stop_owned_process(*identities[0]))

    def test_spawn_callback_failure_never_executes_target(self):
        target = self.root / "unexpected"
        identities = []

        def reject(pid, token):
            identities.append((pid, token))
            raise RuntimeError("durable write failed")

        with self.assertRaisesRegex(RuntimeError, "durable write failed"):
            self.invoke(f"from pathlib import Path; Path({str(target)!r}).touch()", on_spawn=reject)
        self.assertFalse(target.exists())
        self.wait_absent(identities[0][0])

    def test_deadline_during_spawn_callback_does_not_release_target(self):
        target = self.root / "unexpected"
        result = self.invoke(f"from pathlib import Path; Path({str(target)!r}).touch()", timeout=0.05,
                             on_spawn=lambda _pid, _token: time.sleep(0.1))
        self.assertTrue(result.timed_out)
        self.assertFalse(target.exists())

    def test_cancellation_during_spawn_callback_does_not_release_target(self):
        target = self.root / "unexpected"
        cancelled = threading.Event()
        result = self.invoke(f"from pathlib import Path; Path({str(target)!r}).touch()",
                             cancel=cancelled.is_set, on_spawn=lambda _pid, _token: cancelled.set())
        self.assertTrue(result.cancelled)
        self.assertFalse(result.timed_out)
        self.assertFalse(target.exists())

    def test_cancel_before_spawn_has_no_process_receipt(self):
        identities = []
        result = self.invoke("raise RuntimeError('must not run')", cancel=lambda: True,
                             on_spawn=lambda pid, token: identities.append((pid, token)))
        self.assertTrue(result.cancelled)
        self.assertEqual(identities, [])

    def test_timeout_kills_descendants_even_in_new_process_group(self):
        marker = self.root / "escaped"
        child = f"from pathlib import Path; import time; time.sleep(1); Path({str(marker)!r}).touch()"
        script = (
            "import subprocess,sys,time; "
            f"subprocess.Popen([sys.executable,'-c',{child!r}],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,"
            "creationflags=subprocess.CREATE_NEW_PROCESS_GROUP); time.sleep(30)"
        )
        result = self.invoke(script, timeout=0.4)
        self.assertTrue(result.timed_out)
        self.assertNotEqual(result.returncode, 0)
        time.sleep(0.8)
        self.assertFalse(marker.exists())

    def test_normal_parent_exit_also_kills_background_descendant(self):
        marker = self.root / "survived"
        child = f"from pathlib import Path; import time; time.sleep(0.7); Path({str(marker)!r}).touch()"
        script = (
            "import subprocess,sys; "
            f"subprocess.Popen([sys.executable,'-c',{child!r}],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); print('done')"
        )
        result = self.invoke(script)
        self.assertEqual(result.returncode, 0)
        time.sleep(0.8)
        self.assertFalse(marker.exists())

    def test_wrong_creation_receipt_and_bare_pid_identity_never_kill(self):
        outcomes = []

        def check(pid, token):
            parts = token.split(":")
            outcomes.append(stop_owned_process(pid, f"winjob:{int(parts[1]) + 1}:{parts[2]}"))
            outcomes.append(stop_owned_process(pid, process_start_token(pid)))
            outcomes.append(stop_owned_process(pid, f"winjob:{parts[1]}:{'0' * 32}"))

        result = self.invoke("print('still owned')", on_spawn=check)
        self.assertEqual(outcomes, [False, False, False])
        self.assertEqual(result.returncode, 0)
        self.assertIn("still owned", result.stdout_tail)

    def test_recovery_uses_named_job_receipt_for_live_target(self):
        identity = []
        stopped = []
        result = self.invoke(
            "import time; print('{\"ready\":true}',flush=True); time.sleep(30)",
            on_spawn=lambda pid, token: identity.append((pid, token)),
            on_json_event=lambda _event: stopped.append(stop_owned_process(*identity[0])), strict_json=True,
        )
        self.assertEqual(stopped, [True])
        self.assertNotEqual(result.returncode, 0)
        self.wait_absent(identity[0][0])

    def test_strict_json_failure_cleans_up_then_propagates(self):
        identities = []
        with self.assertRaisesRegex(ProcessError, "invalid JSONL"):
            self.invoke("import time; print('broken event',flush=True); time.sleep(30)", strict_json=True,
                        on_spawn=lambda pid, token: identities.append((pid, token)))
        self.wait_absent(identities[0][0])

    def test_strict_json_rejects_scalar(self):
        with self.assertRaisesRegex(ProcessError, "must be an object"):
            self.invoke("print('[]')", strict_json=True)

    def test_event_callback_failure_stops_target(self):
        identity = []

        def fail(_event):
            raise RuntimeError("usage persistence failed")

        with self.assertRaisesRegex(RuntimeError, "usage persistence failed"):
            self.invoke("import time; print('{\"ok\":true}',flush=True); time.sleep(30)",
                        on_json_event=fail, on_spawn=lambda pid, token: identity.append((pid, token)))
        self.wait_absent(identity[0][0])

    def test_final_event_can_request_cancellation(self):
        events = []
        result = self.invoke("import sys; sys.stdout.write('{\"done\":true}')", on_json_event=events.append,
                             cancel=lambda: bool(events), strict_json=True)
        self.assertEqual(events, [{"done": True}])
        self.assertTrue(result.cancelled)

    def test_combined_output_and_tail_limits_are_bounded(self):
        result = self.invoke("import sys; sys.stdout.write('a'*100000); sys.stdout.flush(); sys.stderr.write('b'*100000)",
                             max_output_bytes=120000)
        self.assertTrue(result.output_limit)
        self.assertEqual(sum((self.root / "logs" / name).stat().st_size for name in ("stdout.log", "stderr.log")), 120000)
        self.assertLessEqual(len(result.stdout_tail.encode()), 64 * 1024)
        self.assertLessEqual(len(result.stderr_tail.encode()), 64 * 1024)

    def test_truncated_valid_json_prefix_is_not_fabricated_as_event(self):
        events = []
        result = self.invoke("import sys; sys.stdout.write('{\"ok\":true}trailing-invalid-data')",
                             on_json_event=events.append, max_output_bytes=len('{"ok":true}'))
        self.assertTrue(result.output_limit)
        self.assertEqual(events, [])

    def test_large_stdin_does_not_deadlock_both_output_pipes(self):
        result = self.invoke(
            "import sys; sys.stdout.write('o'*200000); sys.stdout.flush(); "
            "sys.stderr.write('e'*200000); sys.stderr.flush(); data=sys.stdin.read(); print(len(data))",
            stdin_text="input" * 200000,
        )
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.stdout_tail.rstrip().endswith("1000000"))
        self.assertFalse(result.timed_out)

    def test_unread_large_stdin_is_still_cancelled(self):
        began = time.monotonic()
        result = self.invoke("import time; time.sleep(30)", stdin_text="x" * 2000000,
                             cancel=lambda: time.monotonic() - began > 0.2)
        self.assertTrue(result.cancelled)
        self.assertLess(result.duration, 4)

    def test_input_thread_start_failure_still_cleans_owned_job(self):
        identities = []
        with patch("jarvis_orchestrator.windows_process.threading.Thread.start", side_effect=RuntimeError("thread unavailable")):
            with self.assertRaisesRegex(RuntimeError, "thread unavailable"):
                self.invoke("import time; time.sleep(30)", stdin_text="pending input",
                            on_spawn=lambda pid, token: identities.append((pid, token)))
        self.wait_absent(identities[0][0])
        self.assertTrue(stop_owned_process(*identities[0]))

    def test_existing_log_is_never_overwritten(self):
        logs = self.root / "logs"
        logs.mkdir()
        (logs / "stdout.log").write_text("earlier evidence", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            self.invoke("print('replacement')")
        self.assertEqual((logs / "stdout.log").read_text(encoding="utf-8"), "earlier evidence")

    def test_argument_spaces_quotes_and_metacharacters_are_literal(self):
        argument = 'a b "quoted" & echo should-not-run | %PATH% \\ end'
        result = run_process([sys.executable, "-c", "import json,sys; print(json.dumps({'arg':sys.argv[1]}))", argument],
                             cwd=self.root, env=self.env, log_dir=self.root / "logs", timeout=5)
        self.assertEqual(json.loads(result.stdout_tail), {"arg": argument})

    def test_batch_files_require_explicit_interpreter(self):
        batch = self.root / "unsafe.bat"
        batch.write_text("@echo must-not-run", encoding="utf-8")
        with self.assertRaisesRegex(ProcessError, "trusted explicit interpreter"):
            run_process([str(batch)], cwd=self.root, env=self.env, log_dir=self.root / "logs", timeout=5)

    def test_known_codex_npm_shim_preserves_literal_arguments_without_shell(self):
        from jarvis_orchestrator import windows_process

        shim = self.root / "tools with spaces" / "codex.cmd"
        entry = shim.parent / "node_modules/@openai/codex/bin/codex.js"
        entry.parent.mkdir(parents=True)
        shim.write_text("@echo this batch text must not be interpreted", encoding="utf-8")
        # A Python fixture stands in for node.exe, running the known entrypoint
        # path. This verifies argv delivery without invoking Node or Codex.
        entry.write_text("import json,sys; print(json.dumps({'arguments':sys.argv[1:]}))", encoding="utf-8")
        real_which = windows_process.shutil.which

        def executable(name, **kwargs):
            return sys.executable if name == "node.exe" else real_which(name, **kwargs)

        argument = 'spaces & "quotes" | %PATH%'
        with patch.object(windows_process.shutil, "which", side_effect=executable):
            result = run_process([str(shim), argument], cwd=self.root, env=self.env,
                                 log_dir=self.root / "logs", timeout=5)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout_tail), {"arguments": [argument]})

    def test_concurrent_jobs_do_not_inherit_each_others_output_handles(self):
        ready = threading.Event()
        cancel = threading.Event()
        with ThreadPoolExecutor(max_workers=2) as pool:
            slow = pool.submit(self.invoke, "import time; time.sleep(30)",
                               log_dir=self.root / "slow", cancel=cancel.is_set,
                               on_spawn=lambda _pid, _token: ready.set())
            try:
                self.assertTrue(ready.wait(3))
                fast = pool.submit(self.invoke, "print('fast')", log_dir=self.root / "fast")
                result = fast.result(timeout=3)
                self.assertEqual(result.returncode, 0)
                self.assertFalse(slow.done())
            finally:
                cancel.set()
            self.assertTrue(slow.result(timeout=5).cancelled)

    def _crash_coordinator(self, target_script, crash_before_release):
        receipt = self.root / "crash-receipt.json"
        script = "\n".join([
            "from jarvis_orchestrator.process import run_process",
            "from pathlib import Path",
            "import os,sys,json",
            "def spawned(pid, token):",
            f"    Path({str(receipt)!r}).write_text(json.dumps([pid,token]),encoding='utf-8')",
            "    os._exit(71)" if crash_before_release else "    pass",
            "def event(_):",
            "    os._exit(72)",
            f"run_process([sys.executable,'-c',{target_script!r}],cwd={str(self.root)!r},env={self.env!r},",
            f"    log_dir={str(self.root / 'crash-logs')!r},timeout=20,on_spawn=spawned,on_json_event=event)",
        ])
        coordinator = subprocess.Popen([sys.executable, "-c", script],
                                       cwd=Path(__file__).resolve().parents[1],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            output, error = coordinator.communicate(timeout=10)
            self.assertEqual(coordinator.returncode, 71 if crash_before_release else 72,
                             (output + error).decode(errors="replace"))
        finally:
            if coordinator.poll() is None:
                coordinator.kill()
            coordinator.communicate(timeout=5)
        identity = json.loads(receipt.read_text(encoding="utf-8"))
        self.wait_absent(identity[0])
        self.assertTrue(stop_owned_process(*identity))

    def test_coordinator_crash_before_receipt_release_never_runs_target(self):
        target = self.root / "unexpected"
        self._crash_coordinator(f"from pathlib import Path; Path({str(target)!r}).touch()", True)
        self.assertFalse(target.exists())

    def test_coordinator_crash_kills_running_job_and_descendants(self):
        marker = self.root / "survived-owner"
        child = f"from pathlib import Path; import time; time.sleep(0.8); Path({str(marker)!r}).touch()"
        target = (
            "import subprocess,sys,time; "
            f"subprocess.Popen([sys.executable,'-c',{child!r}],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
            "print('{\"ready\":true}',flush=True); time.sleep(30)"
        )
        self._crash_coordinator(target, False)
        time.sleep(0.9)
        self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
