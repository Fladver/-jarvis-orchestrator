from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from jarvis_orchestrator import validation


NUNIT_PASS = '<test-run total="1" passed="1" failed="0" skipped="0" result="Passed"><test-case result="Passed" /></test-run>'
NUNIT_FAIL = '<test-run total="1" passed="0" failed="1" result="Failed"><test-case result="Failed" /></test-run>'
JUNIT_PASS = '<testsuites><testsuite tests="1" failures="0" errors="0" skipped="0"><testcase name="works" /></testsuite></testsuites>'
JUNIT_SKIP = '<testsuite tests="1" failures="0" errors="0" skipped="1"><testcase name="later"><skipped /></testcase></testsuite>'
TRX_PASS = ('<TestRun xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010">'
            '<Results><UnitTestResult outcome="Passed" /></Results><ResultSummary outcome="Completed">'
            '<Counters total="1" executed="1" passed="1" failed="0" /></ResultSummary></TestRun>')
TRX_FAIL = TRX_PASS.replace('outcome="Passed"', 'outcome="Failed"').replace('passed="1" failed="0"', 'passed="0" failed="1"')

FAKE_TOOL = '''import json, os, pathlib, sys
args = sys.argv[1:]
kind = os.environ.get("FIXTURE_TOOL", "unity")
payload = os.environ.get("FIXTURE_REPORT", "")
record = os.environ.get("FIXTURE_RECORD")
if record:
    pathlib.Path(record).write_text(json.dumps({"argv": args, "CI": os.environ.get("CI"), "PYTHONPATH": os.environ.get("PYTHONPATH")}), encoding="utf-8")
if kind == "unity" and payload:
    pathlib.Path(args[args.index("-testResults") + 1]).write_text(payload, encoding="utf-8")
elif kind == "dotnet" and payload:
    destination = pathlib.Path(args[args.index("--results-directory") + 1])
    (destination / "target-one.trx").write_text(payload, encoding="utf-8")
    second = os.environ.get("FIXTURE_SECOND_REPORT")
    if second:
        (destination / "target-two.trx").write_text(second, encoding="utf-8")
elif kind == "gradle" and payload:
    destination = pathlib.Path("app/build/test-results/testDebugUnitTest/TEST-fixture.xml")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(payload, encoding="utf-8")
elif kind == "cargo":
    print(os.environ.get("FIXTURE_CARGO_OUTPUT", "test result: ok. 1 passed; 0 failed; 0 ignored;"))
raise SystemExit(int(os.environ.get("FIXTURE_EXIT", "0")))
'''


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='jarvis-report-test-')
        self.path = Path(self.temp.name) / 'report.xml'

    def tearDown(self):
        self.temp.cleanup()

    def parse(self, text, parser):
        self.path.write_text(text, encoding='utf-8')
        return parser(self.path)

    def test_nunit_pass_and_legacy_report(self):
        self.assertEqual(self.parse(NUNIT_PASS, validation.parse_nunit_report)['passed'], 1)
        legacy = '<test-results total="1" errors="0" failures="0" not-run="1" inconclusive="0" ignored="1" skipped="0" invalid="0" />'
        self.assertEqual(self.parse(legacy, validation.parse_nunit_report), {'total': 2, 'passed': 1, 'failed': 0, 'skipped': 1})

    def test_nunit2_not_run_aggregate_is_not_counted_again_as_ignored(self):
        # NUnit 2's official XML sample uses total for executed cases and a
        # separate not-run aggregate. Ignored cases may have success=False.
        legacy = '<test-results total="2" errors="0" failures="0" inconclusive="0" not-run="4" ignored="3" skipped="1" invalid="0">'
        legacy += '<test-case result="Success" success="True" executed="True" />' * 2
        legacy += '<test-case result="Ignored" success="False" executed="False" />' * 3
        legacy += '<test-case result="Skipped" executed="False" /></test-results>'
        self.assertEqual(self.parse(legacy, validation.parse_nunit_report), {'total': 6, 'passed': 2, 'failed': 0, 'skipped': 4})

    def test_nunit2_invalid_and_not_runnable_cases_fail_with_zero_error_counter(self):
        documents = [
            '<test-results total="1" errors="0" failures="0" not-run="1" invalid="1" />',
            '<test-results total="1" errors="0" failures="0" not-run="1"><test-case executed="False" result="NotRunnable" /></test-results>',
            '<test-results total="1" errors="0" failures="0" not-run="1"><test-suite executed="False" result="NotRunnable" /></test-results>',
        ]
        for document in documents:
            with self.subTest(document=document), self.assertRaises(validation.CheckError):
                self.parse(document, validation.parse_nunit_report)

    def test_nunit2_all_skipped_and_inconsistent_aggregate_are_rejected(self):
        for document in ('<test-results total="0" errors="0" failures="0" not-run="2" ignored="2" />',
                         '<test-results total="1" errors="0" failures="0" not-run="1" ignored="2" />'):
            with self.subTest(document=document), self.assertRaises(validation.CheckError):
                self.parse(document, validation.parse_nunit_report)

    def test_unity_failure_empty_skip_and_leaf_failures_are_not_accepted(self):
        for text in (NUNIT_FAIL, '<test-run total="0" passed="0" />',
                     '<test-run total="1" passed="0" skipped="1" result="Skipped" />',
                     NUNIT_PASS.replace('<test-case result="Passed"', '<test-case result="Failed"'),
                     '<test-run total="1" passed="9" />'):
            with self.subTest(text=text), self.assertRaises(validation.CheckError):
                self.parse(text, validation.parse_nunit_report)

    def test_trx_namespace_and_counter_validation(self):
        self.assertEqual(self.parse(TRX_PASS, validation.parse_trx_report)['passed'], 1)
        for text in (TRX_FAIL, TRX_PASS.replace('executed="1" passed="1"', 'executed="0" passed="0"'),
                     TRX_PASS.replace('failed="0"', 'failed="-1"'),
                     TRX_PASS.replace('outcome="Passed"', 'outcome="Timeout"'), '<TestRun />'):
            with self.subTest(text=text), self.assertRaises(validation.CheckError):
                self.parse(text, validation.parse_trx_report)

    def test_junit_counts_leaf_suites_once_and_rejects_all_skipped(self):
        wrapped = '<testsuites tests="1"><testsuite tests="1">' + JUNIT_PASS.replace('<testsuites>', '').replace('</testsuites>', '') + '</testsuite></testsuites>'
        self.assertEqual(self.parse(wrapped, validation.parse_junit_report)['total'], 1)
        for text in (JUNIT_SKIP, '<testsuite tests="0" />', '<testsuite tests="1"><testcase><failure /></testcase></testsuite>'):
            with self.subTest(text=text), self.assertRaises(validation.CheckError):
                self.parse(text, validation.parse_junit_report)

    def test_malformed_entities_and_oversized_xml_fail_without_expansion(self):
        texts = ['<test-run', '<!DOCTYPE root [<!ENTITY dangerous "expanded">]><test-run total="1" passed="1">&dangerous;</test-run>',
                 '<test-run total="1" passed="1">' + 'x' * 200 + '</test-run>']
        with patch.object(validation, 'MAX_REPORT_BYTES', 128):
            for text in texts:
                with self.subTest(text=text[:50]), self.assertRaises(validation.CheckError):
                    self.parse(text, validation.parse_nunit_report)


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='jarvis-adapter-test-')
        self.root = Path(self.temp.name)
        self.repo = self.root / 'project with spaces'
        self.repo.mkdir()
        self.artifacts = self.root / 'artifacts'
        self.record = self.root / 'command.json'
        self.tool = self.root / 'fake tool'
        self.tool.write_text('#!' + sys.executable + '\n' + FAKE_TOOL, encoding='utf-8')
        self.tool.chmod(0o700)
        self.environment = {key: value for key, value in os.environ.items() if not key.startswith(('JARVIS_', 'FIXTURE_', 'PYTHON'))}
        self.environment.update(HOME=str(self.root), USERPROFILE=str(self.root), PYTHONDONTWRITEBYTECODE='1',
                                JARVIS_CHECK_ARTIFACTS=str(self.artifacts), FIXTURE_RECORD=str(self.record),
                                PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')

    def tearDown(self):
        self.temp.cleanup()

    def write(self, name, text):
        target = self.repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')
        return target

    def run_adapter(self, *arguments, **environment):
        return subprocess.run([sys.executable, str(Path(validation.__file__).resolve()), *arguments], cwd=self.repo,
                              env=self.environment | environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, timeout=15)

    def assert_success(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_unittest_executes_worktree_sources_instead_of_inherited_pythonpath(self):
        outside = self.root / 'foreign sources'
        outside.mkdir()
        (outside / 'sample.py').write_text('VALUE = "original checkout"\n')
        self.write('src/sample.py', 'VALUE = "candidate worktree"\n')
        self.write('tests/test_sample.py', 'import unittest, sample\nclass Sample(unittest.TestCase):\n    def test_candidate(self): self.assertEqual(sample.VALUE, "candidate worktree")\n')
        result = self.run_adapter('unittest', '--python', sys.executable, '--start', 'tests', PYTHONPATH=str(outside))
        self.assert_success(result)
        self.assertIn('Ran 1 test', result.stderr)
        self.assertFalse(list(self.repo.rglob('*.pyc')))

    def test_unittest_zero_tests_all_skipped_and_failures_are_nonzero(self):
        path = self.write('tests/test_sample.py', 'ANSWER = 42\n')
        self.assertNotEqual(self.run_adapter('unittest').returncode, 0)
        path.write_text('import unittest\n@unittest.skip("later")\nclass Sample(unittest.TestCase):\n    def test_skip(self): pass\n')
        result = self.run_adapter('unittest')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('All unittest tests were skipped', result.stderr)
        path.write_text('import unittest\nclass Sample(unittest.TestCase):\n    def test_fail(self): self.fail("expected failure fixture")\n')
        self.assertNotEqual(self.run_adapter('unittest').returncode, 0)

    def test_check_target_cannot_escape_or_use_symlink(self):
        result = self.run_adapter('unittest', '--start', '../outside')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('relative path', result.stderr)

    def test_pytest_exit_and_xml_are_both_required(self):
        self.write('pytest.py', 'import os, pathlib, sys\npayload = os.environ.get("FIXTURE_REPORT")\nif payload: pathlib.Path(sys.argv[sys.argv.index("--junitxml") + 1]).write_text(payload)\nraise SystemExit(int(os.environ.get("FIXTURE_EXIT", "0")))\n')
        self.assert_success(self.run_adapter('pytest', FIXTURE_REPORT=JUNIT_PASS))
        for environment in ({'FIXTURE_REPORT': JUNIT_SKIP}, {'FIXTURE_EXIT': '5'},
                            {'FIXTURE_REPORT': JUNIT_PASS, 'FIXTURE_EXIT': '1'}, {}):
            with self.subTest(environment=environment):
                self.assertNotEqual(self.run_adapter('pytest', **environment).returncode, 0)

    @unittest.skipIf(os.name == 'nt', 'POSIX shebang fake executable; XML and Python adapter cases run on Windows')
    def test_unity_rc_zero_failure_missing_and_stale_reports_are_nonzero(self):
        self.artifacts.mkdir()
        (self.artifacts / 'results.xml').write_text(NUNIT_PASS)
        for report in (NUNIT_FAIL, ''):
            with self.subTest(report=report):
                result = self.run_adapter('unity', '--editor', str(self.tool), '--platform', 'EditMode', FIXTURE_REPORT=report)
                self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.artifacts / 'results.xml').read_text(), NUNIT_PASS)

    @unittest.skipIf(os.name == 'nt', 'POSIX shebang fake executable')
    def test_unity_records_outside_checkout_and_passes_literal_spaced_paths(self):
        result = self.run_adapter('unity', '--editor', str(self.tool), '--platform', 'PlayMode', FIXTURE_REPORT=NUNIT_PASS)
        self.assert_success(result)
        args = json.loads(self.record.read_text())['argv']
        self.assertEqual(args[args.index('-projectPath') + 1], str(self.repo.resolve()))
        report = Path(args[args.index('-testResults') + 1])
        self.assertIn(self.artifacts, report.parents)
        self.assertNotIn(self.repo, report.parents)
        self.assertNotIn('-quit', args)
        self.assertNotIn('-runSynchronously', args)
        self.assertFalse((self.repo / 'results.xml').exists())
        self.assertNotEqual(self.run_adapter('unity', '--editor', str(self.tool), '--platform', 'PlayMode',
                                            FIXTURE_REPORT=NUNIT_PASS, FIXTURE_EXIT='3').returncode, 0)

    def test_artifact_paths_in_checkout_are_rejected_before_tool_launch(self):
        result = self.run_adapter('unity', '--editor', str(self.tool), '--platform', 'EditMode',
                                  JARVIS_CHECK_ARTIFACTS=str(self.repo / 'results'), FIXTURE_REPORT=NUNIT_PASS)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('outside the checkout', result.stderr)
        self.assertFalse(self.record.exists())
        result = self.run_adapter('pytest', JARVIS_CHECK_ARTIFACTS='relative-results')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('absolute path', result.stderr)

    @unittest.skipIf(os.name == 'nt', 'POSIX shebang fake executable')
    def test_dotnet_checks_every_target_report_and_never_accepts_no_tests(self):
        self.write('Fixture.sln', 'fixture solution')
        result = self.run_adapter('dotnet', '--tool', str(self.tool), '--target', 'Fixture.sln', FIXTURE_TOOL='dotnet', FIXTURE_REPORT=TRX_PASS)
        self.assert_success(result)
        args = json.loads(self.record.read_text())['argv']
        self.assertIn('trx;LogFilePrefix=jarvis', args)
        self.assertEqual(args[1], 'Fixture.sln')
        for report, second in ((TRX_FAIL, ''), (TRX_PASS, TRX_FAIL), ('', '')):
            with self.subTest(report=report, second=second):
                result = self.run_adapter('dotnet', '--tool', str(self.tool), '--target', 'Fixture.sln',
                                          FIXTURE_TOOL='dotnet', FIXTURE_REPORT=report, FIXTURE_SECOND_REPORT=second)
                self.assertNotEqual(result.returncode, 0)

    @unittest.skipIf(os.name == 'nt', 'POSIX shebang fake executable')
    def test_gradle_requires_fresh_reports_and_uses_java_without_shell(self):
        self.write('gradle/wrapper/gradle-wrapper.jar', 'fixture jar')
        stale = self.write('app/build/test-results/testDebugUnitTest/TEST-fixture.xml', JUNIT_PASS)
        result = self.run_adapter('gradle', '--java', str(self.tool), FIXTURE_TOOL='gradle')
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(stale.exists())
        result = self.run_adapter('gradle', '--java', str(self.tool), FIXTURE_TOOL='gradle', FIXTURE_REPORT=JUNIT_PASS)
        self.assert_success(result)
        args = json.loads(self.record.read_text())['argv']
        self.assertIn('org.gradle.wrapper.GradleWrapperMain', args)
        self.assertIn('--rerun-tasks', args)
        self.assertNotIn('cmd.exe', args)
        self.assertTrue(list(self.artifacts.rglob('TEST-*.xml')) or list(self.artifacts.rglob('*-TEST-*.xml')))

    @unittest.skipIf(os.name == 'nt', 'POSIX shebang fake executable')
    def test_cargo_requires_executed_passing_tests(self):
        self.assert_success(self.run_adapter('cargo', '--tool', str(self.tool), FIXTURE_TOOL='cargo'))
        for output in ('test result: ok. 0 passed; 0 failed; 0 ignored;', 'test result: FAILED. 0 passed; 1 failed; 0 ignored;', 'Nothing to do'):
            with self.subTest(output=output):
                result = self.run_adapter('cargo', '--tool', str(self.tool), FIXTURE_TOOL='cargo', FIXTURE_CARGO_OUTPUT=output)
                self.assertNotEqual(result.returncode, 0)

    @unittest.skipIf(os.name == 'nt', 'POSIX shebang fake executable')
    def test_script_uses_fixed_argument_array_and_ci_environment(self):
        result = self.run_adapter('script', '--tool', str(self.tool), '--name', 'test', FIXTURE_TOOL='script')
        self.assert_success(result)
        record = json.loads(self.record.read_text())
        self.assertEqual(record['argv'], ['run', 'test'])
        self.assertEqual(record['CI'], 'true')
        self.assertEqual(record['PYTHONPATH'].split(os.pathsep)[0], str(self.repo.resolve()))
        self.assertNotEqual(self.run_adapter('script', '--tool', str(self.tool), '--name', 'test',
                                            FIXTURE_TOOL='script', FIXTURE_EXIT='1').returncode, 0)


if __name__ == '__main__':
    unittest.main()
