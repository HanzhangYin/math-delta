"""One bounded repair experiment on the K4 conflict graph. No code from a model runs."""
from functools import lru_cache
from random import Random
from . import evaluate
from .experiment import _index, _members

index_for = lru_cache(maxsize=4)(_index)

GUIDE = '''For this graph you can request a local construction experiment instead of listing blocks by hand.
To do this, omit certificate. Set query.op to pack. Supply parent, release, order, and width inside query.
The tool enumerates feasible K4s. At each step it chooses among up to width candidates in rank order.
The orders least and most rank by the number of currently feasible cliques that conflict, including the candidate itself.
The random order chooses a feasible candidate uniformly. Width ranges from 1 to 16.
Omit salt for a distinct deterministic seed per attempt. Specify a nonnegative 32-bit salt to replay a trajectory.
Set parent to zero for a fresh start, or use the ID of a displayed card with a valid packing.
The tool first removes up to release random blocks from that parent (0 to 32). It fills the remainder greedily.
Choose one experiment and explain your mathematical reason. The tool saves its full witness and independent feasibility check.
Do not predict a score or assert the experiment succeeded. Do not manually enumerate the graph unless that serves your idea.'''


def repair(seed, query, parents):
    parent, release, width, salt = (query.get(k) for k in ('parent', 'release', 'width', 'salt'))
    order = query.get('order')
    if (any(type(x) is not int for x in (parent, release, width, salt)) or
            (parent != 0 and parent not in parents) or not 0 <= release <= 32 or not 1 <= width <= 16 or
            not 0 <= salt < 2**32 or order not in ('least', 'most', 'random')):
        return None, {'error': 'Invalid pack parameters or unavailable parent.'}
    rng = Random(salt)
    index = index_for(seed)
    all_live = (1 << len(index.blocks)) - 1
    live = all_live
    retained = list(parents[parent]['blocks']) if parent else []
    rng.shuffle(retained)
    retained = retained[release:]
    lookup = {b: i for i, b in enumerate(index.blocks)}
    for b in retained:
        live &= ~index.conflicts[lookup[tuple(b)]]
    result = retained.copy()
    comparisons = 0
    while live:
        choices = list(_members(live))
        rng.shuffle(choices)  # seeded tie-breaking
        if order == 'random':
            i = choices[0]
        else:
            comparisons += len(choices)
            choices.sort(key=lambda i: (index.conflicts[i] & live).bit_count(), reverse=order == 'most')
            i = rng.choice(choices[:width])
        result.append(list(index.blocks[i]))
        live &= ~index.conflicts[i]
    cert = {'blocks': result}
    if not evaluate(seed, cert)['valid']:
        raise RuntimeError('Internal repair invariant failed.')
    return cert, {'scope': 'One greedy maximal packing; not necessarily maximum.', 'source': 'trusted pack tool',
                  'retained_blocks': len(retained), 'rank_evaluations': comparisons, 'cliques': len(index.blocks),
                  'parent': parent}
