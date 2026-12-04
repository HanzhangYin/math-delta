"""Bounded read-only retrieval from the Schubert registry and its existing FTS index."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3


def local(root, relative):
    path = root / relative
    if Path(relative).is_absolute() or not path.is_relative_to(root) or path.resolve() != path or not path.is_file():
        raise ValueError('Archive source missing or outside the configured tree.')
    return path


def read(path, limit):
    with path.open('rb') as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('Archive file exceeds the local read limit.')
    return raw


def tokens(value):
    return set(re.findall(r'#?[^\W_]+', value.casefold()))


def clipped(value, limit):
    return value if len(value) <= limit else value[:limit] + ' [excerpt]'


def passage(root, ref, terms):
    result = {k: ref[k] for k in ('path', 'section', 'sha256') if k in ref}
    try:
        path = local(root, ref['path'])
        if path.suffix.lower() not in {'.md', '.txt', '.rst', '.tex'}:
            raise ValueError
        raw = read(path, 4 << 20)
        digest = hashlib.sha256(raw).hexdigest()
        if digest != ref['sha256']:
            result['warning'] = 'Source fingerprint changed. Passage withheld.'
            return result
        body = raw.decode('utf-8')
        paragraphs = re.finditer(r'\S[^\n]*(?:\n(?!\s*\n)[^\n]+)*', body)
        best = max(paragraphs, key=lambda p: len(terms & tokens(p[0])), default=None)
        if best:
            result.update(start_char=best.start(), quote=best[0][:1100])
    except (ValueError, OSError):
        result['warning'] = 'Source unavailable for bounded text retrieval.'
    return result


def lookup(checkout, query, exclude_origin=None):
    if not checkout:
        return {'error': 'No Schubert archive configured.'}
    words = query.get('words')
    evidence = query.get('evidence', False)
    if not isinstance(words, str) or not 1 <= len(words.strip()) <= 256 or type(evidence) is not bool:
        return {'error': 'Supply 1..256 characters in words and an optional boolean evidence.'}
    terms = tokens(words) - set('a an the have we already tried this that argument what is has been under which'.split())
    if not terms:
        return {'error': 'Supply a mechanism, source name, or mathematical terms.'}
    try:
        base = Path(checkout).resolve()
        root = base / 'research/schubert-calculus'
        raw = read(local(base, 'research/schubert-calculus/mechanisms.json'), 32 << 20)
        registry = json.loads(raw)
        if registry['schema_version'] != 2:
            raise ValueError
        result = {'registry_sha256': hashlib.sha256(raw).hexdigest(), 'mechanisms': [], 'documents': [],
                  'scope': 'Partial archive. Verdicts and corrections are recorded claims. Missing matches have unknown status.'}
        from findings import search
        try:
            result['exploration_notes'] = search(base, terms, exclude_origin, evidence)
        except (OSError, ValueError, sqlite3.Error):
            result['findings_warning'] = 'Live exploration notes unavailable.'
        paths = set()
        try:
            index = local(base, 'build/archive-search.sqlite3')
            with closing(sqlite3.connect(index.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
                rows = db.execute('SELECT t.path,d.sha256 FROM text_search AS t JOIN docs AS d ON d.path=t.path '
                                  'WHERE text_search MATCH ? ORDER BY rank LIMIT 2',
                                  (' AND '.join('"' + t + '"' for t in sorted(terms)),))
                for path, digest in rows:
                    paths.add(path)
                    result['documents'].append(passage(root, dict(path=path, sha256=digest), terms))
        except (OSError, sqlite3.Error, ValueError):
            result['index_warning'] = 'Full-text index unavailable. Registry search only.'

        def relevance(fields):
            return max((len(terms & tokens(v)) / len(terms) + 2 * (v.casefold() == words.strip().casefold())
                        for v in fields), default=0)

        summaries = {}
        if (root / 'archive_current.json').exists():
            payload = read(local(root, 'archive_current.json'), 4 << 20)
            summaries = json.loads(payload)['entries']
        ranked = []
        for m in registry['mechanisms']:
            edges = [e for e in registry['corrections'] if m['id'] in e['mechanisms']]
            sources = [s for s in m['sources'] if s['role'] != 'evidence']
            score = relevance([m['id'], m['title'], *m['aliases'], *m['routes'], *m['operations']])
            for ref in sources:
                score = max(score, relevance([ref['path'], Path(ref['path']).name]), 0.8 * (ref['path'] in paths))
            def edge_score(e):
                refs = [e['prior']['path'], e['current']['path']]
                return max(relevance([e['id'], *refs, *(Path(p).name for p in refs),
                                      e['prior']['claim'], e['current']['claim']]), 0.9 * bool(paths.intersection(refs)))
            edges.sort(key=edge_score, reverse=True)
            if edges:
                score = max(score, edge_score(edges[0]))
            if score:
                ranked.append((score, m, sources, edges))
        ranked.sort(key=lambda row: -row[0])
        for score, m, sources, edges in ranked[:2]:
            if score < ranked[0][0] * 0.65:
                break
            hit = {k: clipped(m[k], 1100) for k in ('id', 'title', 'status', 'scope', 'verdict', 'gap')}
            if m['id'] in summaries:
                summary = summaries[m['id']]
                encoded = json.dumps(m, sort_keys=True, ensure_ascii=False).encode()
                if summary['registry_sha256'] == hashlib.sha256(encoded).hexdigest():
                    hit.update({k: clipped(summary[k], 1100) for k in ('scope', 'verdict', 'gap')})
                else:
                    hit['summary_warning'] = 'Current card is stale. Showing registry fields.'
            hit['correction_count'] = len(edges)
            if edges:
                edge = edges[0]
                correction = {k: clipped(edge[k], 900) for k in ('id', 'effect', 'summary')}
                for side in ('prior', 'current'):
                    ref = edge[side]
                    correction[side] = dict(passage(root, ref, terms | tokens(ref['claim'])), claim=clipped(ref['claim'], 900))
                hit['correction'] = correction
            elif sources:
                ref = max(sources, key=lambda s: (s['path'] in paths, relevance([s['path']]), s['role'] == 'primary'))
                hit['source'] = passage(root, ref, terms | tokens(m['verdict'][:500]))
            if evidence:
                hit['evidence'] = [{k: s[k] for k in ('path', 'sha256', 'section') if k in s}
                                   for s in m['sources'] if s['role'] == 'evidence'][:5]
            result['mechanisms'].append(hit)
        displayed = {m['correction']['id'] for m in result['mechanisms'] if 'correction' in m}
        for doc in result['documents']:
            linked = [e['id'] for e in registry['corrections']
                      if doc['path'] in (e['prior']['path'], e['current']['path'])]
            doc['linked_corrections'] = linked[:5]
            doc['linked_correction_count'] = len(linked)
            if set(linked) - displayed:
                doc.pop('quote', None)
                doc['notice'] = 'Search a linked correction ID before using this passage.'
        return result
    except (ValueError, OSError, KeyError, TypeError, AttributeError):
        return {'error': 'Cannot read the configured Schubert registry or its schema.'}
