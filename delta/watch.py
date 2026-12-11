"""Read-only htop-style live terminal dashboard for Delta research sessions."""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import sqlite3
import sys
import textwrap
import time
from urllib.parse import quote

try:
    import fcntl
    import termios
    import tty
except ImportError:  # pragma: no cover - POSIX workspace
    fcntl = None
    termios = None
    tty = None

import archive
import swarm

VALID_FILTERS = ('all', 'audited', 'obstruction', 'unverified', 'failed')
_ANSI_RE = re.compile(r'\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)')
_CTRL_RE = re.compile(r'[\x00-\x1f\x7f-\x9f]+')


def sanitize(text):
    """Strip terminal escape sequences and control chars from untrusted text."""
    if text is None:
        return ''
    s = _ANSI_RE.sub('', str(text))
    return _CTRL_RE.sub(' ', s).strip()


def sanitize_multiline(text):
    """Keep newlines for detail views while stripping escapes and other controls."""
    if text is None:
        return ''
    s = _ANSI_RE.sub('', str(text)).replace('\r\n', '\n').replace('\r', '\n')
    out = []
    for line in s.split('\n'):
        out.append(_CTRL_RE.sub(' ', line))
    return '\n'.join(out)


def fmt_duration(seconds):
    if seconds is None or seconds < 0:
        return '--'
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h > 0:
        return f'{h}h{m:02d}m'
    if m > 0:
        return f'{m}m{sec:02d}s'
    return f'{sec}s'


def fmt_tokens(count):
    if not count:
        return '0'
    if count >= 1_000_000:
        return f'{count / 1_000_000:.2f}M'
    if count >= 1_000:
        return f'{count / 1_000:.1f}k'
    return str(int(count))


def find_latest_session(sessions_dir: Path):
    """Return the name of the most recently modified session, or None."""
    if not sessions_dir.is_dir():
        return None
    best_name = None
    best_mtime = -1.0
    for db_path in sessions_dir.glob('*/archive.sqlite'):
        if not db_path.is_file() or db_path.is_symlink():
            continue
        mtime = db_path.stat().st_mtime
        log_path = db_path.parent / 'run.log'
        if log_path.is_file() and not log_path.is_symlink():
            mtime = max(mtime, log_path.stat().st_mtime)
        if mtime > best_mtime:
            best_mtime = mtime
            best_name = db_path.parent.name
    return best_name


def _open_readonly(path: Path):
    if path.is_symlink() or not path.is_file():
        raise ValueError('Session database must be a regular non-symlink file.')
    uri = f'file:{quote(str(path.resolve()))}?mode=ro'
    db = sqlite3.connect(uri, uri=True, timeout=2.0)
    db.row_factory = sqlite3.Row
    return db


def parse_run_log(log_path: Path, max_bytes=512 * 1024):
    """Parse delta-progress events from run.log without blocking or modifying it."""
    info = dict(
        exists=False,
        mtime=None,
        live_attempts={},
        director=None,
        backoff=None,
        tools=dict(literature_search=0, schubert_history=0, session_search=0),
    )
    if not log_path.is_file() or log_path.is_symlink():
        return info
    try:
        st = log_path.stat()
        info['exists'] = True
        info['mtime'] = st.st_mtime
        with log_path.open('rb') as f:
            # Count tool invocations across the whole file in bounded chunks for accurate totals.
            full_tools = info['tools']
            while True:
                chunk = f.read(262144)
                if not chunk:
                    break
                for tname in ('literature_search', 'schubert_history', 'session_search'):
                    bname = tname.encode('ascii')
                    full_tools[tname] += chunk.count(b'"tool":"' + bname + b'"') + chunk.count(b'"tool": "' + bname + b'"')
            # Read tail for live per-attempt state.
            tail_offset = max(0, st.st_size - max_bytes)
            f.seek(tail_offset)
            tail = f.read(max_bytes).decode('utf-8', errors='replace')
    except OSError:
        return info

    lines = tail.splitlines()
    if tail_offset > 0 and lines:
        lines = lines[1:]

    live = info['live_attempts']
    for line in lines:
        if not line.startswith('delta-progress:'):
            continue
        raw = line[len('delta-progress:'):].strip()
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        etype = ev.get('type')
        if ev.get('role') == 'director' or etype in ('director_start', 'director_done', 'director_failed'):
            if etype == 'director_start':
                info['director'] = dict(
                    active=True,
                    at_attempt=ev.get('atAttempt'),
                    step=0,
                    max_steps=ev.get('maxSteps', 4),
                    tool='',
                    target='',
                )
            elif etype in ('director_done', 'director_failed'):
                info['director'] = None
            elif info['director']:
                if etype == 'step':
                    info['director']['step'] = ev.get('step', info['director']['step'])
                    info['director']['max_steps'] = ev.get('maxSteps', info['director']['max_steps'])
                elif etype == 'tool':
                    info['director']['tool'] = sanitize(ev.get('tool', ''))
                    info['director']['target'] = sanitize(ev.get('target', ''))
            continue

        if etype == 'backoff':
            info['backoff'] = dict(
                seconds=ev.get('seconds'),
                code=sanitize(ev.get('code', '')),
                consecutive=ev.get('consecutive'),
            )
            continue

        att = ev.get('attempt')
        if not isinstance(att, int):
            continue
        if etype == 'attempt_start':
            live[att] = dict(
                attempt=att,
                lane=ev.get('lane'),
                step=0,
                max_steps=ev.get('maxSteps', 16),
                wrapping_up=False,
                tool='starting',
                target='',
            )
            info['backoff'] = None
        elif etype == 'step':
            st_rec = live.setdefault(att, dict(attempt=att, lane=ev.get('lane'), step=0, max_steps=16, wrapping_up=False, tool='thinking', target=''))
            st_rec['step'] = ev.get('step', st_rec['step'])
            st_rec['max_steps'] = ev.get('maxSteps', st_rec['max_steps'])
            st_rec['wrapping_up'] = bool(ev.get('wrappingUp'))
            if st_rec['wrapping_up']:
                st_rec['tool'] = 'wrapping_up'
                st_rec['target'] = ''
            else:
                st_rec['tool'] = 'thinking'
                st_rec['target'] = ''
        elif etype == 'tool':
            st_rec = live.setdefault(att, dict(attempt=att, lane=ev.get('lane'), step=0, max_steps=16, wrapping_up=False, tool='', target=''))
            if ev.get('step') is not None:
                st_rec['step'] = ev.get('step')
            if ev.get('maxSteps') is not None:
                st_rec['max_steps'] = ev.get('maxSteps')
            st_rec['tool'] = sanitize(ev.get('tool', ''))
            st_rec['target'] = sanitize(ev.get('target', ''))
        elif etype in ('attempt_done', 'attempt_failed'):
            live.pop(att, None)

    return info


def _writer_is_active(session_dir: Path):
    """Non-intrusively probe whether a writer process currently holds writer.lock."""
    if fcntl is None:
        return None
    lock_path = session_dir / 'writer.lock'
    if not lock_path.is_file() or lock_path.is_symlink():
        return None
    try:
        with lock_path.open('r') as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(f, fcntl.LOCK_UN)
            return False
    except OSError:
        return None


def load_snapshot(session_dir: Path, now=None):
    """Build a complete read-only snapshot of a session from archive.sqlite + run.log."""
    now = time.time() if now is None else float(now)
    db_path = session_dir / 'archive.sqlite'
    log_info = parse_run_log(session_dir / 'run.log')

    with closing(_open_readonly(db_path)) as db:
        cfg_row = db.execute('SELECT config FROM settings').fetchone()
        if not cfg_row:
            raise ValueError('Session settings missing.')
        cfg = json.loads(cfg_row['config'])
        rows = db.execute(
            'SELECT id, lane, started, ended, state, card, checks, usage, error FROM attempts ORDER BY id'
        ).fetchall()

        open_questions = 0
        audit_pending = 0
        seeded_open = 0
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='questions'").fetchone():
            cols = {r[1] for r in db.execute('PRAGMA table_info(questions)')}
            has_prio = 'priority' in cols
            if 'needs_audit' in cols:
                q_sql = 'SELECT needs_audit, priority FROM questions WHERE closed=0' if has_prio else 'SELECT needs_audit, 0 AS priority FROM questions WHERE closed=0'
                for qr in db.execute(q_sql):
                    if qr['needs_audit']:
                        audit_pending += 1
                    else:
                        open_questions += 1
                        if qr['priority'] >= 2:
                            seeded_open += 1
            else:
                open_questions = db.execute('SELECT count(*) FROM questions WHERE closed=0').fetchone()[0]

        directives = swarm.active_directives(db)
        track_health = swarm.track_health(db, cfg) if cfg.get('mode') == 'swarm' else []
        syntheses = []
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='syntheses'").fetchone():
            syn_cols = {r[1] for r in db.execute('PRAGMA table_info(syntheses)')}
            extra = (
                (', closed_routes' if 'closed_routes' in syn_cols else '')
                + (', seeded' if 'seeded' in syn_cols else '')
                + (', rechartered' if 'rechartered' in syn_cols else '')
                + (', retired_directives' if 'retired_directives' in syn_cols else '')
            )
            for sr in db.execute(f'SELECT id, at_attempt, created, summary, priorities, pruned, steps, usage{extra} FROM syntheses ORDER BY id'):
                syn_usage = json.loads(sr['usage']) if sr['usage'] else {}
                syntheses.append(dict(
                    id=sr['id'],
                    at_attempt=sr['at_attempt'],
                    created=sr['created'],
                    summary=sr['summary'] or '',
                    priorities=json.loads(sr['priorities']) if sr['priorities'] else [],
                    pruned=json.loads(sr['pruned']) if sr['pruned'] else [],
                    closed_routes=json.loads(sr['closed_routes']) if ('closed_routes' in syn_cols and sr['closed_routes']) else [],
                    seeded=json.loads(sr['seeded']) if ('seeded' in syn_cols and sr['seeded']) else [],
                    rechartered=json.loads(sr['rechartered']) if ('rechartered' in syn_cols and sr['rechartered']) else [],
                    retired_directives=json.loads(sr['retired_directives']) if ('retired_directives' in syn_cols and sr['retired_directives']) else [],
                    steps=sr['steps'] or 0,
                    usage=syn_usage,
                ))

    counts = dict(
        total=len(rows), done=0, pending=0, failed=0, interrupted=0,
        audited=0, refuted=0, unverified=0, obstructions=0,
        open_questions=open_questions, audit_pending=audit_pending,
        seeded_open=seeded_open, syntheses=len(syntheses),
    )
    tokens = dict(input=0, cache_read=0, output=0, reasoning=0)
    py_total = 0
    py_passed = 0
    model_calls = 0
    attempts = []
    active_workers = []

    for syn in syntheses:
        model_calls += int(syn.get('steps') or 0)
        u = syn.get('usage') or {}
        tokens['input'] += int(u.get('input') or 0)
        tokens['cache_read'] += int(u.get('cacheRead') or 0)
        tokens['output'] += int(u.get('output') or 0)
        tokens['reasoning'] += int(u.get('reasoning') or 0)

    first_started = rows[0]['started'] if rows else None
    last_ended = None

    for r in rows:
        state = r['state']
        if state in counts:
            counts[state] += 1
        card = json.loads(r['card']) if r['card'] else {}
        checks = json.loads(r['checks']) if r['checks'] else {}
        usage = json.loads(r['usage']) if r['usage'] else {}
        model_calls += archive.attempt_model_calls(checks, state)

        tokens['input'] += int(usage.get('input') or 0)
        tokens['cache_read'] += int(usage.get('cacheRead') or 0)
        tokens['output'] += int(usage.get('output') or 0)
        tokens['reasoning'] += int(usage.get('reasoning') or 0)

        agent = checks.get('agent') if isinstance(checks, dict) else None
        runs = []
        artifacts = []
        steps = 0
        if isinstance(agent, dict):
            steps = int(agent.get('steps') or 0)
            for run in (agent.get('runs') or []):
                if isinstance(run, dict):
                    py_total += 1
                    ok = run.get('exit_code') == 0 and not run.get('timed_out')
                    if ok:
                        py_passed += 1
                    runs.append(dict(
                        path=sanitize(run.get('path', '')),
                        exit_code=run.get('exit_code'),
                        timed_out=bool(run.get('timed_out')),
                        duration_ms=run.get('duration_ms'),
                        stdout=str(run.get('stdout') or ''),
                    ))
            for art in (agent.get('artifacts') or []):
                if isinstance(art, dict) and art.get('path'):
                    artifacts.append(sanitize(art['path']))

        kind = sanitize(card.get('kind', '')) if card else ''
        outcome = sanitize(card.get('outcome')) if (card and card.get('outcome') is not None) else ''
        audit_flag = bool(card.get('audit_pending')) if card else False

        if state == 'done':
            if outcome == 'audited':
                counts['audited'] += 1
            elif outcome == 'refuted':
                counts['refuted'] += 1
            elif audit_flag or outcome == 'unverified':
                counts['unverified'] += 1
            if kind == 'obstruction':
                counts['obstructions'] += 1

        if r['ended'] is not None:
            last_ended = r['ended'] if last_ended is None else max(last_ended, r['ended'])

        duration = (r['ended'] - r['started']) if (r['ended'] is not None and r['started'] is not None) else None
        if state == 'pending':
            live_ev = log_info['live_attempts'].get(r['id'], {})
            lt = swarm.lane_track(cfg, r['lane'])
            active_workers.append(dict(
                id=r['id'],
                lane=r['lane'],
                track=lt['name'] if lt else '',
                fresh_eyes=swarm.is_fresh_eyes_lane(cfg, r['lane']),
                age=max(0.0, now - r['started']) if r['started'] else 0.0,
                step=live_ev.get('step', 0),
                max_steps=live_ev.get('max_steps', cfg.get('worker_steps', 16)),
                wrapping_up=bool(live_ev.get('wrapping_up')),
                tool=live_ev.get('tool', 'working'),
                target=live_ev.get('target', ''),
            ))

        lt = swarm.lane_track(cfg, r['lane'])
        attempts.append(dict(
            id=r['id'],
            lane=r['lane'],
            track=lt['name'] if lt else '',
            state=state,
            started=r['started'],
            ended=r['ended'],
            duration=duration,
            kind=kind,
            outcome=outcome,
            audit_pending=audit_flag,
            direction=str(card.get('direction') or '') if card else '',
            claim=str(card.get('claim') or '') if card else '',
            argument=str(card.get('argument') or '') if card else '',
            next=str(card.get('next') or '') if card else '',
            propose=str(card.get('propose') or '') if card and isinstance(card.get('propose'), str) else '',
            used=card.get('used') if card and isinstance(card.get('used'), list) else [],
            error=str(r['error'] or ''),
            steps=steps,
            runs=runs,
            artifacts=artifacts,
            usage=usage,
        ))

    denom = tokens['input'] + tokens['cache_read']
    tokens['cache_hit_pct'] = (100.0 * tokens['cache_read'] / denom) if denom > 0 else 0.0

    calls_budget = int(cfg.get('calls') or 0)
    max_mc = cfg.get('max_model_calls')
    budget_done = (
        (calls_budget > 0 and counts['total'] >= calls_budget and counts['pending'] == 0)
        or (max_mc is not None and model_calls >= max_mc and counts['pending'] == 0)
    )
    writer_alive = _writer_is_active(session_dir)
    if log_info['director'] and writer_alive is not False:
        status = 'DIRECTOR'
    elif counts['pending'] > 0:
        if writer_alive is False or (writer_alive is None and log_info['mtime'] and (now - log_info['mtime']) > 600):
            status = 'STALE'
            active_workers = []
        else:
            status = 'RUNNING'
    elif budget_done:
        status = 'COMPLETE'
    elif writer_alive is True or (log_info['mtime'] and (now - log_info['mtime']) < 45):
        status = 'RUNNING'
    else:
        status = 'IDLE'

    if first_started is None:
        elapsed = 0.0
    elif status in ('RUNNING', 'DIRECTOR'):
        elapsed = max(0.0, now - first_started)
    elif last_ended is not None:
        elapsed = max(0.0, last_ended - first_started)
    else:
        elapsed = max(0.0, now - first_started)

    attempts.reverse()  # newest first
    active_workers.sort(key=lambda w: (w['lane'], w['id']))

    return dict(
        session=session_dir.name,
        mode=cfg.get('mode', 'unknown'),
        worker=cfg.get('worker', 'text'),
        model=cfg.get('model', ''),
        effort=cfg.get('effort', ''),
        auth=cfg.get('auth', ''),
        lanes=cfg.get('lanes', 1),
        concurrency=cfg.get('concurrency', 1),
        worker_steps=cfg.get('worker_steps', 16),
        director_every=cfg.get('director_every', 0),
        web_literature=bool(cfg.get('web_literature')),
        calls_budget=calls_budget,
        max_model_calls=max_mc,
        model_calls=model_calls,
        counts=counts,
        tokens=tokens,
        python=dict(total=py_total, passed=py_passed),
        tools=log_info['tools'],
        log_exists=log_info['exists'],
        backoff=log_info['backoff'],
        director_active=log_info['director'],
        status=status,
        elapsed=elapsed,
        active_workers=active_workers,
        latest_synthesis=syntheses[-1] if syntheses else None,
        syntheses=syntheses,
        tracks=cfg.get('tracks') or [],
        track_health=track_health,
        directives=directives,
        attempts=attempts,
        snapshot_time=now,
    )


def filter_attempts(attempts, filt='all'):
    if filt == 'audited':
        return [a for a in attempts if a['state'] == 'done' and a['outcome'] == 'audited']
    if filt == 'obstruction':
        return [a for a in attempts if a['state'] == 'done' and a['kind'] == 'obstruction']
    if filt == 'unverified':
        return [a for a in attempts if a['state'] == 'done' and (a['audit_pending'] or a['outcome'] == 'unverified')]
    if filt == 'failed':
        return [a for a in attempts if a['state'] in ('failed', 'interrupted')]
    return list(attempts)


class _Style:
    def __init__(self, enabled=True):
        self.enabled = enabled

    def _w(self, code, text):
        if not self.enabled:
            return text
        return f'\x1b[{code}m{text}\x1b[0m'

    def bold(self, t): return self._w('1', t)
    def dim(self, t): return self._w('2', t)
    def cyan(self, t): return self._w('36', t)
    def green(self, t): return self._w('32', t)
    def yellow(self, t): return self._w('33', t)
    def red(self, t): return self._w('31', t)
    def magenta(self, t): return self._w('35', t)
    def blue(self, t): return self._w('34', t)
    def invert(self, t): return self._w('7', t)
    def header_bg(self, t): return self._w('1;37;44', t)


def _clip(text, width):
    if width <= 0:
        return ''
    if len(text) <= width:
        return text
    if width == 1:
        return text[:1]
    return text[:width - 1] + '…'


def _rule(label, width):
    if len(label) >= width:
        return _clip(label, width)
    return label + ('─' * (width - len(label)))


def _bar(value, total, width, color=True):
    if width < 4:
        return ''
    inner = width - 2
    ratio = 0.0 if not total else max(0.0, min(1.0, float(value) / float(total)))
    filled = int(round(ratio * inner))
    fill_ch = '█' if color else '#'
    empty_ch = '░' if color else '-'
    return '[' + (fill_ch * filled) + (empty_ch * (inner - filled)) + ']'


def render_dashboard(snap, *, width=100, height=34, selected=0, scroll=0,
                     filt='all', show_synthesis=True, interval=2.0, color=True,
                     notice=''):
    st = _Style(color)
    width = max(60, int(width))
    height = max(16, int(height))
    lines = []

    # 1. Top title bar
    status = snap['status']
    badge_plain = f'[{status}]'
    title_left = f" DELTA WATCH  {snap['session']}  ({snap['model']} {snap['effort']}, {snap['mode']})"
    title_right = f"{badge_plain}  up {fmt_duration(snap['elapsed'])}  {interval:.1f}s "
    pad = max(1, width - len(title_left) - len(title_right))
    top_line = _clip(title_left + (' ' * pad) + title_right, width).ljust(width)
    lines.append(st.header_bg(top_line))

    # 2. Meter bars (htop style)
    c = snap['counts']
    tok = snap['tokens']
    att_bar = _bar(c['done'], snap['calls_budget'], 18, color)
    mc_cap = snap['max_model_calls']
    mc_bar = _bar(snap['model_calls'], mc_cap or max(1, snap['model_calls']), 18, color)
    cache_bar = _bar(tok['cache_hit_pct'], 100.0, 14, color)

    mc_label = f"{snap['model_calls']}/{mc_cap}" if mc_cap is not None else str(snap['model_calls'])
    m1 = (
        f" Attempts {att_bar} {c['done']}/{snap['calls_budget']} done"
        f"  | active:{c['pending']}  audited:{c['audited']}  unver:{c['unverified']}"
        f"  obstr:{c['obstructions']}  fail:{c['failed']}  openQ:{c['open_questions']}(prio:{c.get('seeded_open', 0)},aud:{c['audit_pending']})"
    )
    m2 = (
        f" Calls    {mc_bar} {mc_label:<10}"
        f" | Cache {cache_bar} {tok['cache_hit_pct']:4.1f}%"
        f"  in:{fmt_tokens(tok['input'])} cr:{fmt_tokens(tok['cache_read'])} out:{fmt_tokens(tok['output'])} reas:{fmt_tokens(tok['reasoning'])}"
    )
    py = snap['python']
    tl = snap['tools']
    lit_flag = 'on' if snap['web_literature'] else 'off'
    m3 = (
        f" Tools    Python:{py['passed']}/{py['total']} pass"
        f"  | lit:{tl['literature_search']} ({lit_flag})  hist:{tl['schubert_history']}  sess:{tl['session_search']}"
        f"  | lanes:{snap['lanes']} conc:{snap['concurrency']} syn:{c['syntheses']}"
    )
    lines.append(_clip(m1, width))
    lines.append(_clip(m2, width))
    lines.append(_clip(m3, width))

    if snap.get('backoff'):
        bo = snap['backoff']
        lines.append(st.yellow(_clip(f" BACKOFF: {bo.get('code')} — waiting {bo.get('seconds')}s (streak {bo.get('consecutive')})", width)))
    dirs = snap.get('directives') or {}
    steer_list = dirs.get('steer') or []
    retire_list = dirs.get('retire') or []
    if steer_list or retire_list:
        latest_steer = sanitize(steer_list[-1]['text']) if steer_list else sanitize(retire_list[-1]['text'])
        lines.append(st.magenta(_clip(f" STEER ({len(steer_list)} active, {len(retire_list)} retired): {latest_steer}", width)))
    stagnant_tracks = [h for h in (snap.get('track_health') or []) if h.get('stagnant')]
    if stagnant_tracks:
        stag_parts = []
        for h in stagnant_tracks:
            if h.get('audit_drought'):
                stag_parts.append(f"Track {sanitize(h['track'])} ({h.get('since_last_audit', 0)} since audit)")
            else:
                stag_parts.append(f"Track {sanitize(h['track'])} ({h['recent_obstructions']}/{h['recent_window']} obstr, 0 aud)")
        lines.append(st.yellow(_clip(f" STAGNANT: {', '.join(stag_parts)} — use steer --recharter or wait for Director", width)))
    if notice:
        lines.append(st.yellow(_clip(f" {notice}", width)))

    # 3. Active Workers section
    lines.append(st.cyan(_rule('─ ACTIVE WORKERS ', width)))
    if snap.get('director_active'):
        d = snap['director_active']
        dbar = _bar(d.get('step', 0), d.get('max_steps', 4), 12, color)
        dline = f"  DIRECTOR @#{d.get('at_attempt')}  {dbar} step {d.get('step', 0)}/{d.get('max_steps', 4)}  {d.get('tool', 'synthesizing')} {d.get('target', '')}"
        lines.append(st.magenta(_clip(dline, width)))
    if snap['active_workers']:
        for w in snap['active_workers']:
            sbar = _bar(w['step'], w['max_steps'], 12, color)
            tool_desc = w['tool'] + (f" ({w['target']})" if w['target'] else '')
            ftag = '*' if w.get('fresh_eyes') else ''
            ltag = f"L{w['lane']}[{w['track']}{ftag}]" if w.get('track') else f"L{w['lane']}{ftag}"
            wline = (
                f"  {ltag:<6} #{w['id']:<4} {sbar} {w['step']:2d}/{w['max_steps']:<2d}"
                f"  age {fmt_duration(w['age']):>6}  {tool_desc}"
            )
            lines.append(st.green(_clip(wline, width)) if w['wrapping_up'] else _clip(wline, width))
    elif not snap.get('director_active'):
        lines.append(st.dim(f"  (no active workers — session is {status})"))

    # 4. Latest Director Synthesis (compact, toggleable)
    syn = snap.get('latest_synthesis')
    if show_synthesis and syn:
        lines.append(st.cyan(_rule(f"─ DIRECTOR SYNTHESIS #{syn['id']} (@attempt {syn['at_attempt']}, pruned {len(syn['pruned'])}) ", width)))
        summary_clean = sanitize(syn['summary'])
        sum_lines = textwrap.wrap(summary_clean, width=max(30, width - 2))[:2]
        for sl in sum_lines:
            lines.append(' ' + sl)
        prios = syn.get('priorities') or []
        for idx, pr in enumerate(prios[:2], 1):
            lines.append(st.dim(_clip(f"  P{idx}: {sanitize(pr)}", width)))

    # 5. Attempts table (fills remaining terminal height)
    filtered = filter_attempts(snap['attempts'], filt)
    header_label = f"─ ATTEMPTS [filter:{filt} ({len(filtered)}/{len(snap['attempts'])})] "
    lines.append(st.cyan(_rule(header_label, width)))
    has_tracks = bool(snap.get('tracks'))
    col_hdr = (
        f" {'#':>4} {'LANE':<5} {'STATE/OUT':<10} {'KIND':<11} {'PY':>5} {'DUR':>6}  CLAIM"
        if has_tracks else
        f" {'#':>4} {'L':>2} {'STATE/OUT':<10} {'KIND':<11} {'PY':>5} {'DUR':>6}  CLAIM"
    )
    lines.append(st.bold(_clip(col_hdr, width)))

    # Reserve 1 line at bottom for footer
    avail_rows = max(3, height - len(lines) - 1)
    if filtered:
        selected = max(0, min(selected, len(filtered) - 1))
        if selected < scroll:
            scroll = selected
        elif selected >= scroll + avail_rows:
            scroll = selected - avail_rows + 1
        scroll = max(0, min(scroll, max(0, len(filtered) - avail_rows)))
        visible = filtered[scroll:scroll + avail_rows]
    else:
        selected = 0
        scroll = 0
        visible = []

    claim_w = max(16, width - (50 if has_tracks else 47))
    for offset, att in enumerate(visible):
        idx = scroll + offset
        if att['state'] == 'done':
            tag = att['outcome'] or ('unver?' if att['audit_pending'] else 'done')
        else:
            tag = att['state']
        tag_s = _clip(tag, 10).ljust(10)
        kind_s = _clip(att['kind'] or '-', 11).ljust(11)
        runs = att['runs']
        py_ok = sum(1 for x in runs if x['exit_code'] == 0 and not x['timed_out'])
        py_s = f"{py_ok}/{len(runs)}" if runs else '-'
        dur_s = fmt_duration(att['duration'])
        body = sanitize(att['claim']) if att['claim'] else sanitize(att['error'] or '(pending)')
        lane_col = f"L{att['lane']}[{att['track'][:1]}]" if (has_tracks and att.get('track')) else f"L{att['lane']:<1}"
        lane_col = lane_col.ljust(5) if has_tracks else lane_col
        row_text = f" {att['id']:>4} {lane_col} {tag_s} {kind_s} {py_s:>5} {dur_s:>6}  {_clip(body, claim_w)}"
        row_text = _clip(row_text, width).ljust(width)

        if idx == selected:
            lines.append(st.invert(row_text))
        elif att['state'] in ('failed', 'interrupted') or tag == 'refuted':
            lines.append(st.red(row_text))
        elif tag == 'audited':
            lines.append(st.green(row_text))
        elif att['kind'] == 'obstruction':
            lines.append(st.yellow(row_text))
        elif att['state'] == 'pending':
            lines.append(st.cyan(row_text))
        else:
            lines.append(row_text)

    if not visible:
        lines.append(st.dim(f"  (no attempts matching filter '{filt}')"))

    # Pad to footer
    while len(lines) < height - 1:
        lines.append('')

    footer = " [q]Quit [j/k ↑/↓]Move [Enter]Inspect [f]Filter [s]Synthesis [S]AllSyn [r]Refresh [+/-]Rate"
    lines.append(st.header_bg(_clip(footer, width).ljust(width)))
    return '\n'.join(lines[:height]), selected, scroll


def render_attempt_detail(att, *, width=100, height=34, detail_scroll=0, color=True):
    st = _Style(color)
    width = max(60, int(width))
    height = max(16, int(height))

    body_lines = []

    def add_wrapped(label, text):
        if not text:
            return
        body_lines.append(st.cyan(f' {label}:'))
        for para in sanitize_multiline(text).split('\n'):
            if not para.strip():
                body_lines.append('')
                continue
            for wl in textwrap.wrap(para, width=max(30, width - 4)):
                body_lines.append('   ' + wl)
        body_lines.append('')

    meta = (
        f" Attempt #{att['id']} | Lane {att['lane']} | state={att['state']}"
        f" | kind={att['kind'] or '-'} | outcome={att['outcome'] or '-'}"
        f" | steps={att['steps']} | dur={fmt_duration(att['duration'])}"
    )
    body_lines.append(st.bold(_clip(meta, width)))
    if att['used']:
        body_lines.append(st.dim(f" Used peers: {', '.join('#' + str(u) for u in att['used'])}"))
    if att['usage']:
        u = att['usage']
        body_lines.append(st.dim(
            f" Tokens: in={fmt_tokens(u.get('input', 0))} cr={fmt_tokens(u.get('cacheRead', 0))}"
            f" out={fmt_tokens(u.get('output', 0))} reas={fmt_tokens(u.get('reasoning', 0))}"
        ))
    body_lines.append('')

    add_wrapped('DIRECTION', att['direction'])
    add_wrapped('CLAIM', att['claim'])
    add_wrapped('ARGUMENT', att['argument'])
    add_wrapped('NEXT', att['next'])
    add_wrapped('PROPOSE', att['propose'])
    if att['error']:
        add_wrapped('ERROR', att['error'])

    if att['runs']:
        body_lines.append(st.cyan(f" PYTHON RUNS ({len(att['runs'])}):"))
        for r in att['runs']:
            status_s = 'PASS' if (r['exit_code'] == 0 and not r['timed_out']) else ('TIMEOUT' if r['timed_out'] else f"EXIT {r['exit_code']}")
            ms = f" ({r['duration_ms']}ms)" if r.get('duration_ms') is not None else ''
            line = f"   [{status_s}] {r['path']}{ms}"
            body_lines.append(st.green(line) if status_s == 'PASS' else st.red(line))
            out_preview = sanitize(r['stdout'])
            if out_preview:
                for wl in textwrap.wrap(out_preview[:300], width=max(30, width - 6)):
                    body_lines.append(st.dim('     ' + wl))
        body_lines.append('')

    if att['artifacts']:
        body_lines.append(st.cyan(f" ARTIFACTS ({len(att['artifacts'])}):"))
        for a in att['artifacts']:
            body_lines.append('   ' + a)
        body_lines.append('')

    avail = max(4, height - 2)
    max_scroll = max(0, len(body_lines) - avail)
    detail_scroll = max(0, min(detail_scroll, max_scroll))
    visible = body_lines[detail_scroll:detail_scroll + avail]
    while len(visible) < avail:
        visible.append('')

    hdr = f" ATTEMPT #{att['id']} DETAIL  (line {detail_scroll + 1}-{min(len(body_lines), detail_scroll + avail)}/{len(body_lines)})"
    ftr = " [Esc/b/Enter] Back  [j/k ↑/↓] Scroll  [PgUp/PgDn] Page  [q] Quit"
    out = [st.header_bg(_clip(hdr, width).ljust(width))] + visible + [st.header_bg(_clip(ftr, width).ljust(width))]
    return '\n'.join(out[:height]), detail_scroll


def render_syntheses_view(syntheses, *, width=100, height=34, detail_scroll=0, color=True):
    st = _Style(color)
    width = max(60, int(width))
    height = max(16, int(height))

    body_lines = []
    if not syntheses:
        body_lines.append(st.dim(' (no Director syntheses recorded yet)'))
    for syn in reversed(syntheses):
        body_lines.append(st.cyan(f" === Synthesis #{syn['id']} @attempt {syn['at_attempt']} (pruned {len(syn['pruned'])}) ==="))
        for wl in textwrap.wrap(sanitize(syn['summary']), width=max(30, width - 4)):
            body_lines.append('  ' + wl)
        body_lines.append('')
        for i, p in enumerate(syn.get('priorities') or [], 1):
            for j, wl in enumerate(textwrap.wrap(sanitize(p), width=max(30, width - 7))):
                prefix = f'  P{i}: ' if j == 0 else '      '
                body_lines.append(st.green(prefix + wl))
        if syn.get('rechartered'):
            for rc in syn['rechartered']:
                if isinstance(rc, dict) and rc.get('track'):
                    rc_line = f"  Rechartered Track {sanitize(rc['track'])}: {sanitize(rc.get('focus', ''))}"
                    body_lines.append(st.yellow(_clip(rc_line, width)))
        if syn.get('retired_directives'):
            ids = ', '.join('#' + str(d.get('id')) for d in syn['retired_directives'] if isinstance(d, dict))
            body_lines.append(st.dim(f"  Retired stale directives: {ids}"))
        if syn.get('pruned'):
            body_lines.append(st.dim(f"  Pruned origins: {', '.join('#' + str(x.get('origin')) for x in syn['pruned'] if isinstance(x, dict))}"))
        body_lines.append('')

    avail = max(4, height - 2)
    max_scroll = max(0, len(body_lines) - avail)
    detail_scroll = max(0, min(detail_scroll, max_scroll))
    visible = body_lines[detail_scroll:detail_scroll + avail]
    while len(visible) < avail:
        visible.append('')

    hdr = f" DIRECTOR SYNTHESES ({len(syntheses)} total)"
    ftr = " [Esc/b/S] Back  [j/k ↑/↓] Scroll  [PgUp/PgDn] Page  [q] Quit"
    out = [st.header_bg(_clip(hdr, width).ljust(width))] + visible + [st.header_bg(_clip(ftr, width).ljust(width))]
    return '\n'.join(out[:height]), detail_scroll


def _read_key(fd, timeout):
    ready, _, _ = select.select([fd], [], [], max(0.0, timeout))
    if not ready:
        return None
    ch = os.read(fd, 1)
    if not ch:
        return 'q'
    if ch == b'\x03':  # Ctrl-C
        return 'q'
    if ch == b'\x1b':
        if not select.select([fd], [], [], 0.05)[0]:
            return 'ESC'
        first = os.read(fd, 1)
        if not first:
            return 'ESC'
        if first == b'[':
            # CSI sequence: parameters/intermediates until final byte in 0x40..0x7E
            seq = b''
            while select.select([fd], [], [], 0.05)[0] and len(seq) < 12:
                b = os.read(fd, 1)
                if not b:
                    break
                seq += b
                if 64 <= b[0] <= 126:
                    break
            if seq.endswith(b'A'):
                return 'UP'
            if seq.endswith(b'B'):
                return 'DOWN'
            if seq == b'5~':
                return 'PGUP'
            if seq == b'6~':
                return 'PGDN'
            if seq in (b'H', b'1~', b'7~'):
                return 'HOME'
            if seq in (b'F', b'4~', b'8~'):
                return 'END'
            return 'ESC'
        if first == b'O':
            # SS3 application-cursor sequence (e.g. tmux / xterm app mode)
            second = os.read(fd, 1) if select.select([fd], [], [], 0.05)[0] else b''
            if second == b'A':
                return 'UP'
            if second == b'B':
                return 'DOWN'
            if second == b'H':
                return 'HOME'
            if second == b'F':
                return 'END'
            return 'ESC'
        return 'ESC'
    if ch in (b'\r', b'\n'):
        return 'ENTER'
    return ch.decode('utf-8', errors='ignore')


def run_watch(session_dir: Path, *, interval=2.0, once=False, color=None, initial_filter='all'):
    """Run the read-only live terminal dashboard (or single snapshot with once=True)."""
    if initial_filter not in VALID_FILTERS:
        raise ValueError(f'Invalid filter: {initial_filter}')
    is_tty = sys.stdin.isatty() and sys.stdout.isatty()
    if color is None:
        color = is_tty and not os.environ.get('NO_COLOR')

    if once or not is_tty or termios is None or tty is None:
        snap = load_snapshot(session_dir)
        cols, rows = shutil.get_terminal_size((110, 36))
        frame, _, _ = render_dashboard(
            snap, width=cols, height=rows, filt=initial_filter,
            interval=interval, color=bool(color),
        )
        print(frame)
        return 0

    fd = sys.stdin.fileno()
    old_attrs = termios.tcgetattr(fd)
    resized = [False]

    def _on_winch(_sig, _frame):
        resized[0] = True

    prev_winch = signal.signal(signal.SIGWINCH, _on_winch)
    selected = 0
    scroll = 0
    filt_idx = VALID_FILTERS.index(initial_filter)
    show_synthesis = True
    view = 'main'  # 'main' | 'detail' | 'syntheses'
    detail_att_id = None
    detail_scroll = 0
    last_snap = None
    last_load = 0.0
    notice = ''

    try:
        tty.setcbreak(fd)
        sys.stdout.write('\x1b[?1049h\x1b[?25l')
        sys.stdout.flush()

        while True:
            now = time.monotonic()
            if last_snap is None or (now - last_load) >= interval:
                try:
                    last_snap = load_snapshot(session_dir)
                    notice = ''
                except sqlite3.OperationalError:
                    notice = 'SQLite busy — showing previous snapshot'
                last_load = now

            cols, rows = shutil.get_terminal_size((110, 36))
            filt = VALID_FILTERS[filt_idx]
            if view == 'detail':
                att = next((a for a in last_snap['attempts'] if a['id'] == detail_att_id), None)
                if att is None:
                    view = 'main'
                    frame, selected, scroll = render_dashboard(
                        last_snap, width=cols, height=rows, selected=selected, scroll=scroll,
                        filt=filt, show_synthesis=show_synthesis, interval=interval,
                        color=bool(color), notice=notice,
                    )
                else:
                    frame, detail_scroll = render_attempt_detail(
                        att, width=cols, height=rows, detail_scroll=detail_scroll, color=bool(color),
                    )
            elif view == 'syntheses':
                frame, detail_scroll = render_syntheses_view(
                    last_snap['syntheses'], width=cols, height=rows,
                    detail_scroll=detail_scroll, color=bool(color),
                )
            else:
                frame, selected, scroll = render_dashboard(
                    last_snap, width=cols, height=rows, selected=selected, scroll=scroll,
                    filt=filt, show_synthesis=show_synthesis, interval=interval,
                    color=bool(color), notice=notice,
                )

            sys.stdout.write('\x1b[H\x1b[2J' + frame)
            sys.stdout.flush()
            resized[0] = False

            wait = max(0.05, interval - (time.monotonic() - last_load))
            key = _read_key(fd, wait)
            if resized[0] or key is None:
                continue

            if key == 'q':
                break
            if view == 'main':
                filtered = filter_attempts(last_snap['attempts'], filt)
                if key in ('j', 'DOWN'):
                    if filtered:
                        selected = min(len(filtered) - 1, selected + 1)
                elif key in ('k', 'UP'):
                    selected = max(0, selected - 1)
                elif key == 'PGDN':
                    if filtered:
                        selected = min(len(filtered) - 1, selected + 10)
                elif key == 'PGUP':
                    selected = max(0, selected - 10)
                elif key in ('HOME', 'g'):
                    selected = 0
                elif key in ('END', 'G'):
                    if filtered:
                        selected = len(filtered) - 1
                elif key == 'ENTER':
                    if filtered and 0 <= selected < len(filtered):
                        detail_att_id = filtered[selected]['id']
                        detail_scroll = 0
                        view = 'detail'
                elif key == 'f':
                    filt_idx = (filt_idx + 1) % len(VALID_FILTERS)
                    selected = 0
                    scroll = 0
                elif key == 's':
                    show_synthesis = not show_synthesis
                elif key == 'S':
                    detail_scroll = 0
                    view = 'syntheses'
                elif key == 'r':
                    last_load = 0.0
                elif key in ('+', '='):
                    interval = min(30.0, round(interval + 0.5, 1))
                elif key == '-':
                    interval = max(0.5, round(interval - 0.5, 1))
            else:
                if key in ('ESC', 'b') or (view == 'detail' and key == 'ENTER') or (view == 'syntheses' and key == 'S'):
                    view = 'main'
                elif key in ('j', 'DOWN'):
                    detail_scroll += 1
                elif key in ('k', 'UP'):
                    detail_scroll = max(0, detail_scroll - 1)
                elif key == 'PGDN':
                    detail_scroll += max(4, rows - 6)
                elif key == 'PGUP':
                    detail_scroll = max(0, detail_scroll - max(4, rows - 6))
                elif key in ('HOME', 'g'):
                    detail_scroll = 0
                elif key in ('END', 'G'):
                    detail_scroll = 10**9
                elif key == 'r':
                    last_load = 0.0
    finally:
        signal.signal(signal.SIGWINCH, prev_winch)
        termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
        sys.stdout.write('\x1b[?25h\x1b[?1049l')
        sys.stdout.flush()
    return 0
