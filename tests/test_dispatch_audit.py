"""Cross-module regressions for interrupted dispatch and strict Codex events."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from jarvis_orchestrator.engine import Engine
from jarvis_orchestrator.process import process_start_token
from jarvis_orchestrator.storage import Store


class DispatchAuditTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="jarvis-dispatch-audit-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "source.txt").write_text("original\n", encoding="utf-8")
        for arguments in (("init", "--quiet"), ("add", "."), ("commit", "--quiet", "-m", "base")):
            subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Audit",
                            "-c", "user.email=audit@example.invalid", "-c", "core.hooksPath=/dev/null",
                            "-c", "commit.gpgsign=false", *arguments], check=True, capture_output=True)
        self.store = Store(self.root / "state")
        self.engine = Engine(self.store)
        self.marker = self.root / "target-executed"

    def execute(self, body):
        script = self.root / "fake_codex.py"
        script.write_text(
            "import json, sys, time\nfrom pathlib import Path\nsys.stdin.read()\n"
            "output=Path(sys.argv[sys.argv.index('--output-last-message')+1])\n"
            "output.write_text('claimed success', encoding='utf-8')\n" + body + "\n",
            encoding="utf-8")
        definition = {
            "name": "dispatch-audit", "backend": {"kind": "codex", "argv": [sys.executable, str(script)]},
            "limits": {"max_total_tokens": 100, "estimated_tokens_per_attempt": 60,
                       "run_timeout_seconds": 30, "worker_timeout_seconds": 10},
            "tasks": [{"id": "work", "prompt": "Review source.", "max_attempts": 1}],
            "checks": [{"argv": [sys.executable, "-c", "pass"], "timeout_seconds": 5}],
        }
        return self.engine.run(self.engine.create(definition, self.repo))

    def wait_for_target(self):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.marker.exists():
                return
            time.sleep(0.005)
        self.fail("Queued worker did not execute the expected target marker")

    def assert_cancelled_and_accounted(self, result):
        self.assertEqual(result["status"], "cancelled", result["error"])
        self.assertEqual(result["usage"]["observed_tokens"], 0)
        self.assertEqual(result["usage"]["estimated_unreported_tokens"], 60)
        self.assertEqual(result["usage"]["accounted_tokens"], 60)
        self.assertEqual(result["usage"]["reserved_tokens"], 0)
        self.assertEqual(result["attempt_count"], 1)
        self.assertIsNone(result["attempts"][0]["pid"])
        self.assertEqual(self.store.attempts(result["id"], active_only=True), [])
        for event in result["recent_events"]:
            if event["kind"] == "process.started":
                self.assertIsNone(process_start_token(event["payload"]["pid"]))

    def test_interrupt_after_queue_insertion_cannot_refund_then_launch_worker(self):
        resume_worker = threading.Event()
        submit = ThreadPoolExecutor.submit
        release = Store.release_unstarted_reservation
        event = Store.event
        cancel = Store.request_cancel

        def queued_then_interrupted(pool, function, *args, **kwargs):
            future = submit(pool, function, *args, **kwargs)
            if getattr(function, "__name__", "") == "_execute_attempt":
                raise KeyboardInterrupt("Interrupted after queue insertion")
            return future

        def release_then_allow_target(store, *args, **kwargs):
            result = release(store, *args, **kwargs)
            # On the old path this exposes execution after its reservation
            # was refunded. The fixed coordinator never calls this hook after
            # entering submit; normal cancellation releases the waiting worker.
            resume_worker.set()
            self.wait_for_target()
            return result

        def wait_before_dispatch_intent(store, run_id, kind, *args, **kwargs):
            if kind == "worker.started":
                if not resume_worker.wait(5):
                    raise AssertionError("Coordinator did not resolve interrupted dispatch")
            return event(store, run_id, kind, *args, **kwargs)

        def cancel_then_resume(store, *args, **kwargs):
            result = cancel(store, *args, **kwargs)
            resume_worker.set()
            return result

        with patch.object(ThreadPoolExecutor, "submit", queued_then_interrupted), \
                patch.object(Store, "release_unstarted_reservation", release_then_allow_target), \
                patch.object(Store, "event", wait_before_dispatch_intent), \
                patch.object(Store, "request_cancel", cancel_then_resume):
            result = self.execute("Path(" + repr(str(self.marker)) + ").touch()\ntime.sleep(10)")
        self.assert_cancelled_and_accounted(result)

    def test_interrupt_after_submitted_target_started_keeps_usage_and_cleans_process(self):
        submit = ThreadPoolExecutor.submit

        def launched_then_interrupted(pool, function, *args, **kwargs):
            future = submit(pool, function, *args, **kwargs)
            if getattr(function, "__name__", "") == "_execute_attempt":
                self.wait_for_target()
                raise KeyboardInterrupt("Interrupted after submitted worker started")
            return future

        with patch.object(ThreadPoolExecutor, "submit", launched_then_interrupted):
            result = self.execute("Path(" + repr(str(self.marker)) + ").touch()\ntime.sleep(10)")
        self.assertTrue(self.marker.exists())
        self.assert_cancelled_and_accounted(result)

    def test_malformed_terminal_codex_event_cannot_hide_failure_after_completed_turn(self):
        result = self.execute(
            "print(json.dumps({'type':'turn.completed','usage':{'total_tokens':12}}))\n"
            "print('{\"type\":\"turn.failed\",\"error\":{\"message\":\"failed\",\"details\":' + '9'*5000 + '}}')")
        self.assertEqual(result["status"], "failed", result["error"])
        self.assertIn("JSONL event", result["tasks"][0]["error"])
        self.assertIsNone(result["final_head"])
        self.assertEqual(result["usage"]["observed_tokens"], 12)
        self.assertEqual(result["usage"]["estimated_unreported_tokens"], 48)
        self.assertEqual(result["checks"], [])


if __name__ == "__main__":
    unittest.main()
