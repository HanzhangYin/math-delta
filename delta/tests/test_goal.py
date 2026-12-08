"""Drive consecutive goal turns through the same CLI used by the Pi extension."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cli
import runtime


class Goal(unittest.TestCase):
    def test_goal_retains_directions_and_budget_across_runs(self):
        def command(*args):
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(cli.main(list(args)), 0)
            return out.getvalue()

        prompts = []

        async def reply(request, auth):
            prompts.append(request['prompt'])
            return dict(text='{"claim":"Candidate","argument":"Fixture argument"}', usage={})

        with TemporaryDirectory() as tmp, patch.object(cli, 'SESSIONS', Path(tmp) / 'sessions'), \
             patch.object(cli, 'DEFAULTS', Path(tmp) / 'defaults.json'), patch.object(runtime, 'ask', reply):
            objective = Path(tmp) / 'objective'
            objective.write_text('Classify finite cases.')
            goal = json.loads(command('goal', '--start', str(objective)))
            name = goal['session']
            self.assertEqual(json.loads(command('goal')), goal)
            command('run', name, '--goal-turn')
            self.assertEqual(len(prompts), 2)
            direction = Path(tmp) / 'direction'
            direction.write_text('Test the boundary at n=0.')
            command('run', name, '--goal-turn', '--follow-up', str(direction))
            self.assertEqual(len(prompts), 4)
            for prompt in prompts[2:]:
                self.assertIn(objective.read_text(), prompt)
                self.assertIn(direction.read_text(), prompt)
                self.assertIn('Fixture argument', prompt)
            with self.assertRaisesRegex(SystemExit, 'budget exhausted'):
                command('run', name, '--goal-turn', '--follow-up', str(direction))
            saved = json.loads(command('show', name, '--json'))
            self.assertEqual(saved['config']['goal_updates'], [direction.read_text()])
            self.assertEqual(saved['config']['calls'], 4)
            command('extend', name, '1')
            command('run', name, '--goal-turn')
            self.assertEqual(len(prompts), 5)
            self.assertIsNone(json.loads(command('goal', '--clear')))
            self.assertEqual(json.loads(command('show', name, '--overview'))['used'], 5)
            self.assertNotEqual(json.loads(command('goal', '--start', str(objective)))['session'], name)
            with self.assertRaisesRegex(SystemExit, 'selected goal changed'):
                command('run', name, '--goal-turn')
