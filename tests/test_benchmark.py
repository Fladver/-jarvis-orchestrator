from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

from jarvis_orchestrator.benchmark import compare_runs, prepare_comparison
from jarvis_orchestrator.models import normalize_definition
from jarvis_orchestrator.service import ProjectService
from jarvis_orchestrator.storage import Store


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="jarvis-benchmark-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = Store(self.root / "state")
        self.repository = {"root": str(self.root / "repo"), "common_dir": str(self.root / "repo" / ".git"),
                           "identity": "r" * 64, "head": "a" * 40}
        self.check = {"argv": [sys.executable, "-c", "raise SystemExit(0)"], "timeout_seconds": 10}

    def run_record(self, *, tasks=1, concurrency=1, observed=True, used=100, estimated=0, duration=10,
                   repository=None, checks=None, status="accepted"):
        # These are persisted fixture observations, never a paid model run.
        definition = normalize_definition({"name": "benchmark-fixture", "backend": {"kind": "codex"},
                                           "policy": {"sandbox": "workspace-write"},
                                           "limits": {"max_concurrency": concurrency},
                                           "tasks": [{"id": f"task-{index}", "prompt": "Same fixture goal", "write": True}
                                                     for index in range(tasks)],
                                           "checks": checks or [self.check]})
        run_id = self.store.create(definition, repository or self.repository)
        final_head = "f" * 40
        with self.store.transaction() as db:
            db.execute("UPDATE runs SET status=?,started=100,finished=?,final_head=?,used_tokens=?,estimated_tokens=?,attempt_count=? WHERE id=?",
                       (status, 100 + duration, final_head, used, estimated, tasks, run_id))
            for task in definition["tasks"]:
                db.execute("INSERT INTO attempts(id,run_id,task_id,ordinal,owner,status,usage_tokens,usage_seen,estimated_tokens,usage_settled,created,finished) "
                           "VALUES (?,?,?,1,'fixture','completed',?,?,?,1,100,?)",
                           (uuid.uuid4().hex, run_id, task["id"], used // tasks, int(observed), estimated // tasks, 100 + duration))
            for check in definition["checks"]:
                db.execute("INSERT INTO checks(run_id,scope,head,command,result,created) VALUES (?,'final',?,?,?,?)",
                           (run_id, final_head, json.dumps(check["argv"]),
                            json.dumps({"passed": True, "returncode": 0, "source_unchanged": True}), 100 + duration))
        return run_id

    def test_same_base_and_checks_compare_observed_values_without_prices_or_scores(self):
        baseline = self.run_record(used=1000, duration=20)
        jarvis = self.run_record(tasks=2, concurrency=2, used=1500, duration=12)
        result = compare_runs(self.store, baseline, jarvis)
        self.assertTrue(result["eligible"], result)
        self.assertEqual(result["baseline"]["observed_tokens"], 1000)
        self.assertEqual(result["difference_jarvis_minus_baseline"], {"duration_seconds": -8, "observed_tokens": 500})
        self.assertFalse(result["cost_known"])
        self.assertIsNone(result["quality_score"])
        self.assertIsNone(result["goal_alignment_verified"])
        self.assertTrue(any("same task" in warning for warning in result["warnings"]))

    def test_unreported_usage_remains_estimated_and_unknown_observation_is_not_zero(self):
        baseline = self.run_record()
        jarvis = self.run_record(observed=False, used=0, estimated=900)
        result = compare_runs(self.store, baseline, jarvis)
        self.assertTrue(result["eligible"])
        self.assertIsNone(result["jarvis"]["observed_tokens"])
        self.assertEqual(result["jarvis"]["estimated_unreported_tokens"], 900)
        self.assertFalse(result["jarvis"]["usage_reporting_complete"])
        self.assertIsNone(result["difference_jarvis_minus_baseline"]["observed_tokens"])

    def test_mismatched_repositories_bases_and_checks_are_ineligible(self):
        baseline = self.run_record()
        variants = [({"repository": self.repository | {"identity": "other"}}, "different repositories"),
                    ({"repository": self.repository | {"head": "b" * 40}}, "different Git commits"),
                    ({"checks": [{"argv": [sys.executable, "-c", "print('different check')"], "timeout_seconds": 10}]}, "verification commands"),
                    ({"checks": [self.check | {"timeout_seconds": 20}]}, "verification commands")]
        for options, message in variants:
            with self.subTest(options=options):
                result = compare_runs(self.store, baseline, self.run_record(**options))
                self.assertFalse(result["eligible"])
                self.assertTrue(any(message in reason for reason in result["reasons"]), result)
                self.assertIsNone(result["difference_jarvis_minus_baseline"]["duration_seconds"])

    def test_no_comparison_before_accepted_final_receipts(self):
        baseline = self.run_record()
        jarvis = self.run_record(status="failed")
        self.assertFalse(compare_runs(self.store, baseline, jarvis)["eligible"])
        with self.store.transaction() as db:
            db.execute("UPDATE runs SET status='accepted' WHERE id=?", (jarvis,))
            db.execute("UPDATE checks SET head=? WHERE run_id=?", ("old-unverified-head", jarvis))
        result = compare_runs(self.store, baseline, jarvis)
        self.assertFalse(result["eligible"])
        self.assertFalse(result["jarvis"]["final_checks_passed"])

    def test_reference_requires_one_codex_task_and_concurrency_one(self):
        jarvis = self.run_record(tasks=2, concurrency=2)
        for options in ({"tasks": 2}, {"concurrency": 2}):
            result = compare_runs(self.store, self.run_record(**options), jarvis)
            self.assertFalse(result["eligible"])
            self.assertTrue(any("one Codex task" in reason for reason in result["reasons"]))
        self.assertFalse(compare_runs(self.store, jarvis, jarvis)["eligible"])

    def test_comparison_preparation_is_idempotent_and_never_runs_models(self):
        repo = self.root / "project"
        repo.mkdir()
        (repo / "pyproject.toml").write_text('[project]\nname = "fixture"\nversion = "1.0.0"\n')
        (repo / "tests").mkdir()
        (repo / "tests" / "test_fixture.py").write_text("import unittest\nclass Fixture(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n")
        for arguments in (["init", "--quiet"], ["add", "."], ["commit", "--quiet", "-m", "fixture"]):
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                            "-c", "commit.gpgsign=false", "-c", "core.hooksPath=" + ("NUL" if sys.platform == "win32" else "/dev/null"),
                            *arguments], check=True, capture_output=True)
        service = ProjectService(self.store)
        project = service.enroll(repo)
        plan = service.prepare(project["id"], "Implement the entire requested fixture behavior")
        with patch("jarvis_orchestrator.engine.Engine.run") as execute:
            first = prepare_comparison(self.store, plan["id"])
            second = prepare_comparison(self.store, plan["id"])
        execute.assert_not_called()
        self.assertEqual(first, second)
        self.assertFalse(first["started"])
        baseline = self.store.get_run(first["baseline_run_id"])
        jarvis = self.store.get_run(first["jarvis_run_id"])
        self.assertEqual(baseline["status"], "queued")
        self.assertEqual(jarvis["status"], "queued")
        self.assertEqual(len(baseline["definition"]["tasks"]), 1)
        self.assertEqual(baseline["definition"]["limits"]["max_concurrency"], 1)
        self.assertEqual(baseline["definition"]["checks"], jarvis["definition"]["checks"])
        self.assertEqual(baseline["repository"]["head"], jarvis["repository"]["head"])
        self.assertEqual(baseline["definition"]["roles"], jarvis["definition"]["roles"])
        comparison = compare_runs(self.store, first["baseline_run_id"], first["jarvis_run_id"])
        self.assertFalse(comparison["eligible"], "Preparation must not manufacture completed measurements")
        self.assertTrue(comparison["goal_alignment_verified"])


if __name__ == "__main__":
    unittest.main()
