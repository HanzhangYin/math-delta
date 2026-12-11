"""Public command for the Delta mathematical search notebook (POSIX)."""
import argparse
import asyncio
from contextlib import contextmanager, closing, redirect_stdout
import fcntl
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import archive
import literature
import runtime
import session_ledger
import swarm
import watch

SESSIONS = runtime.ROOT / '.delta' / 'sessions'
DEFAULTS = SESSIONS.parent / 'config' / 'defaults.json'
# Only these fields can be defaulted. No paths, endpoints, commands, or credentials.
TEMPLATE = dict(
    model='gpt-6.2-astra', effort='high', auth='pi-readonly', calls=4, concurrency=1,
    timeout=150, wall_seconds=480, max_tokens=4096, exchange_every=1, worker_steps=16,
    agent_timeout=900, agent_wall_seconds=1800, agent_max_tokens=16384, director_every=16,
)
DEFAULT_BOUNDS = dict(
    calls=(1, 512),
    concurrency=(1, 8),
    timeout=(5, 1800),
    wall_seconds=(5, 43200),
    max_tokens=(16, 32768),
    exchange_every=(1, 512),
    worker_steps=(1, 32),
    agent_timeout=(5, 7200),
    agent_wall_seconds=(5, 43200),
    agent_max_tokens=(16, 32768),
    director_every=(0, 128),
)


def validate_defaults(defaults):
    for key in ('model', 'effort'):
        if not isinstance(defaults.get(key), str) or not defaults[key].strip():
            raise ValueError
    if defaults.get('auth') not in ('pi-readonly', 'private'):
        raise ValueError
    for key, (low, high) in DEFAULT_BOUNDS.items():
        value = defaults.get(key)
        if type(value) is not int or not (low <= value <= high):
            raise ValueError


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
    p = argparse.ArgumentParser(prog='delta-math', description='Run delta-math without arguments in a terminal to open the fork’s Pi chat with Delta research tools.')
    sub = p.add_subparsers(dest='cmd', required=True)
    sub.add_parser('models', help='list Codex catalog models and efforts (not account entitlements)')
    sub.add_parser('login', help='authorize Codex for this project only')
    sub.add_parser('plain', help='open the line-based session menu')
    goal = sub.add_parser('goal', help='show or select the active goal notebook for this checkout')
    select = goal.add_mutually_exclusive_group()
    select.add_argument('--start', type=Path, metavar='PROBLEM_FILE')
    select.add_argument('--clear', action='store_true')
    goal.add_argument('--schubert-archive', type=Path, help='connect the new goal notebook to this Schubert checkout')
    arch = sub.add_parser('archive', help='show or select the optional Schubert archive for interactive Pi swarm mode')
    arch_select = arch.add_mutually_exclusive_group()
    arch_select.add_argument('--set', type=Path, metavar='CHECKOUT')
    arch_select.add_argument('--clear', action='store_true')
    listing = sub.add_parser('list', help='list local investigations')
    listing.add_argument('--problems', action='store_true', help='include a short problem statement for each session as JSON')
    conf = sub.add_parser('config', help='inspect optional checkout-local defaults')
    conf.add_argument('--init', action='store_true', help='write a new defaults.json without overwriting')
    init = sub.add_parser('init', help='create a session (use --mode swarm for agent-selected follow-ups)')
    init.add_argument('session', type=name)
    init.add_argument('--source', type=Path, action='append', default=[], help='opt in to searching this local reference (.txt/.md, up to 8 files)')
    init.add_argument('--schubert-archive', type=Path, help='enable read-only retrieval from this Schubert checkout')
    init.add_argument('--publish-history', action='store_true', help='publish completed research notes during runs')
    history = sub.add_parser('history', help='query a Schubert checkout locally without a model')
    history.add_argument('checkout', type=Path)
    history.add_argument('words')
    history.add_argument('--evidence', action='store_true')
    search = sub.add_parser('search', help='search completed notes, verdicts, and artifacts in a local session (read-only)')
    search.add_argument('session', type=name)
    search.add_argument('words', nargs='?', default='', help='optional keyword query (omit for a compact ledger overview)')
    search.add_argument('--status', choices=session_ledger.VALID_STATUSES, default='all')
    search.add_argument('--kind', choices=archive.KINDS, default=None)
    search.add_argument('--attempt', type=integer(1, 100000), default=None, help='inspect one completed attempt in detail')
    search.add_argument('--limit', type=integer(1, 10), default=6)
    lit = sub.add_parser('literature', help='read-only preprint search over arXiv and Hexagon (hexagonmath.org)')
    lit.add_argument('words', nargs='?', default='', help='search keywords (omit if passing --arxiv or --hexagon)')
    lit.add_argument('--source', choices=literature.VALID_SOURCES, default='both')
    lit.add_argument('--arxiv', dest='arxiv_id', default=None, help='inspect one arXiv paper by ID')
    lit.add_argument('--hexagon', dest='hexagon_id', default=None, help='inspect one Hexagon preprint by ID')
    lit.add_argument('--include-text', action='store_true', help='with --arxiv or --hexagon, include a bounded 6000-char excerpt')
    lit.add_argument('--text-offset', type=integer(0, 500000), default=0)
    lit.add_argument('--sort-by', choices=literature.VALID_SORT_BY, default='relevance')
    lit.add_argument('--limit', type=integer(1, 8), default=4)
    wt = sub.add_parser('watch', help='read-only live terminal dashboard for a local session (htop-style)')
    wt.add_argument('session', nargs='?', default=None, type=name,
                    help='session name (omit to watch the most recently updated session)')
    wt.add_argument('--interval', type=float, default=2.0, help='refresh interval in seconds (0.5..30, default 2.0)')
    wt.add_argument('--filter', choices=watch.VALID_FILTERS, default='all', help='initial attempt filter')
    wt.add_argument('--once', action='store_true', help='render a single snapshot and exit')
    wt.add_argument('--no-color', action='store_true', help='disable ANSI colors')
    st = sub.add_parser('steer', help='send live steering directives, seed priority tasks, retire routes, or prune questions (works mid-run)')
    st.add_argument('session', type=name)
    st.add_argument('message', nargs='?', default=None, help='optional steering directive shown at highest priority to workers and Director')
    st.add_argument('--track', default=None, help='scope directive or seeded task to one named track')
    st.add_argument('--seed', action='append', default=[], metavar='TASK', help='inject a high-priority claimable task onto the board')
    st.add_argument('--retire', action='append', default=[], metavar='ROUTE', help='pin a retired/closed route so lanes stop re-exploring it')
    st.add_argument('--prune', action='append', type=integer(-100000, 100000), default=[], metavar='ORIGIN', help='close an open/unclaimed board question by origin ID')
    st.add_argument('--recharter', action='append', default=[], metavar='TRACK:FOCUS', help='repurpose a configured track to a new focus (closes stale unclaimed worker questions on that track unless --keep-open)')
    st.add_argument('--keep-open', action='store_true', help='with --recharter, keep existing unclaimed worker questions on that track open')
    st.add_argument('--ttl', type=integer(1, 512), default=None, help='auto-expire this steering directive after N completed attempts')
    st.add_argument('--director-now', action='store_true', help='trigger an immediate Director synthesis pass once active lanes finish')
    st.add_argument('--clear', action='store_true', help='deactivate prior user steering and retired-route directives')
    group = init.add_mutually_exclusive_group(required=True)
    group.add_argument('--problem', type=Path, help='UTF-8 text file, at most 24 KiB')
    group.add_argument('--lab', type=integer(0, 2**63-1), metavar='SEED', help='checkable research instance')
    init.add_argument('--mode', choices=['solo', 'independent', 'exchange', 'swarm'], default='exchange',
                      help='choose how lanes collaborate (default: %(default)s). In swarm mode agents post and claim follow-up questions.')
    init.add_argument('--worker', choices=['text', 'agent'], default=None,
                      help='worker runtime (default: agent for non-lab swarm, text otherwise)')
    init.add_argument('--worker-steps', type=integer(1, 32), default=None,
                      help='maximum tool/model steps per attempt when using --worker agent (default: 16)')
    init.add_argument('--director-every', type=integer(0, 128), default=None,
                      help='run a periodic synthesizer/pruner pass every N completed attempts in agent swarm mode (default: 16; 0 disables)')
    init.add_argument('--track', action='append', default=[], metavar='NAME:FOCUS',
                      help='assign lanes round-robin to isolated tracks in swarm mode (repeatable, e.g. --track A:PIT-hardness --track B:nc-rank)')
    init.add_argument('--fresh-eyes', action='store_true',
                      help='in swarm mode, designate one clean-slate orthogonal lane per track (sees only audited notes + closed routes)')
    init.add_argument('--audit-horizon', type=integer(4, 128), default=None,
                      help='in swarm mode, flag a track STAGNANT after N completions with 0 new audited results (default: 16)')
    init.add_argument('--stagnation-stop', type=integer(0, 512), default=None,
                      help='in swarm mode, stop early to save budget once ALL tracks exceed N completions since their last audit (0 disables)')
    init.add_argument('--web-literature', action='store_true',
                      help='opt in to read-only arXiv and Hexagon (hexagonmath.org) preprint search for --worker agent')
    init.add_argument('--model', default=None, help='exact Codex catalog ID without provider prefix')
    init.add_argument('--effort', default=None)
    init.add_argument('--auth', choices=['pi-readonly', 'private'], default=None,
                      help='read existing Pi OAuth without refresh, or use the isolated login; never switch automatically')
    init.add_argument('--calls', type=integer(1, 512), default=None, help='lifetime attempt budget, including interrupted and failed attempts')
    init.add_argument('--lanes', type=integer(1, 16), help='number of persistent reasoning trajectories (default: 1 solo, otherwise at least 2 and enough for the configured concurrency)')
    init.add_argument('--concurrency', type=integer(1, 8), default=None, help='maximum simultaneous model calls')
    init.add_argument('--exchange-every', type=integer(1, 512), default=None,
                      help='in exchange mode, import peers every Nth lane dispatch starting with its first')
    init.add_argument('--timeout', type=integer(5, 1800), default=None, help='seconds per model call (or per LLM step for --worker agent)')
    init.add_argument('--attempt-timeout', type=integer(5, 7200), default=None, help='seconds per multi-step --worker agent attempt')
    init.add_argument('--wall-seconds', type=integer(5, 43200), default=None, help='seconds per run invocation (up to 12h)')
    init.add_argument('--max-tokens', type=integer(16, 32768), default=None, help='requested model output budget per request; see bridge limitations')
    init.add_argument('--max-model-calls', type=integer(1, 4096), default=None, help='optional lifetime cap on total model requests across all attempts')
    for cmd, helptext in [('run', 'start or resume within the existing budget'), ('show', 'inspect cards, finite checks, lineage and usage'), ('extend', 'explicitly add attempts to the session budget')]:
        s = sub.add_parser(cmd, help=helptext)
        s.add_argument('session', type=name)
        if cmd == 'run':
            s.add_argument('--goal-turn', action='store_true', help='use at most one round of swarm calls')
            s.add_argument('--follow-up', type=Path, help='save a user direction for this goal turn')
            s.add_argument('--publish-history', action='store_true', help='enable ongoing publication for this connected session')
            s.add_argument('--progress', action='store_true', help='emit single-line JSON progress events on stderr')
            s.add_argument('--retry-transient', action='store_true',
                           help='back off on RATE_LIMIT and PROVIDER_FAILED instead of halting on the first hit (for unattended overnight runs)')
        if cmd == 'show':
            fmt = s.add_mutually_exclusive_group()
            fmt.add_argument('--overview', action='store_true', help='export a compact JSON overview for the terminal')
            fmt.add_argument('--json', action='store_true', help='export the full notebook as JSON')
        if cmd == 'extend':
            s.add_argument('extra_calls', type=integer(0, 512))
            s.add_argument('--model-calls', type=integer(1, 4096), default=None,
                           help='add model requests to the lifetime --max-model-calls cap')
            s.add_argument('--lanes', type=integer(1, 16), default=None,
                           help='increase the number of persistent reasoning trajectories (must be >= current lanes)')
            s.add_argument('--concurrency', type=integer(1, 8), default=None,
                           help='update maximum simultaneous model calls (must not exceed lanes)')
            s.add_argument('--director-every', type=integer(0, 128), default=None,
                           help='update periodic director synthesis cadence in agent swarm mode (0 disables)')
            s.add_argument('--auth', choices=['pi-readonly', 'private'], default=None,
                           help='explicitly switch the session auth source between runs (never switched automatically)')
            web_lit = s.add_mutually_exclusive_group()
            web_lit.add_argument('--web-literature', dest='web_literature', action='store_true', default=None,
                                 help='enable opt-in read-only arXiv and Hexagon preprint search for --worker agent')
            web_lit.add_argument('--no-web-literature', dest='web_literature', action='store_false',
                                 help='disable opt-in read-only arXiv and Hexagon preprint search')
            fe = s.add_mutually_exclusive_group()
            fe.add_argument('--fresh-eyes', dest='fresh_eyes', action='store_true', default=None,
                            help='enable clean-slate orthogonal fresh-eyes lanes in swarm mode')
            fe.add_argument('--no-fresh-eyes', dest='fresh_eyes', action='store_false',
                            help='disable fresh-eyes lanes')
            s.add_argument('--audit-horizon', type=integer(4, 128), default=None,
                           help='update audit-horizon stagnation threshold in swarm mode')
            s.add_argument('--stagnation-stop', type=integer(0, 512), default=None,
                           help='update early-stop audit-horizon threshold in swarm mode (0 disables)')
    return p


@contextmanager
def lock(folder):
    with (folder / 'writer.lock').open('a') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('Another writer owns this session. Use show to inspect it.')
        yield


def validate_schubert_archive(path):
    from history import local
    try:
        base = path.resolve()
        local(base, 'research/schubert-calculus/mechanisms.json')
    except (ValueError, OSError, RuntimeError) as exc:
        raise SystemExit(str(exc))
    return str(base)


def select_archive(args):
    profile = SESSIONS.parent / 'pi'
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
    pointer = profile / 'schubert-archive'
    with lock(profile):
        if args.clear:
            pointer.unlink(missing_ok=True)
            return None
        if args.set is not None:
            resolved = validate_schubert_archive(args.set)
            tmp = pointer.with_suffix('.tmp')
            tmp.write_text(resolved, encoding='utf-8')
            tmp.replace(pointer)
            return dict(path=resolved)
        if not pointer.exists():
            return None
        saved = pointer.read_text(encoding='utf-8').strip()
        from history import local
        try:
            if not saved:
                raise ValueError('Empty archive path.')
            resolved = Path(saved).resolve()
            local(resolved, 'research/schubert-calculus/mechanisms.json')
        except (ValueError, OSError, RuntimeError):
            return dict(path=saved, warning='Configured Schubert archive is unavailable. Use /delta-archive to update or clear it.')
        return dict(path=str(resolved))


def select_goal(args):
    if args.schubert_archive is not None and args.start is None:
        raise SystemExit('--schubert-archive requires --start.')
    profile = SESSIONS.parent / 'pi'
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
    pointer = profile / 'active-goal'
    with lock(profile):
        if args.clear:
            pointer.unlink(missing_ok=True)
        if args.start is not None:
            if pointer.exists():
                raise SystemExit('A goal is already selected. Use /goal to inspect it or /goal clear to start another.')
            session = 'goal-' + uuid.uuid4().hex
            init_args = ['init', session, '--problem', str(args.start), '--mode', 'swarm']
            if args.schubert_archive is not None:
                init_args.extend(['--schubert-archive', str(args.schubert_archive)])
            with redirect_stdout(io.StringIO()):
                main(init_args)
            tmp = pointer.with_suffix('.tmp')
            tmp.write_text(session)
            tmp.replace(pointer)
        if not pointer.exists():
            return None
        session = name(pointer.read_text())
        path = SESSIONS / session / 'archive.sqlite'
        if not path.is_file():
            raise SystemExit('Goal notebook is missing. Use /goal clear to select a new one.')
        with closing(archive.connect(path)) as db:
            cfg = archive.config(db)
            return dict(session=session, problem=cfg['problem'], schubert_archive=cfg.get('schubert_archive'))


def total_tokens(usage):
    if not isinstance(usage, dict):
        return 0
    total = usage.get('totalTokens')
    if type(total) is int and total >= 0:
        return total
    return sum(v for k in ('input', 'output') for v in (usage.get(k),) if type(v) is int and v >= 0)


def summary(db):
    cfg = archive.config(db)
    attempts = [dict(r) for r in db.execute('SELECT * FROM attempts ORDER BY id')]
    usage = {}
    first = best = None
    model_calls = 0
    for r in attempts:
        for k in ('card', 'checks', 'usage', 'shown', 'request'):
            if r.get(k) is not None:
                r[k] = json.loads(r[k])
        model_calls += archive.attempt_model_calls(r['checks'], r['state'])
        for k, v in (r['usage'] or {}).items():
            if type(v) in (float, int):
                usage[k] = usage.get(k, 0) + v
        cert = (r['checks'] or {}).get('certificate', {})
        if cert.get('valid') and cert['score'] > 0:
            t = r['ended'] - attempts[0]['started']
            first = t if first is None else min(t, first)
            best = cert['score'] if best is None else max(best, cert['score'])
    extra = {}
    if cfg['mode'] == 'swarm':
        extra['questions'] = swarm.board_status(db)
        syntheses = swarm.all_syntheses(db)
        if syntheses:
            extra['syntheses'] = syntheses
            for syn in syntheses:
                for k, v in (syn.get('usage') or {}).items():
                    if type(v) in (float, int):
                        usage[k] = usage.get(k, 0) + v
    return dict(**extra, config=cfg, attempts=attempts, measured_usage=usage,
                model_calls=archive.session_model_calls(db), max_model_calls=cfg.get('max_model_calls'),
                verified_instance_best=best, seconds_to_first_positive_certificate=first)


def upstream_base():
    """Return the current merge-base with upstream/main, or None if git info is unavailable."""
    try:
        out = subprocess.check_output(
            ['git', 'merge-base', 'HEAD', 'upstream/main'],
            cwd=runtime.ROOT,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return out or None


def main(argv=None):
    os.umask(0o077)
    if argv is None:
        argv = sys.argv[1:]
    interactive = not argv and sys.stdin.isatty() and sys.stdout.isatty()
    defaults = TEMPLATE.copy()
    if (interactive or argv[:1] in (['init'], ['config'])) and DEFAULTS.is_file():
        try:
            with DEFAULTS.open('rb') as f:
                data = f.read(4097)
            local = json.loads(data) if len(data) <= 4096 else None
            if not isinstance(local, dict) or any(k not in TEMPLATE or type(v) is not type(TEMPLATE[k]) for k, v in local.items()):
                raise ValueError
            defaults.update(local)
            validate_defaults(defaults)
        except ValueError:
            raise SystemExit('Invalid .delta/config/defaults.json. Use only supported fields and types.')
    if interactive:
        if not (runtime.ROOT / 'packages/coding-agent/dist/main.js').is_file():
            raise SystemExit('Build the cloned Pi CLI with npm run build:offline, or use ./delta-math plain.')
        profile = SESSIONS.parent / 'pi'
        work = profile / 'work'
        work.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chdir(work)
        env = dict(runtime.environment(), PI_CODING_AGENT_DIR=str(profile / 'agent'),
                   PI_CODING_AGENT_SESSION_DIR=str(profile / 'sessions'), PI_OFFLINE='1', DO_NOT_TRACK='1')
        os.execvpe('node', ['node', str(runtime.ROOT / 'delta/pi-chat.mjs'), defaults['model'],
                            defaults['effort'], defaults['auth']], env)
    args = parser().parse_args(argv)
    if args.cmd == 'plain':
        from terminal import terminal
        return terminal(SESSIONS, main)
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
    if args.cmd == 'goal':
        print(archive.pack(select_goal(args)))
        return 0
    if args.cmd == 'archive':
        print(archive.pack(select_archive(args)))
        return 0
    if args.cmd == 'list':
        paths = sorted(SESSIONS.glob('*/archive.sqlite'))
        if args.problems:
            problems = []
            for path in paths:
                with closing(archive.connect(path)) as db:
                    problem = archive.config(db)['problem']
                preview = ' '.join(problem.split())
                problems.append(dict(name=path.parent.name, problem=preview[:200] + ('…' if len(preview) > 200 else '')))
            print(archive.pack(problems))
        else:
            for path in paths:
                print(path.parent.name)
        return 0
    if args.cmd == 'history':
        from history import lookup
        result = lookup(args.checkout, vars(args))
        print(json.dumps(result, indent=2))
        return int('error' in result)
    if args.cmd == 'literature':
        try:
            result = literature.query(
                words=args.words,
                source=args.source,
                arxiv_id=args.arxiv_id,
                hexagon_id=args.hexagon_id,
                include_text=args.include_text,
                text_offset=args.text_offset,
                sort_by=args.sort_by,
                limit=args.limit,
            )
        except ValueError as exc:
            raise SystemExit(str(exc))
        print(json.dumps(result, indent=2, ensure_ascii=True))
        return int('error' in result)
    if args.cmd == 'watch':
        if not (0.5 <= args.interval <= 30.0):
            raise SystemExit('--interval must be between 0.5 and 30.0 seconds.')
        target_session = args.session or watch.find_latest_session(SESSIONS)
        if not target_session:
            raise SystemExit('No local sessions found. Use init first.')
        target_dir = SESSIONS / target_session
        if not (target_dir / 'archive.sqlite').is_file():
            raise SystemExit('Unknown session. Use init or list.')
        color = False if args.no_color else None
        try:
            return watch.run_watch(
                target_dir, interval=args.interval, once=args.once,
                color=color, initial_filter=args.filter,
            )
        except ValueError as exc:
            raise SystemExit(str(exc))
    folder = SESSIONS / args.session
    path = folder / 'archive.sqlite'
    if args.cmd == 'init':
        if args.lab is not None and args.worker == 'agent':
            raise SystemExit('The finite K4 lab uses --worker text.')
        worker = args.worker or ('agent' if args.mode == 'swarm' and args.lab is None else 'text')
        if worker == 'text' and args.attempt_timeout is not None:
            raise SystemExit('--attempt-timeout requires --worker agent.')
        if args.web_literature and worker != 'agent':
            raise SystemExit('--web-literature requires --worker agent.')
        if args.director_every is not None and args.director_every > 0 and (args.mode != 'swarm' or worker != 'agent'):
            raise SystemExit('--director-every requires --mode swarm --worker agent.')
        if args.track and args.mode != 'swarm':
            raise SystemExit('--track requires --mode swarm.')
        if (args.fresh_eyes or args.audit_horizon is not None or (args.stagnation_stop is not None and args.stagnation_stop > 0)) and args.mode != 'swarm':
            raise SystemExit('--fresh-eyes, --audit-horizon, and --stagnation-stop require --mode swarm.')
        try:
            tracks = swarm.parse_track_specs(args.track)
        except ValueError as exc:
            raise SystemExit(str(exc))
        cfg = {k: v for k, v in vars(args).items() if k not in ('cmd', 'problem', 'source', 'attempt_timeout', 'max_model_calls', 'director_every', 'web_literature', 'track', 'fresh_eyes', 'audit_horizon', 'stagnation_stop')}
        cfg['worker'] = worker
        if tracks:
            cfg['tracks'] = tracks
        if args.fresh_eyes:
            cfg['fresh_eyes'] = True
        if args.audit_horizon is not None:
            cfg['audit_horizon'] = args.audit_horizon
        if args.stagnation_stop is not None and args.stagnation_stop > 0:
            cfg['stagnation_stop'] = args.stagnation_stop
        if args.web_literature:
            cfg['web_literature'] = True
        for k in ('model', 'effort', 'auth', 'calls', 'concurrency', 'exchange_every', 'worker_steps', 'timeout'):
            if getattr(args, k) is None:
                cfg[k] = defaults[k]
        if not isinstance(cfg['model'], str) or not cfg['model'].strip() or not isinstance(cfg['effort'], str) or not cfg['effort'].strip():
            raise SystemExit('Supply a valid model and effort.')
        if worker == 'agent':
            cfg['max_tokens'] = args.max_tokens if args.max_tokens is not None else defaults['agent_max_tokens']
            cfg['wall_seconds'] = args.wall_seconds if args.wall_seconds is not None else defaults['agent_wall_seconds']
            cfg['attempt_timeout'] = (
                args.attempt_timeout if args.attempt_timeout is not None
                else min(defaults['agent_timeout'], cfg['timeout'] * cfg['worker_steps'])
            )
            if args.mode == 'swarm':
                cfg['director_every'] = args.director_every if args.director_every is not None else defaults['director_every']
        else:
            cfg['max_tokens'] = args.max_tokens if args.max_tokens is not None else defaults['max_tokens']
            cfg['wall_seconds'] = args.wall_seconds if args.wall_seconds is not None else defaults['wall_seconds']
        if args.max_model_calls is not None:
            cfg['max_model_calls'] = args.max_model_calls
        if args.publish_history:
            if not args.schubert_archive:
                raise SystemExit('--publish-history requires --schubert-archive.')
            cfg['publication_id'] = uuid.uuid4().hex
        if args.schubert_archive:
            cfg['schubert_archive'] = validate_schubert_archive(args.schubert_archive)
        if len(args.source) > 8:
            raise SystemExit('Supply at most eight reference files.')
        from library import snapshot
        try:
            cfg['sources'] = [snapshot(p) for p in args.source]
        except ValueError as e:
            raise SystemExit(str(e) if not isinstance(e, UnicodeError) else 'Sources must be UTF-8.')
        cfg['lanes'] = args.lanes or (1 if args.mode == 'solo' else max(2, cfg['concurrency'], len(tracks)))
        if tracks and cfg['lanes'] < len(tracks):
            raise SystemExit('Number of lanes must be at least the number of configured tracks.')
        if (args.mode == 'solo' and cfg['lanes'] != 1) or cfg['concurrency'] > cfg['lanes']:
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
        cfg['upstream_base'] = upstream_base()
        SESSIONS.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder.mkdir(mode=0o700)
        with closing(archive.connect(path)) as db:
            archive.create(db, cfg)
        print(f'Created {path} in {args.mode} mode. No model requests sent.')
        return 0
    if not path.is_file():
        raise SystemExit('Unknown session. Use init or list.')
    if args.cmd == 'search':
        try:
            result = session_ledger.query_file(
                path, words=args.words, status=args.status, kind=args.kind,
                attempt=args.attempt, limit=args.limit,
            )
        except ValueError as exc:
            raise SystemExit(str(exc))
        print(json.dumps(result, indent=2, ensure_ascii=True))
        return int('error' in result)
    if args.cmd == 'steer':
        try:
            recharter_specs = swarm.parse_track_specs(args.recharter)
        except ValueError as exc:
            raise SystemExit(str(exc))
        actions = []
        if args.clear:
            actions.append(dict(op='clear_directives'))
        if args.message and args.message.strip():
            steer_act = dict(op='steer', text=args.message.strip(), track=args.track)
            if args.ttl is not None:
                steer_act['ttl'] = args.ttl
            actions.append(steer_act)
        for route in args.retire:
            if route.strip():
                actions.append(dict(op='retire', text=route.strip(), track=args.track))
        for task in args.seed:
            if task.strip():
                actions.append(dict(op='seed', question=task.strip(), track=args.track, priority=3))
        for oid in args.prune:
            actions.append(dict(op='prune', origin=oid, reason='pruned via delta-math steer'))
        for rc in recharter_specs:
            actions.append(dict(
                op='recharter', track=rc['name'], focus=rc['focus'],
                reason='user steer --recharter', prune_open=not args.keep_open,
            ))
        if args.director_now:
            actions.append(dict(op='director_now'))
        if not actions:
            raise SystemExit('Specify a message or at least one steering flag (--seed, --retire, --prune, --recharter, --director-now, --clear).')
        # Validate track name against session config (read-only) before enqueueing/applying.
        with closing(session_ledger._open_readonly(path)) as ro_db:
            ro_cfg = archive.config(ro_db)
            if ro_cfg.get('mode') != 'swarm':
                raise SystemExit('steer requires a swarm session.')
            valid_tracks = swarm.track_names(ro_cfg)
            if args.track and valid_tracks and args.track not in valid_tracks:
                raise SystemExit(f"Unknown track {args.track!r}. Configured tracks: {', '.join(valid_tracks)}")
            if recharter_specs:
                if not valid_tracks:
                    raise SystemExit('--recharter requires a swarm session configured with --track.')
                for rc in recharter_specs:
                    if rc['name'] not in valid_tracks:
                        raise SystemExit(f"Unknown track {rc['name']!r}. Configured tracks: {', '.join(valid_tracks)}")
        # If writer lock is free (session idle), apply immediately so watch/show see it at once;
        # if a live run owns writer.lock, write lock-free to steering.jsonl for automatic pickup.
        lock_file = (folder / 'writer.lock').open('a')
        try:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                lock_held = True
            except BlockingIOError:
                lock_held = False
            if lock_held:
                with closing(archive.connect(path)) as db:
                    res = swarm.apply_steering_actions(db, actions, valid_tracks=valid_tracks or None)
                if args.director_now:
                    swarm.enqueue_steering(folder, [dict(op='director_now')])
                print(json.dumps(dict(session=args.session, delivery='applied_now', **res), indent=2, ensure_ascii=True))
            else:
                swarm.enqueue_steering(folder, actions)
                print(json.dumps(dict(session=args.session, delivery='queued_live', queued=len(actions), actions=actions), indent=2, ensure_ascii=True))
        finally:
            lock_file.close()
        return 0
    with closing(archive.connect(path)) as db:
        if args.cmd == 'show':
            if args.overview:
                cfg = archive.config(db)
                recent = db.execute('SELECT id,lane,state,card,checks,error FROM attempts ORDER BY id DESC LIMIT 8')
                notes = []
                for row in reversed(recent.fetchall()):
                    card = json.loads(row['card']) if row['card'] else {}
                    notes.append(dict(id=row['id'], lane=row['lane'], state=row['state'],
                                      text=card.get('claim') or row['error'] or '', argument=card.get('argument', '')[:1600],
                                      checks=list(json.loads(row['checks'] or '{}'))))
                questions = swarm.board_status(db) if cfg['mode'] == 'swarm' else []
                latest_syn = swarm.latest_synthesis(db) if cfg['mode'] == 'swarm' else None
                total_tok = sum(
                    total_tokens(json.loads(row[0]))
                    for row in db.execute('SELECT usage FROM attempts WHERE usage IS NOT NULL')
                )
                if cfg['mode'] == 'swarm':
                    total_tok += sum(total_tokens(s.get('usage')) for s in swarm.all_syntheses(db))
                print(archive.pack(dict(session=args.session, mode=cfg['mode'], worker=cfg.get('worker', 'text'),
                                        worker_steps=cfg.get('worker_steps', 16),
                                        model=cfg['model'], effort=cfg['effort'],
                                        calls=cfg['calls'], used=db.execute('SELECT count(*) FROM attempts').fetchone()[0],
                                        model_calls=archive.session_model_calls(db),
                                        max_model_calls=cfg.get('max_model_calls'),
                                        total_tokens=total_tok,
                                        sources=[s['name'] for s in cfg.get('sources', [])],
                                        schubert_archive=cfg.get('schubert_archive'),
                                        web_literature=bool(cfg.get('web_literature')),
                                        latest_synthesis=latest_syn,
                                        problem=cfg['problem'], notes=notes, questions=questions[-8:])))
                return 0
            data = summary(db)
            if args.json:
                print(json.dumps(data, indent=2, ensure_ascii=True))
            else:
                mc = data['model_calls']
                mc_cap = data['max_model_calls']
                mc_text = f"{mc}/{mc_cap} model calls" if mc_cap is not None else f"{mc} model calls"
                tok = total_tokens(data['measured_usage'])
                tok_text = f", {tok} tokens" if tok > 0 else ""
                print(f"{args.session} ({data['config']['mode']} mode): {len(data['attempts'])}/{data['config']['calls']} attempts, {mc_text}{tok_text}. Best checked finite score: {data['verified_instance_best']}")
                for a in data['attempts']:
                    card = a['card'] or {}
                    # Escape control characters from provider output on a user's terminal.
                    print(f"#{a['id']} lane {a['lane']} {a['state']}: " + json.dumps(card.get('claim', a['error']), ensure_ascii=True))
                    if a['checks']:
                        print('  Checks:', archive.pack(a['checks']))
                for q in data.get('questions', []):
                    print(f"Follow-up #{q['origin']} ({q['state']}):", json.dumps(q['question']))
                print('Use show --json for arguments, provenance and usage. Prose is not verified.')
            return 0
        with lock(folder):
            if args.cmd == 'extend':
                if (args.extra_calls == 0 and args.model_calls is None
                        and args.lanes is None and args.concurrency is None
                        and args.director_every is None and args.auth is None
                        and args.web_literature is None and args.fresh_eyes is None
                        and args.audit_horizon is None and args.stagnation_stop is None):
                    raise SystemExit('Specify at least one attempt or tuning flag (--model-calls, --lanes, --concurrency, --director-every, --auth, --web-literature, --fresh-eyes, --audit-horizon, --stagnation-stop).')
                cfg = archive.config(db)
                if args.model_calls is not None and cfg.get('max_model_calls') is None:
                    raise SystemExit('Session has no --max-model-calls cap to extend.')
                if cfg['calls'] + args.extra_calls > 512:
                    raise SystemExit('Lifetime ceiling is 512 attempts per session.')
                if args.model_calls is not None and cfg['max_model_calls'] + args.model_calls > 4096:
                    raise SystemExit('Lifetime ceiling is 4096 model calls per session.')
                new_lanes = args.lanes if args.lanes is not None else cfg['lanes']
                new_conc = args.concurrency if args.concurrency is not None else cfg['concurrency']
                if new_lanes < cfg['lanes']:
                    raise SystemExit('Lanes can only be kept or increased on an existing session.')
                if (cfg['mode'] == 'solo' and new_lanes != 1) or new_conc > new_lanes:
                    raise SystemExit('Solo uses one lane. Concurrency must not exceed the number of lanes.')
                if args.director_every is not None and args.director_every > 0 and (cfg['mode'] != 'swarm' or cfg.get('worker') != 'agent'):
                    raise SystemExit('--director-every requires --mode swarm --worker agent.')
                if args.web_literature is True and cfg.get('worker') != 'agent':
                    raise SystemExit('--web-literature requires --worker agent.')
                if (args.fresh_eyes is not None or args.audit_horizon is not None or args.stagnation_stop is not None) and cfg['mode'] != 'swarm':
                    raise SystemExit('--fresh-eyes, --audit-horizon, and --stagnation-stop require --mode swarm.')
                cfg['calls'] += args.extra_calls
                if args.model_calls is not None:
                    cfg['max_model_calls'] += args.model_calls
                cfg['lanes'] = new_lanes
                cfg['concurrency'] = new_conc
                if args.director_every is not None:
                    cfg['director_every'] = args.director_every
                if args.auth is not None:
                    cfg['auth'] = args.auth
                if args.web_literature is not None:
                    cfg['web_literature'] = args.web_literature
                if args.fresh_eyes is not None:
                    cfg['fresh_eyes'] = args.fresh_eyes
                if args.audit_horizon is not None:
                    cfg['audit_horizon'] = args.audit_horizon
                if args.stagnation_stop is not None:
                    cfg['stagnation_stop'] = args.stagnation_stop
                with db:
                    db.execute('UPDATE settings SET config=?', (archive.pack(cfg),))
                parts = [f"Lifetime attempt budget: {cfg['calls']}"]
                if cfg.get('max_model_calls') is not None:
                    parts.append(f"lifetime model-call budget: {cfg['max_model_calls']}")
                parts.append(f"lanes: {cfg['lanes']}, concurrency: {cfg['concurrency']}, auth: {cfg.get('auth', 'pi-readonly')}")
                if cfg['mode'] == 'swarm' and cfg.get('worker') == 'agent':
                    parts.append(f"director_every: {cfg.get('director_every', 0)}")
                if cfg.get('web_literature'):
                    parts.append('web_literature: on')
                print(', '.join(parts))
                return 0
            turn_limit = None
            cfg = archive.config(db)
            if args.follow_up is not None and cfg['mode'] != 'swarm':
                raise SystemExit('--follow-up requires a swarm session.')
            if args.goal_turn:
                pointer = SESSIONS.parent / 'pi' / 'active-goal'
                if cfg['mode'] != 'swarm' or not pointer.is_file() or pointer.read_text() != args.session:
                    raise SystemExit('The selected goal changed. Use /goal to see the current objective.')
                turn_limit = cfg['lanes']
                used = db.execute('SELECT count(*) FROM attempts').fetchone()[0]
                if used >= cfg['calls']:
                    raise SystemExit(f'Goal budget exhausted. Use /delta-extend {args.session} N, then send your follow-up.')
                if cfg.get('max_model_calls') is not None and archive.session_model_calls(db) >= cfg['max_model_calls']:
                    raise SystemExit(f'Goal model-call budget exhausted. Use /delta-show {args.session} or extend --model-calls N.')
            if args.follow_up is not None:
                with args.follow_up.open('rb') as f:
                    raw = f.read(4097)
                if not raw.strip() or len(raw) > 4096:
                    raise SystemExit('Follow-ups must contain 1..4096 bytes of nonempty UTF-8 text.')
                cfg.setdefault('goal_updates', []).append(raw.decode('utf-8'))
                with db:
                    db.execute('UPDATE settings SET config=?', (archive.pack(cfg),))
            if args.publish_history:
                cfg = archive.config(db)
                if not cfg.get('schubert_archive'):
                    raise SystemExit('Publication requires a session connected to a Schubert archive.')
                if not cfg.get('publication_id'):
                    cfg.update(publish_history=True, publication_id=uuid.uuid4().hex)
                    with db:
                        db.execute('UPDATE settings SET config=?', (archive.pack(cfg),))
            print(f"Running {args.session} in {archive.config(db)['mode']} mode.", flush=True)
            on_progress = (lambda ev: print('delta-progress: ' + archive.pack(ev), file=sys.stderr, flush=True)) if args.progress else None
            reason = asyncio.run(runtime.run(db, turn_limit=turn_limit, on_progress=on_progress,
                                             retry_transient=args.retry_transient))
            if reason:
                print('Stopped:', reason, file=sys.stderr)
                return 1
            print('Turn complete.' if args.goal_turn else 'Budget complete.', 'Inspect with: ./delta-math show', args.session)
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
