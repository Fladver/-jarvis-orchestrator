"""Exercise the installed wheel, including its private execution-gate module.

Run after a non-editable installation: python -I tests/installed_smoke.py
"""
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile

import jarvis_orchestrator
from jarvis_orchestrator.engine import Engine
from jarvis_orchestrator.storage import Store
from jarvis_orchestrator.service import ProjectService


def main():
    checkout = Path(__file__).resolve().parents[1]
    package = Path(jarvis_orchestrator.__file__).resolve()
    if checkout in package.parents:
        raise AssertionError('Smoke test must import the installed package, not the source checkout')
    for relative in ('resources/codex_skill/SKILL.md', 'resources/codex_skill/agents/openai.yaml',
                     'resources/codex_skill/references/recovery.md', 'resources/dashboard.html', 'validation.py'):
        if not package.parent.joinpath(relative).is_file():
            raise AssertionError('Missing installed resource: ' + relative)
    with tempfile.TemporaryDirectory(prefix='jarvis-installed-') as directory:
        root = Path(directory)
        repo = root / 'repo'
        repo.mkdir()
        (repo / 'source.txt').write_text('unchanged\n', encoding='utf-8')
        (repo / 'tests').mkdir()
        (repo / 'tests' / 'test_answer.py').write_text(
            'import unittest\nfrom pathlib import Path\nclass Answer(unittest.TestCase):\n'
            '    def test_answer(self):\n        self.assertEqual(Path("answer.txt").read_text(), "42")\n', encoding='utf-8')
        for arguments in [('init', '--quiet'), ('config', 'core.autocrlf', 'false'),
                          ('add', '.'), ('commit', '--quiet', '-m', 'base')]:
            subprocess.run(['git', '-C', str(repo), '-c', 'user.name=Installed Smoke',
                            '-c', 'user.email=smoke@example.invalid', '-c', 'commit.gpgsign=false',
                            '-c', 'core.hooksPath=' + os.devnull, *arguments], check=True, capture_output=True)
        engine = Engine(Store(root / 'state'))
        run_id = engine.create({
            'name': 'installed-smoke', 'backend': {'kind': 'command'},
            'policy': {'sandbox': 'workspace-write'},
            'tasks': [{'id': 'write', 'write': True, 'max_attempts': 1,
                       'command': [sys.executable, '-c', "from pathlib import Path; Path('answer.txt').write_text('42')"]}],
            'checks': [{'argv': [sys.executable, '-c', "from pathlib import Path; assert Path('answer.txt').read_text() == '42'"]}],
        }, repo)
        result = engine.run(run_id)
        if result['status'] != 'accepted':
            raise AssertionError(result['error'])
        patch = Path(engine.export(run_id, root / 'result.patch'))
        if b'answer.txt' not in patch.read_bytes() or (repo / 'answer.txt').exists():
            raise AssertionError('Installed package did not preserve and export its result')
        fake = root / 'fake_codex.py'
        fake.write_text('''import json, os, sys
from pathlib import Path
sys.stdin.read()
output = Path(sys.argv[sys.argv.index('--output-last-message') + 1])
if os.environ['JARVIS_TASK_ID'] == 'jarvis-review':
    report = json.dumps({'verdict':'pass','summary':'Reviewed answer','findings':[]})
else:
    Path('answer.txt').write_text('42', encoding='utf-8')
    report = 'Implemented answer'
output.write_text(report, encoding='utf-8')
print(json.dumps({'type':'turn.completed','usage':{'total_tokens':7}}))
''', encoding='utf-8')
        service = ProjectService(engine.store)
        project = service.enroll(repo, backend={'kind':'codex','argv':[sys.executable,str(fake)]})
        plan = service.prepare(project['id'], 'Create the verified answer file')
        product_run = engine.run(service.register_plan(plan['id']))
        if product_run['status'] != 'accepted':
            raise AssertionError(product_run['error'])
        service.apply(product_run['id'])
        if (repo / 'answer.txt').read_text() != '42':
            raise AssertionError('Installed ordinary-language workflow did not apply its verified result')
        print(json.dumps({'version': jarvis_orchestrator.__version__, 'package': str(package),
                          'status': result['status'], 'source_preserved_until_apply': True,
                          'product_status':product_run['status'], 'resources': 'present'}))


if __name__ == '__main__':
    main()
