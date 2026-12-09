"""Resolve exact source citations from bounded JSON and fingerprinted artifacts.

Delta ships this decoder in its own checkout; archive checkouts supply only data.
The catalog describes a selection of statements, not proof verdicts or arXiv latest.
Paths are relative to the research directory. A SHA-256 is an expected pin,
not a verified fingerprint unless its accompanying state is `verified`.
"""

from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import stat


ARCHIVE = Path('research/schubert-calculus')
CATALOG = 'source_versions.json'
JSON_LIMIT = 32 << 10
ARTIFACT_LIMIT = 4 << 20
ARXIV = re.compile(
    r'(?<![\w.])(?:arxiv:\s*|https://(?:www\.)?arxiv\.org/(?:abs|pdf|src|html)/)?'
    r'([0-9]{4}\.[0-9]{4,5}|[a-z][a-z.-]+/[0-9]{7})(?:\s*(?:v\s*|version\s+)([0-9]+))?'
    r'(?![\w]|\.[0-9]|\s+(?:v\s*|version\s+)[0-9])', re.I
)
LABEL = re.compile(r'(?<!\w)(theorem|corollary|lemma|proposition|remark)\s+([0-9]+(?:\.[0-9]+)+)(?!\w|\.[0-9])', re.I)
FORMAT = 'schubert-source-resolution-v1'


class ReadLimitExceeded(ValueError):
    """The file did not fit the requested byte bound."""


def resolve(checkout, words):
    """Return None for unrelated searches; otherwise return one bounded lookup record."""
    if not isinstance(words, str) or not 1 <= len(words) <= 256:
        return None
    query = ' '.join(words.casefold().split())
    arxiv = {f'{ident}v{number}' if number else ident for ident, number in ARXIV.findall(query)}
    labels = {f'{kind.title()} {number}' for kind, number in LABEL.findall(query)}
    try:
        base = Path(checkout).resolve(strict=True)
        catalog = load_catalog(base)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        if arxiv or LABEL.fullmatch(query) or re.fullmatch(r'r[0-9]+(?: .+)?', query):
            return result('unavailable', 'The source version catalog is unavailable or invalid.')
        return None

    versions = catalog['versions']
    named_work = any(mentions(query, alias) for alias in catalog['work_aliases'])
    # Never resolve an absent draft/version via a label that belongs to a different one.
    if labels or named_work or re.fullmatch(r'[rv][0-9]+', query):
        qualifiers = set(re.findall(r'\b[rv][0-9]+\b', query))
        known = {a.casefold() for v in versions for a in (v['id'], *v['aliases'])}
        if qualifiers - known:
            return result('unknown', 'A requested draft or version is not cataloged.')
    selectors = dict.fromkeys(arxiv, False)
    selected = []
    for version in versions:
        version_id = version['id'].casefold().removeprefix('arxiv:')
        ids = {version_id, version_id.partition('v')[0]} if version['id'].startswith('arXiv:') else set()
        for match in ids & arxiv:
            selectors[match] = True
        if ids & arxiv or named(version, query, bool(labels or named_work)):
            selected.append(version)
    if not all(selectors.values()):
        return result('unknown', 'No exact archive entry for a requested arXiv ID or version.')
    if not selected and not named_work and not any(labels & v['statements'].keys() for v in versions):
        if LABEL.fullmatch(query):
            return result('unknown', 'No exact statement label matched the source catalog.')
        return None

    pool = selected or versions
    hits = [v for v in pool if not labels or labels & v['statements'].keys()]
    if labels - {label for v in hits for label in v['statements']} or (selected and len(hits) != len(selected)):
        return result('unknown', 'A requested statement label is not cataloged for the requested version(s).')
    candidates = [candidate(base, v, labels) for v in hits]
    if len(candidates) > 1:
        return result('ambiguous', 'More than one cataloged version matches. Specify an exact version.', candidates)
    if candidates[0]['artifact_state'] != 'verified':
        return result('unverified', 'The catalog entry is exact, but its artifact binding could not be verified.', candidates)
    return result('resolved', 'Exact local archive match, not an arXiv latest-version lookup or proof acceptance.', candidates)


def result(state, notice, candidates=()):
    record = {'format': FORMAT, 'state': state, 'notice': notice, 'candidates': list(candidates)}
    if len(json.dumps(record)) > JSON_LIMIT:
        return result('unavailable', 'The source resolution record exceeds the output limit.')
    return record


def mentions(query, name):
    return re.search(r'(?<!\w)' + re.escape(name.casefold()) + r'(?!\w)', query)


def named(version, query, has_context):
    basename = re.sub(r'\.(?:pdf|tar\.gz|provenance\.json|md)$', '', query.rsplit('/', 1)[-1])
    for alias in (version['id'], version['title'], *version['aliases']):
        alias = alias.casefold()
        if (query == alias or ('_' in alias and basename == alias)
                or (has_context and mentions(query, alias))):
            return True
    return False


def load_catalog(base):
    catalog = json.loads(read(base, CATALOG, JSON_LIMIT))
    versions = catalog['versions']
    if catalog['schema_version'] != 1 or not isinstance(versions, list) or not 1 <= len(versions) <= 4:
        raise ValueError('Invalid source catalog')
    for alias in bounded_list(catalog['work_aliases'], 8):
        text(alias, 180)
    seen = set()
    for v in versions:
        version_id = text(v['id'], 64)
        if not re.fullmatch(r'arXiv:[0-9]{4}\.[0-9]{4,5}v[1-9][0-9]*|R[1-9][0-9]*', version_id) or version_id in seen:
            raise ValueError('Invalid or repeated source version')
        seen.add(version_id)
        text(v['title'], 180)
        for alias in bounded_list(v['aliases'], 8):
            text(alias, 180)
        if version_id.startswith('arXiv:'):
            ref(v['provenance'], '.provenance.json')
            if 'pdf' in v:
                raise ValueError('arXiv artifacts must come from provenance')
        else:
            artifact_ref(v['pdf'], '.pdf')
        statements = v['statements']
        if not isinstance(statements, dict) or not 1 <= len(statements) <= 16:
            raise ValueError('Invalid statements')
        for label, summary in statements.items():
            if not LABEL.fullmatch(text(label, 64)) or label != label.title():
                raise ValueError('Invalid statement label')
            text(summary, 400)
        for link in bounded_list(v['review_links'], 4):
            ref(link, '.md')
            text(link['scope'], 400)
            if link['relation'] not in ('import_note', 'citation_only', 'related_work_review'):
                raise ValueError('Invalid review relation')
    return catalog


def candidate(base, version, labels):
    version_id = version['id']
    info = {'version': version_id, 'title': version['title'], 'artifacts': [], 'statements': [
        {'label': label, 'as_stated': summary}
        for label, summary in version['statements'].items() if not labels or label in labels
    ]}
    review = {'status': 'unverified', 'links': []}
    info['review'] = review
    if 'provenance' in version:
        ident = version_id.removeprefix('arXiv:')
        info['url'] = f'https://arxiv.org/abs/{ident}'
        pin = version['provenance']
        provenance = {k: pin[k] for k in ('path', 'sha256')}
        info['provenance'] = provenance
        provenance['state'], raw = verified(base, pin, JSON_LIMIT)
        rows = {}
        if raw is not None:
            try:
                rows = arxiv_rows(raw, ident)
            except (ValueError, TypeError, KeyError, RecursionError):
                provenance['state'] = 'invalid'
    else:
        rows = {'pdf': version['pdf']}

    for kind, row in rows.items():
        state, _ = verified(base, row, row['size_bytes'], exact_size=True)
        artifact = {k: row[k] for k in ('path', 'sha256', 'size_bytes')}
        if 'url' in row:
            artifact['url'] = row['url']
        info['artifacts'].append(dict(artifact, kind=kind, state=state))
    if not rows or any(a['state'] != 'verified' for a in info['artifacts']):
        info['artifact_state'] = 'unverified'
        return info

    info['artifact_state'] = 'verified'
    pdf_sha = rows['pdf']['sha256']
    review.update(status='unknown', artifact_sha256=pdf_sha,
                  notice='No independent acceptance of this exact artifact is recorded in the catalog.')
    anchor = version['provenance']['path'] if 'provenance' in version else pdf_sha
    for link in version['review_links']:
        state, raw = verified(base, link, ARTIFACT_LIMIT)
        if raw is not None and anchor.encode() not in raw:
            state = 'unbound'
        item = {k: link[k] for k in ('path', 'sha256')}
        if state == 'verified':
            item.update(relation=link['relation'], scope=link['scope'])
        review['links'].append(dict(item, state=state))
    return info


def arxiv_rows(raw, ident):
    provenance = json.loads(raw)
    if provenance['arxiv_id'] != ident or provenance['source'] != f'https://arxiv.org/abs/{ident}':
        raise ValueError('Provenance identifies a different version')
    rows = {}
    for kind, endpoint, suffix in (('pdf', 'pdf', '.pdf'), ('source_tar_gz', 'src', '.tar.gz')):
        row = provenance['artifacts'][kind]
        filename = row['filename']
        if not isinstance(filename, str) or '/' in filename or '\\' in filename:
            raise ValueError('Expected a provenance basename')
        url = f'https://arxiv.org/{endpoint}/{ident}'
        if row['url'] != url:
            raise ValueError('Provenance artifact is not versioned')
        rows[kind] = {'path': 'imports/' + filename, 'sha256': row['sha256'], 'size_bytes': row['size_bytes'], 'url': url}
        artifact_ref(rows[kind], suffix)
    return rows


def verified(base, pin, limit, *, exact_size=False):
    try:
        raw = read(base, pin['path'], limit)
    except ReadLimitExceeded:
        return ('mismatch' if exact_size else 'unavailable'), None
    except (OSError, ValueError):
        return 'unavailable', None
    if (exact_size and len(raw) != limit) or hashlib.sha256(raw).hexdigest() != pin['sha256']:
        return 'mismatch', None
    return 'verified', raw


def text(value, limit):
    if not isinstance(value, str) or not 1 <= len(value) <= limit or not value.isprintable():
        raise ValueError('Invalid catalog text')
    return value


def bounded_list(value, limit):
    if not isinstance(value, list) or len(value) > limit:
        raise ValueError('Invalid catalog list')
    return value


def ref(row, suffix):
    path = row['path']
    if not relative(path) or not path.endswith(suffix) or not re.fullmatch(r'[0-9a-f]{64}', row['sha256']):
        raise ValueError('Invalid fingerprint reference')


def artifact_ref(row, suffix):
    ref(row, suffix)
    size = row['size_bytes']
    if not row['path'].startswith('imports/') or type(size) is not int or not 1 <= size <= ARTIFACT_LIMIT:
        raise ValueError('Invalid artifact reference')


def relative(value):
    return (isinstance(value, str) and len(value) <= 240
            and re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*){0,10}', value))


def read(base, relative_path, limit):
    if not relative(relative_path):
        raise ValueError('Invalid relative archive path')
    parts = (ARCHIVE / relative_path).parts
    # Walk from the checkout descriptor without following symlinks, including
    # on a concurrent replacement. O_NONBLOCK refuses to wait on a FIFO.
    with ExitStack() as stack:
        if os.open in os.supports_dir_fd and hasattr(os, 'O_NOFOLLOW'):
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
            directory = os.open(base, flags)
            stack.callback(os.close, directory)
            for part in parts[:-1]:
                directory = os.open(part, flags, dir_fd=directory)
                stack.callback(os.close, directory)
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        else:
            path = base.joinpath(*parts)
            if path.resolve(strict=True) != path or not path.is_file():
                raise ValueError('Archive file is not a regular contained file')
            fd = os.open(path, os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NONBLOCK', 0))
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('Archive file is not a regular file')
        if info.st_size > limit:
            raise ReadLimitExceeded('Archive file exceeds read bound')
        # Read one extra byte to detect growth after the size check.
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ReadLimitExceeded('Archive file exceeds read bound')
        return raw
