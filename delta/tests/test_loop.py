"""Offline invariants. Inject a deterministic transport, not a simulated proof oracle."""
import asyncio
import json
from pathlib import Path
import sqlite3
import sys
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import archive
from exact import recurrence
import runtime


class Notebook(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)

    def init(self, **overrides):
        archive.create(self.db, dict(dict(problem='test', mode='exchange', lanes=2, concurrency=1,
                                          model='test', effort='high', max_tokens=1000, timeout=20,
                                          wall_seconds=20, calls=4, lab=None), **overrides))

    async def reply(self, request):
        await asyncio.sleep(0)
        return {'text': json.dumps({'claim': 'candidate', 'kind': 'proof-candidate', 'used': [1, 9999],
                                    'query': {'op': 'recurrence', 'terms': [1,1,2,3,5,9], 'holdout': 2}}),
                'usage': {'output': 12}}

    async def test_exchange(self):
        self.init()
        self.assertEqual(await runtime.run(self.db, self.reply), '')
        items = archive.cards(self.db)
        self.assertEqual(len(items), 4)
        self.assertEqual(items[0]['used'], [])
        self.assertEqual(items[1]['used'], [1])
        self.assertEqual(items[0]['checks']['experiment']['failed_indices_zero_based'], [5])
        self.assertEqual(items[0]['kind'], 'proof-candidate')
        self.assertEqual(await runtime.run(self.db, self.reply), '')
        self.assertEqual(len(archive.cards(self.db)), 4)

    async def test_independent(self):
        self.init(mode='independent', concurrency=2)
        await runtime.run(self.db, self.reply)
        rows = self.db.execute('SELECT id,lane,shown FROM attempts').fetchall()
        self.assertEqual([r['lane'] for r in rows], [0,1,0,1])
        self.assertEqual([json.loads(r['shown']) for r in rows], [[],[],[1],[2]])

    async def test_fail_closed(self):
        self.init()
        async def unavailable(request):
            raise runtime.StopRun('usage limit')
        self.assertEqual(await runtime.run(self.db, unavailable), 'usage limit')
        self.assertEqual(self.db.execute('SELECT state FROM attempts').fetchone()[0], 'failed')
        self.assertEqual(self.db.execute('SELECT count(*) FROM attempts').fetchone()[0], 1)

    async def test_crash_reservations_count(self):
        self.init(calls=1)
        archive.reserve(self.db, 0, [])
        await runtime.run(self.db, self.reply)
        self.assertEqual([r[0] for r in self.db.execute('SELECT state FROM attempts')], ['interrupted'])

    async def test_cancel(self):
        self.init()
        started = asyncio.Event()
        async def hang(request):
            started.set()
            await asyncio.Event().wait()
        runner = asyncio.create_task(runtime.run(self.db, hang))
        await started.wait()
        runner.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await runner
        self.assertEqual(self.db.execute('SELECT state FROM attempts').fetchone()[0], 'interrupted')

    def test_no_proof_promotion(self):
        card = archive.decode('{"claim":"x","kind":"theorem","verified":true}', [])
        self.assertNotIn('verified', card)
        self.assertEqual(card['kind'], 'observation')
        self.assertEqual(archive.decode('a free-form proof', [])['kind'], 'unstructured')

    def test_exact(self):
        def fit(terms, h):
            return recurrence(dict(op='recurrence', terms=terms, holdout=h))
        self.assertEqual(fit([1,1,2,3,5,8,13], 3)['coefficients_most_recent_first'], ['1','1'])
        self.assertEqual(fit([8,4,2,1], 1)['coefficients_most_recent_first'], ['1/2'])
        self.assertIn('error', fit([True,1,2,3], 1))
        self.assertIn('error', fit(list(range(100)), 1))

    def test_code_files_and_id_exclude_tests(self):
        root = Path(__file__).resolve().parents[1]
        rels = {p.relative_to(root).as_posix() for p in archive.code_files()}
        self.assertIn('archive.py', rels)
        self.assertIn('bridge/package.json', rels)
        self.assertNotIn('bridge/package-lock.json', rels)
        self.assertIn('lab/oracle.py', rels)
        self.assertNotIn('lab/test_lab.py', rels)
        self.assertFalse(any(Path(r).name.startswith('test_') for r in rels))
        self.assertRegex(archive.code_id(), r'^[0-9a-f]{64}$')

    async def test_single_attempt_timeout_or_incomplete_survives_then_resets(self):
        self.init(worker='agent', worker_steps=4, calls=4, lanes=2, attempt_timeout=30)
        outcomes = iter([
            runtime.StopRun('TIMEOUT (exit 1); see delta/bridge/README.md',
                            usage={'input': 50, 'totalTokens': 60}, code='TIMEOUT', steps=2),
            {'text': json.dumps({'claim': 'ok-1', 'argument': 'arg-1'}),
             'usage': {'input': 10, 'totalTokens': 15}, 'steps': 1, 'trace': [], 'artifacts': []},
            runtime.StopRun('INCOMPLETE (exit 1); see delta/bridge/README.md',
                            usage={'input': 20, 'totalTokens': 30}, code='INCOMPLETE', steps=3),
            {'text': json.dumps({'claim': 'ok-2', 'argument': 'arg-2'}),
             'usage': {'input': 12, 'totalTokens': 20}, 'steps': 1, 'trace': [], 'artifacts': []},
        ])

        async def flaky(request):
            item = next(outcomes)
            if isinstance(item, Exception):
                raise item
            return item

        self.assertEqual(await runtime.run(self.db, flaky), '')
        rows = list(self.db.execute('SELECT id,state,checks,usage FROM attempts ORDER BY id'))
        self.assertEqual([r['state'] for r in rows], ['failed', 'done', 'failed', 'done'])
        self.assertEqual(json.loads(rows[0]['checks'])['agent']['steps'], 2)
        self.assertEqual(json.loads(rows[0]['usage'])['totalTokens'], 60)
        self.assertEqual(json.loads(rows[2]['checks'])['agent']['steps'], 3)
        self.assertEqual(archive.session_model_calls(self.db), 7)

    async def test_two_consecutive_attempt_failures_halt_dispatch(self):
        self.init(worker='agent', worker_steps=4, calls=5, lanes=2, attempt_timeout=30)

        async def always_timeout(request):
            raise runtime.StopRun('TIMEOUT (exit 1); see delta/bridge/README.md',
                                code='TIMEOUT', steps=1)

        stop = await runtime.run(self.db, always_timeout)
        self.assertIn('2 consecutive attempt failures', stop)
        self.assertEqual(self.db.execute('SELECT count(*) FROM attempts').fetchone()[0], 2)

    async def test_single_call_timeout_reports_failure(self):
        self.init(calls=1, worker='agent', worker_steps=4, attempt_timeout=30)

        async def one_timeout(request):
            raise runtime.StopRun('TIMEOUT (exit 1); see delta/bridge/README.md', code='TIMEOUT', steps=1)

        stop = await runtime.run(self.db, one_timeout)
        self.assertEqual(stop, 'TIMEOUT (exit 1); see delta/bridge/README.md')

    async def test_systemic_failures_halt_immediately(self):
        for code in ('RATE_LIMIT', 'AUTH_FAILED', 'SANDBOX_UNAVAILABLE'):
            with self.subTest(code=code):
                db = sqlite3.connect(':memory:')
                db.row_factory = sqlite3.Row
                self.addCleanup(db.close)
                archive.create(db, dict(problem='test', mode='exchange', lanes=2, concurrency=1,
                                        model='test', effort='high', max_tokens=1000, timeout=20,
                                        wall_seconds=20, calls=4, lab=None, worker='agent',
                                        worker_steps=4, attempt_timeout=20))

                async def fail_fast(request, _code=code):
                    raise runtime.StopRun(f'{_code} (exit 1); see delta/bridge/README.md', code=_code)

                stop = await runtime.run(db, fail_fast)
                self.assertIn(code, stop)
                self.assertEqual(db.execute('SELECT count(*) FROM attempts').fetchone()[0], 1)

    async def test_retry_transient_backs_off_recovers_and_still_halts_on_auth_or_cap(self):
        self.init(worker='agent', worker_steps=4, calls=4, lanes=2, attempt_timeout=30, wall_seconds=30)
        outcomes = iter([
            runtime.StopRun('RATE_LIMIT (exit 1); see delta/bridge/README.md', code='RATE_LIMIT'),
            {'text': json.dumps({'claim': 'recovered-1', 'argument': 'arg'}),
             'usage': {'totalTokens': 20}, 'steps': 1, 'trace': [], 'artifacts': []},
            runtime.StopRun('PROVIDER_FAILED (exit 1); see delta/bridge/README.md', code='PROVIDER_FAILED'),
            {'text': json.dumps({'claim': 'recovered-2', 'argument': 'arg'}),
             'usage': {'totalTokens': 25}, 'steps': 1, 'trace': [], 'artifacts': []},
        ])
        events = []

        async def flaky(request):
            item = next(outcomes)
            if isinstance(item, Exception):
                raise item
            return item

        stop = await runtime.run(
            self.db, flaky, on_progress=events.append, retry_transient=True,
            backoff_schedule={'RATE_LIMIT': (0.01, 0.02), 'PROVIDER_FAILED': (0.01, 0.02)},
        )
        self.assertEqual(stop, '')
        backoffs = [e for e in events if e['type'] == 'backoff']
        self.assertEqual([(e['code'], e['consecutive']) for e in backoffs],
                         [('RATE_LIMIT', 1), ('PROVIDER_FAILED', 1)])

        # Repeated transient hits beyond schedule cap halt cleanly; AUTH_FAILED halts immediately.
        for code, expected_attempts in (('RATE_LIMIT', 3), ('AUTH_FAILED', 1)):
            with self.subTest(code=code):
                db = sqlite3.connect(':memory:')
                db.row_factory = sqlite3.Row
                self.addCleanup(db.close)
                archive.create(db, dict(problem='test', mode='exchange', lanes=2, concurrency=1,
                                        model='test', effort='high', max_tokens=1000, timeout=20,
                                        wall_seconds=30, calls=6, lab=None, worker='agent',
                                        worker_steps=4, attempt_timeout=20))

                async def always_fail(request, _code=code):
                    raise runtime.StopRun(f'{_code} (exit 1); see delta/bridge/README.md', code=_code)

                reason = await runtime.run(
                    db, always_fail, retry_transient=True,
                    backoff_schedule={'RATE_LIMIT': (0.01, 0.01), 'PROVIDER_FAILED': (0.01, 0.01)},
                )
                self.assertIn(code, reason)
                self.assertEqual(db.execute('SELECT count(*) FROM attempts').fetchone()[0], expected_attempts)


if __name__ == '__main__':
    unittest.main()
