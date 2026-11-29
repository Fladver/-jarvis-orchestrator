"""Transactional run/task ownership and conservative usage accounting.

All scheduling decisions live in SQLite, not in a process-local task map.
The run file lock controls a coordinator lifetime; owner tokens fence writes
from an old coordinator after recovery. Worktrees and evidence are never purged.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid


class LockedRun(RuntimeError):
    """Another coordinator currently owns this run."""


class LeaseLost(RuntimeError):
    """The caller no longer owns the durable execution."""


class StatusTooLarge(RuntimeError):
    """A bounded reader must use the CLI for the complete run history."""


class RunStopped(RuntimeError):
    """A durable cancellation/deadline/budget prevents accepting this run."""
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


class Store:
    def __init__(self, state_dir, global_workers=None):
        if global_workers is not None and (type(global_workers) is not int or not 1 <= global_workers <= 32):
            raise ValueError("global_workers must be an integer between 1 and 32")
        self.state_dir = Path(state_dir).expanduser().resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db_path = self.state_dir / "state.sqlite3"
        with closing(self._connect()) as db:
            db.execute('BEGIN IMMEDIATE')
            # Inspect an existing version before any persistent PRAGMA or DDL.
            # An older binary must not mutate a database from a newer release.
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables and 'settings' not in tables:
                raise RuntimeError('Unsupported state schema version: missing settings table')
            if 'settings' in tables:
                existing = db.execute("SELECT value FROM settings WHERE key='schema_version'").fetchone()
                if existing is None or existing[0] != '1':
                    raise RuntimeError(f"Unsupported state schema version: {existing[0] if existing else 'missing'}")
            schema = """
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS runs (
                  id TEXT PRIMARY KEY, name TEXT NOT NULL, repository TEXT NOT NULL,
                  definition TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
                  created REAL NOT NULL, started REAL, deadline REAL,
                  owner TEXT, owner_pid INTEGER, owner_start TEXT, heartbeat REAL,
                  cancel_requested INTEGER NOT NULL DEFAULT 0,
                  attempt_count INTEGER NOT NULL DEFAULT 0,
                  used_tokens INTEGER NOT NULL DEFAULT 0,
                  estimated_tokens INTEGER NOT NULL DEFAULT 0,
                  reserved_tokens INTEGER NOT NULL DEFAULT 0,
                  integration TEXT, final_head TEXT, error TEXT, finished REAL,
                  process_pid INTEGER, process_start TEXT);
                CREATE TABLE IF NOT EXISTS tasks (
                  run_id TEXT NOT NULL REFERENCES runs(id), id TEXT NOT NULL,
                  definition TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                  attempt_count INTEGER NOT NULL DEFAULT 0, output TEXT,
                  commit_sha TEXT, workspace TEXT, error TEXT,
                  PRIMARY KEY(run_id,id));
                CREATE TABLE IF NOT EXISTS attempts (
                  id TEXT PRIMARY KEY, run_id TEXT NOT NULL, task_id TEXT NOT NULL,
                  ordinal INTEGER NOT NULL, owner TEXT NOT NULL, status TEXT NOT NULL,
                  reservation INTEGER NOT NULL DEFAULT 0,
                  usage_tokens INTEGER NOT NULL DEFAULT 0,
                  usage_seen INTEGER NOT NULL DEFAULT 0,
                  estimated_tokens INTEGER NOT NULL DEFAULT 0,
                  usage_settled INTEGER NOT NULL DEFAULT 0,
                  workspace TEXT, base_sha TEXT, commit_sha TEXT, patch TEXT,
                  pid INTEGER, process_start TEXT, output TEXT,
                  error TEXT, created REAL NOT NULL, finished REAL,
                  FOREIGN KEY(run_id,task_id) REFERENCES tasks(run_id,id));
                CREATE TABLE IF NOT EXISTS events (
                  sequence INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL REFERENCES runs(id),
                  task_id TEXT, attempt_id TEXT, kind TEXT NOT NULL, payload TEXT NOT NULL,
                  created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS usage_events (
                  attempt_id TEXT NOT NULL REFERENCES attempts(id), event_key TEXT NOT NULL,
                  tokens INTEGER NOT NULL, PRIMARY KEY(attempt_id,event_key));
                CREATE TABLE IF NOT EXISTS checks (
                  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL REFERENCES runs(id),
                  attempt_id TEXT, scope TEXT NOT NULL, head TEXT NOT NULL,
                  command TEXT NOT NULL, result TEXT NOT NULL, created REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS attempts_active ON attempts(status,run_id);
                CREATE INDEX IF NOT EXISTS events_run ON events(run_id,sequence);
                CREATE TABLE IF NOT EXISTS product_projects (
                  id TEXT PRIMARY KEY, profile TEXT NOT NULL, digest TEXT NOT NULL,
                  created REAL NOT NULL, updated REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS product_plans (
                  id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES product_projects(id),
                  payload TEXT NOT NULL, digest TEXT NOT NULL, created REAL NOT NULL,
                  run_id TEXT UNIQUE REFERENCES runs(id));
            """
            # Keep first-time initialization atomic across competing clients.
            # executescript() would implicitly commit this version-check lock.
            for statement in schema.split(';'):
                if statement.strip():
                    db.execute(statement)
            db.execute("INSERT OR IGNORE INTO settings VALUES ('schema_version','1')")
            version = db.execute("SELECT value FROM settings WHERE key='schema_version'").fetchone()[0]
            if version != "1":
                raise RuntimeError(f"Unsupported state schema version: {version}")
            db.execute("INSERT OR IGNORE INTO settings VALUES ('global_workers',?)", (str(global_workers or 2),))
            db.execute('COMMIT')
            db.execute("PRAGMA journal_mode=WAL")
        if global_workers is not None:
            with self.transaction() as db:
                active = db.execute("SELECT COUNT(*) FROM attempts WHERE status IN ('running','prepared')").fetchone()[0]
                if active > global_workers:
                    raise ValueError("Cannot lower global workers below currently active attempts")
                db.execute("UPDATE settings SET value=? WHERE key='global_workers'", (str(global_workers),))

    def _connect(self):
        db = sqlite3.connect(self.db_path, timeout=20, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=20000")
        return db

    @contextmanager
    def transaction(self):
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    @staticmethod
    def validate_run_id(run_id):
        if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id):
            raise ValueError("Invalid run ID")
        return run_id

    def run_dir(self, run_id):
        return self.state_dir / "runs" / self.validate_run_id(run_id)

    @contextmanager
    def run_lock(self, run_id):
        from .locks import FileLock
        directory = self.run_dir(run_id)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = FileLock(directory / "coordinator.lock")
        try:
            try:
                lock.acquire()
            except BlockingIOError as error:
                raise LockedRun(f"Run {run_id} already has a live coordinator") from error
            yield
        finally:
            lock.release()

    def _event(self, db, run_id, kind, payload=None, task_id=None, attempt_id=None):
        db.execute("INSERT INTO events(run_id,task_id,attempt_id,kind,payload,created) VALUES (?,?,?,?,?,?)",
                   (run_id, task_id, attempt_id, kind, _json(payload or {}), time.time()))

    def event(self, run_id, kind, payload=None, task_id=None, attempt_id=None):
        with self.transaction() as db:
            self._event(db, run_id, kind, payload, task_id, attempt_id)

    @staticmethod
    def _owned(db, run_id, owner):
        row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown run: {run_id}")
        if row["owner"] != owner or row["status"] != "running":
            raise LeaseLost("Coordinator ownership changed; stale update refused")
        return row

    @classmethod
    def _attempt_owned(cls, db, attempt_id, owner):
        attempt = db.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone()
        if attempt is None:
            raise KeyError(attempt_id)
        cls._owned(db, attempt["run_id"], owner)
        if attempt["owner"] != owner or attempt["status"] not in ("running", "prepared"):
            raise LeaseLost("Attempt ownership changed; stale update refused")
        return attempt

    def create(self, definition, repository):
        run_id = uuid.uuid4().hex
        with self.transaction() as db:
            self._create_in_transaction(db, run_id, definition, repository)
        self.run_dir(run_id).mkdir(parents=True, exist_ok=True, mode=0o700)
        return run_id

    def _create_in_transaction(self, db, run_id, definition, repository):
        """Share one transaction with a product plan's idempotency receipt."""
        self.validate_run_id(run_id)
        db.execute("INSERT INTO runs(id,name,repository,definition,created) VALUES (?,?,?,?,?)",
                   (run_id, definition["name"], _json(repository), _json(definition), time.time()))
        for task in definition["tasks"]:
            db.execute("INSERT INTO tasks(run_id,id,definition) VALUES (?,?,?)", (run_id, task["id"], _json(task)))
        self._event(db, run_id, "run.registered", {"base_sha": repository["head"]})

    def get_run(self, run_id):
        self.validate_run_id(run_id)
        db = self._connect()
        try:
            row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        finally:
            db.close()
        if row is None:
            raise KeyError(f"Unknown run: {run_id}")
        result = dict(row)
        for key in ("repository", "definition", "integration"):
            if result[key] is not None:
                result[key] = json.loads(result[key])
        return result

    def tasks(self, run_id):
        db = self._connect()
        try:
            rows = db.execute("SELECT * FROM tasks WHERE run_id=? ORDER BY rowid", (run_id,)).fetchall()
            return [dict(row, definition=json.loads(row["definition"])) for row in rows]
        finally:
            db.close()

    def attempts(self, run_id, active_only=False, include_paused=False):
        db = self._connect()
        try:
            sql = "SELECT * FROM attempts WHERE run_id=?"
            if active_only:
                sql += (" AND status IN ('running','prepared','prepared_paused')" if include_paused
                        else " AND status IN ('running','prepared')")
            return [dict(row) for row in db.execute(sql + " ORDER BY created,id", (run_id,))]
        finally:
            db.close()

    def list_runs(self):
        db = self._connect()
        try:
            return [dict(row) for row in db.execute("SELECT id,name,status,created,finished,attempt_count,used_tokens,estimated_tokens,error FROM runs ORDER BY created DESC LIMIT 200")]
        finally:
            db.close()

    def status(self, run_id, *, max_bytes=None):
        """Read one consistent snapshot, optionally bounding history loading.

        The bound covers stored values before JSON transport encoding. The
        transport must additionally enforce its exact encoded frame limit.
        """
        self.validate_run_id(run_id)
        if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 1):
            raise ValueError('max_bytes must be a positive integer or None')
        db = self._connect()
        consumed = 0

        def take(row):
            nonlocal consumed
            if max_bytes is not None:
                for value in row:
                    # Count without first duplicating a huge string in UTF-8.
                    size = len(value) if isinstance(value, str) else 16
                    consumed += size
                    if consumed > max_bytes:
                        raise StatusTooLarge('Run history exceeds the response budget; use the CLI status command for full details')
                    if isinstance(value, str):
                        consumed += len(value.encode('utf-8')) - size
                        if consumed > max_bytes:
                            raise StatusTooLarge('Run history exceeds the response budget; use the CLI status command for full details')
            return dict(row)

        try:
            db.execute('BEGIN')
            # Workflow prompts and task definitions are not part of status.
            # Avoid loading them just to discard them from the public result.
            row = db.execute("SELECT id,name,status,repository,integration,final_head,created,started,deadline,finished,cancel_requested,attempt_count,used_tokens,estimated_tokens,reserved_tokens,error FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(f'Unknown run: {run_id}')
            run = take(row)
            run['repository'] = json.loads(run['repository'])
            if run['integration'] is not None:
                run['integration'] = json.loads(run['integration'])
            tasks = [take(row) for row in db.execute("SELECT run_id,id,status,attempt_count,output,commit_sha,workspace,error FROM tasks WHERE run_id=? ORDER BY rowid", (run_id,))]
            attempts = [take(row) for row in db.execute("SELECT * FROM attempts WHERE run_id=? ORDER BY created,id", (run_id,))]
            checks = []
            for row in db.execute("SELECT * FROM checks WHERE run_id=? ORDER BY id", (run_id,)):
                check = take(row)
                check['command'] = json.loads(check['command'])
                check['result'] = json.loads(check['result'])
                checks.append(check)
            events = []
            for row in db.execute("SELECT * FROM events WHERE run_id=? ORDER BY sequence DESC LIMIT 30", (run_id,)):
                event = take(row)
                event['payload'] = json.loads(event['payload'])
                events.append(event)
            events.reverse()
        finally:
            db.close()
        return {
            "id": run["id"], "name": run["name"], "status": run["status"],
            "repository": run["repository"]["root"], "base_sha": run["repository"]["head"],
            "integration": run["integration"], "final_head": run["final_head"],
            "created": run["created"], "started": run["started"], "deadline": run["deadline"],
            "finished": run["finished"], "cancel_requested": bool(run["cancel_requested"]),
            "attempt_count": run["attempt_count"],
            "usage": {"observed_tokens": run["used_tokens"], "estimated_unreported_tokens": run["estimated_tokens"],
                      "reserved_tokens": run["reserved_tokens"],
                      "accounted_tokens": run["used_tokens"] + run["estimated_tokens"]},
            "error": run["error"], "tasks": tasks,
            "attempts": attempts, "checks": checks, "recent_events": events,
            "artifacts": str(self.run_dir(run_id)),
        }

    def acquire_owner(self, run_id, owner, pid, start_token, resume_cancelled=False):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(run_id)
            if row["status"] == "accepted":
                return False
            definition = json.loads(row["definition"])
            now = time.time()
            started = row["started"] or now
            deadline = row["deadline"] or started + definition["limits"]["run_timeout_seconds"]
            cancelled = 0 if resume_cancelled and row['status'] == 'cancelled' else row['cancel_requested']
            db.execute("UPDATE runs SET status='running',owner=?,owner_pid=?,owner_start=?,heartbeat=?,started=?,deadline=?,cancel_requested=?,error=NULL,finished=NULL WHERE id=?",
                       (owner,pid,start_token,now,started,deadline,cancelled,run_id))
            self._event(db,run_id,"coordinator.acquired",{"owner":owner,"pid":pid})
        return True

    def heartbeat(self, run_id, owner):
        with self.transaction() as db:
            self._owned(db, run_id, owner)
            db.execute("UPDATE runs SET heartbeat=? WHERE id=?", (time.time(),run_id))

    def set_integration(self, run_id, owner, integration):
        with self.transaction() as db:
            self._owned(db, run_id, owner)
            db.execute("UPDATE runs SET integration=? WHERE id=?", (_json(integration),run_id))

    def request_cancel(self, run_id, *, summary=False):
        self.validate_run_id(run_id)
        with self.transaction() as db:
            if db.execute('SELECT 1 FROM runs WHERE id=?',(run_id,)).fetchone() is None:
                raise KeyError(f'Unknown run: {run_id}')
            db.execute("UPDATE runs SET cancel_requested=1 WHERE id=? AND status!='accepted'", (run_id,))
            self._event(db,run_id,"cancel.requested")
            result = dict(db.execute('SELECT id,status,cancel_requested FROM runs WHERE id=?',(run_id,)).fetchone())
            result['cancel_requested'] = bool(result['cancel_requested'])
        if summary:
            return result
        return self.status(run_id)

    def stop_reason(self, run_id):
        run = self.get_run(run_id)
        if run["cancel_requested"]:
            return "cancelled"
        if run["deadline"] is not None and time.time() >= run["deadline"]:
            return "deadline"
        if run["used_tokens"] + run["estimated_tokens"] > run["definition"]["limits"]["max_total_tokens"]:
            return "token_budget"
        return None

    def claim(self, run_id, task_id, owner):
        """Return (attempt, None) or (None, capacity|budget|attempts|not_ready)."""
        with self.transaction() as db:
            run = self._owned(db,run_id,owner)
            task = db.execute("SELECT * FROM tasks WHERE run_id=? AND id=?", (run_id,task_id)).fetchone()
            if task is None or task["status"] != "pending":
                return None,"not_ready"
            definition = json.loads(run["definition"])
            spec = json.loads(task["definition"])
            for dependency in spec["depends_on"]:
                dep = db.execute("SELECT status FROM tasks WHERE run_id=? AND id=?",(run_id,dependency)).fetchone()
                if dep is None or dep[0] != "completed":
                    return None,"not_ready"
            limits = definition["limits"]
            if run["attempt_count"] >= limits["max_attempts"] or task["attempt_count"] >= spec["max_attempts"]:
                return None,"attempts"
            global_limit = int(db.execute("SELECT value FROM settings WHERE key='global_workers'").fetchone()[0])
            active = db.execute("SELECT COUNT(*) FROM attempts WHERE status IN ('running','prepared')").fetchone()[0]
            own_active = db.execute("SELECT COUNT(*) FROM attempts WHERE run_id=? AND status IN ('running','prepared')",(run_id,)).fetchone()[0]
            if active >= global_limit or own_active >= limits["max_concurrency"]:
                return None,"capacity"
            reservation = limits["estimated_tokens_per_attempt"] if definition["backend"]["kind"] == "codex" else 0
            accounted = run["used_tokens"] + run["estimated_tokens"]
            if accounted + run["reserved_tokens"] + reservation > limits["max_total_tokens"] or accounted > limits["max_total_tokens"]:
                return None,"budget"
            if run["cancel_requested"] or time.time() >= run["deadline"]:
                return None,"not_ready"
            attempt_id = uuid.uuid4().hex
            ordinal = task["attempt_count"] + 1
            db.execute("INSERT INTO attempts(id,run_id,task_id,ordinal,owner,status,reservation,created) VALUES (?,?,?,?,?,'running',?,?)",
                       (attempt_id,run_id,task_id,ordinal,owner,reservation,time.time()))
            db.execute("UPDATE tasks SET status='running',attempt_count=?,error=NULL WHERE run_id=? AND id=?",(ordinal,run_id,task_id))
            db.execute("UPDATE runs SET attempt_count=attempt_count+1,reserved_tokens=reserved_tokens+? WHERE id=?",(reservation,run_id))
            self._event(db,run_id,"attempt.claimed",{"ordinal":ordinal,"reserved":reservation},task_id,attempt_id)
            return dict(db.execute("SELECT * FROM attempts WHERE id=?",(attempt_id,)).fetchone()),None

    def attach_workspace(self, attempt_id, owner, workspace, base_sha):
        with self.transaction() as db:
            a=self._attempt_owned(db,attempt_id,owner)
            db.execute("UPDATE attempts SET workspace=?,base_sha=? WHERE id=?",(str(workspace),base_sha,attempt_id))
            db.execute("UPDATE tasks SET workspace=? WHERE run_id=? AND id=?",(str(workspace),a['run_id'],a['task_id']))

    def process_started(self, run_id, owner, pid, start_token, attempt_id=None):
        with self.transaction() as db:
            run=self._owned(db,run_id,owner)
            if attempt_id:
                a=self._attempt_owned(db,attempt_id,owner)
                if a['run_id'] != run_id:raise ValueError('Attempt belongs to another run')
                if a['pid'] is not None:
                    raise RuntimeError('Cannot replace an uncleared process receipt')
                db.execute("UPDATE attempts SET pid=?,process_start=? WHERE id=?",(pid,start_token,attempt_id))
            else:
                if run['process_pid'] is not None:
                    raise RuntimeError('Cannot replace an uncleared process receipt')
                db.execute("UPDATE runs SET process_pid=?,process_start=? WHERE id=?",(pid,start_token,run_id))
            self._event(db,run_id,'process.started',{'pid':pid},attempt_id=attempt_id)

    def process_finished(self, run_id, owner, attempt_id=None):
        with self.transaction() as db:
            self._owned(db,run_id,owner)
            if attempt_id:
                a=self._attempt_owned(db,attempt_id,owner)
                if a['run_id'] != run_id:raise ValueError('Attempt belongs to another run')
                db.execute("UPDATE attempts SET pid=NULL,process_start=NULL WHERE id=?",(attempt_id,))
            else:
                db.execute("UPDATE runs SET process_pid=NULL,process_start=NULL WHERE id=?",(run_id,))

    def record_usage(self, attempt_id, owner, event_key, tokens):
        if type(tokens) is not int or not 0 <= tokens <= 10**12:
            raise ValueError("Invalid usage token count")
        with self.transaction() as db:
            a=self._attempt_owned(db,attempt_id,owner)
            if a['usage_settled']:
                raise LeaseLost("Usage arrived after attempt settlement")
            added=db.execute("INSERT OR IGNORE INTO usage_events VALUES (?,?,?)",(attempt_id,str(event_key),tokens)).rowcount
            if not added:return
            released=min(a['reservation'],tokens)
            db.execute("UPDATE attempts SET usage_tokens=usage_tokens+?,usage_seen=1,reservation=reservation-? WHERE id=?",(tokens,released,attempt_id))
            db.execute("UPDATE runs SET used_tokens=used_tokens+?,reserved_tokens=reserved_tokens-? WHERE id=?",(tokens,released,a['run_id']))
            self._event(db,a['run_id'],"usage.observed",{"tokens":tokens,"event":str(event_key)},a['task_id'],attempt_id)

    def _settle(self, db, a, reported_complete):
        if a['usage_settled']:return
        # Unknown or interrupted calls retain the remaining admission estimate.
        # This is a conservative estimate, never represented as observed billing.
        estimated = 0 if reported_complete and a['usage_seen'] else a['reservation']
        db.execute("UPDATE runs SET reserved_tokens=reserved_tokens-?,estimated_tokens=estimated_tokens+? WHERE id=?",(a['reservation'],estimated,a['run_id']))
        db.execute("UPDATE attempts SET reservation=0,estimated_tokens=estimated_tokens+?,usage_settled=1 WHERE id=?",(estimated,a['id']))
        if estimated:self._event(db,a['run_id'],"usage.estimated",{"tokens":estimated,"reason":"unreported_or_interrupted"},a['task_id'],a['id'])

    def settle_usage(self, attempt_id, owner, reported_complete):
        with self.transaction() as db:
            a=self._attempt_owned(db,attempt_id,owner)
            self._settle(db,a,reported_complete)

    def release_unstarted_reservation(self, attempt_id, owner):
        """Release an estimate only when dispatch provably never began.

        A persisted dispatch intent, any process receipt (including historical
        ones), or even an observed zero forbids treating execution as unstarted.
        Crashes after intent remain conservatively charged as unknown usage.
        """
        with self.transaction() as db:
            a=self._attempt_owned(db,attempt_id,owner)
            evidence=db.execute("SELECT 1 FROM events WHERE run_id=? AND attempt_id=? AND kind IN ('worker.started','process.started') LIMIT 1",
                                (a['run_id'],attempt_id)).fetchone()
            if a['status'] != 'running' or a['pid'] is not None or a['usage_seen'] or evidence:
                raise RuntimeError('Cannot release an unstarted reservation with execution evidence')
            if a['usage_settled']:
                return
            db.execute("UPDATE runs SET reserved_tokens=reserved_tokens-? WHERE id=?",(a['reservation'],a['run_id']))
            db.execute("UPDATE attempts SET reservation=0,usage_settled=1 WHERE id=?",(attempt_id,))
            self._event(db,a['run_id'],'usage.not_started',{'released_tokens':a['reservation']},a['task_id'],attempt_id)

    def prepare_result(self, attempt_id, owner, output, commit_sha=None, patch=None):
        with self.transaction() as db:
            a=self._attempt_owned(db,attempt_id,owner)
            if a['pid'] is not None:
                raise RuntimeError('Cannot prepare a result with an uncleared process receipt')
            db.execute("UPDATE attempts SET status='prepared',output=?,commit_sha=?,patch=? WHERE id=?",(output,commit_sha,patch,attempt_id))
            self._event(db,a['run_id'],"attempt.prepared",{"commit":commit_sha,"patch":patch},a['task_id'],attempt_id)

    def finish_attempt(self, attempt_id, owner, success, error=None, blocked=False):
        with self.transaction() as db:
            a=self._attempt_owned(db,attempt_id,owner)
            if a['pid'] is not None:
                raise RuntimeError('Cannot finish an attempt with an uncleared process receipt')
            if success and a['status'] != 'prepared':
                raise RuntimeError('Cannot complete an attempt before its verified result is prepared')
            self._settle(db,a,False)
            spec=json.loads(db.execute("SELECT definition FROM tasks WHERE run_id=? AND id=?",(a['run_id'],a['task_id'])).fetchone()[0])
            status='completed' if success else ('blocked' if blocked else ('pending' if a['ordinal'] < spec['max_attempts'] else 'failed'))
            db.execute("UPDATE attempts SET status=?,error=?,finished=? WHERE id=?",('completed' if success else ('blocked' if blocked else 'failed'),error,time.time(),attempt_id))
            db.execute("UPDATE tasks SET status=?,output=?,commit_sha=?,error=? WHERE run_id=? AND id=?",(status,a['output'],a['commit_sha'] if success else None,error,a['run_id'],a['task_id']))
            self._event(db,a['run_id'],"attempt.completed" if success else "attempt.failed",{"error":error,"next_status":status},a['task_id'],attempt_id)

    def adopt_attempt(self, attempt_id, owner):
        with self.transaction() as db:
            a=db.execute("SELECT * FROM attempts WHERE id=?",(attempt_id,)).fetchone()
            if a is None:raise KeyError(attempt_id)
            self._owned(db,a['run_id'],owner)
            if a['status'] not in ('running','prepared','prepared_paused'):raise LeaseLost("Attempt no longer recoverable")
            db.execute("UPDATE attempts SET owner=? WHERE id=?",(owner,attempt_id))

    def pause_prepared(self, attempt_id, owner, error=None):
        """Retain a verified snapshot while releasing its execution capacity."""
        with self.transaction() as db:
            a=self._attempt_owned(db,attempt_id,owner)
            if a['status'] != 'prepared' or a['pid'] is not None:
                raise RuntimeError('Only a prepared attempt without a live process receipt can be paused')
            self._settle(db,a,False)
            db.execute("UPDATE attempts SET status='prepared_paused',error=? WHERE id=?",(error,attempt_id))
            db.execute("UPDATE tasks SET status='paused',error=? WHERE run_id=? AND id=?",(error,a['run_id'],a['task_id']))
            self._event(db,a['run_id'],'attempt.paused',{'error':error},a['task_id'],attempt_id)

    def activate_prepared(self, attempt_id, owner):
        """Reacquire capacity for a paused receipt without buying a new attempt."""
        with self.transaction() as db:
            a=db.execute("SELECT * FROM attempts WHERE id=?",(attempt_id,)).fetchone()
            if a is None:raise KeyError(attempt_id)
            run=self._owned(db,a['run_id'],owner)
            if a['owner'] != owner or a['status'] != 'prepared_paused':
                raise LeaseLost('Paused attempt ownership changed')
            definition=json.loads(run['definition'])
            limits=definition['limits']
            if (run['cancel_requested'] or time.time() >= run['deadline']
                or run['used_tokens'] + run['estimated_tokens'] > limits['max_total_tokens']):
                return False
            global_limit=int(db.execute("SELECT value FROM settings WHERE key='global_workers'").fetchone()[0])
            active=db.execute("SELECT COUNT(*) FROM attempts WHERE status IN ('running','prepared')").fetchone()[0]
            own_active=db.execute("SELECT COUNT(*) FROM attempts WHERE run_id=? AND status IN ('running','prepared')",(a['run_id'],)).fetchone()[0]
            if active >= global_limit or own_active >= limits['max_concurrency']:
                return False
            db.execute("UPDATE attempts SET status='prepared',error=NULL WHERE id=?",(attempt_id,))
            db.execute("UPDATE tasks SET status='running',error=NULL WHERE run_id=? AND id=?",(a['run_id'],a['task_id']))
            self._event(db,a['run_id'],'attempt.resumed',{},a['task_id'],attempt_id)
            return True

    def recover_interrupted(self, attempt_id, owner):
        with self.transaction() as db:
            a=self._attempt_owned(db,attempt_id,owner)
            self._settle(db,a,False)
            spec=json.loads(db.execute("SELECT definition FROM tasks WHERE run_id=? AND id=?",(a['run_id'],a['task_id'])).fetchone()[0])
            status='pending' if a['ordinal'] < spec['max_attempts'] else 'failed'
            message='Coordinator interrupted; artifacts retained; previous process confirmed stopped'
            db.execute("UPDATE attempts SET status='interrupted',error=?,finished=?,pid=NULL,process_start=NULL WHERE id=?",(message,time.time(),attempt_id))
            db.execute("UPDATE tasks SET status=?,error=? WHERE run_id=? AND id=?",(status,message,a['run_id'],a['task_id']))
            self._event(db,a['run_id'],"attempt.recovered",{"next_status":status,"workspace":a['workspace']},a['task_id'],attempt_id)

    def record_check(self, run_id, owner, scope, head, command, result, attempt_id=None):
        with self.transaction() as db:
            self._owned(db,run_id,owner)
            if attempt_id:
                a=self._attempt_owned(db,attempt_id,owner)
                if a['run_id'] != run_id:raise ValueError('Attempt belongs to another run')
            db.execute("INSERT INTO checks(run_id,attempt_id,scope,head,command,result,created) VALUES (?,?,?,?,?,?,?)",(run_id,attempt_id,scope,head,_json(command),_json(result),time.time()))
            self._event(db,run_id,"check.finished",{"scope":scope,"head":head,"returncode":result['returncode'],"passed":result.get('passed',False)},attempt_id=attempt_id)

    def add_repair(self, run_id, owner, spec):
        with self.transaction() as db:
            self._owned(db,run_id,owner)
            added=db.execute("INSERT OR IGNORE INTO tasks(run_id,id,definition) VALUES (?,?,?)",(run_id,spec['id'],_json(spec))).rowcount
            if added:self._event(db,run_id,"repair.scheduled",{"id":spec['id'],"max_attempts":spec['max_attempts']})
            return bool(added)

    def finish_run(self, run_id, owner, status, error=None, final_head=None):
        if status not in ('accepted','failed','blocked','cancelled','exhausted'):
            raise ValueError('Invalid terminal run status')
        with self.transaction() as db:
            run = self._owned(db,run_id,owner)
            if status == 'accepted':
                if run['process_pid'] is not None:
                    raise RuntimeError('Cannot accept with an uncleared verification process receipt')
                if run['cancel_requested']:
                    raise RunStopped('cancelled')
                if time.time() >= run['deadline']:
                    raise RunStopped('deadline')
                definition=json.loads(run['definition'])
                if run['used_tokens'] + run['estimated_tokens'] > definition['limits']['max_total_tokens']:
                    raise RunStopped('token_budget')
                active=db.execute("SELECT COUNT(*) FROM attempts WHERE run_id=? AND status IN ('running','prepared')",(run_id,)).fetchone()[0]
                if active:raise RuntimeError('Cannot accept with active attempts')
                incomplete=db.execute("SELECT COUNT(*) FROM tasks WHERE run_id=? AND status!='completed'",(run_id,)).fetchone()[0]
                if incomplete:raise RuntimeError('Cannot accept with unfinished tasks')
                rows=db.execute("SELECT result,head,command FROM checks WHERE run_id=? AND scope='final' ORDER BY id",(run_id,)).fetchall()
                count=len(definition['checks'])
                if len(rows)<count:
                    raise RuntimeError('Cannot accept without passing final receipts for this HEAD')
                for receipt,expected in zip(rows[-count:],definition['checks']):
                    result=json.loads(receipt['result'])
                    if (receipt['head']!=final_head or json.loads(receipt['command'])!=expected['argv']
                        or result.get('passed') is not True or result.get('returncode')!=0
                        or any(result.get(k,False) for k in ('timed_out','cancelled','output_limit'))
                        or result.get('source_unchanged') is not True):
                        raise RuntimeError('Cannot accept without passing configured checks on an unchanged HEAD')
            db.execute("UPDATE runs SET status=?,error=?,final_head=?,finished=?,owner=NULL,heartbeat=? WHERE id=?",(status,error,final_head,time.time(),time.time(),run_id))
            self._event(db,run_id,'run.'+status,{'error':error,'head':final_head})
