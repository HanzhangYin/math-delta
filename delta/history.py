"""Bounded read-only retrieval from the Schubert registry and its existing FTS index."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3

import schubert_sources


RESEARCH_DIR = 'research/schubert-calculus'
OBJECTIVE = f'{RESEARCH_DIR}/OBJECTIVE.md'
UNKNOWN_REVIEW = 'Unknown review status is not acceptance, clearance, or evidence of novelty.'
LOOKUP_SCOPE = ('Partial archive. Verdicts and corrections are recorded claims, not a proof or approval. '
                + UNKNOWN_REVIEW)


class RegistryError(ValueError):
    """Raised when the configured Schubert registry cannot be read or fails schema checks."""


def _is_str_list(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _check_claim_ref(ref):
    return (isinstance(ref, dict)
            and all(isinstance(ref.get(k), str) for k in ('path', 'sha256', 'claim'))
            and ('section' not in ref or isinstance(ref['section'], str)))


def load_registry(base):
    """Read and validate mechanisms.json at the archive boundary."""
    try:
        raw = read(local(base, f'{RESEARCH_DIR}/mechanisms.json'), 32 << 20)
        registry = json.loads(raw)
    except (OSError, ValueError, RuntimeError) as exc:
        raise RegistryError('Cannot read the configured Schubert registry.') from exc
    if (not isinstance(registry, dict)
            or type(registry.get('schema_version')) is not int
            or registry['schema_version'] != 2
            or not isinstance(registry.get('mechanisms'), list)
            or not isinstance(registry.get('corrections'), list)):
        raise RegistryError('Invalid Schubert registry envelope.')
    for m in registry['mechanisms']:
        if (not isinstance(m, dict)
                or not all(isinstance(m.get(k), str) for k in ('id', 'title', 'verdict'))
                or not all(k not in m or isinstance(m[k], str)
                           for k in ('status', 'policy', 'reviewed_on', 'scope', 'gap', 'next_action'))
                or not all(_is_str_list(m.get(k)) for k in ('aliases', 'operations', 'routes'))
                or ('reusable' in m and not _is_str_list(m['reusable']))
                or not isinstance(m.get('sources'), list)):
            raise RegistryError('Invalid mechanism entry in Schubert registry.')
        for s in m['sources']:
            if (not isinstance(s, dict)
                    or not all(isinstance(s.get(k), str) for k in ('path', 'role', 'sha256'))
                    or ('section' in s and not isinstance(s['section'], str))):
                raise RegistryError('Invalid source entry in Schubert registry.')
    for e in registry['corrections']:
        if (not isinstance(e, dict)
                or not all(isinstance(e.get(k), str) for k in ('id', 'effect', 'summary'))
                or not _is_str_list(e.get('mechanisms'))
                or not _check_claim_ref(e.get('prior'))
                or not _check_claim_ref(e.get('current'))):
            raise RegistryError('Invalid correction entry in Schubert registry.')
    return raw, registry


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


def objective(checkout):
    """Read the canonical launch objective; never substitute historical instructions."""
    try:
        raw = read(local(Path(checkout).resolve(), OBJECTIVE), 4096)
        text = raw.decode('utf-8')
        if not text.strip():
            raise ValueError
    except (OSError, ValueError, RuntimeError):
        return {'path': OBJECTIVE, 'warning': 'Canonical objective unavailable: expected a local, nonempty UTF-8 file of at most 4096 bytes. Do not infer the objective from older notes.'}
    return {'path': OBJECTIVE, 'sha256': hashlib.sha256(raw).hexdigest(), 'markdown': text}


def word_sequence(value):
    return re.findall(r'#?[^\W_]+', value.casefold())


def tokens(value):
    return set(word_sequence(value))


def clipped(value, limit):
    return value if len(value) <= limit else value[:limit] + ' [excerpt; expand before relying]'


def passage(root, ref, terms=None):
    result = {k: ref[k] for k in ('path', 'section', 'sha256') if k in ref}
    if 'section' in result:
        result['section'] = clipped(result['section'], 240)
    try:
        path = local(root, ref['path'])
        raw = read(path, 4 << 20)
        if hashlib.sha256(raw).hexdigest() != ref['sha256']:
            result['warning'] = 'Source fingerprint changed. Passage withheld.'
            return result
        if terms is None:
            return result
        if path.suffix.lower() not in {'.md', '.txt', '.rst', '.tex'}:
            result['notice'] = 'Fingerprint matched; no text excerpt for this file type.'
            return result
        body = raw.decode('utf-8')
        paragraphs = re.finditer(r'\S[^\n]*(?:\n(?!\s*\n)[^\n]+)*', body)
        best = max(paragraphs, key=lambda p: len(terms & tokens(p[0])), default=None)
        if best:
            result.update(start_char=best.start(), quote=best[0][:1100])
            if best.end() - best.start() > 1100:
                result['quote_clipped'] = True
    except (ValueError, OSError, RuntimeError):
        result['warning'] = 'Source unavailable for bounded text retrieval. Passage withheld.'
    return result


def lookup(checkout, query, exclude_origin=None):
    if not checkout:
        return {'error': 'No Schubert archive configured.'}
    words = query.get('words')
    evidence = query.get('evidence', False)
    if not isinstance(words, str) or not 1 <= len(words.strip()) <= 256 or type(evidence) is not bool:
        return {'error': 'Supply 1..256 characters in words and an optional boolean evidence.'}
    words = words.strip()
    terms = tokens(words) - set('a an the have we already tried this that argument what is has been under which '
                               'can could i you do does did how whether to of by on for from in and or as use '
                               'should would check investigate review assess explain summarize'.split())
    try:
        base = Path(checkout).resolve()
    except (OSError, RuntimeError):
        return {'error': 'Cannot read the configured Schubert registry or its schema. ' + UNKNOWN_REVIEW}
    result = schubert_sources.resolve(base, words)
    if result is not None:
        return dict(result, lookup_scope=LOOKUP_SCOPE)
    if not terms:
        return {'error': 'Supply a mechanism, source name, or mathematical terms.'}
    root = base / RESEARCH_DIR
    try:
        raw, registry = load_registry(base)
    except RegistryError:
        return {'error': 'Cannot read the configured Schubert registry or its schema. ' + UNKNOWN_REVIEW}
    result = {'registry_sha256': hashlib.sha256(raw).hexdigest(), 'mechanisms': [], 'documents': [],
              'scope': LOOKUP_SCOPE, 'match_kind': 'fuzzy candidates, not source-version identification'}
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

    folded = words.casefold()
    query_phrase = ' ' + ' '.join(word_sequence(words)) + ' '

    def relevance(fields):
        return max((len(terms & tokens(v)) / len(terms) + 2 * (v.casefold() == folded)
                    for v in fields), default=0)

    def name_score(fields):
        best = relevance(fields)
        for name in fields:
            phrase = word_sequence(name)
            if len(phrase) > 1 and ' ' + ' '.join(phrase) + ' ' in query_phrase:
                best = max(best, 3 + len(phrase) / len(query_phrase))
        return best

    summaries = {}
    if (root / 'archive_current.json').exists():
        try:
            payload = json.loads(read(local(root, 'archive_current.json'), 4 << 20))
            if payload['schema_version'] != 1 or not isinstance(payload['entries'], dict):
                raise ValueError
            summaries = payload['entries']
        except (ValueError, OSError, KeyError, TypeError, RuntimeError):
            result['summary_warning'] = 'Curated current cards unavailable. Showing registry fields.'
    ranked = []
    for m in registry['mechanisms']:
        edges = [e for e in registry['corrections'] if m['id'] in e['mechanisms']]
        sources = [s for s in m['sources'] if s['role'] != 'evidence']
        # A registered phrase in the question is stronger than incidental matches in long claims or indexed documents.
        score = max(name_score([m['id'], m['title'], *m['aliases'], *m['operations']]), relevance(m['routes']))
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
        hit = mechanism(root, m, sources, edges, summaries.get(m['id']), terms, paths, relevance, evidence)
        if edges:
            try:
                follow_corrections(hit, registry['corrections'], edges, root, terms)
            except RegistryError:
                return {'error': 'Cannot read the configured Schubert registry or its schema. ' + UNKNOWN_REVIEW}
        result['mechanisms'].append(hit)
    displayed_edges = {m['correction']['id'] for m in result['mechanisms'] if 'correction' in m}
    displayed_entries = {m['id'] for m in result['mechanisms']}
    for doc in result['documents']:
        annotate_document(doc, registry, displayed_entries, displayed_edges)
    return result


def annotate_document(doc, registry, displayed_entries, displayed_edges):
    edges = {}
    entries = {}
    for edge in registry['corrections']:
        for side in ('prior', 'current'):
            if edge[side]['path'] == doc['path']:
                edges.setdefault(edge['id'], set()).add(edge[side]['sha256'])
    for entry in registry['mechanisms']:
        for ref in entry['sources']:
            if ref['path'] == doc['path']:
                entries.setdefault(entry['id'], set()).add(ref['sha256'])
    linked = bool(edges or entries)
    doc.update(linked_corrections=list(edges)[:5], linked_correction_count=len(edges),
               linked_mechanisms=list(entries)[:5], linked_mechanism_count=len(entries),
               review_status='registry-linked; consult scoped records' if linked else 'unknown')
    if any(hashes != {doc['sha256']} for by_id in (edges, entries) for hashes in by_id.values()):
        doc['warning'] = 'Indexed version differs from a registered fingerprint. Passage withheld.'
    if edges.keys() - displayed_edges or entries.keys() - displayed_entries:
        doc['notice'] = 'Search a linked correction or mechanism ID before using this passage.'
    if 'warning' in doc or 'notice' in doc:
        doc.pop('quote', None)
        doc.pop('quote_clipped', None)


def correction_record(root, edge, terms):
    correction = {k: clipped(edge[k], 700) for k in ('id', 'effect', 'summary')}
    for side in ('current', 'prior'):
        ref = edge[side]
        correction[side] = dict(passage(root, ref, terms | tokens(ref['claim'])), claim=clipped(ref['claim'], 700))
    return correction


def follow_corrections(hit, all_edges, direct, root, terms):
    # Match the archive's claim identity, not just its filename or mechanism ID.
    def node(ref):
        return ref['path'], ref.get('section', ''), ref['claim']

    outgoing = {}
    for edge in all_edges:
        outgoing.setdefault(node(edge['prior']), []).append(edge)

    def closure(seeds):
        visited, terminal = {}, []
        stack = list(reversed(seeds))
        while stack:
            edge = stack.pop()
            if edge['id'] in visited:
                continue
            visited[edge['id']] = edge
            children = outgoing.get(node(edge['current']), [])
            if children:
                stack.extend(reversed(children))
            else:
                terminal.append(edge)
        return visited, terminal

    reachable, _ = closure(direct)
    hit['correction_count'] = len(reachable)
    matched = direct[0]
    if node(matched['current']) not in outgoing:
        return
    _, terminal = closure([matched])
    if not terminal:
        raise RegistryError('Invalid claim correction chain')
    hit['matched_earlier_correction'] = matched['id']
    hit['terminal_correction_count'] = len(terminal)
    hit['terminal_correction_ids'] = [e['id'] for e in terminal[:5]]
    hit['chain_notice'] = 'The matching correction was itself corrected. Check every terminal claim before relying.'
    hit['correction'] = correction_record(root, terminal[0], terms)


def mechanism(root, entry, sources, edges, summary, terms, paths, relevance, evidence):
    hit = {k: clipped(entry.get(k, 'unknown'), 240) for k in ('id', 'title', 'status', 'policy', 'reviewed_on')}
    fields = entry
    current_fields = ('scope', 'verdict', 'gap', 'next_action')
    if summary is not None:
        encoded = json.dumps(entry, sort_keys=True, ensure_ascii=False).encode()
        if (isinstance(summary, dict) and summary.get('registry_sha256') == hashlib.sha256(encoded).hexdigest()
                and all(isinstance(summary.get(k), str) and summary[k].strip() for k in current_fields)):
            fields = summary
        else:
            hit['summary_warning'] = 'Current card is stale or invalid. Showing registry fields.'
    hit.update({k: clipped(fields.get(k, 'unknown'), 600) for k in current_fields})
    reusable = entry.get('reusable', [])
    hit.update(reusable=[clipped(value, 300) for value in reusable[:3]], reusable_count=len(reusable))
    correction_sources = [ref for ref in sources if ref['role'] == 'correction']
    hit.update(correction_count=len(edges), correction_source_count=len(correction_sources),
               correction_sources=[passage(root, ref) for ref in correction_sources[:2]])
    if edges:
        hit['correction'] = correction_record(root, edges[0], terms)
    elif sources:
        ref = max(sources, key=lambda s: (s['path'] in paths, relevance([s['path']]), s['role'] == 'primary'))
        hit['source'] = passage(root, ref, terms | tokens(entry['verdict'][:500]))
    if evidence:
        refs = [ref for ref in entry['sources'] if ref['role'] == 'evidence']
        hit.update(evidence=[{k: ref[k] for k in ('path', 'sha256', 'section') if k in ref} for ref in refs[:5]],
                   evidence_count=len(refs), evidence_notice='Registered artifact pointers only; not opened or verified.')
    return hit
