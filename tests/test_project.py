from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from jarvis_orchestrator.project import inspect_project


class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='jarvis-project-test-')
        self.root = Path(self.temp.name)
        self.repo = self.root / 'project'
        self.repo.mkdir()
        self.git('init', '-q', '-b', 'main')
        self.write('README.md', 'Fixture project\n')

    def tearDown(self):
        self.temp.cleanup()

    def git(self, *args):
        env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1', HOME=str(self.root), USERPROFILE=str(self.root))
        return subprocess.run(['git', '-C', str(self.repo), '-c', 'core.hooksPath=' + os.devnull,
                               '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', *args],
                              env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True).stdout

    def write(self, path, text):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')
        return target

    def commit(self):
        self.git('add', '--all')
        self.git('commit', '-qm', 'fixture')

    def inspect(self, **kwargs):
        with patch('jarvis_orchestrator.project._tool', side_effect=lambda name: str(self.root / 'tools' / name)):
            return inspect_project(self.repo, **kwargs)

    def check(self, result, identifier):
        return next(check for check in result['suggested_checks'] if check['id'] == identifier)

    def test_python_discovery_never_executes_setup_or_imports_tests(self):
        payload = 'from pathlib import Path\nPath("EXECUTED").write_text("bad")\n'
        self.write('setup.py', payload)
        self.write('tests/test_project.py', payload + 'import unittest\nclass Tests(unittest.TestCase): pass\n')
        self.commit()
        result = self.inspect()
        check = self.check(result, 'python-unittest')
        self.assertTrue(check['available'])
        self.assertEqual(check['argv'][0], sys.executable)
        self.assertTrue(Path(check['argv'][1]).is_absolute())
        self.assertIn('tests', check['argv'])
        self.assertFalse((self.repo / 'EXECUTED').exists())
        self.assertTrue(result['working_tree_clean'])
        self.assertTrue(result['ready'])
        self.assertEqual(self.git('status', '--porcelain'), b'')

    def test_untracked_test_sources_do_not_become_approved_checks(self):
        self.write('pyproject.toml', '[project]\nname="fixture"\n')
        self.commit()
        self.write('tests/test_untracked.py', 'import unittest\n')
        result = self.inspect()
        self.assertEqual(result['suggested_checks'], [])
        self.assertFalse(result['working_tree_clean'])
        self.assertFalse(result['ready'])
        self.assertIn('no passing placeholder', ' '.join(result['warnings']))
        self.assertTrue((self.repo / 'tests/test_untracked.py').exists())

    def test_hidden_index_edits_are_detected_and_preserved(self):
        self.write('tests/test_value.py', 'import unittest\nclass Value(unittest.TestCase):\n    def test_value(self): self.assertTrue(True)\n')
        target = self.write('value.py', 'VALUE = 0\n')
        self.commit()
        self.git('update-index', '--assume-unchanged', 'value.py')
        target.write_text('VALUE = 42\n', encoding='utf-8')
        before = self.git('ls-files', '-v')
        result = self.inspect()
        self.assertFalse(result['working_tree_clean'])
        self.assertFalse(result['ready'])
        self.assertEqual(target.read_text(), 'VALUE = 42\n')
        self.assertEqual(before, self.git('ls-files', '-v'))

    def test_pytest_missing_environment_is_explicit(self):
        self.write('pyproject.toml', '[tool.pytest.ini_options]\ntestpaths=["tests"]\n')
        self.write('tests/test_feature.py', 'def test_feature(): assert True\n')
        self.commit()
        with patch('jarvis_orchestrator.project._pytest_installed', return_value=False):
            result = self.inspect()
        check = self.check(result, 'python-pytest')
        self.assertFalse(check['available'])
        self.assertIn('install', check['reason'])
        self.assertFalse(result['ready'])

    def test_javascript_selects_declared_manager_and_finite_real_scripts(self):
        self.write('package.json', json.dumps({'packageManager': 'pnpm@9.0.0', 'scripts': {
            'test': 'vitest run', 'typecheck': 'tsc --noEmit', 'lint': 'eslint .', 'build': 'vite build'}}))
        self.write('src/app.ts', 'export const answer = 42;')
        self.write('pnpm-lock.yaml', 'lockfileVersion: 9')
        self.commit()
        result = self.inspect()
        self.assertIn('JavaScript/TypeScript', result['technologies'])
        self.assertEqual(len(result['suggested_checks']), 4)
        self.assertTrue(all(check['available'] for check in result['suggested_checks']))
        check = self.check(result, 'javascript-test')
        self.assertIn(str(self.root / 'tools/pnpm'), check['argv'])
        self.assertEqual(self.check(result, 'javascript-build')['strength'], 'build')

    def test_noop_scripts_and_watchers_cannot_satisfy_setup(self):
        self.write('package.json', json.dumps({'scripts': {'test': 'echo "No test specified" && exit 0',
                                                          'build': 'true', 'lint': 'eslint . --watch'}}))
        self.commit()
        result = self.inspect()
        self.assertEqual([check['id'] for check in result['suggested_checks']], ['javascript-lint'])
        self.assertFalse(result['suggested_checks'][0]['available'])
        self.assertFalse(result['ready'])
        self.assertIn('placeholder', ' '.join(result['warnings']))

    def test_malformed_oversized_and_symlink_manifests_are_not_run(self):
        self.write('package.json', '{"scripts":')
        self.write('Cargo.toml', 'x' * 70_000)
        self.commit()
        result = self.inspect()
        self.assertEqual(result['suggested_checks'], [])
        self.assertIn('invalid JSON', ' '.join(result['warnings']))
        self.assertIn('oversized', ' '.join(result['warnings']))

    def test_unity_absence_is_explicit_and_never_replaced_with_dummy_check(self):
        self.write('ProjectSettings/ProjectVersion.txt', 'm_EditorVersion: 2022.3.21f1\n')
        self.write('Assets/Scene.unity', 'scene placeholder')
        self.write('Packages/manifest.json', json.dumps({'dependencies': {'com.unity.test-framework': '1.1.33'}}))
        self.commit()
        with patch('jarvis_orchestrator.project._unity_editor', return_value=None):
            result = self.inspect()
        self.assertIn('Unity/C#', result['technologies'])
        self.assertEqual([check['id'] for check in result['suggested_checks']], ['unity-editmode', 'unity-playmode'])
        self.assertTrue(all(not check['available'] for check in result['suggested_checks']))
        self.assertTrue(all('2022.3.21f1' in check['reason'] for check in result['suggested_checks']))
        self.assertFalse(result['ready'])

    def test_unity_available_editor_yields_xml_validating_checks(self):
        self.write('ProjectSettings/ProjectVersion.txt', 'm_EditorVersion: 6000.0.1f1\n')
        self.write('Assets/Tests/Test.asmdef', '{"optionalUnityReferences":["TestAssemblies"]}')
        self.commit()
        with patch('jarvis_orchestrator.project._unity_editor', return_value=str(self.root / 'Unity')):
            result = self.inspect()
        for check in result['suggested_checks']:
            self.assertTrue(check['available'])
            self.assertIn('unity', check['argv'])
            self.assertIn('NUnit XML', check['reason'])
            self.assertNotIn('-quit', check['argv'])

    def test_dotnet_selects_solution_and_has_distinct_test_and_build_strengths(self):
        self.write('App.sln', 'Microsoft Visual Studio Solution File')
        self.write('tests/App.Tests.csproj', '<Project><ItemGroup><PackageReference Include="Microsoft.NET.Test.Sdk" Version="17.0" /></ItemGroup></Project>')
        self.commit()
        result = self.inspect()
        tests, build = self.check(result, 'dotnet-tests'), self.check(result, 'dotnet-build')
        self.assertEqual(tests['strength'], 'tests')
        self.assertIn('App.sln', tests['argv'])
        self.assertEqual(build['strength'], 'build')
        self.assertIn('--build', build['argv'])

    def test_android_uses_java_wrapper_without_implicit_batch_shell(self):
        self.write('build.gradle.kts', 'plugins { id("com.android.application") }')
        self.write('gradle/wrapper/gradle-wrapper.properties', 'distributionUrl=https://services.gradle.org/distributions/gradle.zip')
        self.write('gradle/wrapper/gradle-wrapper.jar', 'fixture wrapper bytes')
        self.commit()
        result = self.inspect()
        self.assertIn('Android', result['technologies'])
        tests = self.check(result, 'gradle-tests')
        self.assertTrue(tests['available'])
        self.assertIn('--java', tests['argv'])
        self.assertFalse(any(arg.endswith(('.bat', '.cmd')) for arg in tests['argv']))
        self.assertEqual(self.check(result, 'android-build')['strength'], 'build')

    def test_gradle_missing_wrapper_stays_unavailable(self):
        self.write('settings.gradle', 'rootProject.name = "fixture"')
        self.commit()
        result = self.inspect()
        check = self.check(result, 'gradle-tests')
        self.assertFalse(check['available'])
        self.assertIn('wrapper JAR', check['reason'])

    def test_rust_tests_require_evidence_and_compilation_is_labelled_separately(self):
        self.write('Cargo.toml', '[package]\nname="fixture"\nversion="0.1.0"\n')
        self.write('src/lib.rs', '#[test]\nfn works() { assert_eq!(1, 1); }\n')
        self.commit()
        result = self.inspect()
        self.assertEqual(self.check(result, 'rust-tests')['strength'], 'tests')
        self.assertEqual(self.check(result, 'rust-check')['strength'], 'build')

    def test_missing_package_manager_is_not_silently_installed(self):
        self.write('package.json', json.dumps({'scripts': {'test': 'node --test'}}))
        self.commit()
        with patch('jarvis_orchestrator.project._tool', return_value=None):
            result = inspect_project(self.repo)
        self.assertFalse(self.check(result, 'javascript-test')['available'])
        self.assertNotIn('npx', self.check(result, 'javascript-test')['argv'])
        self.assertEqual(self.git('status', '--porcelain'), b'')


if __name__ == '__main__':
    unittest.main()
