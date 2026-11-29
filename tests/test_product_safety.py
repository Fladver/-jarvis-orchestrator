import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from jarvis_orchestrator import cli
from jarvis_orchestrator.models import normalize_definition
from jarvis_orchestrator.review import check_report
from jarvis_orchestrator.safety import command_warnings, workflow_warnings


class AdvisoryTests(unittest.TestCase):
    def test_destructive_commands_are_not_executed_by_validate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            marker = root / 'keep.txt'
            marker.write_text('valuable', encoding='utf-8')
            workflow = root / 'workflow.json'
            workflow.write_text(json.dumps({'name':'advisory','backend':{'kind':'command'},
                                           'tasks':[{'id':'delete','command':['rm','-rf',str(marker)]}],
                                           'checks':[{'argv':['git','reset','--hard']}] }), encoding='utf-8')
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = cli.main(['--state-dir',str(root/'state'),'validate',str(workflow),'--strict-warnings'])
            result = json.loads(output.getvalue())
            self.assertEqual(code, 3)
            self.assertTrue(result['valid'])
            self.assertEqual({w['code'] for w in result['warnings']}, {'destructive-delete','git-discard'})
            self.assertEqual(marker.read_text(), 'valuable')
            self.assertFalse((root/'state').exists())

    def test_shell_text_is_advisory_but_literal_echo_is_not_a_delete(self):
        self.assertEqual(command_warnings(['echo','rm -rf /']), [])
        self.assertIn('destructive-delete', {w['code'] for w in command_warnings(['bash','-c','rm -rf build'])})
        self.assertIn('destructive-delete', {w['code'] for w in command_warnings(['pwsh','-Command','Remove-Item -Recurse build'])})
        self.assertIn('git-rewrite-remote', {w['code'] for w in command_warnings(['git','push','--force-with-lease'])})

    def test_warnings_cover_task_checks_final_checks_and_repair(self):
        value = normalize_definition({'name':'all-surfaces','backend':{'kind':'command'},'policy':{'sandbox':'workspace-write'},
                                      'tasks':[{'id':'work','command':['rm','file'],'checks':[{'argv':['dd','if=data','of=disk']}]}],
                                      'checks':[{'argv':['git','clean','-fdx']}],
                                      'repair':{'max_attempts':1,'command':['powershell','-Command','Remove-Item data']}})
        locations = {warning['location'] for warning in workflow_warnings(value)}
        self.assertEqual(locations, {'tasks[0].command','tasks[0].checks[0].argv','checks[0].argv','repair.command'})


class ReviewGateTests(unittest.TestCase):
    def test_rejects_ambiguous_duplicate_fields_and_inconsistent_pass(self):
        cases = [
            '{"verdict":"changes_requested","verdict":"pass","summary":"review","findings":[]}',
            '{"verdict":"pass","summary":"review","findings":["bug"]}',
            '{"verdict":[],"summary":"review","findings":[]}',
            'done',
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'report.json'
            for text in cases:
                with self.subTest(text=text):
                    path.write_text(text, encoding='utf-8')
                    with self.assertRaises(ValueError):
                        check_report(path)
            path.write_text('{"verdict":"pass","summary":"inspected change","findings":[]}', encoding='utf-8')
            self.assertEqual(check_report(path)['verdict'], 'pass')
