"""Public command for the Delta mathematical search notebook (POSIX)."""
import argparse
import asyncio
from contextlib import contextmanager, closing
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import archive
import runtime

SESSIONS = runtime.ROOT / '.delta' / 'sessions'
DEFAULTS = SESSIONS.parent / 'config' / 'defaults.json'
# Only these fields can be defaulted. No paths, endpoints, commands, or credentials.
TEMPLATE = dict(model='gpt-6.2-astra', effort='high', auth='pi-readonly', calls=4, concurrency=1,
                timeout=150, wall_seconds=480, max_tokens=4096, exchange_every=1)


def integer(low, high):
    def parse(s):
        n = int(s)
        if not low <= n <= high:
            raise argparse.ArgumentTypeError(f'use {low}..{high}')
        return n
    return parse


def name(s):
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}', s):
        raise argparse.ArgumentTypeError('use 1..64 letters, digits, hyphens or underscores')
    return s


def parser():
    p = argparse.ArgumentParser(prog='delta-math', description='Investigate mathematics in a private, budgeted research archive.')
    sub = p.add_subparsers(dest='cmd', required=True)
    sub.add_parser('models', help='list Codex catalog models and efforts (not account entitlements)')
    sub.add_parser('login', help='authorize Codex for this project only')
    sub.add_parser('list', help='list local investigations')
    conf = sub.add_parser('config', help='inspect optional checkout-local defaults')
    conf.add_argument('--init', action='store_true', help='write a new defaults.json without overwriting')
    init = sub.add_parser('init', help='create a new session; does not contact a model')
    init.add_argument('session', type=name)
    init.add_argument('--source', type=Path, action='append', default=[], help='opt in to searching this local reference (.txt/.md, up to 8 files)')
    init.add_argument('--schubert-archive', type=Path, help='enable read-only retrieval from this Schubert checkout')
    init.add_argument('--publish-history', action='store_true', help='publish completed research notes during runs')
    history = sub.add_parser('history', help='query a Schubert checkout locally without a model')
    history.add_argument('checkout', type=Path)
    history.add_argument('words')
    history.add_argument('--evidence', action='store_true')
    group = init.add_mutually_exclusive_group(required=True)
    group.add_argument('--problem', type=Path, help='UTF-8 text file, at most 24 KiB')
    group.add_argument('--lab', type=integer(0, 2**63-1), metavar='SEED', help='checkable research instance')
    init.add_argument('--mode', choices=['solo', 'independent', 'exchange'], default='exchange')
    init.add_argument('--model', default=TEMPLATE['model'], help='exact Codex catalog ID without provider prefix')
    init.add_argument('--effort', default='high')
    init.add_argument('--auth', choices=['pi-readonly', 'private'], default='pi-readonly',
                      help='read existing Pi OAuth without refresh, or use the isolated login; never switch automatically')
    init.add_argument('--calls', type=integer(1, 512), default=4, help='lifetime attempt budget, including interrupted and failed attempts')
    init.add_argument('--lanes', type=integer(1, 16), help='number of persistent reasoning trajectories (default: 1 solo, 2 otherwise)')
    init.add_argument('--concurrency', type=integer(1, 8), default=1, help='maximum simultaneous model calls')
    init.add_argument('--exchange-every', type=integer(1, 512), default=1,
                      help='in exchange mode, import peers every Nth lane dispatch starting with its first')
    init.add_argument('--timeout', type=integer(5, 1800), default=150, help='seconds per call')
    init.add_argument('--wall-seconds', type=integer(5, 14400), default=480, help='seconds per run invocation')
    init.add_argument('--max-tokens', type=integer(16, 16384), default=4096, help='requested model output budget; see bridge limitations')
    for cmd, helptext in [('run', 'start or resume within the existing budget'), ('show', 'inspect cards, finite checks, lineage and usage'), ('extend', 'explicitly add attempts to the session budget')]:
        s = sub.add_parser(cmd, help=helptext)
        s.add_argument('session', type=name)
        if cmd == 'run':
            s.add_argument('--publish-history', action='store_true', help='enable ongoing publication for this connected session')
        if cmd == 'show':
            s.add_argument('--json', action='store_true', help='export the full notebook as JSON')
        if cmd == 'extend':
            s.add_argument('extra_calls', type=integer(1, 512))
    return p


@contextmanager
def lock(folder):
    with (folder / 'writer.lock').open('a') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('Another writer owns this session. Use show to inspect it.')
        yield


def summary(db):
    cfg = archive.config(db)
    attempts = [dict(r) for r in db.execute('SELECT * FROM attempts ORDER BY id')]
    usage = {}
    first = best = None
    for r in attempts:
        for k in ('card', 'checks', 'usage', 'shown', 'request'):
            if r.get(k) is not None:
                r[k] = json.loads(r[k])
        for k, v in (r['usage'] or {}).items():
            if type(v) in (float, int):
                usage[k] = usage.get(k, 0) + v
        cert = (r['checks'] or {}).get('certificate', {})
        if cert.get('valid') and cert['score'] > 0:
            t = r['ended'] - attempts[0]['started']
            first = t if first is None else min(t, first)
            best = cert['score'] if best is None else max(best, cert['score'])
    return dict(config=cfg, attempts=attempts, measured_usage=usage, verified_instance_best=best,
                seconds_to_first_positive_certificate=first)


def main():
    os.umask(0o077)
    argv = sys.argv[1:]
    defaults = TEMPLATE.copy()
    if argv[:1] in (['init'], ['config']) and DEFAULTS.is_file():
        try:
            with DEFAULTS.open('rb') as f:
                data = f.read(4097)
            local = json.loads(data) if len(data) <= 4096 else None
            if not isinstance(local, dict) or any(k not in TEMPLATE or type(v) is not type(TEMPLATE[k]) for k, v in local.items()):
                raise ValueError
            defaults.update(local)
        except ValueError:
            raise SystemExit('Invalid .delta/config/defaults.json. Use only supported fields and types.')
    if argv[:1] == ['init']:
        # Validate file defaults with the same argparse rules, then apply CLI overrides.
        argv = argv[:1] + ['--' + k.replace('_', '-') + '=' + str(v) for k, v in defaults.items()] + argv[1:]
    args = parser().parse_args(argv)
    if args.cmd == 'config':
        if args.init:
            DEFAULTS.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            if DEFAULTS.exists():
                raise SystemExit('Defaults already exist. No changes made.')
            with DEFAULTS.open('x') as f:
                f.write(json.dumps(TEMPLATE, indent=2)+'\n')
        print(DEFAULTS, json.dumps(defaults, indent=2), sep='\n')
        return 0
    if args.cmd in ('models', 'login'):
        return subprocess.call(['node', str(runtime.BRIDGE), args.cmd], cwd=runtime.ROOT, env=runtime.environment())
    if args.cmd == 'list':
        for p in sorted(SESSIONS.glob('*/archive.sqlite')):
            print(p.parent.name)
        return 0
    if args.cmd == 'history':
        from history import lookup
        result = lookup(args.checkout, vars(args))
        print(json.dumps(result, indent=2))
        return int('error' in result)
    folder = SESSIONS / args.session
    path = folder / 'archive.sqlite'
    if args.cmd == 'init':
        cfg = {k: v for k, v in vars(args).items() if k not in ('cmd', 'problem', 'source')}
        if args.publish_history:
            if not args.schubert_archive:
                raise SystemExit('--publish-history requires --schubert-archive.')
            cfg['publication_id'] = uuid.uuid4().hex
        if args.schubert_archive:
            from history import local
            base = args.schubert_archive.resolve()
            try:
                local(base, 'research/schubert-calculus/mechanisms.json')
            except ValueError as e:
                raise SystemExit(str(e))
            cfg['schubert_archive'] = str(base)
        if len(args.source) > 8:
            raise SystemExit('Supply at most eight reference files.')
        from library import snapshot
        try:
            cfg['sources'] = [snapshot(p) for p in args.source]
        except ValueError as e:
            raise SystemExit(str(e) if not isinstance(e, UnicodeError) else 'Sources must be UTF-8.')
        cfg['lanes'] = args.lanes or (1 if args.mode == 'solo' else 2)
        if (args.mode == 'solo' and cfg['lanes'] != 1) or args.concurrency > cfg['lanes']:
            raise SystemExit('Solo uses one lane. Concurrency must not exceed the number of lanes.')
        if args.lab is not None:
            from lab import problem
            cfg['problem'] = problem(args.lab) + '\nFor this notebook, put the requested JSON object in the certificate field of your research note.'
        else:
            if not args.problem.is_file():
                raise SystemExit('Supply a regular problem file.')
            with args.problem.open('rb') as f:
                raw = f.read(24577)
            if len(raw) > 24576 or not raw.strip():
                raise SystemExit('Problem must contain 1..24576 bytes of nonempty UTF-8 text.')
            cfg['problem'] = raw.decode('utf-8')
        cfg['format'] = 1
        cfg['upstream_base'] = 'ec4f8c0e338a2ce4f7341169f22c4e071139513e'
        SESSIONS.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder.mkdir(mode=0o700)
        with closing(archive.connect(path)) as db:
            archive.create(db, cfg)
        print(f'Created {path}. No model requests sent.')
        return 0
    if not path.is_file():
        raise SystemExit('Unknown session. Use init or list.')
    with closing(archive.connect(path)) as db:
        if args.cmd == 'show':
            data = summary(db)
            if args.json:
                print(json.dumps(data, indent=2, ensure_ascii=True))
            else:
                print(f"{args.session}: {len(data['attempts'])}/{data['config']['calls']} attempts. Best checked finite score: {data['verified_instance_best']}")
                for a in data['attempts']:
                    card = a['card'] or {}
                    # Escape control characters from provider output on a user's terminal.
                    print(f"#{a['id']} lane {a['lane']} {a['state']}: " + json.dumps(card.get('claim', a['error']), ensure_ascii=True))
                    if a['checks']:
                        print('  Checks:', archive.pack(a['checks']))
                print('Use show --json for arguments, provenance and usage. Prose is not verified.')
            return 0
        with lock(folder):
            if args.cmd == 'extend':
                cfg = archive.config(db)
                if cfg['calls'] + args.extra_calls > 512:
                    raise SystemExit('Lifetime ceiling is 512 attempts per session.')
                cfg['calls'] += args.extra_calls
                with db:
                    db.execute('UPDATE settings SET config=?', (archive.pack(cfg),))
                print('Lifetime attempt budget:', cfg['calls'])
                return 0
            if args.publish_history:
                cfg = archive.config(db)
                if not cfg.get('schubert_archive'):
                    raise SystemExit('Publication requires a session connected to a Schubert archive.')
                if not cfg.get('publication_id'):
                    cfg.update(publish_history=True, publication_id=uuid.uuid4().hex)
                    with db:
                        db.execute('UPDATE settings SET config=?', (archive.pack(cfg),))
            reason = asyncio.run(runtime.run(db))
            if reason:
                print('Stopped:', reason, file=sys.stderr)
                return 1
            print('Budget complete. Inspect with: ./delta-math show', args.session)
            return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit('Interrupted. Completed cards are safe. Interrupted attempts remain charged.')
    except FileExistsError:
        sys.exit('Session already exists. Use run to resume it.')
    except (OSError, UnicodeError) as e:
        sys.exit(f'Local file or encoding error: {type(e).__name__}')
