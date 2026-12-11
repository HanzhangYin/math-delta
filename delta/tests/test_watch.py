"""Unit tests for the read-only live terminal dashboard (delta/watch.py)."""
from contextlib import closing
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import archive
import cli
import swarm
import watch


def _make_session(sessions_dir: Path, name: str, *, with_log=True):
    folder = sessions_dir / name
    folder.mkdir(parents=True)
    db_path = folder / 'archive.sqlite'
    cfg = dict(
        format=1,
        mode='swarm',
        worker='agent',
        model='gpt-6.2-astra',
        effort='high',
        auth='private',
        calls=20,
        max_model_calls=200,
        lanes=4,
        concurrency=2,
        worker_steps=16,
        director_every=10,
        web_literature=True,
        problem='Test problem statement.',
    )
    now = 1700000000.0
    with closing(archive.connect(db_path)) as db:
        archive.create(db, cfg)
        card1 = dict(
            direction='Check obstruction',
            kind='obstruction',
            claim='Safe claim\x1b[31mINJECTED\x1b[0m\x07 with control chars.',
            argument='Line 1\n\x1b]0;pwned\x07Line 2',
            next='Follow up',
            propose='Test next case',
            outcome='audited',
            used=[],
        )
        checks1 = dict(agent=dict(
            steps=6,
            runs=[dict(path='work/check.py', exit_code=0, timed_out=False, duration_ms=120, stdout='ok 42')],
            artifacts=[dict(path='peers/attempt-1/check.py')],
        ))
        usage1 = dict(input=1000, cacheRead=9000, output=500, reasoning=200)
        with db:
            db.execute(
                "INSERT INTO attempts(id,lane,started,ended,state,shown,card,checks,usage) VALUES(1,0,?,?, 'done','[]',?,?,?)",
                (now, now + 45.0, json.dumps(card1), json.dumps(checks1), json.dumps(usage1)),
            )
            db.execute(
                "INSERT INTO attempts(id,lane,started,ended,state,shown,error) VALUES(2,1,?,?, 'failed','[]',?)",
                (now + 10.0, now + 20.0, 'PROVIDER_FAILED'),
            )
            db.execute(
                "INSERT INTO attempts(id,lane,started,state,shown) VALUES(3,2,?,'pending','[]')",
                (now + 50.0,),
            )
        swarm.record_synthesis(
            db, 1,
            json.dumps(dict(
                summary='Frontier summary for test.',
                priorities=['Priority one', 'Priority two'],
                prune=[],
            )),
            usage=dict(input=500, cacheRead=1500, output=100, reasoning=0),
            steps=2,
        )
    if with_log:
        log_lines = [
            'Running test in swarm mode.',
            'delta-progress: ' + json.dumps(dict(type='attempt_start', attempt=3, lane=2, maxSteps=16)),
            'delta-progress: ' + json.dumps(dict(type='step', attempt=3, lane=2, step=5, maxSteps=16, wrappingUp=False)),
            'delta-progress: ' + json.dumps(dict(type='tool', attempt=3, lane=2, step=5, maxSteps=16, tool='run_python', target='verify.py')),
            'delta-progress: ' + json.dumps(dict(type='tool', attempt=1, lane=0, step=1, maxSteps=16, tool='literature_search', target='Schubert')),
            'delta-progress: ' + json.dumps(dict(type='tool', attempt=1, lane=0, step=2, maxSteps=16, tool='schubert_history', target='pieri')),
        ]
        (folder / 'run.log').write_text('\n'.join(log_lines) + '\n', encoding='utf-8')
    return folder, now + 90.0


class WatchTests(unittest.TestCase):
    def test_sanitize_strips_escapes_and_controls(self):
        raw = 'hello\x1b[31mred\x1b[0m\x1b]0;title\x07\r\n\t\x00world'
        cleaned = watch.sanitize(raw)
        self.assertNotIn('\x1b', cleaned)
        self.assertNotIn('\x07', cleaned)
        self.assertNotIn('\x00', cleaned)
        self.assertIn('hellored', cleaned)
        self.assertIn('world', cleaned)

    def test_find_latest_session(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f1, _ = _make_session(root, 'older-session', with_log=False)
            f2, _ = _make_session(root, 'newer-session', with_log=True)
            old_t = time.time() - 3600
            new_t = time.time()
            import os
            os.utime(f1 / 'archive.sqlite', (old_t, old_t))
            os.utime(f2 / 'run.log', (new_t, new_t))
            self.assertEqual(watch.find_latest_session(root), 'newer-session')

    def test_load_snapshot_and_renders(self):
        with tempfile.TemporaryDirectory() as td:
            folder, now = _make_session(Path(td), 'demo-swarm')
            snap = watch.load_snapshot(folder, now=now)
            self.assertEqual(snap['status'], 'RUNNING')
            self.assertEqual(snap['counts']['done'], 1)
            self.assertEqual(snap['counts']['failed'], 1)
            self.assertEqual(snap['counts']['pending'], 1)
            self.assertEqual(snap['counts']['audited'], 1)
            self.assertEqual(snap['counts']['obstructions'], 1)
            self.assertEqual(snap['counts']['syntheses'], 1)
            # 6 steps from attempt 1 + 1 from failed attempt 2 (attempt_model_calls) + 2 from synthesis
            self.assertGreaterEqual(snap['model_calls'], 8)
            # Cache hit: (9000 + 1500) / (1000 + 500 + 9000 + 1500) = 10500 / 12000 = 87.5%
            self.assertAlmostEqual(snap['tokens']['cache_hit_pct'], 87.5, places=1)
            self.assertEqual(snap['tools']['literature_search'], 1)
            self.assertEqual(snap['tools']['schubert_history'], 1)
            self.assertEqual(len(snap['active_workers']), 1)
            w = snap['active_workers'][0]
            self.assertEqual(w['id'], 3)
            self.assertEqual(w['step'], 5)
            self.assertEqual(w['tool'], 'run_python')
            self.assertEqual(w['target'], 'verify.py')

            frame, sel, scr = watch.render_dashboard(snap, width=100, height=32, color=False)
            self.assertIn('DELTA WATCH', frame)
            self.assertIn('demo-swarm', frame)
            self.assertIn('verify.py', frame)
            self.assertIn('DIRECTOR SYNTHESIS #1', frame)
            self.assertNotIn('\x1b', frame)
            self.assertEqual(sel, 0)
            self.assertEqual(scr, 0)

            audited = watch.filter_attempts(snap['attempts'], 'audited')
            self.assertEqual([a['id'] for a in audited], [1])
            failed = watch.filter_attempts(snap['attempts'], 'failed')
            self.assertEqual([a['id'] for a in failed], [2])

            detail, dscr = watch.render_attempt_detail(audited[0], width=90, height=28, color=False)
            self.assertIn('ATTEMPT #1 DETAIL', detail)
            self.assertIn('work/check.py', detail)
            self.assertNotIn('\x1b', detail)
            self.assertEqual(dscr, 0)

            sview, sscr = watch.render_syntheses_view(snap['syntheses'], width=90, height=24, color=False)
            self.assertIn('Frontier summary for test.', sview)
            self.assertIn('Priority one', sview)
            self.assertEqual(sscr, 0)

    def test_director_active_event_parsed(self):
        with tempfile.TemporaryDirectory() as td:
            folder, now = _make_session(Path(td), 'dir-session', with_log=False)
            log_lines = [
                'delta-progress: ' + json.dumps(dict(type='director_start', atAttempt=20, maxSteps=4)),
                'delta-progress: ' + json.dumps(dict(type='step', role='director', step=2, maxSteps=4)),
                'delta-progress: ' + json.dumps(dict(type='tool', role='director', tool='session_search', target='ledger')),
            ]
            (folder / 'run.log').write_text('\n'.join(log_lines) + '\n', encoding='utf-8')
            snap = watch.load_snapshot(folder, now=now)
            self.assertEqual(snap['status'], 'DIRECTOR')
            self.assertIsNotNone(snap['director_active'])
            self.assertEqual(snap['director_active']['step'], 2)
            self.assertEqual(snap['director_active']['tool'], 'session_search')

    def test_read_key_escape_sequences(self):
        import os
        cases = [
            (b'\x1b[A', 'UP'),
            (b'\x1b[B', 'DOWN'),
            (b'\x1bOA', 'UP'),
            (b'\x1bOB', 'DOWN'),
            (b'\x1b[1;2A', 'UP'),
            (b'\x1b[5~', 'PGUP'),
            (b'\x1b[6~', 'PGDN'),
            (b'\x1b[H', 'HOME'),
            (b'\x1b[F', 'END'),
            (b'\x1b', 'ESC'),
            (b'\r', 'ENTER'),
            (b'j', 'j'),
        ]
        for payload, expected in cases:
            r_fd, w_fd = os.pipe()
            try:
                os.write(w_fd, payload)
                got = watch._read_key(r_fd, 0.2)
                self.assertEqual(got, expected, f'failed for {payload!r}')
            finally:
                os.close(r_fd)
                os.close(w_fd)

    def test_cli_watch_once(self):
        with tempfile.TemporaryDirectory() as td:
            sessions = Path(td)
            _make_session(sessions, 'cli-demo')
            old_sessions = cli.SESSIONS
            try:
                cli.SESSIONS = sessions
                from contextlib import redirect_stdout
                import io
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli.main(['watch', '--once', '--no-color'])
                self.assertEqual(rc, 0)
                out = buf.getvalue()
                self.assertIn('cli-demo', out)
                self.assertIn('ACTIVE WORKERS', out)
            finally:
                cli.SESSIONS = old_sessions


if __name__ == '__main__':
    unittest.main()
