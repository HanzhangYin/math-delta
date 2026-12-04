"""Search local, operator-selected reference text. No network or model-written paths."""
import hashlib
import re


def snapshot(path):
    if path.suffix.lower() not in ('.md', '.txt') or not path.is_file():
        raise ValueError('Each --source must name a regular UTF-8 .txt or .md file.')
    with path.open('rb') as f:
        raw = f.read(65537)
    if not raw.strip() or len(raw) > 65536:
        raise ValueError('Each source must contain 1..65536 bytes.')
    return {'name': path.name[:120], 'sha256': hashlib.sha256(raw).hexdigest(), 'text': raw.decode('utf-8')}


def lookup(sources, query):
    words = query.get('words')
    if not isinstance(words, str) or not 1 <= len(words) <= 256:
        return {'error': 'Use a words string of 1..256 characters.'}
    wanted = set(re.findall(r'\w+', words.casefold()))
    hits = []
    for src in sources:
        text = src['text']
        # Bounded overlapping character windows. Offsets refer to the UTF-8-decoded snapshot.
        for offset in range(0, len(text), 700):
            piece = text[offset:offset+900]
            matches = len(wanted.intersection(re.findall(r'\w+', piece.casefold())))
            if matches:
                hits.append((matches, src['name'], offset, src['sha256'], piece))
    hits.sort(key=lambda h: (-h[0], h[1], h[2]))
    return {'scope': 'Exact excerpt from supplied text; not independent proof or bibliographic verification.',
            'hits': [dict(source=name, start_char=offset, sha256=digest, quote=piece)
                     for _, name, offset, digest, piece in hits[:2]]}
