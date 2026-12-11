"""Unit tests for focus controls: lane tracks, actionable Director, live steering, and audit cap."""
import asyncio
from contextlib import closing, redirect_stdout
import fcntl
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import archive
import cli
import runtime
import swarm
import watch


class FocusControlsTests(unittest.TestCase):
    def test_track_parsing_and_lane_isolation(self):
        tracks = swarm.parse_track_specs(['A:PIT hardness', 'B:nc-rank derandomization'])
        self.assertEqual([t['name'] for t in tracks], ['A', 'B'])
        cfg = dict(tracks=tracks)
        self.assertEqual(swarm.lane_track(cfg, 0)['name'], 'A')
        self.assertEqual(swarm.lane_track(cfg, 1)['name'], 'B')
        self.assertEqual(swarm.lane_track(cfg, 2)['name'], 'A')
        self.assertEqual(swarm.lane_track(cfg, 3)['name'], 'B')

        with self.assertRaises(ValueError):
            swarm.parse_track_specs(['no-colon'])
        with self.assertRaises(ValueError):
            swarm.parse_track_specs(['A:one', 'A:dup'])

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / 'archive.sqlite'
            scfg = dict(
                format=1, mode='swarm', worker='agent', model='gpt-6.2-astra', effort='high',
                calls=20, lanes=4, concurrency=2, tracks=tracks, problem='Root test.',
            )
            with closing(archive.connect(db_path)) as db:
                archive.create(db, scfg)
                with db:
                    db.execute("INSERT INTO attempts(id,lane,started,ended,state,shown,card,checks) VALUES(1,0,1,2,'done','[]','{}','{}')")
                    db.execute("INSERT INTO attempts(id,lane,started,ended,state,shown,card,checks) VALUES(2,1,1,2,'done','[]','{}','{}')")
                    db.execute("INSERT INTO questions(origin,question,track) VALUES(1,'Track A work','A')")
                    db.execute("INSERT INTO questions(origin,question,track) VALUES(2,'Track B work','B')")
                # Lane 0 (Track A) should only see Track A's question, not Track B's.
                offers_a = swarm.offers(db, 2, lane=0, track='A', lanes_in_track=2)
                self.assertEqual([q['origin'] for q in offers_a], [1])
                offers_b = swarm.offers(db, 2, lane=1, track='B', lanes_in_track=2)
                self.assertEqual([q['origin'] for q in offers_b], [2])

    def test_actionable_director_seeds_tasks_closes_routes_and_prunes(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / 'archive.sqlite'
            tracks = swarm.parse_track_specs(['A:PIT hardness', 'B:nc-rank'])
            scfg = dict(
                format=1, mode='swarm', worker='agent', model='gpt-6.2-astra', effort='high',
                calls=20, lanes=4, concurrency=2, tracks=tracks, problem='Root test.',
            )
            with closing(archive.connect(db_path)) as db:
                archive.create(db, scfg)
                with db:
                    db.execute("INSERT INTO attempts(id,lane,started,ended,state,shown,card,checks) VALUES(1,0,1,2,'done','[]','{\"claim\":\"c1\",\"argument\":\"a1\"}','{}')")
                    db.execute("INSERT INTO attempts(id,lane,started,ended,state,shown,card,checks) VALUES(2,1,1,2,'done','[]','{\"claim\":\"c2\",\"argument\":\"a2\"}','{}')")
                    db.execute("INSERT INTO questions(origin,question,needs_audit,audit_target,track) VALUES(1,'Low-value audit',1,1,'A')")
                    db.execute("INSERT INTO questions(origin,question,track) VALUES(2,'Stale micro-case','B')")
                syn_payload = json.dumps(dict(
                    summary='Focus on PIT and nc-rank.',
                    priorities=['Test nc-rank on S7', 'Reduce SDIT to Schubert'],
                    closed_routes=['Slack-1 hook micro-cases', 'Bonferroni shallow CNFs'],
                    seed_questions=[
                        dict(question='Compute rank vs nc-rank on all balanced S7 triples', track='B'),
                        dict(question='Attempt linear-matrix encoding of 3x3 Edmonds gadget', track='A'),
                    ],
                    prune=[
                        dict(origin=2, reason='micro-case'),
                        dict(origin=1, reason='off-track audit', allow_audit=True),
                    ],
                ))
                syn = swarm.record_synthesis(db, 2, syn_payload, valid_tracks=['A', 'B'])
                self.assertEqual(len(syn['seeded']), 2)
                self.assertEqual(syn['closed_routes'], ['Slack-1 hook micro-cases', 'Bonferroni shallow CNFs'])
                self.assertEqual({p['origin'] for p in syn['pruned']}, {1, 2})

                # Seeded tasks have negative origins and rank first in offers()
                offers_b = swarm.offers(db, 3, lane=1, track='B', lanes_in_track=2)
                self.assertEqual(len(offers_b), 1)
                self.assertLess(offers_b[0]['origin'], 0)
                self.assertEqual(offers_b[0]['priority'], 2)
                self.assertEqual(offers_b[0]['source'], 'director')

                # archive.include_handoff must handle negative seeded origins cleanly
                mem = archive.include_handoff(db, [], offers_b[0])
                self.assertEqual(mem, [])

                g = swarm.guide(
                    offers_b, None, offers_b[0], synthesis=syn,
                    track_info=tracks[1], directives=dict(steer=[], retire=[]),
                )
                self.assertIn('ASSIGNED LANE TRACK [B]', g)
                self.assertIn('CLOSED / RETIRED ROUTES', g)
                self.assertIn('Slack-1 hook micro-cases', g)
                self.assertIn('HIGH-PRIORITY TASK', g)

    def test_live_steering_cli_idle_and_locked_inbox_and_runtime_pickup(self):
        with tempfile.TemporaryDirectory() as td:
            sessions = Path(td)
            prob = Path(td) / 'prob.txt'
            prob.write_text('Determine Schubert complexity.\n', encoding='utf-8')
            old_sessions = cli.SESSIONS
            try:
                cli.SESSIONS = sessions
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli.main([
                        'init', 'steer-demo', '--problem', str(prob), '--mode', 'swarm',
                        '--worker', 'agent', '--lanes', '4', '--concurrency', '2', '--calls', '10',
                        '--director-every', '20',
                        '--track', 'A:PIT hardness', '--track', 'B:nc-rank',
                    ])
                self.assertEqual(rc, 0)

                # 1. Idle session: steer applies immediately
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli.main([
                        'steer', 'steer-demo', 'Drop all hook cases immediately',
                        '--track', 'B', '--retire', 'Slack-1 hooks',
                        '--seed', 'Check S7 rank vs nc-rank gap',
                    ])
                self.assertEqual(rc, 0)
                res_idle = json.loads(buf.getvalue())
                self.assertEqual(res_idle['delivery'], 'applied_now')

                snap = watch.load_snapshot(sessions / 'steer-demo')
                self.assertEqual(len(snap['directives']['steer']), 1)
                self.assertEqual(len(snap['directives']['retire']), 1)
                self.assertEqual(snap['counts']['seeded_open'], 1)
                frame, _, _ = watch.render_dashboard(snap, width=100, height=30, color=False)
                self.assertIn('STEER (1 active, 1 retired)', frame)

                # 2. Simulated live session (writer.lock held): steer queues lock-free to steering.jsonl
                folder = sessions / 'steer-demo'
                with (folder / 'writer.lock').open('a') as lf:
                    fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc = cli.main([
                            'steer', 'steer-demo', 'Focus Track A on 3x3 symbolic det',
                            '--track', 'A', '--seed', 'Encode 3x3 Edmonds matrix in S8',
                            '--director-now',
                        ])
                    self.assertEqual(rc, 0)
                    res_live = json.loads(buf.getvalue())
                    self.assertEqual(res_live['delivery'], 'queued_live')
                    self.assertTrue((folder / 'steering.jsonl').is_file())

                # 3. Runtime ingests steering.jsonl, injects directive into worker prompt, and triggers director_now!
                seen_prompts = []
                director_calls = []

                async def fake_call(req):
                    if req.get('role') == 'director':
                        director_calls.append(req['prompt'])
                        return dict(
                            text=json.dumps(dict(
                                summary='Directed synthesis.',
                                priorities=['P1', 'P2'],
                                closed_routes=['Dead route'],
                                seed_questions=[],
                                prune=[],
                            )),
                            usage=dict(input=10, output=10),
                            steps=1,
                        )
                    seen_prompts.append(req['prompt'])
                    return dict(
                        text=json.dumps(dict(
                            direction='Track test',
                            kind='observation',
                            claim='Checked task.',
                            argument='Verified.',
                            next='Done.',
                            used=[],
                        )),
                        usage=dict(input=10, output=10),
                        steps=1,
                    )

                with closing(archive.connect(folder / 'archive.sqlite')) as db:
                    stop = asyncio.run(runtime.run(db, call=fake_call, turn_limit=2))
                self.assertEqual(stop, '')
                self.assertFalse((folder / 'steering.jsonl').exists())
                self.assertEqual(len(director_calls), 1)
                self.assertTrue(any('LIVE USER STEERING DIRECTIVES' in p for p in seen_prompts))
                self.assertTrue(any('ASSIGNED LANE TRACK [A]' in p for p in seen_prompts))
            finally:
                cli.SESSIONS = old_sessions

    def test_track_health_stagnation_detection_director_prompt_and_watch(self):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            db_path = folder / 'archive.sqlite'
            tracks = swarm.parse_track_specs(['A:PIT hardness', 'B:nc-rank derandomization'])
            scfg = dict(
                format=1, mode='swarm', worker='agent', model='gpt-6.2-astra', effort='high',
                calls=30, lanes=4, concurrency=2, tracks=tracks, problem='Root test.',
            )
            with closing(archive.connect(db_path)) as db:
                archive.create(db, scfg)
                with db:
                    # Track A (even lanes 0, 2): 5 obstructions, 0 audited -> stagnant
                    for idx in range(1, 6):
                        lane = 0 if idx % 2 else 2
                        card = json.dumps(dict(kind='obstruction', claim=f'A obstr {idx}', argument='arg', direction='A dir'))
                        db.execute(
                            "INSERT INTO attempts(id,lane,started,ended,state,shown,card,checks) VALUES(?,?,1,2,'done','[]',?,'{}')",
                            (idx, lane, card),
                        )
                    # Track B (odd lanes 1, 3): 4 obstructions + 1 audited proof-candidate -> NOT stagnant
                    for offset in range(4):
                        aid = 6 + offset
                        lane = 1 if offset % 2 == 0 else 3
                        card = json.dumps(dict(kind='obstruction', claim=f'B obstr {offset}', argument='arg', direction='B dir'))
                        db.execute(
                            "INSERT INTO attempts(id,lane,started,ended,state,shown,card,checks) VALUES(?,?,1,2,'done','[]',?,'{}')",
                            (aid, lane, card),
                        )
                    aud_card = json.dumps(dict(kind='proof-candidate', outcome='audited', claim='B theorem', argument='proof', direction='B dir'))
                    db.execute(
                        "INSERT INTO attempts(id,lane,started,ended,state,shown,card,checks) VALUES(10,1,1,2,'done','[]',?,'{}')",
                        (aud_card,),
                    )

                health = {h['track']: h for h in swarm.track_health(db, scfg)}
                self.assertTrue(health['A']['stagnant'])
                self.assertEqual(health['A']['recent_obstructions'], 5)
                self.assertIn('STAGNANT', health['A']['alert'])
                self.assertFalse(health['B']['stagnant'])
                self.assertEqual(health['B']['recent_audited'], 1)

                dprompt = swarm.director_prompt(db, scfg)
                self.assertIn('STAGNATION / PARADIGM-SHIFT ALERTS', dprompt)
                self.assertIn('Track A appears STAGNANT', dprompt)
                self.assertIn('"recharter_tracks"', dprompt)

            snap = watch.load_snapshot(folder)
            self.assertTrue(any(h['track'] == 'A' and h['stagnant'] for h in snap['track_health']))
            frame, _, _ = watch.render_dashboard(snap, width=110, height=34, color=False)
            self.assertIn('STAGNANT: Track A (5/5 obstr, 0 aud)', frame)

    def test_director_recharter_updates_config_and_prunes_stale_worker_questions(self):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            db_path = folder / 'archive.sqlite'
            tracks = swarm.parse_track_specs(['A:Old SDIT hardness', 'B:Old nc-rank'])
            scfg = dict(
                format=1, mode='swarm', worker='agent', model='gpt-6.2-astra', effort='high',
                calls=30, lanes=4, concurrency=2, tracks=tracks, problem='Root test.',
            )
            with closing(archive.connect(db_path)) as db:
                archive.create(db, scfg)
                with db:
                    db.execute("INSERT INTO attempts(id,lane,started,ended,state,shown,card,checks) VALUES(1,0,1,2,'done','[]','{\"claim\":\"c1\",\"argument\":\"a1\"}','{}')")
                    db.execute("INSERT INTO attempts(id,lane,started,ended,state,shown,card,checks) VALUES(2,0,1,2,'done','[]','{\"claim\":\"c2\",\"argument\":\"a2\"}','{}')")
                    db.execute("INSERT INTO attempts(id,lane,started,ended,state,shown,card,checks) VALUES(3,1,1,2,'done','[]','{\"claim\":\"c3\",\"argument\":\"a3\"}','{}')")
                    # Track A unclaimed worker question (should be pruned by recharter prune_open=True)
                    db.execute("INSERT INTO questions(origin,question,source,track) VALUES(1,'Stale Track A worker Q','worker','A')")
                    # Track A pending audit (must be preserved by recharter)
                    db.execute("INSERT INTO questions(origin,question,source,needs_audit,audit_target,track) VALUES(2,'Track A audit','worker',1,2,'A')")
                    # Track B unclaimed worker question (must be preserved)
                    db.execute("INSERT INTO questions(origin,question,source,track) VALUES(3,'Track B worker Q','worker','B')")

                syn_payload = json.dumps(dict(
                    summary='Track A premise superseded; pivot A to Types B/C/D vanishing.',
                    priorities=['Extend vanishing pencil to Type C'],
                    closed_routes=['SDIT hardness of Type A vanishing'],
                    recharter_tracks=[
                        dict(
                            track='A',
                            focus='Types B/C/D Schubert vanishing in P',
                            reason='Type A vanishing already proved in P',
                            prune_open=True,
                        ),
                    ],
                    seed_questions=[
                        dict(question='Build symplectic Flag_C(n) conormal pencil', track='A'),
                    ],
                    prune=[],
                ))
                syn = swarm.record_synthesis(db, 3, syn_payload, valid_tracks=['A', 'B'])
                self.assertEqual(len(syn['rechartered']), 1)
                self.assertEqual(syn['rechartered'][0]['track'], 'A')
                self.assertEqual(syn['rechartered'][0]['pruned_open'], 1)

                updated_cfg = archive.config(db)
                self.assertEqual(swarm.lane_track(updated_cfg, 0)['focus'], 'Types B/C/D Schubert vanishing in P')
                self.assertEqual(swarm.lane_track(updated_cfg, 1)['focus'], 'Old nc-rank')

                # Check question closure states
                q_states = {r['origin']: r['closed'] for r in db.execute('SELECT origin, closed FROM questions')}
                self.assertEqual(q_states[1], 1)  # stale worker Q on A closed
                self.assertEqual(q_states[2], 0)  # pending audit on A preserved
                self.assertEqual(q_states[3], 0)  # Track B worker Q preserved
                self.assertTrue(any(oid < 0 and closed == 0 for oid, closed in q_states.items()))

                latest = swarm.latest_synthesis(db)
                self.assertEqual(len(latest['rechartered']), 1)

            snap = watch.load_snapshot(folder)
            syn_frame, _ = watch.render_syntheses_view(snap['syntheses'], width=100, height=30, color=False)
            self.assertIn('Rechartered Track A: Types B/C/D Schubert vanishing in P', syn_frame)

    def test_cli_steer_recharter_idle_and_live_runtime_reload(self):
        with tempfile.TemporaryDirectory() as td:
            sessions = Path(td)
            prob = Path(td) / 'prob.txt'
            prob.write_text('Determine Schubert complexity.\n', encoding='utf-8')
            old_sessions = cli.SESSIONS
            try:
                cli.SESSIONS = sessions
                with redirect_stdout(io.StringIO()):
                    rc = cli.main([
                        'init', 'recharter-demo', '--problem', str(prob), '--mode', 'swarm',
                        '--worker', 'agent', '--lanes', '2', '--concurrency', '1', '--calls', '10',
                        '--director-every', '20',
                        '--track', 'A:Initial A focus', '--track', 'B:Initial B focus',
                    ])
                self.assertEqual(rc, 0)

                # Invalid track name must fail fast
                with self.assertRaises(SystemExit):
                    cli.main(['steer', 'recharter-demo', '--recharter', 'Z:Bad track'])

                # 1. Idle recharter applies immediately
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli.main(['steer', 'recharter-demo', '--recharter', 'A:User rechartered A focus'])
                self.assertEqual(rc, 0)
                res_idle = json.loads(buf.getvalue())
                self.assertEqual(res_idle['delivery'], 'applied_now')
                self.assertEqual(res_idle['applied'][0]['op'], 'recharter')

                folder = sessions / 'recharter-demo'
                with closing(archive.connect(folder / 'archive.sqlite')) as db:
                    self.assertEqual(swarm.lane_track(archive.config(db), 0)['focus'], 'User rechartered A focus')

                # 2. Live recharter while writer.lock is held + director_now
                with (folder / 'writer.lock').open('a') as lf:
                    fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc = cli.main([
                            'steer', 'recharter-demo',
                            '--recharter', 'B:Live rechartered B focus',
                            '--director-now',
                        ])
                    self.assertEqual(rc, 0)
                    res_live = json.loads(buf.getvalue())
                    self.assertEqual(res_live['delivery'], 'queued_live')

                seen_prompts = []
                director_prompts = []
                progress_events = []

                async def fake_call(req):
                    if req.get('role') == 'director':
                        director_prompts.append(req['prompt'])
                        return dict(
                            text=json.dumps(dict(
                                summary='Director recharters A again.',
                                priorities=['P1', 'P2'],
                                closed_routes=[],
                                recharter_tracks=[
                                    dict(track='A', focus='Director dynamic A focus', reason='paradigm shift', prune_open=True),
                                ],
                                seed_questions=[],
                                prune=[],
                            )),
                            usage=dict(input=10, output=10),
                            steps=1,
                        )
                    seen_prompts.append(req['prompt'])
                    return dict(
                        text=json.dumps(dict(
                            direction='Track test',
                            kind='observation',
                            claim='Checked task.',
                            argument='Verified.',
                            next='Done.',
                            used=[],
                        )),
                        usage=dict(input=10, output=10),
                        steps=1,
                    )

                with closing(archive.connect(folder / 'archive.sqlite')) as db:
                    stop = asyncio.run(runtime.run(
                        db, call=fake_call, turn_limit=2, on_progress=progress_events.append,
                    ))
                    self.assertEqual(stop, '')
                    final_cfg = archive.config(db)
                    self.assertEqual(swarm.lane_track(final_cfg, 0)['focus'], 'Director dynamic A focus')
                    self.assertEqual(swarm.lane_track(final_cfg, 1)['focus'], 'Live rechartered B focus')

                # Director saw live-rechartered Track B; workers saw BOTH Director's Track A and live Track B!
                self.assertEqual(len(director_prompts), 1)
                self.assertIn('Live rechartered B focus', director_prompts[0])
                self.assertTrue(any('Director dynamic A focus' in p for p in seen_prompts))
                self.assertTrue(any('Live rechartered B focus' in p for p in seen_prompts))
                dir_done = [ev for ev in progress_events if ev.get('type') == 'director_done']
                self.assertEqual(len(dir_done), 1)
                self.assertEqual(dir_done[0]['rechartered'], 1)
            finally:
                cli.SESSIONS = old_sessions

    def test_audit_horizon_catches_constructions_and_director_retires_stale_steer(self):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            db_path = folder / 'archive.sqlite'
            tracks = swarm.parse_track_specs(['A:Track A', 'B:Track B'])
            scfg = dict(
                format=1, mode='swarm', worker='agent', model='gpt-6.2-astra', effort='high',
                calls=30, lanes=4, concurrency=2, tracks=tracks, audit_horizon=6, problem='Root test.',
            )
            with closing(archive.connect(db_path)) as db:
                archive.create(db, scfg)
                with db:
                    # 6 partial constructions on Track A (0 obstructions, 0 audited) -> hits audit_horizon=6!
                    for idx in range(1, 7):
                        lane = 0 if idx % 2 else 2
                        card = json.dumps(dict(kind='construction', outcome='partial', claim=f'A partial {idx}', argument='arg', direction='A'))
                        db.execute(
                            "INSERT INTO attempts(id,lane,started,ended,state,shown,card,checks) VALUES(?,?,1,2,'done','[]',?,'{}')",
                            (idx, lane, card),
                        )
                    # Track B has a fresh audited result -> healthy
                    aud = json.dumps(dict(kind='proof-candidate', outcome='audited', claim='B proved', argument='ok', direction='B'))
                    db.execute("INSERT INTO attempts(id,lane,started,ended,state,shown,card,checks) VALUES(7,1,1,2,'done','[]',?,'{}')", (aud,))
                    d_a_steer = swarm.add_directive(db, 'steer', 'Old locking A steer', track='A')
                    d_a_retire = swarm.add_directive(db, 'retire', 'Closed A route', track='A')
                    d_b_steer = swarm.add_directive(db, 'steer', 'Healthy B steer', track='B')

                health = {h['track']: h for h in swarm.track_health(db, scfg)}
                self.assertTrue(health['A']['audit_drought'])
                self.assertTrue(health['A']['stagnant'])
                self.assertEqual(health['A']['since_last_audit'], 6)
                self.assertFalse(health['B']['stagnant'])
                self.assertEqual(health['B']['since_last_audit'], 0)

                # Director asks to retire all three directives: only stagnant Track A's steer may be retired!
                syn = swarm.record_synthesis(
                    db, 7,
                    json.dumps(dict(
                        summary='Pivot Track A away from exhausted route.',
                        priorities=['P1', 'P2'],
                        closed_routes=[],
                        recharter_tracks=[dict(track='A', focus='Orthogonal A target', reason='audit drought', prune_open=True)],
                        retire_directives=[d_a_steer, d_a_retire, d_b_steer],
                        seed_questions=[],
                        prune=[],
                    )),
                    valid_tracks=['A', 'B'],
                )
                self.assertEqual([d['id'] for d in syn['retired_directives']], [d_a_steer])
                rem = swarm.active_directives(db)
                self.assertEqual([d['id'] for d in rem['steer']], [d_b_steer])
                self.assertEqual([d['id'] for d in rem['retire']], [d_a_retire])

            snap = watch.load_snapshot(folder)
            frame, _, _ = watch.render_dashboard(snap, width=110, height=34, color=False)
            self.assertIn('Track A (6 since audit)', frame)
            syn_frame, _ = watch.render_syntheses_view(snap['syntheses'], width=100, height=30, color=False)
            self.assertIn(f'Retired stale directives: #{d_a_steer}', syn_frame)

    def test_steer_ttl_auto_expires(self):
        with tempfile.TemporaryDirectory() as td:
            sessions = Path(td)
            prob = Path(td) / 'prob.txt'
            prob.write_text('Root problem.\n', encoding='utf-8')
            old_sessions = cli.SESSIONS
            try:
                cli.SESSIONS = sessions
                with redirect_stdout(io.StringIO()):
                    cli.main([
                        'init', 'ttl-demo', '--problem', str(prob), '--mode', 'swarm',
                        '--worker', 'agent', '--lanes', '2', '--concurrency', '1', '--calls', '10',
                    ])
                with redirect_stdout(io.StringIO()):
                    rc = cli.main(['steer', 'ttl-demo', 'Temporary direction', '--ttl', '2'])
                self.assertEqual(rc, 0)
                with closing(archive.connect(sessions / 'ttl-demo' / 'archive.sqlite')) as db:
                    self.assertEqual(len(swarm.active_directives(db, current_done=0)['steer']), 1)
                    self.assertEqual(len(swarm.active_directives(db, current_done=1)['steer']), 1)
                    self.assertEqual(len(swarm.active_directives(db, current_done=2)['steer']), 0)
            finally:
                cli.SESSIONS = old_sessions

    def test_fresh_eyes_lane_isolation_and_prompt(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / 'archive.sqlite'
            tracks = swarm.parse_track_specs(['A:Track A', 'B:Track B'])
            scfg = dict(
                format=1, mode='swarm', worker='agent', model='gpt-6.2-astra', effort='high',
                calls=20, lanes=4, concurrency=2, tracks=tracks, fresh_eyes=True, problem='Root test.',
            )
            self.assertFalse(swarm.is_fresh_eyes_lane(scfg, 0))
            self.assertFalse(swarm.is_fresh_eyes_lane(scfg, 1))
            self.assertTrue(swarm.is_fresh_eyes_lane(scfg, 2))
            self.assertTrue(swarm.is_fresh_eyes_lane(scfg, 3))

            with closing(archive.connect(db_path)) as db:
                archive.create(db, scfg)
                with db:
                    c_aud = json.dumps(dict(kind='proof-candidate', outcome='audited', claim='Audited baseline', argument='proof', direction='A'))
                    c_part = json.dumps(dict(kind='construction', outcome='partial', claim='Noisy micro-case', argument='arg', direction='A'))
                    db.execute("INSERT INTO attempts(id,lane,started,ended,state,shown,card,checks) VALUES(1,0,1,2,'done','[]',?,'{}')", (c_aud,))
                    db.execute("INSERT INTO attempts(id,lane,started,ended,state,shown,card,checks) VALUES(2,0,1,2,'done','[]',?,'{}')", (c_part,))
                    db.execute("INSERT INTO questions(origin,question,source,priority,track) VALUES(2,'Worker micro-branch','worker',0,'A')")
                    swarm.seed_question(db, 'Director priority task', source='director', priority=2, track='A')

                # Fresh-eyes lane 2 sees ONLY audited note #1, NOT unverified micro-case #2
                mem = archive.select(db, 'swarm', 2, fresh_eyes=True)
                self.assertEqual([m['id'] for m in mem], [1])

                # Fresh-eyes offers skip regular worker follow-ups, keeping priority-2 seeds
                offers_fe = swarm.offers(db, 3, lane=2, track='A', fresh_eyes=True)
                self.assertEqual(len(offers_fe), 1)
                self.assertLess(offers_fe[0]['origin'], 0)

                g = swarm.guide(
                    offers_fe, None, offers_fe[0], peer_directions=['Noisy peer dir'],
                    track_info=tracks[0], fresh_eyes=True,
                )
                self.assertIn('FRESH-EYES / ORTHOGONAL LANE', g)
                self.assertNotIn('Noisy peer dir', g)

    def test_stagnation_early_stop_saves_budget(self):
        with tempfile.TemporaryDirectory() as td:
            sessions = Path(td)
            prob = Path(td) / 'prob.txt'
            prob.write_text('Root problem.\n', encoding='utf-8')
            old_sessions = cli.SESSIONS
            try:
                cli.SESSIONS = sessions
                with redirect_stdout(io.StringIO()):
                    rc = cli.main([
                        'init', 'early-stop', '--problem', str(prob), '--mode', 'swarm',
                        '--worker', 'agent', '--lanes', '2', '--concurrency', '1', '--calls', '20',
                        '--director-every', '4', '--stagnation-stop', '3', '--fresh-eyes',
                        '--track', 'A:Alpha', '--track', 'B:Beta',
                    ])
                self.assertEqual(rc, 0)
                events = []

                async def fake_call(req):
                    if req.get('role') == 'director':
                        return dict(
                            text=json.dumps(dict(
                                summary='Tried pivoting.',
                                priorities=['P1', 'P2'],
                                closed_routes=[],
                                seed_questions=[],
                                prune=[],
                            )),
                            usage=dict(input=10, output=10),
                            steps=1,
                        )
                    return dict(
                        text=json.dumps(dict(
                            direction='Special family',
                            kind='construction',
                            outcome='partial',
                            claim='Narrow partial result.',
                            argument='Verified.',
                            next='Try another.',
                            used=[],
                        )),
                        usage=dict(input=10, output=10),
                        steps=1,
                    )

                with closing(archive.connect(sessions / 'early-stop' / 'archive.sqlite')) as db:
                    stop = asyncio.run(runtime.run(db, call=fake_call, on_progress=events.append))
                    done_n = db.execute("SELECT count(*) FROM attempts WHERE state='done'").fetchone()[0]
                self.assertIn('all tracks stagnant past audit horizon 3', stop)
                # Stopped at 6 attempts (3 per track) instead of burning all 20!
                self.assertEqual(done_n, 6)
                self.assertTrue(any(ev.get('type') == 'stagnation_stop' for ev in events))
            finally:
                cli.SESSIONS = old_sessions


if __name__ == '__main__':
    unittest.main()
