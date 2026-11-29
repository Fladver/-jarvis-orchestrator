from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import errno
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from jarvis_orchestrator import git_workspace as workspace


def git(path: Path, *args: str) -> bytes:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    return subprocess.run(
        ["git", "-C", str(path), "-c", "user.name=Audit fixture",
         "-c", "user.email=audit@example.invalid", *args],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
    ).stdout


class GitAuditTests(unittest.TestCase):
    """Data-loss and false-clean regressions use only disposable real repos."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="jarvis-git-audit-")
        self.root = Path(self.temp.name)
        self.repo = self.make_repo(self.root / "source")
        self.state = self.root / "state"
        self.info = workspace.inspect_repository(self.repo)
        self.base = self.info["head"]

    def tearDown(self) -> None:
        self.temp.cleanup()

    def make_repo(self, path: Path) -> Path:
        path.mkdir(parents=True)
        git(path, "init", "-q", "-b", "main")
        (path / "tracked.txt").write_text("baseline\n")
        (path / ".gitignore").write_text("ignored.txt\ncache/\n")
        git(path, "add", "--all")
        git(path, "commit", "-qm", "baseline")
        return path

    def task(self, name: str = "task", base: str | None = None) -> Path:
        return Path(workspace.create_task_workspace(
            self.info, self.state, "audit", name, "attempt", base or self.base,
        )["path"])

    def snapshot(self, task: Path, base: str | None = None) -> dict:
        return workspace.snapshot_changes(task, base or self.base, task.parent / "artifacts")

    def test_integration_preserves_ignored_file_that_worker_force_added(self):
        integration = Path(workspace.create_integration(
            self.info, self.state, "audit", self.base,
        )["path"])
        task = self.task()
        (task / "ignored.txt").write_text("incoming tracked file\n")
        git(task, "add", "--force", "ignored.txt")
        snapshot = self.snapshot(task)
        (integration / "ignored.txt").write_text("valuable local data\n")

        with self.assertRaises(workspace.GitError):
            workspace.integrate_commit(integration, snapshot["commit"], self.base)

        self.assertEqual((integration / "ignored.txt").read_text(), "valuable local data\n")
        self.assertEqual(workspace.current_head(integration), self.base)
        self.assertFalse(workspace.integration_contains(integration, snapshot["commit"]))
        self.assertEqual((task / "ignored.txt").read_text(), "incoming tracked file\n")

    def test_hidden_index_flags_cannot_produce_a_false_clean_snapshot(self):
        for flag in ("--assume-unchanged", "--skip-worktree"):
            with self.subTest(flag=flag):
                task = self.task()
                git(task, "update-index", flag, "tracked.txt")
                (task / "tracked.txt").write_text("unrecorded worker change\n")
                saved_flags = git(task, "ls-files", "-v", "-z")
                with self.assertRaisesRegex(workspace.GitError, "index|assume|skip"):
                    workspace.assert_clean(task)
                with self.assertRaisesRegex(workspace.GitError, "index|assume|skip"):
                    self.snapshot(task)
                self.assertEqual(workspace.current_head(task), self.base)
                self.assertEqual((task / "tracked.txt").read_text(), "unrecorded worker change\n")
                self.assertEqual(git(task, "ls-files", "-v", "-z"), saved_flags)

    def test_hidden_submodule_changes_cannot_produce_a_false_clean_snapshot(self):
        subrepo = self.make_repo(self.root / "submodule-source")
        task = self.task()
        git(task, "-c", "protocol.file.allow=always", "submodule", "add", "--quiet",
            str(subrepo), "nested")
        git(task, "commit", "-qm", "add nested repo")
        saved_head = workspace.current_head(task)
        git(task / "nested", "update-index", "--assume-unchanged", "tracked.txt")
        (task / "nested" / "tracked.txt").write_text("hidden nested change\n")
        with self.assertRaises(workspace.GitError):
            workspace.assert_clean(task)
        with self.assertRaises(workspace.GitError):
            self.snapshot(task)
        self.assertEqual(workspace.current_head(task), saved_head)
        self.assertEqual((task / "nested" / "tracked.txt").read_text(), "hidden nested change\n")

    def test_export_never_overwrites_an_existing_regular_file(self):
        destination = self.root / "important.patch"
        destination.write_bytes(b"existing user content\n")
        with self.assertRaises(workspace.GitError):
            workspace.export_patch(self.repo, self.base, self.base, destination)
        self.assertEqual(destination.read_bytes(), b"existing user content\n")

    def test_concurrent_exports_have_exactly_one_winner(self):
        task = self.task()
        (task / "tracked.txt").write_text("new version\n")
        snapshot = self.snapshot(task)
        destination = self.root / "shared.patch"

        def export(head: str) -> str | None:
            try:
                return workspace.export_patch(self.repo, self.base, head, destination)
            except workspace.GitError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(export, (self.base, snapshot["commit"])))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertIn(destination.read_bytes(), (b"", Path(snapshot["patch"]).read_bytes()))
        self.assertEqual(list(destination.parent.glob(".patch-*")), [])

    def test_snapshot_repeat_accepts_identical_patch_but_preserves_tampered_evidence(self):
        task = self.task()
        (task / "tracked.txt").write_text("new version\n")
        first = self.snapshot(task)
        artifact = Path(first["patch"])
        inode = artifact.stat().st_ino
        self.assertEqual(self.snapshot(task), first)
        self.assertEqual(artifact.stat().st_ino, inode)
        artifact.write_bytes(b"unexpected previous artifact\n")
        with self.assertRaises(workspace.GitError):
            self.snapshot(task)
        self.assertEqual(artifact.read_bytes(), b"unexpected previous artifact\n")
        self.assertEqual(workspace.current_head(task), first["commit"])

    @unittest.skipIf(os.name == "nt", "Windows filesystem rejects trailing spaces and control characters in names")
    def test_repository_paths_preserve_trailing_whitespace(self):
        for name in ("space ", "newline\n", "tab\t"):
            with self.subTest(name=name):
                repo = self.make_repo(self.root / name)
                info = workspace.inspect_repository(repo)
                self.assertEqual(info["root"], str(repo.resolve()))
                self.assertEqual(info["common_dir"], str((repo / ".git").resolve()))
                task = Path(workspace.create_task_workspace(
                    info, self.state, "audit", "task", "attempt", info["head"],
                )["path"])
                self.assertEqual(workspace.inspect_repository(task)["identity"], info["identity"])

    def test_submodule_diff_configuration_cannot_omit_a_gitlink_change(self):
        old_link = self.base
        (self.repo / "tracked.txt").write_text("another valid target commit\n")
        git(self.repo, "commit", "-qam", "target commit")
        new_link = workspace.current_head(self.repo)
        git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{old_link},nested")
        git(self.repo, "commit", "-qm", "add gitlink")
        # An uninitialized submodule is represented by its committed gitlink.
        (self.repo / "nested").mkdir()
        self.info = workspace.inspect_repository(self.repo)
        self.base = self.info["head"]
        git(self.repo, "config", "diff.ignoreSubmodules", "all")
        git(self.repo, "config", "diff.submodule", "log")
        task = self.task()
        git(task, "update-index", "--cacheinfo", f"160000,{new_link},nested")
        snapshot = self.snapshot(task)

        self.assertTrue(snapshot["changed"])
        patch = Path(snapshot["patch"]).read_bytes()
        self.assertIn(b"diff --git a/nested b/nested", patch)
        self.assertIn(("+Subproject commit " + new_link).encode(), patch)
        restored = self.task("restore")
        git(restored, "apply", "--index", snapshot["patch"])
        self.assertIn(new_link.encode(), git(restored, "ls-files", "--stage", "nested"))

    def divergent_receipt(self) -> tuple[Path, Path, str, str, str, str]:
        """R -> B; C adds c to B while D removes b; integrate D then C."""
        integration = Path(workspace.create_integration(
            self.info, self.state, "audit", self.base,
        )["path"])
        older = self.task("older")
        b = self.task("b")
        (b / "b.txt").write_text("B\n")
        b_sha = self.snapshot(b)["commit"]
        workspace.integrate_commit(integration, b_sha, self.base)
        c = self.task("c", b_sha)
        (c / "c.txt").write_text("C\n")
        c_sha = self.snapshot(c, b_sha)["commit"]
        d = self.task("d", b_sha)
        (d / "b.txt").unlink()
        d_sha = self.snapshot(d, b_sha)["commit"]
        workspace.integrate_commit(integration, d_sha, b_sha)
        partial = workspace.integrate_commit(integration, c_sha, b_sha)
        self.assertFalse((integration / "b.txt").exists())
        self.assertTrue((integration / "c.txt").exists())
        return integration, older, b_sha, c_sha, d_sha, partial

    def test_receipt_identity_includes_base_for_different_deltas_to_same_commit(self):
        integration, older, b_sha, c_sha, d_sha, partial = self.divergent_receipt()
        self.assertTrue(workspace.integration_contains(integration, c_sha, base_sha=b_sha))
        self.assertFalse(workspace.integration_contains(integration, c_sha, base_sha=self.base))
        self.assertEqual(workspace.integration_result(
            integration, c_sha, expected_previous=d_sha, base_sha=b_sha,
        ), partial)
        self.assertIsNone(workspace.integration_result(
            integration, c_sha, expected_previous=d_sha, base_sha=self.base,
        ))
        # The older task has exactly the same worker SHA, but its full delta
        # includes b as well as c. Applying just the previous receipt loses b.
        git(older, "merge", "--ff-only", c_sha)
        self.assertEqual(self.snapshot(older)["commit"], c_sha)
        combined = workspace.integrate_commit(integration, c_sha, self.base)
        self.assertNotEqual(combined, partial)
        self.assertEqual((integration / "b.txt").read_text(), "B\n")
        self.assertEqual((integration / "c.txt").read_text(), "C\n")
        self.assertEqual(workspace.integration_result(
            integration, c_sha, expected_previous=partial, base_sha=self.base,
        ), combined)
        self.assertEqual(workspace.integrate_commit(integration, c_sha, b_sha), combined)
        self.assertEqual(workspace.integrate_commit(integration, c_sha, self.base), combined)
        self.assertEqual(len(list((integration.parent / "receipts").glob(f"{c_sha}-*.json"))), 2)

    def test_legacy_receipt_recovers_only_its_recorded_base(self):
        integration, _, b_sha, c_sha, d_sha, partial = self.divergent_receipt()
        directory = integration.parent / "receipts"
        (directory / f"{c_sha}-{b_sha}.json").rename(directory / f"{c_sha}.json")
        self.assertTrue(workspace.integration_contains(integration, c_sha, base_sha=b_sha))
        self.assertFalse(workspace.integration_contains(integration, c_sha, base_sha=self.base))
        self.assertEqual(workspace.integration_result(
            integration, c_sha, expected_previous=d_sha, base_sha=b_sha,
        ), partial)
        self.assertIsNone(workspace.integration_result(
            integration, c_sha, expected_previous=d_sha, base_sha=self.base,
        ))

    def test_raw_commit_ancestry_does_not_substitute_for_a_delta_receipt(self):
        integration = Path(workspace.create_integration(
            self.info, self.state, "audit", self.base,
        )["path"])
        older = self.task("older")
        b = self.task("b")
        (b / "b.txt").write_text("B\n")
        b_sha = self.snapshot(b)["commit"]
        workspace.integrate_commit(integration, b_sha, self.base)
        c = self.task("c", b_sha)
        (c / "c.txt").write_text("C\n")
        c_sha = self.snapshot(c, b_sha)["commit"]
        self.assertEqual(workspace.integrate_commit(integration, c_sha, b_sha), c_sha)
        d = self.task("d", c_sha)
        (d / "b.txt").unlink()
        d_sha = self.snapshot(d, c_sha)["commit"]
        workspace.integrate_commit(integration, d_sha, c_sha)
        # Replaying the already recorded B->C must keep D's later deletion.
        self.assertEqual(workspace.integrate_commit(integration, c_sha, b_sha), d_sha)
        self.assertFalse((integration / "b.txt").exists())
        # C is in actual integration ancestry, but the earlier R->C task has
        # not been applied. Its complete delta must still be integrated.
        git(older, "merge", "--ff-only", c_sha)
        self.assertEqual(self.snapshot(older)["commit"], c_sha)
        self.assertFalse(workspace.integration_contains(integration, c_sha, base_sha=self.base))
        result = workspace.integrate_commit(integration, c_sha, self.base)
        self.assertNotEqual(result, d_sha)
        self.assertEqual((integration / "b.txt").read_text(), "B\n")
        self.assertEqual((integration / "c.txt").read_text(), "C\n")
        self.assertTrue(workspace.integration_contains(integration, c_sha, base_sha=self.base))

    @unittest.skipIf(os.name == "nt", "Exercises POSIX control characters, symlinks and executable mode")
    def test_snapshot_roundtrip_preserves_unusual_names_symlinks_and_executable_mode(self):
        task = self.task()
        names = ("line\nbreak.txt", " leading and trailing \t", "--flag", "literal[?].txt")
        for name in names:
            (task / name).write_bytes(b"\x00\xffbinary\r\n" + os.fsencode(name))
        (task / "tracked.txt").rename(task / "renamed file.txt")
        (task / "run.sh").write_text("#!/bin/sh\nexit 0\n")
        (task / "run.sh").chmod(0o755)
        external = self.root / "external.txt"
        external.write_text("preserve target\n")
        (task / "link").symlink_to(external)
        result = self.snapshot(task)
        restored = self.task("restore")
        git(restored, "apply", "--index", result["patch"])
        for name in names:
            self.assertEqual((restored / name).read_bytes(), (task / name).read_bytes())
        self.assertFalse((restored / "tracked.txt").exists())
        self.assertEqual((restored / "renamed file.txt").read_text(), "baseline\n")
        self.assertTrue((restored / "run.sh").stat().st_mode & 0o111)
        self.assertTrue((restored / "link").is_symlink())
        self.assertEqual(os.readlink(restored / "link"), str(external))
        self.assertEqual(external.read_text(), "preserve target\n")

    @unittest.skipIf(os.name == "nt", "Requires POSIX raw-byte filenames")
    def test_snapshot_roundtrip_preserves_non_utf8_filename_when_supported(self):
        task = self.task()
        raw_name = b"nonutf8-\xff"
        name = os.fsdecode(raw_name)
        content = b"\x00\xffbinary\r\n" + raw_name
        try:
            (task / name).write_bytes(content)
        except OSError as error:
            if error.errno == errno.EILSEQ:
                self.skipTest("Filesystem rejects non-UTF-8 filenames")
            raise
        except UnicodeEncodeError:
            self.skipTest("Filesystem encoding cannot represent the raw-byte filename")
        result = self.snapshot(task)
        restored = self.task("restore")
        git(restored, "apply", "--index", result["patch"])
        self.assertEqual((restored / name).read_bytes(), content)
        self.assertIn(raw_name, git(restored, "ls-files", "-z").split(b"\0"))

    def test_external_edit_during_merge_is_preserved_and_not_reported_clean(self):
        integration = Path(workspace.create_integration(
            self.info, self.state, "audit", self.base,
        )["path"])
        task = self.task()
        (task / "worker.txt").write_text("worker change\n")
        commit = self.snapshot(task)["commit"]
        original = workspace._git

        def edit_before_merge(cwd, args, **kwargs):
            if Path(cwd) == integration and args[:2] == ["merge", "--ff-only"]:
                (integration / "external.txt").write_text("external concurrent edit\n")
            return original(cwd, args, **kwargs)

        with patch.object(workspace, "_git", side_effect=edit_before_merge):
            with self.assertRaisesRegex(workspace.GitError, "not clean"):
                workspace.integrate_commit(integration, commit, self.base)
        self.assertEqual((integration / "external.txt").read_text(), "external concurrent edit\n")
        self.assertEqual(workspace.current_head(integration), commit)

    def test_identical_export_rejects_a_symlink_created_during_publication(self):
        destination = self.root / "race.patch"
        target = self.root / "symlink-target"
        target.write_bytes(b"")
        original = os.link

        def create_link_before_publish(source, output):
            try:
                Path(output).symlink_to(target)
            except OSError as error:
                if os.name == "nt" and getattr(error, "winerror", None) == 1314:
                    self.skipTest("Creating symlinks requires Windows Developer Mode or privileges")
                raise
            return original(source, output)

        with patch.object(workspace.os, "link", side_effect=create_link_before_publish):
            with self.assertRaises(workspace.GitError):
                workspace.export_patch(self.repo, self.base, self.base, destination, allow_identical=True)
        self.assertTrue(destination.is_symlink())
        self.assertEqual(target.read_bytes(), b"")


if __name__ == "__main__":
    unittest.main()
