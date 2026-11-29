"""Offline installer regressions: real venv and wheel, isolated account paths."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from jarvis_orchestrator.integration import IntegrationError
from jarvis_orchestrator.resources import installer


ROOT = Path(__file__).resolve().parents[1]


def fixture_wheel(directory: Path, version="1.0.0") -> Path:
    """A minimal valid offline wheel; the installer never contacts an index."""
    path = directory / f"jarvis_orchestrator-{version}-py3-none-any.whl"
    prefix = f"jarvis_orchestrator-{version}.dist-info"
    members = {
        "jarvis_orchestrator/__init__.py": f"__version__ = {version!r}\n",
        "jarvis_orchestrator/integration.py": "def skill_assets():\n    return {'SKILL.md': b'fixture'}\n",
        "jarvis_orchestrator/__main__.py": "import json, os, sys\nprint(json.dumps({'arguments': sys.argv[1:], 'python': sys.executable, 'state_environment': os.environ.get('JARVIS_STATE_DIR')}))\n",
        f"{prefix}/METADATA": f"Metadata-Version: 2.1\nName: jarvis-orchestrator\nVersion: {version}\n",
        f"{prefix}/WHEEL": "Wheel-Version: 1.0\nGenerator: Jarvis offline fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    members[f"{prefix}/RECORD"] = "".join(f"{name},,\n" for name in [*members, f"{prefix}/RECORD"])
    with zipfile.ZipFile(path, "w") as archive:
        for name, value in members.items():
            archive.writestr(name, value)
    return path


class InstallerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="jarvis-install-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home with spaces"
        self.home.mkdir()
        self.destination = self.home / "Applications" / "Jarvis"
        self.binaries = self.home / "my commands"
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / "pyproject.toml").write_text("# fixture\n")
        (self.source / "jarvis_orchestrator").mkdir()
        (self.source / "jarvis_orchestrator" / "__init__.py").write_text("")
        self.wheel = fixture_wheel(self.root)
        environment = {"HOME": str(self.home), "USERPROFILE": str(self.home),
                       "CODEX_HOME": str(self.home / ".codex"), "LOCALAPPDATA": str(self.home / "AppData" / "Local"),
                       "JARVIS_STATE_DIR": "", "PIP_NO_INDEX": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1"}
        self.environment = patch.dict(os.environ, environment)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        # Never edit the test runner's actual Windows user registry.
        self.path_patch = patch.object(installer, "_add_windows_path", return_value=False)
        self.path_patch.start()
        self.addCleanup(self.path_patch.stop)
        self.remove_path_patch = patch.object(installer, "_remove_windows_path")
        self.remove_path_patch.start()
        self.addCleanup(self.remove_path_patch.stop)

    def install(self, **kwargs):
        return installer.install(self.source, revision="v0.2.0", install_dir=self.destination,
                                 bin_dir=self.binaries, no_connect=True, wheel=self.wheel, **kwargs)

    def invoke(self, path, *arguments):
        return subprocess.run([str(path), *arguments], cwd=self.root, text=True, capture_output=True,
                              env=os.environ.copy(), timeout=15, check=True)

    def test_offline_install_update_launchers_and_preserved_history(self):
        state = self.home / "saved history & 'literal' %JARVIS_TEST% !bang! $(not-a-command)"
        first = self.install(state_dir=state)
        self.assertFalse(first["connected"])
        self.assertTrue(Path(first["python"]).is_file())
        result = self.invoke(first["launcher"], "ask", "A task with spaces & symbols")
        self.assertEqual(json.loads(result.stdout)["arguments"], ["ask", "A task with spaces & symbols"])
        self.assertEqual(json.loads(result.stdout)["python"], first["python"])
        self.assertEqual(json.loads(result.stdout)["state_environment"], str(state))
        history = self.destination / "saved-run.txt"
        history.write_text("Keep my run.")
        self.wheel = fixture_wheel(self.root, "1.0.1")
        second = self.install()
        self.assertNotEqual(second["python"], first["python"])
        self.assertTrue(Path(first["python"]).is_file(), "An existing Codex session may still need this runtime")
        result = self.invoke(second["launcher"], "--version")
        self.assertEqual(json.loads(result.stdout)["python"], second["python"])
        self.assertEqual(json.loads(result.stdout)["state_environment"], str(state))
        override = self.home / "override state & literal"
        with patch.dict(os.environ, {"JARVIS_STATE_DIR": str(override)}):
            result = self.invoke(second["launcher"], "--version")
        self.assertEqual(json.loads(result.stdout)["state_environment"], str(override))
        explicit = self.home / "explicit state with spaces"
        result = self.invoke(second["launcher"], "--state-dir", str(explicit), "list")
        observed = json.loads(result.stdout)
        self.assertEqual(observed["arguments"], ["--state-dir", str(explicit), "list"])
        from jarvis_orchestrator.cli import _parser
        with patch.dict(os.environ, {"JARVIS_STATE_DIR": observed["state_environment"]}):
            self.assertEqual(_parser().parse_args(observed["arguments"]).state_dir, explicit)
        receipt = json.loads((self.destination / "installation.json").read_text())
        self.assertEqual(receipt["previous_python"], first["python"])
        self.assertEqual(receipt["state_dir"], str(state))
        self.assertEqual(history.read_text(), "Keep my run.")
        self.assertFalse((self.home / ".codex").exists())
        state.mkdir()
        (state / "run.txt").write_text("Run history survives uninstall.")
        disconnected = {"connected": False, "removed": ["owned MCP entry"], "preserved": []}
        with patch.object(installer, "disconnect_codex", return_value=disconnected) as disconnect:
            result = installer.remove_installation(state, install_dir=self.destination, home=self.home)
        disconnect.assert_called_once()
        self.assertFalse(Path(second["launcher"]).exists())
        self.assertFalse((self.destination / "installation.json").exists())
        self.assertTrue(Path(second["python"]).is_file())
        self.assertTrue(Path(first["python"]).is_file())
        self.assertIn(str(state), result["preserved"])
        self.assertIn(str(self.destination / "versions"), result["preserved"])
        self.assertEqual((state / "run.txt").read_text(), "Run history survives uninstall.")

    def test_unowned_launcher_blocks_before_venv_creation(self):
        launcher = next(iter(installer._launchers(Path(sys.executable), self.binaries)))
        self.binaries.mkdir(parents=True)
        launcher.write_text("User's other command.")
        with patch.object(installer.venv.EnvBuilder, "create") as create:
            with self.assertRaisesRegex(IntegrationError, "preserved"):
                self.install()
        create.assert_not_called()
        self.assertEqual(launcher.read_text(), "User's other command.")

    def test_edited_owned_launcher_blocks_update_without_changes(self):
        launcher = next(iter(installer._launchers(Path(sys.executable), self.binaries)))
        self.binaries.mkdir(parents=True)
        original = b"Original launcher\n"
        launcher.write_bytes(original)
        self.destination.mkdir(parents=True)
        (self.destination / "installation.json").write_text(json.dumps({
            "version": 1, "install_dir": str(self.destination),
            "launchers": {str(launcher): hashlib.sha256(original).hexdigest()},
        }))
        launcher.write_text("User edited launcher\n")
        with patch.object(installer.venv.EnvBuilder, "create") as create:
            with self.assertRaisesRegex(IntegrationError, "preserved"):
                self.install()
        create.assert_not_called()
        self.assertEqual(launcher.read_text(), "User edited launcher\n")
        with patch.object(installer, "disconnect_codex") as disconnect:
            with self.assertRaisesRegex(IntegrationError, "preserved"):
                installer.remove_installation(self.home / "state", install_dir=self.destination, home=self.home)
        disconnect.assert_not_called()

    def test_failed_package_install_keeps_previous_command_and_receipt(self):
        launcher = next(iter(installer._launchers(Path(sys.executable), self.binaries)))
        self.binaries.mkdir(parents=True)
        original = b"Previous launcher\n"
        launcher.write_bytes(original)
        self.destination.mkdir(parents=True)
        receipt = self.destination / "installation.json"
        receipt.write_text(json.dumps({"version": 1, "install_dir": str(self.destination),
                                      "launchers": {str(launcher): hashlib.sha256(original).hexdigest()}}))
        old_receipt = receipt.read_bytes()
        with patch.object(installer.venv.EnvBuilder, "create"), \
             patch.object(installer, "_run", side_effect=subprocess.CalledProcessError(1, ["pip"])):
            with self.assertRaises(subprocess.CalledProcessError):
                self.install()
        self.assertEqual(launcher.read_bytes(), original)
        self.assertEqual(receipt.read_bytes(), old_receipt)

    def test_partially_failed_setup_retains_potentially_registered_runtime(self):
        custom_state = self.home / "custom saved runs"
        calls = []

        def create(runtime):
            python = Path(runtime) / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            python.parent.mkdir(parents=True)
            python.write_text("Fixture runtime")

        def run(arguments, **kwargs):
            calls.append(arguments)
            if arguments[-1] == "setup":
                raise subprocess.CalledProcessError(2, arguments)

        with patch.object(installer.venv.EnvBuilder, "create", side_effect=create), \
             patch.object(installer.shutil, "which", return_value="fake-codex"), \
             patch.object(installer, "_run", side_effect=run):
            with self.assertRaises(subprocess.CalledProcessError):
                installer.install(self.source, revision="v0.2.0", install_dir=self.destination,
                                  bin_dir=self.binaries, state_dir=custom_state, wheel=self.wheel)
        setup = calls[-1]
        self.assertEqual(setup[setup.index("--state-dir") + 1], str(custom_state))
        self.assertTrue(Path(setup[0]).is_file(), "A partially successful setup may have registered this exact Python")
        self.assertFalse((self.destination / "installation.json").exists())

    def test_update_requires_ownership_and_an_immutable_revision(self):
        for revision in ("main", "HEAD", "../escape", "v0.2.0; echo unsafe", "--upload-pack=other"):
            with self.subTest(revision=revision), self.assertRaises(IntegrationError):
                installer.update_installation(revision=revision, install_dir=self.destination)
        with self.assertRaisesRegex(IntegrationError, "no installer receipt"):
            installer.update_installation(revision="v0.2.0", install_dir=self.destination)
        self.assertFalse(self.destination.exists())

    def test_update_fetches_and_executes_only_resolved_target_installer(self):
        self.destination.mkdir(parents=True)
        receipt = self.destination / "installation.json"
        receipt.write_text(json.dumps({"version": 1, "install_dir": str(self.destination),
                                       "revision": "v0.2.0", "python": "old-python",
                                       "launchers": {}, "bin_dir": str(self.binaries)}))
        calls = []
        commit = "a" * 40

        def command(arguments, **kwargs):
            calls.append(arguments)
            if str(arguments[0]) == sys.executable:
                updated = json.loads(receipt.read_text())
                updated.update(revision=commit, python="new-python")
                receipt.write_text(json.dumps(updated))

        with patch.object(installer.shutil, "which", return_value="/fake/git"), \
             patch.object(installer, "_run", side_effect=command), \
             patch.object(installer.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, commit + "\n", "")):
            result = installer.update_installation(revision="v0.2.1", install_dir=self.destination, no_connect=True)
        self.assertEqual(result["revision"], commit)
        self.assertEqual(result["python"], "new-python")
        checkout = next(arguments for arguments in calls if "checkout" in arguments)
        self.assertEqual(checkout[-1], commit)
        invocation = calls[-1]
        self.assertEqual(invocation[invocation.index("--revision") + 1], commit)
        self.assertIn("--no-connect", invocation)

    @unittest.skipIf(os.name == "nt" or shutil.which("sh") is None, "POSIX script")
    def test_shell_bootstrap_preserves_space_and_metacharacter_arguments(self):
        resources = self.source / "jarvis_orchestrator" / "resources"
        resources.mkdir()
        marker = self.root / "arguments.json"
        (resources / "installer.py").write_text(
            "import json, os, pathlib, sys\npathlib.Path(os.environ['INSTALLER_TEST_OUTPUT']).write_text(json.dumps(sys.argv[1:]))\n")
        special = self.root / "install with spaces; $(never-execute)"
        environment = dict(os.environ, JARVIS_PYTHON=sys.executable, INSTALLER_TEST_OUTPUT=str(marker))
        result = subprocess.run(["sh", str(ROOT / "install.sh"), "--source", str(self.source), "--no-connect",
                                 "--install-dir", str(special), "--bin-dir", str(self.binaries)],
                                cwd=self.root, capture_output=True, text=True, env=environment, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        arguments = json.loads(marker.read_text())
        self.assertEqual(arguments[arguments.index("--install-dir") + 1], str(special))
        self.assertIn("--no-connect", arguments)

    @unittest.skipIf(shutil.which("pwsh") is None and os.name != "nt", "PowerShell is exercised by Windows CI")
    def test_powershell_bootstrap_local_source_arguments(self):
        resources = self.source / "jarvis_orchestrator" / "resources"
        resources.mkdir()
        marker = self.root / "arguments.json"
        (resources / "installer.py").write_text(
            "import json, os, pathlib, sys\npathlib.Path(os.environ['INSTALLER_TEST_OUTPUT']).write_text(json.dumps(sys.argv[1:]))\n")
        executable = shutil.which("pwsh") or shutil.which("powershell")
        self.assertIsNotNone(executable)
        environment = dict(os.environ, JARVIS_PYTHON=sys.executable, INSTALLER_TEST_OUTPUT=str(marker))
        result = subprocess.run([executable, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "install.ps1"),
                                 "-Source", str(self.source), "-NoConnect", "-InstallDir", str(self.destination)],
                                cwd=self.root, capture_output=True, text=True, env=environment, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        arguments = json.loads(marker.read_text())
        self.assertEqual(arguments[arguments.index("--install-dir") + 1], str(self.destination))
        self.assertIn("--no-connect", arguments)


class InstallerOutputTests(unittest.TestCase):
    def test_windows_fallback_is_a_quoted_powershell_command(self):
        launcher = "C:\\Users\\Case O'Brien\\Jarvis & tools\\jarvis.cmd"
        expected = "& 'C:\\Users\\Case O''Brien\\Jarvis & tools\\jarvis.cmd'"
        for connected in (False, True):
            with self.subTest(connected=connected), \
                 patch.object(installer, "install", return_value={"launcher": launcher, "connected": connected}), \
                 patch.object(installer.os, "name", "nt"), patch("builtins.print") as output:
                self.assertEqual(installer.main(["--source", "fixture", "--revision", "v0.2.0"]), 0)
            lines = [call.args[0] for call in output.call_args_list]
            self.assertIn("Command: " + expected, lines)
            self.assertTrue(any(expected + " setup" in line for line in lines))

    @unittest.skipUnless(os.name == "nt", "Requires the native PowerShell and batch command parser")
    def test_printed_windows_fallback_runs_the_literal_launcher_path(self):
        executable = shutil.which("pwsh") or shutil.which("powershell")
        self.assertIsNotNone(executable)
        with tempfile.TemporaryDirectory(prefix="jarvis-output-test-") as directory:
            launcher = Path(directory).resolve() / "Jarvis O'Brien & tools" / "jarvis.cmd"
            launcher.parent.mkdir()
            launcher.write_bytes(b"@echo off\r\necho invoked:%1\r\n")
            with patch.object(installer, "install", return_value={"launcher": str(launcher), "connected": False}), \
                 patch("builtins.print") as output:
                self.assertEqual(installer.main(["--source", "fixture", "--revision", "v0.2.0"]), 0)
            command = next(call.args[0].removeprefix("Command: ") for call in output.call_args_list
                           if call.args[0].startswith("Command: "))
            result = subprocess.run([executable, "-NoProfile", "-Command", command + " setup"],
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "invoked:setup")


if __name__ == "__main__":
    unittest.main()
