"""Durable lifecycle guards and non-destructive schema rejection."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
import threading

from test_storage import StorageCase, workflow
from jarvis_orchestrator.storage import StatusTooLarge, Store


class StorageAuditTests(StorageCase):
    def test_live_attempt_receipt_cannot_be_prepared_or_release_capacity(self):
        run_id, owner = self.register()
        attempt = self.claimed(run_id, owner)
        self.store.process_started(run_id, owner, 12345, 'recorded-worker', attempt['id'])
        with self.assertRaisesRegex(RuntimeError, 'process receipt'):
            self.store.prepare_result(attempt['id'], owner, 'done')
        with self.assertRaisesRegex(RuntimeError, 'process receipt'):
            self.store.finish_attempt(attempt['id'], owner, False, 'failure')
        self.assertEqual(self.store.attempts(run_id)[0]['status'], 'running')
        self.assertEqual(self.store.attempts(run_id)[0]['pid'], 12345)
        self.store.process_finished(run_id, owner, attempt['id'])
        self.store.prepare_result(attempt['id'], owner, 'verified')
        self.store.process_started(run_id, owner, 12346, 'recorded-recovery-check', attempt['id'])
        with self.assertRaisesRegex(RuntimeError, 'process receipt'):
            self.store.finish_attempt(attempt['id'], owner, True)
        self.store.process_finished(run_id, owner, attempt['id'])
        self.store.finish_attempt(attempt['id'], owner, True)
        self.assertEqual(self.store.attempts(run_id)[0]['status'], 'completed')

    def test_new_process_cannot_overwrite_an_uncleared_receipt(self):
        for worker in (False, True):
            with self.subTest(worker=worker):
                run_id, owner = self.register()
                attempt_id = self.claimed(run_id, owner)['id'] if worker else None
                self.store.process_started(run_id, owner, 12345, 'original', attempt_id)
                with self.assertRaisesRegex(RuntimeError, 'process receipt'):
                    self.store.process_started(run_id, owner, 12346, 'replacement', attempt_id)
                record = self.store.attempts(run_id)[0] if worker else self.store.get_run(run_id)
                self.assertEqual(record['pid' if worker else 'process_pid'], 12345)

    def test_pre_dispatch_reservation_release_is_fenced_by_durable_execution_evidence(self):
        run_id, owner = self.register(workflow())
        attempt = self.claimed(run_id, owner)
        self.store.release_unstarted_reservation(attempt['id'], owner)
        self.store.release_unstarted_reservation(attempt['id'], owner)
        self.assertEqual(self.store.status(run_id)['usage']['accounted_tokens'], 0)
        self.assertEqual(self.store.status(run_id)['usage']['reserved_tokens'], 0)
        self.store.finish_attempt(attempt['id'], owner, False, 'local setup failed')

        for evidence in ('dispatch', 'process', 'usage'):
            with self.subTest(evidence=evidence):
                run_id, owner = self.register()
                attempt = self.claimed(run_id, owner)
                if evidence == 'dispatch':
                    self.store.event(run_id, 'worker.started', attempt_id=attempt['id'])
                elif evidence == 'process':
                    self.store.process_started(run_id, owner, 12345, 'child', attempt['id'])
                    self.store.process_finished(run_id, owner, attempt['id'])
                else:
                    self.store.record_usage(attempt['id'], owner, 'turn', 0)
                with self.assertRaisesRegex(RuntimeError, 'already.*started|execution evidence'):
                    self.store.release_unstarted_reservation(attempt['id'], owner)
                self.assertEqual(self.store.attempts(run_id)[0]['usage_settled'], 0)

    def test_unknown_schema_is_rejected_before_journal_or_schema_changes(self):
        state_dir = self.root / 'future-state'
        state_dir.mkdir()
        path = state_dir / 'state.sqlite3'
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            db.execute("INSERT INTO settings VALUES ('schema_version','99')")
            db.execute('CREATE TABLE future_private_data (value TEXT)')
            db.execute("INSERT INTO future_private_data VALUES ('preserve me')")
        before = path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, 'Unsupported state schema version: 99'):
            Store(state_dir)
        self.assertEqual(path.read_bytes(), before)
        with closing(sqlite3.connect(path)) as db, db:
            self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0], 'delete')
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual(tables, {'settings', 'future_private_data'})

    def test_concurrent_first_initialization_exposes_only_a_complete_schema(self):
        state_dir = self.root / 'concurrent-state'
        barrier = threading.Barrier(6)

        def initialize(_):
            barrier.wait(timeout=5)
            store = Store(state_dir)
            with store.transaction() as db:
                version = db.execute("SELECT value FROM settings WHERE key='schema_version'").fetchone()[0]
                count = db.execute('SELECT COUNT(*) FROM runs').fetchone()[0]
            return version, count

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(initialize, range(6)))
        self.assertEqual(results, [('1', 0)] * 6)

    def test_unrelated_sqlite_is_not_modified_or_relabelled_as_jarvis_state(self):
        state_dir = self.root / 'unrelated-state'
        state_dir.mkdir()
        path = state_dir / 'state.sqlite3'
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE unrelated_data (value TEXT)')
            db.execute("INSERT INTO unrelated_data VALUES ('preserve me')")
        before = path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, 'missing settings'):
            Store(state_dir)
        self.assertEqual(path.read_bytes(), before)

    def test_bounded_status_matches_full_status_and_compact_cancel_is_durable(self):
        run_id, owner = self.register()
        self.claimed(run_id, owner)
        self.assertEqual(self.store.status(run_id, max_bytes=1_048_576), self.store.status(run_id))
        with self.assertRaises(StatusTooLarge):
            self.store.status(run_id, max_bytes=16)
        cancelled = self.store.request_cancel(run_id, summary=True)
        self.assertEqual(cancelled, {'id': run_id, 'status': 'running', 'cancel_requested': True})
        self.assertTrue(Store(self.state_dir).status(run_id)['cancel_requested'])
