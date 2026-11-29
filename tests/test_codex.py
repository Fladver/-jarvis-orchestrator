import unittest
from pathlib import Path
import tomllib

from jarvis_orchestrator.codex import build_codex_argv, extract_usage, worker_environment


class CodexAdapterTests(unittest.TestCase):
    def test_environment_keeps_auth_home_without_copying_unrelated_secrets(self):
        source = {
            "HOME": "/fake/home", "CODEX_HOME": "/fake/codex", "PATH": "/fake/bin",
            "LC_CTYPE": "UTF-8", "OPENAI_API_KEY": "fake-openai",
            "AWS_SECRET_ACCESS_KEY": "fake-aws", "LD_PRELOAD": "fake-preload",
            "PYTHONPATH": "fake-python", "JARVIS_CHILD": "0",
        }
        env = worker_environment(source=source)
        self.assertEqual(env["CODEX_HOME"], "/fake/codex")
        self.assertEqual(env["PATH"], "/fake/bin")
        self.assertEqual(env["JARVIS_CHILD"], "1")
        self.assertEqual(env["LC_CTYPE"], "UTF-8")
        for key in ("OPENAI_API_KEY", "AWS_SECRET_ACCESS_KEY", "LD_PRELOAD", "PYTHONPATH"):
            self.assertNotIn(key, env)
        self.assertEqual(source["JARVIS_CHILD"], "0")

    def test_auth_environment_requires_explicit_boolean_opt_in(self):
        source = {"OPENAI_API_KEY": "fake", "AZURE_OPENAI_ENDPOINT": "https://example.invalid", "UNRELATED_SECRET": "fake"}
        self.assertEqual(worker_environment(True, source)["OPENAI_API_KEY"], "fake")
        self.assertNotIn("UNRELATED_SECRET", worker_environment(True, source))
        with self.assertRaises(ValueError):
            worker_environment("yes", source)

    def test_codex_argv_preserves_selected_effort_and_enforces_policy(self):
        args = build_codex_argv(["codex"], ".", "result.txt", "read-only", "custom-model", "high")
        self.assertEqual(args[:4], ["codex", "--ask-for-approval", "never", "exec"])
        self.assertIn("--ignore-user-config", args)
        self.assertEqual(args[args.index("--sandbox") + 1], "read-only")
        self.assertIn("sandbox_workspace_write.network_access=false", args)
        self.assertIn('model_reasoning_effort="high"', args)
        self.assertEqual(args[args.index("--model") + 1], "custom-model")
        self.assertEqual(args[args.index("--cd") + 1], str(Path.cwd()))
        self.assertEqual(args[-1], "-")
        self.assertFalse(any("bypass" in arg for arg in args))

    def test_prefix_cannot_add_permission_overrides(self):
        for options in (["--dangerously-bypass-approvals-and-sandbox"],
                        ["--sandbox", "danger-full-access"],
                        ["-s", "danger-full-access"],
                        ["--config", "sandbox_mode='danger-full-access'"],
                        ["-csandbox_workspace_write.network_access=true"],
                        ["--add-dir=/unapproved"], ["--profile", "wide"]):
            with self.subTest(options=options), self.assertRaises(ValueError):
                build_codex_argv(["codex", *options], ".", "out", "workspace-write")

    def test_codex_shells_receive_explicit_recursion_markers_despite_core_inheritance(self):
        args = build_codex_argv(["codex"], ".", "result.txt", "read-only")
        overrides = [args[index + 1] for index, arg in enumerate(args) if arg == "--config"]
        configuration = tomllib.loads("\n".join(overrides))
        policy = configuration["shell_environment_policy"]
        self.assertEqual(policy["inherit"], "core")
        self.assertEqual(policy["set"], {"JARVIS_CHILD": "1", "JARVIS_ORCHESTRATOR_CHILD": "1"})

    def test_trusted_fake_cli_prefix_still_works(self):
        args = build_codex_argv(["python", "-u", "/tmp/fake-codex.py"], ".", "out", "workspace-write", reasoning_effort="none")
        self.assertEqual(args[:3], ["python", "-u", "/tmp/fake-codex.py"])
        self.assertIn('model_reasoning_effort="none"', args)

    def test_full_access_is_never_supported(self):
        with self.assertRaises(ValueError):
            build_codex_argv(["codex"], ".", "out", "danger-full-access")

    def test_actual_usage_does_not_double_count_cached_input(self):
        self.assertEqual(extract_usage({"type": "turn.completed", "usage": {
            "input_tokens": 100, "cached_input_tokens": 80, "output_tokens": 20,
        }}), 120)

    def test_total_tokens_and_reported_zero(self):
        self.assertEqual(extract_usage({"type": "turn.completed", "usage": {"total_tokens": 0}}), 0)
        self.assertEqual(extract_usage({"type": "turn.completed", "usage": {
            "total_tokens": 123, "input_tokens": 500, "output_tokens": 200,
        }}), 123)

    def test_malformed_and_unrelated_usage_is_unknown(self):
        for event in (
            {"type": "item.completed", "usage": {"total_tokens": 5}},
            {"type": "turn.completed", "usage": {"total_tokens": True}},
            {"type": "turn.completed", "usage": {"total_tokens": -1}},
            {"type": "turn.completed", "usage": {"input_tokens": 1}},
            {"type": "turn.completed", "usage": {"input_tokens": "10", "output_tokens": 5}},
            {"type": "turn.completed"},
        ):
            with self.subTest(event=event):
                self.assertIsNone(extract_usage(event))


if __name__ == "__main__":
    unittest.main()
