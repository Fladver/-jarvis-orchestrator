"""Crash-boundary regressions using real Git, SQLite, and owned subprocesses."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from jarvis_orchestrator.engine import Engine
from jarvis_orchestrator import git_workspace as git
from jarvis_orchestrator.process import process_start_token, stop_owned_process
from jarvis_orchestrator.storage import Store


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def workflow(*, command=None):
    check = {"argv": [sys.executable, "-c",
                      "from pathlib import Path; assert Path('result.txt').read_text() == 'verified\\n'; assert not Path('partial.txt').exists()"],
             "timeout_seconds": 5}
    return {
        "name": "recovery-fixture",
        "backend": {"kind": "command"},
        "policy": {"sandbox": "workspace-write"},
        "limits": {"max_concurrency": 2, "max_attempts": 4, "run_timeout_seconds": 40, "worker_timeout_seconds": 30},
        "tasks": [{"id": "work", "write": True, "max_attempts": 2,
                   "command": command or [sys.executable, "-c", "from pathlib import Path; Path('result.txt').write_text('verified\\n')"],
                   "checks": [check]}],
        "checks": [check],
    }


def process_alive(pid):
    if os.name == "nt":
        return process_start_token(pid) is not None
    if sys.platform == "darwin":
        import psutil
        try:
            return psutil.Process(pid).status() not in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}
        except psutil.NoSuchProcess:
            return False
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return fields[0] not in {"Z", "X"}
    except (FileNotFoundError, ProcessLookupError):
        return False


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="jarvis-recovery-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / "source.txt").write_text("original\n", encoding="utf-8")
        self.git_command("init", "--quiet")
        self.git_command("add", "source.txt")
        self.git_command("commit", "--quiet", "-m", "base")
        self.store = Store(self.root / "state", global_workers=2)
        self.engine = Engine(self.store)
        self.coordinators = []
        self.run_ids = []
        self.extra_owned = []
        self.addCleanup(self.cleanup_processes)

    def git_command(self, *arguments, cwd=None):
        result = subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                 "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *arguments],
                                cwd=cwd or self.repo, capture_output=True, text=True, check=True)
        return result.stdout.strip()

    def create(self, definition=None):
        run_id = self.engine.create(definition or workflow(), self.repo)
        self.run_ids.append(run_id)
        return run_id

    def cleanup_processes(self):
        for coordinator in self.coordinators:
            if coordinator.poll() is None:
                coordinator.kill()
            coordinator.communicate(timeout=5)
        owned = list(self.extra_owned)
        for run_id in self.run_ids:
            for attempt in self.store.attempts(run_id, active_only=True):
                if attempt["pid"]:
                    owned.append((attempt["pid"], attempt["process_start"]))
            run = self.store.get_run(run_id)
            if run["process_pid"]:
                owned.append((run["process_pid"], run["process_start"]))
        for pid, token in owned:
            stop_owned_process(pid, token)

    def wait_until(self, predicate, *, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.02)
        self.fail("Timed out waiting for the durable crash boundary")

    def coordinator(self, run_id):
        env = os.environ.copy()
        env.pop("JARVIS_CHILD", None)
        env.pop("JARVIS_ORCHESTRATOR_CHILD", None)
        process = subprocess.Popen([sys.executable, "-m", "jarvis_orchestrator", "--state-dir", str(self.store.state_dir), "run", run_id],
                                   cwd=PROJECT_ROOT, env=env, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.coordinators.append(process)
        return process

    def prepared_boundary(self, *, divergent=False, read_only_first=False):
        # A recovery must use the saved snapshot; launching this command again
        # is an observable failure rather than an accidentally passing retry.
        definition = workflow(command=[sys.executable, "-c", "raise SystemExit(91)"])
        if divergent:
            definition["tasks"].insert(0, {"id": "parallel", "write": True,
                                            "command": [sys.executable, "-c", "raise SystemExit(92)"]})
        if read_only_first:
            definition["tasks"].insert(0, {
                "id": "review", "write": False, "command": [sys.executable, "-c", "raise SystemExit(93)"],
                "checks": [{"argv": [sys.executable, "-c", "from pathlib import Path; assert Path('source.txt').read_text() == 'original\\n'"]}],
            })
        run_id = self.create(definition)
        owner = uuid.uuid4().hex
        self.store.acquire_owner(run_id, owner, os.getpid(), process_start_token(os.getpid()))
        run = self.store.get_run(run_id)
        base = run["repository"]["head"]
        integration = git.create_integration(run["repository"], self.store.state_dir, run_id, base)
        self.store.set_integration(run_id, owner, dict(integration, head=base))
        prepared = {}
        for spec in run["definition"]["tasks"]:
            attempt, denied = self.store.claim(run_id, spec["id"], owner)
            self.assertIsNone(denied)
            workspace = git.create_task_workspace(run["repository"], self.store.state_dir, run_id, spec["id"], attempt["id"], base)["path"]
            self.store.attach_workspace(attempt["id"], owner, workspace, base)
            if spec["write"]:
                filename = "result.txt" if spec["id"] == "work" else "parallel.txt"
                (Path(workspace) / filename).write_text("verified\n", encoding="utf-8")
                snapshot = git.snapshot_changes(workspace, base, self.store.run_dir(run_id) / "attempts" / attempt["id"])
            else:
                git.assert_clean(workspace)
                snapshot = {"commit": None, "patch": None}
            self.store.settle_usage(attempt["id"], owner, reported_complete=True)
            self.store.prepare_result(attempt["id"], owner, "saved report", snapshot["commit"], snapshot["patch"])
            prepared[spec["id"]] = next(value for value in self.store.attempts(run_id) if value["id"] == attempt["id"])
        if divergent:
            parallel = prepared["parallel"]
            head = git.integrate_commit(integration["path"], parallel["commit_sha"], base)
            self.store.set_integration(run_id, owner, dict(integration, head=head))
            self.store.finish_attempt(parallel["id"], owner, True)
        work = prepared["work"]
        # Crash boundary: Git advanced, durable attempt is still prepared, and
        # SQLite still holds the prior integration HEAD.
        integrated_head = git.integrate_commit(integration["path"], work["commit_sha"], base)
        self.assertNotEqual(self.store.get_run(run_id)["integration"]["head"], integrated_head)
        return run_id, work, Path(integration["path"]), integrated_head

    def test_killed_coordinator_stops_recorded_worker_group_then_retries_fresh(self):
        marker = self.root / "first-worker.json"
        script = """import json, os, subprocess, sys, time
from pathlib import Path
if os.environ['JARVIS_ATTEMPT_NUMBER'] == '1':
    Path('partial.txt').write_text('interrupted evidence')
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
    Path(sys.argv[1]).write_text(json.dumps({'worker': os.getpid(), 'child': child.pid}))
    time.sleep(60)
else:
    Path('result.txt').write_text('verified\\n')
"""
        (self.repo / "worker.py").write_text(script, encoding="utf-8")
        self.git_command("add", "worker.py")
        self.git_command("commit", "--quiet", "-m", "worker fixture")
        run_id = self.create(workflow(command=[sys.executable, "worker.py", str(marker)]))
        first = self.coordinator(run_id)
        def read_marker():
            try:
                return json.loads(marker.read_text())
            except (FileNotFoundError, json.JSONDecodeError):
                return None
        pids = self.wait_until(read_marker)
        attempt = self.wait_until(lambda: next((a for a in self.store.attempts(run_id) if a["pid"] == pids["worker"]), None))
        self.extra_owned.append((attempt["pid"], attempt["process_start"]))
        before = self.store.get_run(run_id)
        self.assertTrue(process_alive(pids["worker"]))
        self.assertTrue(process_alive(pids["child"]))
        first.kill()
        first.communicate(timeout=5)
        self.assertEqual(self.store.get_run(run_id)["status"], "running")
        if os.name == "nt":
            # Windows closes the coordinator's last Job handle on death.
            # Recovery must still settle its durable interrupted attempt.
            self.wait_until(lambda: not process_alive(pids["worker"]) and not process_alive(pids["child"]))
        else:
            self.assertTrue(process_alive(pids["worker"]))

        replacement = self.coordinator(run_id)
        stdout, stderr = replacement.communicate(timeout=15)
        self.assertEqual(replacement.returncode, 0, stdout + stderr)
        result = json.loads(stdout)
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(result["attempt_count"], 2)
        self.assertEqual(result["started"], before["started"])
        self.assertEqual(result["deadline"], before["deadline"])
        self.assertFalse(process_alive(pids["worker"]))
        self.assertFalse(process_alive(pids["child"]))
        attempts = self.store.attempts(run_id)
        self.assertEqual([value["status"] for value in attempts], ["interrupted", "completed"])
        self.assertNotEqual(attempts[0]["workspace"], attempts[1]["workspace"])
        self.assertEqual((Path(attempts[0]["workspace"]) / "partial.txt").read_text(), "interrupted evidence")
        self.assertFalse((Path(result["integration"]["path"]) / "partial.txt").exists())
        self.assertFalse((self.repo / "result.txt").exists())

    def test_prepared_integration_recovers_once_without_rerunning_worker(self):
        for divergent in (False, True):
            with self.subTest(divergent=divergent):
                run_id, attempt, integration, expected_head = self.prepared_boundary(divergent=divergent)
                before = self.store.get_run(run_id)
                count_before = self.git_command("rev-list", "--count", "HEAD", cwd=integration)
                result = self.engine.run(run_id)
                self.assertEqual(result["status"], "accepted", result["error"])
                self.assertEqual(result["attempt_count"], 2 if divergent else 1)
                self.assertEqual(result["final_head"], expected_head)
                self.assertEqual(self.git_command("rev-list", "--count", "HEAD", cwd=integration), count_before)
                self.assertEqual(result["deadline"], before["deadline"])
                self.assertTrue(any(check["scope"] == "recovery" and check["attempt_id"] == attempt["id"] for check in result["checks"]))
                self.assertTrue(all(check["head"] == expected_head for check in result["checks"] if check["scope"] == "final"))
                again = self.engine.run(run_id)
                self.assertEqual(again["attempt_count"], result["attempt_count"])
                self.assertEqual(again["final_head"], expected_head)

    def test_recovery_rejects_unrelated_commit_after_prepared_integration(self):
        run_id, attempt, integration, verified_head = self.prepared_boundary()
        (integration / "outsider.txt").write_text("unrecorded external change\n", encoding="utf-8")
        self.git_command("add", "outsider.txt", cwd=integration)
        self.git_command("commit", "--quiet", "-m", "unrecorded external change", cwd=integration)
        external_head = git.current_head(integration)
        self.assertNotEqual(external_head, verified_head)
        result = self.engine.run(run_id)
        self.assertEqual(result["status"], "blocked", result["error"])
        self.assertIsNone(result["final_head"])
        self.assertEqual(git.current_head(integration), external_head)
        self.assertEqual((integration / "outsider.txt").read_text(), "unrecorded external change\n")
        self.assertFalse(any(check["scope"] == "final" for check in result["checks"]))

    def test_earlier_prepared_readonly_attempt_cannot_hide_later_integration_receipt(self):
        run_id, attempt, integration, expected_head = self.prepared_boundary(read_only_first=True)
        before = self.store.attempts(run_id)
        self.assertEqual([value["task_id"] for value in before], ["review", "work"])
        self.assertEqual([value["status"] for value in before], ["prepared", "prepared"])
        self.assertIsNone(before[0]["commit_sha"])
        count_before = self.git_command("rev-list", "--count", "HEAD", cwd=integration)
        result = self.engine.run(run_id)
        self.assertEqual(result["status"], "accepted", result["error"])
        self.assertEqual(result["attempt_count"], 2)
        self.assertEqual(result["final_head"], expected_head)
        self.assertEqual(self.git_command("rev-list", "--count", "HEAD", cwd=integration), count_before)
        self.assertEqual([value["status"] for value in self.store.attempts(run_id)], ["completed", "completed"])

    def test_recovery_preserves_dirty_prepared_and_integration_workspaces(self):
        for target in ("worker", "integration"):
            with self.subTest(target=target):
                run_id, attempt, integration, _ = self.prepared_boundary()
                workspace = Path(attempt["workspace"]) if target == "worker" else integration
                marker = workspace / "operator-edit.txt"
                marker.write_text("preserve this evidence\n", encoding="utf-8")
                result = self.engine.run(run_id)
                self.assertEqual(result["status"], "blocked", result["error"])
                self.assertIsNone(result["final_head"])
                self.assertEqual(marker.read_text(), "preserve this evidence\n")
                self.assertFalse(any(check["scope"] == "final" for check in result["checks"]))

    def test_cancelled_prepared_recovery_remains_resumable_without_worker_rerun(self):
        for cancellation in ("before", "during-checks"):
            with self.subTest(cancellation=cancellation):
                run_id, attempt, integration, expected_head = self.prepared_boundary()
                original_checks = self.engine._checks

                def cancel_during_recovery(run, owner, workspace, checks, scope, stop, current_attempt=None):
                    if scope == "recovery":
                        self.store.request_cancel(run)
                    return original_checks(run, owner, workspace, checks, scope, stop, current_attempt)

                if cancellation == "before":
                    self.store.request_cancel(run_id)
                    cancelled = self.engine.run(run_id)
                else:
                    with patch.object(self.engine, "_checks", side_effect=cancel_during_recovery):
                        cancelled = self.engine.run(run_id)
                self.assertEqual(cancelled["status"], "cancelled", cancelled["error"])
                self.assertEqual(cancelled["attempt_count"], 1)
                self.assertEqual(git.current_head(integration), expected_head)
                resumed = self.engine.run(run_id, resume_cancelled=True)
                self.assertEqual(resumed["status"], "accepted", resumed["error"])
                self.assertEqual(resumed["attempt_count"], 1)
                self.assertEqual(resumed["final_head"], expected_head)

    def test_changes_after_last_check_prevent_acceptance(self):
        for change in ("dirty", "head"):
            with self.subTest(change=change):
                run_id = self.create()
                original_checks = self.engine._checks
                changed = []

                def checks_then_change(run, owner, workspace, checks, scope, stop, attempt=None):
                    result = original_checks(run, owner, workspace, checks, scope, stop, attempt)
                    if scope == "final" and result[0]:
                        marker = Path(workspace) / "late-change.txt"
                        marker.write_text("changed after verification\n", encoding="utf-8")
                        if change == "head":
                            self.git_command("add", "late-change.txt", cwd=workspace)
                            self.git_command("commit", "--quiet", "-m", "late external change", cwd=workspace)
                        changed.append(marker)
                    return result

                with patch.object(self.engine, "_checks", side_effect=checks_then_change):
                    result = self.engine.run(run_id)
                self.assertTrue(changed)
                self.assertEqual(result["status"], "blocked", result["error"])
                self.assertIsNone(result["final_head"])
                self.assertTrue(all(check["result"]["passed"] for check in result["checks"] if check["scope"] == "final"))
                self.assertEqual(changed[-1].read_text(), "changed after verification\n")


if __name__ == "__main__":
    unittest.main()
