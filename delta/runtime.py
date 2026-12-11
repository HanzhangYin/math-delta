"""A bounded, asynchronous research loop. The main process is the only archive writer."""
import asyncio
import hashlib
import json
import os
import re
from pathlib import Path
import time

import archive
import findings
import session_ledger
import swarm
import sqlite3

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / 'delta' / 'bridge' / 'main.mjs'
ATTEMPT_FAILURE_CODES = frozenset({'TIMEOUT', 'INCOMPLETE'})
MAX_CONSECUTIVE_ATTEMPT_FAILURES = 2
TRANSIENT_BACKOFF_CODES = frozenset({'RATE_LIMIT', 'PROVIDER_FAILED'})
MAX_CONSECUTIVE_TRANSIENT_FAILURES = 6
DEFAULT_BACKOFF_SECONDS = {
    'RATE_LIMIT': (60, 120, 240, 480, 900, 900),
    'PROVIDER_FAILED': (15, 30, 60, 120, 240, 300),
}


def environment():
    # Do not pass provider API keys, debugging switches, extension hooks, or Node preload options.
    names = ('PATH', 'HOME', 'TERM', 'LANG', 'LC_ALL', 'HTTPS_PROXY', 'HTTP_PROXY', 'NO_PROXY')
    return {k: os.environ[k] for k in names if k in os.environ}


class StopRun(Exception):
    def __init__(self, message, usage=None, code=None, steps=None):
        super().__init__(message)
        self.usage = usage
        self.code = code
        self.steps = steps


async def _run_streaming(proc, stdin_bytes, max_output, on_progress):
    async def write_stdin():
        try:
            proc.stdin.write(stdin_bytes)
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try:
                proc.stdin.close()
                await proc.stdin.wait_closed()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    async def read_stdout():
        chunks = []
        size = 0
        while True:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                break
            if size <= max_output:
                chunks.append(chunk[: max_output + 1 - size])
            size += len(chunk)
        return b''.join(chunks)

    async def read_stderr():
        err_chunks = []
        err_bytes = 0
        max_err = 64 * 1024
        buf = b''
        prefix = b'delta-progress: '

        def handle_line(raw_line):
            nonlocal err_bytes
            if raw_line.startswith(prefix):
                try:
                    ev = json.loads(raw_line[len(prefix):].decode('utf-8'))
                except (ValueError, UnicodeError):
                    return
                if isinstance(ev, dict):
                    try:
                        on_progress(ev)
                    except Exception:
                        pass
                return
            if err_bytes < max_err:
                piece = (raw_line + b'\n')[: max_err - err_bytes]
                err_chunks.append(piece)
                err_bytes += len(piece)

        while True:
            chunk = await proc.stderr.read(8192)
            if not chunk:
                break
            buf += chunk
            while b'\n' in buf:
                line, _, buf = buf.partition(b'\n')
                handle_line(line.rstrip(b'\r'))
            if len(buf) > max_err:
                handle_line(buf[:max_err])
                buf = b''
        if buf:
            handle_line(buf.rstrip(b'\r'))
        return b''.join(err_chunks)

    out, err = (await asyncio.gather(read_stdout(), read_stderr(), write_stdin()))[:2]
    await proc.wait()
    return out, err


async def ask(request, auth, *, on_progress=None):
    is_agent = request.get('worker') == 'agent'
    stream_progress = is_agent and on_progress is not None
    if is_agent:
        command = [str(ROOT / 'delta/pi-worker.mjs')]
        payload = {
            'auth': auth,
            'model': request['model'],
            'effort': request['effort'],
            'prompt': request['prompt'],
            'maxTokens': request['maxTokens'],
            'timeoutMs': request['timeoutMs'],
            'stepTimeoutMs': request.get('stepTimeoutMs', request['timeoutMs']),
            'maxSteps': request['maxSteps'],
            'schubertArchive': request.get('schubertArchive'),
            'peerArtifactsDir': request.get('peerArtifactsDir'),
        }
        if request.get('sessionDb') is not None:
            payload['sessionDb'] = request['sessionDb']
        if request.get('webLiterature') is True:
            payload['webLiterature'] = True
        if stream_progress:
            payload['progress'] = True
        max_output = 1_000_000
        extra_wait = 5
    else:
        command = [str(BRIDGE), 'ask'] if auth == 'private' else [str(ROOT / 'delta/borrow-ask.mjs')]
        payload = {k: request[k] for k in ('model', 'effort', 'prompt', 'maxTokens', 'timeoutMs')}
        max_output = 500_000
        extra_wait = 2
    proc = await asyncio.create_subprocess_exec('node', *command, cwd=ROOT, env=environment(),
                                                stdin=-1, stdout=-1, stderr=-1)
    try:
        stdin_bytes = archive.pack(payload).encode()
        wait_limit = request['timeoutMs'] / 1000 + extra_wait
        if stream_progress:
            out, err = await asyncio.wait_for(_run_streaming(proc, stdin_bytes, max_output, on_progress), wait_limit)
        else:
            out, err = await asyncio.wait_for(proc.communicate(stdin_bytes), wait_limit)
        if proc.returncode:
            # The bridge owns the error vocabulary. Do not store raw stderr from dependencies.
            match = re.search(rb'^codex-bridge: ([A-Z_]{1,32}):', err, re.M)
            codes = {'INVALID_JSON','INVALID_FIELDS','INVALID_MODEL','INVALID_EFFORT','INVALID_PROMPT',
                     'INVALID_MAX_TOKENS','INVALID_TIMEOUT','AUTH_REQUIRED','AUTH_FAILED','STORE','TIMEOUT',
                     'CANCELLED','RATE_LIMIT','INCOMPLETE','PROVIDER_FAILED','SANDBOX_UNAVAILABLE',
                     'INTERNAL','ACCESS_DENIED'}
            raw_code = match[1].decode() if match else ''
            err_code = raw_code if raw_code in codes else 'BRIDGE_FAILED'
            usage = None
            steps = None
            if err_code in ('INCOMPLETE', 'TIMEOUT'):
                line = re.search(rb'^usage: (\{[^\r\n]{0,500}\})$', err, re.M)
                if line:
                    try:
                        usage = json.loads(line[1])
                    except ValueError:
                        usage = None
                step_match = re.search(rb'^steps: (\d{1,4})$', err, re.M)
                steps = int(step_match[1]) if step_match else None
            raise StopRun(f'{err_code} (exit {proc.returncode}); see delta/bridge/README.md',
                          usage=usage, code=err_code, steps=steps)
        if len(out) > max_output:
            raise StopRun('invalid bridge response', code='BRIDGE_FAILED')
        result = json.loads(out)
        if (not isinstance(result, dict) or not isinstance(result.get('text'), str) or not result['text'].strip()
                or not isinstance(result.get('usage'), dict)):
            raise StopRun('invalid bridge response', code='BRIDGE_FAILED')
        if is_agent and (type(result.get('steps')) is not int or not isinstance(result.get('trace', []), list)
                         or not isinstance(result.get('artifacts', []), list)):
            raise StopRun('invalid bridge response', code='BRIDGE_FAILED')
        return result
    except TimeoutError as exc:
        raise StopRun('bridge timeout', code='TIMEOUT') from exc
    except (ValueError, UnicodeError) as exc:
        raise StopRun('invalid bridge response', code='BRIDGE_FAILED') from exc
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()


ARTIFACT_EXTS = {'.py', '.txt', '.md', '.json', '.csv'}


def _session_dir(db):
    for row in db.execute('PRAGMA database_list'):
        if row[1] == 'main' and row[2]:
            return Path(row[2]).resolve().parent
    return None


def _save_artifacts(session_dir, key, artifacts):
    if not session_dir or not artifacts:
        return []
    artifacts_root = session_dir / 'artifacts'
    base = artifacts_root / f'attempt-{key}'
    saved = []
    total_bytes = 0
    for item in artifacts[:8]:
        if not isinstance(item, dict):
            continue
        rel = item.get('path')
        content = item.get('content')
        digest = item.get('sha256')
        if not isinstance(rel, str) or not isinstance(content, str) or not isinstance(digest, str):
            continue
        rel_path = Path(rel)
        if (not rel or rel.startswith('/') or '\\' in rel or rel_path.is_absolute()
                or any(part in ('', '.', '..') for part in rel_path.parts)
                or rel_path.suffix.lower() not in ARTIFACT_EXTS):
            continue
        raw = content.encode('utf-8')
        if len(raw) > 32 * 1024 or total_bytes + len(raw) > 128 * 1024:
            continue
        actual = hashlib.sha256(raw).hexdigest()
        if actual != digest:
            continue
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        base_real = base.resolve()
        if not base_real.is_relative_to(artifacts_root.resolve()):
            continue
        target = base / rel_path
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if target.parent.resolve() != target.parent or not target.parent.resolve().is_relative_to(base_real):
            continue
        if target.is_symlink():
            continue
        target.write_bytes(raw)
        target.chmod(0o600)
        total_bytes += len(raw)
        saved.append({'path': f'peers/attempt-{key}/{rel_path.as_posix()}', 'sha256': actual, 'bytes': len(raw)})
    return saved


async def run(db, call=None, *, turn_limit=None, on_progress=None,
              retry_transient=False, backoff_schedule=None):
    c = archive.config(db)
    use_default_ask = call is None
    auth = c.get('auth', 'pi-readonly')
    schedule = backoff_schedule if backoff_schedule is not None else DEFAULT_BACKOFF_SECONDS

    def emit_progress(event):
        if on_progress is None:
            return
        try:
            on_progress(event)
        except Exception:
            pass

    # The caller owns a per-session OS lock. A pending record from another invocation
    # may have reached the provider. Keep it charged rather than replaying it.
    with db:
        db.execute("UPDATE attempts SET state='interrupted',ended=? WHERE state='pending'", (time.time(),))
    archive.ensure_records(db)
    if c.get('publish_history'):
        try:
            findings.publish(db, c)
        except (ValueError, OSError, sqlite3.Error) as exc:
            return f'Archive publication pending: {exc}. Resume with run after repairing the archive.'
    session_dir = _session_dir(db)
    occupied = dict(db.execute('SELECT lane, count(*) FROM attempts GROUP BY lane'))
    used = sum(occupied.values())
    ceiling = c['calls'] if turn_limit is None else min(c['calls'], used + turn_limit)
    max_model_calls = c.get('max_model_calls')
    completed_model_calls = archive.session_model_calls(db)
    reserved_steps = {}
    in_flight_previews = {}
    in_flight_audits = set()
    until = time.monotonic() + c['wall_seconds']
    live = {}
    stop = ''
    consecutive_attempt_failures = 0
    consecutive_transient_failures = 0
    backoff_until = 0.0
    completed_in_run = 0
    last_attempt_error = None
    is_agent = c.get('worker') == 'agent'
    director_every = c.get('director_every', 0) if (c['mode'] == 'swarm' and is_agent) else 0
    if type(director_every) is not int or director_every < 0:
        director_every = 0
    valid_tracks = swarm.track_names(c)
    max_concurrent_audits = max(1, c['concurrency'] // 2) if c['concurrency'] >= 2 else 1
    forced_director = False
    latest_syn = swarm.latest_synthesis(db) if c['mode'] == 'swarm' else None
    last_director_done = latest_syn['at_attempt'] if latest_syn else 0
    done_count = db.execute("SELECT count(*) FROM attempts WHERE state='done'").fetchone()[0]
    try:
        while live or (used < ceiling and not stop):
            if c['mode'] == 'swarm' and session_dir:
                steer_res = swarm.ingest_steering_inbox(db, session_dir, valid_tracks=valid_tracks or None)
                if steer_res['applied']:
                    if any(a.get('op') == 'recharter' for a in steer_res['applied']):
                        c = archive.config(db)
                        valid_tracks = swarm.track_names(c)
                    emit_progress({
                        'type': 'steering_applied',
                        'count': len(steer_res['applied']),
                        'actions': steer_res['applied'],
                    })
                if steer_res['trigger_director'] and is_agent:
                    forced_director = True
            now = time.monotonic()
            remaining = until - now
            if remaining <= 0:
                stop = 'invocation wall limit'
                break
            if not live and backoff_until > now:
                if max_model_calls is not None and completed_model_calls >= max_model_calls:
                    break
                wait_sec = backoff_until - now
                if wait_sec >= remaining:
                    stop = 'invocation wall limit'
                    break
                await asyncio.sleep(wait_sec)
                continue
            avail_all = (max_model_calls - completed_model_calls) if max_model_calls is not None else None
            periodic_due = (
                director_every > 0
                and done_count >= director_every
                and (done_count - last_director_done) >= director_every
            )
            director_due = (
                c['mode'] == 'swarm'
                and is_agent
                and (periodic_due or forced_director)
                and not stop
                and used < ceiling
                and (avail_all is None or avail_all >= 3)
            )
            if director_due and not live and time.monotonic() >= backoff_until:
                dir_steps = min(4, avail_all) if avail_all is not None else 4
                attempt_timeout = c.get('attempt_timeout', c['timeout'])
                eff_attempt = min(attempt_timeout, remaining)
                eff_step = min(c['timeout'], eff_attempt)
                artifacts_root = session_dir / 'artifacts' if session_dir else None
                session_db_path = session_dir / 'archive.sqlite' if session_dir else None
                dir_req = dict(
                    model=c['model'],
                    effort=c['effort'],
                    prompt=swarm.director_prompt(db, c),
                    maxTokens=c['max_tokens'],
                    timeoutMs=max(1, int(1000 * eff_attempt)),
                    stepTimeoutMs=max(1, int(1000 * eff_step)),
                    worker='agent',
                    maxSteps=dir_steps,
                    schubertArchive=c.get('schubert_archive'),
                    peerArtifactsDir=str(artifacts_root) if artifacts_root and artifacts_root.is_dir() else None,
                    sessionDb=str(session_db_path) if session_db_path and session_db_path.is_file() else None,
                    webLiterature=bool(c.get('web_literature')),
                    role='director',
                )
                emit_progress({
                    'type': 'director_start',
                    'atAttempt': done_count,
                    'maxSteps': dir_steps,
                })
                try:
                    if use_default_ask:
                        if on_progress is None:
                            dir_value = await ask(dir_req, auth)
                        else:
                            dir_value = await ask(dir_req, auth, on_progress=lambda ev: emit_progress(dict(ev, role='director')))
                    else:
                        dir_value = await call(dir_req)
                    raw_steps = dir_value.get('steps')
                    used_steps = raw_steps if (type(raw_steps) is int and raw_steps >= 0) else 1
                    latest_syn = swarm.record_synthesis(
                        db, done_count, dir_value['text'], usage=dir_value.get('usage'), steps=used_steps,
                        valid_tracks=valid_tracks or None,
                    )
                    if latest_syn.get('rechartered'):
                        c = archive.config(db)
                        valid_tracks = swarm.track_names(c)
                    completed_model_calls += used_steps
                    last_director_done = done_count
                    forced_director = False
                    consecutive_transient_failures = 0
                    backoff_until = 0.0
                    emit_progress({
                        'type': 'director_done',
                        'atAttempt': done_count,
                        'steps': used_steps,
                        'pruned': len(latest_syn['pruned']),
                        'seeded': len(latest_syn.get('seeded', [])),
                        'rechartered': len(latest_syn.get('rechartered', [])),
                        'retiredDirectives': len(latest_syn.get('retired_directives', [])),
                        'modelCalls': completed_model_calls,
                        'maxModelCalls': max_model_calls,
                    })
                except (StopRun, OSError) as exc:
                    msg = str(exc) if isinstance(exc, StopRun) else 'local process failure'
                    code = exc.code if isinstance(exc, StopRun) else None
                    fail_steps = exc.steps if isinstance(exc, StopRun) else None
                    completed_model_calls += fail_steps if (type(fail_steps) is int and fail_steps >= 0) else 1
                    emit_progress({
                        'type': 'director_failed',
                        'atAttempt': done_count,
                        'code': code or 'ERROR',
                        'modelCalls': completed_model_calls,
                        'maxModelCalls': max_model_calls,
                    })
                    if code in ATTEMPT_FAILURE_CODES:
                        last_director_done = done_count
                    elif retry_transient and code in TRANSIENT_BACKOFF_CODES:
                        consecutive_transient_failures += 1
                        delays = schedule.get(code, (60,))
                        if consecutive_transient_failures > min(MAX_CONSECUTIVE_TRANSIENT_FAILURES, len(delays)):
                            stop = f'{msg} ({consecutive_transient_failures} consecutive transient failures)'
                        else:
                            delay = float(delays[consecutive_transient_failures - 1])
                            if time.monotonic() + delay >= until:
                                stop = f'{msg} (backoff exceeds wall limit)'
                            else:
                                backoff_until = max(backoff_until, time.monotonic() + delay)
                                emit_progress({
                                    'type': 'backoff',
                                    'code': code,
                                    'seconds': delay,
                                    'consecutive': consecutive_transient_failures,
                                })
                    else:
                        stop = msg
                continue
            if c['mode'] == 'swarm' and not live and not stop:
                stag_stop = swarm.should_stagnation_stop(db, c)
                if stag_stop:
                    emit_progress({'type': 'stagnation_stop', 'atAttempt': done_count, 'reason': stag_stop})
                    stop = stag_stop
                    break
            can_dispatch = (time.monotonic() >= backoff_until) and not director_due
            while can_dispatch and not stop and used < ceiling and len(live) < c['concurrency']:
                avail_model_calls = (
                    max_model_calls - completed_model_calls - sum(reserved_steps.values())
                    if max_model_calls is not None else None
                )
                if avail_model_calls is not None and avail_model_calls <= 0:
                    break
                busy = {v[1] for v in live.values()}
                available = set(range(c['lanes'])) - busy
                board = assignment = preview = None
                peer_dirs = []
                track_info = None
                directives = None
                fresh_eyes = False
                if c['mode'] == 'swarm':
                    lane, assignment = swarm.dispatch(db, available, occupied)
                    track_info = swarm.lane_track(c, lane)
                    track_name = track_info['name'] if track_info else None
                    fresh_eyes = swarm.is_fresh_eyes_lane(c, lane)
                    lanes_in_track = (
                        sum(1 for i in range(c['lanes']) if (swarm.lane_track(c, i) or {}).get('name') == track_name)
                        if track_name is not None else None
                    )
                    allow_audits = len(in_flight_audits) < max_concurrent_audits
                    board = swarm.offers(
                        db, used, exclude=in_flight_previews.values(), lane=lane,
                        track=track_name, allow_audits=allow_audits, lanes_in_track=lanes_in_track,
                        fresh_eyes=fresh_eyes,
                    )
                    directives = swarm.active_directives(db, track=track_name, current_done=done_count)
                    if not assignment:
                        # Priority order for preview: (1) User/Director-seeded priority tasks,
                        # (2) pending audits (if within audit cap), (3) peer follow-ups.
                        preview = next((q for q in board if not q.get('needs_audit') and q.get('priority', 0) >= 2), None)
                        if preview is None and allow_audits:
                            preview = next((q for q in board if q.get('needs_audit') and q.get('audit_lane') != lane), None)
                        if preview is None and not fresh_eyes:
                            preview = next((q for q in board if not q.get('needs_audit') and q['lane'] != lane), None)
                        peer_dirs = [] if fresh_eyes else swarm.peer_directions(db, lane)
                else:
                    lane = min(available, key=lambda i: (occupied.get(i, 0), i))
                memory = archive.select(db, c['mode'], lane, c.get('exchange_every', 1), fresh_eyes=fresh_eyes)
                context = assignment or preview
                if context:
                    memory = archive.include_handoff(db, memory, context)
                shown = [m['id'] for m in memory]
                try:
                    prompt = archive.prompt(c, lane, memory, assignment=assignment)
                except archive.MissingObjective as exc:
                    stop = str(exc)
                    break
                if is_agent:
                    attempt_timeout = c.get('attempt_timeout', c['timeout'])
                    eff_attempt = min(attempt_timeout, remaining)
                    eff_step = min(c['timeout'], eff_attempt)
                    worker_steps = c.get('worker_steps', 16)
                    step_cap = min(worker_steps, avail_model_calls) if avail_model_calls is not None else worker_steps
                    artifacts_root = session_dir / 'artifacts' if session_dir else None
                    session_db_path = session_dir / 'archive.sqlite' if session_dir else None
                    request = dict(
                        model=c['model'],
                        effort=c['effort'],
                        prompt=prompt,
                        maxTokens=c['max_tokens'],
                        timeoutMs=max(1, int(1000 * eff_attempt)),
                        stepTimeoutMs=max(1, int(1000 * eff_step)),
                        worker='agent',
                        maxSteps=step_cap,
                        schubertArchive=c.get('schubert_archive'),
                        peerArtifactsDir=str(artifacts_root) if artifacts_root and artifacts_root.is_dir() else None,
                        sessionDb=str(session_db_path) if session_db_path and session_db_path.is_file() else None,
                        webLiterature=bool(c.get('web_literature')),
                    )
                    step_reserve = step_cap
                else:
                    request = dict(
                        model=c['model'],
                        effort=c['effort'],
                        prompt=prompt,
                        maxTokens=c['max_tokens'],
                        timeoutMs=max(1, int(1000 * min(c['timeout'], remaining))),
                    )
                    step_reserve = 1
                offered = None
                if board is not None:
                    request['prompt'] += '\n' + swarm.guide(
                        board, assignment, preview, peer_directions=peer_dirs, attempt_count=used,
                        synthesis=latest_syn, track_info=track_info, directives=directives, fresh_eyes=fresh_eyes,
                    )
                    offered = [entry['origin'] for entry in board]
                if is_agent:
                    ledger = session_ledger.ledger_summary(db)
                    if ledger['total_done'] > 4:
                        request['prompt'] += (
                            f"\nSession ledger: {ledger['total_done']} completed attempts "
                            f"({ledger['audited']} audited, {ledger['refuted']} refuted, "
                            f"{ledger['audit_pending']} audit_pending, {ledger['open_questions']} open, "
                            f"{ledger['with_artifacts']} with artifacts). "
                            "Use session_search to inspect earlier findings, refutations, or attempt artifacts before repeating prior work."
                        )
                key = archive.reserve(db, lane, shown, request, assignment, offered, preview)
                if use_default_ask:
                    if on_progress is None:
                        coro = ask(request, auth)
                    else:
                        def forward(ev, _attempt=key, _lane=lane):
                            emit_progress(dict(ev, attempt=_attempt, lane=_lane))
                        coro = ask(request, auth, on_progress=forward)
                else:
                    coro = call(request)
                task = asyncio.create_task(coro)
                live[task] = key, lane, shown
                reserved_steps[task] = step_reserve
                if preview is not None:
                    in_flight_previews[task] = preview['origin']
                if (assignment and assignment.get('needs_audit')) or (preview and preview.get('needs_audit')):
                    in_flight_audits.add(task)
                used += 1
                occupied[lane] = occupied.get(lane, 0) + 1
                emit_progress({
                    'type': 'attempt_start',
                    'attempt': key,
                    'lane': lane,
                    'used': used,
                    'calls': c['calls'],
                    'maxSteps': request.get('maxSteps', 1),
                    'worker': c.get('worker', 'text'),
                })
            if not live:
                if backoff_until > time.monotonic() and used < ceiling and not stop:
                    continue
                break
            wait_timeout = max(0, until - time.monotonic())
            if backoff_until > time.monotonic() and len(live) < c['concurrency']:
                wait_timeout = min(wait_timeout, max(0, backoff_until - time.monotonic()))
            done, _ = await asyncio.wait(live, timeout=wait_timeout, return_when=asyncio.FIRST_COMPLETED)
            for task in sorted(done, key=lambda t: live[t][0]):
                key, lane, shown = live.pop(task)
                reserved_steps.pop(task, None)
                in_flight_previews.pop(task, None)
                in_flight_audits.discard(task)
                try:
                    value = task.result()
                    worker_result = None
                    if is_agent and any(k in value for k in ('steps', 'trace', 'artifacts')):
                        saved = _save_artifacts(session_dir, key, value.get('artifacts', []))
                        worker_result = dict(steps=value.get('steps', 1), trace=value.get('trace', []), artifacts=saved)
                    archive.finish(db, key, c, value['text'], value['usage'], shown, worker_result=worker_result)
                    raw_steps = value.get('steps') if is_agent else None
                    attempt_steps = raw_steps if (type(raw_steps) is int and raw_steps >= 0) else 1
                    completed_model_calls += attempt_steps
                    completed_in_run += 1
                    done_count += 1
                    consecutive_attempt_failures = 0
                    consecutive_transient_failures = 0
                    backoff_until = 0.0
                    emit_progress({
                        'type': 'attempt_done',
                        'attempt': key,
                        'lane': lane,
                        'used': used,
                        'calls': c['calls'],
                        'steps': attempt_steps,
                        'modelCalls': completed_model_calls,
                        'maxModelCalls': max_model_calls,
                    })
                    if c.get('publish_history'):
                        try:
                            findings.publish(db, c, key)
                        except (ValueError, OSError, sqlite3.Error) as exc:
                            stop = f'Archive publication pending: {exc}. Completed note saved; resume with run.'
                except (StopRun, OSError) as exc:
                    msg = str(exc) if isinstance(exc, StopRun) else 'local process failure'
                    code = exc.code if isinstance(exc, StopRun) else None
                    fail_steps = exc.steps if isinstance(exc, StopRun) else None
                    fail_checks = (
                        {'agent': {'sandbox': 'bwrap', 'steps': fail_steps}}
                        if is_agent and type(fail_steps) is int and fail_steps >= 0 else None
                    )
                    archive.fail(db, key, msg, getattr(exc, 'usage', None), checks=fail_checks)
                    completed_model_calls += fail_steps if (type(fail_steps) is int and fail_steps >= 0) else 1
                    emit_progress({
                        'type': 'attempt_failed',
                        'attempt': key,
                        'lane': lane,
                        'used': used,
                        'calls': c['calls'],
                        'code': code or 'ERROR',
                        'modelCalls': completed_model_calls,
                        'maxModelCalls': max_model_calls,
                    })
                    if code in ATTEMPT_FAILURE_CODES:
                        consecutive_attempt_failures += 1
                        last_attempt_error = msg
                        if consecutive_attempt_failures >= MAX_CONSECUTIVE_ATTEMPT_FAILURES:
                            stop = f'{msg} ({consecutive_attempt_failures} consecutive attempt failures)'
                    elif retry_transient and code in TRANSIENT_BACKOFF_CODES:
                        consecutive_transient_failures += 1
                        last_attempt_error = msg
                        delays = schedule.get(code, (60,))
                        if consecutive_transient_failures > min(MAX_CONSECUTIVE_TRANSIENT_FAILURES, len(delays)):
                            stop = f'{msg} ({consecutive_transient_failures} consecutive transient failures)'
                        else:
                            delay = float(delays[consecutive_transient_failures - 1])
                            if time.monotonic() + delay >= until:
                                stop = f'{msg} (backoff exceeds wall limit)'
                            else:
                                backoff_until = max(backoff_until, time.monotonic() + delay)
                                emit_progress({
                                    'type': 'backoff',
                                    'code': code,
                                    'seconds': delay,
                                    'consecutive': consecutive_transient_failures,
                                })
                    else:
                        stop = msg
            # Stop dispatch on systemic/provider failures or repeated consecutive attempt failures.
    finally:
        for task in live:
            task.cancel()
        if live:
            await asyncio.gather(*live, return_exceptions=True)
            with db:
                db.executemany("UPDATE attempts SET state='interrupted',ended=? WHERE id=? AND state='pending'",
                               [(time.time(), value[0]) for value in live.values()])
    if not stop and completed_in_run == 0 and last_attempt_error is not None:
        stop = last_attempt_error
    return stop
