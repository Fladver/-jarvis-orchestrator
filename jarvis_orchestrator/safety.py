"""Bounded, advisory command diagnostics; never a shell or a safety proof."""
from __future__ import annotations

import re


def _name(value: str) -> str:
    return value.replace('\\', '/').rsplit('/', 1)[-1].lower().removesuffix('.exe')


def command_warnings(argv: list[str], location: str = 'command') -> list[dict]:
    """Recognize common destructive commands without evaluating their text.

    This deliberately does not claim completeness: aliases, encoded scripts,
    wrappers, package scripts, and arbitrary programs can hide side effects.
    Each warning is data for the operator, never an authorization decision.
    """
    if not argv:
        return []
    exe, args = _name(argv[0]), argv[1:]
    lowered = [arg.lower() for arg in args]
    result = []

    def warn(code, message, severity='warning'):
        result.append({'code': code, 'severity': severity, 'location': location,
                       'message': message, 'argv': list(argv)})

    if exe in {'rm', 'rmdir', 'rd', 'del', 'erase', 'remove-item'}:
        warn('destructive-delete', 'Deletes files or directories. Check the exact targets and keep recoverable copies.')
    if exe in {'mkfs', 'format', 'format.com', 'diskpart', 'wipefs', 'shred', 'sdelete'} or exe.startswith('mkfs.'):
        warn('destructive-storage', 'May erase or overwrite filesystem data or storage devices.')
    if exe == 'dd' and any(arg.startswith('of=') for arg in args):
        warn('destructive-overwrite', 'dd writes directly to its output target and can overwrite existing data.')
    if exe == 'git':
        # Global Git flags can precede the subcommand. Inspect only subsequent
        # command-shaped tokens; a warning is advisory even for unusual flags.
        for index, arg in enumerate(lowered):
            tail = lowered[index + 1:]
            if arg == 'reset' and '--hard' in tail:
                warn('git-discard', 'git reset --hard discards tracked working changes.')
            elif arg == 'clean' and any(t.startswith('-') and ('f' in t or t == '--force') for t in tail):
                warn('git-delete-untracked', 'git clean can delete untracked and ignored files that Git cannot recover.')
            elif arg == 'push' and any(t == '-f' or t.startswith('--force') or t.startswith('+') for t in tail):
                warn('git-rewrite-remote', 'Force-pushing can replace remote history and affect other contributors.')
            elif arg in {'restore', 'checkout'} and ('--' in tail or arg == 'restore'):
                warn('git-discard', 'This command may replace working files with a recorded Git version.')
    if exe in {'sudo', 'doas'}:
        warn('privileged-command', 'Runs with elevated privileges; a worktree does not restrict access to the rest of the machine.')
    shells = {'sh', 'bash', 'zsh', 'dash', 'fish', 'cmd', 'powershell', 'pwsh'}
    if exe in shells:
        warn('opaque-shell', 'An explicit shell can execute multiple commands. Inspect the complete script; static validation cannot establish safety.', 'info')
        # Bounded lexical recognition only. No expansion, execution, or
        # recursive parsing of arbitrary source code.
        script = ' '.join(args)[:262_144]
        patterns = (
            (r'(?i)(?:^|[;&|\n\s])(?:rm\s|rmdir\s|rd\s+/s|del\s|erase\s|remove-item\s)', 'destructive-delete', 'The shell script contains a file deletion command.'),
            (r'(?i)\bgit\s+(?:reset\s+--hard|clean\s+-[^\s]*f|push\s+--force)', 'git-destructive-script', 'The shell script contains a Git command which can discard data or rewrite history.'),
            (r'(?i)\b(?:drop\s+(?:database|table)|truncate\s+table)\b', 'destructive-database', 'The script appears to remove database data.'),
        )
        for pattern, code, message in patterns:
            if re.search(pattern, script):
                warn(code, message)
    elif exe in {'python', 'python3', 'node', 'ruby', 'perl'} and any(arg in {'-c', '-e', '--eval'} for arg in args):
        warn('opaque-script', 'Inline program code can have arbitrary side effects. This validator does not analyze the program.', 'info')
    if exe in {'npm', 'pnpm', 'yarn', 'bun', 'make', 'gradle', 'gradlew', 'gradlew.bat', 'mvn'}:
        warn('project-script', 'Project scripts are executable code. Only run checks from repositories you trust.', 'info')
    return result


def workflow_warnings(definition: dict) -> list[dict]:
    """Return deterministic warnings for every executable surface."""
    results = []
    if definition['backend']['kind'] == 'codex':
        results += command_warnings(definition['backend']['argv'], 'backend.argv')
    for i, task in enumerate(definition['tasks']):
        if task.get('command'):
            results += command_warnings(task['command'], f'tasks[{i}].command')
        for j, check in enumerate(task['checks']):
            results += command_warnings(check['argv'], f'tasks[{i}].checks[{j}].argv')
    for i, check in enumerate(definition['checks']):
        results += command_warnings(check['argv'], f'checks[{i}].argv')
    if definition['repair'].get('command'):
        results += command_warnings(definition['repair']['command'], 'repair.command')
    return results
