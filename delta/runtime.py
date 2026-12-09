"""A bounded, asynchronous research loop. The main process is the only archive writer."""
import asyncio
import json
import os
import re
from pathlib import Path
import time

import archive
import findings
import swarm
import sqlite3

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / 'delta' / 'bridge' / 'main.mjs'


def environment():
    # Do not pass provider API keys, debugging switches, extension hooks, or Node preload options.
    names = ('PATH', 'HOME', 'TERM', 'LANG', 'LC_ALL', 'HTTPS_PROXY', 'HTTP_PROXY', 'NO_PROXY')
    return {k: os.environ[k] for k in names if k in os.environ}


class StopRun(Exception):
    def __init__(self, message, usage=None):
        super().__init__(message)
        self.usage = usage


async def ask(request, auth):
    command = [str(BRIDGE), 'ask'] if auth == 'private' else [str(ROOT / 'delta/borrow-ask.mjs')]
    proc = await asyncio.create_subprocess_exec('node', *command, cwd=ROOT, env=environment(),
                                                stdin=-1, stdout=-1, stderr=-1)
    try:
        out, err = await asyncio.wait_for(proc.communicate(archive.pack(request).encode()), request['timeoutMs']/1000 + 2)
        if proc.returncode:
            # The bridge owns the error vocabulary. Do not store raw stderr from dependencies.
            match = re.search(rb'^codex-bridge: ([A-Z_]{1,32}):', err, re.M)
            codes = {'INVALID_JSON','INVALID_FIELDS','INVALID_MODEL','INVALID_EFFORT','INVALID_PROMPT',
                     'INVALID_MAX_TOKENS','INVALID_TIMEOUT','AUTH_REQUIRED','AUTH_FAILED','STORE','TIMEOUT',
                     'CANCELLED','RATE_LIMIT','INCOMPLETE','PROVIDER_FAILED','INTERNAL','ACCESS_DENIED'}
            code = match[1].decode() if match else ''
            line = re.search(rb'^usage: (\{[^\r\n]{0,500}\})$', err, re.M) if code == 'INCOMPLETE' else None
            usage = json.loads(line[1]) if line else None
            raise StopRun(f'{code if code in codes else "BRIDGE_FAILED"} (exit {proc.returncode}); see delta/bridge/README.md', usage)
        result = json.loads(out)
        if (not isinstance(result, dict) or not isinstance(result.get('text'), str) or not result['text'].strip()
                or len(out) > 500000 or not isinstance(result.get('usage'), dict)):
            raise StopRun('invalid bridge response')
        return result
    except (ValueError, UnicodeError, TimeoutError) as exc:
        raise StopRun('bridge timeout or invalid response') from exc
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()


async def run(db, call=None, *, turn_limit=None):
    c = archive.config(db)
    if call is None:
        def call(request):
            return ask(request, c.get('auth', 'pi-readonly'))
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
    occupied = dict(db.execute('SELECT lane, count(*) FROM attempts GROUP BY lane'))
    used = sum(occupied.values())
    ceiling = c['calls'] if turn_limit is None else min(c['calls'], used + turn_limit)
    until = time.monotonic() + c['wall_seconds']
    live = {}
    stop = ''
    try:
        while live or (used < ceiling and not stop):
            remaining = until - time.monotonic()
            if remaining <= 0:
                stop = 'invocation wall limit'
                break
            while not stop and used < ceiling and len(live) < c['concurrency']:
                busy = {v[1] for v in live.values()}
                available = set(range(c['lanes'])) - busy
                board = assignment = preview = None
                if c['mode'] == 'swarm':
                    lane, assignment = swarm.dispatch(db, available, occupied)
                    board = swarm.offers(db, used)
                    if not assignment:
                        preview = next((q for q in board if q['lane'] != lane), None)
                else:
                    lane = min(available, key=lambda i: (occupied.get(i, 0), i))
                memory = archive.select(db, c['mode'], lane, c.get('exchange_every', 1))
                context = assignment or preview
                if context:
                    memory = archive.include_handoff(db, memory, context)
                shown = [m['id'] for m in memory]
                try:
                    prompt = archive.prompt(c, lane, memory, assignment=assignment)
                except archive.MissingObjective as exc:
                    stop = str(exc)
                    break
                request = dict(model=c['model'], effort=c['effort'], prompt=prompt,
                               maxTokens=c['max_tokens'], timeoutMs=max(1, int(1000 * min(c['timeout'], remaining))))
                offered = None
                if board is not None:
                    request['prompt'] += '\n' + swarm.guide(board, assignment, preview)
                    offered = [entry['origin'] for entry in board]
                key = archive.reserve(db, lane, shown, request, assignment, offered, preview)
                live[asyncio.create_task(call(request))] = key, lane, shown
                used += 1
                occupied[lane] = occupied.get(lane, 0) + 1
            if not live:
                break
            done, _ = await asyncio.wait(live, timeout=max(0, until-time.monotonic()), return_when=asyncio.FIRST_COMPLETED)
            for task in sorted(done, key=lambda t: live[t][0]):
                key, _, shown = live.pop(task)
                try:
                    value = task.result()
                    archive.finish(db, key, c, value['text'], value['usage'], shown)
                    if c.get('publish_history'):
                        try:
                            findings.publish(db, c, key)
                        except (ValueError, OSError, sqlite3.Error) as exc:
                            stop = f'Archive publication pending: {exc}. Completed note saved; resume with run.'
                except (StopRun, OSError) as exc:
                    stop = str(exc) if isinstance(exc, StopRun) else 'local process failure'
                    archive.fail(db, key, stop, getattr(exc, 'usage', None))
            # Stop dispatch on the first transport failure. Other requests may already
            # count against the subscription. Keep their results within the wall limit.
    finally:
        for task in live:
            task.cancel()
        if live:
            await asyncio.gather(*live, return_exceptions=True)
            with db:
                db.executemany("UPDATE attempts SET state='interrupted',ended=? WHERE id=? AND state='pending'",
                               [(time.time(), value[0]) for value in live.values()])
    return stop
