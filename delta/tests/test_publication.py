"""Live publication visibility, notebook isolation, and crash recovery."""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import archive
import findings
import runtime
from history import lookup


class Publication(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.checkout = Path(temp.name)
        root = self.checkout / 'research/schubert-calculus'
        root.mkdir(parents=True)
        (root / 'OBJECTIVE.md').write_text('Fixture investigation objective.')
        (root / 'mechanisms.json').write_text(json.dumps(dict(schema_version=2, mechanisms=[], corrections=[])))
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.config = dict(session='example', publication_id='first', publish_history=True,
                           schubert_archive=str(self.checkout), calls=2, concurrency=1, lanes=1,
                           mode='solo', model='fake', effort='high', problem='study torsion', lab=None,
                           max_tokens=1000, timeout=10, wall_seconds=60)

    async def reply(self, _):
        return dict(text=json.dumps(dict(kind='conjecture', claim='Torsion persists.')), usage={})

    def hits(self, origin=None):
        return lookup(self.checkout, dict(words='torsion'), origin)['exploration_notes']

    async def test_live_visibility_and_replay(self):
        archive.create(self.db, self.config)
        calls = 0

        async def respond(request):
            nonlocal calls
            if calls == 1:
                first, = self.hits()
                self.assertEqual((first['attempt'], first['status']), (1, 'unreviewed'))
                self.assertEqual(self.hits('first'), [])
            calls += 1
            return await self.reply(request)

        self.assertEqual(await runtime.run(self.db, respond), '')
        self.assertEqual(await runtime.run(self.db, respond), '')
        self.assertEqual({r['attempt'] for r in self.hits()}, {1, 2})
        self.assertEqual(calls, 2)

    async def test_failed_publication_after_commit(self):
        archive.create(self.db, dict(self.config, calls=1))
        original = findings.publish

        def fail_after_write(db, cfg, attempt=None):
            if attempt is not None:
                raise OSError('unavailable')
            original(db, cfg)

        with patch.object(findings, 'publish', fail_after_write):
            self.assertIn('publication pending', await runtime.run(self.db, self.reply))
        self.assertEqual(self.hits(), [])
        self.assertEqual(len(archive.cards(self.db)), 1)
        self.assertEqual(await runtime.run(self.db, self.reply), '')
        self.assertEqual(len(self.hits()), 1)

    async def test_reader_creates_no_store(self):
        archive.create(self.db, dict(self.config, publish_history=False))
        await runtime.run(self.db, self.reply)
        self.assertEqual(self.hits(), [])
        self.assertFalse(findings.location(self.checkout).parent.exists())
