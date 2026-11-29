"""Regression scenarios discovered during the public-release interface audit."""
from __future__ import annotations

import io
from contextlib import redirect_stdout
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import tracemalloc
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from jarvis_orchestrator import cli, mcp
from jarvis_orchestrator.engine import Engine
from jarvis_orchestrator.models import normalize_definition
from jarvis_orchestrator.process import process_start_token, stop_owned_process
from jarvis_orchestrator.storage import Store
from test_cli_mcp import (InterfaceCase, PROJECT_ROOT, SUCCESS_RUN_TIMEOUT_SECONDS,
                         initialize, rpc, tool_value, workflow)


# Startup includes managed Git preparation, which exceeded the old 10s wait on
# native Windows. Post-cancel shutdown still has its original, separate bound.
WORKER_READY_TIMEOUT_SECONDS = 45 if os.name == "nt" else 10
LONG_RUN_TIMEOUT_SECONDS = max(25, SUCCESS_RUN_TIMEOUT_SECONDS)
RESUME_WAIT_TIMEOUT_SECONDS = LONG_RUN_TIMEOUT_SECONDS + 5 if os.name == "nt" else 10


class InterfaceAuditTests(InterfaceCase):
    def long_workflow(self):
        marker = self.root / "worker-started.json"
        raw = workflow()
        raw["limits"].update(worker_timeout_seconds=20, run_timeout_seconds=LONG_RUN_TIMEOUT_SECONDS)
        ready, release = self.root / "descendant-ready", self.root / "release-worker"
        descendant = ("import signal,time; from pathlib import Path; "
                      "signal.signal(signal.SIGTERM,signal.SIG_IGN); "
                      f"Path({str(ready)!r}).touch(); time.sleep(30)")
        script = "\n".join((
            "import json,os,subprocess,sys,time; from pathlib import Path",
            f"child=subprocess.Popen([sys.executable,'-c',{descendant!r}])",
            f"while not Path({str(ready)!r}).exists(): time.sleep(0.01)",
            f"Path({str(marker)!r}).write_text(json.dumps([os.getpid(),child.pid]))",
            f"while not Path({str(release)!r}).exists(): time.sleep(0.02)",
        ))
        raw["tasks"][0]["command"] = [sys.executable, "-c", script]
        raw["checks"] = [{"argv": [sys.executable, "-c", "pass"]}]
        store = Store(self.state)
        run_id = Engine(store).create(normalize_definition(raw), self.project())
        self.addCleanup(self.cleanup_run_workers, store, run_id)
        return store, run_id, marker

    def cleanup_run_workers(self, store, run_id):
        for attempt in store.attempts(run_id):
            if attempt["pid"]:
                stop_owned_process(attempt["pid"], attempt["process_start"])

    def wait_worker(self, marker, process, *, store, run_id):
        deadline = time.monotonic() + WORKER_READY_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if marker.exists():
                try:
                    pids = json.loads(marker.read_text())
                except (ValueError, OSError):
                    continue
                token = process_start_token(pids[0])
                self.addCleanup(stop_owned_process, pids[0], token)
                return pids
            if process.poll() is not None:
                break
            time.sleep(0.02)
        launcher = store.run_dir(run_id) / "launcher.log"
        self.fail(f"Worker was not ready within its {WORKER_READY_TIMEOUT_SECONDS}s startup budget; "
                  f"coordinator_returncode={process.returncode!r}; run={store.status(run_id)!r}; "
                  f"launcher={launcher.read_text(encoding='utf-8') if launcher.exists() else '<not created>'}")

    def cleanup_coordinator(self, process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()

    @unittest.skipUnless(sys.platform.startswith("linux"), "Uses catchable SIGTERM and Linux /proc descendant states")
    def test_sigterm_cancels_durable_run_and_stops_worker_descendants(self):
        store, run_id, marker = self.long_workflow()
        coordinator = subprocess.Popen(
            [sys.executable, "-m", "jarvis_orchestrator", "--state-dir", str(self.state), "run", run_id],
            cwd=PROJECT_ROOT, env=self.environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(self.cleanup_coordinator, coordinator)
        worker_pid, descendant_pid = self.wait_worker(marker, coordinator, store=store, run_id=run_id)
        coordinator.send_signal(signal.SIGTERM)
        output, errors = coordinator.communicate(timeout=10)
        self.assertEqual(coordinator.returncode, 130, output + errors)
        value = json.loads(output)
        self.assertEqual(value["status"], "cancelled")
        self.assertTrue(value["cancel_requested"])
        self.assertEqual(errors, "")
        self.assertEqual(store.status(run_id)["status"], "cancelled")
        for pid in (worker_pid, descendant_pid):
            status = Path(f"/proc/{pid}/stat")
            if status.exists():
                self.assertIn(status.read_text().rsplit(")", 1)[1].split()[0], {"Z", "X"})

    def test_repeated_mcp_launches_share_one_coordinator_across_sessions(self):
        store, run_id, marker = self.long_workflow()
        first, second = mcp.MCPServer(self.state), mcp.MCPServer(self.state)
        initialize(first)
        initialize(second)
        with patch.dict(os.environ, self.environment, clear=True):
            initial = first.handle(rpc("tools/call", {"name": "start", "arguments": {"run_id": run_id}}))
            child = first._children[-1]
            self.addCleanup(self.cleanup_coordinator, child)
            duplicate = first.handle(rpc("tools/call", {"name": "start", "arguments": {"run_id": run_id}}))
            other_session = second.handle(rpc("tools/call", {"name": "resume", "arguments": {"run_id": run_id}}))
        # Also clean up the extra coordinators created by the unfixed code.
        for process in first._children[1:] + second._children:
            self.addCleanup(self.cleanup_coordinator, process)
        self.wait_worker(marker, child, store=store, run_id=run_id)
        self.assertEqual(tool_value(initial)["status"], "launched")
        self.assertEqual(tool_value(duplicate)["status"], "already_running")
        self.assertEqual(tool_value(other_session)["status"], "already_running")
        self.assertEqual(len(first._children), 1)
        self.assertEqual(len(second._children), 0)
        store.request_cancel(run_id)
        self.assertEqual(child.wait(timeout=10), 130)
        first.handle(rpc("ping"))
        self.assertEqual(first._children, [])
        self.assertEqual(store.status(run_id)["attempt_count"], 1)
        # The inherited launch lock is released on coordinator exit, and an
        # explicit resume still clears cancellation using the saved budget.
        (self.root / "release-worker").touch()
        with patch.dict(os.environ, self.environment, clear=True):
            resumed = second.handle(rpc("tools/call", {"name": "resume", "arguments": {"run_id": run_id}}))
        self.assertEqual(tool_value(resumed)["status"], "launched")
        resumed_child = second._children[-1]
        self.addCleanup(self.cleanup_coordinator, resumed_child)
        launcher = store.run_dir(run_id) / "launcher.log"
        try:
            code = resumed_child.wait(timeout=RESUME_WAIT_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            self.fail(f"Resumed coordinator exceeded its {RESUME_WAIT_TIMEOUT_SECONDS}s outer budget; "
                      f"run={store.status(run_id)!r}; launcher={launcher.read_text(encoding='utf-8')!r}")
        self.assertEqual(code, 0, f"Run budget: {LONG_RUN_TIMEOUT_SECONDS}s; "
                         + launcher.read_text(encoding="utf-8"))
        self.assertEqual(store.status(run_id)["status"], "accepted")
        self.assertEqual(store.status(run_id)["attempt_count"], 2)

    def test_live_cli_lock_and_accepted_run_do_not_spawn_background_processes(self):
        store = Store(self.state)
        run_id = Engine(store).create(normalize_definition(workflow()), self.project())
        server = mcp.MCPServer(self.state)
        initialize(server)
        with store.run_lock(run_id), patch.object(mcp.subprocess, "Popen") as spawn:
            spawn.return_value.pid = 123
            response = server.handle(rpc("tools/call", {"name": "start", "arguments": {"run_id": run_id}}))
            self.assertEqual(tool_value(response)["status"], "already_running")
            spawn.assert_not_called()
        self.assertEqual(Engine(store).run(run_id)["status"], "accepted")
        with patch.object(mcp.subprocess, "Popen") as spawn:
            for name in ("start", "resume"):
                response = server.handle(rpc("tools/call", {"name": name, "arguments": {"run_id": run_id}}))
                self.assertEqual(tool_value(response)["status"], "accepted")
            spawn.assert_not_called()

    def test_corrupt_database_returns_json_error_without_traceback(self):
        self.state.mkdir()
        (self.state / "state.sqlite3").write_bytes(b"not a SQLite database\n")
        response = self.command("list")
        self.assertEqual(response.returncode, 1)
        self.assertEqual(json.loads(response.stdout)["error"]["type"], "DatabaseError")
        self.assertEqual(response.stderr, "")

    def test_interrupt_outside_engine_cleanup_preserves_cancellation_for_recovery(self):
        store = Store(self.state)
        run_id = Engine(store).create(normalize_definition(workflow()), self.project())
        acquire_owner = Store.acquire_owner

        def interrupt_after_owner(instance, *args, **kwargs):
            acquire_owner(instance, *args, **kwargs)
            raise KeyboardInterrupt

        output = io.StringIO()
        previous = signal.getsignal(signal.SIGTERM)
        with patch.object(Store, "acquire_owner", interrupt_after_owner), redirect_stdout(output):
            code = cli.main(["--state-dir", str(self.state), "run", run_id])
        self.assertEqual(code, 130)
        value = json.loads(output.getvalue())
        self.assertTrue(value["cancellation_requested"])
        self.assertTrue(value["recovery_required"])
        self.assertEqual(value["run"]["status"], "running")
        self.assertTrue(store.get_run(run_id)["cancel_requested"])
        self.assertEqual(signal.getsignal(signal.SIGTERM), previous)
        self.assertEqual(Engine(store).run(run_id)["status"], "cancelled")

    def test_closed_stdout_does_not_print_secondary_tracebacks(self):
        # Close the reader before startup so even a small final JSON response
        # hits EPIPE; buffered print otherwise fails at interpreter shutdown.
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb", buffering=0) as output:
            process = subprocess.Popen(
                [sys.executable, "-m", "jarvis_orchestrator", "list"],
                env=self.environment, cwd=PROJECT_ROOT, stdout=output, stderr=subprocess.PIPE,
            )
        _, errors = process.communicate(timeout=10)
        self.assertNotEqual(process.returncode, 0)
        self.assertEqual(errors, b"")

    def test_doctor_probe_enforces_output_cap_and_tolerates_invalid_utf8(self):
        ok, detail = cli._probe([sys.executable, "-c", "import os; os.write(2,b'x'*120000)"])
        self.assertFalse(ok)
        self.assertIn("output", detail.lower())
        ok, detail = cli._probe([sys.executable, "-c", "import os; os.write(1,b'v1\\xff\\n')"])
        self.assertTrue(ok, detail)
        self.assertIn("v1", detail)

    def test_large_mcp_history_is_rejected_before_full_json_allocation(self):
        server = mcp.MCPServer(self.state)
        initialize(server)
        # Stored histories can exceed a frame even though each individual
        # report is small. Build the fixture before measuring serialization.
        history = {"checks": [{"stdout_tail": "x" * 8192}] * 2048}
        server._store = SimpleNamespace(status=lambda _run_id, **_kwargs: history)
        tracemalloc.start()
        try:
            response = server.handle(rpc("tools/call", {"name": "status", "arguments": {"run_id": "a" * 32}}))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(response["error"]["code"], -32603)
        self.assertLess(peak, 8 * mcp.MAX_FRAME_BYTES)
        self.assertEqual(server.handle(rpc("ping", request_id=2))["result"], {})
        self.assertFalse(self.state.exists())

    def test_real_large_sqlite_history_is_bounded_and_can_still_be_cancelled(self):
        store = Store(self.state)
        raw = normalize_definition(workflow())
        run_id = Engine(store).create(raw, self.project())
        owner = "history-fixture"
        store.acquire_owner(run_id, owner, os.getpid(), process_start_token(os.getpid()))
        head = store.get_run(run_id)["repository"]["head"]
        result = {"returncode": 0, "stdout_tail": "x" * 65_536, "passed": True}
        for _ in range(160):
            store.record_check(run_id, owner, "final", head, raw["checks"][0]["argv"], result)
        server = mcp.MCPServer(self.state)
        initialize(server)
        tracemalloc.start()
        try:
            response = server.handle(rpc("tools/call", {"name": "status", "arguments": {"run_id": run_id}}))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertTrue(response["result"]["isError"])
        self.assertEqual(tool_value(response)["error"]["type"], "StatusTooLarge")
        self.assertLess(peak, 8 * mcp.MAX_FRAME_BYTES)
        with patch.dict(os.environ, self.environment, clear=True):
            cancelled = server.handle(rpc("tools/call", {"name": "cancel", "arguments": {"run_id": run_id}}))
        self.assertFalse(cancelled["result"]["isError"])
        self.assertEqual(tool_value(cancelled), {"id": run_id, "status": "running", "cancel_requested": True})
        self.assertTrue(store.get_run(run_id)["cancel_requested"])
        frame = io.BytesIO()
        mcp._write_frame(frame, cancelled)
        self.assertLess(len(frame.getvalue()), 1024)
        # Full CLI/library inspection is retained explicitly, without trimming
        # or deleting the evidence to make the MCP response fit.
        self.assertEqual(len(store.status(run_id)["checks"]), 160)

    def test_launch_failure_releases_lock_and_idle_server_reaps_completed_child(self):
        raw = workflow()
        raw["tasks"][0]["command"][-1] += "; print('worker-report-' * 4000)"
        store = Store(self.state)
        run_id = Engine(store).create(normalize_definition(raw), self.project())
        server = mcp.MCPServer(self.state)
        initialize(server)
        with patch.object(mcp.subprocess, "Popen", side_effect=OSError("fixture launch failure")):
            failure = server.handle(rpc("tools/call", {"name": "start", "arguments": {"run_id": run_id}}))
        self.assertTrue(failure["result"]["isError"])
        self.assertEqual(server._children, [])
        with patch.dict(os.environ, self.environment, clear=True):
            launch = server.handle(rpc("tools/call", {"name": "start", "arguments": {"run_id": run_id}}))
        self.assertEqual(tool_value(launch)["status"], "launched")
        child = server._children[-1]
        self.addCleanup(self.cleanup_coordinator, child)
        poll_timeout = raw["limits"]["run_timeout_seconds"] + 5
        deadline = time.monotonic() + poll_timeout
        # Deliberately do not poll/wait the Popen or send another MCP request:
        # reaping must still occur while the session is idle on stdin.
        while child.returncode is None and time.monotonic() < deadline:
            time.sleep(0.02)
        diagnostic = {"poll_timeout_seconds": poll_timeout, "run": store.status(run_id), "launcher_log":
                      (store.run_dir(run_id) / "launcher.log").read_text(encoding="utf-8")}
        self.assertEqual(child.returncode, 0, diagnostic)
        if os.name == "nt":
            # Windows Popen tracks a process handle, not a waitpid child. The
            # background reaper must set returncode without this test polling
            # it; the pinned native handle must independently be signalled.
            import _winapi
            self.assertEqual(_winapi.WaitForSingleObject(child._handle, 0), _winapi.WAIT_OBJECT_0)
        else:
            with self.assertRaises(ChildProcessError):
                os.waitpid(child.pid, os.WNOHANG)
        self.assertEqual(store.status(run_id)["status"], "accepted")
        launch_log = (store.run_dir(run_id) / "launcher.log").read_text()
        self.assertLess(len(launch_log), 8192)
        self.assertNotIn("worker-report", launch_log)
        self.assertEqual(json.loads(launch_log)["status"], "accepted")


if __name__ == "__main__":
    unittest.main()
