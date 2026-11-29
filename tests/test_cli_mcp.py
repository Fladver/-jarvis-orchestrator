from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from jarvis_orchestrator import cli
from jarvis_orchestrator.mcp import LATEST_PROTOCOL_VERSION, MAX_FRAME_BYTES, MCPServer, _write_frame, serve
from jarvis_orchestrator.models import normalize_definition
from jarvis_orchestrator.storage import Store


PROJECT_ROOT = Path(__file__).resolve().parents[1]
# Native Windows CI can spend more than 20 seconds preparing managed Git
# worktrees before this fixture's trivial worker runs. These are success-path
# budgets; cancellation and deliberately short timeout assertions stay separate.
SUCCESS_RUN_TIMEOUT_SECONDS = 90 if os.name == "nt" else 20
SUCCESS_WORKER_TIMEOUT_SECONDS = 15 if os.name == "nt" else 5
CLI_TIMEOUT_SECONDS = max(30, SUCCESS_RUN_TIMEOUT_SECONDS + 5)


def workflow():
    return {
        "name": "cli-fixture",
        "backend": {"kind": "command"},
        "policy": {"sandbox": "workspace-write"},
        "limits": {"run_timeout_seconds": SUCCESS_RUN_TIMEOUT_SECONDS,
                   "worker_timeout_seconds": SUCCESS_WORKER_TIMEOUT_SECONDS},
        "tasks": [{"id": "implement", "write": True,
                   "command": [sys.executable, "-c", "from pathlib import Path; Path('result.txt').write_text('verified\\n')"]}],
        "checks": [{"argv": [sys.executable, "-c", "from pathlib import Path; assert Path('result.txt').read_text() == 'verified\\n'"],
                    "timeout_seconds": SUCCESS_WORKER_TIMEOUT_SECONDS}],
    }


def rpc(method, params=None, request_id=1):
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def initialize(server, version=LATEST_PROTOCOL_VERSION):
    return server.handle(rpc("initialize", {"protocolVersion": version, "capabilities": {},
                                             "clientInfo": {"name": "test-client", "version": "1"}}))


def tool_value(response):
    return json.loads(response["result"]["content"][0]["text"])


class InterfaceCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.state = self.root / "state"
        self.definition = self.root / "workflow.json"
        self.definition.write_text(json.dumps(workflow()), encoding="utf-8")
        self.environment = os.environ.copy()
        self.environment.pop("JARVIS_CHILD", None)
        self.environment.pop("JARVIS_ORCHESTRATOR_CHILD", None)
        self.environment["JARVIS_STATE_DIR"] = str(self.state)

    def command(self, *arguments, env=None, input=None):
        try:
            return subprocess.run([sys.executable, "-m", "jarvis_orchestrator", *map(str, arguments)],
                                  cwd=PROJECT_ROOT, env=env or self.environment, input=input,
                                  capture_output=True, text=True, timeout=CLI_TIMEOUT_SECONDS, check=False)
        except subprocess.TimeoutExpired as error:
            self.fail(f"CLI {arguments!r} exceeded its {CLI_TIMEOUT_SECONDS}s outer budget; "
                      f"stdout={error.stdout!r}; stderr={error.stderr!r}")

    def project(self):
        repo = self.root / "repo"
        repo.mkdir()
        (repo / "source.txt").write_text("original\n", encoding="utf-8")
        for argv in (["git", "init", "--quiet"], ["git", "add", "source.txt"],
                     ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--quiet", "-m", "base"]):
            subprocess.run(argv, cwd=repo, capture_output=True, check=True)
        return repo


class CLIBasicTests(InterfaceCase):
    def test_validate_normalizes_without_opening_state(self):
        result = self.command("validate", self.definition)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        value = json.loads(result.stdout)
        self.assertTrue(value["valid"])
        self.assertEqual(value["definition"]["roles"]["reviewer"]["reasoning_effort"], "high")
        self.assertFalse(self.state.exists())
        self.assertEqual(result.stderr, "")

    def test_invalid_cli_and_non_json_workflow_return_json_errors(self):
        for arguments in (("unknown-command",), ("create",), ("--unknown-flag",)):
            with self.subTest(arguments=arguments):
                result = self.command(*arguments)
                self.assertEqual(result.returncode, 2)
                self.assertIn("error", json.loads(result.stdout))
                self.assertEqual(result.stderr, "")
        for value in ('{"name":"a","name":"b"}', '{"name":NaN}', 'not-json', '[]'):
            with self.subTest(value=value):
                self.definition.write_text(value, encoding="utf-8")
                result = self.command("validate", self.definition)
                self.assertEqual(result.returncode, 2)
                self.assertIn("error", json.loads(result.stdout))

    def test_oversized_workflow_is_rejected(self):
        self.definition.write_bytes(b" " * (cli.MAX_DEFINITION_BYTES + 1))
        result = self.command("validate", self.definition)
        self.assertEqual(result.returncode, 2)
        self.assertIn("1 MiB", json.loads(result.stdout)["error"]["message"])

    def test_missing_file_and_nonencodable_input_errors_remain_json(self):
        result = self.command("validate", self.root / "missing.json")
        self.assertEqual(result.returncode, 2)
        self.assertIn("Unable to read", json.loads(result.stdout)["error"]["message"])
        raw = workflow()
        raw["bad\ud800"] = True
        self.definition.write_text(json.dumps(raw), encoding="utf-8")
        result = self.command("validate", self.definition)
        self.assertEqual(result.returncode, 2)
        self.assertIn("unknown fields", json.loads(result.stdout)["error"]["message"])
        self.assertEqual(result.stderr, "")

    def test_initialize_and_state_directory_override(self):
        result = self.command("init", "--global-workers", "3")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["global_workers"], 3)
        self.assertTrue((self.state / "state.sqlite3").is_file())
        alternate = self.root / "alternate-state"
        result = self.command("--state-dir", alternate, "list")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout), {"runs": []})
        self.assertTrue((alternate / "state.sqlite3").is_file())
        invalid = self.command("init", "--global-workers", "0")
        self.assertEqual(invalid.returncode, 2)

    def test_worker_cannot_mutate_orchestrator_state(self):
        env = dict(self.environment, JARVIS_CHILD="1")
        commands = [
            ("init",), ("create", str(self.definition), "--repo", str(self.root)),
            ("start", str(self.definition), "--repo", str(self.root)),
            ("run", "a" * 32), ("resume", "a" * 32), ("cancel", "a" * 32),
            ("export", "a" * 32, "--output", str(self.root / "patch")),
        ]
        for args in commands:
            with self.subTest(command=args[0]):
                result = self.command(*args, env=env)
                self.assertEqual(result.returncode, 2)
                self.assertIn("inside a Jarvis worker", json.loads(result.stdout)["error"]["message"])
                self.assertFalse(self.state.exists())
        result = self.command("validate", self.definition, env=env)
        self.assertEqual(result.returncode, 0)

    def test_doctor_only_runs_version_and_help_probes(self):
        calls = []

        def probe(argv):
            calls.append(argv)
            output = "--ignore-user-config --json --output-last-message --sandbox" if argv[-1] == "--help" else "tool-version 1"
            return True, output

        with patch.object(cli.shutil, "which", side_effect=lambda name: "/tools/" + name), patch.object(cli, "_probe", side_effect=probe):
            value = cli.doctor()
        self.assertTrue(value["ok"])
        self.assertEqual(calls, [["/tools/git", "--version"], ["/tools/codex", "--version"], ["/tools/codex", "exec", "--help"]])
        self.assertNotIn("environment", value)
        with patch.object(cli.shutil, "which", return_value=None), patch.object(cli, "_probe") as run:
            self.assertFalse(cli.doctor()["ok"])
            run.assert_not_called()


class CLIExecutionTests(InterfaceCase):
    def register(self, repo):
        result = self.command("create", self.definition, "--repo", repo)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        value = json.loads(result.stdout)
        self.assertEqual(value["status"], "queued")
        return value["id"]

    def test_create_run_resume_status_list_and_export_preserve_source(self):
        repo = self.project()
        run_id = self.register(repo)
        result = self.command("run", run_id)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        value = json.loads(result.stdout)
        self.assertEqual(value["status"], "accepted")
        self.assertEqual(value["attempt_count"], 1)
        self.assertFalse((repo / "result.txt").exists())
        self.assertEqual((repo / "source.txt").read_text(), "original\n")
        self.assertTrue(value["checks"])
        resumed = self.command("resume", run_id)
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertEqual(json.loads(resumed.stdout)["attempt_count"], 1)
        status = self.command("status", run_id)
        self.assertEqual(json.loads(status.stdout)["status"], "accepted")
        listed = self.command("list")
        self.assertEqual(json.loads(listed.stdout)["runs"][0]["id"], run_id)
        destination = self.root / "review.patch"
        exported = self.command("export", run_id, "--output", destination)
        self.assertEqual(exported.returncode, 0, exported.stdout + exported.stderr)
        self.assertEqual(Path(json.loads(exported.stdout)["patch"]), destination.resolve())
        self.assertIn("result.txt", destination.read_text())

    def test_failed_final_check_is_nonzero_and_not_accepted(self):
        raw = workflow()
        raw["checks"] = [{"argv": [sys.executable, "-c", "raise SystemExit(7)"]}]
        self.definition.write_text(json.dumps(raw))
        result = self.command("start", self.definition, "--repo", self.project())
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "failed")

    def test_live_coordinator_lock_has_distinct_exit_code(self):
        run_id = self.register(self.project())
        store = Store(self.state)
        with store.run_lock(run_id):
            result = self.command("run", run_id)
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["error"]["type"], "LockedRun")

    def test_unknown_run_and_cancel_request_are_observable(self):
        unknown = self.command("status", "0" * 32)
        self.assertEqual(unknown.returncode, 2)
        self.assertIn("Unknown run", json.loads(unknown.stdout)["error"]["message"])
        run_id = self.register(self.project())
        cancelled = self.command("cancel", run_id)
        self.assertEqual(cancelled.returncode, 0)
        self.assertTrue(json.loads(cancelled.stdout)["cancel_requested"])

    def test_cancel_stays_sticky_until_explicit_resume(self):
        run_id = self.register(self.project())
        self.assertEqual(self.command("cancel", run_id).returncode, 0)
        cancelled = self.command("run", run_id)
        self.assertEqual(cancelled.returncode, 130, cancelled.stdout + cancelled.stderr)
        self.assertEqual(json.loads(cancelled.stdout)["status"], "cancelled")
        self.assertEqual(json.loads(cancelled.stdout)["attempt_count"], 0)
        still_cancelled = self.command("run", run_id)
        self.assertEqual(still_cancelled.returncode, 130)
        resumed = self.command("resume", run_id)
        self.assertEqual(resumed.returncode, 0,
                         f"Resume run budget: {SUCCESS_RUN_TIMEOUT_SECONDS}s; " + resumed.stdout + resumed.stderr)
        self.assertEqual(json.loads(resumed.stdout)["status"], "accepted")


class MCPProtocolTests(InterfaceCase):
    def test_protocol_negotiation_and_tool_boundary(self):
        server = MCPServer(self.state)
        self.assertEqual(initialize(server, "2024-11-05")["result"]["protocolVersion"], "2024-11-05")
        fallback = initialize(MCPServer(self.state), "unrecognized-future-version")
        self.assertEqual(fallback["result"]["protocolVersion"], LATEST_PROTOCOL_VERSION)
        listing = server.handle(rpc("tools/list"))["result"]["tools"]
        self.assertEqual({tool["name"] for tool in listing}, {"validate", "status", "list", "start", "resume", "cancel",
                                                            "projects", "plan", "plan_status", "execute", "apply", "history"})
        for tool in listing:
            self.assertFalse(tool["inputSchema"]["additionalProperties"])
            if tool["name"] in {"start", "resume"}:
                self.assertEqual(set(tool["inputSchema"]["properties"]), {"run_id"})
        self.assertFalse(self.state.exists())

    def test_validation_cannot_register_or_execute_a_workflow(self):
        server = MCPServer(self.state)
        initialize(server)
        with patch("subprocess.Popen") as spawn:
            response = server.handle(rpc("tools/call", {"name": "validate", "arguments": {"definition": workflow()}}))
            self.assertTrue(tool_value(response)["valid"])
            self.assertNotIn("definition", tool_value(response))
            invalid = workflow()
            invalid["checks"] = []
            response = server.handle(rpc("tools/call", {"name": "validate", "arguments": {"definition": invalid}}))
            self.assertTrue(response["result"]["isError"])
            spawn.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_tools_reject_raw_commands_unknown_fields_and_path_ids(self):
        server = MCPServer(self.state)
        initialize(server)
        bad_arguments = [
            {"run_id": "a" * 32, "definition": workflow()}, {"run_id": "a" * 32, "repo": str(self.root)},
            {"run_id": "a" * 32, "argv": ["sh", "-c", "echo not-allowed"]},
            {"run_id": "../../outside"}, {"run_id": True}, {"run_id": None}, {},
        ]
        with patch("subprocess.Popen") as spawn:
            for arguments in bad_arguments:
                response = server.handle(rpc("tools/call", {"name": "start", "arguments": arguments}))
                self.assertEqual(response["error"]["code"], -32602, response)
            response = server.handle(rpc("tools/call", {"name": "create", "arguments": {"definition": workflow()}}))
            self.assertEqual(response["error"]["code"], -32602)
            spawn.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_notifications_do_not_execute_tools_and_children_cannot_mutate(self):
        server = MCPServer(self.state)
        self.assertEqual(server.handle(rpc("ping", request_id="ping"))["result"], {})
        self.assertEqual(server.handle(rpc("tools/list"))["error"]["code"], -32000)
        initialize(server)
        notification = rpc("tools/call", {"name": "start", "arguments": {"run_id": "a" * 32}})
        del notification["id"]
        with patch("subprocess.Popen") as spawn, patch.dict(os.environ, {"JARVIS_CHILD": "1"}):
            self.assertIsNone(server.handle(notification))
            for name in ("start", "resume", "cancel"):
                response = server.handle(rpc("tools/call", {"name": name, "arguments": {"run_id": "a" * 32}}))
                self.assertTrue(response["result"]["isError"])
                self.assertIn("inside a Jarvis worker", tool_value(response)["error"]["message"])
            spawn.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_malformed_and_oversized_frames_are_nonfatal(self):
        frames = [b"not-json\n", b"\xff\n", b'{"jsonrpc":"2.0","id":1,"id":2,"method":"ping"}\n',
                  b'{"jsonrpc":"2.0","id":NaN,"method":"ping"}\n',
                  b"x" * (MAX_FRAME_BYTES + 500) + b"\n",
                  json.dumps(rpc("ping", request_id="still-alive")).encode() + b"\n"]
        output = io.BytesIO()
        result = serve(self.state, io.BytesIO(b"".join(frames)), output)
        self.assertEqual(result, 0)
        responses = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(len(responses), 6)
        self.assertTrue(all(response["error"]["code"] == -32700 for response in responses[:-1]))
        self.assertEqual(responses[-1], {"jsonrpc": "2.0", "id": "still-alive", "result": {}})
        self.assertFalse(self.state.exists())

    def test_invalid_request_ids_batch_and_unknown_methods_are_rejected(self):
        server = MCPServer(self.state)
        initialize(server)
        for value in (None, True, False, 1.5, [], {}):
            response = server.handle(rpc("ping", request_id=value))
            self.assertEqual(response["error"]["code"], -32600)
        self.assertEqual(server.handle([rpc("ping")])["error"]["code"], -32600)
        self.assertEqual(server.handle(rpc("unknown"))["error"]["code"], -32601)

    def test_escaped_surrogate_request_id_does_not_break_stdio(self):
        requests = [rpc("ping", request_id="\ud800"), rpc("ping", request_id=2)]
        output = io.BytesIO()
        serve(self.state, io.BytesIO("".join(json.dumps(message) + "\n" for message in requests).encode()), output)
        responses = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(responses[0]["id"], "\ud800")
        self.assertEqual(responses[1]["id"], 2)

    def test_oversized_results_and_request_ids_do_not_escape_frame_limit(self):
        for request_id in (1, "\ud800" * (MAX_FRAME_BYTES // 5)):
            output = io.BytesIO()
            _write_frame(output, {"jsonrpc": "2.0", "id": request_id, "result": {"data": "x" * MAX_FRAME_BYTES}})
            self.assertLessEqual(len(output.getvalue()), MAX_FRAME_BYTES)
            self.assertEqual(json.loads(output.getvalue())["error"]["code"], -32603)

    def test_real_stdio_has_only_protocol_frames(self):
        messages = [rpc("initialize", {"protocolVersion": LATEST_PROTOCOL_VERSION, "capabilities": {},
                                        "clientInfo": {"name": "integration-test", "version": "1"}}),
                    {"jsonrpc": "2.0", "method": "notifications/initialized"}, rpc("tools/list", request_id=2),
                    rpc("tools/call", {"name": "validate", "arguments": {"definition": workflow()}}, request_id=3)]
        result = self.command("mcp", input="".join(json.dumps(message) + "\n" for message in messages))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        responses = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([response["id"] for response in responses], [1, 2, 3])
        self.assertTrue(tool_value(responses[-1])["valid"])
        self.assertFalse(self.state.exists())


class MCPExecutionTests(InterfaceCase):
    def test_background_launch_uses_registered_definition_and_reports_launched(self):
        from jarvis_orchestrator.engine import Engine
        repo = self.project()
        store = Store(self.state)
        run_id = Engine(store).create(normalize_definition(workflow()), repo)
        server = MCPServer(self.state)
        initialize(server)
        with patch.dict(os.environ, self.environment, clear=True):
            response = server.handle(rpc("tools/call", {"name": "start", "arguments": {"run_id": run_id}}))
        self.assertFalse(response["result"]["isError"], response)
        value = tool_value(response)
        self.assertEqual(value["status"], "launched")
        self.assertEqual(value["run_id"], run_id)
        child = server._children[-1]
        def cleanup_child():
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
        self.addCleanup(cleanup_child)
        launcher = store.run_dir(run_id) / "launcher.log"
        wait_timeout = SUCCESS_RUN_TIMEOUT_SECONDS + 5
        try:
            code = child.wait(timeout=wait_timeout)
        except subprocess.TimeoutExpired:
            self.fail(f"Background coordinator exceeded its {wait_timeout}s outer budget; "
                      f"run={store.status(run_id)!r}; launcher={launcher.read_text(encoding='utf-8')!r}")
        self.assertEqual(code, 0, f"Run budget: {SUCCESS_RUN_TIMEOUT_SECONDS}s; "
                         + launcher.read_text(encoding="utf-8"))
        self.assertEqual(store.status(run_id)["status"], "accepted")
        self.assertFalse((repo / "result.txt").exists())
        if os.name == "posix":
            self.assertEqual(launcher.stat().st_mode & 0o777, 0o600)
        status = server.handle(rpc("tools/call", {"name": "status", "arguments": {"run_id": run_id}}))
        self.assertEqual(tool_value(status)["status"], "accepted")

    def test_unknown_run_does_not_spawn_a_coordinator(self):
        server = MCPServer(self.state)
        initialize(server)
        with patch("subprocess.Popen") as spawn:
            response = server.handle(rpc("tools/call", {"name": "start", "arguments": {"run_id": "a" * 32}}))
            self.assertTrue(response["result"]["isError"])
            self.assertIn("Unknown run", tool_value(response)["error"]["message"])
            spawn.assert_not_called()


if __name__ == "__main__":
    unittest.main()
