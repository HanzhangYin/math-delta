"""Offline tests for read-only session ledger, session_search CLI, and runtime integration."""
from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import archive
import cli
import runtime
import session_ledger


def _cfg(mode='swarm', worker='agent', calls=6, lanes=2):
    return {
        'problem': 'Study Schubert cubature and UP deletion thresholds.',
        'mode': mode,
        'worker': worker,
        'worker_steps': 6,
        'lanes': lanes,
        'concurrency': 1,
        'calls': calls,
        'timeout': 30,
        'attempt_timeout': 120,
        'wall_seconds': 300,
        'max_tokens': 2048,
        'model': 'gpt-6.2-astra',
        'effort': 'high',
        'lab': None,
    }


def _record(db, cfg, lane, card, *, assignment=None, offered=None, preview=None,
            prompt='PROMPT_SECRET_DO_NOT_LEAK', worker_result=None):
    req = {'model': cfg['model'], 'effort': cfg['effort'], 'prompt': prompt, 'maxTokens': 2048, 'timeoutMs': 10000}
    key = archive.reserve(db, lane, [], req, assignment, offered, preview)
    raw = json.dumps(card)
    archive.finish(db, key, cfg, raw, {'input': 10, 'output': 5, 'totalTokens': 15}, [], worker_result=worker_result)
    return key


class SessionLedgerTests(unittest.IsolatedAsyncioTestCase):
    def _populate(self, db_path: Path):
        cfg = _cfg()
        with closing(archive.connect(db_path)) as db:
            archive.create(db, cfg)
            # #1 lane 0 proposes a question
            _record(db, cfg, 0, {
                'direction': 'cubature-k1',
                'kind': 'observation',
                'claim': 'Found exact 15-label cubic cubature rule through degree 7.',
                'argument': ('Prefix padding ' * 40) + 'The cubic7 rule uses Q[t]/(t^3-3t+1) with exact rational weights.' + (' suffix' * 40),
                'next': 'Verify degree 9 obstruction.',
                'propose': 'Check whether cubic rule extends to degree 9.',
            }, worker_result={
                'steps': 2,
                'trace': [{'op': 'run_python', 'path': 'work/cubic7.py', 'sha256': 'a' * 64,
                           'exit_code': 0, 'timed_out': False, 'duration_ms': 10,
                           'stdout': 'DEGREE7_OK\n', 'stderr': ''}],
                'artifacts': [{'path': 'peers/attempt-1/cubic7.py', 'sha256': 'a' * 64, 'bytes': 120}],
            })
            # #2 lane 1 answers #1 as proof-candidate -> enters audit_pending
            _record(db, cfg, 1, {
                'direction': 'cubature-k1',
                'kind': 'proof-candidate',
                'claim': 'Claimed proof that degree 9 cubic rule exists.',
                'argument': 'Algebraic ansatz gives 15 weights.',
                'next': 'Audit positivity.',
                'take': 1,
                'outcome': 'addressed',
            }, offered=[1], preview={'origin': 1, 'latest_result': None})
            # #3 lane 0 audits #2 and refutes it -> reopens #1
            _record(db, cfg, 0, {
                'direction': 'cubature-audit',
                'kind': 'refutation-candidate',
                'claim': 'Refuted degree 9 ansatz: determinant vanishes at degree 9.',
                'argument': 'Exact SymPy rank check gives rank 14 < 15.',
                'next': 'Need 16 labels.',
                'take': 1,
                'outcome': 'refuted',
            }, offered=[1], preview={'origin': 1, 'latest_result': 2, 'audit_target': 2, 'needs_audit': True})
            # #4 lane 1 proposes UP deletion threshold question
            _record(db, cfg, 1, {
                'direction': 'up-deletion',
                'kind': 'observation',
                'claim': 'UP deletion sharpens from a >= 2q to a > q.',
                'argument': 'Linear LP test confirms threshold at a = q + 1.',
                'next': 'Prove general q.',
                'propose': 'Prove UP deletion works for all a > q.',
            })
            # #5 lane 0 submits proof-candidate for #4 -> enters audit_pending
            _record(db, cfg, 0, {
                'direction': 'up-deletion',
                'kind': 'proof-candidate',
                'claim': 'Proof that UP deletion holds for all a > q.',
                'argument': 'Direct induction on q.',
                'next': 'Audit base case.',
                'take': 4,
                'outcome': 'addressed',
            }, offered=[4], preview={'origin': 4, 'latest_result': None})
            # #6 lane 1 audits #5 and accepts -> audited
            _record(db, cfg, 1, {
                'direction': 'up-deletion',
                'kind': 'observation',
                'claim': 'Audited UP deletion proof for all a > q.',
                'argument': 'Checked base case and inductive step with SymPy.',
                'next': 'Move to k=2.',
                'take': 4,
                'outcome': 'audited',
            }, offered=[4], preview={'origin': 4, 'latest_result': 5, 'audit_target': 5, 'needs_audit': True})
            # #7 lane 0 submits another proof-candidate for #1 -> remains audit_pending
            _record(db, cfg, 0, {
                'direction': 'cubature-k1',
                'kind': 'proof-candidate',
                'claim': 'New 16-label proof candidate for degree 9.',
                'argument': 'Constructed 16 rational nodes.',
                'next': 'Peer audit.',
                'take': 1,
                'outcome': 'addressed',
            }, offered=[1], preview={'origin': 1, 'latest_result': 3})

    def test_ledger_overview_search_attempt_privacy_and_symlink_rejection(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'archive.sqlite'
            self._populate(db_path)

            # 1. Ledger overview mode
            ledger = session_ledger.query_file(db_path)
            self.assertEqual(ledger['mode'], 'ledger')
            counts = ledger['status_counts']
            self.assertEqual(counts['total_done'], 7)
            self.assertEqual(counts['audited'], 1)
            self.assertEqual(counts['refuted'], 1)
            self.assertEqual(counts['with_artifacts'], 1)
            self.assertEqual(counts['audit_pending'], 1)
            self.assertEqual(counts['open_questions'], 0)
            self.assertEqual([e['id'] for e in ledger['audited']], [6])
            self.assertEqual([e['id'] for e in ledger['refuted']], [3])
            self.assertEqual([e['id'] for e in ledger['recent_with_artifacts']], [1])
            self.assertEqual(len(ledger['open_audits']), 1)
            self.assertEqual(ledger['open_audits'][0]['audit_target'], 7)
            self.assertNotIn('PROMPT_SECRET_DO_NOT_LEAK', json.dumps(ledger))

            # 2. Keyword search + centered snippet + status/kind filters
            search = session_ledger.query_file(db_path, words='cubic7 rational', limit=3)
            self.assertEqual(search['mode'], 'search')
            self.assertGreaterEqual(search['matched'], 1)
            self.assertEqual(search['results'][0]['id'], 1)
            self.assertIn('cubic7 rule', search['results'][0]['argument_snippet'])
            self.assertNotIn('PROMPT_SECRET_DO_NOT_LEAK', json.dumps(search))

            refuted = session_ledger.query_file(db_path, status='refuted')
            self.assertEqual([e['id'] for e in refuted['results']], [3])

            audited = session_ledger.query_file(db_path, status='audited')
            self.assertEqual([e['id'] for e in audited['results']], [6])

            unverified = session_ledger.query_file(db_path, status='unverified')
            self.assertEqual(sorted(e['id'] for e in unverified['results']), [2, 5, 7])

            with_art = session_ledger.query_file(db_path, status='with_artifacts')
            self.assertEqual([e['id'] for e in with_art['results']], [1])

            by_kind = session_ledger.query_file(db_path, kind='refutation-candidate')
            self.assertEqual([e['id'] for e in by_kind['results']], [3])

            # 3. Single attempt inspection
            detail = session_ledger.query_file(db_path, attempt=1)
            self.assertEqual(detail['mode'], 'attempt')
            self.assertEqual(detail['attempt']['id'], 1)
            self.assertEqual(detail['attempt']['artifacts'], ['peers/attempt-1/cubic7.py'])
            self.assertEqual(detail['attempt']['passing_runs'], 1)
            self.assertNotIn('prompt', detail['attempt'])
            self.assertNotIn('reply', detail['attempt'])
            self.assertNotIn('PROMPT_SECRET_DO_NOT_LEAK', json.dumps(detail))

            missing = session_ledger.query_file(db_path, attempt=999)
            self.assertIn('error', missing)

            # 4. Standalone CLI supports leading-dash --words=...
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = session_ledger.main([str(db_path), '--words=-cubic7'])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())['results'][0]['id'], 1)

            # 5. Symlink rejection
            link = Path(tmp) / 'link.sqlite'
            link.symlink_to(db_path)
            with self.assertRaisesRegex(ValueError, 'regular non-symlink'):
                session_ledger.query_file(link)

    def test_cli_search_subcommand(self):
        with TemporaryDirectory() as tmp, patch.object(cli, 'SESSIONS', Path(tmp) / 'sessions'):
            folder = Path(tmp) / 'sessions/demo'
            folder.mkdir(parents=True)
            self._populate(folder / 'archive.sqlite')

            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(['search', 'demo'])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out.getvalue())['mode'], 'ledger')

            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(['search', 'demo', 'deletion', '--status', 'audited', '--limit', '2'])
            self.assertEqual(rc, 0)
            res = json.loads(out.getvalue())
            self.assertEqual([e['id'] for e in res['results']], [6])

            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(['search', 'demo', '--attempt', '1'])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out.getvalue())['attempt']['id'], 1)

            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(['search', 'demo', '--attempt', '404'])
            self.assertEqual(rc, 1)
            self.assertIn('error', json.loads(out.getvalue()))

    async def test_runtime_injects_session_db_and_ledger_cue_after_four_attempts(self):
        with TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / 'sessions/s6'
            session_dir.mkdir(parents=True)
            db_path = session_dir / 'archive.sqlite'
            seen_requests = []

            async def fake_call(request):
                seen_requests.append(request)
                n = len(seen_requests)
                return {
                    'text': json.dumps({
                        'direction': f'dir-{n}',
                        'kind': 'observation',
                        'claim': f'Step {n} done.',
                        'argument': f'Argument {n}.',
                        'next': f'Next {n}.',
                    }),
                    'usage': {'input': 10, 'output': 5, 'totalTokens': 15},
                    'steps': 1,
                    'trace': [],
                    'artifacts': [],
                }

            with closing(archive.connect(db_path)) as db:
                archive.create(db, _cfg(calls=6))
                self.assertEqual(await runtime.run(db, fake_call), '')

            self.assertEqual(len(seen_requests), 6)
            for req in seen_requests:
                self.assertEqual(req['sessionDb'], str(db_path.resolve()))
            # Attempts 1..5 saw 0..4 completed attempts -> no ledger cue yet.
            for idx in range(5):
                self.assertNotIn('Session ledger:', seen_requests[idx]['prompt'])
            # Attempt 6 saw 5 completed attempts -> 1-line ledger cue injected.
            self.assertIn('Session ledger: 5 completed attempts', seen_requests[5]['prompt'])
            self.assertIn('Use session_search', seen_requests[5]['prompt'])


if __name__ == '__main__':
    unittest.main()
