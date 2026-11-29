from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from jarvis_orchestrator import integration


FAKE_CODEX = r'''
import json
import os
from pathlib import Path
import sys

home = Path(os.environ["CODEX_HOME"])
home.mkdir(parents=True, exist_ok=True)
state = home / "servers.json"
servers = json.loads(state.read_text()) if state.exists() else {}
arguments = sys.argv[1:]
with (home / "calls.jsonl").open("a") as stream:
    stream.write(json.dumps({"args": arguments, "cwd": os.getcwd(), "home": os.environ["HOME"]}) + "\n")
if (home / "broken").exists():
    sys.stderr.write("invalid configuration: private-token-do-not-print")
    sys.exit(2)
if arguments[:2] == ["mcp", "get"]:
    assert arguments == ["mcp", "get", "jarvis", "--json"]
    if "jarvis" not in servers:
        sys.stderr.write("Error: No MCP server named 'jarvis' found.\n")
        sys.exit(1)
    print(json.dumps(servers["jarvis"]))
elif arguments[:2] == ["mcp", "add"]:
    assert arguments[2:4] == ["jarvis", "--"]
    failure = home / "fail-add-once"
    if failure.exists():
        failure.unlink()
        sys.exit(3)
    servers["jarvis"] = {"name": "jarvis", "enabled": True,
                         "transport": {"type": "stdio", "command": arguments[4],
                                       "args": arguments[5:], "env": None, "cwd": None},
                         "startup_timeout_sec": None, "tool_timeout_sec": None}
    state.write_text(json.dumps(servers))
elif arguments == ["mcp", "remove", "jarvis"]:
    servers.pop("jarvis", None)
    state.write_text(json.dumps(servers))
else:
    raise AssertionError(arguments)
'''


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="jarvis-integration-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home with spaces"
        self.home.mkdir()
        self.codex = self.home / ".codex"
        self.codex.mkdir()
        self.state = self.root / "saved runs"
        self.fake = self.root / "fake_codex.py"
        self.fake.write_text(FAKE_CODEX, encoding="utf-8")
        self.kwargs = {"home": self.home, "codex_command": [sys.executable, str(self.fake)]}
        self.assets = {"SKILL.md": b"---\nname: jarvis\ndescription: Verified work\n---\nUse Jarvis.\n",
                       "references/guide.md": b"A packaged reference.\n"}
        self.asset_patch = patch.object(integration, "skill_assets", side_effect=lambda: dict(self.assets))
        self.asset_patch.start()
        self.addCleanup(self.asset_patch.stop)
        self.skill = self.home / ".agents" / "skills" / "jarvis"
        self.receipt = self.state / "integrations" / "codex.json"

    def connect(self, **kwargs):
        return integration.connect_codex(self.state, **(self.kwargs | kwargs))

    def disconnect(self):
        return integration.disconnect_codex(self.state, **self.kwargs)

    def servers(self):
        path = self.codex / "servers.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def write_servers(self, values):
        (self.codex / "servers.json").write_text(json.dumps(values), encoding="utf-8")

    def test_setup_is_idempotent_and_runs_outside_project(self):
        unrelated = {"other": {"url": "https://example.invalid/mcp"}}
        self.write_servers(unrelated)
        config = self.codex / "config.toml"
        config.write_text('# User comments and unrelated settings\nmodel = "custom-model"\n')
        before = config.read_bytes()
        first = self.connect()
        second = self.connect()
        self.assertTrue(first["connected"])
        self.assertTrue(first["changed"])
        self.assertFalse(second["changed"])
        self.assertEqual(config.read_bytes(), before)
        self.assertEqual(self.servers()["other"], unrelated["other"])
        server = self.servers()["jarvis"]["transport"]
        self.assertTrue(Path(server["command"]).is_absolute())
        self.assertEqual(server["args"], ["-m", "jarvis_orchestrator", "--state-dir", str(self.state), "mcp"])
        calls = [json.loads(line) for line in (self.codex / "calls.jsonl").read_text().splitlines()]
        self.assertEqual(sum(call["args"][1] == "add" for call in calls), 1)
        self.assertTrue(all(call["cwd"] == str(self.home) and call["home"] == str(self.home) for call in calls))

    def test_explicit_home_ignores_inherited_codex_home(self):
        other = self.root / "do-not-touch"
        with patch.dict(os.environ, {"CODEX_HOME": str(other)}):
            self.assertTrue(self.connect()["connected"])
        self.assertFalse(other.exists())

    @unittest.skipIf(os.name == "nt", "symlink privilege is not assumed on Windows")
    def test_venv_python_symlink_is_not_resolved_to_base_interpreter(self):
        executable = self.root / "venv" / "bin" / "python"
        executable.parent.mkdir(parents=True)
        executable.symlink_to(sys.executable)
        self.connect(python_executable=executable)
        self.assertEqual(self.servers()["jarvis"]["transport"]["command"], str(executable))

    def test_existing_unowned_mcp_entry_blocks_all_installation(self):
        existing = {"name": "jarvis", "transport": {"type": "stdio", "command": "custom", "args": []}}
        self.write_servers({"jarvis": existing})
        with self.assertRaisesRegex(integration.IntegrationError, "not owned"):
            self.connect()
        self.assertEqual(self.servers()["jarvis"], existing)
        self.assertFalse(self.skill.exists())
        self.assertFalse(self.receipt.exists())

    def test_existing_unowned_skill_is_not_adopted_even_with_equal_content(self):
        self.skill.mkdir(parents=True)
        (self.skill / "SKILL.md").write_bytes(self.assets["SKILL.md"])
        with self.assertRaisesRegex(integration.IntegrationError, "not owned"):
            self.connect()
        self.assertNotIn("jarvis", self.servers())

    def test_update_keeps_user_added_files_and_updates_only_owned_assets(self):
        self.connect()
        user_file = self.skill / "my-notes.txt"
        user_file.write_text("Keep these instructions.")
        del self.assets["references/guide.md"]
        self.assets["SKILL.md"] += b"Updated.\n"
        self.assets["references/new.md"] = b"New reference.\n"
        result = self.connect()
        self.assertTrue(result["changed"])
        self.assertEqual((self.skill / "SKILL.md").read_bytes(), self.assets["SKILL.md"])
        self.assertFalse((self.skill / "references/guide.md").exists())
        self.assertEqual(user_file.read_text(), "Keep these instructions.")
        removed = self.disconnect()
        self.assertIn(str(self.skill), removed["preserved"])
        self.assertTrue(user_file.exists())

    def test_user_edited_owned_asset_blocks_update_and_uninstall(self):
        self.connect()
        (self.skill / "SKILL.md").write_text("My edited instructions.")
        before = self.servers()
        for operation in (self.connect, self.disconnect):
            with self.subTest(operation=operation.__name__):
                with self.assertRaisesRegex(integration.IntegrationError, "was edited"):
                    operation()
                self.assertEqual((self.skill / "SKILL.md").read_text(), "My edited instructions.")
                self.assertEqual(self.servers(), before)
        self.assertFalse(integration.installation_status(self.state, **self.kwargs)["connected"])

    def test_user_changed_mcp_settings_are_not_reset(self):
        self.connect()
        servers = self.servers()
        servers["jarvis"]["tool_timeout_sec"] = 600
        self.write_servers(servers)
        for operation in (self.connect, self.disconnect):
            with self.assertRaisesRegex(integration.IntegrationError, "changed outside"):
                operation()
        self.assertEqual(self.servers()["jarvis"]["tool_timeout_sec"], 600)

    def test_new_packaged_filename_cannot_overwrite_user_file(self):
        self.connect()
        (self.skill / "private.md").write_text("Keep me.")
        self.assets["private.md"] = b"New packaged content."
        with self.assertRaisesRegex(integration.IntegrationError, "unowned file"):
            self.connect()
        self.assertEqual((self.skill / "private.md").read_text(), "Keep me.")

    def test_missing_owned_file_and_connection_can_be_repaired(self):
        self.connect()
        (self.skill / "SKILL.md").unlink()
        self.write_servers({})
        self.assertFalse(integration.installation_status(self.state, **self.kwargs)["connected"])
        self.assertTrue(self.connect()["connected"])

    def test_remove_preserves_history_configuration_auth_and_other_skills(self):
        self.connect()
        history = self.state / "history.txt"
        history.write_text("Private run history.")
        auth = self.codex / "auth.json"
        auth.write_text("Do not inspect or modify.")
        another = self.skill.parent / "another-skill"
        another.mkdir()
        (another / "SKILL.md").write_text("Keep me.")
        result = self.disconnect()
        self.assertFalse(result["connected"])
        self.assertFalse(self.skill.exists())
        self.assertFalse(self.receipt.exists())
        self.assertNotIn("jarvis", self.servers())
        self.assertEqual(history.read_text(), "Private run history.")
        self.assertEqual(auth.read_text(), "Do not inspect or modify.")
        self.assertTrue(another.is_dir())
        self.assertEqual(self.disconnect()["removed"], [])

    def test_failed_mcp_registration_rolls_back_skill_without_receipt(self):
        (self.codex / "fail-add-once").touch()
        with self.assertRaisesRegex(integration.IntegrationError, "could not update"):
            self.connect()
        self.assertFalse(self.skill.exists())
        self.assertFalse(self.receipt.exists())
        self.assertNotIn("jarvis", self.servers())
        self.assertTrue(self.connect()["connected"])

    def test_receipt_write_failure_restores_previous_mcp_and_skill(self):
        self.connect()
        before_receipt = self.receipt.read_bytes()
        before_servers = self.servers()
        self.assets["SKILL.md"] += b"Updated asset."
        alternate = self.root / "alternate-python"
        alternate.write_text("unused by fake Codex")
        with patch.object(integration, "_json_write", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.connect(python_executable=alternate)
        self.assertEqual(self.servers(), before_servers)
        self.assertEqual(self.receipt.read_bytes(), before_receipt)
        self.assertNotEqual((self.skill / "SKILL.md").read_bytes(), self.assets["SKILL.md"])

    def test_malformed_config_is_not_treated_as_absent_and_error_is_private(self):
        (self.codex / "broken").touch()
        with self.assertRaises(integration.IntegrationError) as error:
            self.connect()
        self.assertNotIn("private-token", str(error.exception))
        self.assertFalse(self.skill.exists())

    def test_manifest_cannot_escape_owned_skill_directory(self):
        self.connect()
        manifest = json.loads(self.receipt.read_text())
        manifest["files"]["../../outside"] = "a" * 64
        self.receipt.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(integration.IntegrationError, "Cannot verify"):
            self.disconnect()
        self.assertIn("jarvis", self.servers())

    @unittest.skipIf(os.name == "nt", "symlink privilege is not assumed on Windows")
    def test_symlinked_asset_is_not_followed_or_deleted(self):
        self.connect()
        outside = self.root / "outside.md"
        outside.write_bytes(self.assets["SKILL.md"])
        (self.skill / "SKILL.md").unlink()
        (self.skill / "SKILL.md").symlink_to(outside)
        with self.assertRaisesRegex(integration.IntegrationError, "symbolic link"):
            self.disconnect()
        self.assertEqual(outside.read_bytes(), self.assets["SKILL.md"])

    def test_status_without_installation_does_not_create_state(self):
        status = integration.installation_status(self.state, **self.kwargs)
        self.assertFalse(status["installed"])
        self.assertFalse(status["connected"])
        self.assertFalse(self.state.exists())

    def test_simultaneous_installation_is_rejected(self):
        with integration._installation_lock(self.receipt):
            with self.assertRaisesRegex(integration.IntegrationError, "Another Jarvis setup"):
                self.connect()

    @unittest.skipUnless(os.name == "nt", "Native Windows npm shim regression")
    def test_windows_npm_codex_shim_uses_node_and_preserves_literal_mcp_arguments(self):
        if shutil.which("node.exe") is None:
            self.skipTest("Node is required for the real npm-wrapper fixture")
        npm = self.root / "npm install & spaces"
        npm.mkdir()
        shim = npm / "codex.cmd"
        marker = self.root / "batch-was-run"
        shim.write_text(f'@echo off\r\necho forbidden > "{marker}"\r\nexit /b 88\r\n')
        script = npm / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        script.parent.mkdir(parents=True)
        script.write_text("const r = require('child_process').spawnSync(" + json.dumps(sys.executable) + ", [" +
                          json.dumps(str(self.fake)) + ", ...process.argv.slice(2)], {stdio:'inherit', shell:false});\n"
                          "process.exit(r.status === null ? 1 : r.status);\n", encoding="utf-8")
        self.state = self.root / "saved runs & %PATH%"
        result = self.connect(codex_command=str(shim))
        self.assertTrue(result["connected"], result)
        self.assertFalse(marker.exists(), "The batch shim must never be interpreted by cmd.exe")
        self.assertEqual(self.servers()["jarvis"]["transport"]["args"],
                         ["-m", "jarvis_orchestrator", "--state-dir", str(self.state), "mcp"])


if __name__ == "__main__":
    unittest.main()
