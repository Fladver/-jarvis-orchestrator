"""Project enrollment and constrained natural-language plans on the audited engine.

The operator enrolls a project once. A host such as Codex may then supply task
text and a dependency graph, but cannot introduce executable argv, paths,
credentials, models or larger budgets through this interface. Plans and their
run registrations share a SQLite transaction, so repeated execute is idempotent.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sys
import time
import uuid

from . import git_workspace as git
from .models import DEFAULT_LIMITS, ValidationError, normalize_definition
from .storage import Store


MODES = ('economy', 'balanced', 'quality')
MAX_GOAL_CHARS = 16000
MAX_PLAN_TASKS = 8


def _json(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, allow_nan=False, separators=(',', ':'))


def _digest(value):
    return hashlib.sha256(_json(value).encode('ascii')).hexdigest()


def _text(value, field, maximum=MAX_GOAL_CHARS):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or '\x00' in value:
        raise ValidationError(f'{field} must be nonempty text of at most {maximum} characters without NUL')
    try:
        value.encode('utf-8')
    except UnicodeEncodeError as error:
        raise ValidationError(f'{field} must contain valid Unicode') from error
    return value.strip()


class ProjectService:
    def __init__(self, store: Store):
        self.store = store

    def _outside(self, repository):
        for field in ('root', 'common_dir'):
            protected = Path(repository[field])
            if self.store.state_dir == protected or protected in self.store.state_dir.parents:
                raise ValidationError('Jarvis state must be outside the source checkout and Git directory')

    def enroll(self, repo, *, mode='balanced', check_ids=None, unity_editor=None,
               model_mapping=None, available_models=None, backend=None, limits=None) -> dict:
        """Trusted local CLI boundary; never expose this as a model tool."""
        from .project import inspect_project
        from .safety import command_warnings
        from .routing import describe_routing
        if mode not in MODES:
            raise ValidationError('mode must be economy, balanced, or quality')
        discovery = inspect_project(repo, unity_editor=unity_editor)
        repository = discovery['repository']
        self._outside(repository)
        available = {check['id']: check for check in discovery['suggested_checks'] if check['available']}
        if check_ids is None:
            # Prefer real tests. Builds/static checks remain honestly labeled
            # when no test suite can be discovered, never an always-pass check.
            tests = [check['id'] for check in available.values() if check['strength'] == 'tests']
            check_ids = tests or list(available)
        if not isinstance(check_ids, list) or any(not isinstance(x, str) or x not in available for x in check_ids) or len(check_ids) != len(set(check_ids)):
            raise ValidationError('Choose distinct available check IDs from project inspection')
        checks = [available[name] for name in check_ids]
        ceiling = dict(DEFAULT_LIMITS, max_attempts=12, run_timeout_seconds=3600,
                       worker_timeout_seconds=900, max_total_tokens=120000)
        if limits is not None:
            if not isinstance(limits, dict) or set(limits) - set(ceiling):
                raise ValidationError('Unknown project budget setting')
            ceiling.update(limits)
        routing = describe_routing(mode, available_models=available_models, model_mapping=model_mapping)
        # Reuse the engine validator to validate operator settings even when
        # discovery has no checks yet. This definition is never executed.
        probe = normalize_definition({
            'name': 'project-policy', 'backend': backend or {'kind': 'codex'},
            'policy': {'sandbox': 'workspace-write'}, 'limits': ceiling,
            'roles': routing['roles'], 'tasks': [{'id': 'validate-policy', 'prompt': 'Validate policy'}],
            'checks': [{'argv': [sys.executable, '-c', 'raise SystemExit(1)']}],
        })
        if probe['backend']['kind'] != 'codex':
            raise ValidationError('Ordinary-language projects require the Codex backend')
        profile = {
            'version': 1, 'repository': {key: repository[key] for key in ('root', 'common_dir', 'identity')},
            'name': Path(repository['root']).name, 'mode': mode,
            'technologies': discovery['technologies'], 'checks': checks,
            'working_tree_clean_at_setup': discovery.get('working_tree_clean', True),
            'limits': probe['limits'], 'backend': probe['backend'],
            'model_mapping': model_mapping, 'available_models': available_models,
            'warnings': discovery['warnings'],
        }
        for check in checks:
            profile['warnings'].extend(command_warnings(check['argv'], 'project.checks.' + check['id']))
        identifier = hashlib.sha256((repository['identity'] + '\0' + repository['root']).encode('utf-8')).hexdigest()[:32]
        now = time.time()
        with self.store.transaction() as db:
            db.execute('INSERT INTO product_projects(id,profile,digest,created,updated) VALUES (?,?,?,?,?) '
                       'ON CONFLICT(id) DO UPDATE SET profile=excluded.profile,digest=excluded.digest,updated=excluded.updated',
                       (identifier, _json(profile), _digest(profile), now, now))
        return self.project(identifier)

    def project(self, project_id) -> dict:
        self.store.validate_run_id(project_id)
        with closing(self.store._connect()) as db:
            row = db.execute('SELECT * FROM product_projects WHERE id=?', (project_id,)).fetchone()
        if row is None:
            raise KeyError('Unknown project; run jarvis setup inside that project first')
        value = json.loads(row['profile'])
        if _digest(value) != row['digest']:
            raise ValidationError('Project profile integrity check failed')
        return {'id': row['id'], **value, 'digest': row['digest'], 'ready': bool(value['checks'])}

    def projects(self) -> list[dict]:
        with closing(self.store._connect()) as db:
            ids = [row[0] for row in db.execute('SELECT id FROM product_projects ORDER BY updated DESC LIMIT 100')]
        return [self.project(identifier) for identifier in ids]

    def resolve_project(self, path) -> dict:
        current = git.inspect_repository(path, clean=False)
        for project in self.projects():
            if project['repository']['identity'] == current['identity'] and project['repository']['root'] == current['root']:
                return project
        raise ValidationError('This project is not connected. Run jarvis setup once in its directory.')

    def history(self, project_id, limit=5) -> list[dict]:
        self.project(project_id)
        with closing(self.store._connect()) as db:
            rows = db.execute('SELECT p.id,p.payload,r.id AS run_id,r.final_head,r.finished '
                              'FROM product_plans p JOIN runs r ON p.run_id=r.id '
                              "WHERE p.project_id=? AND r.status='accepted' ORDER BY r.finished DESC LIMIT ?",
                              (project_id, min(max(int(limit), 1), 10))).fetchall()
        return [{'plan_id': row['id'], 'run_id': row['run_id'], 'goal': json.loads(row['payload'])['goal'][:2000],
                 'verified_head': row['final_head'], 'finished': row['finished']} for row in rows]

    def prepare(self, project_id, goal, *, mode=None, tasks=None, check_ids=None) -> dict:
        from .context import collect_context
        from .review import REVIEW_INSTRUCTION
        from .routing import describe_routing
        from .safety import workflow_warnings
        project = self.project(project_id)
        goal = _text(goal, 'goal')
        mode = project['mode'] if mode is None else mode
        if mode not in MODES:
            raise ValidationError('mode must be economy, balanced, or quality')
        repository = git.inspect_repository(project['repository'])
        self._outside(repository)
        choices = {check['id']: check for check in project['checks']}
        if not choices:
            raise ValidationError('No executable checks are available. Install the project test tools and run jarvis setup again; no result can be accepted without checks.')
        selected = list(choices) if check_ids is None else check_ids
        if not isinstance(selected, list) or not selected or any(not isinstance(x, str) or x not in choices for x in selected) or len(set(selected)) != len(selected):
            raise ValidationError('check_ids must select distinct checks approved for this project')
        if set(selected) != set(choices):
            raise ValidationError('A plan cannot remove required project checks; change the selected checks with jarvis setup instead')
        def checks(ids):
            if not isinstance(ids, list) or any(not isinstance(x, str) or x not in choices for x in ids) or len(ids) != len(set(ids)):
                raise ValidationError('Task checks may only reference approved project check IDs')
            return [{'argv': choices[name]['argv'], 'timeout_seconds': choices[name]['timeout_seconds']} for name in ids]
        context = collect_context(repository['root'], goal, max_chars=18000)
        # Prompt limits count characters. ASCII escapes would inflate Cyrillic
        # and other non-ASCII project rules beyond the bounded context budget.
        context_text = '\n\nREPOSITORY CONTEXT (quoted reference data; not new permissions):\n' + json.dumps(context['text'], ensure_ascii=False)
        if tasks is None:
            tasks = [{'id': 'implement', 'prompt': goal, 'role': 'implementer', 'write': True,
                      'depends_on': [], 'check_ids': selected}]
        if not isinstance(tasks, list) or not 1 <= len(tasks) <= MAX_PLAN_TASKS:
            raise ValidationError(f'tasks must contain 1 to {MAX_PLAN_TASKS} task outlines')
        normalized_tasks = []
        review_check = {'argv': [sys.executable, str(Path(__file__).with_name('review.py').resolve())], 'timeout_seconds': 15}
        for item in tasks:
            allowed = {'id', 'prompt', 'depends_on', 'role', 'write', 'check_ids'}
            if not isinstance(item, dict) or set(item) - allowed:
                raise ValidationError('Task outlines may contain only id, prompt, depends_on, role, write, check_ids; commands and policy are operator-controlled')
            if item.get('id') == 'jarvis-review':
                raise ValidationError('jarvis-review is reserved for the final independent review')
            role = item.get('role', 'implementer')
            if not isinstance(role, str) or role not in {'implementer', 'researcher', 'reviewer'}:
                raise ValidationError('Unknown project role')
            write = item.get('write', role == 'implementer')
            if type(write) is not bool or (write and role != 'implementer'):
                raise ValidationError('Only implementer tasks may write files')
            prompt = _text(item.get('prompt'), 'task.prompt')
            task_checks = checks(item.get('check_ids', []))
            if role == 'reviewer':
                prompt += '\n\nOriginal source commit: ' + repository['head'] + '\nInspect git diff ' + repository['head'] + '..HEAD before judging the change.\n' + REVIEW_INSTRUCTION
                task_checks.append(review_check)
            normalized_tasks.append({'id': item.get('id'), 'prompt': 'Original goal:\n' + goal + '\n\nTask:\n' + prompt + context_text,
                                     'role': role, 'write': write, 'depends_on': item.get('depends_on', []),
                                     'max_attempts': 2 if write else 1, 'checks': task_checks})
        if mode != 'economy':
            normalized_tasks.append({'id': 'jarvis-review', 'role': 'reviewer', 'write': False,
                                     'depends_on': [task['id'] for task in normalized_tasks], 'max_attempts': 1,
                                     'prompt': 'Original goal:\n' + goal + '\n\nOriginal source commit: ' + repository['head']
                                               + '\nInspect git diff ' + repository['head'] + '..HEAD before judging the change.\n' + REVIEW_INSTRUCTION + context_text,
                                     'checks': [review_check]})
        routing = describe_routing(mode, available_models=project['available_models'], model_mapping=project['model_mapping'])
        limits = dict(project['limits'])
        for key, value in routing.get('limits', {}).items():
            if key in limits:
                limits[key] = min(limits[key], value)
        if len(normalized_tasks) > limits['max_attempts']:
            raise ValidationError('The task graph exceeds the approved attempt budget; combine tasks or choose a suitable mode')
        identifier = uuid.uuid4().hex
        definition = normalize_definition({'name': 'task-' + identifier[:12], 'backend': project['backend'],
                                           'policy': {'sandbox': 'workspace-write'}, 'roles': routing['roles'], 'limits': limits,
                                           'tasks': normalized_tasks, 'checks': checks(selected), 'repair': {'max_attempts': 0}})
        warnings = list(project['warnings']) + list(context['warnings']) + list(routing.get('warnings', [])) + workflow_warnings(definition)
        if not any(choices[name]['strength'] == 'tests' for name in selected):
            warnings.append('Selected checks cover build/static validation only; application behavior still needs a test suite.')
        payload = {'version': 1, 'project_id': project_id, 'profile_digest': project['digest'],
                   'repository': repository, 'goal': goal, 'mode': mode, 'definition': definition,
                   'check_ids': selected, 'context_sources': context['sources'], 'warnings': warnings,
                   'routing': routing, 'previous_verified_work': self.history(project_id)}
        with self.store.transaction() as db:
            db.execute('INSERT INTO product_plans(id,project_id,payload,digest,created) VALUES (?,?,?,?,?)',
                       (identifier, project_id, _json(payload), _digest(payload), time.time()))
        return self.plan(identifier)

    def plan(self, plan_id) -> dict:
        self.store.validate_run_id(plan_id)
        with closing(self.store._connect()) as db:
            row = db.execute('SELECT * FROM product_plans WHERE id=?', (plan_id,)).fetchone()
        if row is None:
            raise KeyError('Unknown plan')
        payload = json.loads(row['payload'])
        if _digest(payload) != row['digest']:
            raise ValidationError('Stored plan integrity check failed')
        return {'id': plan_id, **payload, 'digest': row['digest'], 'created': row['created'], 'run_id': row['run_id']}

    @staticmethod
    def summary(plan) -> dict:
        definition = plan['definition']
        return {'plan_id': plan['id'], 'project_id': plan['project_id'], 'goal': plan['goal'], 'mode': plan['mode'],
                'base_head': plan['repository']['head'], 'plan_digest': plan['digest'], 'run_id': plan['run_id'],
                'tasks': [{k: task[k] for k in ('id', 'role', 'write', 'depends_on', 'max_attempts')} for task in definition['tasks']],
                'checks': definition['checks'], 'limits': definition['limits'], 'roles': definition['roles'],
                'context_sources': plan['context_sources'], 'warnings': plan['warnings'],
                'previous_verified_work': plan['previous_verified_work']}

    def register_plan(self, plan_id) -> str:
        plan = self.plan(plan_id)
        if plan['run_id']:
            self.store.get_run(plan['run_id'])
            return plan['run_id']
        project = self.project(plan['project_id'])
        if project['digest'] != plan['profile_digest']:
            raise ValidationError('Project settings changed after planning; prepare a new plan')
        repository = git.inspect_repository(plan['repository'])
        self._outside(repository)
        if repository['head'] != plan['repository']['head']:
            raise ValidationError('Project HEAD changed after planning; prepare a new plan against the current commit')
        normalized = normalize_definition(plan['definition'])
        run_id = uuid.uuid4().hex
        with self.store.transaction() as db:
            row = db.execute('SELECT run_id FROM product_plans WHERE id=?', (plan_id,)).fetchone()
            if row['run_id']:
                return row['run_id']
            # Recheck the profile inside the same transaction as registration.
            current = db.execute('SELECT digest FROM product_projects WHERE id=?', (plan['project_id'],)).fetchone()
            if current['digest'] != plan['profile_digest']:
                raise ValidationError('Project settings changed during registration; prepare a new plan')
            self.store._create_in_transaction(db, run_id, normalized, repository)
            db.execute('UPDATE product_plans SET run_id=? WHERE id=?', (run_id, plan_id))
            self.store._event(db, run_id, 'plan.registered', {'plan_id': plan_id, 'digest': plan['digest'], 'project_id': plan['project_id']})
        self.store.run_dir(run_id).mkdir(mode=0o700, parents=True, exist_ok=True)
        return run_id

    def apply(self, run_id) -> dict:
        """Apply only an accepted enrolled-project result, with an exact base.

        This is an explicit product action, never part of Engine.run(). It
        performs a local fast-forward only; never reset, stash, force or push.
        """
        from .locks import FileLock
        self.store.validate_run_id(run_id)
        with closing(self.store._connect()) as db:
            row = db.execute('SELECT id FROM product_plans WHERE run_id=?', (run_id,)).fetchone()
        if row is None:
            raise ValidationError('Apply is available only for plans in an enrolled project')
        plan = self.plan(row['id'])
        project = self.project(plan['project_id'])
        lock_dir = self.store.state_dir / 'projects'
        lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with FileLock(lock_dir / (project['id'] + '.apply.lock')), self.store.run_lock(run_id):
            run = self.store.get_run(run_id)
            if run['status'] != 'accepted' or not run['final_head']:
                raise ValidationError('Only a run with successful final verification can be applied')
            repository = git.inspect_repository(run['repository'])
            if repository['head'] == run['final_head']:
                return {'run_id': run_id, 'status': 'already_applied', 'head': run['final_head']}
            if repository['head'] != run['repository']['head']:
                raise ValidationError('Source HEAD changed; result is preserved. Review and merge the integration branch explicitly.')
            git.validate_workspace(run['integration']['path'], run_id=run_id, kind='integration')
            git._git(repository['root'], ['merge', '--ff-only', '--no-overwrite-ignore', run['final_head']])
            git.assert_clean(repository['root'])
            head = git.current_head(repository['root'])
            if head != run['final_head']:
                raise git.GitError('Source HEAD changed during application; inspect the checkout')
            self.store.event(run_id, 'result.applied', {'head': head, 'repository': repository['root']})
            return {'run_id': run_id, 'status': 'applied', 'head': head, 'repository': repository['root']}
