"""Platform regressions that retain source normalization and patch identity."""
from pathlib import Path
import os
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from jarvis_orchestrator import git_workspace as workspace


class GitLineEndingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="jarvis-git-platform-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        environment = {key: value for key, value in os.environ.items()
                       if not key.upper().startswith("GIT_")}
        environment.update(HOME=str(self.home), USERPROFILE=str(self.home),
                           XDG_CONFIG_HOME=str(self.home / "xdg"))
        env_patch = patch.dict(os.environ, environment, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.config = self.home / ".gitconfig"

    def git(self, *args, env=None):
        return subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Fixture",
                               "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                               "-c", "core.hooksPath=" + os.devnull, *args],
                              env=env, check=True, capture_output=True).stdout

    def initialize(self):
        self.git("init", "--quiet")
        (self.repo / "source.txt").write_bytes(b"unchanged\r\n")
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", "base")

    def test_user_autocrlf_preserves_clean_source_and_workspace_conversion(self):
        self.config.write_text("[core]\n autocrlf = true\n", encoding="utf-8")
        self.initialize()
        self.assertEqual(self.git("show", "HEAD:source.txt"), b"unchanged\n")
        # Force content validation rather than relying on Git's unchanged stat
        # cache. The old blanket config suppression misclassified this source.
        os.utime(self.repo / "source.txt", (1, 1))
        isolated = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        self.assertIn(b"source.txt", self.git("status", "--porcelain", env=isolated))
        original_config = (self.repo / ".git/config").read_bytes()
        info = workspace.inspect_repository(self.repo)
        task = Path(workspace.create_task_workspace(info, self.root / "state", "r", "t", "a", info["head"])["path"])
        self.assertEqual((task / "source.txt").read_bytes(), b"unchanged\r\n")
        (task / "new.txt").write_bytes(b"new result\r\n")
        result = workspace.snapshot_changes(task, info["head"], task.parent / "artifacts")
        self.assertEqual(workspace._git(task, ["show", result["commit"] + ":new.txt"]).stdout, b"new result\n")
        self.assertEqual(workspace.snapshot_changes(task, info["head"], task.parent / "artifacts"), result)
        self.assertEqual((self.repo / "source.txt").read_bytes(), b"unchanged\r\n")
        self.assertEqual((self.repo / ".git/config").read_bytes(), original_config)

    def test_local_override_wins_and_unrelated_global_config_stays_disabled(self):
        self.config.write_text("[core]\n autocrlf = true\n eol = crlf\n"
                               "[filter \"external\"]\n clean = must-not-run\n"
                               "[alias]\n dangerous = !must-not-run\n", encoding="utf-8")
        self.git("init", "--quiet")
        self.git("config", "core.autocrlf", "false")
        self.git("config", "core.eol", "lf")
        (self.repo / "source.txt").write_bytes(b"literal\r\n")
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", "base")
        self.assertEqual(workspace._text(self.repo, ["config", "--get", "core.autocrlf"]), "false")
        self.assertEqual(workspace._text(self.repo, ["config", "--get", "core.eol"]), "lf")
        for key in ("filter.external.clean", "alias.dangerous"):
            self.assertEqual(workspace._git(self.repo, ["config", "--get", key], check=False).returncode, 1)
        workspace.assert_clean(self.repo)
        self.assertEqual(workspace._git(self.repo, ["show", "HEAD:source.txt"]).stdout, b"literal\r\n")

    def test_inherited_config_injection_does_not_override_user_line_endings(self):
        self.config.write_text("[core]\n autocrlf = true\n", encoding="utf-8")
        self.initialize()
        with patch.dict(os.environ, {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.autocrlf",
                                     "GIT_CONFIG_VALUE_0": "false", "GIT_CONFIG_GLOBAL": os.devnull,
                                     "GIT_CONFIG_NOSYSTEM": "1"}):
            self.assertEqual(workspace._text(self.repo, ["config", "--get", "core.autocrlf"]), "true")
            workspace.assert_clean(self.repo)

    def test_metadata_inspection_avoids_conversion_probe_but_cleanliness_still_reads_it(self):
        self.config.write_text("[core]\n autocrlf = true\n", encoding="utf-8")
        self.initialize()
        with patch.object(workspace, "_line_ending_options", wraps=workspace._line_ending_options) as read:
            info = workspace.inspect_repository(self.repo, clean=False)
            self.assertEqual(info["head"], self.git("rev-parse", "HEAD").decode().strip())
            for args in (["ls-files", "-v", "-z"], ["ls-files", "--stage", "-z"],
                         ["ls-files", "--unmerged", "-z"], ["symbolic-ref", "HEAD"],
                         ["merge-base", info["head"], info["head"]], ["ls-tree", "HEAD"],
                         ["rev-list", "--count", "HEAD"]):
                workspace._git(self.repo, args)
            read.assert_not_called()
            workspace.assert_clean(self.repo)
            self.assertGreater(read.call_count, 0)

    def test_conversion_and_unknown_argument_forms_read_changed_settings_without_cache(self):
        self.config.write_text("[core]\n autocrlf = true\n", encoding="utf-8")
        self.initialize()
        with patch.object(workspace, "_line_ending_options", wraps=workspace._line_ending_options) as read:
            # cat-file --filters is deliberately outside the metadata list:
            # unlike a plain object lookup, this command does EOL conversion.
            command = ["cat-file", "--filters", "HEAD:source.txt"]
            self.assertEqual(workspace._git(self.repo, command).stdout, b"unchanged\r\n")
            self.config.write_text("[core]\n autocrlf = false\n", encoding="utf-8")
            self.assertEqual(workspace._git(self.repo, command).stdout, b"unchanged\n")
            self.assertEqual(workspace._text(self.repo, ["config", "--get", "core.autocrlf"]), "false")
            workspace._git(self.repo, ["-c", "core.quotePath=false", "rev-parse", "HEAD"])
            workspace._git(self.repo, ["ls-files", "--eol"])
            self.assertEqual(read.call_count, 5)

    def test_line_ending_values_are_strict_scalars(self):
        self.git("init", "--quiet")
        for setting, value in (("autocrlf", "not-a-boolean"), ("eol", "lf --exec=anything")):
            with self.subTest(setting=setting):
                self.config.write_text(f"[core]\n {setting} = {value}\n", encoding="utf-8")
                with self.assertRaisesRegex(workspace.GitError, "Unsupported Git core"):
                    workspace._git(self.repo, ["status", "--porcelain"])


class PatchMetadataTests(unittest.TestCase):
    def test_windows_descriptor_change_time_may_differ_from_path_creation_time(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            existing, incoming = root / "existing.patch", root / "incoming.patch"
            existing.write_bytes(b"same patch\n")
            incoming.write_bytes(b"same patch\n")
            original = os.fstat
            identity = existing.stat().st_ino
            calls = 0
            changed = False

            def descriptor_stat(fd):
                nonlocal calls
                value = original(fd)
                if value.st_ino != identity:
                    return value
                calls += 1
                fields = {name: getattr(value, name) for name in dir(value) if name.startswith("st_")}
                fields["st_ctime_ns"] += 1_000_000 + (1 if changed and calls % 2 == 0 else 0)
                return SimpleNamespace(**fields)

            with patch.object(workspace, "_WINDOWS", True), patch.object(workspace.os, "fstat", side_effect=descriptor_stat):
                self.assertTrue(workspace._identical_patch(str(incoming), existing))
                changed = True
                self.assertFalse(workspace._identical_patch(str(incoming), existing))
            self.assertEqual(existing.read_bytes(), b"same patch\n")


if __name__ == "__main__":
    unittest.main()
