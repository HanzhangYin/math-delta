"""Read-only session-local findings ledger and keyword search over archive.sqlite."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import sys
from urllib.parse import quote

VALID_STATUSES = ('all', 'audited', 'refuted', 'unverified', 'with_artifacts')


def _open_readonly(path: Path):
    p = Path(path)
    if p.is_symlink() or not p.is_file():
        raise ValueError('Session database must be a regular non-symlink file.')
    real = p.resolve()
    uri = f'file:{quote(str(real))}?mode=ro'
    db = sqlite3.connect(uri, uri=True, timeout=5.0)
    db.row_factory = sqlite3.Row
    return db


def _board_counts(db):
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='questions'").fetchone()
    if not exists:
        return dict(open_questions=0, audit_pending=0, open_audits=[], open_items=[])
    cols = {row[1] for row in db.execute('PRAGMA table_info(questions)')}
    has_audit = 'needs_audit' in cols
    if has_audit:
        rows = [dict(r) for r in db.execute(
            'SELECT q.origin, q.question, q.latest_result, q.needs_audit, q.audit_target, q.branch_depth, '
            'COALESCE(a.lane, -1) AS lane '
            'FROM questions q LEFT JOIN attempts a ON a.id=q.origin WHERE q.closed=0 ORDER BY q.origin DESC'
        )]
    else:
        rows = [dict(r, needs_audit=0, audit_target=None, branch_depth=0) for r in db.execute(
            'SELECT q.origin, q.question, q.latest_result, COALESCE(a.lane, -1) AS lane '
            'FROM questions q LEFT JOIN attempts a ON a.id=q.origin WHERE q.closed=0 ORDER BY q.origin DESC'
        )]
    audits = [
        dict(origin=r['origin'], audit_target=r['audit_target'], lane=r['lane'], question=r['question'][:240])
        for r in rows if r['needs_audit']
    ]
    opens = [
        dict(origin=r['origin'], lane=r['lane'], branch_depth=r['branch_depth'], question=r['question'][:240])
        for r in rows if not r['needs_audit']
    ]
    return dict(
        open_questions=len(opens),
        audit_pending=len(audits),
        open_audits=audits[:6],
        open_items=opens[:6],
    )


def _parse_done_attempts(db):
    items = []
    for r in db.execute("SELECT id, lane, card, checks FROM attempts WHERE state='done' ORDER BY id"):
        try:
            card = json.loads(r['card']) if r['card'] else {}
            checks = json.loads(r['checks']) if r['checks'] else {}
        except ValueError:
            continue
        agent = checks.get('agent') if isinstance(checks, dict) else None
        artifacts = []
        passing_runs = 0
        run_summaries = []
        if isinstance(agent, dict):
            for a in (agent.get('artifacts') or [])[:8]:
                if isinstance(a, dict) and isinstance(a.get('path'), str):
                    artifacts.append(a['path'])
            for run in (agent.get('runs') or [])[:8]:
                if isinstance(run, dict):
                    if run.get('exit_code') == 0 and not run.get('timed_out'):
                        passing_runs += 1
                    run_summaries.append(dict(
                        path=str(run.get('path', ''))[:160],
                        exit_code=run.get('exit_code'),
                        timed_out=bool(run.get('timed_out')),
                        stdout=str(run.get('stdout', ''))[:500],
                    ))
        items.append(dict(
            id=r['id'],
            lane=r['lane'],
            kind=str(card.get('kind', 'observation')),
            direction=str(card.get('direction', ''))[:160],
            claim=str(card.get('claim', '')),
            argument=str(card.get('argument', '')),
            next=str(card.get('next', '')),
            propose=str(card.get('propose', '')) if isinstance(card.get('propose'), str) else '',
            outcome=card.get('outcome'),
            audit_pending=bool(card.get('audit_pending')),
            worked_on=card.get('worked_on'),
            used=card.get('used') if isinstance(card.get('used'), list) else [],
            artifacts=artifacts,
            passing_runs=passing_runs,
            runs=run_summaries,
            checks_keys=sorted(checks.keys()) if isinstance(checks, dict) else [],
        ))
    return items


def ledger_summary(db):
    """Return lightweight session counts for a single-line prompt cue."""
    done = _parse_done_attempts(db)
    board = _board_counts(db)
    return dict(
        total_done=len(done),
        audited=sum(1 for x in done if x['outcome'] == 'audited'),
        refuted=sum(1 for x in done if x['outcome'] == 'refuted'),
        unverified=sum(1 for x in done if x['audit_pending'] or x['outcome'] == 'unverified'),
        with_artifacts=sum(1 for x in done if x['artifacts']),
        audit_pending=board['audit_pending'],
        open_questions=board['open_questions'],
    )


def _snippet(text, tokens, max_len=800):
    if not text:
        return ''
    if len(text) <= max_len:
        return text
    if tokens:
        lower = text.casefold()
        positions = [lower.find(tok) for tok in tokens]
        hits = [pos for pos in positions if pos >= 0]
        if hits:
            start = max(0, min(hits) - 180)
            end = min(len(text), start + max_len)
            prefix = '...' if start > 0 else ''
            suffix = '...' if end < len(text) else ''
            return prefix + text[start:end] + suffix
    return text[:max_len] + '...'


def _compact_entry(item, tokens=()):
    entry = dict(
        id=item['id'],
        lane=item['lane'],
        kind=item['kind'],
        direction=item['direction'],
        claim=item['claim'][:500],
        argument_snippet=_snippet(item['argument'], tokens, 800),
        next=item['next'][:300],
        artifacts=item['artifacts'],
        passing_runs=item['passing_runs'],
    )
    if item['outcome'] is not None:
        entry['outcome'] = item['outcome']
    if item['audit_pending']:
        entry['audit_pending'] = True
    if item['worked_on'] is not None:
        entry['worked_on'] = item['worked_on']
    return entry


def _latest_synthesis(db):
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='syntheses'").fetchone()
    if not exists:
        return None
    row = db.execute(
        'SELECT id, at_attempt, summary, priorities, pruned FROM syntheses ORDER BY id DESC LIMIT 1'
    ).fetchone()
    if not row:
        return None
    try:
        priorities = json.loads(row['priorities']) if row['priorities'] else []
        pruned = json.loads(row['pruned']) if row['pruned'] else []
    except ValueError:
        priorities, pruned = [], []
    return dict(
        id=row['id'],
        at_attempt=row['at_attempt'],
        summary=row['summary'][:1200],
        priorities=priorities[:5],
        pruned_count=len(pruned),
    )


def search_db(db, *, words='', status='all', kind=None, attempt=None, limit=6):
    """Inspect a single completed attempt, return a compact ledger overview, or search session notes."""
    if status not in VALID_STATUSES:
        raise ValueError(f'Unsupported status filter: {status}')
    limit = max(1, min(10, int(limit)))
    done = _parse_done_attempts(db)
    board = _board_counts(db)
    status_counts = dict(
        total_done=len(done),
        audited=sum(1 for x in done if x['outcome'] == 'audited'),
        refuted=sum(1 for x in done if x['outcome'] == 'refuted'),
        unverified=sum(1 for x in done if x['audit_pending'] or x['outcome'] == 'unverified'),
        with_artifacts=sum(1 for x in done if x['artifacts']),
        audit_pending=board['audit_pending'],
        open_questions=board['open_questions'],
    )

    if attempt is not None:
        match = next((x for x in done if x['id'] == attempt), None)
        if not match:
            return dict(mode='attempt', status_counts=status_counts, error=f'No completed attempt #{attempt}.')
        detail = dict(
            id=match['id'],
            lane=match['lane'],
            kind=match['kind'],
            direction=match['direction'],
            outcome=match['outcome'],
            audit_pending=match['audit_pending'],
            worked_on=match['worked_on'],
            used=match['used'],
            claim=match['claim'][:3000],
            argument=match['argument'][:8000],
            next=match['next'][:1500],
            propose=match['propose'][:1500],
            artifacts=match['artifacts'],
            passing_runs=match['passing_runs'],
            runs=match['runs'],
            checks_keys=match['checks_keys'],
        )
        return dict(mode='attempt', status_counts=status_counts, attempt=detail)

    clean_words = ' '.join(str(words or '').split())[:256]
    if not clean_words and status == 'all' and not kind:
        seen_dirs = set()
        active_dirs = []
        for x in reversed(done):
            d = ' '.join(x['direction'].split())
            if d and d.casefold() not in seen_dirs:
                seen_dirs.add(d.casefold())
                active_dirs.append(d)
                if len(active_dirs) >= 8:
                    break
        return dict(
            mode='ledger',
            status_counts=status_counts,
            latest_synthesis=_latest_synthesis(db),
            audited=[_compact_entry(x) for x in reversed(done) if x['outcome'] == 'audited'][:6],
            refuted=[_compact_entry(x) for x in reversed(done) if x['outcome'] == 'refuted'][:6],
            recent_with_artifacts=[_compact_entry(x) for x in reversed(done) if x['artifacts']][:6],
            open_audits=board['open_audits'],
            open_questions=board['open_items'],
            active_directions=active_dirs,
        )

    raw_tokens = re.findall(r'[a-z0-9_]+', clean_words.casefold())
    tokens = [t for t in raw_tokens if len(t) >= 2] or raw_tokens
    tokens = list(dict.fromkeys(tokens))[:16]

    def matches_status(item):
        if status == 'all':
            return True
        if status == 'audited':
            return item['outcome'] == 'audited'
        if status == 'refuted':
            return item['outcome'] == 'refuted'
        if status == 'unverified':
            return item['audit_pending'] or item['outcome'] == 'unverified'
        if status == 'with_artifacts':
            return bool(item['artifacts'])
        return False

    scored = []
    for item in done:
        if not matches_status(item):
            continue
        if kind and item['kind'] != kind:
            continue
        score = 0
        if tokens:
            f_claim = item['claim'].casefold()
            f_dir = item['direction'].casefold()
            f_prop = item['propose'].casefold()
            f_next = item['next'].casefold()
            f_arg = item['argument'].casefold()
            f_art = ' '.join(item['artifacts'] + [r['path'] + ' ' + r['stdout'] for r in item['runs']]).casefold()
            hits = 0
            for tok in tokens:
                tok_score = 0
                if tok in f_claim:
                    tok_score += 5
                if tok in f_dir:
                    tok_score += 4
                if tok in f_prop:
                    tok_score += 3
                if tok in f_art:
                    tok_score += 3
                if tok in f_next:
                    tok_score += 2
                if tok in f_arg:
                    tok_score += 1
                if tok_score:
                    hits += 1
                    score += tok_score
            if hits == 0:
                continue
            score += hits * 4
        if item['outcome'] in ('audited', 'refuted'):
            score += 2
        if item['artifacts'] or item['passing_runs'] > 0:
            score += 1
        scored.append((score, item['id'], item))

    scored.sort(key=lambda row: (row[0], row[1]), reverse=True)
    return dict(
        mode='search',
        words=clean_words,
        status=status,
        kind=kind,
        status_counts=status_counts,
        matched=len(scored),
        results=[_compact_entry(item, tokens) for _, _, item in scored[:limit]],
    )


def query_file(db_path, *, words='', status='all', kind=None, attempt=None, limit=6):
    with closing(_open_readonly(Path(db_path))) as db:
        return search_db(db, words=words, status=status, kind=kind, attempt=attempt, limit=limit)


def main(argv=None):
    p = argparse.ArgumentParser(prog='session_ledger')
    p.add_argument('db', type=Path)
    p.add_argument('--words', default='')
    p.add_argument('--status', choices=VALID_STATUSES, default='all')
    p.add_argument('--kind', default=None)
    p.add_argument('--attempt', type=int, default=None)
    p.add_argument('--limit', type=int, default=6)
    args = p.parse_args(argv)
    try:
        result = query_file(
            args.db, words=args.words, status=args.status,
            kind=args.kind, attempt=args.attempt, limit=args.limit,
        )
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=True))
        return 1
    print(json.dumps(result, ensure_ascii=True, separators=(',', ':')))
    return 0


if __name__ == '__main__':
    sys.exit(main())
