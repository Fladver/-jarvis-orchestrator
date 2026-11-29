import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from jarvis_orchestrator.codex import extract_usage, worker_environment
from jarvis_orchestrator.process import process_start_token, run_process, stop_owned_process


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux/WSL process identity required")
class ProcessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="jarvis-process-test-")
        self.root = Path(self.temp.name)
        self.env = worker_environment(source={"PATH": os.environ.get("PATH", "")})

    def tearDown(self):
        self.temp.cleanup()

    def invoke(self, script, **kwargs):
        return run_process([sys.executable, "-c", script], cwd=self.root, env=self.env,
                           log_dir=self.root / "logs", timeout=kwargs.pop("timeout", 3), **kwargs)

    def test_usage_is_delivered_before_failed_exit(self):
        events = []
        result = self.invoke(
            "import json,sys; print(json.dumps({'type':'turn.completed','usage':{'input_tokens':80,'cached_input_tokens':50,'output_tokens':20}}),flush=True); sys.exit(7)",
            on_json_event=events.append,
        )
        self.assertEqual(result.returncode, 7)
        self.assertEqual([extract_usage(event) for event in events], [100])
        self.assertIn("turn.completed", (self.root / "logs/stdout.log").read_text())

    def test_json_event_without_trailing_newline_is_delivered(self):
        events = []
        result = self.invoke("import sys; sys.stdout.write('{\"type\":\"turn.completed\",\"usage\":{\"total_tokens\":5}}')", on_json_event=events.append)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(extract_usage(events[0]), 5)

    def test_timeout_terminates_descendant_ignoring_term(self):
        marker = self.root / "survived"
        child = "import pathlib,signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(0.9); pathlib.Path(%r).write_text('bad')" % str(marker)
        parent = "import subprocess,sys,time,signal; signal.signal(signal.SIGTERM,signal.SIG_IGN); subprocess.Popen([sys.executable,'-c',%r],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); time.sleep(10)" % child
        result = self.invoke(parent, timeout=0.2)
        self.assertTrue(result.timed_out)
        self.assertNotEqual(result.returncode, 0)
        time.sleep(0.65)
        self.assertFalse(marker.exists())

    def test_normal_parent_exit_also_terminates_background_child(self):
        marker = self.root / "survived"
        child = "import pathlib,time; time.sleep(0.4); pathlib.Path(%r).write_text('bad')" % str(marker)
        parent = "import subprocess,sys; p=subprocess.Popen([sys.executable,'-c',%r],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); print(p.pid,flush=True)" % child
        result = self.invoke(parent)
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.stdout_tail.strip().isdigit())
        time.sleep(0.5)
        self.assertFalse(marker.exists())

    def test_cancel_is_observed_and_process_stops(self):
        began = time.monotonic()
        spawned = []
        result = self.invoke("import time; time.sleep(10)",
                             cancel=lambda: time.monotonic() - began > 0.1,
                             on_spawn=lambda pid, token: spawned.append((pid, token)))
        self.assertTrue(result.cancelled)
        self.assertFalse(result.timed_out)
        self.assertIsNone(process_start_token(spawned[0][0]))

    def test_cancel_before_spawn_does_not_execute_command(self):
        marker = self.root / "unexpected"
        result = self.invoke("from pathlib import Path; Path(%r).touch()" % str(marker), cancel=lambda: True)
        self.assertTrue(result.cancelled)
        self.assertFalse(marker.exists())

    def test_callback_failure_cleans_up_then_propagates(self):
        spawned = []
        def fail(_):
            raise RuntimeError("receipt storage failed")
        with self.assertRaisesRegex(RuntimeError, "receipt storage failed"):
            self.invoke("import time; print('{\"event\":1}',flush=True); time.sleep(10)",
                        on_json_event=fail, on_spawn=lambda p,t: spawned.append((p,t)))
        self.assertIsNone(process_start_token(spawned[0][0]))

    def test_spawn_callback_failure_cannot_leave_untracked_worker(self):
        spawned = []
        marker = self.root / "executed-before-ownership"
        def fail(pid, token):
            spawned.append((pid, token))
            # Give an ungated target ample time to expose the original race.
            time.sleep(0.1)
            raise RuntimeError("claim no longer owned")
        with self.assertRaisesRegex(RuntimeError, "claim no longer owned"):
            self.invoke("from pathlib import Path; import time; Path(%r).touch(); time.sleep(10)" % str(marker),
                        on_spawn=fail)
        self.assertIsNone(process_start_token(spawned[0][0]))
        self.assertFalse(marker.exists())

    def test_gate_preserves_pid_argv_environment_cwd_and_stdin_after_durable_receipt(self):
        receipt = self.root / "durable-receipt.json"
        environment = {**self.env, "LC_CTYPE": "C.UTF-8", "CUSTOM_VALUE": "literal $() and spaces"}
        script = """import json,os,sys
from pathlib import Path
receipt=json.loads(Path('durable-receipt.json').read_text())
assert receipt['pid']==os.getpid()
print(json.dumps({'pid':os.getpid(),'session':os.getsid(0),'cwd':os.getcwd(),
 'argv':sys.argv[1:],'env':dict(os.environ),'stdin':sys.stdin.read(),
 'start':Path('/proc/self/stat').read_text().rsplit(')',1)[1].split()[19]}))
"""

        def persist(pid, token):
            receipt.write_text(json.dumps({"pid": pid, "token": token}), encoding="utf-8")

        result = run_process([sys.executable, "-c", script, "literal $(no shell)", ""],
                             cwd=self.root, env=environment, log_dir=self.root / "logs", timeout=3,
                             stdin_text="original prompt\nsecond line", on_spawn=persist)
        self.assertEqual(result.returncode, 0, result.stderr_tail)
        target = json.loads(result.stdout_tail)
        saved = json.loads(receipt.read_text(encoding="utf-8"))
        self.assertEqual(target["pid"], saved["pid"])
        self.assertEqual(target["session"], saved["pid"])
        self.assertEqual(target["start"], saved["token"].rsplit(":", 1)[1])
        self.assertEqual(target["cwd"], str(self.root))
        self.assertEqual(target["argv"], ["literal $(no shell)", ""])
        self.assertEqual(target["env"], environment)
        self.assertEqual(target["stdin"], "original prompt\nsecond line")

    def test_cancellation_during_durable_callback_never_releases_target(self):
        marker = self.root / "unwanted-target"
        cancel_requested = []
        result = self.invoke("from pathlib import Path; Path(%r).touch()" % str(marker),
                             cancel=lambda: bool(cancel_requested),
                             on_spawn=lambda pid, token: cancel_requested.append(True))
        self.assertTrue(result.cancelled)
        self.assertFalse(marker.exists())

    def test_timeout_during_durable_callback_never_releases_target(self):
        marker = self.root / "unwanted-target"
        result = self.invoke("from pathlib import Path; Path(%r).touch()" % str(marker),
                             timeout=0.03, on_spawn=lambda pid, token: time.sleep(0.06))
        self.assertTrue(result.timed_out)
        self.assertFalse(marker.exists())

    def test_stopped_gate_with_large_payload_still_obeys_timeout(self):
        marker = self.root / "unexpected-target"
        result = run_process([sys.executable, "-c", "from pathlib import Path; Path(%r).touch()" % str(marker)],
                             cwd=self.root, env={**self.env, "LARGE_VALUE": "x" * 100000},
                             log_dir=self.root / "logs", timeout=0.08,
                             on_spawn=lambda pid, token: os.kill(pid, signal.SIGSTOP))
        self.assertTrue(result.timed_out)
        self.assertLess(result.duration, 2)
        self.assertFalse(marker.exists())

    def test_coordinator_death_before_gate_release_does_not_execute_target(self):
        script = """import json,os,signal,sys
from pathlib import Path
from jarvis_orchestrator.process import run_process
root=Path(sys.argv[1])
def persist(pid, token):
    (root/'gated.json').write_text(json.dumps({'pid':pid,'token':token}))
    print('gated',flush=True)
    signal.pause()
run_process([sys.executable,'-c',"from pathlib import Path; Path('unexpected-target').touch()"],
            cwd=root,env={'PATH':os.environ.get('PATH','')},log_dir=root/'logs',timeout=10,on_spawn=persist)
"""
        supervisor = subprocess.Popen([sys.executable, "-c", script, str(self.root)],
                                      cwd=Path(__file__).resolve().parents[1],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                      start_new_session=True)
        identity = None
        try:
            readable, _, _ = select.select([supervisor.stdout], [], [], 5)
            self.assertTrue(readable, "Coordinator fixture never reached its durable callback")
            self.assertEqual(supervisor.stdout.readline().strip(), "gated")
            identity = json.loads((self.root / "gated.json").read_text(encoding="utf-8"))
            supervisor.kill()
            supervisor.wait(timeout=5)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    state = Path(f"/proc/{identity['pid']}/stat").read_text().rsplit(")", 1)[1].split()[0]
                except (FileNotFoundError, ProcessLookupError):
                    break
                if state in {"Z", "X"}:
                    break
                time.sleep(0.01)
            else:
                self.fail("Execution gate survived coordinator EOF")
            self.assertFalse((self.root / "unexpected-target").exists())
        finally:
            if supervisor.poll() is None:
                supervisor.kill()
            supervisor.communicate(timeout=5)
            if identity is not None:
                stop_owned_process(identity["pid"], identity["token"])

    def test_missing_target_executable_reports_worker_failure(self):
        result = run_process([str(self.root / "missing-program")], cwd=self.root, env=self.env,
                             log_dir=self.root / "logs", timeout=3)
        self.assertEqual(result.returncode, 127)
        self.assertIn("not found", result.stderr_tail)

    def test_no_newline_output_is_bounded_on_disk_and_in_memory(self):
        result = self.invoke("import os,time; os.write(1,b'x'*500000); time.sleep(10)", max_output_bytes=4096,
                             on_json_event=lambda _: None)
        self.assertTrue(result.output_limit)
        self.assertLessEqual(len(result.stdout_tail), 4096)
        paths = [self.root / "logs/stdout.log", self.root / "logs/stderr.log"]
        self.assertLessEqual(sum(p.stat().st_size for p in paths), 4096)
        self.assertLess(result.duration, 3)

    def test_input_and_output_are_drained_without_blocking_each_other(self):
        text = "a" * 400000
        script = "import os,sys; os.write(1,b'x'*100000); data=sys.stdin.read(); print('\\nLEN='+str(len(data)))"
        result = self.invoke(script, stdin_text=text, max_output_bytes=200000)
        self.assertEqual(result.returncode, 0)
        self.assertIn("LEN=400000", result.stdout_tail)

    def test_logs_are_not_overwritten(self):
        self.invoke("print('original')")
        with self.assertRaises(FileExistsError):
            self.invoke("print('replacement')")
        self.assertEqual((self.root / "logs/stdout.log").read_text().strip(), "original")

    def test_recovery_refuses_reused_identity_and_stops_matching_owner(self):
        child = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(10)"], start_new_session=True,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            token = process_start_token(child.pid)
            self.assertIsNotNone(token)
            self.assertFalse(stop_owned_process(child.pid, token + "-wrong"))
            self.assertIsNone(child.poll())
            self.assertTrue(stop_owned_process(child.pid, token))
            child.wait(timeout=2)
        finally:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()

    def test_recovery_refuses_missing_leader_with_live_group(self):
        script = "import subprocess,sys; p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(5)'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); print(p.pid,flush=True)"
        parent = subprocess.Popen([sys.executable, "-c", script], start_new_session=True,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        try:
            descendant = int(parent.stdout.readline().strip())
            parent.wait(timeout=2)
            self.assertIsNotNone(process_start_token(descendant))
            self.assertFalse(stop_owned_process(parent.pid, "stale-leader-token"))
        finally:
            try:
                os.killpg(parent.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            if parent.poll() is None:
                parent.wait(timeout=2)
            parent.stdout.close()

    def test_recovery_never_signals_current_unowned_group(self):
        self.assertFalse(stop_owned_process(os.getpid(), process_start_token(os.getpid())))


if __name__ == "__main__":
    unittest.main()
