"""Exercise interactive commands through the same CLI used by scripts."""
import io
from contextlib import redirect_stdout, closing
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import archive
import cli
from terminal import terminal


class Terminal(unittest.TestCase):
    def test_create_reopen_and_extend(self):
        answers = ['new', 'example', 'Count words', 'of length n.', '.', 'swarm', '3',
                   'open', '1', 'extend', '2', 'show', 'quit']
        with TemporaryDirectory() as folder, patch.object(cli, 'SESSIONS', Path(folder)), \
             patch.object(cli, 'DEFAULTS', Path(folder) / 'defaults.json'), \
             patch('builtins.input', side_effect=answers), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(terminal(cli.SESSIONS, cli.main), 0)
            self.assertIn('example (swarm mode): 0/5 attempts', out.getvalue())
            with closing(archive.connect(Path(folder) / 'example/archive.sqlite')) as db:
                self.assertEqual(archive.config(db)['problem'], 'Count words\nof length n.')
