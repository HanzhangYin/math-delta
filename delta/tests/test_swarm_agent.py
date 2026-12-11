"""Integration tests for --worker agent, artifact handoff, and CLI defaults."""
import asyncio
from contextlib import closing, redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import archive
import cli
import runtime


class SwarmAgentTests(unittest.IsolatedAsyncioTestCase):
    def test_cli_worker_defaults_and_lab_rejection(self):
        with TemporaryDirectory() as tmp, patch.object(cli, 'SESSIONS', Path(tmp) / 'sessions'), \
             patch.object(cli, 'DEFAULTS', Path(tmp) / 'defaults.json'), \
             redirect_stdout(io.StringIO()):
            problem = Path(tmp) / 'problem.txt'
            problem.write_text('Check Schubert coefficient.')

            self.assertEqual(cli.main(['init', 'sw', '--problem', str(problem), '--mode', 'swarm']), 0)
            with closing(archive.connect(Path(tmp) / 'sessions/sw/archive.sqlite')) as db:
                cfg = archive.config(db)
                self.assertEqual((cfg['worker'], cfg['worker_steps'], cfg['director_every']), ('agent', 16, 16))

            self.assertEqual(cli.main(['init', 'sw-text', '--problem', str(problem), '--mode', 'swarm', '--worker', 'text']), 0)
            with closing(archive.connect(Path(tmp) / 'sessions/sw-text/archive.sqlite')) as db:
                self.assertEqual(archive.config(db)['worker'], 'text')

            self.assertEqual(cli.main(['init', 'solo-ag', '--problem', str(problem), '--mode', 'solo', '--worker', 'agent', '--worker-steps', '6']), 0)
            with closing(archive.connect(Path(tmp) / 'sessions/solo-ag/archive.sqlite')) as db:
                cfg = archive.config(db)
                self.assertEqual((cfg['worker'], cfg['worker_steps']), ('agent', 6))

            self.assertEqual(cli.main(['init', 'lab-ok', '--lab', '1', '--mode', 'swarm']), 0)
            with closing(archive.connect(Path(tmp) / 'sessions/lab-ok/archive.sqlite')) as db:
                self.assertEqual(archive.config(db)['worker'], 'text')

            with self.assertRaisesRegex(SystemExit, 'finite K4 lab uses --worker text'):
                cli.main(['init', 'lab-bad', '--lab', '1', '--mode', 'swarm', '--worker', 'agent'])

            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(cli.main(['show', 'sw', '--overview']), 0)
            self.assertEqual(json.loads(out.getvalue())['worker'], 'agent')

    async def test_two_lane_artifact_handoff_and_traversal_rejection(self):
        with TemporaryDirectory() as tmp:
            session_dir = Path(tmp) / 'sessions/s1'
            session_dir.mkdir(parents=True)
            db_path = session_dir / 'archive.sqlite'
            script_body = "print('witness=42')\n"
            script_sha = hashlib.sha256(script_body.encode()).hexdigest()
            seen_requests = []

            async def fake_call(request):
                seen_requests.append(request)
                if len(seen_requests) == 1:
                    return {
                        'text': json.dumps({
                            'claim': 'Found witness 42.',
                            'argument': 'See check.py.',
                            'propose': 'Verify peer artifact.',
                        }),
                        'usage': {'input': 10, 'output': 5, 'totalTokens': 15},
                        'steps': 2,
                        'trace': [{
                            'op': 'run_python',
                            'path': 'work/check.py',
                            'sha256': script_sha,
                            'exit_code': 0,
                            'timed_out': False,
                            'duration_ms': 12,
                            'stdout': 'witness=42\n',
                            'stderr': '',
                        }],
                        'artifacts': [
                            {'path': 'check.py', 'sha256': script_sha, 'content': script_body},
                            {'path': '../escape.py', 'sha256': script_sha, 'content': script_body},
                            {'path': 'bad_hash.py', 'sha256': '0' * 64, 'content': script_body},
                        ],
                    }
                return {
                    'text': json.dumps({
                        'take': 1,
                        'used': [1],
                        'claim': 'Peer witness confirmed.',
                        'argument': 'Read peers/attempt-1/check.py.',
                        'outcome': 'addressed',
                    }),
                    'usage': {'input': 12, 'output': 6, 'totalTokens': 18},
                    'steps': 1,
                    'trace': [],
                    'artifacts': [],
                }

            with closing(archive.connect(db_path)) as db:
                archive.create(db, {
                    'problem': 'Test agent handoff.',
                    'mode': 'swarm',
                    'worker': 'agent',
                    'worker_steps': 5,
                    'lanes': 2,
                    'concurrency': 1,
                    'calls': 2,
                    'timeout': 30,
                    'wall_seconds': 60,
                    'max_tokens': 2048,
                    'model': 'gpt-6.2-astra',
                    'effort': 'high',
                    'lab': None,
                })
                self.assertEqual(await runtime.run(db, fake_call), '')
                cards = archive.cards(db)

            self.assertEqual(len(seen_requests), 2)
            self.assertEqual(seen_requests[0]['worker'], 'agent')
            self.assertEqual(seen_requests[0]['maxSteps'], 5)
            self.assertIsNone(seen_requests[0]['peerArtifactsDir'])
            self.assertEqual(seen_requests[1]['peerArtifactsDir'], str((session_dir / 'artifacts').resolve()))
            self.assertIn('peers/attempt-1/check.py', seen_requests[1]['prompt'])

            saved = session_dir / 'artifacts/attempt-1/check.py'
            self.assertTrue(saved.is_file())
            self.assertEqual(saved.read_text(), script_body)
            self.assertFalse((session_dir / 'escape.py').exists())
            self.assertFalse((session_dir / 'artifacts/escape.py').exists())

            agent_check = cards[0]['checks']['agent']
            self.assertEqual(agent_check['sandbox'], 'bwrap')
            self.assertEqual(agent_check['steps'], 2)
            self.assertEqual(len(agent_check['artifacts']), 1)
            self.assertEqual(agent_check['artifacts'][0]['path'], 'peers/attempt-1/check.py')

    def test_prompt_switches_between_agent_and_text_instructions(self):
        base = {'lab': None, 'problem': 'Check Schubert triple.'}
        agent_prompt = archive.prompt({**base, 'worker': 'agent'}, 0, [])
        text_prompt = archive.prompt({**base, 'worker': 'text'}, 0, [])
        self.assertIn('run_python', agent_prompt)
        self.assertIn('SymPy', agent_prompt)
        self.assertNotIn('There is no shell or browser', agent_prompt)
        self.assertIn('There is no shell or browser', text_prompt)
        self.assertNotIn('run_python', text_prompt)

    async def test_runtime_ask_invokes_pi_worker_and_maps_error_code(self):
        req = {
            'worker': 'agent',
            'model': 'nonexistent-model',
            'effort': 'high',
            'prompt': 'Test worker IPC.',
            'maxTokens': 1024,
            'timeoutMs': 5000,
            'maxSteps': 1,
            'schubertArchive': None,
            'peerArtifactsDir': None,
        }
        with self.assertRaisesRegex(runtime.StopRun, r'^INVALID_MODEL \(exit 1\)'):
            await runtime.ask(req, 'private')

    def test_agent_vs_text_defaults_with_legacy_defaults_json_and_overrides(self):
        with TemporaryDirectory() as tmp, patch.object(cli, 'SESSIONS', Path(tmp) / 'sessions'), \
             patch.object(cli, 'DEFAULTS', Path(tmp) / 'defaults.json'), \
             redirect_stdout(io.StringIO()):
            Path(tmp, 'defaults.json').write_text(json.dumps({
                'model': 'gpt-6.2-astra', 'effort': 'high', 'auth': 'pi-readonly',
                'calls': 4, 'concurrency': 1, 'timeout': 150, 'wall_seconds': 480,
                'max_tokens': 4096, 'exchange_every': 1,
            }))
            problem = Path(tmp) / 'problem.txt'
            problem.write_text('Check Schubert bound.')

            self.assertEqual(cli.main(['init', 'sw', '--problem', str(problem), '--mode', 'swarm']), 0)
            with closing(archive.connect(Path(tmp) / 'sessions/sw/archive.sqlite')) as db:
                cfg = archive.config(db)
                self.assertEqual((cfg['worker'], cfg['timeout'], cfg['attempt_timeout'],
                                  cfg['wall_seconds'], cfg['max_tokens'], cfg['worker_steps'], cfg['director_every']),
                                 ('agent', 150, 900, 1800, 16384, 16, 16))

            self.assertEqual(cli.main(['init', 'solo-t', '--problem', str(problem), '--mode', 'solo']), 0)
            with closing(archive.connect(Path(tmp) / 'sessions/solo-t/archive.sqlite')) as db:
                cfg = archive.config(db)
                self.assertEqual((cfg['worker'], cfg['timeout'], cfg['wall_seconds'], cfg['max_tokens']),
                                 ('text', 150, 480, 4096))
                self.assertNotIn('attempt_timeout', cfg)

            self.assertEqual(cli.main([
                'init', 'ex-agent', '--problem', str(problem), '--mode', 'exchange',
                '--worker', 'agent', '--max-tokens', '32768', '--attempt-timeout', '900',
                '--wall-seconds', '2400', '--max-model-calls', '15',
            ]), 0)
            with closing(archive.connect(Path(tmp) / 'sessions/ex-agent/archive.sqlite')) as db:
                cfg = archive.config(db)
                self.assertEqual((cfg['max_tokens'], cfg['attempt_timeout'],
                                  cfg['wall_seconds'], cfg['max_model_calls']),
                                 (32768, 900, 2400, 15))

            with self.assertRaisesRegex(SystemExit, '--attempt-timeout requires --worker agent'):
                cli.main(['init', 'bad-t', '--problem', str(problem), '--mode', 'solo', '--attempt-timeout', '300'])
            with self.assertRaisesRegex(SystemExit, '--director-every requires --mode swarm --worker agent'):
                cli.main(['init', 'bad-d', '--problem', str(problem), '--mode', 'solo', '--worker', 'agent', '--director-every', '8'])

    async def test_max_model_calls_cap_refund_extend_and_accounting(self):
        with TemporaryDirectory() as tmp, patch.object(cli, 'SESSIONS', Path(tmp) / 'sessions'), \
             patch.object(cli, 'DEFAULTS', Path(tmp) / 'defaults.json'):
            problem = Path(tmp) / 'problem.txt'
            problem.write_text('Budget accounting test.')
            with redirect_stdout(io.StringIO()):
                cli.main([
                    'init', 'cap', '--problem', str(problem), '--mode', 'swarm',
                    '--lanes', '2', '--concurrency', '2', '--calls', '6',
                    '--worker-steps', '5', '--max-model-calls', '7',
                ])

            gate1 = asyncio.Event()
            seen_caps = []
            async def fake_call(request):
                idx = len(seen_caps)
                seen_caps.append(request['maxSteps'])
                if idx == 0:
                    await asyncio.sleep(0.02)
                    gate1.set()
                    return {'text': json.dumps({'claim': 'c1', 'argument': 'a1'}),
                            'usage': {'totalTokens': 250}, 'steps': 3, 'trace': [], 'artifacts': []}
                if idx == 1:
                    await gate1.wait()
                    return {'text': json.dumps({'claim': 'c2', 'argument': 'a2'}),
                            'usage': {'totalTokens': 150}, 'steps': 2, 'trace': [], 'artifacts': []}
                return {'text': json.dumps({'claim': 'c3', 'argument': 'a3'}),
                        'usage': {'totalTokens': 100}, 'steps': 2, 'trace': [], 'artifacts': []}

            db_path = Path(tmp) / 'sessions/cap/archive.sqlite'
            with closing(archive.connect(db_path)) as db:
                self.assertEqual(await runtime.run(db, fake_call), '')
                ov_out = io.StringIO()
                with redirect_stdout(ov_out):
                    cli.main(['show', 'cap', '--overview'])
                ov = json.loads(ov_out.getvalue())
                self.assertEqual((ov['used'], ov['calls'], ov['model_calls'], ov['max_model_calls'], ov['total_tokens']),
                                 (3, 6, 7, 7, 500))
                plain_out = io.StringIO()
                with redirect_stdout(plain_out):
                    cli.main(['show', 'cap'])
                self.assertIn('3/6 attempts, 7/7 model calls, 500 tokens', plain_out.getvalue())

            self.assertEqual(seen_caps, [5, 2, 2])
            with self.assertRaisesRegex(SystemExit, 'at least one attempt'):
                cli.main(['extend', 'cap', '0'])
            with redirect_stdout(io.StringIO()) as ext_out:
                cli.main(['extend', 'cap', '0', '--model-calls', '3', '--lanes', '6', '--concurrency', '4', '--director-every', '20', '--auth', 'private'])
            self.assertIn('model-call budget: 10', ext_out.getvalue())
            self.assertIn('lanes: 6, concurrency: 4, auth: private', ext_out.getvalue())
            self.assertIn('director_every: 20', ext_out.getvalue())
            with closing(archive.connect(db_path)) as db:
                cfg = archive.config(db)
                self.assertEqual((cfg['lanes'], cfg['concurrency'], cfg['director_every'], cfg['auth']), (6, 4, 20, 'private'))
            with self.assertRaisesRegex(SystemExit, 'kept or increased'):
                cli.main(['extend', 'cap', '0', '--lanes', '2'])
            with self.assertRaisesRegex(SystemExit, 'must not exceed the number of lanes'):
                cli.main(['extend', 'cap', '0', '--concurrency', '7'])

    async def test_ask_streaming_progress_and_timeout_stats(self):
        ok_script = (
            'import sys, json; sys.stdin.read(); '
            'sys.stderr.write(\'delta-progress: {"type":"step","step":1,"maxSteps":2,"wrappingUp":false}\\n\'); '
            'sys.stderr.flush(); '
            'sys.stdout.write(json.dumps({"text":"{\\"claim\\":\\"ok\\"}","usage":{"totalTokens":42},"steps":1,"trace":[],"artifacts":[]})+"\\n")'
        )
        events = []
        real_exec = asyncio.create_subprocess_exec

        async def fake_exec_ok(*_cmd, **_kw):
            return await real_exec(sys.executable, '-c', ok_script, **_kw)

        req = {
            'worker': 'agent', 'model': 'gpt-6.2-astra', 'effort': 'high', 'prompt': 'p',
            'maxTokens': 1024, 'timeoutMs': 5000, 'stepTimeoutMs': 2000, 'maxSteps': 2,
            'schubertArchive': None, 'peerArtifactsDir': None,
        }
        with patch('runtime.asyncio.create_subprocess_exec', side_effect=fake_exec_ok):
            res = await runtime.ask(req, 'pi-readonly', on_progress=events.append)
        self.assertEqual(res['steps'], 1)
        self.assertEqual(events, [{'type': 'step', 'step': 1, 'maxSteps': 2, 'wrappingUp': False}])

        fail_script = (
            'import sys; sys.stdin.read(); '
            'sys.stderr.write("codex-bridge: TIMEOUT: The Codex request timed out.\\n"); '
            'sys.stderr.write(\'usage: {"input":7,"totalTokens":11}\\n\'); '
            'sys.stderr.write("steps: 2\\n"); '
            'sys.exit(1)'
        )

        async def fake_exec_fail(*_cmd, **_kw):
            return await real_exec(sys.executable, '-c', fail_script, **_kw)

        with patch('runtime.asyncio.create_subprocess_exec', side_effect=fake_exec_fail):
            with self.assertRaises(runtime.StopRun) as ctx:
                await runtime.ask(req, 'pi-readonly', on_progress=events.append)
        self.assertEqual(ctx.exception.code, 'TIMEOUT')
        self.assertEqual(ctx.exception.steps, 2)
        self.assertEqual(ctx.exception.usage, {'input': 7, 'totalTokens': 11})

    def test_cli_run_progress_streams_stderr_without_polluting_stdout(self):
        with TemporaryDirectory() as tmp, patch.object(cli, 'SESSIONS', Path(tmp) / 'sessions'), \
             patch.object(cli, 'DEFAULTS', Path(tmp) / 'defaults.json'):
            problem = Path(tmp) / 'problem.txt'
            problem.write_text('Progress CLI check.')
            with redirect_stdout(io.StringIO()):
                cli.main(['init', 'prog', '--problem', str(problem), '--mode', 'swarm', '--calls', '1'])

            real_exec = asyncio.create_subprocess_exec
            worker_script = (
                'import sys, json; req = json.loads(sys.stdin.read()); '
                'assert req["progress"] is True; '
                'sys.stderr.write(\'delta-progress: {"type":"step","step":1,"maxSteps":8,"wrappingUp":false}\\n\'); '
                'sys.stdout.write(json.dumps({"text":json.dumps({"claim":"done","argument":"ok"}),"usage":{"totalTokens":25},"steps":1,"trace":[],"artifacts":[]})+"\\n")'
            )

            async def fake_exec(*_cmd, **_kw):
                return await real_exec(sys.executable, '-c', worker_script, **_kw)

            out_buf = io.StringIO()
            err_buf = io.StringIO()
            with patch('runtime.asyncio.create_subprocess_exec', side_effect=fake_exec), \
                 redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc = cli.main(['run', 'prog', '--progress'])
            self.assertEqual(rc, 0)
            self.assertNotIn('delta-progress:', out_buf.getvalue())
            progress_lines = [line for line in err_buf.getvalue().splitlines() if line.startswith('delta-progress: ')]
            kinds = [json.loads(line.split('delta-progress: ', 1)[1])['type'] for line in progress_lines]
            self.assertEqual(kinds, ['attempt_start', 'step', 'attempt_done'])

    async def test_director_synthesis_prunes_stale_questions_protects_audits_and_guides_lanes(self):
        import session_ledger
        import swarm
        with TemporaryDirectory() as tmp, patch.object(cli, 'SESSIONS', Path(tmp) / 'sessions'), \
             patch.object(cli, 'DEFAULTS', Path(tmp) / 'defaults.json'):
            problem = Path(tmp) / 'problem.txt'
            problem.write_text('Test periodic director synthesis.')
            with redirect_stdout(io.StringIO()):
                cli.main([
                    'init', 'dirsyn', '--problem', str(problem), '--mode', 'swarm',
                    '--lanes', '2', '--concurrency', '1', '--calls', '5',
                    '--worker-steps', '16', '--director-every', '4', '--max-model-calls', '30',
                ])

            db_path = Path(tmp) / 'sessions/dirsyn/archive.sqlite'
            seen_requests = []
            progress = []
            worker_calls = 0

            async def fake_call(request):
                nonlocal worker_calls
                seen_requests.append(request)
                if request.get('role') == 'director':
                    return {
                        'text': json.dumps({
                            'summary': 'Audits pending on Q1; pivot off incremental exponent polishing onto strict-slack reductions.',
                            'priorities': [
                                'Test strict-slack Bruhat-chain obstruction on S5.',
                                'Audit proof-candidate #2 on Q1.',
                            ],
                            'prune': [
                                {'origin': 1, 'reason': 'must not prune audit_pending'},
                                {'origin': 2, 'reason': 'protected by keep_open'},
                                {'origin': 3, 'reason': 'incremental exponent chase'},
                                {'origin': 4, 'reason': 'would drop below minimum 2 open'},
                            ],
                            'keep_open': [2],
                        }),
                        'usage': {'input': 100, 'output': 40, 'totalTokens': 140},
                        'steps': 2,
                        'trace': [],
                        'artifacts': [],
                    }
                worker_calls += 1
                if worker_calls == 1:
                    card = {'direction': 'd1', 'kind': 'observation', 'claim': 'C1', 'argument': 'A1', 'propose': 'Q1 audit target'}
                elif worker_calls == 2:
                    card = {
                        'direction': 'd2', 'kind': 'proof-candidate', 'claim': 'C2', 'argument': 'A2',
                        'take': 1, 'outcome': 'addressed', 'propose': 'Q2 keep open',
                    }
                elif worker_calls == 3:
                    card = {'direction': 'd3', 'kind': 'observation', 'claim': 'C3', 'argument': 'A3', 'propose': 'Q3 stale'}
                elif worker_calls == 4:
                    card = {'direction': 'd4', 'kind': 'observation', 'claim': 'C4', 'argument': 'A4', 'propose': 'Q4 spare'}
                else:
                    card = {'direction': 'd5', 'kind': 'observation', 'claim': 'C5', 'argument': 'A5'}
                return {
                    'text': json.dumps(card),
                    'usage': {'input': 20, 'output': 10, 'totalTokens': 30},
                    'steps': 1,
                    'trace': [],
                    'artifacts': [],
                }

            with closing(archive.connect(db_path)) as db:
                self.assertEqual(await runtime.run(db, fake_call, on_progress=progress.append), '')
                board = {q['origin']: q for q in swarm.board_status(db)}
                self.assertEqual(board[1]['state'], 'audit_pending')
                self.assertEqual(board[2]['state'], 'open')
                self.assertEqual(board[3]['state'], 'pruned')
                self.assertEqual(board[3]['pruned_reason'], 'incremental exponent chase')
                # Safety guard kept at least 2 open non-audit questions (Q2 and Q4).
                self.assertEqual(board[4]['state'], 'open')
                self.assertEqual(archive.session_model_calls(db), 7)  # 5 worker steps + 2 director steps

            director_reqs = [r for r in seen_requests if r.get('role') == 'director']
            self.assertEqual(len(director_reqs), 1)
            self.assertEqual(director_reqs[0]['effort'], 'high')
            self.assertEqual(director_reqs[0]['maxSteps'], 4)
            # Worker #5 (after director) sees the Frontier Synthesis and top priorities.
            fifth_worker_prompt = seen_requests[-1]['prompt']
            self.assertIn('Frontier synthesis (updated at attempt #4; pruned 1 stale question(s)):', fifth_worker_prompt)
            self.assertIn('Test strict-slack Bruhat-chain obstruction on S5.', fifth_worker_prompt)
            # Progress emitted director_start and director_done.
            p_types = [e['type'] for e in progress]
            self.assertIn('director_start', p_types)
            self.assertIn('director_done', p_types)

            # Read-only ledger and CLI overview expose latest_synthesis and count director tokens.
            led = session_ledger.query_file(db_path)
            self.assertEqual(led['latest_synthesis']['at_attempt'], 4)
            self.assertEqual(led['latest_synthesis']['pruned_count'], 1)
            out = io.StringIO()
            with redirect_stdout(out):
                cli.main(['show', 'dirsyn', '--overview'])
            ov = json.loads(out.getvalue())
            self.assertEqual(ov['model_calls'], 7)
            self.assertEqual(ov['total_tokens'], 290)  # 5*30 + 140
            self.assertEqual(ov['latest_synthesis']['at_attempt'], 4)
