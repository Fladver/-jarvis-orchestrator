"""Durability and coordination tests using independent, real SQLite connections."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import copy
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

from jarvis_orchestrator.models import normalize_definition
from jarvis_orchestrator.storage import LeaseLost, LockedRun, RunStopped, Store


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BASE_HEAD = "a" * 40
FINAL_HEAD = "b" * 40


def workflow(*, tasks=None, limits=None, checks=None, backend="codex"):
    raw = {
        "name": "storage-fixture",
        "backend": {"kind": backend},
        "limits": {
            "max_attempts": 8,
            "max_concurrency": 3,
            "run_timeout_seconds": 60,
            "estimated_tokens_per_attempt": 100,
            "max_total_tokens": 1000,
            **(limits or {}),
        },
        "tasks": copy.deepcopy(tasks or [{"id": "work", "prompt": "Produce evidence", "max_attempts": 2}]),
        "checks": copy.deepcopy(checks or [{"argv": ["python", "-m", "unittest", "-q"]}]),
    }
    if backend == "command":
        for task in raw["tasks"]:
            task["command"] = [sys.executable, "fixture.py"]
    return normalize_definition(raw)


def passed_receipt(**changes):
    return {
        "returncode": 0,
        "passed": True,
        "timed_out": False,
        "cancelled": False,
        "output_limit": False,
        "source_unchanged": True,
        **changes,
    }


class StorageCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="jarvis-storage-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state_dir = self.root / "state"
        self.store = Store(self.state_dir, global_workers=3)

    def register(self, definition=None, *, acquire=True, owner=None):
        run_id = self.store.create(definition or workflow(), {
            "root": str(self.root / "repository"),
            "common_dir": str(self.root / "repository" / ".git"),
            "head": BASE_HEAD,
            "identity": "fixture-repository",
        })
        owner = owner or uuid.uuid4().hex
        if acquire:
            self.assertTrue(self.store.acquire_owner(run_id, owner, os.getpid(), "fixture-owner-start"))
        return run_id, owner

    def claimed(self, run_id, owner, task_id="work", *, store=None):
        attempt, reason = (store or self.store).claim(run_id, task_id, owner)
        self.assertIsNone(reason)
        self.assertIsNotNone(attempt)
        return attempt

    def complete(self, run_id, owner, task_id="work"):
        attempt = self.claimed(run_id, owner, task_id)
        self.store.record_usage(attempt["id"], owner, "complete-turn", 0)
        self.store.settle_usage(attempt["id"], owner, reported_complete=True)
        self.store.prepare_result(attempt["id"], owner, "verified output", FINAL_HEAD, "result.patch")
        self.store.finish_attempt(attempt["id"], owner, success=True)
        return attempt

    def receipts(self, run_id, owner, *, head=FINAL_HEAD, result=None, scope="final"):
        for check in self.store.get_run(run_id)["definition"]["checks"]:
            self.store.record_check(run_id, owner, scope, head, check["argv"], result or passed_receipt())

    def concurrent_claims(self, claims):
        """Start callers together; every Store opens its own SQLite transaction."""
        barrier = threading.Barrier(len(claims) + 1)

        def claim(call):
            store, run_id, task_id, owner = call
            barrier.wait(timeout=5)
            return store.claim(run_id, task_id, owner)

        with ThreadPoolExecutor(max_workers=len(claims)) as pool:
            futures = [pool.submit(claim, call) for call in claims]
            barrier.wait(timeout=5)
            return [future.result(timeout=10) for future in futures]


class OwnershipTests(StorageCase):
    def test_attempt_operations_cannot_be_misattributed_to_another_owned_run(self):
        shared_owner = uuid.uuid4().hex
        first, _ = self.register(owner=shared_owner)
        second, _ = self.register(owner=shared_owner)
        attempt = self.claimed(first, shared_owner)
        self.store.process_started(first, shared_owner, 12345, "start-token", attempt["id"])
        before_first = self.store.status(first)
        before_second = self.store.status(second)
        mutations = [
            lambda: self.store.process_started(second, shared_owner, 99999, "wrong", attempt["id"]),
            lambda: self.store.process_finished(second, shared_owner, attempt["id"]),
            lambda: self.store.record_check(second, shared_owner, "task", FINAL_HEAD, ["true"],
                                           passed_receipt(), attempt_id=attempt["id"]),
        ]
        for mutation in mutations:
            with self.assertRaises(ValueError):
                mutation()
        self.assertEqual(self.store.status(first), before_first)
        self.assertEqual(self.store.status(second), before_second)

    def test_adopting_unknown_attempt_fails_without_changing_run(self):
        run_id, owner = self.register()
        before = self.store.status(run_id)
        with self.assertRaises(KeyError):
            self.store.adopt_attempt(uuid.uuid4().hex, owner)
        self.assertEqual(self.store.status(run_id), before)

    def test_recovery_fences_all_old_owner_mutations_and_requires_attempt_adoption(self):
        run_id, old_owner = self.register()
        attempt = self.claimed(run_id, old_owner)
        new_owner = uuid.uuid4().hex
        self.store.acquire_owner(run_id, new_owner, os.getpid(), "replacement-start")
        before = self.store.status(run_id)
        updates = [
            lambda: self.store.heartbeat(run_id, old_owner),
            lambda: self.store.set_integration(run_id, old_owner, {"path": "wrong"}),
            lambda: self.store.claim(run_id, "work", old_owner),
            lambda: self.store.attach_workspace(attempt["id"], old_owner, "wrong", BASE_HEAD),
            lambda: self.store.process_started(run_id, old_owner, 12345, "wrong", attempt["id"]),
            lambda: self.store.process_finished(run_id, old_owner, attempt["id"]),
            lambda: self.store.record_usage(attempt["id"], old_owner, "late", 20),
            lambda: self.store.settle_usage(attempt["id"], old_owner, True),
            lambda: self.store.prepare_result(attempt["id"], old_owner, "wrong"),
            lambda: self.store.finish_attempt(attempt["id"], old_owner, False),
            lambda: self.store.adopt_attempt(attempt["id"], old_owner),
            lambda: self.store.recover_interrupted(attempt["id"], old_owner),
            lambda: self.store.record_check(run_id, old_owner, "final", FINAL_HEAD, ["wrong"], passed_receipt()),
            lambda: self.store.add_repair(run_id, old_owner, {"id": "repair", "max_attempts": 1}),
            lambda: self.store.finish_run(run_id, old_owner, "failed"),
        ]
        for index, update in enumerate(updates):
            with self.subTest(update=index), self.assertRaises(LeaseLost):
                update()
        self.assertEqual(self.store.status(run_id), before)
        with self.assertRaises(LeaseLost):
            self.store.record_usage(attempt["id"], new_owner, "before-adoption", 20)
        self.store.adopt_attempt(attempt["id"], new_owner)
        self.store.record_usage(attempt["id"], new_owner, "after-adoption", 20)
        self.assertEqual(self.store.status(run_id)["usage"]["observed_tokens"], 20)

    def test_prepared_attempt_is_required_for_success_and_retains_evidence(self):
        run_id, owner = self.register()
        attempt = self.claimed(run_id, owner)
        self.store.attach_workspace(attempt["id"], owner, self.root / "worker", BASE_HEAD)
        with self.assertRaisesRegex(RuntimeError, "prepared"):
            self.store.finish_attempt(attempt["id"], owner, success=True)
        self.assertEqual(self.store.attempts(run_id)[0]["status"], "running")
        self.store.prepare_result(attempt["id"], owner, "verified", FINAL_HEAD, "/retained/result.patch")
        self.store.finish_attempt(attempt["id"], owner, success=True)
        reopened = Store(self.state_dir)
        task = reopened.tasks(run_id)[0]
        evidence = reopened.attempts(run_id)[0]
        self.assertEqual(task["status"], "completed")
        self.assertEqual(task["output"], "verified")
        self.assertEqual(task["commit_sha"], FINAL_HEAD)
        self.assertEqual(evidence["patch"], "/retained/result.patch")
        self.assertEqual(evidence["workspace"], str(self.root / "worker"))
        with self.assertRaises(LeaseLost):
            reopened.finish_attempt(attempt["id"], owner, success=True)

    def test_failed_prepared_result_retains_attempt_artifacts_without_publishing_commit(self):
        run_id, owner = self.register()
        attempt = self.claimed(run_id, owner)
        self.store.prepare_result(attempt["id"], owner, "failed validation", FINAL_HEAD, "preserved.patch")
        self.store.finish_attempt(attempt["id"], owner, success=False, error="verification failed", blocked=True)
        task = self.store.tasks(run_id)[0]
        saved = self.store.attempts(run_id)[0]
        self.assertEqual(task["status"], "blocked")
        self.assertIsNone(task["commit_sha"])
        self.assertEqual(saved["commit_sha"], FINAL_HEAD)
        self.assertEqual(saved["patch"], "preserved.patch")
        self.assertEqual(self.store.claim(run_id, "work", owner), (None, "not_ready"))

    def test_owner_reacquisition_preserves_original_deadline_and_attempts(self):
        with patch("jarvis_orchestrator.storage.time.time", return_value=1000):
            run_id, owner = self.register()
            attempt = self.claimed(run_id, owner)
            self.store.finish_attempt(attempt["id"], owner, False)
        with patch("jarvis_orchestrator.storage.time.time", return_value=1010):
            self.store.acquire_owner(run_id, "next-owner", os.getpid(), "next-start")
        run = self.store.get_run(run_id)
        self.assertEqual(run["started"], 1000)
        self.assertEqual(run["deadline"], 1060)
        self.assertEqual(run["attempt_count"], 1)
        self.assertEqual(run["estimated_tokens"], 100)


class AdmissionTests(StorageCase):
    def test_two_connections_can_claim_a_task_only_once(self):
        run_id, owner = self.register()
        other = Store(self.state_dir)
        results = self.concurrent_claims([
            (self.store, run_id, "work", owner), (other, run_id, "work", owner),
        ])
        self.assertEqual(sum(attempt is not None for attempt, _ in results), 1)
        self.assertEqual([reason for attempt, reason in results if attempt is None], ["not_ready"])
        self.assertEqual(len(other.attempts(run_id)), 1)
        self.assertEqual(other.get_run(run_id)["reserved_tokens"], 100)

    def test_global_capacity_is_atomic_across_runs_and_connections(self):
        Store(self.state_dir, global_workers=1)
        first, first_owner = self.register()
        second, second_owner = self.register()
        other = Store(self.state_dir)
        results = self.concurrent_claims([
            (self.store, first, "work", first_owner), (other, second, "work", second_owner),
        ])
        self.assertEqual(sum(attempt is not None for attempt, _ in results), 1)
        self.assertEqual([reason for attempt, reason in results if attempt is None], ["capacity"])
        active = self.store.attempts(first, active_only=True) + other.attempts(second, active_only=True)
        self.assertEqual(len(active), 1)

    def test_prepared_attempt_holds_capacity_until_finished_and_setting_is_durable(self):
        Store(self.state_dir, global_workers=1)
        first, owner = self.register()
        second, other_owner = self.register()
        attempt = self.claimed(first, owner)
        self.store.prepare_result(attempt["id"], owner, "pending integration")
        reopened = Store(self.state_dir)
        self.assertEqual(reopened.claim(second, "work", other_owner), (None, "capacity"))
        self.store.finish_attempt(attempt["id"], owner, True)
        self.claimed(second, other_owner, store=reopened)

    def test_lowering_global_capacity_below_active_attempts_is_rejected_atomically(self):
        Store(self.state_dir, global_workers=2)
        first, owner = self.register()
        second, other_owner = self.register()
        third, third_owner = self.register()
        attempt = self.claimed(first, owner)
        self.claimed(second, other_owner)
        with self.assertRaises(ValueError):
            Store(self.state_dir, global_workers=1)
        self.assertEqual(self.store.claim(third, "work", third_owner), (None, "capacity"))
        self.store.finish_attempt(attempt["id"], owner, False)
        self.claimed(third, third_owner)

    def test_per_run_capacity_applies_even_when_global_slots_are_free(self):
        definition = workflow(tasks=[{"id": "a", "prompt": "A"}, {"id": "b", "prompt": "B"}],
                              limits={"max_concurrency": 1})
        run_id, owner = self.register(definition)
        self.claimed(run_id, owner, "a")
        self.assertEqual(Store(self.state_dir).claim(run_id, "b", owner), (None, "capacity"))

    def test_reservations_prevent_concurrent_token_budget_overcommit(self):
        definition = workflow(tasks=[{"id": "a", "prompt": "A"}, {"id": "b", "prompt": "B"}],
                              limits={"max_total_tokens": 150})
        run_id, owner = self.register(definition)
        results = self.concurrent_claims([
            (self.store, run_id, "a", owner), (Store(self.state_dir), run_id, "b", owner),
        ])
        self.assertEqual(sum(attempt is not None for attempt, _ in results), 1)
        self.assertEqual([reason for attempt, reason in results if attempt is None], ["budget"])
        self.assertEqual(self.store.get_run(run_id)["reserved_tokens"], 100)

    def test_dependency_requires_completed_result_not_running_or_prepared(self):
        definition = workflow(tasks=[{"id": "build", "prompt": "Build"},
                                     {"id": "review", "prompt": "Review", "depends_on": ["build"]}])
        run_id, owner = self.register(definition)
        self.assertEqual(self.store.claim(run_id, "review", owner), (None, "not_ready"))
        attempt = self.claimed(run_id, owner, "build")
        self.store.prepare_result(attempt["id"], owner, "not yet integrated")
        self.assertEqual(self.store.claim(run_id, "review", owner), (None, "not_ready"))
        self.store.finish_attempt(attempt["id"], owner, True)
        self.claimed(run_id, owner, "review")

    def test_task_retry_limit_is_durable_and_blocked_dependency_does_not_run(self):
        definition = workflow(tasks=[{"id": "work", "prompt": "Work", "max_attempts": 2},
                                     {"id": "review", "prompt": "Review", "depends_on": ["work"]}])
        run_id, owner = self.register(definition)
        for ordinal in (1, 2):
            attempt = self.claimed(run_id, owner)
            self.assertEqual(attempt["ordinal"], ordinal)
            self.store.finish_attempt(attempt["id"], owner, False, error="failed")
        other = Store(self.state_dir)
        self.assertEqual(other.tasks(run_id)[0]["status"], "failed")
        self.assertEqual(other.claim(run_id, "work", owner), (None, "not_ready"))
        self.assertEqual(other.claim(run_id, "review", owner), (None, "not_ready"))
        self.assertEqual(other.get_run(run_id)["attempt_count"], 2)

    def test_run_attempt_limit_survives_recovery_and_applies_to_all_tasks(self):
        definition = workflow(tasks=[{"id": "work", "prompt": "Work", "max_attempts": 3},
                                     {"id": "other", "prompt": "Other"}], limits={"max_attempts": 2})
        run_id, owner = self.register(definition)
        for _ in range(2):
            attempt = self.claimed(run_id, owner)
            self.store.finish_attempt(attempt["id"], owner, False)
        self.store.acquire_owner(run_id, "recovered", os.getpid(), "next-start")
        self.assertEqual(self.store.claim(run_id, "work", "recovered"), (None, "attempts"))
        self.assertEqual(self.store.claim(run_id, "other", "recovered"), (None, "attempts"))
        self.assertEqual(len(self.store.attempts(run_id)), 2)


class PausedPreparedTests(StorageCase):
    def prepared(self, run_id, owner, task_id="work"):
        attempt = self.claimed(run_id, owner, task_id)
        self.store.attach_workspace(attempt["id"], owner, self.root / task_id, BASE_HEAD)
        self.store.record_usage(attempt["id"], owner, "completed-turn", 35)
        self.store.settle_usage(attempt["id"], owner, reported_complete=True)
        self.store.prepare_result(attempt["id"], owner, "verified saved output", FINAL_HEAD, "retained.patch")
        return attempt

    def test_pause_releases_global_slot_and_reactivation_preserves_evidence_and_budget(self):
        Store(self.state_dir, global_workers=1)
        first, owner = self.register()
        second, second_owner = self.register()
        attempt = self.prepared(first, owner)
        original = self.store.get_run(first)
        self.store.pause_prepared(attempt["id"], owner, error="cancelled before integration")
        self.assertEqual(self.store.attempts(first, active_only=True), [])
        paused = self.store.attempts(first, active_only=True, include_paused=True)
        self.assertEqual(len(paused), 1)
        self.assertEqual(paused[0]["status"], "prepared_paused")
        self.assertEqual(paused[0]["output"], "verified saved output")
        self.assertEqual(paused[0]["commit_sha"], FINAL_HEAD)
        self.assertEqual(paused[0]["patch"], "retained.patch")
        self.assertEqual(self.store.tasks(first)[0]["status"], "paused")

        competing = self.claimed(second, second_owner, store=Store(self.state_dir))
        self.assertFalse(self.store.activate_prepared(attempt["id"], owner))
        self.assertEqual(self.store.attempts(first, active_only=True), [])
        self.store.finish_attempt(competing["id"], second_owner, False)
        self.assertTrue(Store(self.state_dir).activate_prepared(attempt["id"], owner))
        resumed = self.store.get_run(first)
        for key in ("attempt_count", "used_tokens", "reserved_tokens", "estimated_tokens", "deadline"):
            self.assertEqual(resumed[key], original[key], key)
        active = self.store.attempts(first, active_only=True)
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["id"], attempt["id"])
        self.assertEqual(active[0]["status"], "prepared")
        self.assertEqual(active[0]["ordinal"], 1)
        self.assertEqual(self.store.tasks(first)[0]["attempt_count"], 1)
        self.assertEqual(self.store.tasks(first)[0]["status"], "running")
        self.store.finish_attempt(attempt["id"], owner, True)
        self.assertEqual(self.store.tasks(first)[0]["output"], "verified saved output")
        self.assertEqual(self.store.tasks(first)[0]["commit_sha"], FINAL_HEAD)

    def test_reactivation_respects_per_run_capacity_even_with_free_global_slots(self):
        definition = workflow(tasks=[{"id": "work", "prompt": "Work"}, {"id": "other", "prompt": "Other"}],
                              limits={"max_concurrency": 1})
        run_id, owner = self.register(definition)
        attempt = self.prepared(run_id, owner)
        self.store.pause_prepared(attempt["id"], owner)
        competing = self.claimed(run_id, owner, "other")
        self.assertFalse(self.store.activate_prepared(attempt["id"], owner))
        self.store.finish_attempt(competing["id"], owner, False)
        before = self.store.get_run(run_id)
        self.assertTrue(self.store.activate_prepared(attempt["id"], owner))
        after = self.store.get_run(run_id)
        self.assertEqual(after["attempt_count"], before["attempt_count"])
        self.assertEqual(after["reserved_tokens"], before["reserved_tokens"])
        self.assertEqual(after["estimated_tokens"], before["estimated_tokens"])

    def test_concurrent_reactivation_cannot_overbook_global_capacity(self):
        Store(self.state_dir, global_workers=1)
        calls = []
        for _ in range(2):
            run_id, owner = self.register()
            attempt = self.prepared(run_id, owner)
            self.store.pause_prepared(attempt["id"], owner)
            calls.append((Store(self.state_dir), run_id, attempt["id"], owner))
        barrier = threading.Barrier(3)

        def activate(call):
            store, _, attempt_id, owner = call
            barrier.wait(timeout=5)
            return store.activate_prepared(attempt_id, owner)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(activate, call) for call in calls]
            barrier.wait(timeout=5)
            outcomes = [future.result(timeout=10) for future in futures]
        self.assertEqual(sorted(outcomes), [False, True])
        self.assertEqual(sum(len(store.attempts(run_id, active_only=True))
                             for store, run_id, _, _ in calls), 1)

    def test_paused_adoption_changes_owner_without_consuming_a_slot_and_fences_stale_writer(self):
        run_id, old_owner = self.register()
        attempt = self.prepared(run_id, old_owner)
        self.store.pause_prepared(attempt["id"], old_owner)
        self.store.acquire_owner(run_id, "replacement", os.getpid(), "replacement-start")
        self.store.adopt_attempt(attempt["id"], "replacement")
        paused = self.store.attempts(run_id, active_only=True, include_paused=True)[0]
        self.assertEqual(paused["owner"], "replacement")
        self.assertEqual(paused["status"], "prepared_paused")
        self.assertEqual(self.store.attempts(run_id, active_only=True), [])
        with self.assertRaises(LeaseLost):
            self.store.activate_prepared(attempt["id"], old_owner)
        with self.assertRaises(LeaseLost):
            self.store.pause_prepared(attempt["id"], old_owner)
        self.assertTrue(self.store.activate_prepared(attempt["id"], "replacement"))

    def test_unprepared_or_pid_bearing_attempt_cannot_release_its_slot(self):
        run_id, owner = self.register()
        attempt = self.claimed(run_id, owner)
        with self.assertRaises(RuntimeError):
            self.store.pause_prepared(attempt["id"], owner)
        self.store.prepare_result(attempt["id"], owner, "saved", FINAL_HEAD, "saved.patch")
        self.store.process_started(run_id, owner, 12345, "recorded-process", attempt["id"])
        before = self.store.status(run_id)
        with self.assertRaises(RuntimeError):
            self.store.pause_prepared(attempt["id"], owner)
        self.assertEqual(self.store.status(run_id), before)
        self.assertEqual(len(self.store.attempts(run_id, active_only=True)), 1)
        self.store.process_finished(run_id, owner, attempt["id"])
        self.store.pause_prepared(attempt["id"], owner)
        self.assertEqual(self.store.attempts(run_id, active_only=True), [])

    def test_cancellation_denies_reactivation_without_consuming_slot_or_new_attempt(self):
        run_id, owner = self.register()
        attempt = self.prepared(run_id, owner)
        self.store.pause_prepared(attempt["id"], owner)
        self.store.request_cancel(run_id)
        before = self.store.get_run(run_id)
        self.assertFalse(self.store.activate_prepared(attempt["id"], owner))
        self.assertEqual(self.store.get_run(run_id), before)
        self.assertEqual(self.store.attempts(run_id, active_only=True), [])
        self.assertEqual(self.store.attempts(run_id, active_only=True, include_paused=True)[0]["commit_sha"], FINAL_HEAD)

    def test_expired_deadline_denies_reactivation_without_resetting_original_budget(self):
        with patch("jarvis_orchestrator.storage.time.time", return_value=1000):
            run_id, owner = self.register()
            attempt = self.prepared(run_id, owner)
            self.store.pause_prepared(attempt["id"], owner)
        before = self.store.get_run(run_id)
        with patch("jarvis_orchestrator.storage.time.time", return_value=1060):
            self.assertFalse(self.store.activate_prepared(attempt["id"], owner))
        self.assertEqual(self.store.get_run(run_id), before)
        self.assertEqual(self.store.attempts(run_id, active_only=True), [])


class UsageTests(StorageCase):
    def test_usage_committed_by_exiting_process_survives_failure_and_deduplicates(self):
        run_id, owner = self.register()
        attempt = self.claimed(run_id, owner)
        code = """import os,sys
from jarvis_orchestrator.storage import Store
Store(sys.argv[1]).record_usage(sys.argv[2],sys.argv[3],'turn-1',35)
os._exit(0)
"""
        result = subprocess.run([sys.executable, "-c", code, str(self.state_dir), attempt["id"], owner],
                                cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        reopened = Store(self.state_dir)
        self.assertEqual(reopened.get_run(run_id)["used_tokens"], 35)
        reopened.record_usage(attempt["id"], owner, "turn-1", 35)
        reopened.record_usage(attempt["id"], owner, "turn-2", 15)
        reopened.settle_usage(attempt["id"], owner, reported_complete=False)
        reopened.settle_usage(attempt["id"], owner, reported_complete=False)
        reopened.finish_attempt(attempt["id"], owner, False, error="worker exited 7")
        status = Store(self.state_dir).status(run_id)
        self.assertEqual(status["usage"], {"observed_tokens": 50, "estimated_unreported_tokens": 50,
                                         "reserved_tokens": 0, "accounted_tokens": 100})
        self.assertEqual(status["attempts"][0]["usage_tokens"], 50)
        self.assertEqual(sum(event["kind"] == "usage.observed" for event in status["recent_events"]), 2)

    def test_complete_report_releases_unused_reservation_including_reported_zero(self):
        for tokens in (0, 35):
            with self.subTest(tokens=tokens):
                run_id, owner = self.register()
                attempt = self.claimed(run_id, owner)
                self.store.record_usage(attempt["id"], owner, "final-turn", tokens)
                self.store.settle_usage(attempt["id"], owner, reported_complete=True)
                self.store.prepare_result(attempt["id"], owner, "done")
                self.store.finish_attempt(attempt["id"], owner, True)
                self.assertEqual(self.store.status(run_id)["usage"], {
                    "observed_tokens": tokens, "estimated_unreported_tokens": 0,
                    "reserved_tokens": 0, "accounted_tokens": tokens,
                })

    def test_unreported_usage_remains_estimated_and_blocks_retry_budget(self):
        run_id, owner = self.register(workflow(limits={"max_total_tokens": 150}))
        attempt = self.claimed(run_id, owner)
        self.store.settle_usage(attempt["id"], owner, reported_complete=True)
        self.store.finish_attempt(attempt["id"], owner, False)
        self.assertEqual(self.store.get_run(run_id)["estimated_tokens"], 100)
        self.assertEqual(self.store.get_run(run_id)["used_tokens"], 0)
        self.assertEqual(self.store.claim(run_id, "work", owner), (None, "budget"))

    def test_interrupted_partial_usage_is_settled_once_and_workspaces_survive(self):
        run_id, owner = self.register()
        attempt = self.claimed(run_id, owner)
        workspace = self.root / "retained-worker"
        workspace.mkdir()
        artifact = workspace / "unfinished.txt"
        artifact.write_text("valuable unfinished work", encoding="utf-8")
        self.store.attach_workspace(attempt["id"], owner, workspace, BASE_HEAD)
        self.store.process_started(run_id, owner, 12345, "fixture-process-start", attempt["id"])
        self.store.record_usage(attempt["id"], owner, "partial", 40)
        self.store.acquire_owner(run_id, "recovery-owner", os.getpid(), "replacement")
        self.store.adopt_attempt(attempt["id"], "recovery-owner")
        self.store.recover_interrupted(attempt["id"], "recovery-owner")
        before = self.store.status(run_id)
        self.assertEqual(before["usage"], {"observed_tokens": 40, "estimated_unreported_tokens": 60,
                                         "reserved_tokens": 0, "accounted_tokens": 100})
        self.assertEqual(before["attempts"][0]["status"], "interrupted")
        self.assertIsNone(before["attempts"][0]["pid"])
        self.assertEqual(before["tasks"][0]["status"], "pending")
        self.assertEqual(before["attempts"][0]["workspace"], str(workspace))
        self.assertEqual(artifact.read_text(encoding="utf-8"), "valuable unfinished work")
        with self.assertRaises(LeaseLost):
            self.store.recover_interrupted(attempt["id"], "recovery-owner")
        self.assertEqual(self.store.status(run_id), before)

    def test_usage_above_estimate_is_counted_without_negative_reservations(self):
        run_id, owner = self.register(workflow(limits={"max_total_tokens": 120}))
        attempt = self.claimed(run_id, owner)
        self.store.record_usage(attempt["id"], owner, "expensive", 150)
        self.assertEqual(self.store.get_run(run_id)["reserved_tokens"], 0)
        self.assertEqual(self.store.stop_reason(run_id), "token_budget")
        self.store.finish_attempt(attempt["id"], owner, False)
        self.assertEqual(self.store.status(run_id)["usage"]["accounted_tokens"], 150)
        self.assertEqual(self.store.claim(run_id, "work", owner), (None, "budget"))

    def test_concurrent_duplicate_usage_event_is_accounted_once(self):
        run_id, owner = self.register()
        attempt = self.claimed(run_id, owner)
        barrier = threading.Barrier(3)

        def record(store):
            barrier.wait(timeout=5)
            store.record_usage(attempt["id"], owner, "same-event", 60)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(record, store) for store in (self.store, Store(self.state_dir))]
            barrier.wait(timeout=5)
            for future in futures:
                future.result(timeout=10)
        self.assertEqual(self.store.get_run(run_id)["used_tokens"], 60)
        self.assertEqual(self.store.get_run(run_id)["reserved_tokens"], 40)

    def test_invalid_or_late_usage_cannot_change_settled_accounting(self):
        run_id, owner = self.register()
        attempt = self.claimed(run_id, owner)
        for tokens in (-1, True, 1.0, "1", 10**12 + 1):
            with self.subTest(tokens=tokens), self.assertRaises(ValueError):
                self.store.record_usage(attempt["id"], owner, "invalid", tokens)
        self.store.record_usage(attempt["id"], owner, "valid", 25)
        self.store.settle_usage(attempt["id"], owner, reported_complete=True)
        before = self.store.status(run_id)["usage"]
        with self.assertRaises(LeaseLost):
            self.store.record_usage(attempt["id"], owner, "late", 25)
        self.assertEqual(self.store.status(run_id)["usage"], before)

    def test_command_backend_has_no_model_reservation_but_explicit_usage_is_observed(self):
        run_id, owner = self.register(workflow(backend="command"))
        attempt = self.claimed(run_id, owner)
        self.assertEqual(attempt["reservation"], 0)
        self.store.record_usage(attempt["id"], owner, "fixture-event", 12)
        self.store.finish_attempt(attempt["id"], owner, False)
        self.assertEqual(self.store.status(run_id)["usage"], {
            "observed_tokens": 12, "estimated_unreported_tokens": 0,
            "reserved_tokens": 0, "accounted_tokens": 12,
        })


class AcceptanceTests(StorageCase):
    def test_final_process_identity_must_be_cleared_before_acceptance(self):
        run_id, owner = self.register()
        self.complete(run_id, owner)
        self.receipts(run_id, owner)
        self.store.process_started(run_id, owner, 12345, "final-check-process")
        with self.assertRaises(RuntimeError):
            self.store.finish_run(run_id, owner, "accepted", final_head=FINAL_HEAD)
        self.assertEqual(self.store.get_run(run_id)["process_pid"], 12345)
        self.assertEqual(self.store.get_run(run_id)["status"], "running")
        self.store.process_finished(run_id, owner)
        self.store.finish_run(run_id, owner, "accepted", final_head=FINAL_HEAD)
        self.assertEqual(self.store.get_run(run_id)["status"], "accepted")

    def test_configured_final_receipts_accept_and_terminal_owner_is_fenced(self):
        definition = workflow(checks=[{"argv": ["python", "tests.py", "--unit"]},
                                      {"argv": ["python", "tests.py", "--integration"]}])
        run_id, owner = self.register(definition)
        self.complete(run_id, owner)
        self.receipts(run_id, owner)
        self.store.finish_run(run_id, owner, "accepted", final_head=FINAL_HEAD)
        result = Store(self.state_dir).status(run_id)
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(result["final_head"], FINAL_HEAD)
        self.assertEqual(len(result["checks"]), 2)
        with self.assertRaises(LeaseLost):
            self.store.heartbeat(run_id, owner)
        self.assertFalse(self.store.acquire_owner(run_id, "new-owner", os.getpid(), "new-start"))

    def test_worker_completion_cannot_replace_final_receipts(self):
        run_id, owner = self.register()
        self.complete(run_id, owner)
        with self.assertRaisesRegex(RuntimeError, "receipts"):
            self.store.finish_run(run_id, owner, "accepted", final_head=FINAL_HEAD)
        self.receipts(run_id, owner, scope="task")
        with self.assertRaisesRegex(RuntimeError, "receipts"):
            self.store.finish_run(run_id, owner, "accepted", final_head=FINAL_HEAD)
        self.assertEqual(self.store.status(run_id)["status"], "running")

    def test_final_receipts_cannot_replace_unfinished_tasks(self):
        run_id, owner = self.register()
        self.receipts(run_id, owner)
        with self.assertRaises(RuntimeError):
            self.store.finish_run(run_id, owner, "accepted", final_head=FINAL_HEAD)
        self.assertEqual(self.store.tasks(run_id)[0]["status"], "pending")

    def test_receipt_gate_requires_exact_argv_current_head_and_unchanged_source(self):
        cases = [
            ("stale_head", BASE_HEAD, None, passed_receipt()),
            ("extra_argument", FINAL_HEAD, ["python", "-m", "unittest", "-q", "--different"], passed_receipt()),
            ("different_command", FINAL_HEAD, ["true"], passed_receipt()),
            ("failed", FINAL_HEAD, None, passed_receipt(passed=False)),
            ("nonzero", FINAL_HEAD, None, passed_receipt(returncode=1)),
            ("timeout", FINAL_HEAD, None, passed_receipt(timed_out=True)),
            ("cancelled", FINAL_HEAD, None, passed_receipt(cancelled=True)),
            ("output_limit", FINAL_HEAD, None, passed_receipt(output_limit=True)),
            ("mutated_source", FINAL_HEAD, None, passed_receipt(source_unchanged=False)),
            ("unproven_source", FINAL_HEAD, None, {"passed": True, "returncode": 0}),
            ("truthy_passed", FINAL_HEAD, None, passed_receipt(passed=1)),
        ]
        for name, head, command, result in cases:
            with self.subTest(case=name):
                run_id, owner = self.register()
                self.complete(run_id, owner)
                expected = self.store.get_run(run_id)["definition"]["checks"][0]["argv"]
                self.store.record_check(run_id, owner, "final", head, command or expected, result)
                with self.assertRaises(RuntimeError):
                    self.store.finish_run(run_id, owner, "accepted", final_head=FINAL_HEAD)
                self.assertEqual(self.store.status(run_id)["status"], "running")

    def test_all_configured_checks_are_required_and_latest_failed_receipt_supersedes_pass(self):
        definition = workflow(checks=[{"argv": ["python", "one.py"]}, {"argv": ["python", "two.py"]}])
        run_id, owner = self.register(definition)
        self.complete(run_id, owner)
        first, second = definition["checks"]
        self.store.record_check(run_id, owner, "final", FINAL_HEAD, first["argv"], passed_receipt())
        with self.assertRaises(RuntimeError):
            self.store.finish_run(run_id, owner, "accepted", final_head=FINAL_HEAD)
        self.store.record_check(run_id, owner, "final", FINAL_HEAD, second["argv"], passed_receipt())
        self.store.record_check(run_id, owner, "final", FINAL_HEAD, first["argv"], passed_receipt())
        self.store.record_check(run_id, owner, "final", FINAL_HEAD, second["argv"], passed_receipt(returncode=2, passed=False))
        with self.assertRaises(RuntimeError):
            self.store.finish_run(run_id, owner, "accepted", final_head=FINAL_HEAD)
        self.receipts(run_id, owner)
        self.store.finish_run(run_id, owner, "accepted", final_head=FINAL_HEAD)
        self.assertEqual(self.store.get_run(run_id)["status"], "accepted")

    def test_cancellation_between_receipt_and_acceptance_wins_transactionally(self):
        run_id, owner = self.register()
        self.complete(run_id, owner)
        self.receipts(run_id, owner)
        Store(self.state_dir).request_cancel(run_id)
        with self.assertRaises(RunStopped) as stopped:
            self.store.finish_run(run_id, owner, "accepted", final_head=FINAL_HEAD)
        self.assertEqual(stopped.exception.reason, "cancelled")
        self.assertEqual(self.store.get_run(run_id)["status"], "running")
        self.store.finish_run(run_id, owner, "cancelled")

    def test_deadline_expiring_after_receipts_cannot_accept(self):
        with patch("jarvis_orchestrator.storage.time.time", return_value=1000):
            run_id, owner = self.register()
            self.complete(run_id, owner)
            self.receipts(run_id, owner)
        with patch("jarvis_orchestrator.storage.time.time", return_value=1060):
            with self.assertRaises(RunStopped) as stopped:
                self.store.finish_run(run_id, owner, "accepted", final_head=FINAL_HEAD)
        self.assertEqual(stopped.exception.reason, "deadline")

    def test_observed_usage_over_budget_cannot_be_accepted_with_passing_receipts(self):
        run_id, owner = self.register(workflow(limits={"max_total_tokens": 100}))
        attempt = self.claimed(run_id, owner)
        self.store.record_usage(attempt["id"], owner, "overrun", 101)
        self.store.settle_usage(attempt["id"], owner, reported_complete=True)
        self.store.prepare_result(attempt["id"], owner, "verified")
        self.store.finish_attempt(attempt["id"], owner, True)
        self.receipts(run_id, owner)
        with self.assertRaises(RunStopped) as stopped:
            self.store.finish_run(run_id, owner, "accepted", final_head=FINAL_HEAD)
        self.assertEqual(stopped.exception.reason, "token_budget")


class CancellationAndLockTests(StorageCase):
    def test_queued_cancellation_survives_first_acquisition_and_prevents_claim(self):
        run_id, owner = self.register(acquire=False)
        self.store.request_cancel(run_id)
        self.store.acquire_owner(run_id, owner, os.getpid(), "start")
        self.assertEqual(self.store.stop_reason(run_id), "cancelled")
        self.assertEqual(self.store.claim(run_id, "work", owner), (None, "not_ready"))
        self.assertEqual(self.store.get_run(run_id)["attempt_count"], 0)

    def test_cancel_is_observed_by_other_connections_without_erasing_running_attempt(self):
        run_id, owner = self.register()
        attempt = self.claimed(run_id, owner)
        self.store.process_started(run_id, owner, 12345, "recorded-start", attempt["id"])
        Store(self.state_dir).request_cancel(run_id)
        self.assertEqual(self.store.stop_reason(run_id), "cancelled")
        active = self.store.attempts(run_id, active_only=True)
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["pid"], 12345)
        self.assertEqual(self.store.get_run(run_id)["reserved_tokens"], 100)
        self.store.process_finished(run_id, owner, attempt["id"])
        self.store.finish_attempt(attempt["id"], owner, False, error="cancelled after cleanup")
        self.store.finish_run(run_id, owner, "cancelled")
        self.assertEqual(self.store.get_run(run_id)["estimated_tokens"], 100)

    def test_only_explicit_resume_of_terminal_cancelled_run_clears_request(self):
        run_id, owner = self.register()
        self.store.request_cancel(run_id)
        self.store.finish_run(run_id, owner, "cancelled")
        previous = self.store.get_run(run_id)
        self.store.acquire_owner(run_id, "ordinary-start", os.getpid(), "ordinary")
        self.assertEqual(self.store.stop_reason(run_id), "cancelled")
        self.store.finish_run(run_id, "ordinary-start", "cancelled")
        self.store.acquire_owner(run_id, "explicit-resume", os.getpid(), "resumed", resume_cancelled=True)
        resumed = self.store.get_run(run_id)
        self.assertFalse(resumed["cancel_requested"])
        self.assertEqual(resumed["deadline"], previous["deadline"])
        self.assertEqual(resumed["started"], previous["started"])
        self.claimed(run_id, "explicit-resume")

    def test_resume_flag_cannot_clear_cancellation_of_still_queued_or_running_run(self):
        for acquire in (False, True):
            with self.subTest(acquire=acquire):
                run_id, _ = self.register(acquire=acquire)
                self.store.request_cancel(run_id)
                self.store.acquire_owner(run_id, "resumer", os.getpid(), "resumed", resume_cancelled=True)
                self.assertEqual(self.store.stop_reason(run_id), "cancelled")

    def test_cancel_of_accepted_run_does_not_change_terminal_result(self):
        run_id, owner = self.register()
        self.complete(run_id, owner)
        self.receipts(run_id, owner)
        self.store.finish_run(run_id, owner, "accepted", final_head=FINAL_HEAD)
        result = self.store.request_cancel(run_id)
        self.assertEqual(result["status"], "accepted")
        self.assertFalse(result["cancel_requested"])
        self.assertFalse(self.store.acquire_owner(run_id, "resumer", os.getpid(), "resumed", resume_cancelled=True))

    def test_run_lock_excludes_another_process_and_releases_on_normal_exit(self):
        run_id, _ = self.register(acquire=False)
        other_id, _ = self.register(acquire=False)
        code = """import sys
from jarvis_orchestrator.storage import Store, LockedRun
try:
    with Store(sys.argv[1]).run_lock(sys.argv[2]):
        print('acquired')
except LockedRun:
    print('locked')
    sys.exit(3)
"""

        def contend(identifier):
            return subprocess.run([sys.executable, "-c", code, str(self.state_dir), identifier],
                                  cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=10)

        with self.store.run_lock(run_id):
            blocked = contend(run_id)
            self.assertEqual(blocked.returncode, 3, blocked.stderr)
            self.assertEqual(blocked.stdout.strip(), "locked")
            independent = contend(other_id)
            self.assertEqual(independent.returncode, 0, independent.stderr)
        released = contend(run_id)
        self.assertEqual(released.returncode, 0, released.stderr)
        self.assertEqual(released.stdout.strip(), "acquired")

    def test_run_lock_is_released_when_coordinator_process_dies(self):
        run_id, _ = self.register(acquire=False)
        ready = self.root / "lock-holder-ready"
        code = """import sys
from pathlib import Path
from jarvis_orchestrator.storage import Store
with Store(sys.argv[1]).run_lock(sys.argv[2]):
    print('ready',flush=True)
    Path(sys.argv[3]).touch()
    sys.stdin.read(1)
"""
        child = subprocess.Popen([sys.executable, "-c", code, str(self.state_dir), run_id, str(ready)],
                                 cwd=PROJECT_ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 5
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(ready.exists(), "Coordinator fixture did not acquire its lock")
            self.assertEqual(child.stdout.readline().strip(), "ready")
            with self.assertRaises(LockedRun):
                with self.store.run_lock(run_id):
                    self.fail("Second coordinator entered a held lock")
            child.kill()
            child.wait(timeout=5)
            with self.store.run_lock(run_id):
                self.assertEqual(self.store.get_run(run_id)["status"], "queued")
        finally:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=5)


if __name__ == "__main__":
    unittest.main()
