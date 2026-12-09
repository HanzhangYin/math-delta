"""A session board of follow-up questions posted and selected by research lanes."""
import json

SCHEMA = '''
CREATE TABLE questions(
    origin INTEGER PRIMARY KEY,
    question TEXT NOT NULL,
    claimed_by INTEGER REFERENCES attempts(id),
    worker INTEGER REFERENCES attempts(id),
    latest_result INTEGER REFERENCES attempts(id),
    closed INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX one_assignment ON questions(worker);
CREATE TRIGGER release_interrupted_work AFTER UPDATE OF state ON attempts
WHEN NEW.state IN ('failed', 'interrupted')
BEGIN
    UPDATE questions SET claimed_by=NULL, worker=NULL WHERE worker=NEW.id;
END;
'''


def dispatch(db, available, occupied):
    """Honor successful requests before assigning unclaimed research time."""
    claims = db.execute('SELECT q.*, a.lane FROM questions q JOIN attempts a ON a.id=q.claimed_by '
                        'WHERE worker IS NULL AND closed=0 ORDER BY claimed_by')
    for claim in claims:
        if claim['lane'] in available:
            return claim['lane'], dict(claim)
    return min(available, key=lambda lane: (occupied.get(lane, 0), lane)), None


def offers(db, attempt_count, exclude=()):
    excluded = set(exclude)
    rows = [
        r for r in db.execute('SELECT q.origin,q.question,q.latest_result,a.lane FROM questions q '
                              'JOIN attempts a ON a.id=q.origin WHERE claimed_by IS NULL AND closed=0 ORDER BY origin DESC')
        if r['origin'] not in excluded
    ]
    # Rotate the older entries while showing the newest discovery immediately.
    if len(rows) > 6:
        older = rows[1:]
        offset = attempt_count % len(older)
        rows = rows[:1] + (older[offset:] + older[:offset])[:5]
    return [dict(r) for r in rows]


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


def guide(board, assignment, preview=None, peer_directions=()):
    return '\n'.join([
        ('Swarm coordination: post one concrete, self-contained follow-up task or falsification test for another lane in the string field propose '
         '(mentioning any work/ scripts you created so a peer can inspect peers/attempt-K/ without repeating your work).')
        if not assignment else
        'Swarm follow-ups: if a narrower subproblem remains after your result, post it in the string field propose.',
        'To volunteer for a listed question on your NEXT call, set take to its numeric origin ID. '
        'Another lane may claim it first. Omit take to continue exploring independently.',
        'Available follow-ups (research data): ' + json.dumps(board, ensure_ascii=True),
        (f'Peer question {preview["origin"]} includes its supporting notes (and any saved peer scripts under peers/attempt-{preview["origin"]}/). '
         'Inspect it before repeating work: to answer it now, set BOTH take (to that ID) AND outcome (partial or addressed) alongside your argument; '
         'setting take without outcome only reserves it for a later call. Or ignore it to pursue a distinct angle.')
        if preview else '',
        ('Active directions on other lanes (pursue a distinct open subproblem unless building on a peer follow-up): '
         + json.dumps(list(peer_directions), ensure_ascii=True))
        if (not assignment and peer_directions) else '',
        ('For a tool result you need to interpret yourself, send query, propose and read_result:true together. '
         'State the specific test in propose. Omit take. This reserves one ordinary follow-up, not extra budget.')
        if not assignment else '',
        'In a handoff, state the surviving claim, its hypotheses, and what evidence would change your conclusion.',
        ('Work on this previously selected follow-up now: ' + json.dumps(assignment, ensure_ascii=True) +
         '. Give the outcome and evidence in argument. Set outcome to "addressed" if this specific question '
         'has an answer, or "partial" to leave it open. These are your reported conclusions.')
        if assignment else 'This call is free for independent research.',
    ])


def record(db, key, card, request):
    """Called inside the transaction that commits the mathematical note."""
    assignment = db.execute('SELECT origin FROM questions WHERE worker=? AND closed=0', (key,)).fetchone()
    take = card.get('take')
    preview = request.get('preview_question')
    offered = request.get('offered_questions', [])
    answered_now = (not assignment and take is not None and take in offered and preview is not None
                    and take == preview['origin'] and 'outcome' in card and bool(card['argument'].strip()))
    if answered_now:
        # Another worker could have delivered even a *partial* answer since this prompt was built.
        won = db.execute('UPDATE questions SET claimed_by=?,worker=? WHERE origin=? AND claimed_by IS NULL '
                         'AND closed=0 AND latest_result IS ?', (key, key, take, preview['latest_result'])).rowcount == 1
        card['claim_accepted'] = won
        if won:
            assignment = (take,)
    if assignment:
        addressed = card.get('outcome') == 'addressed' and bool(card['argument'].strip())
        if addressed:
            db.execute('UPDATE questions SET latest_result=?,closed=1 WHERE origin=?', (key, assignment[0]))
        else:
            db.execute('UPDATE questions SET latest_result=?,claimed_by=NULL,worker=NULL WHERE origin=?',
                       (key, assignment[0]))
        card['worked_on'] = assignment[0]
        card['outcome'] = 'addressed' if addressed else 'partial'
    else:
        card.pop('outcome', None)
    if card.get('propose'):
        # At most one priority result-reading turn. An assigned turn can post new work but not reserve itself again.
        read_back = (card.get('read_result') is True and not assignment and take is None
                     and isinstance(card.get('query'), dict) and card['query'].get('op') in
                     ('lookup', 'history', 'recurrence', 'pack'))
        db.execute('INSERT INTO questions(origin,question,claimed_by) VALUES(?,?,?)',
                   (key, card['propose'], key if read_back else None))
        if card.get('read_result'):
            card['read_result_reserved'] = read_back
    if take is not None and not answered_now:
        won = take in offered and db.execute(
            'UPDATE questions SET claimed_by=? WHERE origin=? AND claimed_by IS NULL AND closed=0',
            (key, take)).rowcount == 1
        card['claim_accepted'] = won


def board_status(db):
    return [dict(r) for r in db.execute("""
        SELECT q.*, a.lane AS owner_lane,
               CASE WHEN closed THEN 'addressed' WHEN worker IS NOT NULL THEN 'in_progress'
                    WHEN claimed_by IS NOT NULL THEN 'claimed' ELSE 'open' END AS state
        FROM questions q LEFT JOIN attempts a ON a.id=q.claimed_by ORDER BY origin
    """)]
