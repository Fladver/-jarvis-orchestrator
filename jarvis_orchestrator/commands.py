"""Friendly project commands, preserving the original JSON automation CLI."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

from .models import ValidationError


PRODUCT_COMMANDS = frozenset({'setup', 'inspect', 'projects', 'plan', 'plan-show', 'ask', 'execute', 'apply',
                              'watch', 'dashboard', 'disconnect', 'update', 'uninstall', 'capabilities', 'benchmark', 'benchmark-prepare'})


def add_commands(commands):
    def command(name, help):
        value = commands.add_parser(name, help=help)
        value.add_argument('--json', action='store_true', help='Machine-readable result')
        return value
    setup = command('setup', 'Connect Codex and detect this project once')
    setup.add_argument('repo', nargs='?', type=Path)
    setup.add_argument('--no-connect', action='store_true', help='Enroll the project without changing Codex integration')
    setup.add_argument('--mode', choices=('economy', 'balanced', 'quality'), default='balanced')
    setup.add_argument('--check', action='append', dest='check_ids', help='Select a discovered check ID (repeatable)')
    setup.add_argument('--unity-editor', type=Path)
    setup.add_argument('--model', help='Explicit operator-selected model identifier; default uses Codex default')
    setup.add_argument('--probe-models', action='store_true', help='Read available models from Codex app-server; no generation')
    inspect = command('inspect', 'Detect project tools, checks and existing context without running scripts')
    inspect.add_argument('repo', nargs='?', type=Path, default=Path.cwd())
    inspect.add_argument('--unity-editor', type=Path)
    command('projects', 'Show connected projects and their readiness')
    for name in ('plan', 'ask'):
        value = command(name, 'Prepare a task in ordinary language' if name == 'plan' else 'Run a task with discovered checks')
        value.add_argument('goal')
        value.add_argument('--repo', type=Path, default=Path.cwd())
        value.add_argument('--mode', choices=('economy', 'balanced', 'quality'))
        if name == 'ask':
            value.add_argument('--background', action='store_true')
            value.add_argument('--apply', action='store_true', help='Fast-forward the clean source checkout after acceptance')
    command('plan-show', 'Inspect an immutable prepared plan').add_argument('plan_id')
    value = command('execute', 'Execute a prepared plan without duplicate registration')
    value.add_argument('plan_id')
    value.add_argument('--background', action='store_true')
    value.add_argument('--apply', action='store_true')
    command('apply', 'Apply a verified result to its unchanged source checkout').add_argument('run_id')
    watch = command('watch', 'Show live workers, checks and local token budget')
    watch.add_argument('run_id', nargs='?')
    watch.add_argument('--once', action='store_true')
    dashboard = command('dashboard', 'Open the local progress panel')
    dashboard.add_argument('--port', type=int, default=0)
    dashboard.add_argument('--no-open', action='store_true')
    command('disconnect', 'Remove owned Codex integration and preserve project history')
    update = command('update', 'Install a pinned Jarvis release without overwriting user configuration')
    update.add_argument('--revision', default='v0.2.0')
    update.add_argument('--source', type=Path)
    update.add_argument('--no-connect', action='store_true')
    command('uninstall', 'Remove owned integration/launchers and preserve saved work')
    capabilities = command('capabilities', 'Read model capabilities without generating a model response')
    capabilities.add_argument('--refresh', action='store_true', help='Contact the installed Codex app-server')
    benchmark = command('benchmark', 'Compare two completed runs without inventing cost or quality scores')
    benchmark.add_argument('baseline_run_id')
    benchmark.add_argument('jarvis_run_id')
    command('benchmark-prepare', 'Prepare a matched single-worker reference and Jarvis plan without starting models').add_argument('plan_id')


def welcome():
    print('Jarvis — verified development tasks in your usual Codex workflow.\n')
    print('1. In a Git project, run:  jarvis setup')
    print('2. Open Codex there and ask for the change in ordinary language.')
    print('   Or run:  jarvis ask "Describe the change" --apply')
    print('3. Watch progress:  jarvis dashboard\n')
    print('Small edits can stay in ordinary Codex. Jarvis is useful when independent checks, review or parallel work justify it.')
    print('Use jarvis --help for commands; jarvis doctor for tool diagnostics.')


def _emit(arguments, value, human=None):
    if arguments.json:
        from .cli import _emit as emit_json
        emit_json(value)
    elif human is not None:
        print(human)
    else:
        print(json.dumps(value, ensure_ascii=False, indent=2))


def _project_text(project):
    rows = [f"Project: {project['name']}", f"Directory: {project['repository']['root']}", f"Mode: {project['mode']}"]
    rows += [f"  Check {check['id']}: {check['label']} ({check['strength']})" for check in project['checks']]
    if not project['ready']:
        rows.append('No executable checks found. Install the project test tools, then run jarvis setup again.')
    elif not project.get('working_tree_clean_at_setup', True):
        rows.append('Checks configured. Save your working changes in Git before preparing a plan; Jarvis does not discard or stash them.')
    else:
        rows.append('Checks configured. Open Codex in this project and describe the task.')
    rows.extend(_warning_lines(project.get('warnings', [])))
    return '\n'.join(rows)


def _warning_lines(warnings):
    result = []
    for value in warnings[:8]:
        message = value.get('message', '') if isinstance(value, dict) else str(value)
        result.append('Note: ' + message[:700])
    if len(warnings) > 8:
        result.append(f'{len(warnings) - 8} additional notes are available with --json.')
    return result


def _plan_text(plan):
    summary = plan['definition']
    rows = [f"Plan: {plan['id']}", plan['goal'], f"Mode: {plan['mode']} · source {plan['repository']['head'][:12]}"]
    rows += [f"  {task['id']}: {task['role']} · {'writes' if task['write'] else 'read only'}" for task in summary['tasks']]
    rows += [f"Checks: {len(summary['checks'])} · maximum attempts: {summary['limits']['max_attempts']} · local token ceiling: {summary['limits']['max_total_tokens']:,}",
             'Subscription quota and actual cost are not inferred from this ceiling.']
    rows.extend(_warning_lines(plan.get('warnings', [])))
    return '\n'.join(rows)


def _status_text(value):
    usage = value.get('usage', {})
    rows = [f"Run {value['id']}: {value['status']}"]
    for task in value.get('tasks', []):
        rows.append(f"  {task['id']}: {task['status']}")
    rows.append('Usage: ' + json.dumps(usage, ensure_ascii=False))
    if value.get('error'):
        rows.append('Needs attention: ' + value['error'])
    if value.get('final_head'):
        rows.append('Verified commit: ' + value['final_head'])
    if value.get('integration'):
        rows.append('Result checkout: ' + value['integration']['path'])
    return '\n'.join(rows)


def _execute(arguments, store, service, plan):
    from .cli import _termination_interrupt, _STATUS_CODES
    if arguments.background and arguments.apply:
        raise ValidationError('--apply requires foreground execution; after a background run use jarvis apply RUN_ID')
    run_id = service.register_plan(plan['id'])
    if arguments.background:
        from .mcp import MCPServer
        result = MCPServer(store.state_dir)._launch(run_id)
        _emit(arguments, result, f"Run {run_id}: {result['status']}\nFollow it with jarvis watch {run_id} or jarvis dashboard.")
        return 0
    if not arguments.json:
        print(_plan_text(plan) + f'\n\nRunning {run_id}. Ctrl-C cancels owned workers and preserves work.\n', flush=True)
    from .engine import Engine
    try:
        with _termination_interrupt():
            result = Engine(store).run(run_id)
            if result['status'] == 'accepted' and arguments.apply:
                result['application'] = service.apply(run_id)
    except KeyboardInterrupt:
        store.request_cancel(run_id, summary=True)
        raise
    human = _status_text(result)
    if result.get('application'):
        human += '\nApplied to the original project. No remote push was performed.'
    elif result['status'] == 'accepted':
        human += f'\nApply the verified result: jarvis apply {run_id}'
    _emit(arguments, result, human)
    return _STATUS_CODES.get(result['status'], 1)


def handle(arguments) -> int:
    from .cli import doctor
    command = arguments.command
    if command == 'inspect':
        from .project import inspect_project
        result = inspect_project(arguments.repo, unity_editor=arguments.unity_editor)
        lines = [f"Project: {result['repository']['root']}", 'Technologies: ' + ', '.join(result['technologies'])]
        for check in result['suggested_checks']:
            lines.append(f"  {check['id']}: {'available' if check['available'] else 'unavailable'} · {check['label']} · {check.get('reason') or ''}")
        lines.extend(_warning_lines(result.get('warnings', [])))
        _emit(arguments, result, '\n'.join(lines))
        return 0
    if command in {'disconnect', 'uninstall', 'update'}:
        if command == 'disconnect':
            from .integration import disconnect_codex
            result = disconnect_codex(arguments.state_dir)
        elif command == 'uninstall':
            from .resources.installer import remove_installation
            result = remove_installation(arguments.state_dir)
        else:
            from .resources.installer import update_installation
            result = update_installation(revision=arguments.revision, source=arguments.source, no_connect=arguments.no_connect,
                                         state_dir=arguments.state_dir)
        _emit(arguments, result)
        return 0
    if command == 'capabilities':
        from .capabilities import get_capabilities
        _emit(arguments, get_capabilities(arguments.state_dir, refresh=arguments.refresh))
        return 0
    from .storage import Store
    from .service import ProjectService
    store = Store(arguments.state_dir)
    service = ProjectService(store)
    if command == 'setup':
        from . import git_workspace as git
        candidate = arguments.repo or Path.cwd()
        project = None
        try:
            git.inspect_repository(candidate, clean=False)
        except git.GitError:
            if arguments.repo is not None:
                raise
        else:
            models = None
            if arguments.probe_models:
                from .capabilities import get_capabilities
                capabilities = get_capabilities(store.state_dir, refresh=True)
                models = capabilities.get('models')
                if models is not None and not capabilities.get('worker_provider_match_verified', False):
                    # The catalog can reflect user config which exec ignores.
                    # Never silently pick its default as the worker's model.
                    models = [dict(model, isDefault=False, is_default=False) for model in models]
            project = service.enroll(candidate, mode=arguments.mode, check_ids=arguments.check_ids,
                                     unity_editor=arguments.unity_editor,
                                     model_mapping={'default': arguments.model} if arguments.model else None,
                                     available_models=models)
        integration = None
        if not arguments.no_connect:
            from .integration import connect_codex
            integration = connect_codex(store.state_dir)
        diagnostics = doctor()
        result = {'project': project, 'integration': integration, 'diagnostics': diagnostics,
                  'next': 'Open Codex in the connected project and describe your task' if project else 'In your Git project, run jarvis setup'}
        text = 'Jarvis setup completed.\n' + (_project_text(project) if project else 'In your Git project, run jarvis setup once.')
        if not diagnostics['ok']:
            text += '\nSome tools are missing or incompatible. Run jarvis doctor to see the exact checks.'
        if sys.platform == 'darwin':
            text += '\nmacOS support is experimental.'
        _emit(arguments, result, text)
        return 0
    if command == 'projects':
        projects = service.projects()
        _emit(arguments, {'projects': projects}, '\n\n'.join(_project_text(p) for p in projects) or 'No projects connected. Run jarvis setup in a Git project.')
        return 0
    if command in {'plan', 'ask'}:
        project = service.resolve_project(arguments.repo)
        plan = service.prepare(project['id'], arguments.goal, mode=arguments.mode)
        if command == 'ask':
            return _execute(arguments, store, service, plan)
        _emit(arguments, service.summary(plan), _plan_text(plan) + f"\nExecute: jarvis execute {plan['id']} --apply")
        return 0
    if command in {'plan-show', 'execute'}:
        plan = service.plan(arguments.plan_id)
        if command == 'execute':
            return _execute(arguments, store, service, plan)
        _emit(arguments, service.summary(plan), _plan_text(plan))
        return 0
    if command == 'apply':
        value = service.apply(arguments.run_id)
        _emit(arguments, value, f"Result {value['status']}: {value['head']}")
        return 0
    if command == 'watch':
        run_id = arguments.run_id
        if run_id is None:
            recent = store.list_runs()
            if not recent:
                _emit(arguments, {'runs': []}, 'No runs yet.')
                return 0
            run_id = recent[0]['id']
        while True:
            value = store.status(run_id, max_bytes=1_048_576)
            _emit(arguments, value, _status_text(value))
            if arguments.once or value['status'] not in {'queued', 'running'}:
                return 0
            time.sleep(1)
    if command == 'dashboard':
        from .dashboard import serve_dashboard
        serve_dashboard(store, port=arguments.port, open_browser=not arguments.no_open)
        return 0
    if command == 'benchmark':
        from .benchmark import compare_runs
        result = compare_runs(store, arguments.baseline_run_id, arguments.jarvis_run_id)
        _emit(arguments, result)
        return 0
    if command == 'benchmark-prepare':
        from .benchmark import prepare_comparison
        result = prepare_comparison(store, arguments.plan_id)
        _emit(arguments, result, f"Prepared; no models started.\nReference: jarvis run {result['baseline_run_id']}\n"
              f"Jarvis: jarvis run {result['jarvis_run_id']}\nCompare: jarvis benchmark {result['baseline_run_id']} {result['jarvis_run_id']}")
        return 0
    raise ValidationError('Unknown product command')
