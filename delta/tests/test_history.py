"""Correction retrieval through Delta's research-note interface."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import archive
from history import lookup


class History(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / 'research/schubert-calculus'
        self.root.mkdir(parents=True)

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
