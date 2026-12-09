"""Data-only source resolution never imports Python from the archive checkout."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from schubert_sources import resolve


class SchubertSourcesTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.checkout = Path(directory.name)
        self.root = self.checkout / 'research/schubert-calculus'
        (self.root / 'imports').mkdir(parents=True)
        self.artifact = self.root / 'imports/local.pdf'
        payload = b'fixture artifact'
        self.artifact.write_bytes(payload)
        catalog = {'schema_version': 1, 'work_aliases': ['Fixture Sandwich'], 'versions': [{
            'id': 'R42', 'title': 'Fixture draft', 'aliases': [],
            'pdf': {'path': 'imports/local.pdf', 'size_bytes': len(payload),
                    'sha256': hashlib.sha256(payload).hexdigest()},
            'statements': {'Corollary 1.8': 'Fixture threshold result.'}, 'review_links': [],
        }]}
        (self.root / 'source_versions.json').write_text(json.dumps(catalog))

    def test_resolves_from_json_and_bytes_not_archived_python(self):
        marker = self.checkout / 'executed'
        for name in ('archive_lookup.py', 'schubert_sources.py'):
            (self.root / name).write_text(f'open({str(marker)!r}, "w").close()\n')
        result = resolve(self.checkout, 'R42 Corollary 1.8')
        self.assertEqual(result['state'], 'resolved')
        self.assertEqual(result['candidates'][0]['statements'][0]['label'], 'Corollary 1.8')
        self.assertFalse(marker.exists())
        self.assertIsNone(resolve(self.checkout, 'different mechanism'))
        self.assertEqual(resolve(self.checkout, '2503.99999')['state'], 'unknown')

    def test_hash_mismatch_never_inherits_review_status(self):
        self.artifact.write_bytes(b'different bytes')
        result = resolve(self.checkout, 'R42')
        self.assertEqual(result['state'], 'unverified')
        self.assertEqual(result['candidates'][0]['artifacts'][0]['state'], 'mismatch')
        self.assertEqual(result['candidates'][0]['review'], {'status': 'unverified', 'links': []})


if __name__ == '__main__':
    unittest.main()
