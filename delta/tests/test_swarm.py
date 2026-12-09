"""Persistent, voluntary follow-up selection with competing research lanes."""
import asyncio
from contextlib import closing
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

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

    async def test_assigned_follow_up_drives_worker_archive_lookup(self):
        question = 'Which part of the gate-exposed owner return survives the incidence correction?'
        cfg = dict(self.cfg, calls=3, schubert_archive=str(self.path.parent), goal_updates=['Review the baseline.'])
        objective = self.path.parent / 'research/schubert-calculus/OBJECTIVE.md'
        objective.parent.mkdir(parents=True)
        objective.write_text('Fixture investigation objective.')
        responses = iter([
            dict(claim='A follow-up is needed.', propose=question),
            dict(claim='I will check.', take=1),
            dict(claim='Keep the formal identity only.', argument='No actual reachability.', outcome='addressed'),
        ])
        sent = []

        async def reply(request):
            sent.append(request['prompt'])
            return dict(text=json.dumps(next(responses)), usage={})

        def resolve(_checkout, words):
            return dict(result='Exact incidence correction') if words == question else dict(result='No matches')

        with closing(archive.connect(self.path)) as db, patch('schubert_sources.resolve', side_effect=resolve):
            archive.create(db, cfg)
            self.assertEqual(await runtime.run(db, reply), '')
        self.assertEqual(len(sent), 3)
        for prompt in sent[:2]:
            self.assertIn('lookup for the latest user direction', prompt)
            self.assertNotIn('Exact incidence correction', prompt)
        self.assertIn('Work on this previously selected follow-up now', sent[2])
        self.assertIn('lookup for the assigned swarm follow-up', sent[2])
        self.assertIn('Exact incidence correction', sent[2])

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

    async def test_soft_preview_lease_deduplicates_concurrent_lanes_and_shares_peer_directions(self):
        cfg = dict(self.cfg, lanes=3, concurrency=2, calls=4)
        with closing(archive.connect(self.path)) as db:
            archive.create(db, cfg)
            # Pre-seed attempt #1 on lane 0 with a direction and an open follow-up question #1.
            k1 = archive.reserve(db, 0, [], dict(prompt='seed'))
            archive.finish(db, k1, cfg, json.dumps(dict(
                direction='Cubature degree bound',
                claim='Seed result.',
                argument='Checked.',
                propose='Check m=6 cubic layout.',
            )), {}, [])
            # Pre-seed attempt #2 on lane 0 with a second open question #2.
            k2 = archive.reserve(db, 0, [], dict(prompt='seed2'))
            archive.finish(db, k2, cfg, json.dumps(dict(
                direction='Cubature degree bound',
                claim='Seed result 2.',
                argument='Checked 2.',
                propose='Check dual cone certificate.',
            )), {}, [])

            gate = asyncio.Event()
            seen_prompts = []

            async def reply(request):
                idx = len(seen_prompts)
                seen_prompts.append(request['prompt'])
                if idx == 0:
                    await gate.wait()
                else:
                    gate.set()
                return dict(text=json.dumps(dict(claim=f'done-{idx}', argument='arg')), usage={})

            self.assertEqual(await runtime.run(db, reply), '')

        self.assertEqual(len(seen_prompts), 2)
        # Lane 1 previews newest question #2; concurrent lane 2 gets #1 (not #2!) via soft preview lease.
        self.assertIn('Peer question 2 includes its supporting notes', seen_prompts[0])
        self.assertIn('Peer question 1 includes its supporting notes', seen_prompts[1])
        self.assertNotIn('Peer question 2 includes its supporting notes', seen_prompts[1])
        # Both fresh lanes get distinct trajectory hints and see lane 0's active direction.
        self.assertIn('trajectory 1 of 3', seen_prompts[0])
        self.assertIn('trajectory 2 of 3', seen_prompts[1])
        self.assertIn('Cubature degree bound', seen_prompts[0])
        self.assertIn('Cubature degree bound', seen_prompts[1])
