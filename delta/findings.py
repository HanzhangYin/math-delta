"""Publish committed research notes to the connected archive and search them live."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import stat

import archive


def location(checkout):
    from history import local
    base = Path(checkout).resolve()
    root = local(base, 'research/schubert-calculus/mechanisms.json').parent
    path = root / 'delta-findings' / 'findings.sqlite'
    if path.resolve() != path:
        raise ValueError('Linked findings store is outside its archive location.')
    for suffix in ('', '-journal', '-wal', '-shm'):
        candidate = Path(str(path) + suffix)
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('Invalid findings store file.')
    return path


def publish(session_db, config, attempt=None):
    """Replay all completed notes on resume, or just the newly committed note."""
    path = location(config['schubert_archive'])
    path.parent.mkdir(mode=0o700, exist_ok=True)
    rows = 'SELECT id, lane, ended, card, checks FROM attempts WHERE state = \'done\''
    params = ()
    if attempt is not None:
        rows += ' AND id = ?'
        params = (attempt,)
    with closing(sqlite3.connect(path, timeout=3)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS notes (origin TEXT, attempt INTEGER, record TEXT NOT NULL, '
                   'PRIMARY KEY(origin, attempt))')
        db.execute('CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(direction, claim, argument)')
        for row in session_db.execute(rows, params):
            card = json.loads(row['card'])
            if card['kind'] == 'unstructured':
                continue
            checks = json.loads(row['checks'])
            record = dict(origin=config['publication_id'], session=config['session'], attempt=row['id'],
                          lane=row['lane'], ended=row['ended'], model=config['model'], lab=config['lab'],
                          problem_sha256=hashlib.sha256(config['problem'].encode()).hexdigest(),
                          status='unreviewed', checks={k: checks[k] for k in
                          ('experiment', 'certificate', 'retained_upper', 'agent') if k in checks},
                          **{k: card[k] for k in ('kind', 'direction', 'claim', 'argument', 'next', 'used')})
            if 'certificate' in card:
                record['certificate'] = card['certificate']
            if 'experiment' in checks and 'query' in card:
                record['query'] = card['query']
            serialized = archive.pack(record)
            key = (config['publication_id'], row['id'])
            insert = db.execute('INSERT INTO notes VALUES(?,?,?) ON CONFLICT(origin,attempt) DO NOTHING',
                                (*key, serialized))
            if insert.rowcount:
                db.execute('INSERT INTO search(rowid,direction,claim,argument) VALUES(?,?,?,?)',
                           (insert.lastrowid, card['direction'], card['claim'], card['argument']))
            elif db.execute('SELECT record FROM notes WHERE origin=? AND attempt=?', key).fetchone()[0] != serialized:
                raise ValueError('Published attempt conflicts with existing record.')


def search(checkout, terms, exclude_origin, evidence):
    path = location(checkout)
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        query = ' AND '.join('"' + t + '"' for t in sorted(terms))
        rows = db.execute('SELECT record FROM search JOIN notes ON notes.rowid=search.rowid '
                          'WHERE search MATCH ? AND origin != ? ORDER BY rank, notes.rowid DESC LIMIT 3',
                          (query, exclude_origin or ''))
        hits = []
        for record, in rows:
            data = json.loads(record)
            if not evidence:
                data.pop('certificate', None)
                data.pop('query', None)
            data['record_sha256'] = hashlib.sha256(record.encode()).hexdigest()
            data['argument_excerpt'] = data.pop('argument')[:1000]
            hits.append(data)
        return hits
