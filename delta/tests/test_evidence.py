"""Independent checks for the general-problem pilot and the local reference boundary."""
import itertools
from pathlib import Path
import re
import sys
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from library import lookup, snapshot


class Evidence(unittest.TestCase):
    def test_even_run_generating_function(self):
        # D = (1-x)^2(1-x^3)^2-x^4. The returned formula says (1-x)D B = D+x^3.
        D = [0]*9
        for i, a in enumerate([1,-2,1]):
            for j,b in enumerate([1,-2,1]):
                D[i+3*j] += a*b
        D[4] -= 1
        den = [a-b for a,b in zip(D+[0],[0]+D)]
        b = []
        for n in range(15):
            total = 0
            for word in itertools.product('01', repeat=n):
                runs = re.findall('1+', ''.join(word))
                total += len(runs)%2==0 and all(len(r)%3==1 for r in runs)
            b.append(total)
            self.assertEqual(sum(d*b[n-i] for i,d in enumerate(den) if i<=n),
                             (D[n] if n<len(D) else 0) + (n==3))

    def test_excerpt_fidelity(self):
        s = snapshot(Path(__file__).resolve().parents[1] / 'examples/runs.txt')
        record, = lookup([s],dict(words='generating function'))['hits']
        self.assertEqual(record['sha256'],s['sha256'])
        i = record['start_char']
        self.assertEqual(record['quote'],s['text'][i:i+len(record['quote'])])
        self.assertEqual(lookup([],dict(words='nothing'))['hits'],[])
