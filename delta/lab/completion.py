"""Upper-bound extensions that keep an entire partial packing (not general repackings)."""
from functools import lru_cache
from itertools import combinations
from . import _instance, evaluate


def bound(seed, certificate):
    if not evaluate(seed, certificate)['valid']:
        raise ValueError('A residual bound requires a feasible packing.')
    neighbors = list(_instance(seed).neighbors)
    for block in certificate['blocks']:
        for v, w in combinations(block, 2):
            neighbors[v] &= ~(1 << w)
            neighbors[w] &= ~(1 << v)
    return residual_bound(neighbors, len(certificate['blocks']))


def residual_bound(neighbors, retained):
    caps = [s.bit_count() // 3 for s in neighbors]
    active = sum(1 << v for v, c in enumerate(caps) if c)
    local, relaxed = [], []
    for v, adj in enumerate(neighbors):
        vs = [w for w in range(len(neighbors)) if (adj & active) >> w & 1]
        triangles = [(1 << a) | (1 << b) | (1 << c) for a, b, c in combinations(vs, 3)
                     if neighbors[a] >> b & neighbors[a] >> c & neighbors[b] >> c & 1]
        support = 0
        for t in triangles:
            support |= t
        if support.bit_count() > 14:
            # Bounded relaxation: disjoint triangles need three distinct supported vertices each.
            local.append(support.bit_count() // 3)
            relaxed.append(v)
            continue

        @lru_cache(None)
        def disjoint(mask):
            if not mask:
                return 0
            u = mask & -mask
            best = disjoint(mask ^ u)
            for t in incident[u]:
                if t & mask == t:
                    best = max(best, 1 + disjoint(mask ^ t))
                    if best == mask.bit_count() // 3:
                        break
            return best

        incident = {1 << w: [t for t in triangles if t >> w & 1] for w in vs}
        local.append(disjoint(support))
        disjoint.cache_clear()
    return {'scope': 'Upper bound only on extensions retaining every submitted block.',
            'upper_bound': retained + sum(local)//4, 'degree_bound': retained + sum(caps)//4,
            'degree_caps': caps, 'triangle_caps': local, 'relaxed_vertices': relaxed}
