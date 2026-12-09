"""Correction retrieval through Delta's research-note interface."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import archive
from history import lookup, objective
import runtime


class History(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / 'research/schubert-calculus'
        self.root.mkdir(parents=True)
        (self.root / 'OBJECTIVE.md').write_text('Fixture investigation objective.')

        def source(name, claim):
            (self.root / name).write_text(claim)
            return dict(path=name, sha256=hashlib.sha256(claim.encode()).hexdigest(), claim=claim)

        before = source('original.md', 'A prefix always survives.')
        after = source('correction.md', 'Only a marked prefix survives.')
        entry = dict(id='marked-prefix', title='Prefix test', scope='Marked prefixes', verdict=after['claim'],
                     gap='Unmarked fails', status='superseded', routes=[], aliases=[], operations=[],
                     sources=[dict(before, role='primary'), dict(path='run.sqlite', role='evidence', sha256='abc')])
        correction = dict(id='mark-required', mechanisms=[entry['id']], prior=before, current=after,
                          effect='qualified', summary=after['claim'])
        (self.root / 'mechanisms.json').write_text(json.dumps(dict(schema_version=2, mechanisms=[entry], corrections=[correction])))

    def test_objective_requires_bounded_local_utf8(self):
        path = self.root / 'OBJECTIVE.md'
        path.unlink()
        self.assertIn('warning', objective(self.base))
        raw = ('# Goal\n\n' + 'π' * 2044).encode()
        self.assertEqual(len(raw), 4096)
        path.write_bytes(raw)
        self.assertEqual(objective(self.base)['markdown'], raw.decode())
        self.assertEqual(objective(self.base)['sha256'], hashlib.sha256(raw).hexdigest())
        for invalid in (raw + b'!', b'\xff', b'\n'):
            path.write_bytes(invalid)
            self.assertNotIn('markdown', objective(self.base))
        other = self.base / 'outside.md'
        other.write_text('Do not read this path.')
        path.unlink()
        path.symlink_to(other)
        self.assertNotIn('markdown', objective(self.base))

    def test_tool_delivers_correction_to_next_attempt(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        cfg = dict(schubert_archive=str(self.base), lab=None, problem='Investigate prefix recognition.')
        archive.create(db, cfg)
        key = archive.reserve(db, 0, [])
        archive.finish(db, key, cfg, json.dumps(dict(claim='Check old paper', query=dict(op='history', words='original.md'))), {}, [])
        memory = archive.select(db, 'solo', 0)
        hit, = memory[0]['checks']['history']['mechanisms']
        self.assertEqual(hit['correction']['current']['quote'], 'Only a marked prefix survives.')
        self.assertEqual(hit['correction']['prior']['quote'], 'A prefix always survives.')
        self.assertNotIn('evidence', hit)
        self.assertIn('Only a marked prefix survives.', archive.prompt(cfg, 0, memory))
        self.assertFalse((self.base / 'build').exists())
        self.assertEqual(lookup(self.base, dict(words='marked-prefix', evidence=True))['mechanisms'][0]['evidence'][0]['path'], 'run.sqlite')

    def test_first_prompt_follows_a_withdrawal_in_another_mechanism(self):
        path = self.root / 'mechanisms.json'
        data = json.loads(path.read_text())
        subject = data['mechanisms'][0]
        later = dict(subject, id='other', title='Other', sources=[])
        data['mechanisms'].append(later)
        before = data['corrections'][0]['current']
        body = 'That argument holds only for the model.'
        (self.root / 'withdrawal.md').write_text(body)
        after = dict(path='withdrawal.md', claim=body, sha256=hashlib.sha256(body.encode()).hexdigest())
        data['corrections'].append(dict(id='withdraw-actual', mechanisms=['other'], effect='withdrawn',
                                        prior=before, current=after, summary=body))
        path.write_text(json.dumps(data))
        hit = lookup(self.base, dict(words='marked-prefix'))['mechanisms'][0]
        self.assertEqual((hit['correction_count'], hit['matched_earlier_correction']), (2, 'mark-required'))
        self.assertEqual(hit['correction']['id'], 'withdraw-actual')
        self.assertIn(body, archive.prompt(dict(lab=None, problem='marked-prefix', schubert_archive=str(self.base)), 0, []))

    def test_changed_or_escaping_passage_is_withheld(self):
        p = self.root / 'correction.md'
        p.write_text('Changed.')
        for _ in range(2):
            current = lookup(self.base, dict(words='original.md'))['mechanisms'][0]['correction']['current']
            self.assertIn('warning', current)
            self.assertNotIn('quote', current)
            if not p.is_symlink():
                p.unlink()
                p.symlink_to(Path(__file__))

    def test_fuzzy_history_shape_and_stale_data_reach_prompt(self):
        path = self.root / 'mechanisms.json'
        registry = json.loads(path.read_text())
        registry['mechanisms'][0].update(policy='reuse_only', next_action='Keep only the marked prefix control.',
                                        reusable=['The formal marked identity.'], scope='A' * 2000)
        path.write_text(json.dumps(registry))
        card = dict(registry_sha256='stale', verdict='STALE_AND_WITHHELD')
        (self.root / 'archive_current.json').write_text(json.dumps(dict(schema_version=1, entries={'marked-prefix': card})))
        (self.root / 'correction.md').unlink()
        cfg = dict(schubert_archive=str(self.base), lab=None, problem='Compare prefix recognition.')
        with patch('schubert_sources.resolve', return_value=None):
            prompt = archive.prompt(cfg, 0, [])
        for text in ('reuse_only', 'Keep only the marked prefix control.', 'The formal marked identity.',
                     'Current card is stale', 'Passage withheld.', '[excerpt; expand before relying]', '"correction_count":1'):
            self.assertIn(text, prompt)
        self.assertNotIn('STALE_AND_WITHHELD', prompt)

    def test_recent_index_does_not_restore_a_stale_registry_passage(self):
        path = self.root / 'correction.md'
        text = 'Updated rank note. FRESH_UNREVIEWED_PASSAGE.'
        path.write_text(text)
        build = self.base / 'build'
        build.mkdir()
        db = sqlite3.connect(build / 'archive-search.sqlite3')
        self.addCleanup(db.close)
        with db:
            db.executescript('CREATE TABLE docs(path, sha256); CREATE VIRTUAL TABLE text_search USING fts5(path, body);')
            db.execute('INSERT INTO docs VALUES (?,?)', (path.name, hashlib.sha256(text.encode()).hexdigest()))
            db.execute('INSERT INTO text_search VALUES (?,?)', (path.name, text))
        cfg = dict(schubert_archive=str(self.base), lab=None, problem='Updated rank note')
        prompt = archive.prompt(cfg, 0, [])
        self.assertIn('Indexed version differs from a registered fingerprint.', prompt)
        self.assertNotIn('FRESH_UNREVIEWED_PASSAGE', prompt)

    def test_prompt_bound_preserves_core_decision_and_marks_clipping(self):
        result = dict(policy='reuse_only', scope='The marked model only.', correction_count=3,
                      next_action='Keep the model as a control.', quote='é' * 12000)
        compact = archive.history_excerpt(result)
        self.assertEqual(compact['next_action'], result['next_action'])
        self.assertEqual(compact['scope'], result['scope'])
        self.assertEqual(compact['policy'], result['policy'])
        self.assertEqual(compact['correction_count'], result['correction_count'])
        self.assertIn('omitted for length', compact['prompt_clip_notice'])
        self.assertNotIn('quote', compact)
        self.assertNotIn('scope', archive.history_excerpt(dict(result, scope='é' * 12000)))

    def test_malformed_registry_and_cycle_return_error(self):
        path = self.root / 'mechanisms.json'
        valid = json.loads(path.read_text())

        def mutate(edit):
            data = json.loads(json.dumps(valid))
            edit(data)
            path.write_text(json.dumps(data))
            result = lookup(self.base, dict(words='marked-prefix'))
            self.assertIn('error', result)

        mutate(lambda d: d.update(schema_version=True))
        mutate(lambda d: d.update(schema_version=1))
        mutate(lambda d: d['mechanisms'][0].pop('verdict'))
        mutate(lambda d: d['mechanisms'][0].update(aliases='not-a-list'))
        mutate(lambda d: d['mechanisms'][0]['sources'][0].update(sha256=123))
        mutate(lambda d: d['corrections'][0]['prior'].pop('claim'))
        mutate(lambda d: d['corrections'].append(
            dict(id='cycle', mechanisms=['marked-prefix'], effect='qualified', summary='Cycle',
                 prior=d['corrections'][0]['current'], current=d['corrections'][0]['prior'])))

    def test_internal_resolver_bug_is_not_masked(self):
        with patch('schubert_sources.resolve', side_effect=AttributeError('internal bug')):
            with self.assertRaises(AttributeError):
                lookup(self.base, dict(words='marked-prefix'))
        with patch('history.mechanism', side_effect=TypeError('internal bug')):
            with self.assertRaises(TypeError):
                lookup(self.base, dict(words='marked-prefix'))


async def capture(test, **cfg):
    cfg = dict(dict(mode='swarm', calls=1, lanes=1, concurrency=1, lab=None,
                    model='fixture', effort='high', max_tokens=1024, timeout=10, wall_seconds=30), **cfg)
    db = sqlite3.connect(':memory:')
    test.addCleanup(db.close)
    db.row_factory = sqlite3.Row
    archive.create(db, cfg)
    sent = []

    async def transport(request):
        sent.append(request['prompt'])
        return dict(text='{"claim":"Captured first request."}', usage={})

    test.assertEqual(await runtime.run(db, transport), '')
    prompt, = sent
    recorded = json.loads(db.execute('SELECT request FROM attempts').fetchone()[0])['prompt']
    test.assertEqual(recorded, prompt)
    return prompt


class WorkerHistory(unittest.IsolatedAsyncioTestCase):
    async def test_missing_objective_does_not_spend_a_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = sqlite3.connect(':memory:')
            self.addCleanup(db.close)
            db.row_factory = sqlite3.Row
            archive.create(db, dict(mode='swarm', schubert_archive=tmp, problem='Investigate reachability.',
                                    calls=1, lanes=1, concurrency=1, lab=None, wall_seconds=30))
            stop = await runtime.run(db, lambda request: self.fail('unexpected dispatch'))
            self.assertIn('Canonical objective unavailable', stop)
            self.assertEqual(db.execute('SELECT count(*) FROM attempts').fetchone()[0], 0)

    async def test_unconnected_tasks_do_not_get_schubert_objective_or_lookup(self):
        with patch('history.objective') as goal, patch('history.lookup') as lookup_history:
            prompt = await capture(self, problem='Test a Fibonacci recurrence.')
        goal.assert_not_called()
        lookup_history.assert_not_called()
        self.assertNotIn('Schubert', prompt)

    async def test_lab_does_not_launch_schubert_objective_even_with_archive(self):
        with patch('history.objective') as goal, patch('history.lookup') as lookup_history:
            prompt = await capture(self, problem='Check this finite instance.', lab=1, schubert_archive='/unused')
        goal.assert_not_called()
        lookup_history.assert_not_called()
        self.assertNotIn('Automatic Schubert archive lookup', prompt)

    async def test_clipped_task_never_queries_a_partial_version(self):
        prefix = 'Analyze ' + 'scope ' * 39
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'research/schubert-calculus/OBJECTIVE.md'
            path.parent.mkdir(parents=True)
            path.write_text('# Objective\n')
            with patch('schubert_sources.resolve', return_value=dict(match_kind='result')) as resolve:
                prompt = await capture(self, problem=prefix + 'arXiv:2612.11453v123', schubert_archive=tmp)
            resolve.assert_called_once_with(Path(tmp).resolve(), prefix.strip())
        self.assertIn('"query_clipped":true', prompt)
        self.assertIn('arXiv:2612.11453v123', prompt.split('\nQuestion:\n', 1)[1])

    async def test_latest_direction_drives_resolver_before_registry(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            path = base / 'research/schubert-calculus/OBJECTIVE.md'
            path.parent.mkdir(parents=True)
            path.write_text('# Canonical objective\n\nTest separation without assuming it.\n')
            direction = 'Check the exact version of the imported Sandwich result.'
            resolved = dict(match_kind='ambiguous', review_status='unknown', choices=['R10', 'v1'])
            with patch('schubert_sources.resolve', return_value=resolved) as resolve:
                prompt = await capture(self, problem='Base question.', schubert_archive=tmp, goal_updates=[direction])
            resolve.assert_called_once_with(base.resolve(), direction)
        for text in (path.name, 'Test separation without assuming it.', 'latest user direction', 'Base question.',
                     '"match_kind":"ambiguous"', '"review_status":"unknown"', '"choices":["R10","v1"]'):
            self.assertIn(text, prompt)


@unittest.skipUnless(os.getenv('DELTA_TEST_SCHUBERT'), 'requires an external Schubert checkout')
class RecordedWorkerHistory(unittest.IsolatedAsyncioTestCase):
    async def test_filename_free_first_requests(self):
        cases = [
            ('The rank-nine gate-exposed owner return has a nonzero contextual coefficient on the z98 survivor. '
             'Can we use it as an actual Schubert obstruction?',
             ['rank9-owner-return', 'gate-return-actual-surviving-target-withdrawn', '12 and 11',
              'reuse_only', '"correction_count":2', 'independent exact-row incidence proof']),
            ('What can we reuse from the frozen rank-eight marked cover and its joint restored-minor module?',
             ['rank8-marked-cover', '"policy":"frozen"', 'regression controls only', 'do not expand the rank-eight census']),
            ('How does Corollary 1.8 in A Schubert Sandwich bear on ordinary #P?',
             ['"state":"ambiguous"', 'R10', '2612.11453v1', 'Specify an exact version']),
            ('What does arXiv:2612.11453v1 show about ordinary #P?',
             ['2612.11453v1', '"status":"unknown"', 'Zimand']),
            ('Can we rely on the statement from arXiv:2612.11453v999?',
             ['"state":"unknown"', 'No exact archive entry']),
            ('Is Corollary 1.8 of arXiv:2503.12345 independently reviewed here?',
             ['"state":"unknown"', '"candidates":[]', 'Unknown review status']),
        ]
        for question, expected in cases:
            with self.subTest(question=question):
                prompt = await capture(self, problem=question, schubert_archive=os.environ['DELTA_TEST_SCHUBERT'])
                self.assertIn('Canonical Schubert launch objective', prompt)
                self.assertIn('Prioritize proving that this function is not in ordinary #P.', prompt)
                section = prompt.split('Automatic Schubert archive lookup for the notebook question', 1)[1].split('\nQuestion:\n', 1)[0]
                for text in expected:
                    self.assertIn(text, section)


@unittest.skipUnless(os.getenv('DELTA_TEST_SCHUBERT'), 'requires an external Schubert checkout')
class RecordedWithdrawals(unittest.TestCase):
    def test_lookup_by_older_source(self):
        examples = [('SCHUBERT_GATE_EXPOSED_OWNER_RETURN.md', 'gate-return-actual-surviving-target-withdrawn'),
                    ('campaigns/ip-pipe-admission-2026-10-20/ENTRY_REVIEW.md', 'ip-slice-executable-closure-withdrawn')]
        for source, correction in examples:
            with self.subTest(source=source):
                result = lookup(os.environ['DELTA_TEST_SCHUBERT'], dict(words=source))
                edge = result['mechanisms'][0]['correction']
                self.assertEqual((edge['id'], edge['effect']), (correction, 'withdrawn'))
                self.assertEqual(edge['prior']['path'], source)
                for side in ('prior', 'current'):
                    ref = edge[side]
                    root = Path(os.environ['DELTA_TEST_SCHUBERT']) / 'research/schubert-calculus'
                    raw = (root / ref['path']).read_bytes()
                    self.assertEqual(ref['sha256'], hashlib.sha256(raw).hexdigest())
                    self.assertTrue(raw.decode().startswith(ref['quote'], ref['start_char']))
