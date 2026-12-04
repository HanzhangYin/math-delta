"""Reproduce the live pilot's two distinct constructions and test its proposed obstruction."""
import json
from . import evaluate
from .completion import bound
from .oracle import repair


def study():
    seed = 489
    def run(parent, release, width, salt, parents):
        cert, _ = repair(seed, dict(parent=parent, release=release, order='least', width=width, salt=salt), parents)
        return cert
    initial = run(0, 0, 3, 19, {})
    donor = run(1, 6, 5, 489, {1: initial})
    prefixes = []
    for n in range(len(initial['blocks'])+1):
        bounds = bound(seed, {'blocks': initial['blocks'][:n]})
        prefixes.append([n, bounds['degree_bound'], bounds['upper_bound']])
    # A no-model follow-up. Try a fixed small schedule, not an unbounded optimizer.
    best = initial
    trace = []
    for k in range(128):
        repacked = run(1, 1+k%8, 1+k%5, k, {1: best})
        if len(repacked['blocks']) > len(best['blocks']):
            best = repacked
            trace.append([k+1, len(best['blocks'])])
    return dict(seed=seed, initial=evaluate(seed, initial), inherited=evaluate(seed, donor),
                prefix_bounds=prefixes, improvements=trace, follow_up=evaluate(seed, best), certificate=best)


if __name__ == '__main__':
    print(json.dumps(study(), indent=2))
