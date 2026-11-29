"""Exercise the installed wheel, including its private execution-gate module.

Run after a non-editable installation: python -I tests/installed_smoke.py
"""
from pathlib import Path
import json
import subprocess
import sys
import tempfile

import jarvis_orchestrator
from jarvis_orchestrator.engine import Engine
from jarvis_orchestrator.storage import Store


def main():
    checkout = Path(__file__).resolve().parents[1]
    package = Path(jarvis_orchestrator.__file__).resolve()
    if checkout in package.parents:
        raise AssertionError('Smoke test must import the installed package, not the source checkout')
    with tempfile.TemporaryDirectory(prefix='jarvis-installed-') as directory:
        root = Path(directory)
        repo = root / 'repo'
        repo.mkdir()
        (repo / 'source.txt').write_text('unchanged\n', encoding='utf-8')
        for arguments in [('init', '--quiet'), ('add', '.'), ('commit', '--quiet', '-m', 'base')]:
            subprocess.run(['git', '-C', str(repo), '-c', 'user.name=Installed Smoke',
                            '-c', 'user.email=smoke@example.invalid', '-c', 'commit.gpgsign=false',
                            '-c', 'core.hooksPath=/dev/null', *arguments], check=True, capture_output=True)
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
        print(json.dumps({'version': jarvis_orchestrator.__version__, 'package': str(package),
                          'status': result['status'], 'source_preserved': True}))


if __name__ == '__main__':
    main()
