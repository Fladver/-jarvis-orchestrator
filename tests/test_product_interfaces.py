"""Product MCP/CLI paths with real Git and background fake-Codex workers.

No model account, authentication state, user home or external toolchain is used.
"""
from __future__ import annotations

from contextlib import closing, redirect_stdout
import errno
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from jarvis_orchestrator import cli
from jarvis_orchestrator.mcp import MCPServer, _write_frame
from jarvis_orchestrator.service import ProjectService
from jarvis_orchestrator.storage import Store
from test_cli_mcp import initialize, rpc, tool_value


# The two-worker product path includes multiple managed Git checkouts. Native
# Windows CI needs room for setup before checking actual worker/check behavior.
PRODUCT_RUN_TIMEOUT_SECONDS = 90 if os.name == 'nt' else 15
PRODUCT_WORKER_TIMEOUT_SECONDS = 15 if os.name == 'nt' else 5


_FAKE_CODEX = '''import json, os, subprocess, sys
from pathlib import Path
prompt = sys.stdin.read()
record = Path(sys.argv[1])
original_head = sys.argv[2]
task = os.environ["JARVIS_TASK_ID"]
with record.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps({"task": task, "pid": os.getpid(), "attempt": os.environ["JARVIS_ATTEMPT_NUMBER"]}) + "\\n")
output = Path(sys.argv[sys.argv.index("--output-last-message") + 1])
print(json.dumps({"type": "turn.started"}), flush=True)
if task == "jarvis-review":
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    diff = subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, "diff", "--no-ext-diff", "--no-textconv",
                           original_head + "..HEAD", "--", "value.txt"],
                          check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=environment).stdout
    passed = original_head in prompt and "+42" in diff and Path("value.txt").read_text() == "42"
    report = {"verdict": "pass" if passed else "changes_requested", "summary": "Inspected original-base diff and candidate value",
              "findings": [] if passed else ["Candidate value or original review baseline was missing"]}
    output.write_text(json.dumps(report), encoding="utf-8")
else:
    Path("value.txt").write_text("42", encoding="utf-8")
    output.write_text("Implemented value 42 in the candidate checkout.", encoding="utf-8")
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 2}}), flush=True)
'''


def _isolated_environment(root):
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith(('JARVIS_', 'GIT_'))
                   and key not in {'OPENAI_API_KEY', 'AZURE_OPENAI_API_KEY', 'AZURE_OPENAI_ENDPOINT', 'PYTHONPATH'}}
    environment.update(HOME=str(root / 'home'), USERPROFILE=str(root / 'home'),
                       CODEX_HOME=str(root / 'home' / '.codex'),
                       GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0',
                       PYTHONDONTWRITEBYTECODE='1')
    return environment


class ProductMCPInterfaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='jarvis-product-mcp-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        environment = patch.dict(os.environ, _isolated_environment(self.root), clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.repo = self.root / 'project with spaces'
        self.repo.mkdir()
        (self.repo / 'tests').mkdir()
        (self.repo / 'value.txt').write_text('0', encoding='utf-8')
        (self.repo / 'AGENTS.md').write_text('Keep the value in a plain text file.\n', encoding='utf-8')
        (self.repo / 'tests/test_value.py').write_text(
            'import unittest\nfrom pathlib import Path\nclass Value(unittest.TestCase):\n'
            '    def test_requested_value(self):\n        self.assertEqual(Path("value.txt").read_text(), "42")\n',
            encoding='utf-8')
        self.git('init', '--quiet')
        # This fixture explicitly suppresses ambient Git config. Make its
        # literal-byte policy repository-local so managed Git sees the same
        # choice when it safely preserves the user's line-ending defaults.
        self.git('config', 'core.autocrlf', 'false')
        self.git('add', '.')
        self.git('commit', '--quiet', '-m', 'fixture base')
        self.base = self.git('rev-parse', 'HEAD').strip()
        self.worker = self.root / 'fake_codex.py'
        self.worker.write_text(_FAKE_CODEX, encoding='utf-8')
        self.invocations = self.root / 'worker-invocations.jsonl'
        self.store = Store(self.root / 'state')
        self.service = ProjectService(self.store)
        self.profile = self.service.enroll(
            self.repo, backend={'kind': 'codex', 'argv': [sys.executable, str(self.worker), str(self.invocations), self.base]},
            limits={'run_timeout_seconds': PRODUCT_RUN_TIMEOUT_SECONDS,
                    'worker_timeout_seconds': PRODUCT_WORKER_TIMEOUT_SECONDS})
        self.server = self.new_server()
        self.coordinators = []
        self.addCleanup(self.cleanup_coordinators)

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), '-c', 'core.hooksPath=' + os.devnull,
                               '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', *args],
                              check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True).stdout

    def new_server(self):
        server = MCPServer(self.store.state_dir)
        response = initialize(server)
        self.assertNotIn('error', response)
        return server

    def call(self, name, arguments=None, *, server=None):
        response = (server or self.server).handle(rpc('tools/call', {'name': name, 'arguments': arguments or {}}))
        self.assertNotIn('error', response, response)
        self.assertFalse(response['result']['isError'], response)
        return tool_value(response)

    def cleanup_coordinators(self):
        # Keep failed assertions from leaving an owned coordinator/worker behind.
        for run in self.store.list_runs():
            if run['status'] in {'queued', 'running'}:
                self.store.request_cancel(run['id'])
        for child in self.coordinators:
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)

    def assert_rejected(self, name, arguments):
        response = self.server.handle(rpc('tools/call', {'name': name, 'arguments': arguments}))
        # A malformed call must be a structured protocol/tool error, never an
        # uncaught TypeError or a successfully persisted executable plan.
        json.dumps(response, allow_nan=False)
        if 'error' in response:
            self.assertEqual(response['error']['code'], -32602, response)
        else:
            self.assertTrue(response['result']['isError'], response)
            self.assertNotEqual(tool_value(response)['error']['type'], 'TypeError')

    def plan_count(self):
        with closing(self.store._connect()) as db:
            return db.execute('SELECT COUNT(*) FROM product_plans').fetchone()[0]

    def test_projects_plan_background_execute_status_and_apply_real_verified_result(self):
        projects = self.call('projects')['projects']
        self.assertEqual([project['id'] for project in projects], [self.profile['id']])
        self.assertIn('python-unittest', [check['id'] for check in projects[0]['checks']])
        plan = self.call('plan', {'project_id': self.profile['id'], 'goal': 'Set the value to 42 and preserve its test.'})
        self.assertIsNone(plan['run_id'])
        self.assertEqual(plan['base_head'], self.base)
        self.assertEqual(self.store.list_runs(), [])
        self.assertFalse(self.invocations.exists())

        launched = self.call('execute', {'plan_id': plan['plan_id']})
        self.coordinators.extend(self.server._children)
        self.assertEqual(launched['status'], 'launched')
        run_id = launched['run_id']
        second_session = self.new_server()
        repeated = self.call('execute', {'plan_id': plan['plan_id']}, server=second_session)
        self.coordinators.extend(second_session._children)
        self.assertEqual(repeated['run_id'], run_id)
        self.assertIn(repeated['status'], {'already_running', 'accepted'})
        self.assertEqual(len(self.store.list_runs()), 1)

        poll_timeout = PRODUCT_RUN_TIMEOUT_SECONDS + 5
        deadline = time.monotonic() + poll_timeout
        launcher_log = self.store.run_dir(run_id) / 'launcher.log'
        while True:
            status = self.call('status', {'run_id': run_id})
            if status['status'] not in {'queued', 'running'}:
                break
            if time.monotonic() >= deadline:
                self.fail(f'Background product run exceeded its {poll_timeout}s outer polling budget '
                          f'(run budget {PRODUCT_RUN_TIMEOUT_SECONDS}s): {json.dumps(status)}; '
                          f'launcher={launcher_log.read_text(encoding="utf-8")!r}')
            time.sleep(0.05)
        self.assertEqual(status['status'], 'accepted', json.dumps(status) + launcher_log.read_text(encoding='utf-8'))
        self.assertTrue(status['final_head'])
        self.assertGreaterEqual(len(status['checks']), 3)
        self.assertTrue(all(check['result']['passed'] for check in status['checks']))
        self.assertEqual((self.repo / 'value.txt').read_text(), '0')
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)
        for child in self.coordinators:
            self.assertEqual(child.wait(timeout=5), 0, launcher_log.read_text(encoding='utf-8'))

        finished_repeat = self.call('execute', {'plan_id': plan['plan_id']}, server=second_session)
        self.assertEqual(finished_repeat['run_id'], run_id)
        self.assertEqual(finished_repeat['status'], 'accepted')
        self.assertEqual(len(self.store.list_runs()), 1)
        self.assertEqual(len(self.store.attempts(run_id)), 2)
        invocations = [json.loads(line) for line in self.invocations.read_text().splitlines()]
        self.assertEqual([item['task'] for item in invocations], ['implement', 'jarvis-review'])
        self.assertTrue(all(item['attempt'] == '1' for item in invocations))
        self.assertEqual(self.call('plan_status', {'plan_id': plan['plan_id']})['run_id'], run_id)

        applied = self.call('apply', {'run_id': run_id})
        self.assertEqual(applied['status'], 'applied')
        self.assertEqual(applied['head'], status['final_head'])
        self.assertEqual((self.repo / 'value.txt').read_text(), '42')
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), status['final_head'])
        self.assertEqual(self.git('status', '--porcelain'), '')
        self.assertEqual(self.call('apply', {'run_id': run_id})['status'], 'already_applied')
        history = self.call('history', {'project_id': self.profile['id']})['history']
        self.assertEqual(history[0]['verified_head'], status['final_head'])
        self.assertEqual(history[0]['run_id'], run_id)
        self.assertFalse((self.root / 'home/.codex/auth.json').exists())

    def test_malformed_nested_and_optional_plan_inputs_do_not_persist_or_launch(self):
        base = {'project_id': self.profile['id'], 'goal': 'Set the value to 42.'}
        invalid = [
            {'project_id': []}, {'goal': {'text': 'change'}}, {'mode': {}}, {'mode': []},
            {'tasks': {}}, {'tasks': False}, {'tasks': [None]}, {'check_ids': {}}, {'check_ids': [None]},
        ]
        for key, value in [('id', []), ('prompt', None), ('role', {}), ('role', None), ('write', 1),
                           ('write', None), ('depends_on', {}), ('depends_on', [[]]), ('depends_on', [None]),
                           ('check_ids', None), ('check_ids', [['python-unittest']])]:
            invalid.append({'tasks': [{'id': 'implement', 'prompt': 'Change value', key: value}]})
        invalid.append({'tasks': [{'id': 'implement', 'prompt': 'Change value', 'command': ['forbidden']} ]})
        for changes in invalid:
            with self.subTest(changes=changes):
                self.assert_rejected('plan', base | changes)
        self.assertEqual(self.plan_count(), 0)
        self.assertEqual(self.store.list_runs(), [])
        self.assertFalse(self.invocations.exists())
        self.assertEqual(self.git('status', '--porcelain'), '')

    def test_explicit_null_optional_fields_are_rejected_by_published_mcp_schema(self):
        for field in ('mode', 'tasks', 'check_ids'):
            with self.subTest(field=field):
                self.assert_rejected('plan', {'project_id': self.profile['id'], 'goal': 'Set value to 42.', field: None})
        self.assertEqual(self.plan_count(), 0)
        self.assertEqual(self.store.list_runs(), [])

    def test_malformed_product_identifiers_are_structured_errors_without_launch(self):
        for tool, field in [('plan_status', 'plan_id'), ('execute', 'plan_id'), ('apply', 'run_id'), ('history', 'project_id')]:
            for value in (None, [], {}, True, '../other-project'):
                with self.subTest(tool=tool, value=value):
                    self.assert_rejected(tool, {field: value})
        self.assertEqual(self.store.list_runs(), [])
        self.assertFalse(self.invocations.exists())

    def test_unicode_project_rules_can_be_planned_within_prompt_budget(self):
        # Valid Cyrillic docs must not inflate 5-6x when quoted into the prompt.
        text = 'Следуй принятому стилю проекта. ' * 1000
        (self.repo / 'AGENTS.md').write_text(text, encoding='utf-8')
        (self.repo / 'README.md').write_text(text, encoding='utf-8')
        self.git('add', '.')
        self.git('commit', '--quiet', '-m', 'Unicode instructions')
        summary = self.call('plan', {'project_id': self.profile['id'], 'goal': 'Измени значение на 42 и сохрани тест.'})
        plan = self.service.plan(summary['plan_id'])
        maximum = plan['definition']['limits']['max_prompt_chars']
        self.assertTrue(all(len(task['prompt']) < maximum for task in plan['definition']['tasks']))
        self.assertIn('Следуй', plan['definition']['tasks'][0]['prompt'])
        self.assertTrue(plan['context_sources'])
        self.assertFalse(self.invocations.exists())


class ProductCLIChildBoundaryTests(unittest.TestCase):
    def test_every_new_mutation_refuses_both_child_markers_before_dispatch_or_state(self):
        identifier = 'a' * 32
        commands = [('setup', '--probe-models'), ('plan', 'Change a feature'), ('ask', 'Change a feature', '--apply'),
                    ('execute', identifier, '--background'), ('apply', identifier), ('update',), ('uninstall',),
                    ('disconnect',), ('dashboard', '--no-open'), ('benchmark-prepare', identifier)]
        with tempfile.TemporaryDirectory(prefix='jarvis-cli-child-') as temporary:
            root = Path(temporary)
            environment = _isolated_environment(root)
            for marker in ('JARVIS_CHILD', 'JARVIS_ORCHESTRATOR_CHILD'):
                for command in commands:
                    state = root / (marker + '-' + command[0])
                    output = io.StringIO()
                    with self.subTest(marker=marker, command=command):
                        with patch.dict(os.environ, environment | {marker: '1'}, clear=True), \
                             patch('jarvis_orchestrator.storage.Store', side_effect=AssertionError('Opened state before child guard')) as opened, \
                             patch('jarvis_orchestrator.commands.handle', side_effect=AssertionError('Dispatched mutation before child guard')) as dispatched, \
                             redirect_stdout(output):
                            code = cli.main(['--state-dir', str(state), *command])
                        self.assertEqual(code, 2, output.getvalue())
                        self.assertIn('inside a Jarvis worker', json.loads(output.getvalue())['error']['message'])
                        opened.assert_not_called()
                        dispatched.assert_not_called()
                        self.assertFalse(state.exists())
            self.assertFalse((root / 'home').exists())

    def test_product_mcp_mutations_refuse_child_markers_before_opening_state(self):
        identifier = 'a' * 32
        requests = [('plan', {'project_id': identifier, 'goal': 'Change a feature'}),
                    ('execute', {'plan_id': identifier}), ('apply', {'run_id': identifier})]
        with tempfile.TemporaryDirectory(prefix='jarvis-mcp-child-') as temporary:
            root = Path(temporary)
            environment = _isolated_environment(root)
            for marker in ('JARVIS_CHILD', 'JARVIS_ORCHESTRATOR_CHILD'):
                for name, arguments in requests:
                    with self.subTest(marker=marker, name=name):
                        state = root / (marker + '-' + name)
                        server = MCPServer(state)
                        initialize(server)
                        with patch.dict(os.environ, environment | {marker: '1'}, clear=True), \
                             patch('jarvis_orchestrator.storage.Store', side_effect=AssertionError('Opened state before child guard')) as opened:
                            response = server.handle(rpc('tools/call', {'name': name, 'arguments': arguments}))
                        self.assertTrue(response['result']['isError'], response)
                        self.assertIn('inside a Jarvis worker', tool_value(response)['error']['message'])
                        opened.assert_not_called()
                        self.assertFalse(state.exists())

    def test_human_inspect_output_explains_missing_checks_without_opening_state(self):
        with tempfile.TemporaryDirectory(prefix='jarvis-cli-inspect-') as temporary:
            root = Path(temporary)
            state = root / 'state'
            discovery = {'repository': {'root': str(root / 'project')}, 'technologies': ['Python'],
                         'suggested_checks': [], 'warnings': ['No supported executable checks were found; configure a real project check before execution']}
            output = io.StringIO()
            with patch.dict(os.environ, _isolated_environment(root), clear=True), \
                 patch('jarvis_orchestrator.project.inspect_project', return_value=discovery), \
                 patch('jarvis_orchestrator.storage.Store', side_effect=AssertionError('Read-only inspect opened state')), \
                 redirect_stdout(output):
                code = cli.main(['--state-dir', str(state), 'inspect', str(root / 'project')])
            self.assertEqual(code, 0)
            self.assertIn(discovery['warnings'][0], output.getvalue())
            self.assertFalse(state.exists())


class OutputBoundaryTests(unittest.TestCase):
    def test_closed_mcp_reader_has_no_shutdown_traceback_or_state_side_effects(self):
        with tempfile.TemporaryDirectory(prefix='jarvis-mcp-output-') as temporary:
            root = Path(temporary)
            reader, writer = os.pipe()
            os.close(reader)
            with os.fdopen(writer, 'wb', buffering=0) as output:
                child = subprocess.Popen(
                    [sys.executable, '-m', 'jarvis_orchestrator', '--state-dir', str(root / 'state'), 'mcp'],
                    stdin=subprocess.PIPE, stdout=output, stderr=subprocess.PIPE,
                    cwd=Path(__file__).resolve().parents[1], env=_isolated_environment(root),
                )
            request = rpc('initialize', {'protocolVersion': '2025-11-25', 'capabilities': {},
                                        'clientInfo': {'name': 'fixture', 'version': '1'}})
            try:
                _, errors = child.communicate((json.dumps(request) + '\n').encode(), timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate(timeout=5)
                raise
            self.assertEqual(child.returncode, 1, errors.decode('utf-8', 'replace'))
            self.assertEqual(errors, b'')
            self.assertFalse((root / 'state').exists())

    def test_windows_disconnected_stdout_is_not_reported_to_the_same_broken_pipe(self):
        output = Mock()
        output.write.side_effect = OSError(errno.EINVAL, 'Disconnected Windows pipe')
        with patch.object(cli.os, 'name', 'nt'), patch.object(cli.sys, 'stdout', output):
            with self.assertRaises(BrokenPipeError):
                cli._emit({'runs': []})

    def test_mcp_windows_disconnect_is_normalized_but_disk_errors_are_preserved(self):
        output = Mock()
        with patch.object(cli.os, 'name', 'nt'):
            for operation in ('write', 'flush'):
                output.reset_mock(side_effect=True)
                getattr(output, operation).side_effect = OSError(errno.EINVAL, 'Disconnected Windows pipe')
                with self.subTest(operation=operation), self.assertRaises(BrokenPipeError):
                    _write_frame(output, {'jsonrpc': '2.0', 'id': 1, 'result': {}})
            output.reset_mock(side_effect=True)
            failure = OSError(errno.ENOSPC, 'Disk full')
            output.write.side_effect = failure
            with self.assertRaises(OSError) as raised:
                _write_frame(output, {'jsonrpc': '2.0', 'id': 1, 'result': {}})
            self.assertIs(raised.exception, failure)


if __name__ == '__main__':
    unittest.main()
