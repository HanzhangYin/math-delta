"""Bounded result reading, evidence transfer and optimistic completion of peer work."""
import json
import os
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import archive
import runtime
import swarm


class Handoff(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.cfg = dict(mode='swarm', problem='Does doubling fit every supplied term?', lab=None,
                        calls=3, lanes=2, concurrency=1, model='fixture', effort='high',
                        timeout=10, wall_seconds=60, max_tokens=1024)
        archive.create(self.db, self.cfg)

    async def test_read_then_handoff_within_three_reservations(self):
        async def reply(request):
            prompt = request['prompt']
            attempt = self.db.execute('SELECT MAX(id) FROM attempts').fetchone()[0]
            if attempt == 1:
                card = dict(claim='Fit the observed prefix.', query=dict(op='recurrence', terms=[1,2,4,9], holdout=1),
                            propose='Does doubling survive the suffix?', read_result=True)
            elif attempt == 2:
                self.assertIn('Work on this previously selected follow-up now', prompt)
                self.assertIn('"failed_indices_zero_based":[3]', prompt)
                card = dict(claim='The fitted rule fails at index 3.', used=[1], argument='9 is not twice 4.',
                            outcome='addressed', propose='What claim survives this test?')
            elif attempt == 3:
                self.assertIn('Peer question 2 includes its supporting notes', prompt)
                self.assertIn('9 is not twice 4.', prompt)
                self.assertIn('"failed_indices_zero_based":[3]', prompt)
                card = dict(take=2, used=[1,2], claim='Only a prefix fit survives.',
                            argument='The first three terms satisfy the rule; the supplied fourth does not.', outcome='addressed')
            else:
                self.fail('unexpected model call')
            return dict(text=json.dumps(card), usage={})

        # A goal-turn boundary cannot silently grant the result-reading call.
        await runtime.run(self.db, reply, turn_limit=1)
        self.assertEqual(len(archive.cards(self.db)), 1)
        self.assertEqual(swarm.board_status(self.db)[0]['state'], 'claimed')
        await runtime.run(self.db, reply)
        first, second, peer = archive.cards(self.db)
        self.assertEqual([first['lane'], second['lane'], peer['lane']], [0,0,1])
        self.assertTrue(first['read_result_reserved'])
        self.assertEqual(peer['used'], [2,1])
        self.assertEqual(peer['worked_on'], 2)
        self.assertEqual([q['state'] for q in swarm.board_status(self.db)], ['addressed','addressed'])

    @unittest.skipUnless(os.getenv('DELTA_TEST_SCHUBERT'), 'requires an external Schubert checkout')
    async def test_peer_receives_the_scoped_withdrawal_not_just_the_summary(self):
        words = 'rank-nine gate-exposed owner return'
        cfg = dict(self.cfg, schubert_archive=os.environ['DELTA_TEST_SCHUBERT'], problem='Investigate ' + words)
        with self.db:
            self.db.execute('UPDATE settings SET config=?', (archive.pack(cfg),))
        replies = iter([
            dict(claim='Check the proposed obstruction.', query=dict(op='history', words=words),
                 propose='Which implication did the correction withdraw?', read_result=True),
            dict(claim='Keep the formal identity only.', argument='A nonzero formal coefficient is not reachability.',
                 used=[1], outcome='addressed', propose='Which independent evidence would justify reachability?'),
            dict(claim='Test actual incidence rows.', take=2, outcome='partial',
                 argument='No exact-row witness has been supplied.'),
        ])
        prompts = []
        async def reply(request):
            prompts.append(request['prompt'])
            return dict(text=json.dumps(next(replies)), usage={})

        await runtime.run(self.db, reply)
        # Inspect only the archived-memory payload, not the automatic lookup for the launch question.
        memory = json.loads(prompts[2].split('Archived notes (possibly none):\n')[1].splitlines()[0])
        donor = next(note for note in memory if note['id'] == 1)
        hit = donor['checks']['history']['mechanisms'][0]
        self.assertEqual(hit['policy'], 'reuse_only')
        edge = hit['correction']
        self.assertEqual(edge['id'], 'gate-return-actual-surviving-target-withdrawn')
        for side in ('prior', 'current'):
            self.assertTrue(edge[side]['quote'])
            self.assertEqual(len(edge[side]['sha256']), 64)
        self.assertEqual(swarm.board_status(self.db)[1]['state'], 'open')

    def finish(self, key, **fields):
        archive.finish(self.db, key, self.cfg, json.dumps(dict(claim='fixture', **fields)), {}, [])

    def reserve(self, lane, offered=(), preview=None, assignment=None):
        return archive.reserve(self.db, lane, [], {'prompt':'fixture'}, assignment, list(offered), preview)

    def test_stale_inline_answer_does_not_supersede_new_partial(self):
        self.finish(self.reserve(0), propose='What survives?')
        preview, = swarm.offers(self.db, 1)
        a, b = [self.reserve(i, [1], preview) for i in range(2)]
        self.finish(b, take=1, argument='Restricted case only.', outcome='partial')
        self.finish(a, take=1, argument='Outdated conclusion.', outcome='addressed')
        q, = swarm.board_status(self.db)
        self.assertEqual((q['state'],q['latest_result']), ('open',b))
        old = archive.cards(self.db, [a])[0]
        self.assertFalse(old['claim_accepted'])
        self.assertNotIn('worked_on',old)
        self.assertNotIn('outcome',old)

    def test_no_unbounded_result_reading(self):
        fields = dict(propose='Check this result.', read_result=True, query=dict(op='lookup', words='abc'))
        self.finish(self.reserve(0), **fields)
        lane, assignment = swarm.dispatch(self.db, {0,1}, {0:1})
        self.finish(self.reserve(lane, assignment=assignment), argument='Insufficient evidence.', outcome='partial', **fields)
        self.assertEqual([q['state'] for q in swarm.board_status(self.db)], ['open','open'])
        self.assertEqual(swarm.dispatch(self.db, {0,1}, {0:2}), (1,None))
