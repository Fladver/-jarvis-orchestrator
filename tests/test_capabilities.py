from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from jarvis_orchestrator import capabilities
from jarvis_orchestrator.process import ProcessResult


FAKE_SERVER = r'''
import json
import os
from pathlib import Path
import subprocess
import sys
import time

assert sys.argv[1:] == ["app-server"]
home = Path(os.environ["HOME"])
mode = (home / "mode").read_text() if (home / "mode").exists() else "normal"
initialized = False
for line in sys.stdin:
    message = json.loads(line)
    with (home / "requests.jsonl").open("a") as stream:
        stream.write(json.dumps(message) + "\n")
    method = message["method"]
    if method == "initialize":
        assert message["params"]["capabilities"]["explicitGatewayOauth"] is True
        if mode == "hang":
            time.sleep(100)
        if mode == "orphan":
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(100)"])
            (home / "descendant.pid").write_text(str(child.pid))
            time.sleep(100)
        if mode == "flood":
            sys.stdout.write("x" * (1024 * 1024 + 2))
            sys.stdout.flush()
            time.sleep(100)
        if mode == "unexpected":
            print(json.dumps({"id": 900, "method": "account/login/start", "params": {}}), flush=True)
            continue
        result = {"userAgent": "fake-codex"}
    elif method == "initialized":
        initialized = True
        continue
    elif method == "model/list":
        assert initialized
        if mode == "declined":
            print(json.dumps({"id": message["id"], "error": {"code": -32601, "message": "secret-token-should-not-leak"}}), flush=True)
            continue
        cursor = message["params"].get("cursor")
        name = "model-one" if cursor is None else "model-two"
        result = {"data": [{"id": name, "model": name, "displayName": name,
                            "isDefault": cursor is None, "hidden": False,
                            "defaultReasoningEffort": "medium",
                            "supportedReasoningEfforts": [{"reasoningEffort": "medium", "description": "secret-token-should-not-leak"}],
                            "privateField": "secret-token-should-not-leak"}],
                  "nextCursor": "page2" if cursor is None or mode == "loop" else None}
        print("secret-token-should-not-leak", file=sys.stderr, flush=True)
    elif method == "account/rateLimits/read":
        assert initialized
        if mode == "norates":
            print(json.dumps({"id": message["id"], "error": {"code": -32000, "message": "secret-token-should-not-leak"}}), flush=True)
            continue
        result = {"rateLimits": {"limitId": "codex", "primary": {"usedPercent": 25, "windowDurationMins": 300, "resetsAt": 1900000000},
                                  "secondary": None, "privateField": "secret-token-should-not-leak"},
                  "account": {"email": "private@example.invalid"}}
    else:
        raise AssertionError("Unapproved method " + method)
    print(json.dumps({"id": message["id"], "result": result}), flush=True)
'''


class CapabilityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="jarvis-capability-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "isolated home"
        self.home.mkdir()
        self.state = self.root / "state"
        self.fake = self.root / "fake_app_server.py"
        self.fake.write_text(FAKE_SERVER, encoding="utf-8")
        self.options = {"home": self.home, "codex_command": [sys.executable, str(self.fake)], "timeout": 3.0}

    def get(self, refresh=False, **options):
        return capabilities.get_capabilities(self.state, refresh, **(self.options | options))

    def mode(self, value):
        (self.home / "mode").write_text(value)

    def test_default_unknown_is_read_only_without_process_or_auth(self):
        with patch.object(capabilities, "run_process") as run:
            result = self.get()
        run.assert_not_called()
        self.assertIsNone(result["models"])
        self.assertIsNone(result["observed_at"])
        self.assertFalse(self.state.exists())
        self.assertFalse((self.home / ".codex").exists())

    def test_refresh_handshake_pagination_quota_and_private_cache(self):
        result = self.get(True)
        self.assertTrue(result["refresh_succeeded"], result)
        self.assertEqual([model["model"] for model in result["models"]], ["model-one", "model-two"])
        self.assertEqual(result["rate_limits"]["rateLimits"]["primary"]["usedPercent"], 25)
        self.assertFalse(result["access_verified"])
        self.assertFalse(result["prices_known"])
        requests = [json.loads(line) for line in (self.home / "requests.jsonl").read_text().splitlines()]
        self.assertEqual([entry["method"] for entry in requests], ["initialize", "initialized", "model/list", "model/list", "account/rateLimits/read"])
        self.assertEqual(requests[3]["params"]["cursor"], "page2")
        self.assertNotIn("secret-token", json.dumps(result))
        cached = (self.state / "capabilities.json").read_text()
        self.assertNotIn("secret-token", cached)
        self.assertNotIn("private@example", cached)
        with patch.object(capabilities, "run_process") as run:
            second = self.get()
        run.assert_not_called()
        self.assertTrue(second["cached"])
        self.assertEqual(second["observed_at"], result["observed_at"])

    def test_optional_rate_limit_failure_does_not_hide_reported_models(self):
        self.mode("norates")
        result = self.get(True)
        self.assertTrue(result["refresh_succeeded"], result)
        self.assertEqual(len(result["models"]), 2)
        self.assertIsNone(result["rate_limits"])
        self.assertNotIn("secret-token", json.dumps(result))

    def test_unsupported_catalog_stays_unknown_without_inference(self):
        self.mode("declined")
        result = self.get(True)
        self.assertIsNone(result["models"])
        self.assertIsNotNone(result["rate_limits"])
        requests = (self.home / "requests.jsonl").read_text()
        self.assertNotIn("turn/start", requests)
        self.assertNotIn("account/login", requests)

    def test_repeated_pagination_and_unsolicited_auth_are_rejected(self):
        for mode in ("loop", "unexpected"):
            with self.subTest(mode=mode):
                self.mode(mode)
                result = self.get(True)
                self.assertFalse(result["refresh_succeeded"])
                self.assertEqual(result["refresh_error"]["code"], "probe_failed")
                self.assertEqual(result["refresh_error"]["returncode"], 1)
                self.assertGreaterEqual(result["refresh_error"]["duration_seconds"], 0)
                self.assertNotIn("secret-token", json.dumps(result))
                self.assertIsNone(result["models"])
                self.assertFalse((self.state / "capabilities.json").exists())

    def test_failed_refresh_keeps_previous_observation_timestamp(self):
        original = self.get(True)
        self.mode("hang")
        before = time.monotonic()
        result = self.get(True, timeout=0.25)
        self.assertLess(time.monotonic() - before, 5)
        self.assertFalse(result["refresh_succeeded"])
        self.assertEqual(result["refresh_error"]["code"], "timeout")
        self.assertTrue(result["cached"])
        self.assertEqual(result["observed_at"], original["observed_at"])

    def test_output_flood_is_bounded(self):
        self.mode("flood")
        before = time.monotonic()
        result = self.get(True, timeout=1)
        self.assertLess(time.monotonic() - before, 5)
        self.assertFalse(result["refresh_succeeded"])
        self.assertLess(len(json.dumps(result)), 2000)

    def test_cancel_stops_probe_before_account_activity(self):
        result = self.get(True, cancel=lambda: True)
        self.assertFalse(result["refresh_succeeded"])
        self.assertEqual(result["refresh_error"]["code"], "cancelled")
        self.assertFalse((self.home / "requests.jsonl").exists())

    def test_failure_diagnostics_never_copy_untrusted_output(self):
        for code in ("secret-token-should-not-leak", {"private": "secret-token-should-not-leak"}):
            with self.subTest(code=code):
                failed = ProcessResult(
                    7, False, False, False,
                    json.dumps({"error_code": code, "warnings": ["secret-token-should-not-leak"]}),
                    "secret-token-should-not-leak", 1.25,
                )
                with patch.object(capabilities, "run_process", return_value=failed):
                    result = self.get(True)
                self.assertEqual(result["refresh_error"], {
                    "code": "process_exit", "returncode": 7, "duration_seconds": 1.25,
                })
                self.assertNotIn("secret-token", json.dumps(result))
                self.assertFalse((self.state / "capabilities.json").exists())

    def test_timeout_cleans_up_app_server_descendants(self):
        self.mode("orphan")
        result = self.get(True, timeout=0.75)
        self.assertFalse(result["refresh_succeeded"])
        pid = int((self.home / "descendant.pid").read_text())
        if sys.platform.startswith("linux"):
            from jarvis_orchestrator.process import _proc_info
            info = _proc_info(pid)
            self.assertTrue(info is None or info[0] in {"Z", "X"}, info)
        elif os.name == "nt":
            from jarvis_orchestrator.process import process_start_token
            self.assertIsNone(process_start_token(pid))

    def test_different_home_and_modified_cache_are_not_trusted(self):
        self.get(True)
        other = self.root / "other home"
        other.mkdir()
        self.assertIsNone(self.get(home=other)["models"])
        cache = self.state / "capabilities.json"
        document = json.loads(cache.read_text())
        document["data"]["models"][0]["model"] = "invented-model"
        cache.write_text(json.dumps(document))
        self.assertIsNone(self.get()["models"])

    @unittest.skipUnless(os.name == "nt", "Native Windows npm shim regression")
    def test_windows_npm_codex_shim_probes_through_node_without_batch_shell(self):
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
        # This tests npm shim resolution, not startup speed. Cold Node startup
        # on the hosted Windows runner has consumed most of a five-second
        # fixture budget; use the product's normal bounded metadata timeout.
        result = self.get(True, codex_command=str(shim), timeout=20)
        requests_path = self.home / "requests.jsonl"
        methods = ([json.loads(line)["method"] for line in requests_path.read_text().splitlines()]
                   if requests_path.exists() else [])
        self.assertTrue(result["refresh_succeeded"], {"capabilities": result, "requested_methods": methods})
        self.assertEqual(len(result["models"]), 2)
        self.assertEqual(methods, ["initialize", "initialized", "model/list", "model/list", "account/rateLimits/read"])
        self.assertFalse(marker.exists(), "The batch shim must never be interpreted by cmd.exe")


if __name__ == "__main__":
    unittest.main()
