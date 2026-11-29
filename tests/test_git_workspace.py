from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor

from jarvis_orchestrator.git_workspace import (
    GitError, assert_clean, create_integration, create_task_workspace,
    current_head, export_patch, inspect_repository, integrate_commit, integration_contains,
    integration_result, snapshot_changes,
    validate_workspace,
)


def git(path: Path, *args: str, data: bytes | None = None) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    return subprocess.run(["git", "-C", str(path), "-c", "user.name=Fixture",
                           "-c", "user.email=fixture@example.invalid", *args],
                          input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          env=env, check=True).stdout


class WorkspaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="jarvis-git-test-")
        self.root = Path(self.temp.name)
        self.repo = self.make_repo(self.root / "a" / "game")
        self.state = self.root / "state"
        self.info = inspect_repository(self.repo)
        self.base = self.info["head"]

    def tearDown(self) -> None:
        self.temp.cleanup()

    def make_repo(self, path: Path) -> Path:
        path.mkdir(parents=True)
        git(path, "init", "-q", "-b", "main")
        (path / "tracked.txt").write_text("baseline\n")
        (path / "deleted.txt").write_text("delete me\n")
        (path / "partial.txt").write_text("baseline\n")
        git(path, "add", "--all")
        git(path, "commit", "-qm", "baseline")
        return path

    def task(self, name: str = "implement", attempt: str = "attempt-one", base: str | None = None) -> Path:
        result = create_task_workspace(self.info, self.state, "run-one", name, attempt, base or self.base)
        return Path(result["path"])

    def snapshot(self, path: Path, base: str | None = None) -> dict:
        return snapshot_changes(path, base or self.base, path.parent / "artifacts")

    def test_inspection_requires_clean_source_and_uses_full_identity(self):
        self.assertEqual(self.info["root"], str(self.repo.resolve()))
        self.assertEqual(len(self.info["identity"]), 64)
        (self.repo / "new.txt").write_text("keep me")
        with self.assertRaises(GitError):
            inspect_repository(self.repo)
        self.assertEqual(inspect_repository(self.repo, clean=False)["head"], self.base)
        with self.assertRaises(GitError):
            create_integration(self.info, self.state, "run-one", self.base)
        self.assertEqual((self.repo / "new.txt").read_text(), "keep me")

    def test_validate_workspace_binds_record_to_run_kind_base_and_attempt(self):
        task = self.task()
        expected = dict(run_id="run-one", kind="task", base_sha=self.base, attempt_id="attempt-one")
        record = validate_workspace(task, **expected)
        self.assertEqual(record["head"], self.base)
        self.assertEqual(record["path"], str(task))
        (task / "new.txt").write_text("new state")
        result = self.snapshot(task)
        self.assertEqual(validate_workspace(task, **expected)["head"], result["commit"])
        (task / "dirty.txt").write_text("preserved")
        for mismatch in ({"run_id": "another-run"}, {"kind": "integration"},
                         {"kind": "candidate"}, {"base_sha": result["commit"]},
                         {"attempt_id": "another-attempt"}):
            with self.subTest(mismatch=mismatch), self.assertRaises(GitError):
                validate_workspace(task, **(expected | mismatch))
        self.assertEqual((task / "dirty.txt").read_text(), "preserved")
        integration = create_integration(self.info, self.state, "run-one", self.base)
        checked = validate_workspace(integration["path"], run_id="run-one", kind="integration", base_sha=self.base)
        self.assertEqual(checked["branch"], integration["branch"])

    def test_identical_task_attempt_and_repository_basename_never_reuse(self):
        first = self.task()
        (first / "tracked.txt").write_text("uncommitted agent A")
        (first / "new.txt").write_text("new agent A data")
        second = self.task()
        self.assertNotEqual(first, second)
        self.assertEqual((second / "tracked.txt").read_text(), "baseline\n")
        self.assertFalse((second / "new.txt").exists())
        other = self.make_repo(self.root / "b" / "game")
        other_info = inspect_repository(other)
        third = create_task_workspace(other_info, self.state, "run-one", "implement", "attempt-one", other_info["head"])
        self.assertNotEqual(self.info["identity"], third["identity"])
        self.assertNotEqual(str(first), third["path"])
        self.assertEqual((first / "tracked.txt").read_text(), "uncommitted agent A")
        self.assertEqual((first / "new.txt").read_text(), "new agent A data")
        self.assertEqual(current_head(self.repo), self.base)
        assert_clean(self.repo)

    def test_windows_compact_layout_preserves_full_long_identities_and_integration(self):
        from jarvis_orchestrator import git_workspace as module
        run_id, task_id, attempt_id = "r" * 128, "t" * 128, "a" * 128
        config_before = (self.repo / ".git" / "config").read_bytes()
        with patch.object(module, "_WINDOWS", True):
            primary = Path(create_integration(self.info, self.state, run_id, self.base)["path"])
            task = Path(create_task_workspace(self.info, self.state, run_id, task_id,
                                              attempt_id, self.base)["path"])
            other = Path(create_task_workspace(self.info, self.state, run_id, task_id,
                                               attempt_id, self.base)["path"])
            self.assertEqual(len({primary, task, other}), 3)
            for path in (primary, task, other):
                relative = path.relative_to(self.state.resolve())
                self.assertEqual(len(relative.parts), 3)
                self.assertEqual(relative.parts[0], "workspaces")
                self.assertRegex(relative.parts[1], r"^[0-9a-f]{32}$")
                self.assertEqual(relative.parts[2], "checkout")
                self.assertLess(len(str(path)), len(str(self.state.resolve())) + 60)
            record = validate_workspace(task, run_id=run_id, kind="task",
                                        base_sha=self.base, attempt_id=attempt_id)
            self.assertEqual(record["task_id"], task_id)
            self.assertEqual(record["identity"], self.info["identity"])
            self.assertEqual(record["common_dir"], self.info["common_dir"])
            (task / "new.txt").write_text("full identity, compact path")
            snapshot = self.snapshot(task)
            integrated = integrate_commit(primary, snapshot["commit"], self.base)
            self.assertEqual(integration_result(primary, snapshot["commit"],
                                                expected_previous=self.base,
                                                base_sha=self.base), integrated)
            self.assertEqual((primary / "new.txt").read_text(), "full identity, compact path")
            self.assertFalse((other / "new.txt").exists())
            self.assertEqual(current_head(self.repo), self.base)
            self.assertEqual(module._text(self.repo, ["config", "--get", "core.longpaths"]), "true")
        self.assertEqual((self.repo / ".git" / "config").read_bytes(), config_before)

    def test_windows_layout_change_recovers_existing_full_identity_receipts(self):
        from jarvis_orchestrator import git_workspace as module
        # Keep this deliberately old-format root short enough for native Git
        # for Windows; the regression is recovery, not creation of an invalid
        # legacy path beyond Git's own GIT_DIR limit.
        with tempfile.TemporaryDirectory(prefix="j-") as directory:
            state = Path(directory) / "s"
            with patch.object(module, "_WINDOWS", False):
                legacy = Path(create_task_workspace(self.info, state, "r", "t", "a", self.base)["path"])
            self.assertIn(self.info["identity"], legacy.parts)
            (legacy / "recovered.txt").write_text("preserved legacy result")
            with patch.object(module, "_WINDOWS", True):
                record = validate_workspace(legacy, run_id="r", kind="task",
                                            base_sha=self.base, attempt_id="a")
                self.assertEqual(record["path"], str(legacy))
                snapshot = self.snapshot(legacy)
                primary = Path(create_integration(self.info, state, "r", self.base)["path"])
                self.assertNotIn(self.info["identity"], primary.parts)
                integrate_commit(primary, snapshot["commit"], self.base)
                self.assertTrue(integration_contains(primary, snapshot["commit"], base_sha=self.base))
                self.assertEqual((primary / "recovered.txt").read_text(), "preserved legacy result")
                self.assertEqual((legacy / "recovered.txt").read_text(), "preserved legacy result")

    def test_snapshot_preserves_staged_unstaged_binary_new_and_deleted(self):
        task = self.task()
        (task / "tracked.txt").write_text("staged change\n")
        (task / "deleted.txt").unlink()
        (task / "new-staged.txt").write_text("staged addition\n")
        (task / "partial.txt").write_text("staged partial\n")
        git(task, "add", "--all")
        (task / "partial.txt").write_text("final unstaged partial\n")
        (task / "untracked.bin").write_bytes(bytes(range(256)) * 3)
        result = self.snapshot(task)
        self.assertTrue(result["changed"])
        self.assertEqual(result["commit"], current_head(task))
        assert_clean(task)
        self.assertIn(b"GIT binary patch", Path(result["patch"]).read_bytes())
        destination = self.task("restore", "restore-one")
        git(destination, "apply", "--index", result["patch"])
        self.assertEqual((destination / "partial.txt").read_text(), "final unstaged partial\n")
        self.assertEqual((destination / "tracked.txt").read_text(), "staged change\n")
        self.assertFalse((destination / "deleted.txt").exists())
        self.assertEqual((destination / "new-staged.txt").read_text(), "staged addition\n")
        self.assertEqual((destination / "untracked.bin").read_bytes(), bytes(range(256)) * 3)
        assert_clean(self.repo)

    def test_snapshot_includes_preexisting_worker_commits_and_noop(self):
        task = self.task()
        (task / "first.txt").write_text("first commit")
        git(task, "add", "--all")
        git(task, "commit", "-qm", "worker first")
        (task / "second.txt").write_text("second commit")
        git(task, "add", "--all")
        git(task, "commit", "-qm", "worker second")
        result = self.snapshot(task)
        self.assertTrue(result["changed"])
        self.assertIn(b"first.txt", Path(result["patch"]).read_bytes())
        self.assertIn(b"second.txt", Path(result["patch"]).read_bytes())
        unchanged = self.snapshot(self.task("unchanged"))
        self.assertFalse(unchanged["changed"])
        self.assertEqual(Path(unchanged["patch"]).read_bytes(), b"")

    def test_parallel_deltas_and_dependency_workspace_see_integrated_files(self):
        integration = create_integration(self.info, self.state, "run-one", self.base)
        primary = Path(integration["path"])
        first, second = self.task("first"), self.task("second")
        (first / "A.txt").write_text("artifact A")
        (second / "B.txt").write_text("artifact B")
        a, b = self.snapshot(first), self.snapshot(second)
        a_head = integrate_commit(primary, a["commit"], self.base)
        self.assertEqual(a_head, a["commit"])
        combined = integrate_commit(primary, b["commit"], self.base)
        self.assertNotEqual(combined, b["commit"])
        self.assertEqual((primary / "A.txt").read_text(), "artifact A")
        self.assertEqual((primary / "B.txt").read_text(), "artifact B")
        dependent = self.task("dependent", base=combined)
        self.assertTrue((dependent / "A.txt").exists())
        self.assertTrue((dependent / "B.txt").exists())
        self.assertFalse((self.repo / "A.txt").exists())
        self.assertFalse((self.repo / "B.txt").exists())
        self.assertEqual(current_head(self.repo), self.base)
        assert_clean(self.repo)
        assert_clean(primary)

    def test_conflict_preserves_both_workers_and_original_integration(self):
        primary = Path(create_integration(self.info, self.state, "run-one", self.base)["path"])
        first, second = self.task("first"), self.task("second")
        (first / "tracked.txt").write_text("result A\n")
        (second / "tracked.txt").write_text("result B\n")
        a, b = self.snapshot(first), self.snapshot(second)
        before = integrate_commit(primary, a["commit"], self.base)
        with self.assertRaisesRegex(GitError, "Integration conflict.*preserved"):
            integrate_commit(primary, b["commit"], self.base)
        self.assertEqual(current_head(primary), before)
        self.assertEqual((primary / "tracked.txt").read_text(), "result A\n")
        assert_clean(primary)
        self.assertEqual((second / "tracked.txt").read_text(), "result B\n")
        self.assertTrue(Path(b["patch"]).is_file())
        conflicts = [json.loads(p.read_text()) for p in self.state.rglob("ownership.json")
                     if json.loads(p.read_text()).get("status") == "conflict"]
        self.assertEqual(len(conflicts), 1)
        self.assertIn("<<<<<<<", (Path(conflicts[0]["path"]) / "tracked.txt").read_text())
        assert_clean(self.repo)

    def test_dirty_integration_is_rejected_without_losing_edits(self):
        primary = Path(create_integration(self.info, self.state, "run-one", self.base)["path"])
        task = self.task()
        (task / "tracked.txt").write_text("worker\n")
        snapshot = self.snapshot(task)
        (primary / "tracked.txt").write_text("external edit\n")
        with self.assertRaisesRegex(GitError, "not clean"):
            integrate_commit(primary, snapshot["commit"], self.base)
        self.assertEqual((primary / "tracked.txt").read_text(), "external edit\n")
        self.assertEqual(current_head(primary), self.base)

    def test_snapshot_preserves_unresolved_merge_index_and_conflict_files(self):
        first, second = self.task("first"), self.task("second")
        (first / "tracked.txt").write_text("result A\n")
        (second / "tracked.txt").write_text("result B\n")
        a, b = self.snapshot(first), self.snapshot(second)
        with self.assertRaises(subprocess.CalledProcessError):
            git(first, "merge", "--no-edit", b["commit"])
        stages = git(first, "ls-files", "--unmerged", "-z")
        conflict = (first / "tracked.txt").read_bytes()
        self.assertTrue(stages)
        self.assertIn(b"<<<<<<<", conflict)
        with self.assertRaisesRegex(GitError, "Unresolved merge index"):
            self.snapshot(first)
        self.assertEqual(git(first, "ls-files", "--unmerged", "-z"), stages)
        self.assertEqual((first / "tracked.txt").read_bytes(), conflict)
        self.assertEqual(current_head(first), a["commit"])
        self.assertEqual(git(first, "rev-parse", "MERGE_HEAD").decode().strip(), b["commit"])

    def test_divergent_integration_is_idempotent_by_durable_receipt(self):
        primary = Path(create_integration(self.info, self.state, "run-one", self.base)["path"])
        first, second = self.task("first"), self.task("second")
        (first / "A.txt").write_text("A")
        (second / "B.txt").write_text("B")
        a, b = self.snapshot(first), self.snapshot(second)
        self.assertFalse(integration_contains(primary, b["commit"]))
        integrate_commit(primary, a["commit"], self.base)
        combined = integrate_commit(primary, b["commit"], self.base)
        self.assertTrue(integration_contains(primary, a["commit"]))
        self.assertTrue(integration_contains(primary, b["commit"]))
        self.assertEqual(integrate_commit(primary, b["commit"], self.base), combined)
        self.assertEqual(current_head(primary), combined)
        self.assertEqual(git(primary, "rev-list", "--count", "HEAD").strip(), b"3")

    def test_receipt_recovers_after_merge_before_final_metadata_write(self):
        from jarvis_orchestrator import git_workspace as module
        primary = Path(create_integration(self.info, self.state, "run-one", self.base)["path"])
        a_path, b_path = self.task("first"), self.task("second")
        (a_path / "A.txt").write_text("A")
        (b_path / "B.txt").write_text("B")
        a, b = self.snapshot(a_path), self.snapshot(b_path)
        integrate_commit(primary, a["commit"], self.base)
        original = module._write_record

        def fail_final_record(parent, record):
            if parent == primary.parent and record.get("status") == "integrated":
                raise OSError("simulated death after Git branch update")
            return original(parent, record)

        with patch.object(module, "_write_record", side_effect=fail_final_record):
            with self.assertRaisesRegex(OSError, "simulated death"):
                integrate_commit(primary, b["commit"], self.base)
        combined = current_head(primary)
        self.assertTrue(integration_contains(primary, b["commit"]))
        self.assertEqual(integrate_commit(primary, b["commit"], self.base), combined)
        self.assertEqual((primary / "B.txt").read_text(), "B")

    def test_prepared_receipt_without_branch_update_is_not_completion(self):
        from jarvis_orchestrator import git_workspace as module
        primary = Path(create_integration(self.info, self.state, "run-one", self.base)["path"])
        task = self.task()
        (task / "A.txt").write_text("A")
        snapshot = self.snapshot(task)
        original = module._git

        def fail_merge(cwd, args, **kwargs):
            if Path(cwd) == primary and args[:2] == ["merge", "--ff-only"]:
                raise GitError("simulated death before branch update")
            return original(cwd, args, **kwargs)

        with patch.object(module, "_git", side_effect=fail_merge):
            with self.assertRaisesRegex(GitError, "simulated death"):
                integrate_commit(primary, snapshot["commit"], self.base)
        self.assertEqual(current_head(primary), self.base)
        self.assertFalse(integration_contains(primary, snapshot["commit"]))
        self.assertEqual(integrate_commit(primary, snapshot["commit"], self.base), snapshot["commit"])

    def test_concurrent_integrations_serialize_without_overwriting(self):
        primary = Path(create_integration(self.info, self.state, "run-one", self.base)["path"])
        first, second = self.task("first"), self.task("second")
        (first / "A.txt").write_text("A")
        (second / "B.txt").write_text("B")
        a, b = self.snapshot(first), self.snapshot(second)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(integrate_commit, primary, item["commit"], self.base) for item in (a, b)]
            for future in futures:
                future.result(timeout=10)
        self.assertEqual((primary / "A.txt").read_text(), "A")
        self.assertEqual((primary / "B.txt").read_text(), "B")
        self.assertTrue(integration_contains(primary, a["commit"]))
        self.assertTrue(integration_contains(primary, b["commit"]))
        assert_clean(primary)

    def test_strict_integration_result_rejects_external_descendant_and_wrong_previous(self):
        primary = Path(create_integration(self.info, self.state, "run-one", self.base)["path"])
        first, second = self.task("first"), self.task("second")
        (first / "A.txt").write_text("A")
        (second / "B.txt").write_text("B")
        a, b = self.snapshot(first), self.snapshot(second)
        # An ancestor alone is not a recovery receipt, including the no-op base.
        self.assertTrue(integration_contains(primary, self.base))
        self.assertIsNone(integration_result(primary, self.base, expected_previous=self.base))
        self.assertIsNone(integration_result(primary, a["commit"], expected_previous=self.base))
        first_head = integrate_commit(primary, a["commit"], self.base)
        combined = integrate_commit(primary, b["commit"], self.base)
        self.assertEqual(integration_result(primary, b["commit"], expected_previous=first_head), combined)
        self.assertIsNone(integration_result(primary, b["commit"], expected_previous=self.base))
        receipt = json.loads((primary.parent / "receipts" / (b["commit"] + "-" + self.base + ".json")).read_text())
        self.assertEqual(receipt["previous_head"], first_head)
        (primary / "external.txt").write_text("outside the recorded integration")
        git(primary, "add", "--all")
        git(primary, "commit", "-qm", "external mutation")
        self.assertTrue(integration_contains(primary, b["commit"]))
        self.assertIsNone(integration_result(primary, b["commit"], expected_previous=first_head))
        self.assertIsNone(integration_result(primary, b["commit"]))

    def test_snapshots_do_not_execute_repository_commit_hooks(self):
        marker = self.root / "hook-executed"
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        hook.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 1\n")
        hook.chmod(0o700)
        task = self.task()
        (task / "A.txt").write_text("A")
        result = self.snapshot(task)
        self.assertTrue(result["changed"])
        self.assertFalse(marker.exists())

    def test_unsafe_ids_refs_state_location_and_identity_are_rejected(self):
        with self.assertRaises(GitError):
            create_task_workspace(self.info, self.state, "../outside", "task", "attempt", self.base)
        with self.assertRaises(GitError):
            create_task_workspace(self.info, self.state, "run", "task", "attempt", "HEAD")
        with self.assertRaises(GitError):
            create_task_workspace(self.info, self.repo / "runtime", "run", "task", "attempt", self.base)
        bad = {**self.info, "identity": "different"}
        with self.assertRaises(GitError):
            inspect_repository(bad)

    def test_snapshot_rejects_wrong_branch_and_base_without_touching_files(self):
        task = self.task()
        (task / "keep.txt").write_text("keep this")
        git(task, "checkout", "-b", "foreign-owner")
        with self.assertRaisesRegex(GitError, "ownership changed"):
            self.snapshot(task)
        self.assertEqual((task / "keep.txt").read_text(), "keep this")
        task2 = self.task("wrongbase")
        (task2 / "commit.txt").write_text("new baseline")
        git(task2, "add", "--all")
        git(task2, "commit", "-qm", "second base")
        with self.assertRaisesRegex(GitError, "recorded base"):
            self.snapshot(task2, current_head(task2))

    def test_inherited_git_environment_cannot_redirect_operations(self):
        other = self.make_repo(self.root / "other")
        with patch.dict(os.environ, {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other),
                                     "GIT_INDEX_FILE": str(other / "alternate-index")}):
            actual = inspect_repository(self.repo)
            self.assertEqual(actual["root"], str(self.repo.resolve()))
            self.assertEqual(actual["identity"], self.info["identity"])
            task = self.task()
            (task / "own.txt").write_text("own repo")
            self.snapshot(task)
        self.assertFalse((other / "own.txt").exists())
        self.assertFalse((other / "alternate-index").exists())
        assert_clean(other)

    def test_export_refuses_symlink_destination(self):
        target = self.root / "untouched.txt"
        target.write_text("keep")
        link = self.root / "output.patch"
        try:
            link.symlink_to(target)
        except OSError as error:
            if os.name == "nt" and getattr(error, "winerror", None) == 1314:
                self.skipTest("Creating symlinks requires Windows Developer Mode or privileges")
            raise
        with self.assertRaisesRegex(GitError, "symlink"):
            export_patch(self.repo, self.base, self.base, link)
        self.assertEqual(target.read_text(), "keep")


if __name__ == "__main__":
    unittest.main()
