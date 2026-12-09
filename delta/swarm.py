"""A session board of follow-up questions posted and selected by research lanes."""
import json
import time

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
    branch_depth INTEGER NOT NULL DEFAULT 0,
    pruned_reason TEXT
);
CREATE UNIQUE INDEX one_assignment ON questions(worker);
CREATE TRIGGER release_interrupted_work AFTER UPDATE OF state ON attempts
WHEN NEW.state IN ('failed', 'interrupted')
BEGIN
    UPDATE questions SET claimed_by=NULL, worker=NULL WHERE worker=NEW.id;
END;
CREATE TABLE IF NOT EXISTS syntheses(
    id INTEGER PRIMARY KEY,
    at_attempt INTEGER NOT NULL,
    created REAL NOT NULL,
    summary TEXT NOT NULL,
    priorities TEXT NOT NULL,
    pruned TEXT NOT NULL,
    steps INTEGER NOT NULL DEFAULT 1,
    usage TEXT
);
'''


def ensure_schema(db):
    """Migrate pre-existing swarm tables to include audit, depth, pruning, and synthesis schema."""
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='questions'").fetchone()
    if not exists:
        return
    known = {row[1] for row in db.execute('PRAGMA table_info(questions)')}
    migrations = (
        ('needs_audit', 'INTEGER NOT NULL DEFAULT 0'),
        ('audit_target', 'INTEGER REFERENCES attempts(id)'),
        ('branch_depth', 'INTEGER NOT NULL DEFAULT 0'),
        ('pruned_reason', 'TEXT'),
    )
    for col, spec in migrations:
        if col not in known:
            db.execute(f'ALTER TABLE questions ADD COLUMN {col} {spec}')
    db.execute('''
        CREATE TABLE IF NOT EXISTS syntheses(
            id INTEGER PRIMARY KEY,
            at_attempt INTEGER NOT NULL,
            created REAL NOT NULL,
            summary TEXT NOT NULL,
            priorities TEXT NOT NULL,
            pruned TEXT NOT NULL,
            steps INTEGER NOT NULL DEFAULT 1,
            usage TEXT
        )
    ''')


def latest_synthesis(db):
    """Return the most recent Frontier Synthesis row, or None (read-only safe)."""
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='syntheses'").fetchone()
    if not exists:
        return None
    row = db.execute(
        'SELECT id, at_attempt, created, summary, priorities, pruned, steps '
        'FROM syntheses ORDER BY id DESC LIMIT 1'
    ).fetchone()
    if not row:
        return None
    return dict(
        id=row['id'],
        at_attempt=row['at_attempt'],
        created=row['created'],
        summary=row['summary'],
        priorities=json.loads(row['priorities']) if row['priorities'] else [],
        pruned=json.loads(row['pruned']) if row['pruned'] else [],
        steps=row['steps'],
    )


def all_syntheses(db):
    """Return all recorded Frontier Syntheses oldest-first (read-only safe)."""
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='syntheses'").fetchone()
    if not exists:
        return []
    out = []
    for row in db.execute('SELECT id, at_attempt, created, summary, priorities, pruned, steps, usage FROM syntheses ORDER BY id'):
        out.append(dict(
            id=row['id'],
            at_attempt=row['at_attempt'],
            created=row['created'],
            summary=row['summary'],
            priorities=json.loads(row['priorities']) if row['priorities'] else [],
            pruned=json.loads(row['pruned']) if row['pruned'] else [],
            steps=row['steps'],
            usage=json.loads(row['usage']) if row['usage'] else None,
        ))
    return out


def _extract_json_object(text):
    clean = (text or '').strip()
    if not clean:
        return None
    try:
        obj = json.loads(clean)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    dec = json.JSONDecoder()
    for idx, ch in enumerate(clean):
        if ch != '{':
            continue
        try:
            obj, _ = dec.raw_decode(clean, idx)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def director_prompt(db, cfg):
    """Build a compact read-only Director/Synthesizer prompt over the session ledger and open board."""
    import session_ledger

    ledger = session_ledger.search_db(db)
    prev = latest_synthesis(db)
    cols = {row[1] for row in db.execute('PRAGMA table_info(questions)')}
    has_audit = 'needs_audit' in cols
    if has_audit:
        open_rows = [dict(r) for r in db.execute(
            'SELECT q.origin, a.lane, q.branch_depth, q.question, q.latest_result '
            'FROM questions q JOIN attempts a ON a.id=q.origin '
            'WHERE q.closed=0 AND q.needs_audit=0 AND q.claimed_by IS NULL '
            'ORDER BY q.origin DESC LIMIT 40'
        )]
    else:
        open_rows = [dict(r, branch_depth=0) for r in db.execute(
            'SELECT q.origin, a.lane, q.question, q.latest_result '
            'FROM questions q JOIN attempts a ON a.id=q.origin '
            'WHERE q.closed=0 AND q.claimed_by IS NULL '
            'ORDER BY q.origin DESC LIMIT 40'
        )]
    compact_open = [
        dict(origin=r['origin'], lane=r['lane'], depth=r['branch_depth'], question=r['question'][:240])
        for r in open_rows
    ]
    objective_line = ''
    if cfg.get('schubert_archive') and cfg.get('lab') is None:
        from history import objective
        goal = objective(cfg['schubert_archive'])
        if 'markdown' in goal:
            objective_line = f"Canonical Schubert objective ({goal['path']}):\n{goal['markdown']}"
    lines = [
        'You are the periodic Research Director / Synthesizer for an ongoing multi-lane mathematical swarm.',
        'Your job is NOT to write a new proof or run heavy scripts. Instead, synthesize what has actually been established, '
        'diagnose where lanes are stuck in incremental side-lemmas or known barriers, prune stale/low-leverage open board questions, '
        'and set the 2-4 sharpest priorities aligned with the root objective.',
        'You may use session_search (and schubert_history when attached) for 1-3 quick lookups if you need to inspect specific attempts; '
        'do not write code or invent results.',
        objective_line,
        'Root problem:\n' + cfg['problem'],
        ('Previous frontier synthesis:\n' + json.dumps(
            {'at_attempt': prev['at_attempt'], 'summary': prev['summary'], 'priorities': prev['priorities']},
            ensure_ascii=True,
        )) if prev else 'Previous frontier synthesis: none yet.',
        'Current session ledger overview:\n' + json.dumps(ledger, ensure_ascii=True),
        f'Open unreserved non-audit board questions ({len(compact_open)} shown; newest first):\n'
        + json.dumps(compact_open, ensure_ascii=True),
        'Pruning policy: retire open questions that are duplicate, superseded by audited results, or incremental exponent/parameter '
        'polishing inside a model-only/black-box barrier that no longer moves the root objective. Keep at least 2-4 sharp live questions open '
        '(pending proof audits cannot be pruned).',
        'Reply with ONLY one valid JSON object with fields:',
        '- "summary": concise string (<=1800 chars) summarizing audited results, barrier/dead-end diagnoses, and current gap to the root objective.',
        '- "priorities": array of 2..4 concrete, high-leverage next attacks (each <=280 chars) for lanes to pursue.',
        '- "prune": array of {"origin": <int>, "reason": "<short reason>"} for open questions to close/retire.',
        '- "keep_open": array of integer origin IDs that must remain open.',
    ]
    return '\n'.join(part for part in lines if part)


def record_synthesis(db, at_attempt, raw_text, *, usage=None, steps=1):
    """Parse and commit a Director synthesis and prune selected open non-audit questions."""
    ensure_schema(db)
    parsed = _extract_json_object(raw_text) or {}
    summary = str(parsed.get('summary') or '').strip()[:2000]
    if not summary:
        summary = ' '.join((raw_text or '').split())[:600] or 'Periodic synthesis recorded.'
    raw_priorities = parsed.get('priorities')
    priorities = []
    if isinstance(raw_priorities, list):
        for item in raw_priorities:
            s = ' '.join(str(item).split())[:300]
            if s:
                priorities.append(s)
            if len(priorities) >= 5:
                break
    keep_open = set()
    if isinstance(parsed.get('keep_open'), list):
        for item in parsed['keep_open']:
            if type(item) is int:
                keep_open.add(item)

    eligible = {
        r[0] for r in db.execute(
            'SELECT origin FROM questions WHERE closed=0 AND needs_audit=0 AND claimed_by IS NULL'
        )
    }
    max_prune = max(0, len(eligible) - 2)
    pruned = []
    seen_prune = set()
    raw_prune = parsed.get('prune')
    if isinstance(raw_prune, list) and max_prune > 0:
        for entry in raw_prune:
            if len(pruned) >= max_prune:
                break
            if isinstance(entry, dict):
                origin = entry.get('origin')
                reason = ' '.join(str(entry.get('reason') or 'pruned by director synthesis').split())[:200]
            elif type(entry) is int:
                origin = entry
                reason = 'pruned by director synthesis'
            else:
                continue
            if type(origin) is not int or origin not in eligible or origin in keep_open or origin in seen_prune:
                continue
            seen_prune.add(origin)
            pruned.append({'origin': origin, 'reason': reason or 'pruned by director synthesis'})

    now = time.time()
    step_count = steps if (type(steps) is int and steps >= 0) else 1
    with db:
        actually_pruned = []
        for item in pruned:
            rc = db.execute(
                'UPDATE questions SET closed=1, pruned_reason=? '
                'WHERE origin=? AND closed=0 AND needs_audit=0 AND claimed_by IS NULL',
                (item['reason'], item['origin']),
            ).rowcount
            if rc == 1:
                actually_pruned.append(item)
        sid = db.execute(
            'INSERT INTO syntheses(at_attempt, created, summary, priorities, pruned, steps, usage) '
            'VALUES(?,?,?,?,?,?,?)',
            (
                int(at_attempt),
                now,
                summary,
                json.dumps(priorities, ensure_ascii=True),
                json.dumps(actually_pruned, ensure_ascii=True),
                step_count,
                json.dumps(usage, ensure_ascii=True) if usage is not None else None,
            ),
        ).lastrowid
    return dict(
        id=sid,
        at_attempt=int(at_attempt),
        created=now,
        summary=summary,
        priorities=priorities,
        pruned=actually_pruned,
        steps=step_count,
    )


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


def guide(board, assignment, preview=None, peer_directions=(), attempt_count=0, synthesis=None):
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
    synthesis_line = ''
    if synthesis and synthesis.get('summary'):
        prio_lines = '\n'.join(f'  {i + 1}. {p}' for i, p in enumerate(synthesis.get('priorities') or []))
        pruned_n = len(synthesis.get('pruned') or [])
        header = f"Frontier synthesis (updated at attempt #{synthesis['at_attempt']}"
        if pruned_n:
            header += f'; pruned {pruned_n} stale question(s)'
        header += '):'
        parts = [header, synthesis['summary']]
        if prio_lines:
            parts.append('Current top priorities:\n' + prio_lines)
        parts.append('Prefer these priorities or genuinely new high-leverage attacks over incremental variants of pruned or barrier-trapped routes.')
        synthesis_line = '\n'.join(parts)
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
        synthesis_line,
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
    if 'pruned_reason' in cols:
        return [dict(r) for r in db.execute("""
            SELECT q.*, a.lane AS owner_lane,
                   CASE WHEN closed AND pruned_reason IS NOT NULL THEN 'pruned'
                        WHEN closed THEN 'addressed' WHEN worker IS NOT NULL THEN 'in_progress'
                        WHEN claimed_by IS NOT NULL THEN 'claimed'
                        WHEN needs_audit THEN 'audit_pending' ELSE 'open' END AS state
            FROM questions q LEFT JOIN attempts a ON a.id=q.claimed_by ORDER BY origin
        """)]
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
