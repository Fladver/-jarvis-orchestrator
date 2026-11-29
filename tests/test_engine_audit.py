"""Adversarial acceptance and pre-dispatch budget regressions from the audit."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from jarvis_orchestrator.engine import Engine
from jarvis_orchestrator.git_workspace import GitError
from jarvis_orchestrator.storage import Store


class EngineAuditTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='jarvis-engine-audit-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        (self.repo / 'source.txt').write_text('original\n', encoding='utf-8')
        for arguments in [('init', '--quiet'), ('add', '.'), ('commit', '--quiet', '-m', 'base')]:
            subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=Audit',
                            '-c', 'user.email=audit@example.invalid', '-c', 'core.hooksPath=/dev/null',
                            '-c', 'commit.gpgsign=false', *arguments], check=True, capture_output=True)
        self.store = Store(self.root / 'state')
        self.engine = Engine(self.store)

    def definition(self, body, *, attempts=1):
        script = self.root / 'fake_codex.py'
        script.write_text(
            "import json, sys\nfrom pathlib import Path\n"
            "sys.stdin.read()\n"
            "output = Path(sys.argv[sys.argv.index('--output-last-message') + 1])\n"
            "output.write_text('claim of successful completion', encoding='utf-8')\n"
            + body + '\n', encoding='utf-8')
        return {
            'name': 'audit', 'backend': {'kind': 'codex', 'argv': [sys.executable, str(script)]},
            'limits': {'max_total_tokens': 100, 'estimated_tokens_per_attempt': 60,
                       'run_timeout_seconds': 30, 'worker_timeout_seconds': 5},
            'tasks': [{'id': 'work', 'prompt': 'Review the source.', 'max_attempts': attempts}],
            'checks': [{'argv': [sys.executable, '-c', 'pass'], 'timeout_seconds': 5}],
        }

    def execute(self, definition):
        return self.engine.run(self.engine.create(definition, self.repo))

    def test_turn_failed_is_not_success_even_with_report_zero_exit_and_prior_usage(self):
        result = self.execute(self.definition(
            "print(json.dumps({'type': 'turn.completed', 'usage': {'total_tokens': 12}}))\n"
            "print(json.dumps({'type': 'turn.failed', 'error': {'message': 'provider rejected turn'}}))"))
        self.assertEqual(result['status'], 'failed', result['error'])
        self.assertIn('provider rejected turn', result['tasks'][0]['error'])
        self.assertIsNone(result['final_head'])
        self.assertEqual(result['usage']['observed_tokens'], 12)
        self.assertEqual(result['usage']['estimated_unreported_tokens'], 48)
        self.assertEqual(result['checks'], [])

    def test_codex_report_requires_a_completed_turn(self):
        for events in [[], [{'type': 'error', 'message': 'terminal stream failure'}],
                       [{'type': 'turn.completed', 'usage': {'total_tokens': 0}}, {'type': 'turn.started'}]]:
            with self.subTest(events=events):
                body = 'for event in ' + repr(events) + ': print(json.dumps(event))'
                result = self.execute(self.definition(body))
                self.assertEqual(result['status'], 'failed', result['error'])
                self.assertIsNone(result['final_head'])
                self.assertEqual(result['usage']['estimated_unreported_tokens'], 60)

    def test_recovered_stream_error_and_unknown_usage_can_complete(self):
        result = self.execute(self.definition(
            "print(json.dumps({'type': 'turn.started'}))\n"
            "print(json.dumps({'type': 'error', 'message': 'transient reconnect'}))\n"
            "print(json.dumps({'type': 'turn.completed'}))"))
        self.assertEqual(result['status'], 'accepted', result['error'])
        self.assertEqual(result['usage']['observed_tokens'], 0)
        self.assertEqual(result['usage']['estimated_unreported_tokens'], 60)

    def test_failure_before_worker_dispatch_does_not_spend_model_reservation(self):
        definition = self.definition("raise AssertionError('worker must never start')", attempts=2)
        with patch('jarvis_orchestrator.engine.git.create_task_workspace',
                   side_effect=GitError('pre-dispatch workspace failure')):
            result = self.execute(definition)
        self.assertEqual(result['status'], 'failed', result['error'])
        self.assertEqual(result['attempt_count'], 2)
        self.assertEqual(result['usage']['accounted_tokens'], 0)
        self.assertEqual(result['usage']['reserved_tokens'], 0)
        self.assertTrue(all(a['usage_settled'] for a in result['attempts']))


if __name__ == '__main__':
    unittest.main()
