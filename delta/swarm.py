"""A session board of follow-up questions posted and selected by research lanes."""
import json

DEEP_BRANCH_THRESHOLD = 3
ALIGNMENT_INTERVAL = 4

SCHEMA = '''
CREATE TABLE questions(
    origin INTEGER PRIMARY KEY,
    question TEXT NOT NULL,
    claimed_by INTEGER REFERENCES attempts(id),
    worker INTEGER REFERENCES attempts(id),
    latest_result INTEGER REFERENCES attempts(id),
    closed INTEGER NOT NULL DEFAULT 0,
    needs_audit INTEGER NOT NULL DEFAULT 0,
    audit_target INTEGER REFERENCES attempts(id),
    branch_depth INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX one_assignment ON questions(worker);
CREATE TRIGGER release_interrupted_work AFTER UPDATE OF state ON attempts
WHEN NEW.state IN ('failed', 'interrupted')
BEGIN
    UPDATE questions SET claimed_by=NULL, worker=NULL WHERE worker=NEW.id;
END;
'''


def ensure_schema(db):
    """Migrate pre-existing swarm question tables to include audit and depth columns."""
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='questions'").fetchone()
    if not exists:
        return
    known = {row[1] for row in db.execute('PRAGMA table_info(questions)')}
    migrations = (
        ('needs_audit', 'INTEGER NOT NULL DEFAULT 0'),
        ('audit_target', 'INTEGER REFERENCES attempts(id)'),
        ('branch_depth', 'INTEGER NOT NULL DEFAULT 0'),
    )
    for col, spec in migrations:
        if col not in known:
            db.execute(f'ALTER TABLE questions ADD COLUMN {col} {spec}')


def dispatch(db, available, occupied):
    """Honor successful requests before assigning unclaimed research time."""
    ensure_schema(db)
    claims = db.execute(
        'SELECT q.*, a.lane, aa.lane AS audit_lane FROM questions q '
        'JOIN attempts a ON a.id=q.claimed_by '
        'LEFT JOIN attempts aa ON aa.id=q.audit_target '
        'WHERE q.worker IS NULL AND q.closed=0 ORDER BY q.claimed_by'
    )
    for claim in claims:
        if claim['lane'] in available:
            return claim['lane'], dict(claim)
    return min(available, key=lambda lane: (occupied.get(lane, 0), lane)), None


def offers(db, attempt_count, exclude=(), lane=None):
    ensure_schema(db)
    excluded = set(exclude)
    rows = [
        dict(r) for r in db.execute(
            'SELECT q.origin,q.question,q.latest_result,a.lane,'
            'q.needs_audit,q.audit_target,q.branch_depth,aa.lane AS audit_lane '
            'FROM questions q '
            'JOIN attempts a ON a.id=q.origin '
            'LEFT JOIN attempts aa ON aa.id=q.audit_target '
            'WHERE q.claimed_by IS NULL AND q.closed=0 ORDER BY q.origin DESC'
        )
        if r['origin'] not in excluded and not (lane is not None and r['needs_audit'] and r['audit_lane'] == lane)
    ]
    # Priority: (1) pending proof audits, (2) shallow/fresh frontiers (depth < threshold),
    # (3) damped deep branches (depth >= threshold, shallowest first).
    audits = [r for r in rows if r['needs_audit']]
    shallow = [r for r in rows if not r['needs_audit'] and r['branch_depth'] < DEEP_BRANCH_THRESHOLD]
    deep = sorted(
        (r for r in rows if not r['needs_audit'] and r['branch_depth'] >= DEEP_BRANCH_THRESHOLD),
        key=lambda r: (r['branch_depth'], -r['origin']),
    )
    ranked = audits + shallow + deep
    # Rotate the older entries while keeping the top priority item immediately visible.
    if len(ranked) > 6:
        older = ranked[1:]
        offset = attempt_count % len(older)
        ranked = ranked[:1] + (older[offset:] + older[:offset])[:5]
    return ranked


def peer_directions(db, lane, limit=6):
    """Return up to `limit` distinct non-empty directions explored by other lanes."""
    seen = set()
    out = []
    for (raw_card,) in db.execute(
        "SELECT card FROM attempts WHERE lane!=? AND state='done' AND card IS NOT NULL ORDER BY id DESC",
        (lane,),
    ):
        try:
            direction = (json.loads(raw_card) or {}).get('direction', '')
        except ValueError:
            continue
        clean = ' '.join(str(direction).split())[:160]
        if not clean:
            continue
        key = clean.casefold()
        if key not in seen:
            seen.add(key)
            out.append(clean)
            if len(out) >= limit:
                break
    return out


def guide(board, assignment, preview=None, peer_directions=(), attempt_count=0):
    compact_board = [
        {k: entry[k] for k in ('origin', 'question', 'latest_result', 'lane', 'needs_audit', 'audit_target', 'branch_depth')
         if k in entry and (k not in ('needs_audit', 'audit_target', 'branch_depth') or entry[k])}
        for entry in board
    ]
    preview_line = ''
    if preview:
        if preview.get('needs_audit'):
            target = preview.get('audit_target') or preview.get('latest_result') or preview['origin']
            preview_line = (
                f'Adversarial audit requested for proof-candidate #{target} on question {preview["origin"]} '
                f'(notes and any saved scripts in peers/attempt-{target}/ are attached). '
                'Actively try to BREAK this proof-candidate: test quantifiers, edge cases, hidden hypotheses, '
                'and small counterexamples in Python. To submit your audit now, set take to '
                f'{preview["origin"]} and set outcome to "refuted" (if you find a concrete gap or counterexample, '
                'reopening the question), "audited" (only if you independently checked every load-bearing step '
                'without finding a flaw; agreement is still not a formal proof), or "partial" (if key steps remain unchecked).'
            )
        else:
            preview_line = (
                f'Peer question {preview["origin"]} includes its supporting notes (and any saved peer scripts under peers/attempt-{preview["origin"]}/). '
                'Inspect it before repeating work: to answer it now, set BOTH take (to that ID) AND outcome (partial or addressed) alongside your argument; '
                'setting take without outcome only reserves it for a later call. Note: a proof-candidate claiming "addressed" enters an independent peer audit before closing. '
                'Or ignore it to pursue a distinct angle.'
            )
            if preview.get('branch_depth', 0) >= DEEP_BRANCH_THRESHOLD:
                preview_line += (
                    f' Branch-depth check (depth {preview["branch_depth"]}): before extending question {preview["origin"]}, '
                    'explicitly verify whether solving it moves the root objective rather than a tangential side-lemma; '
                    'if not, ignore it and attack a higher-leverage open frontier.'
                )
    alignment_line = ''
    if not assignment and attempt_count >= ALIGNMENT_INTERVAL and attempt_count % ALIGNMENT_INTERVAL == 0:
        alignment_line = (
            'Periodic objective-alignment check: step back and compare active lane directions against the root objective. '
            'Prefer a load-bearing bottleneck or unexplored frontier over polishing a local side-lemma.'
        )
    if assignment:
        if assignment.get('needs_audit'):
            target = assignment.get('audit_target') or assignment.get('latest_result') or assignment['origin']
            assignment_line = (
                'Work on this previously selected adversarial audit now: ' + json.dumps(assignment, ensure_ascii=True)
                + f'. Actively try to break proof-candidate #{target}. Set outcome to "refuted" on a concrete gap/counterexample, '
                '"audited" only after independently checking every load-bearing step, or "partial" to leave the audit open.'
            )
        else:
            assignment_line = (
                'Work on this previously selected follow-up now: ' + json.dumps(assignment, ensure_ascii=True)
                + '. Give the outcome and evidence in argument. Set outcome to "addressed" if this specific question '
                'has an answer (proof-candidates enter independent peer audit before closing), or "partial" to leave it open. '
                'These are your reported conclusions.'
            )
    else:
        assignment_line = 'This call is free for independent research.'
    return '\n'.join([
        ('Swarm coordination: post one concrete, self-contained follow-up task or falsification test for another lane in the string field propose '
         '(mentioning any work/ scripts you created so a peer can inspect peers/attempt-K/ without repeating your work).')
        if not assignment else
        'Swarm follow-ups: if a narrower subproblem remains after your result, post it in the string field propose.',
        'To volunteer for a listed question on your NEXT call, set take to its numeric origin ID. '
        'Another lane may claim it first. Omit take to continue exploring independently.',
        'Available follow-ups (research data): ' + json.dumps(compact_board, ensure_ascii=True),
        preview_line,
        ('Active directions on other lanes (pursue a distinct open subproblem unless building on a peer follow-up): '
         + json.dumps(list(peer_directions), ensure_ascii=True))
        if (not assignment and peer_directions) else '',
        alignment_line,
        ('For a tool result you need to interpret yourself, send query, propose and read_result:true together. '
         'State the specific test in propose. Omit take. This reserves one ordinary follow-up, not extra budget.')
        if not assignment else '',
        'In a handoff, state the surviving claim, its hypotheses, and what evidence would change your conclusion.',
        assignment_line,
    ])


def _same_audit_lane(db, origin, key_lane):
    row = db.execute(
        'SELECT q.needs_audit, aa.lane AS audit_lane FROM questions q '
        'LEFT JOIN attempts aa ON aa.id=q.audit_target WHERE q.origin=?',
        (origin,),
    ).fetchone()
    return bool(row and row['needs_audit'] and row['audit_lane'] == key_lane)


def record(db, key, card, request):
    """Called inside the transaction that commits the mathematical note."""
    ensure_schema(db)
    key_lane = db.execute('SELECT lane FROM attempts WHERE id=?', (key,)).fetchone()[0]
    row = db.execute(
        'SELECT origin, needs_audit, audit_target, branch_depth FROM questions WHERE worker=? AND closed=0',
        (key,),
    ).fetchone()
    assignment = dict(row) if row else None
    take = card.get('take')
    preview = request.get('preview_question')
    offered = request.get('offered_questions', [])
    answered_now = (not assignment and take is not None and take in offered and preview is not None
                    and take == preview['origin'] and 'outcome' in card and bool(card['argument'].strip()))
    if answered_now:
        if _same_audit_lane(db, take, key_lane):
            won = False
        else:
            # Another worker could have delivered even a *partial* answer since this prompt was built.
            won = db.execute('UPDATE questions SET claimed_by=?,worker=? WHERE origin=? AND claimed_by IS NULL '
                             'AND closed=0 AND latest_result IS ?', (key, key, take, preview['latest_result'])).rowcount == 1
        card['claim_accepted'] = won
        if won:
            assignment = dict(db.execute(
                'SELECT origin, needs_audit, audit_target, branch_depth FROM questions WHERE origin=?',
                (take,),
            ).fetchone())
    parent_depth = None
    if assignment:
        origin = assignment['origin']
        parent_depth = assignment['branch_depth']
        has_arg = bool(card['argument'].strip())
        if assignment['needs_audit']:
            if _same_audit_lane(db, origin, key_lane):
                db.execute('UPDATE questions SET claimed_by=NULL,worker=NULL WHERE origin=?', (origin,))
                card['worked_on'] = origin
                card['outcome'] = 'partial'
            elif card.get('outcome') == 'audited' and has_arg:
                db.execute('UPDATE questions SET latest_result=?,closed=1,needs_audit=0,claimed_by=NULL,worker=NULL WHERE origin=?',
                           (key, origin))
                card['worked_on'] = origin
                card['outcome'] = 'audited'
            elif card.get('outcome') == 'refuted' and has_arg:
                db.execute('UPDATE questions SET latest_result=?,closed=0,needs_audit=0,audit_target=NULL,claimed_by=NULL,worker=NULL WHERE origin=?',
                           (key, origin))
                card['worked_on'] = origin
                card['outcome'] = 'refuted'
            else:
                db.execute('UPDATE questions SET latest_result=?,claimed_by=NULL,worker=NULL WHERE origin=?',
                           (key, origin))
                card['worked_on'] = origin
                card['outcome'] = 'partial'
        else:
            addressed = card.get('outcome') == 'addressed' and has_arg
            if addressed and card.get('kind') == 'proof-candidate':
                db.execute('UPDATE questions SET latest_result=?,closed=0,needs_audit=1,audit_target=?,claimed_by=NULL,worker=NULL WHERE origin=?',
                           (key, key, origin))
                card['worked_on'] = origin
                card['outcome'] = 'unverified'
                card['audit_pending'] = True
            elif addressed:
                db.execute('UPDATE questions SET latest_result=?,closed=1,claimed_by=NULL,worker=NULL WHERE origin=?',
                           (key, origin))
                card['worked_on'] = origin
                card['outcome'] = 'addressed'
            else:
                db.execute('UPDATE questions SET latest_result=?,claimed_by=NULL,worker=NULL WHERE origin=?',
                           (key, origin))
                card['worked_on'] = origin
                card['outcome'] = 'partial'
    else:
        card.pop('outcome', None)
    if card.get('propose'):
        # At most one priority result-reading turn. An assigned turn can post new work but not reserve itself again.
        read_back = (card.get('read_result') is True and not assignment and take is None
                     and isinstance(card.get('query'), dict) and card['query'].get('op') in
                     ('lookup', 'history', 'recurrence', 'pack'))
        new_depth = (parent_depth + 1) if parent_depth is not None else 0
        db.execute('INSERT INTO questions(origin,question,claimed_by,branch_depth) VALUES(?,?,?,?)',
                   (key, card['propose'], key if read_back else None, new_depth))
        if card.get('read_result'):
            card['read_result_reserved'] = read_back
    if take is not None and not answered_now and (not assignment or take != assignment['origin']):
        if _same_audit_lane(db, take, key_lane):
            won = False
        else:
            won = take in offered and db.execute(
                'UPDATE questions SET claimed_by=? WHERE origin=? AND claimed_by IS NULL AND closed=0',
                (key, take)).rowcount == 1
        card['claim_accepted'] = won


def board_status(db):
    cols = {row[1] for row in db.execute('PRAGMA table_info(questions)')}
    if 'needs_audit' in cols:
        return [dict(r) for r in db.execute("""
            SELECT q.*, a.lane AS owner_lane,
                   CASE WHEN closed THEN 'addressed' WHEN worker IS NOT NULL THEN 'in_progress'
                        WHEN claimed_by IS NOT NULL THEN 'claimed'
                        WHEN needs_audit THEN 'audit_pending' ELSE 'open' END AS state
            FROM questions q LEFT JOIN attempts a ON a.id=q.claimed_by ORDER BY origin
        """)]
    return [dict(r) for r in db.execute("""
        SELECT q.*, a.lane AS owner_lane,
               CASE WHEN closed THEN 'addressed' WHEN worker IS NOT NULL THEN 'in_progress'
                    WHEN claimed_by IS NOT NULL THEN 'claimed' ELSE 'open' END AS state
        FROM questions q LEFT JOIN attempts a ON a.id=q.claimed_by ORDER BY origin
    """)]
