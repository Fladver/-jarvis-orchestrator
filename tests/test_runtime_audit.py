"""Regressions for process completion, event framing and ownership."""
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import time
import unittest
from unittest import mock

from jarvis_orchestrator import process


class RuntimeAuditTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="jarvis-runtime-audit-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def invoke(self, script, **kwargs):
        return process.run_process(
            [sys.executable, "-c", script], cwd=self.root, env={},
            log_dir=self.root / kwargs.pop("logs", "logs"),
            timeout=kwargs.pop("timeout", 3), **kwargs,
        )

    def test_deadline_is_observed_when_worker_exits_during_event_callback(self):
        events = []

        def receive(event):
            events.append(event)
            # The target exits while its final evidence is being persisted.
            # This used to skip the deadline check entirely on completion.
            (self.root / "finish").touch()
            time.sleep(0.25)

        script = ("from pathlib import Path\nimport time\nprint('{}', flush=True)\n"
                  "while not Path('finish').exists(): time.sleep(.001)\n")
        result = self.invoke(script, timeout=0.15, on_json_event=receive)
        self.assertEqual(events, [{}])
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.timed_out)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Uses Linux waitid(WNOWAIT) to observe unreaped exit")
    def test_cancel_is_observed_after_final_event_and_worker_exit(self):
        spawned = []
        requested = []

        def receive(_):
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                if os.waitid(os.P_PID, spawned[0], os.WEXITED | os.WNOHANG | os.WNOWAIT):
                    requested.append(True)
                    return
                time.sleep(0.001)
            self.fail("Fixture did not exit after its final event")

        result = self.invoke("print('{}', flush=True)",
                             on_spawn=lambda pid, _: spawned.append(pid),
                             on_json_event=receive, cancel=lambda: bool(requested))
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.cancelled)

    def test_non_event_json_limits_do_not_drop_later_usage(self):
        usage = {"type": "turn.completed", "usage": {"total_tokens": 17}}
        for label, expression in (
            ("integer", "'9' * 5000"),
            ("depth", "'[' * 20000 + '0' + ']' * 20000"),
        ):
            with self.subTest(label=label):
                events = []
                script = "print(" + expression + "); print(" + repr(json.dumps(usage)) + ")"
                result = self.invoke(script, logs=label, on_json_event=events.append)
                self.assertEqual(result.returncode, 0)
                self.assertEqual(events, [usage])

    def test_clipped_unterminated_json_is_not_fabricated_as_an_event(self):
        usage = {"type": "turn.completed", "usage": {"total_tokens": 17}}
        line = json.dumps(usage)
        for count in (0, 1):
            with self.subTest(complete_lines=count):
                events = []
                prefix = (line + "\n") * count
                script = "import sys; sys.stdout.write(" + repr(prefix + line + "invalid suffix") + ")"
                result = self.invoke(script, logs=f"clipped-{count}",
                                     max_output_bytes=len(prefix + line), on_json_event=events.append)
                self.assertTrue(result.output_limit)
                self.assertEqual(events, [usage] * count)
                self.assertEqual((self.root / f"clipped-{count}/stdout.log").stat().st_size,
                                 len(prefix + line))

    @unittest.skipUnless(sys.platform.startswith("linux"), "Asserts Linux process-group signal identity")
    def test_group_leader_identity_remains_pinned_until_last_cleanup_signal(self):
        spawned = []
        observed = []
        real_signal = process._signal_group

        def record_signal(pid, sig):
            observed.append((pid, process.process_start_token(pid)))
            real_signal(pid, sig)

        with mock.patch.object(process, "_signal_group", side_effect=record_signal):
            result = self.invoke("print('done')", on_spawn=lambda pid, token: spawned.append((pid, token)))
        self.assertEqual(result.returncode, 0)
        self.assertTrue(observed)
        self.assertTrue(all(identity == spawned[0] for identity in observed), observed)
        self.assertIsNone(process.process_start_token(spawned[0][0]))

    def test_unencodable_stdin_is_rejected_before_any_process_is_spawned(self):
        spawned = []
        with self.assertRaises(UnicodeEncodeError):
            self.invoke("print('must not start')", stdin_text="\ud800",
                        on_spawn=lambda pid, token: spawned.append((pid, token)))
        self.assertEqual(spawned, [])

    @unittest.skipUnless(sys.platform.startswith("linux"), "Exercises Linux SIGCHLD automatic reaping")
    def test_automatic_child_reaping_cannot_trigger_unowned_cleanup_signals(self):
        previous = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
        try:
            with mock.patch.object(process, "_signal_group") as send:
                with self.assertRaisesRegex(process.ProcessError, "reaped outside"):
                    self.invoke("pass")
                send.assert_not_called()
        finally:
            signal.signal(signal.SIGCHLD, previous)

    def test_strict_protocol_rejects_invalid_and_nonobject_events_after_cleanup(self):
        for label, expression in (
            ("integer", "'9' * 5000"),
            ("depth", "'[' * 20000 + '0' + ']' * 20000"),
            ("text", "'not JSON'"),
            ("nonobject", "'[]'"),
        ):
            with self.subTest(label=label):
                spawned = []
                with self.assertRaisesRegex(process.ProcessError, "JSONL event"):
                    self.invoke("print(" + expression + ", flush=True)", logs=label,
                                strict_json=True, on_spawn=lambda pid, token: spawned.append(pid))
                self.assertIsNone(process.process_start_token(spawned[0]))


if __name__ == "__main__":
    unittest.main()
