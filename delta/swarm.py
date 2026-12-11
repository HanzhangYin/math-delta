"""A session board of follow-up questions posted and selected by research lanes."""
import json
import os
from pathlib import Path
import re
import time

DEEP_BRANCH_THRESHOLD = 2
ALIGNMENT_INTERVAL = 4
_TRACK_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{0,23}$')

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
    pruned_reason TEXT,
    priority INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'worker',
    track TEXT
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
    usage TEXT,
    closed_routes TEXT NOT NULL DEFAULT '[]',
    seeded TEXT NOT NULL DEFAULT '[]',
    rechartered TEXT NOT NULL DEFAULT '[]',
    retired_directives TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS directives(
    id INTEGER PRIMARY KEY,
    created REAL NOT NULL,
    kind TEXT NOT NULL,
    track TEXT,
    text TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    expires_at_attempt INTEGER
);
'''


def ensure_schema(db):
    """Migrate pre-existing swarm tables to include audit, depth, priority, tracks, directives, and synthesis schema."""
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='questions'").fetchone()
    if not exists:
        return
    known = {row[1] for row in db.execute('PRAGMA table_info(questions)')}
    migrations = (
        ('needs_audit', 'INTEGER NOT NULL DEFAULT 0'),
        ('audit_target', 'INTEGER REFERENCES attempts(id)'),
        ('branch_depth', 'INTEGER NOT NULL DEFAULT 0'),
        ('pruned_reason', 'TEXT'),
        ('priority', 'INTEGER NOT NULL DEFAULT 0'),
        ('source', "TEXT NOT NULL DEFAULT 'worker'"),
        ('track', 'TEXT'),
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
            usage TEXT,
            closed_routes TEXT NOT NULL DEFAULT '[]',
            seeded TEXT NOT NULL DEFAULT '[]',
            rechartered TEXT NOT NULL DEFAULT '[]',
            retired_directives TEXT NOT NULL DEFAULT '[]'
        )
    ''')
    syn_cols = {row[1] for row in db.execute('PRAGMA table_info(syntheses)')}
    for col, spec in (
        ('closed_routes', "TEXT NOT NULL DEFAULT '[]'"),
        ('seeded', "TEXT NOT NULL DEFAULT '[]'"),
        ('rechartered', "TEXT NOT NULL DEFAULT '[]'"),
        ('retired_directives', "TEXT NOT NULL DEFAULT '[]'"),
    ):
        if col not in syn_cols:
            db.execute(f'ALTER TABLE syntheses ADD COLUMN {col} {spec}')
    db.execute('''
        CREATE TABLE IF NOT EXISTS directives(
            id INTEGER PRIMARY KEY,
            created REAL NOT NULL,
            kind TEXT NOT NULL,
            track TEXT,
            text TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            expires_at_attempt INTEGER
        )
    ''')
    dir_cols = {row[1] for row in db.execute('PRAGMA table_info(directives)')}
    if 'expires_at_attempt' not in dir_cols:
        db.execute('ALTER TABLE directives ADD COLUMN expires_at_attempt INTEGER')


def parse_track_specs(raw_specs):
    """Parse CLI --track NAME:FOCUS strings into validated track dicts."""
    if not raw_specs:
        return []
    if len(raw_specs) > 6:
        raise ValueError('Supply at most six tracks.')
    tracks = []
    seen = set()
    for raw in raw_specs:
        if not isinstance(raw, str) or ':' not in raw:
            raise ValueError('Each --track must use NAME:FOCUS format (e.g. A:PIT-hardness).')
        tname, _, focus = raw.partition(':')
        tname = tname.strip()
        focus = ' '.join(focus.split())[:400]
        if not _TRACK_NAME_RE.fullmatch(tname):
            raise ValueError(f'Invalid track name {tname!r}: use 1..24 letters, digits, hyphens, or underscores.')
        if not focus:
            raise ValueError(f'Track {tname!r} requires a non-empty focus description.')
        if tname in seen:
            raise ValueError(f'Duplicate track name {tname!r}.')
        seen.add(tname)
        tracks.append(dict(name=tname, focus=focus))
    return tracks


def lane_track(cfg, lane):
    """Return the assigned track dict for `lane`, or None if no tracks are configured."""
    tracks = cfg.get('tracks') if isinstance(cfg, dict) else None
    if not isinstance(tracks, list) or not tracks:
        return None
    entry = tracks[int(lane) % len(tracks)]
    if isinstance(entry, dict) and entry.get('name'):
        return dict(name=str(entry['name']), focus=str(entry.get('focus', '')))
    return None


def track_names(cfg):
    tracks = cfg.get('tracks') if isinstance(cfg, dict) else None
    if not isinstance(tracks, list):
        return []
    return [str(t['name']) for t in tracks if isinstance(t, dict) and t.get('name')]


def is_fresh_eyes_lane(cfg, lane):
    """Return True if `lane` is designated as a clean-slate / orthogonal fresh-eyes lane."""
    if not isinstance(cfg, dict) or not cfg.get('fresh_eyes') or cfg.get('mode') != 'swarm':
        return False
    lanes = int(cfg.get('lanes') or 1)
    lane = int(lane)
    if lane < 0 or lane >= lanes:
        return False
    tracks = cfg.get('tracks')
    if isinstance(tracks, list) and tracks:
        lt = lane_track(cfg, lane)
        if not lt:
            return False
        same_track = [i for i in range(lanes) if (lane_track(cfg, i) or {}).get('name') == lt['name']]
        return len(same_track) >= 2 and lane == max(same_track)
    return lanes >= 3 and lane == lanes - 1


def recharter_track(db, track_name, new_focus, *, reason='', prune_open=False):
    """Update a configured track's focus in settings.config (caller manages transaction)."""
    tname = str(track_name or '').strip()
    clean_focus = ' '.join(str(new_focus or '').split())[:400]
    if not tname or not clean_focus:
        return None
    row = db.execute('SELECT config FROM settings').fetchone()
    if not row:
        return None
    cfg = json.loads(row[0])
    tracks = cfg.get('tracks')
    if not isinstance(tracks, list) or not tracks:
        return None
    old_focus = None
    for entry in tracks:
        if isinstance(entry, dict) and str(entry.get('name', '')) == tname:
            old_focus = str(entry.get('focus', ''))
            entry['focus'] = clean_focus
            break
    if old_focus is None:
        return None
    packed = json.dumps(cfg, ensure_ascii=True, separators=(',', ':'), allow_nan=False)
    db.execute('UPDATE settings SET config=?', (packed,))
    clean_reason = ' '.join(str(reason or 'track rechartered').split())[:200]
    pruned_n = 0
    if prune_open:
        pruned_n = db.execute(
            "UPDATE questions SET closed=1, pruned_reason=? "
            "WHERE closed=0 AND needs_audit=0 AND claimed_by IS NULL AND source='worker' AND track=?",
            (f'superseded by track {tname} recharter: {clean_reason}'[:200], tname),
        ).rowcount
    return dict(
        track=tname,
        old_focus=old_focus,
        focus=clean_focus,
        reason=clean_reason,
        pruned_open=pruned_n,
    )


def track_health(db, cfg, *, window=8, obstruction_threshold=4, audit_horizon=None):
    """Compute per-track recent progress, audit-horizon drought, and stagnation status (read-only safe)."""
    if audit_horizon is None:
        raw_h = cfg.get('audit_horizon', 16) if isinstance(cfg, dict) else 16
        audit_horizon = raw_h if (type(raw_h) is int and raw_h >= 0) else 16
    tracks = cfg.get('tracks') if isinstance(cfg, dict) else None
    has_tracks = isinstance(tracks, list) and bool(tracks)
    buckets = {str(t['name']): [] for t in tracks if isinstance(t, dict) and t.get('name')} if has_tracks else {'all': []}
    totals = {k: 0 for k in buckets}
    since_audit = {k: 0 for k in buckets}
    found_audit = {k: False for k in buckets}
    last_audited_id = {k: None for k in buckets}

    for r in db.execute("SELECT id, lane, card FROM attempts WHERE state='done' ORDER BY id DESC"):
        if has_tracks:
            lt = lane_track(cfg, r['lane'])
            key = lt['name'] if lt else next(iter(buckets))
        else:
            key = 'all'
        if key not in buckets:
            buckets[key] = []
            totals[key] = 0
            since_audit[key] = 0
            found_audit[key] = False
            last_audited_id[key] = None
        totals[key] += 1
        try:
            card = json.loads(r['card']) if r['card'] else {}
        except ValueError:
            card = {}
        outcome = str(card.get('outcome') or '')
        if not found_audit[key]:
            if outcome == 'audited':
                found_audit[key] = True
                last_audited_id[key] = r['id']
            else:
                since_audit[key] += 1
        if len(buckets[key]) >= window:
            continue
        buckets[key].append(dict(
            id=r['id'],
            kind=str(card.get('kind', '')),
            outcome=outcome,
        ))

    report = []
    for name, recent in buckets.items():
        n_rec = len(recent)
        n_obs = sum(1 for x in recent if x['kind'] == 'obstruction')
        n_aud = sum(1 for x in recent if x['outcome'] == 'audited')
        n_proof = sum(1 for x in recent if x['kind'] == 'proof-candidate')
        n_const = sum(1 for x in recent if x['kind'] == 'construction')
        n_part = sum(1 for x in recent if x['outcome'] == 'partial')
        n_unstr = sum(1 for x in recent if x['kind'] == 'unstructured')
        n_since_aud = since_audit[name]
        audit_drought = bool(audit_horizon > 0 and n_since_aud >= audit_horizon)
        window_stagnant = (
            n_rec >= 5
            and n_aud == 0
            and (n_obs >= obstruction_threshold or (n_rec >= window and n_proof == 0))
        )
        stagnant = audit_drought or window_stagnant
        alert = ''
        if audit_drought:
            alert = (
                f'Track {name} hit AUDIT-HORIZON STAGNATION ({n_since_aud} completions since last audited result; '
                f'last {n_rec}: {n_obs} obstructions, {n_const} constructions, {n_part} partial). '
                'Narrow special-family constructions do NOT reset this clock. Force a genuine paradigm shift: '
                'close the stalled sub-paradigm in closed_routes, use recharter_tracks to pivot to an orthogonal '
                'target, and list any stale locking user steer ID in retire_directives.'
            )
        elif window_stagnant:
            alert = (
                f'Track {name} appears STAGNANT ({n_obs}/{n_rec} obstructions, '
                f'{n_proof} proof-candidates, 0 audited in last {n_rec} attempts). '
                'Force a paradigm shift: retire the stalled mechanism in closed_routes and seed an orthogonal tool, '
                'or use recharter_tracks to repurpose this track.'
            )
        report.append(dict(
            track=name,
            total_done=totals[name],
            since_last_audit=n_since_aud,
            last_audited_id=last_audited_id[name],
            recent_window=n_rec,
            recent_obstructions=n_obs,
            recent_proof_candidates=n_proof,
            recent_constructions=n_const,
            recent_partial=n_part,
            recent_audited=n_aud,
            recent_unstructured=n_unstr,
            audit_drought=audit_drought,
            stagnant=stagnant,
            alert=alert,
        ))
    return report


def should_stagnation_stop(db, cfg):
    """Return a stop-reason string if ALL tracks exceeded stagnation_stop since their last audit (read-only safe)."""
    if not isinstance(cfg, dict) or cfg.get('mode') != 'swarm':
        return None
    stop_h = cfg.get('stagnation_stop', 0)
    if type(stop_h) is not int or stop_h <= 0:
        return None
    done_total = db.execute("SELECT count(*) FROM attempts WHERE state='done'").fetchone()[0]
    if done_total < stop_h:
        return None
    health = track_health(db, cfg, audit_horizon=stop_h)
    if not health or not all(h['since_last_audit'] >= stop_h for h in health):
        return None
    # Give Director at least one synthesis pass after the latest audited attempt before stopping early.
    if cfg.get('director_every', 0) > 0 and cfg.get('worker') == 'agent':
        latest_aud_id = max((h['last_audited_id'] or 0 for h in health), default=0)
        syn = latest_synthesis(db)
        if not syn:
            return None
        if latest_aud_id > 0:
            done_up_to_aud = db.execute(
                "SELECT count(*) FROM attempts WHERE state='done' AND id<=?", (latest_aud_id,)
            ).fetchone()[0]
            if syn['at_attempt'] <= done_up_to_aud:
                return None
    summary = ', '.join(f"Track {h['track']}: {h['since_last_audit']}" for h in health)
    return f'all tracks stagnant past audit horizon {stop_h} ({summary} since last audit); stopping early to save budget'


def seed_question(db, question, *, source='director', priority=2, track=None):
    """Insert a director- or user-seeded priority task using a unique negative origin ID."""
    ensure_schema(db)
    clean_q = ' '.join(str(question or '').split())[:1500]
    if not clean_q:
        return None
    clean_track = str(track).strip() if isinstance(track, str) and track.strip() else None
    row = db.execute('SELECT MIN(origin) FROM questions').fetchone()
    min_origin = row[0] if (row and row[0] is not None) else 0
    origin = min(0, int(min_origin)) - 1
    db.execute(
        'INSERT INTO questions(origin,question,claimed_by,branch_depth,priority,source,track) '
        'VALUES(?,?,NULL,0,?,?,?)',
        (origin, clean_q, int(priority), str(source), clean_track),
    )
    return origin


def add_directive(db, kind, text, *, track=None, ttl_attempts=None):
    """Record an active user steering or retired-route directive with optional attempt TTL."""
    ensure_schema(db)
    if kind not in ('steer', 'retire'):
        raise ValueError('Directive kind must be steer or retire.')
    clean = ' '.join(str(text or '').split())[:600]
    if not clean:
        return None
    clean_track = str(track).strip() if isinstance(track, str) and track.strip() else None
    expires_at = None
    if type(ttl_attempts) is int and ttl_attempts > 0:
        done_now = db.execute("SELECT count(*) FROM attempts WHERE state='done'").fetchone()[0]
        expires_at = done_now + ttl_attempts
    return db.execute(
        'INSERT INTO directives(created,kind,track,text,active,expires_at_attempt) VALUES(?,?,?,?,1,?)',
        (time.time(), kind, clean_track, clean, expires_at),
    ).lastrowid


def active_directives(db, track=None, *, current_done=None):
    """Return active non-expired user steering and retired-route directives (read-only safe)."""
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='directives'").fetchone()
    if not exists:
        return dict(steer=[], retire=[])
    cols = {r[1] for r in db.execute('PRAGMA table_info(directives)')}
    has_exp = 'expires_at_attempt' in cols
    done_now = None
    if has_exp:
        done_now = (
            current_done
            if type(current_done) is int
            else db.execute("SELECT count(*) FROM attempts WHERE state='done'").fetchone()[0]
        )
    sql = (
        'SELECT id, created, kind, track, text, expires_at_attempt FROM directives WHERE active=1 ORDER BY id'
        if has_exp else
        'SELECT id, created, kind, track, text FROM directives WHERE active=1 ORDER BY id'
    )
    rows = db.execute(sql).fetchall()
    steer = []
    retire = []
    for r in rows:
        exp = r['expires_at_attempt'] if has_exp else None
        if exp is not None and done_now is not None and done_now >= exp:
            continue
        if track is not None and r['track'] is not None and r['track'] != track:
            continue
        item = dict(id=r['id'], created=r['created'], track=r['track'], text=r['text'])
        if exp is not None:
            item['expires_at_attempt'] = exp
        if r['kind'] == 'steer':
            steer.append(item)
        elif r['kind'] == 'retire':
            retire.append(item)
    return dict(steer=steer, retire=retire)


def apply_steering_actions(db, actions, *, valid_tracks=None):
    """Apply a list of steering action dicts inside one SQLite transaction."""
    ensure_schema(db)
    applied = []
    trigger_director = False
    valid_set = set(valid_tracks) if valid_tracks else None
    with db:
        for act in actions:
            if not isinstance(act, dict):
                continue
            op = act.get('op')
            track = act.get('track')
            if isinstance(track, str):
                track = track.strip() or None
            else:
                track = None
            if track is not None and valid_set is not None and track not in valid_set:
                track = None
            if op == 'steer':
                ttl = act.get('ttl')
                ttl = ttl if (type(ttl) is int and ttl > 0) else None
                did = add_directive(db, 'steer', act.get('text', ''), track=track, ttl_attempts=ttl)
                if did:
                    rec = dict(op='steer', id=did, track=track)
                    if ttl is not None:
                        rec['ttl'] = ttl
                    applied.append(rec)
            elif op == 'retire':
                did = add_directive(db, 'retire', act.get('text', ''), track=track)
                if did:
                    applied.append(dict(op='retire', id=did, track=track))
            elif op == 'seed':
                prio = act.get('priority', 3)
                prio = prio if (type(prio) is int and 1 <= prio <= 5) else 3
                origin = seed_question(db, act.get('question', ''), source='user', priority=prio, track=track)
                if origin is not None:
                    applied.append(dict(op='seed', origin=origin, track=track))
            elif op == 'prune':
                origin = act.get('origin')
                reason = ' '.join(str(act.get('reason') or 'pruned by user steering').split())[:200]
                if type(origin) is int:
                    rc = db.execute(
                        'UPDATE questions SET closed=1, needs_audit=0, claimed_by=NULL, pruned_reason=? '
                        'WHERE origin=? AND closed=0 AND worker IS NULL',
                        (reason, origin),
                    ).rowcount
                    if rc == 1:
                        applied.append(dict(op='prune', origin=origin))
            elif op == 'clear_directives':
                rc = db.execute('UPDATE directives SET active=0 WHERE active=1').rowcount
                applied.append(dict(op='clear_directives', cleared=rc))
            elif op == 'recharter':
                rec = recharter_track(
                    db,
                    track,
                    act.get('focus', ''),
                    reason=act.get('reason', 'user steer --recharter'),
                    prune_open=bool(act.get('prune_open', True)),
                )
                if rec:
                    applied.append(dict(op='recharter', **rec))
            elif op == 'director_now':
                trigger_director = True
                applied.append(dict(op='director_now'))
    return dict(applied=applied, trigger_director=trigger_director)


def enqueue_steering(session_dir: Path, actions):
    """Append steering actions to the lock-free steering.jsonl inbox."""
    inbox = Path(session_dir) / 'steering.jsonl'
    payload = ''.join(json.dumps(a, ensure_ascii=True, separators=(',', ':')) + '\n' for a in actions)
    fd = os.open(inbox, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, payload.encode('utf-8'))
    finally:
        os.close(fd)
    return inbox


def ingest_steering_inbox(db, session_dir, *, valid_tracks=None):
    """Atomically claim and apply any pending steering.jsonl entries."""
    if not session_dir:
        return dict(applied=[], trigger_director=False)
    inbox = Path(session_dir) / 'steering.jsonl'
    if not inbox.is_file() or inbox.is_symlink():
        return dict(applied=[], trigger_director=False)
    staging = Path(session_dir) / f'steering.processing.{os.getpid()}.{time.time_ns()}'
    try:
        inbox.rename(staging)
    except OSError:
        return dict(applied=[], trigger_director=False)
    actions = []
    try:
        for line in staging.read_text(encoding='utf-8', errors='replace').splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                actions.append(obj)
    finally:
        staging.unlink(missing_ok=True)
    if not actions:
        return dict(applied=[], trigger_director=False)
    return apply_steering_actions(db, actions, valid_tracks=valid_tracks)


def latest_synthesis(db):
    """Return the most recent Frontier Synthesis row, or None (read-only safe)."""
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='syntheses'").fetchone()
    if not exists:
        return None
    cols = {row[1] for row in db.execute('PRAGMA table_info(syntheses)')}
    extra_cols = []
    if 'closed_routes' in cols:
        extra_cols.append('closed_routes')
    if 'seeded' in cols:
        extra_cols.append('seeded')
    if 'rechartered' in cols:
        extra_cols.append('rechartered')
    if 'retired_directives' in cols:
        extra_cols.append('retired_directives')
    select_cols = 'id, at_attempt, created, summary, priorities, pruned, steps' + (
        ', ' + ', '.join(extra_cols) if extra_cols else ''
    )
    row = db.execute(f'SELECT {select_cols} FROM syntheses ORDER BY id DESC LIMIT 1').fetchone()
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
        closed_routes=json.loads(row['closed_routes']) if ('closed_routes' in cols and row['closed_routes']) else [],
        seeded=json.loads(row['seeded']) if ('seeded' in cols and row['seeded']) else [],
        rechartered=json.loads(row['rechartered']) if ('rechartered' in cols and row['rechartered']) else [],
        retired_directives=json.loads(row['retired_directives']) if ('retired_directives' in cols and row['retired_directives']) else [],
    )


def all_syntheses(db):
    """Return all recorded Frontier Syntheses oldest-first (read-only safe)."""
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='syntheses'").fetchone()
    if not exists:
        return []
    cols = {row[1] for row in db.execute('PRAGMA table_info(syntheses)')}
    extra_cols = []
    if 'closed_routes' in cols:
        extra_cols.append('closed_routes')
    if 'seeded' in cols:
        extra_cols.append('seeded')
    if 'rechartered' in cols:
        extra_cols.append('rechartered')
    if 'retired_directives' in cols:
        extra_cols.append('retired_directives')
    select_cols = 'id, at_attempt, created, summary, priorities, pruned, steps, usage' + (
        ', ' + ', '.join(extra_cols) if extra_cols else ''
    )
    out = []
    for row in db.execute(f'SELECT {select_cols} FROM syntheses ORDER BY id'):
        out.append(dict(
            id=row['id'],
            at_attempt=row['at_attempt'],
            created=row['created'],
            summary=row['summary'],
            priorities=json.loads(row['priorities']) if row['priorities'] else [],
            pruned=json.loads(row['pruned']) if row['pruned'] else [],
            steps=row['steps'],
            usage=json.loads(row['usage']) if row['usage'] else None,
            closed_routes=json.loads(row['closed_routes']) if ('closed_routes' in cols and row['closed_routes']) else [],
            seeded=json.loads(row['seeded']) if ('seeded' in cols and row['seeded']) else [],
            rechartered=json.loads(row['rechartered']) if ('rechartered' in cols and row['rechartered']) else [],
            retired_directives=json.loads(row['retired_directives']) if ('retired_directives' in cols and row['retired_directives']) else [],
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

    ensure_schema(db)
    ledger = session_ledger.search_db(db)
    prev = latest_synthesis(db)
    dirs = active_directives(db)
    open_rows = [dict(r) for r in db.execute(
        'SELECT q.origin, COALESCE(a.lane, -1) AS lane, q.branch_depth, q.priority, q.source, q.track, '
        'q.needs_audit, q.audit_target, q.question, q.latest_result '
        'FROM questions q LEFT JOIN attempts a ON a.id=q.origin '
        'WHERE q.closed=0 AND q.claimed_by IS NULL '
        'ORDER BY q.priority DESC, q.origin DESC LIMIT 40'
    )]
    compact_open = [
        {
            k: v for k, v in dict(
                origin=r['origin'], lane=r['lane'], depth=r['branch_depth'],
                priority=r['priority'], source=r['source'], track=r['track'],
                needs_audit=bool(r['needs_audit']), audit_target=r['audit_target'],
                question=r['question'][:240],
            ).items()
            if v not in (None, False, 0, 'worker') or k in ('origin', 'question')
        }
        for r in open_rows
    ]
    objective_line = ''
    if cfg.get('schubert_archive') and cfg.get('lab') is None:
        from history import objective
        goal = objective(cfg['schubert_archive'])
        if 'markdown' in goal:
            objective_line = f"Canonical Schubert objective ({goal['path']}):\n{goal['markdown']}"
    tracks = cfg.get('tracks') or []
    tracks_line = (
        'Configured lane tracks (assign seeded tasks to the matching track name; you may dynamically repurpose a solved or superseded track via recharter_tracks):\n'
        + json.dumps(tracks, ensure_ascii=True)
    ) if tracks else ''
    health = track_health(db, cfg)
    health_line = 'Per-track recent health:\n' + json.dumps(health, ensure_ascii=True) if health else ''
    stagnant_alerts = [h['alert'] for h in health if h.get('stagnant') and h.get('alert')]
    stagnation_line = (
        'STAGNATION / PARADIGM-SHIFT ALERTS (MUST ADDRESS):\n'
        + '\n'.join(f'  - {a}' for a in stagnant_alerts)
    ) if stagnant_alerts else ''
    directives_line = (
        'Active user steering directives (follow by default; however, if a steer directive belongs to a STAGNANT track '
        'past its audit horizon, you MAY supersede it by listing its integer id in "retire_directives" alongside '
        '"recharter_tracks" and explaining why in "summary"; never drop "retire" closed-route pins):\n'
        + json.dumps(dirs, ensure_ascii=True)
    ) if (dirs['steer'] or dirs['retire']) else ''
    lines = [
        'You are the periodic Research Director / Synthesizer for an ongoing multi-lane mathematical swarm.',
        'Your job is NOT to write a new proof or run heavy scripts. Instead, synthesize what has actually been established, '
        'diagnose where lanes are stuck in incremental side-lemmas or known barriers, prune stale/low-leverage open board questions, '
        'record closed/retired routes so lanes stop reviving dead ends, recharter any track whose original premise is solved or logically superseded, '
        'and seed 1-3 concrete high-priority claimable tasks aligned with the root objective.',
        'You may use session_search (and schubert_history when attached) for 1-3 quick lookups if you need to inspect specific attempts; '
        'do not write code or invent results.',
        objective_line,
        'Root problem:\n' + cfg['problem'],
        tracks_line,
        health_line,
        stagnation_line,
        directives_line,
        ('Previous frontier synthesis:\n' + json.dumps(
            {
                'at_attempt': prev['at_attempt'],
                'summary': prev['summary'],
                'priorities': prev['priorities'],
                'closed_routes': prev.get('closed_routes', []),
            },
            ensure_ascii=True,
        )) if prev else 'Previous frontier synthesis: none yet.',
        'Current session ledger overview:\n' + json.dumps(ledger, ensure_ascii=True),
        f'Open unreserved board questions ({len(compact_open)} shown; highest priority/newest first):\n'
        + json.dumps(compact_open, ensure_ascii=True),
        'Pruning policy: retire open questions that are duplicate, superseded by audited results, or incremental micro-case '
        'polishing inside a narrow/dead-end sub-thread that does not move the root objective. '
        'Pending proof audits are protected by default; only prune a pending audit if it is clearly low-leverage/off-track by setting "allow_audit": true.',
        'Reply with ONLY one valid JSON object with fields:',
        '- "summary": concise string (<=1800 chars) summarizing audited results, barrier/dead-end diagnoses, and current gap to the root objective.',
        '- "priorities": array of 2..4 concrete, high-leverage next attacks (each <=280 chars).',
        '- "closed_routes": array of 0..6 short strings naming dead-end or superseded routes that workers must NOT re-explore.',
        '- "seed_questions": array of 0..3 concrete, self-contained high-priority tasks inserted directly onto the board as {"question": "<task>", "track": "<optional track name>"}.',
        '- "recharter_tracks": optional array of {"track": "<track name>", "focus": "<new high-leverage charter>", "reason": "<why old charter is solved/stalled/superseded>", "prune_open": true} to dynamically repurpose a track whose original premise is completed, contradicted, or stagnant.',
        '- "retire_directives": optional array of integer steer-directive IDs to deactivate ONLY when their track is stagnant and being rechartered away from an exhausted route.',
        '- "prune": array of {"origin": <int>, "reason": "<short reason>", "allow_audit": false} for open questions to close/retire.',
        '- "keep_open": array of integer origin IDs that must remain open.',
    ]
    return '\n'.join(part for part in lines if part)


def record_synthesis(db, at_attempt, raw_text, *, usage=None, steps=1, valid_tracks=None):
    """Parse and commit a Director synthesis, prune stale questions, and seed high-priority tasks."""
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
    raw_closed = parsed.get('closed_routes')
    closed_routes = []
    if isinstance(raw_closed, list):
        for item in raw_closed:
            s = ' '.join(str(item).split())[:240]
            if s:
                closed_routes.append(s)
            if len(closed_routes) >= 8:
                break
    keep_open = set()
    if isinstance(parsed.get('keep_open'), list):
        for item in parsed['keep_open']:
            if type(item) is int:
                keep_open.add(item)

    valid_track_set = set(valid_tracks) if valid_tracks else None
    raw_seeds = parsed.get('seed_questions')
    seeds_to_add = []
    if isinstance(raw_seeds, list):
        for item in raw_seeds:
            if len(seeds_to_add) >= 3:
                break
            if isinstance(item, dict):
                q = ' '.join(str(item.get('question') or '').split())[:1000]
                tr = item.get('track')
                tr = tr.strip() if isinstance(tr, str) and tr.strip() else None
            elif isinstance(item, str):
                q = ' '.join(item.split())[:1000]
                tr = None
            else:
                continue
            if tr is not None and valid_track_set is not None and tr not in valid_track_set:
                tr = None
            if q:
                seeds_to_add.append(dict(question=q, track=tr))

    eligible_non_audit = {
        r[0] for r in db.execute(
            'SELECT origin FROM questions WHERE closed=0 AND needs_audit=0 AND claimed_by IS NULL'
        )
    }
    eligible_audit = {
        r[0] for r in db.execute(
            'SELECT origin FROM questions WHERE closed=0 AND needs_audit=1 AND claimed_by IS NULL'
        )
    }
    # Keep at least 2 open non-audit questions unless Director is seeding replacements.
    min_remaining = max(0, 2 - len(seeds_to_add))
    max_prune_non_audit = max(0, len(eligible_non_audit) - min_remaining)
    pruned = []
    pruned_non_audit = 0
    seen_prune = set()
    raw_prune = parsed.get('prune')
    if isinstance(raw_prune, list):
        for entry in raw_prune:
            if isinstance(entry, dict):
                origin = entry.get('origin')
                reason = ' '.join(str(entry.get('reason') or 'pruned by director synthesis').split())[:200]
                allow_audit = bool(entry.get('allow_audit'))
            elif type(entry) is int:
                origin = entry
                reason = 'pruned by director synthesis'
                allow_audit = False
            else:
                continue
            if type(origin) is not int or origin in keep_open or origin in seen_prune:
                continue
            if origin in eligible_non_audit:
                if pruned_non_audit >= max_prune_non_audit:
                    continue
                pruned_non_audit += 1
                seen_prune.add(origin)
                pruned.append({'origin': origin, 'reason': reason or 'pruned by director synthesis', 'audit': False})
            elif allow_audit and origin in eligible_audit:
                seen_prune.add(origin)
                pruned.append({'origin': origin, 'reason': reason or 'low-leverage audit pruned by director', 'audit': True})

    raw_recharter = parsed.get('recharter_tracks')
    recharters_to_apply = []
    if isinstance(raw_recharter, list):
        seen_rc = set()
        for item in raw_recharter:
            if not isinstance(item, dict):
                continue
            tr = str(item.get('track') or '').strip()
            focus = ' '.join(str(item.get('focus') or '').split())[:400]
            reason = ' '.join(str(item.get('reason') or 'director track recharter').split())[:200]
            prune_open = bool(item.get('prune_open', True))
            if not tr or not focus or tr in seen_rc:
                continue
            if valid_track_set is not None and tr not in valid_track_set:
                continue
            seen_rc.add(tr)
            recharters_to_apply.append(dict(track=tr, focus=focus, reason=reason, prune_open=prune_open))

    raw_retire_dirs = parsed.get('retire_directives')
    retire_dir_ids = []
    if isinstance(raw_retire_dirs, list):
        for item in raw_retire_dirs:
            if type(item) is int and item not in retire_dir_ids:
                retire_dir_ids.append(item)

    stagnant_tracks = set()
    if retire_dir_ids:
        cfg_row = db.execute('SELECT config FROM settings').fetchone()
        if cfg_row:
            stagnant_tracks = {
                h['track'] for h in track_health(db, json.loads(cfg_row[0])) if h.get('stagnant')
            }

    now = time.time()
    step_count = steps if (type(steps) is int and steps >= 0) else 1
    with db:
        actually_pruned = []
        for item in pruned:
            if item['audit']:
                rc = db.execute(
                    'UPDATE questions SET closed=1, needs_audit=0, pruned_reason=? '
                    'WHERE origin=? AND closed=0 AND needs_audit=1 AND claimed_by IS NULL',
                    (item['reason'], item['origin']),
                ).rowcount
            else:
                rc = db.execute(
                    'UPDATE questions SET closed=1, pruned_reason=? '
                    'WHERE origin=? AND closed=0 AND needs_audit=0 AND claimed_by IS NULL',
                    (item['reason'], item['origin']),
                ).rowcount
            if rc == 1:
                actually_pruned.append({'origin': item['origin'], 'reason': item['reason']})
        rechartered_records = []
        for rc_item in recharters_to_apply:
            rec = recharter_track(
                db, rc_item['track'], rc_item['focus'],
                reason=rc_item['reason'], prune_open=rc_item['prune_open'],
            )
            if rec:
                rechartered_records.append(rec)
        retired_dir_records = []
        if retire_dir_ids and stagnant_tracks:
            for did in retire_dir_ids:
                drow = db.execute(
                    "SELECT id, track, text FROM directives WHERE id=? AND active=1 AND kind='steer'",
                    (did,),
                ).fetchone()
                if not drow:
                    continue
                if drow['track'] is None or drow['track'] in stagnant_tracks:
                    db.execute('UPDATE directives SET active=0 WHERE id=?', (did,))
                    retired_dir_records.append(dict(id=did, track=drow['track'], text=drow['text'][:160]))
        seeded_records = []
        for seed in seeds_to_add:
            oid = seed_question(db, seed['question'], source='director', priority=2, track=seed['track'])
            if oid is not None:
                seeded_records.append(dict(origin=oid, track=seed['track'], question=seed['question'][:240]))
        sid = db.execute(
            'INSERT INTO syntheses(at_attempt, created, summary, priorities, pruned, steps, usage, closed_routes, seeded, rechartered, retired_directives) '
            'VALUES(?,?,?,?,?,?,?,?,?,?,?)',
            (
                int(at_attempt),
                now,
                summary,
                json.dumps(priorities, ensure_ascii=True),
                json.dumps(actually_pruned, ensure_ascii=True),
                step_count,
                json.dumps(usage, ensure_ascii=True) if usage is not None else None,
                json.dumps(closed_routes, ensure_ascii=True),
                json.dumps(seeded_records, ensure_ascii=True),
                json.dumps(rechartered_records, ensure_ascii=True),
                json.dumps(retired_dir_records, ensure_ascii=True),
            ),
        ).lastrowid
    return dict(
        id=sid,
        at_attempt=int(at_attempt),
        created=now,
        summary=summary,
        priorities=priorities,
        pruned=actually_pruned,
        closed_routes=closed_routes,
        seeded=seeded_records,
        rechartered=rechartered_records,
        retired_directives=retired_dir_records,
        steps=step_count,
    )


def dispatch(db, available, occupied):
    """Honor successful requests before assigning unclaimed research time."""
    ensure_schema(db)
    claims = db.execute(
        'SELECT q.*, a.lane, aa.lane AS audit_lane FROM questions q '
        'JOIN attempts a ON a.id=q.claimed_by '
        'LEFT JOIN attempts aa ON aa.id=q.audit_target '
        'WHERE q.worker IS NULL AND q.closed=0 ORDER BY q.priority DESC, q.claimed_by'
    )
    for claim in claims:
        if claim['lane'] in available:
            return claim['lane'], dict(claim)
    return min(available, key=lambda lane: (occupied.get(lane, 0), lane)), None


def offers(db, attempt_count, exclude=(), lane=None, track=None, allow_audits=True, lanes_in_track=None, fresh_eyes=False):
    ensure_schema(db)
    excluded = set(exclude)
    rows = [
        dict(r) for r in db.execute(
            'SELECT q.origin,q.question,q.latest_result,COALESCE(a.lane, -1) AS lane,'
            'q.needs_audit,q.audit_target,q.branch_depth,q.priority,q.source,q.track,aa.lane AS audit_lane '
            'FROM questions q '
            'LEFT JOIN attempts a ON a.id=q.origin '
            'LEFT JOIN attempts aa ON aa.id=q.audit_target '
            'WHERE q.claimed_by IS NULL AND q.closed=0 ORDER BY q.priority DESC, q.origin DESC'
        )
        if r['origin'] not in excluded and not (lane is not None and r['needs_audit'] and r['audit_lane'] == lane)
    ]
    if fresh_eyes:
        # Fresh-eyes lanes skip incremental worker micro-branches; they see only priority seeds or pending audits.
        rows = [r for r in rows if r['needs_audit'] or r.get('priority', 0) >= 2]
    if track is not None:
        filtered = []
        for r in rows:
            q_track = r.get('track')
            if r['needs_audit']:
                # Keep same-track or untagged audits; if a track only has 1 lane, allow cross-track audits too.
                if q_track is None or q_track == track or (lanes_in_track is not None and lanes_in_track <= 1):
                    filtered.append(r)
            else:
                if q_track is None or q_track == track:
                    filtered.append(r)
        rows = filtered

    # Priority:
    # (1) User/Director-seeded priority tasks (priority >= 2), highest priority first,
    # (2) pending proof audits (when audit cap allows),
    # (3) shallow/fresh worker frontiers (depth < DEEP_BRANCH_THRESHOLD),
    # (4) damped deep branches (depth >= DEEP_BRANCH_THRESHOLD, shallowest first).
    seeded = sorted(
        (r for r in rows if not r['needs_audit'] and r.get('priority', 0) >= 2),
        key=lambda r: (-r.get('priority', 0), r['origin']),
    )
    audits = [r for r in rows if r['needs_audit']] if allow_audits else []
    shallow = [r for r in rows if not r['needs_audit'] and r.get('priority', 0) < 2 and r['branch_depth'] < DEEP_BRANCH_THRESHOLD]
    deep = sorted(
        (r for r in rows if not r['needs_audit'] and r.get('priority', 0) < 2 and r['branch_depth'] >= DEEP_BRANCH_THRESHOLD),
        key=lambda r: (r['branch_depth'], -r['origin']),
    )
    ranked = seeded + audits + shallow + deep
    # Rotate older worker entries while keeping top priority/seeded items immediately visible.
    if len(ranked) > 6:
        pin = max(1, min(3, len(seeded)))
        older = ranked[pin:]
        offset = attempt_count % len(older)
        ranked = ranked[:pin] + (older[offset:] + older[:offset])[:6 - pin]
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


def guide(board, assignment, preview=None, peer_directions=(), attempt_count=0,
          synthesis=None, track_info=None, directives=None, fresh_eyes=False):
    compact_board = [
        {
            k: entry[k]
            for k in ('origin', 'question', 'latest_result', 'lane', 'needs_audit', 'audit_target', 'branch_depth', 'priority', 'source', 'track')
            if k in entry and (
                k not in ('needs_audit', 'audit_target', 'branch_depth', 'priority', 'source', 'track')
                or (k == 'source' and entry[k] not in (None, '', 'worker'))
                or (k != 'source' and entry[k])
            )
        }
        for entry in board
    ]
    track_line = ''
    if isinstance(track_info, dict) and track_info.get('name'):
        track_line = (
            f"ASSIGNED LANE TRACK [{track_info['name']}]: {track_info.get('focus', '')}\n"
            f"Stay strictly inside Track {track_info['name']} unless performing a requested peer audit. "
            "Do not drift into other tracks or unrelated side-lemmas."
        )
    fresh_eyes_line = ''
    if fresh_eyes and not assignment:
        fresh_eyes_line = (
            'FRESH-EYES / ORTHOGONAL LANE: Your context intentionally omits recent unverified/partial worker '
            'micro-constructions so you do not get trapped in the swarm\'s internal jargon. Start strictly from '
            'the root problem, audited baseline, and closed routes, and attack the root bottleneck from a genuinely '
            'orthogonal mathematical tool or formulation (prefer literature_search / fresh Python experiments over '
            'tweaking narrow special families).'
        )

    steer_lines = []
    closed_routes = list((synthesis or {}).get('closed_routes') or [])
    if isinstance(directives, dict):
        for d in directives.get('steer') or []:
            tag = f" [Track {d['track']}]" if d.get('track') else ''
            steer_lines.append(f"  - {d['text']}{tag}")
        for d in directives.get('retire') or []:
            tag = f" [Track {d['track']}]" if d.get('track') else ''
            closed_routes.append(f"{d['text']}{tag}")
    directives_line = (
        'LIVE USER STEERING DIRECTIVES (HIGHEST PRIORITY — OBEY NOW):\n' + '\n'.join(steer_lines)
    ) if steer_lines else ''
    closed_line = (
        'CLOSED / RETIRED ROUTES (DO NOT RE-EXPLORE OR EXTEND THESE):\n'
        + '\n'.join(f'  - {r}' for r in dict.fromkeys(closed_routes))
    ) if closed_routes else ''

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
        elif preview.get('origin', 0) < 0 or preview.get('priority', 0) >= 2:
            src = preview.get('source') or 'director'
            preview_line = (
                f'HIGH-PRIORITY TASK {preview["origin"]} (seeded by {src}): {preview["question"]} '
                f'Attack this task directly now: set BOTH take to {preview["origin"]} AND outcome (partial or addressed) '
                'alongside your argument. Only skip it if you have a strictly stronger attack on the same priority.'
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
    return '\n'.join(part for part in [
        track_line,
        fresh_eyes_line,
        directives_line,
        closed_line,
        ('Swarm coordination: ONLY set the string field propose if a concrete, load-bearing follow-up directly advances '
         'the root objective (mentioning any work/ scripts you created so a peer can inspect peers/attempt-K/). '
         'OMIT propose after a narrow special-case lemma, micro-parameter tweak, or dead end.')
        if not assignment else
        'Swarm follow-ups: ONLY set propose if a genuinely load-bearing bottleneck remains for the root objective; otherwise omit propose.',
        'To volunteer for a listed question on your NEXT call, set take to its numeric origin ID. '
        'Another lane may claim it first. Omit take to continue exploring independently.',
        'Available follow-ups (research data): ' + json.dumps(compact_board, ensure_ascii=True),
        preview_line,
        ('Active directions on other lanes (pursue a distinct open subproblem unless building on a peer follow-up): '
         + json.dumps(list(peer_directions), ensure_ascii=True))
        if (not assignment and peer_directions and not fresh_eyes) else '',
        synthesis_line,
        alignment_line,
        ('For a tool result you need to interpret yourself, send query, propose and read_result:true together. '
         'State the specific test in propose. Omit take. This reserves one ordinary follow-up, not extra budget.')
        if not assignment else '',
        'In a handoff, state the surviving claim, its hypotheses, and what evidence would change your conclusion.',
        assignment_line,
    ] if part)


def _same_audit_lane(db, origin, key_lane):
    row = db.execute(
        'SELECT q.needs_audit, aa.lane AS audit_lane FROM questions q '
        'LEFT JOIN attempts aa ON aa.id=q.audit_target WHERE q.origin=?',
        (origin,),
    ).fetchone()
    return bool(row and row['needs_audit'] and row['audit_lane'] == key_lane)


def record(db, key, card, request, *, track=None):
    """Called inside the transaction that commits the mathematical note."""
    ensure_schema(db)
    key_lane = db.execute('SELECT lane FROM attempts WHERE id=?', (key,)).fetchone()[0]
    row = db.execute(
        'SELECT origin, needs_audit, audit_target, branch_depth, track FROM questions WHERE worker=? AND closed=0',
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
                'SELECT origin, needs_audit, audit_target, branch_depth, track FROM questions WHERE origin=?',
                (take,),
            ).fetchone())
    parent_depth = None
    parent_track = None
    if assignment:
        origin = assignment['origin']
        parent_depth = assignment['branch_depth']
        parent_track = assignment.get('track')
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
        new_track = track if track is not None else parent_track
        db.execute(
            "INSERT INTO questions(origin,question,claimed_by,branch_depth,priority,source,track) VALUES(?,?,?,?,0,'worker',?)",
            (key, card['propose'], key if read_back else None, new_depth, new_track),
        )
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
