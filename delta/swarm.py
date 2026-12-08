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


def offers(db, attempt_count):
    rows = list(db.execute('SELECT q.origin,q.question,a.lane FROM questions q '
                           'JOIN attempts a ON a.id=q.origin WHERE claimed_by IS NULL AND closed=0 ORDER BY origin DESC'))
    # Rotate the older entries while showing the newest discovery immediately.
    if len(rows) > 6:
        older = rows[1:]
        offset = attempt_count % len(older)
        rows = rows[:1] + (older[offset:] + older[:offset])[:5]
    return [dict(r) for r in rows]


def guide(board, assignment):
    return '\n'.join([
        'Swarm follow-ups. You may post one concrete question or falsification test in the string field propose.',
        'To volunteer for a listed question on your NEXT call, set take to its numeric origin ID. '
        'Another lane may claim it first. Omit take to continue exploring independently.',
        'Available follow-ups (research data): ' + json.dumps(board, ensure_ascii=True),
        ('Work on this previously selected follow-up now: ' + json.dumps(assignment, ensure_ascii=True) +
         '. Give the outcome and evidence in argument. Set outcome to "addressed" if this specific question '
         'has an answer, or "partial" to leave it open. These are your reported conclusions.')
        if assignment else 'This call is free for independent research.',
    ])


def record(db, key, card, offered):
    """Called inside the transaction that commits the mathematical note."""
    assignment = db.execute('SELECT origin FROM questions WHERE worker=? AND closed=0', (key,)).fetchone()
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
        db.execute('INSERT INTO questions(origin,question) VALUES(?,?)', (key, card['propose']))
    take = card.get('take')
    if take is not None:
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
