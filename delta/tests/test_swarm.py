"""Persistent, voluntary follow-up selection with competing research lanes."""
from contextlib import closing
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import archive
import cli
import runtime
import swarm


class Swarm(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'archive.sqlite'
        self.cfg = dict(mode='swarm', lanes=2, concurrency=1, calls=2, timeout=10, wall_seconds=60,
                        max_tokens=1024, model='fixture', effort='high', lab=None, problem='Check the sequence.')

    async def test_peer_selects_then_resumes_with_evidence(self):
        calls = []
        async def reply(request):
            calls.append(request)
            if len(calls) == 1:
                note = dict(claim='Candidate Fibonacci terms.', argument='Given prefix 1,1,2,3.',
                            propose='Does the fitted recurrence predict both held-out terms?')
            elif len(calls) == 2:
                self.assertIn('predict both held-out terms?', request['prompt'])
                note = dict(claim='I can test the recurrence.', take=1)
            else:
                self.assertIn('Given prefix 1,1,2,3.', request['prompt'])
                note = dict(claim='Testing the supplied data.', argument='Test the final two terms.',
                            query=dict(op='recurrence', terms=[1,1,2,3,5,8], holdout=2), outcome='addressed')
            return dict(text=json.dumps(note), usage={})

        with closing(archive.connect(self.path)) as db:
            archive.create(db, self.cfg)
            await runtime.run(db, reply)
            q, = swarm.board_status(db)
            self.assertEqual((q['state'], q['owner_lane']), ('claimed', 1))
            with db:
                db.execute('UPDATE settings SET config=?', (archive.pack(dict(self.cfg, calls=3)),))
        with closing(archive.connect(self.path)) as db:
            await runtime.run(db, reply)
            q, = cli.summary(db)['questions']
            self.assertEqual((q['state'], q['latest_result']), ('addressed', 3))
            last = archive.cards(db)[-1]
            self.assertEqual(last['worked_on'], 1)
            self.assertEqual(last['checks']['experiment']['failed_indices_zero_based'], [])
            self.assertEqual(len(calls), 3)

    async def test_competition_and_crash(self):
        with closing(archive.connect(self.path)) as db:
            archive.create(db, self.cfg)

            def reserve(lane, offers, assignment=None):
                return archive.reserve(db, lane, [], dict(prompt='fixture'), assignment, offers)

            def finish(key, **fields):
                archive.finish(db, key, self.cfg, json.dumps(dict(claim='note', **fields)), {}, [])

            finish(reserve(0, []), propose='Find an obstruction.')
            a, b = reserve(0, [1]), reserve(1, [1])
            finish(b, take=1)
            finish(a, take=1)
            self.assertEqual([c['claim_accepted'] for c in archive.cards(db)[1:]], [False, True])
            lane, assignment = swarm.dispatch(db, {0, 1}, {0:2, 1:1})
            self.assertEqual(lane, 1)
            key = reserve(lane, [], assignment)
            # A killed process leaves a pending attempt. Resume with exhausted budget.
            await runtime.run(db)
            self.assertEqual(db.execute('SELECT state FROM attempts WHERE id=?', (key,)).fetchone()[0], 'interrupted')
            self.assertEqual(swarm.board_status(db)[0]['state'], 'open')
            finish(reserve(0, []), take=1)
            self.assertFalse(archive.cards(db)[-1]['claim_accepted'])
