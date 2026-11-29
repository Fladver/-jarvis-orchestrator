from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from jarvis_orchestrator.context import _git_bytes, collect_context, read_project_file, safe_relative_path, tracked_files
from jarvis_orchestrator.git_workspace import GitError, inspect_repository


class ContextTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='jarvis-context-test-')
        self.root = Path(self.temp.name)
        self.repo = self.root / 'project'
        self.repo.mkdir()
        self.git('init', '-q', '-b', 'main')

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

    def test_existing_rules_and_task_relevant_docs_have_provenance(self):
        rules = 'Use the existing HTTP client. Follow [rules](docs/network.md).\n'
        self.write('AGENTS.md', rules)
        self.write('README.md', 'Project overview')
        self.write('docs/network.md', 'Networking retries use exponential backoff.')
        self.write('docs/painting.md', 'Art references')
        self.commit()
        before = self.git('status', '--porcelain')
        result = collect_context(self.repo, 'Implement network retry backoff')
        self.assertIn('Networking retries', result['text'])
        self.assertEqual(result['sources'][0]['path'], 'AGENTS.md')
        self.assertEqual(result['sources'][0]['sha256'], hashlib.sha256((self.repo / 'AGENTS.md').read_bytes()).hexdigest())
        self.assertEqual(result['sources'][0]['hash_scope'], 'full_file')
        self.assertEqual(result['sources'][0]['scope'], '.')
        self.assertEqual(len(result['repository_head']), 40)
        self.assertEqual(self.git('status', '--porcelain'), before)

    def test_untracked_bulk_credentials_and_symlinks_are_not_ingested(self):
        self.write('README.md', 'Safe documentation')
        self.write('.env', 'password=very-private')
        self.write('.codex/auth.json', '{"access_token":"never-read"}')
        self.write('node_modules/tool/README.md', 'generated bulk')
        self.write('docs/private.key', 'private key data')
        self.commit()
        self.write('docs/untracked.md', 'private untracked notes')
        result = collect_context(self.repo, 'private notes')
        self.assertNotIn('very-private', result['text'])
        self.assertNotIn('never-read', result['text'])
        self.assertNotIn('generated bulk', result['text'])
        self.assertNotIn('untracked notes', result['text'])
        self.assertEqual([source['path'] for source in result['sources']], ['README.md'])

    @unittest.skipUnless(hasattr(os, 'symlink'), 'symlinks unavailable')
    def test_symlinked_document_cannot_escape_repository(self):
        self.write('README.md', 'safe')
        outside = self.root / 'outside.md'
        outside.write_text('DO NOT INGEST')
        try:
            (self.repo / 'AGENTS.md').symlink_to(outside)
        except OSError:
            self.skipTest('symlink permission unavailable')
        self.commit()
        self.assertIsNone(read_project_file(self.repo, 'AGENTS.md'))
        self.assertNotIn('AGENTS.md', tracked_files(self.repo)[1])
        self.assertNotIn('DO NOT INGEST', collect_context(self.repo, 'rules')['text'])

    def test_included_sources_are_bounded_and_truncation_is_explicit(self):
        self.write('AGENTS.md', 'Rule ' * 6000)
        for index in range(25):
            self.write(f'docs/topic{index}.md', 'detail ' * 500)
        self.commit()
        result = collect_context(self.repo, 'topic', max_chars=1200)
        self.assertLessEqual(len(result['text']), 1200)
        self.assertEqual(result['sources'][0]['path'], 'AGENTS.md')
        self.assertTrue(result['sources'][0]['truncated'])
        self.assertEqual(result['sources'][0]['hash_scope'], 'included_bytes')
        self.assertIn('limited', ' '.join(result['warnings']))

    def test_embedded_tokens_are_redacted_but_original_hash_is_retained(self):
        text = 'API_KEY=ultra-private\n"password": "another-private"\nToken example ghp_' + 'x' * 30 + '\n'
        self.write('README.md', text)
        self.commit()
        result = collect_context(self.repo, 'authentication')
        self.assertNotIn('ultra-private', result['text'])
        self.assertNotIn('another-private', result['text'])
        self.assertNotIn('x' * 30, result['text'])
        self.assertIn('REDACTED', result['text'])
        self.assertTrue(result['sources'][0]['redacted'])
        self.assertEqual(result['sources'][0]['sha256'], hashlib.sha256((self.repo / 'README.md').read_bytes()).hexdigest())

    def test_relative_rules_links_remain_tracked_and_scoped(self):
        self.write('sub/AGENTS.md', '[policy](../policy.rst) [secret](../.env) [external](https://example.invalid/x)')
        self.write('policy.rst', 'Referenced project conventions')
        self.write('.env', 'DO NOT INGEST')
        self.write('.cursor/rules/style.mdc', 'Use existing formatting')
        self.commit()
        result = collect_context(self.repo, 'project conventions')
        self.assertIn('Referenced project conventions', result['text'])
        self.assertIn('Use existing formatting', result['text'])
        self.assertNotIn('DO NOT INGEST', result['text'])
        sub = next(source for source in result['sources'] if source['path'] == 'sub/AGENTS.md')
        self.assertEqual(sub['scope'], 'sub')

    def test_binary_files_and_traversal_are_rejected(self):
        self.write('README.md', 'text')
        (self.repo / 'docs.bin').write_bytes(b'a\x00b')
        for path in ('../outside.md', '/tmp/x', 'docs/../README.md', 'docs\\x', 'docs//x', './README.md', '.env.local', 'credentials/key.txt'):
            with self.subTest(path=path):
                self.assertFalse(safe_relative_path(path))
                self.assertIsNone(read_project_file(self.repo, path))
        self.assertIsNone(read_project_file(self.repo, 'docs.bin'))

    def test_invalid_context_inputs_fail_before_inventory(self):
        for goal, limit in ((None, 1000), ('x\x00y', 1000), ('x', 1), ('x', True), ('x', 300_000)):
            with self.subTest(goal=goal, limit=limit), self.assertRaises(ValueError):
                collect_context(self.repo, goal, max_chars=limit)

    def test_inventory_output_limit_fails_instead_of_using_partial_paths(self):
        self.write('README.md', 'safe')
        for index in range(20):
            self.write(f'docs/reference-{index}.md', 'tracked reference')
        self.commit()
        with self.assertRaisesRegex(GitError, 'budget'):
            _git_bytes(inspect_repository(self.repo), ['ls-files', '--stage', '-z'], max_bytes=128)


if __name__ == '__main__':
    unittest.main()
