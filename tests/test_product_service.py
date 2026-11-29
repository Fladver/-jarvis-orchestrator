"""Real Git/check/worker onboarding without models, auth or user configuration."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from jarvis_orchestrator.engine import Engine
from jarvis_orchestrator.models import ValidationError
from jarvis_orchestrator.service import ProjectService
from jarvis_orchestrator.storage import Store
from jarvis_orchestrator.mcp import MCPServer
from test_cli_mcp import initialize, rpc, tool_value


class ProductServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / 'project'
        self.repo.mkdir()
        (self.repo / 'tests').mkdir()
        (self.repo / 'value.txt').write_text('0', encoding='utf-8')
        (self.repo / 'AGENTS.md').write_text('Keep the value in a plain text file.\n', encoding='utf-8')
        (self.repo / 'tests' / 'test_goal.py').write_text(
            'import unittest\nfrom pathlib import Path\nclass Goal(unittest.TestCase):\n'
            '    def test_value(self):\n        self.assertEqual(Path("value.txt").read_text(), "42")\n', encoding='utf-8')
        self.git('init', '--quiet')
        self.git('add', '.')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '--quiet', '-m', 'base')
        self.base = self.git('rev-parse', 'HEAD').strip()
        self.store = Store(self.root / 'state')
        self.service = ProjectService(self.store)
        self.worker = self.root / 'fake_codex.py'
        self.worker.write_text('''import json, os, sys
from pathlib import Path
prompt = sys.stdin.read()
output = Path(sys.argv[sys.argv.index('--output-last-message') + 1])
print(json.dumps({'type':'turn.started'}), flush=True)
if os.environ['JARVIS_TASK_ID'] == 'jarvis-review':
    reject = 'BLOCK_REVIEW' in prompt
    report = {'verdict':'changes_requested' if reject else 'pass', 'summary':'Reviewed value and test',
              'findings':['fixture blocking finding'] if reject else []}
    output.write_text(json.dumps(report), encoding='utf-8')
else:
    Path('value.txt').write_text('42', encoding='utf-8')
    output.write_text('Implemented the requested value.', encoding='utf-8')
print(json.dumps({'type':'turn.completed','usage':{'input_tokens':5,'output_tokens':2}}), flush=True)
''', encoding='utf-8')
        self.profile = self.enroll()

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), *args], check=True, capture_output=True, text=True).stdout

    def enroll(self, **kwargs):
        return self.service.enroll(self.repo, backend={'kind': 'codex', 'argv': [sys.executable, str(self.worker)]}, **kwargs)

    def prepare(self, **kwargs):
        return self.service.prepare(self.profile['id'], 'Set the value to 42 and preserve the test.', **kwargs)

    def run_plan(self, plan=None):
        plan = plan or self.prepare()
        run_id = self.service.register_plan(plan['id'])
        result = Engine(self.store).run(run_id)
        return plan, result

    def test_ordinary_goal_discovers_checks_reviews_verifies_and_applies(self):
        self.assertTrue(self.profile['ready'])
        self.assertIn('python-unittest', [c['id'] for c in self.profile['checks']])
        plan, result = self.run_plan()
        self.assertEqual(result['status'], 'accepted', result.get('error'))
        self.assertEqual(len(result['tasks']), 2)
        self.assertEqual(result['usage']['observed_tokens'], 14)
        self.assertEqual((self.repo / 'value.txt').read_text(), '0')
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)
        self.assertTrue(all(c['result']['passed'] for c in result['checks']))
        artifacts = list(self.store.run_dir(result['id']).glob('checks/*/artifacts'))
        self.assertTrue(artifacts)
        applied = self.service.apply(result['id'])
        self.assertEqual(applied['status'], 'applied')
        self.assertEqual((self.repo / 'value.txt').read_text(), '42')
        self.assertEqual(self.git('status', '--porcelain'), '')
        self.assertEqual(self.service.apply(result['id'])['status'], 'already_applied')
        history = self.service.history(self.profile['id'])
        self.assertEqual(history[0]['verified_head'], result['final_head'])
        self.assertEqual(history[0]['plan_id'], plan['id'])

    def test_prepare_is_local_and_does_not_launch_worker(self):
        with patch('jarvis_orchestrator.process.run_process') as spawn:
            plan = self.prepare()
        spawn.assert_not_called()
        self.assertIsNone(plan['run_id'])
        self.assertEqual(self.store.list_runs(), [])
        self.assertTrue(any(source['path'] == 'AGENTS.md' for source in plan['context_sources']))

    def test_execute_registration_is_idempotent_across_clients(self):
        plan = self.prepare()
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(lambda _: ProjectService(Store(self.store.state_dir)).register_plan(plan['id']), range(4)))
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(len(self.store.list_runs()), 1)

    def test_transaction_failure_leaves_no_run_or_idempotency_receipt(self):
        plan = self.prepare()
        with patch.object(self.store, '_event', side_effect=RuntimeError('fixture failure')):
            with self.assertRaisesRegex(RuntimeError, 'fixture failure'):
                self.service.register_plan(plan['id'])
        self.assertEqual(self.store.list_runs(), [])
        self.assertIsNone(self.service.plan(plan['id'])['run_id'])
        self.assertIsNotNone(self.service.register_plan(plan['id']))

    def test_stale_head_and_changed_profile_require_new_plan(self):
        plan = self.prepare()
        (self.repo / 'note.txt').write_text('new commit', encoding='utf-8')
        self.git('add', '.')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '--quiet', '-m', 'new')
        with self.assertRaisesRegex(ValidationError, 'HEAD changed'):
            self.service.register_plan(plan['id'])
        fresh = self.prepare()
        self.enroll(mode='economy')
        with self.assertRaisesRegex(ValidationError, 'settings changed'):
            self.service.register_plan(fresh['id'])

    def test_dirty_source_is_preserved_on_plan_and_apply(self):
        plan, result = self.run_plan()
        (self.repo / 'value.txt').write_text('my unsaved work', encoding='utf-8')
        with self.assertRaisesRegex(RuntimeError, 'not clean'):
            self.prepare()
        with self.assertRaisesRegex(RuntimeError, 'not clean'):
            self.service.apply(result['id'])
        self.assertEqual((self.repo / 'value.txt').read_text(), 'my unsaved work')
        self.assertEqual(self.store.get_run(result['id'])['status'], 'accepted')

    def test_rejected_review_never_accepts_even_if_project_tests_pass(self):
        plan = self.service.prepare(self.profile['id'], 'Set value to 42. BLOCK_REVIEW')
        _, result = self.run_plan(plan)
        self.assertEqual(result['status'], 'failed', result.get('error'))
        self.assertIsNone(result['final_head'])
        self.assertIn('fixture blocking finding', result['tasks'][-1]['error'])
        with self.assertRaisesRegex(ValidationError, 'successful final verification'):
            self.service.apply(result['id'])

    def test_plan_cannot_introduce_commands_permissions_or_unknown_checks(self):
        bad = [
            {'id':'work','prompt':'change','command':['rm','-rf','/']},
            {'id':'work','prompt':'change','role':{}},
            {'id':'work','prompt':'change','check_ids':[[]]},
            {'id':'work','prompt':'change','check_ids':['unknown']},
            {'id':'work','prompt':'change','role':'reviewer','write':True},
            {'id':'work','prompt':'change','limits':{'max_total_tokens':100000000}},
        ]
        for task in bad:
            with self.subTest(task=task), self.assertRaises(ValidationError):
                self.prepare(tasks=[task])
        with self.assertRaises(ValidationError):
            self.prepare(check_ids=[])

    def test_final_project_checks_cannot_be_omitted(self):
        profile = self.service.project(self.profile['id'])
        # The fixture has one mandatory check. Selecting an unknown substitute
        # or an empty list cannot weaken the enrolled project contract.
        for selected in ([], ['anything-else'], [['python-unittest']]):
            with self.subTest(selected=selected), self.assertRaises(ValidationError):
                self.prepare(check_ids=selected)
        self.assertEqual(self.prepare()['definition']['checks'][0]['argv'], profile['checks'][0]['argv'])

    def test_unknown_project_cannot_be_selected_by_path_through_mcp(self):
        server = MCPServer(self.store.state_dir)
        initialize(server)
        response = server.handle(rpc('tools/call', {'name':'plan','arguments':{'project_id':str(self.repo),'goal':'change'}}))
        self.assertTrue(response['result']['isError'])
        response = server.handle(rpc('tools/call', {'name':'plan','arguments':{'project_id':self.profile['id'],'goal':'change','repo':str(self.root)}}))
        self.assertEqual(response['error']['code'], -32602)

    def test_malformed_nested_mcp_arguments_are_tool_errors(self):
        server = MCPServer(self.store.state_dir)
        initialize(server)
        for bad in ({'role':{}}, {'check_ids':[[]]}, {'depends_on':{}}, {'write':'yes'}):
            args = {'project_id':self.profile['id'],'goal':'change','tasks':[{'id':'work','prompt':'change',**bad}]}
            response = server.handle(rpc('tools/call', {'name':'plan','arguments':args}))
            self.assertTrue(response['result']['isError'], response)

    def test_worker_markers_block_new_mcp_mutations(self):
        server = MCPServer(self.store.state_dir)
        initialize(server)
        with patch.dict(os.environ, {'JARVIS_CHILD':'1'}):
            response = server.handle(rpc('tools/call', {'name':'plan','arguments':{'project_id':self.profile['id'],'goal':'change'}}))
        self.assertTrue(response['result']['isError'])
        self.assertIn('inside a Jarvis worker', tool_value(response)['error']['message'])

    def test_source_rules_are_not_rewritten_and_state_inside_source_is_rejected(self):
        before = (self.repo / 'AGENTS.md').read_bytes()
        self.prepare()
        self.assertEqual((self.repo / 'AGENTS.md').read_bytes(), before)
        self.assertEqual(self.git('status', '--porcelain'), '')
        bad_store = Store(self.repo / 'runtime')
        with self.assertRaisesRegex(ValidationError, 'outside'):
            ProjectService(bad_store).enroll(self.repo)

    def test_economy_uses_one_worker_and_keeps_real_checks(self):
        plan = self.prepare(mode='economy')
        self.assertEqual(len(plan['definition']['tasks']), 1)
        self.assertEqual(plan['definition']['limits']['max_concurrency'], 1)
        self.assertTrue(plan['definition']['checks'])
