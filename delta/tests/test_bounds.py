"""Exhaustively compare the triangle obstruction with feasible packings of small graphs."""
from itertools import combinations
from functools import lru_cache
from pathlib import Path
from random import Random
import sys
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lab import evaluate
from lab.completion import residual_bound
from lab.oracle import repair
from lab.study import study


class Bounds(unittest.TestCase):
    def test_enumerated_optima(self):
        rng = Random(631)
        for _ in range(20):
            n = 8
            neighbors = [0]*n
            for v,w in combinations(range(n),2):
                if rng.random() < .77:
                    neighbors[v] |= 1<<w
                    neighbors[w] |= 1<<v
            masks = [sum(1<<(v*n+w) for v,w in combinations(block,2)) for block in combinations(range(n),4)
                     if all(neighbors[v]>>w&1 for v,w in combinations(block,2))]
            @lru_cache(None)
            def exact(start, taken):
                return max([0]+[1+exact(i+1,taken|masks[i]) for i in range(start,len(masks)) if not masks[i]&taken])
            b = residual_bound(neighbors,0)
            self.assertLessEqual(exact(0,0),b['upper_bound'])
            self.assertLessEqual(b['upper_bound'],b['degree_bound'])

    def test_cannot_get_hidden_parent(self):
        c, note = repair(489, dict(parent=1,release=1,order='least',width=1,salt=19), {})
        self.assertIsNone(c)
        self.assertIn('error',note)

    def test_replay(self):
        s = study()
        self.assertEqual((s['initial']['score'],s['inherited']['score']), (16,15))
        self.assertEqual(s['prefix_bounds'][9], [9,19,18])
        self.assertEqual(s['prefix_bounds'][14], [14,19,16])
        self.assertEqual(evaluate(489,s['certificate'])['score'],17)


if __name__ == '__main__':
    unittest.main()
