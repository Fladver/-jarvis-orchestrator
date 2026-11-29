"""End-to-end coordinator regressions with real Git and local fake workers."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from jarvis_orchestrator.engine import Engine
from jarvis_orchestrator.storage import Store


def python(code):
    return [sys.executable, '-c', code]


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / 'source'
        self.repo.mkdir()
        (self.repo / 'original.txt').write_text('original\n')
        self.git('init', '--quiet')
        self.git('add', '.')
        self.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                 'commit', '--quiet', '-m', 'base')
        self.base = self.git('rev-parse', 'HEAD').strip()
        self.store = Store(self.root / 'state')
        self.engine = Engine(self.store)

    def git(self, *argv, cwd=None):
        return subprocess.run(['git', '-C', str(cwd or self.repo), *argv],
                              check=True, capture_output=True, text=True).stdout

    def definition(self, tasks=None, checks=None, **updates):
        value = {
            'name': 'engine-fixture', 'backend': {'kind': 'command'},
            'policy': {'sandbox': 'workspace-write'},
            # Native Windows Git startup dominates these success-path tests;
            # dedicated deadline/worker-timeout tests override these limits.
            'limits': {'run_timeout_seconds': 90 if os.name == 'nt' else 20,
                       'worker_timeout_seconds': 5},
            'tasks': tasks or [{'id': 'work', 'command': python("print('complete')"), 'max_attempts': 1}],
            'checks': checks or [{'argv': python('pass'), 'timeout_seconds': 5}],
        }
        value.update(updates)
        return value

    def execute(self, definition):
        run_id = self.engine.create(definition, self.repo)
        return self.engine.run(run_id)

    def assert_source_unchanged(self):
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)
        self.assertEqual(self.git('status', '--porcelain'), '')
        self.assertEqual((self.repo / 'original.txt').read_text(), 'original\n')

    def fake_codex(self, body):
        script = self.root / 'fake_codex.py'
        script.write_text(
            "import json, os, sys\nfrom pathlib import Path\n"
            "prompt = sys.stdin.read()\n"
            "output = Path(sys.argv[sys.argv.index('--output-last-message') + 1])\n"
            + body + '\n', encoding='utf-8')
        return {'kind': 'codex', 'argv': [sys.executable, str(script)]}

    def test_parallel_tasks_integrate_before_downstream_dataflow_and_final_checks(self):
        tasks = [
            {'id': 'alpha', 'write': True, 'command': python("from pathlib import Path; Path('alpha.txt').write_text('A')")},
            {'id': 'beta', 'write': True, 'command': python("from pathlib import Path; Path('beta.txt').write_text('B')")},
            {'id': 'combine', 'write': True, 'depends_on': ['alpha', 'beta'],
             'command': python("from pathlib import Path; Path('result.txt').write_text(Path('alpha.txt').read_text() + Path('beta.txt').read_text())")},
        ]
        result = self.execute(self.definition(tasks, [{'argv': python("from pathlib import Path; assert Path('result.txt').read_text() == 'AB'")}]))
        self.assertEqual(result['status'], 'accepted', result['error'])
        self.assertEqual(result['attempt_count'], 3)
        integration = Path(result['integration']['path'])
        self.assertEqual((integration / 'result.txt').read_text(), 'AB')
        self.assertEqual(result['final_head'], self.git('rev-parse', 'HEAD', cwd=integration).strip())
        self.assertTrue(all(c['result']['passed'] for c in result['checks']))
        exported = self.root / 'changes.patch'
        self.engine.export(result['id'], exported)
        self.assertIn('result.txt', exported.read_text())
        with self.assertRaisesRegex(ValueError, 'already exists'):
            self.engine.export(result['id'], exported)
        self.assert_source_unchanged()

    def test_model_claim_of_completion_cannot_replace_final_check(self):
        result = self.execute(self.definition(checks=[{'argv': python("import sys; print('actual verification failed'); sys.exit(9)")}]))
        self.assertEqual(result['status'], 'failed')
        self.assertIsNone(result['final_head'])
        self.assertEqual(result['checks'][-1]['result']['returncode'], 9)
        self.assertEqual(result['tasks'][0]['status'], 'completed')

    def test_failed_check_retries_from_clean_base_and_preserves_first_snapshot(self):
        command = python("import os; from pathlib import Path; Path('value.txt').write_text(os.environ['JARVIS_ATTEMPT_NUMBER'])")
        check = {'argv': python("from pathlib import Path; assert Path('value.txt').read_text() == '2'")}
        result = self.execute(self.definition([{'id': 'work', 'write': True, 'max_attempts': 2,
                                                'command': command, 'checks': [check]}], [check]))
        self.assertEqual(result['status'], 'accepted', result['error'])
        first, second = result['attempts']
        self.assertEqual(first['status'], 'failed')
        self.assertEqual(second['status'], 'completed')
        self.assertNotEqual(first['workspace'], second['workspace'])
        self.assertEqual((Path(first['workspace']) / 'value.txt').read_text(), '1')
        self.assertEqual((Path(second['workspace']) / 'value.txt').read_text(), '2')
        self.assert_source_unchanged()

    def test_bounded_final_repair_runs_checks_before_and_after_integration(self):
        check = {'argv': python("from pathlib import Path; assert Path('value.txt').read_text() == 'fixed'")}
        value = self.definition([{'id': 'work', 'write': True,
                                 'command': python("from pathlib import Path; Path('value.txt').write_text('bad')")}], [check],
                                repair={'max_attempts': 1, 'command': python("from pathlib import Path; Path('value.txt').write_text('fixed')")})
        result = self.execute(value)
        self.assertEqual(result['status'], 'accepted', result['error'])
        self.assertEqual(result['attempt_count'], 2)
        self.assertEqual([t['id'] for t in result['tasks']], ['work', 'jarvis-final-repair'])
        self.assertEqual([c['result']['passed'] for c in result['checks']], [False, True, True])
        self.assert_source_unchanged()

    def test_failing_repair_cannot_loop_forever(self):
        check = {'argv': python('raise SystemExit(1)')}
        value = self.definition(checks=[check], repair={'max_attempts': 2, 'command': python('pass')})
        result = self.execute(value)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['attempt_count'], 3)
        self.assertEqual(result['tasks'][-1]['attempt_count'], 2)
        self.assertEqual(self.store.attempts(result['id'], active_only=True), [])

    def test_failed_worker_changes_are_retained_and_never_integrated(self):
        command = python("from pathlib import Path; Path('partial.txt').write_text('unfinished'); raise SystemExit(4)")
        result = self.execute(self.definition([{'id': 'work', 'write': True, 'command': command, 'max_attempts': 1}]))
        self.assertEqual(result['status'], 'failed')
        self.assertEqual((Path(result['attempts'][0]['workspace']) / 'partial.txt').read_text(), 'unfinished')
        self.assertFalse((Path(result['integration']['path']) / 'partial.txt').exists())
        self.assert_source_unchanged()

    def test_read_only_task_mutation_fails_and_keeps_evidence(self):
        result = self.execute(self.definition([{'id': 'read', 'write': False, 'max_attempts': 1,
                                               'command': python("from pathlib import Path; Path('illegal.txt').write_text('changed')")}]))
        self.assertEqual(result['status'], 'failed')
        self.assertTrue((Path(result['attempts'][0]['workspace']) / 'illegal.txt').exists())
        self.assert_source_unchanged()

    def test_successful_task_check_that_changes_source_is_rejected(self):
        check = {'argv': python("from pathlib import Path; Path('original.txt').write_text('tampered')")}
        result = self.execute(self.definition([{'id': 'work', 'max_attempts': 1, 'command': python('pass'), 'checks': [check]}]))
        self.assertEqual(result['status'], 'failed')
        self.assertFalse(result['checks'][0]['result']['source_unchanged'])
        self.assertEqual(result['checks'][0]['result']['returncode'], 0)
        self.assert_source_unchanged()

    def test_successful_final_check_that_changes_source_blocks_run(self):
        result = self.execute(self.definition(checks=[{'argv': python("from pathlib import Path; Path('original.txt').write_text('tampered')")}]))
        self.assertEqual(result['status'], 'blocked')
        self.assertIsNone(result['final_head'])
        self.assertEqual((Path(result['integration']['path']) / 'original.txt').read_text(), 'tampered')
        self.assert_source_unchanged()

    def test_failed_codex_usage_is_durable_and_retry_cannot_overbook_budget(self):
        backend = self.fake_codex("print(json.dumps({'type':'turn.completed','usage':{'input_tokens':70,'cached_input_tokens':50,'output_tokens':10}}), flush=True)\nraise SystemExit(7)")
        value = self.definition([{'id': 'work', 'prompt': 'Do work', 'max_attempts': 3}], backend=backend,
                                limits={'max_total_tokens': 100, 'estimated_tokens_per_attempt': 60})
        result = self.execute(value)
        self.assertEqual(result['status'], 'exhausted', result['error'])
        self.assertEqual(result['attempt_count'], 1)
        self.assertEqual(result['usage']['observed_tokens'], 80)
        self.assertEqual(result['usage']['estimated_unreported_tokens'], 0)
        self.assertEqual(result['usage']['reserved_tokens'], 0)
        resumed = self.engine.run(result['id'])
        self.assertEqual(resumed['attempt_count'], 1)
        self.assertEqual(resumed['usage']['observed_tokens'], 80)

    def test_unreported_failed_codex_usage_is_estimated_not_free(self):
        backend = self.fake_codex("raise SystemExit(6)")
        result = self.execute(self.definition([{'id': 'work', 'prompt': 'Do work', 'max_attempts': 3}], backend=backend,
                                             limits={'max_total_tokens': 100, 'estimated_tokens_per_attempt': 60}))
        self.assertEqual(result['status'], 'exhausted')
        self.assertEqual(result['usage']['observed_tokens'], 0)
        self.assertEqual(result['usage']['estimated_unreported_tokens'], 60)
        self.assertEqual(result['attempt_count'], 1)

    def test_reported_token_overrun_stops_run_without_claiming_billing_cap(self):
        backend = self.fake_codex("print(json.dumps({'type':'turn.completed','usage':{'input_tokens':101,'output_tokens':0}}), flush=True)\noutput.write_text('finished')")
        result = self.execute(self.definition([{'id': 'work', 'prompt': 'Do work'}], backend=backend,
                                             limits={'max_total_tokens': 100, 'estimated_tokens_per_attempt': 60}))
        self.assertEqual(result['status'], 'exhausted')
        self.assertEqual(result['usage']['observed_tokens'], 101)
        self.assertEqual(result['attempt_count'], 1)
        self.assertIsNone(result['final_head'])

    def test_codex_retry_receives_failed_verification_and_keeps_role_policy(self):
        backend = self.fake_codex(
            "assert sys.argv[sys.argv.index('--sandbox')+1] == 'workspace-write'\n"
            "assert 'model_reasoning_effort=\"high\"' in sys.argv\n"
            "assert sys.argv[sys.argv.index('--model')+1] == 'fixture-model'\n"
            "ordinal=int(os.environ['JARVIS_ATTEMPT_NUMBER'])\n"
            "if ordinal == 2: assert 'Previous failure' in prompt and 'deliberate-check-failure' in prompt\n"
            "Path('value.txt').write_text(str(ordinal))\n"
            "print(json.dumps({'type':'turn.completed','usage':{'input_tokens':10,'output_tokens':2}}))\n"
            "output.write_text('task report')"
        )
        check = {'argv': python("from pathlib import Path; assert Path('value.txt').read_text() == '2', 'deliberate-check-failure'")}
        value = self.definition([{'id': 'work', 'prompt': 'Write value', 'write': True, 'role': 'reviewer', 'checks': [check]}], [check],
                                backend=backend, roles={'reviewer': {'model': 'fixture-model'}})
        result = self.execute(value)
        self.assertEqual(result['status'], 'accepted', result['error'])
        self.assertEqual(result['attempt_count'], 2)
        self.assertEqual(result['usage']['observed_tokens'], 24)
        self.assertEqual(result['usage']['estimated_unreported_tokens'], 0)

    def test_codex_zero_usage_is_known_and_readonly_task_narrows_policy(self):
        backend = self.fake_codex("assert sys.argv[sys.argv.index('--sandbox')+1] == 'read-only'\nprint(json.dumps({'type':'turn.completed','usage':{'total_tokens':0}}))\noutput.write_text('review complete')")
        result = self.execute(self.definition([{'id': 'review', 'prompt': 'Review only', 'write': False}], backend=backend))
        self.assertEqual(result['status'], 'accepted', result['error'])
        self.assertEqual(result['usage']['accounted_tokens'], 0)
        self.assertEqual(result['usage']['estimated_unreported_tokens'], 0)

    def test_codex_missing_report_is_failure_even_with_exit_zero(self):
        backend = self.fake_codex("print(json.dumps({'type':'turn.completed','usage':{'total_tokens':5}}))")
        result = self.execute(self.definition([{'id': 'work', 'prompt': 'Do work', 'max_attempts': 1}], backend=backend))
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['usage']['observed_tokens'], 5)
        self.assertIsNone(result['final_head'])

    def test_live_cancellation_stops_worker_and_preserves_partial_files(self):
        command = python("import time; from pathlib import Path; Path('partial.txt').write_text('retained'); time.sleep(15)")
        run_id = self.engine.create(self.definition([{'id': 'work', 'write': True, 'max_attempts': 2, 'command': command}]), self.repo)
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(self.engine.run, run_id)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                attempts = self.store.attempts(run_id)
                if attempts and attempts[0]['workspace'] and (Path(attempts[0]['workspace']) / 'partial.txt').exists():
                    break
                time.sleep(0.02)
            else:
                self.fail('worker did not start')
            self.store.request_cancel(run_id)
            result = running.result(timeout=5)
        self.assertEqual(result['status'], 'cancelled')
        self.assertEqual(self.store.attempts(run_id, active_only=True), [])
        self.assertEqual((Path(result['attempts'][0]['workspace']) / 'partial.txt').read_text(), 'retained')
        self.assert_source_unchanged()

    def test_worker_timeout_cannot_accept_and_releases_slot(self):
        result = self.execute(self.definition([{'id': 'work', 'max_attempts': 1, 'command': python('import time; time.sleep(10)')}],
                                             limits={'worker_timeout_seconds': 0.1, 'run_timeout_seconds': 10}))
        self.assertEqual(result['status'], 'failed')
        self.assertIn('timed out', result['error'])
        self.assertEqual(self.store.attempts(result['id'], active_only=True), [])

    def test_workflow_deadline_stops_global_capacity_wait(self):
        # A real separate run holds the single durable worker slot. The queued
        # run must stop at its own deadline, without dispatching another worker.
        Store(self.store.state_dir, global_workers=1)
        holding = self.engine.create(self.definition(), self.repo)
        self.store.acquire_owner(holding, 'holder', os.getpid(), 'fixture')
        attempt, _ = self.store.claim(holding, 'work', 'holder')
        result = self.execute(self.definition(limits={'run_timeout_seconds': 0.15}))
        self.assertEqual(result['status'], 'exhausted')
        self.assertEqual(result['attempt_count'], 0)
        self.assertEqual(result['error'], 'deadline')
        self.store.finish_attempt(attempt['id'], 'holder', False, 'fixture complete')

    def test_conflicting_parallel_writes_block_and_preserve_both_results(self):
        tasks = [{'id': name, 'write': True, 'command': python(f"from pathlib import Path; Path('original.txt').write_text('{name}')")}
                 for name in ['alpha', 'beta']]
        result = self.execute(self.definition(tasks))
        self.assertEqual(result['status'], 'blocked')
        self.assertIn('conflict', result['error'].lower())
        self.assertEqual({(Path(a['workspace']) / 'original.txt').read_text() for a in result['attempts']}, {'alpha', 'beta'})
        self.assertEqual(self.git('status', '--porcelain', cwd=result['integration']['path']), '')
        self.assert_source_unchanged()


if __name__ == '__main__':
    unittest.main()
