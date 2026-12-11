"""Offline tests for allowlisted arXiv + Hexagon preprint lookup and CLI/runtime wiring."""
from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import archive
import cli
import literature
import runtime

SAMPLE_ARXIV_ATOM = b"""<?xml version='1.0' encoding='UTF-8'?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry>
    <id>http://arxiv.org/abs/2607.18746v2</id>
    <published>2026-07-21T12:00:00Z</published>
    <updated>2026-07-22T09:00:00Z</updated>
    <title>Polynomiality of Stretched Schubert Structure Constants</title>
    <summary>We study stretched Schubert structure constants and stable key expansions.</summary>
    <author><name>Per Alexandersson</name></author>
    <category term="math.CO"/>
  </entry>
</feed>
"""

SAMPLE_HEX_SEARCH = json.dumps({
    'works': [{
        'identifier': '2612.00912',
        'versionId': '2612.00912v1',
        'versionNumber': 1,
        'title': 'When do stretched Schubert coefficients become polynomial?',
        'subject': 'math.CO',
        'publishedAt': '2026-12-09 10:45:36',
        'sponsorName': 'Zachary Slonim',
        'authorshipMode': 'no-human-author-claimed',
        'humanUnderstanding': 'none',
        'abstract': 'Let M(n) be the first stretch...',
    }],
}).encode('utf-8')

SAMPLE_HEX_WORK = json.dumps({
    'work': {
        'identifier': '2612.00912',
        'versionId': '2612.00912v1',
        'versionNumber': 1,
        'title': 'When do stretched Schubert coefficients become polynomial?',
        'subject': 'math.CO',
        'publishedAt': '2026-12-09 10:45:36',
        'sponsorName': 'Zachary Slonim',
        'authorshipMode': 'no-human-author-claimed',
        'humanUnderstanding': 'none',
        'comments': '12 pages.',
        'abstract': 'Let M(n) be the first stretch...',
    },
}).encode('utf-8')

SAMPLE_HEX_SOURCE = json.dumps({
    'source': {
        'entryPoint': 'main.tex',
        'files': [{'path': 'main.tex', 'sizeBytes': 120, 'sha256': 'a' * 64}],
    },
}).encode('utf-8')

SAMPLE_HEX_TEX = b"\\documentclass{amsart}\n\\usepackage{amsmath}\n\\begin{document}\nTheorem 1: M(n) grows quadratically.\n\\end{document}\n"


class LiteratureTests(unittest.IsolatedAsyncioTestCase):
    def test_url_allowlist_and_redirect_blocking(self):
        for ok in (
            'https://export.arxiv.org/api/query?search_query=all:schubert',
            'https://arxiv.org/html/2607.18746v2',
            'https://hexagonmath.org/api/v1/works?q=schubert',
        ):
            self.assertEqual(literature.validate_url(ok), ok)

        for bad in (
            'http://export.arxiv.org/api/query',
            'https://example.com/paper',
            'https://127.0.0.1/secret',
            'https://user:pass@arxiv.org/abs/2607.18746',
            'file:///etc/passwd',
        ):
            with self.assertRaises(ValueError):
                literature.validate_url(bad)

        handler = literature._AllowlistedRedirectHandler()
        req = urllib.request.Request('https://hexagonmath.org/api/v1/works')
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, 'Found', {}, 'https://evil.example/steal')

    def test_offline_search_and_detail_for_arxiv_and_hexagon(self):
        seen_urls = []

        def fake_fetch(url, **_kw):
            literature.validate_url(url)
            seen_urls.append(url)
            if url.startswith('https://export.arxiv.org/api/query'):
                return SAMPLE_ARXIV_ATOM, 'application/atom+xml', False
            if url.startswith('https://arxiv.org/html/2607.18746v2'):
                return b'<html><head><script>evil()</script></head><body><h1>Theorem</h1><p>Stretched polynomiality.</p></body></html>', 'text/html', False
            if url.startswith('https://hexagonmath.org/api/v1/works?'):
                return SAMPLE_HEX_SEARCH, 'application/json', False
            if url == 'https://hexagonmath.org/api/v1/works/2612.00912':
                return SAMPLE_HEX_WORK, 'application/json', False
            if url == 'https://hexagonmath.org/api/v1/works/2612.00912/source':
                return SAMPLE_HEX_SOURCE, 'application/json', False
            if url.startswith('https://hexagonmath.org/api/v1/works/2612.00912v1/source?path=main.tex'):
                return SAMPLE_HEX_TEX, 'text/plain', False
            raise AssertionError(f'Unexpected URL: {url}')

        both = literature.query(words='stretched schubert', source='both', sort_by='newest', limit=3, fetcher=fake_fetch)
        self.assertEqual(both['mode'], 'search')
        self.assertEqual([r['source'] for r in both['results']], ['hexagon', 'arxiv'])
        self.assertEqual(both['results'][0]['authorship_mode'], 'no-human-author-claimed')
        self.assertEqual(both['results'][1]['id'], '2607.18746v2')
        self.assertTrue(any('sortBy=submittedDate' in u for u in seen_urls))
        self.assertIn('untrusted data', both['notice'])

        hex_detail = literature.query(hexagon_id='hexagon:2612.00912v1', include_text=True, fetcher=fake_fetch)
        self.assertEqual(hex_detail['mode'], 'hexagon')
        self.assertTrue(hex_detail['paper']['text_excerpt'].startswith('\\begin{document}'))
        self.assertIn('Theorem 1: M(n) grows quadratically.', hex_detail['paper']['text_excerpt'])
        self.assertNotIn('\\usepackage', hex_detail['paper']['text_excerpt'])

        arx_detail = literature.query(arxiv_id='arXiv:2607.18746v2', include_text=True, fetcher=fake_fetch)
        self.assertEqual(arx_detail['mode'], 'arxiv')
        self.assertIn('Stretched polynomiality.', arx_detail['paper']['text_excerpt'])
        self.assertNotIn('evil()', arx_detail['paper']['text_excerpt'])

        # Partial failure on one source still returns the other source + errors dict.
        def flaky_fetch(url, **_kw):
            if 'arxiv.org' in url:
                raise urllib.error.URLError('offline')
            return fake_fetch(url)

        partial = literature.query(words='schubert', source='both', fetcher=flaky_fetch)
        self.assertEqual([r['source'] for r in partial['results']], ['hexagon'])
        self.assertIn('arxiv', partial['errors'])

        # Invalid identifiers fail closed.
        for bad_id in ('../etc/passwd', '2612.00912/../../secret', 'not-an-id'):
            with self.assertRaises(ValueError):
                literature.query(hexagon_id=bad_id, fetcher=fake_fetch)
            with self.assertRaises(ValueError):
                literature.query(arxiv_id=bad_id, fetcher=fake_fetch)

    async def test_cli_flags_and_runtime_wiring(self):
        with TemporaryDirectory() as tmp, patch.object(cli, 'SESSIONS', Path(tmp) / 'sessions'), \
             patch.object(cli, 'DEFAULTS', Path(tmp) / 'defaults.json'):
            problem = Path(tmp) / 'p.txt'
            problem.write_text('Check Schubert stretched polynomiality.')

            with self.assertRaisesRegex(SystemExit, '--web-literature requires --worker agent'):
                cli.main(['init', 'bad', '--problem', str(problem), '--mode', 'solo', '--web-literature'])

            with redirect_stdout(io.StringIO()):
                self.assertEqual(
                    cli.main(['init', 'litrun', '--problem', str(problem), '--mode', 'swarm', '--calls', '1', '--web-literature']),
                    0,
                )

            db_path = Path(tmp) / 'sessions/litrun/archive.sqlite'
            seen = []

            async def fake_call(req):
                seen.append(req)
                return {
                    'text': json.dumps({'claim': 'ok', 'argument': 'arg'}),
                    'usage': {'totalTokens': 10},
                    'steps': 1,
                    'trace': [],
                    'artifacts': [],
                }

            with closing(archive.connect(db_path)) as db:
                self.assertTrue(archive.config(db)['web_literature'])
                self.assertEqual(await runtime.run(db, fake_call), '')

            self.assertEqual(len(seen), 1)
            self.assertTrue(seen[0]['webLiterature'])
            self.assertIn('literature_search', seen[0]['prompt'])

            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(cli.main(['show', 'litrun', '--overview']), 0)
            self.assertTrue(json.loads(out.getvalue())['web_literature'])

            with redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(['extend', 'litrun', '0', '--no-web-literature']), 0)
            with closing(archive.connect(db_path)) as db:
                self.assertFalse(archive.config(db)['web_literature'])

            # Standalone CLI literature command
            def fake_fetch(url, **_kw):
                if 'hexagonmath.org' in url:
                    return SAMPLE_HEX_SEARCH, 'application/json', False
                return SAMPLE_ARXIV_ATOM, 'application/atom+xml', False

            lit_out = io.StringIO()
            with patch.object(literature, 'default_fetch', side_effect=fake_fetch), redirect_stdout(lit_out):
                self.assertEqual(cli.main(['literature', 'schubert', '--source', 'hexagon', '--limit', '1']), 0)
            self.assertEqual(json.loads(lit_out.getvalue())['results'][0]['id'], '2612.00912v1')


if __name__ == '__main__':
    unittest.main()
