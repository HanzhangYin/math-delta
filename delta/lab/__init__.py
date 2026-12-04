"""A seeded extremal testbed with a bounded, exact certificate checker."""

import json
from dataclasses import dataclass
from itertools import combinations
from random import Random

__all__ = ("problem", "evaluate")


def problem(seed: int) -> str:
    """Render a self-contained edge-packing problem and its JSON certificate schema."""
    graph = _instance(seed)
    missing = [
        [a, b] for a, b in combinations(range(len(graph.neighbors)), 2)
        if not (graph.neighbors[a] >> b) & 1
    ]
    vertex = {"type": "integer", "minimum": 0, "maximum": len(graph.neighbors) - 1}
    block = {"type": "array", "minItems": 4, "maxItems": 4, "items": vertex}
    schema = {
        "type": "object", "required": ["blocks"], "additionalProperties": False,
        "properties": {"blocks": {"type": "array", "maxItems": graph.bound, "items": block}},
    }
    return (
        f"{graph.scope}\n"
        f"Vertices: integers 0 through {len(graph.neighbors) - 1}, inclusive. All unordered "
        f"pairs of distinct vertices are edges except these missing pairs: {json.dumps(missing)}.\n"
        "Find as many edge-disjoint copies of K4 (complete graphs on four vertices) as you can. "
        "Each block lists four distinct vertices in strictly increasing order. All six pairs "
        "in a block must be edges. No pair may appear in two blocks; a vertex can. "
        "The order of blocks does not matter. Use integer JSON tokens (e.g. 1, not 1.0).\n"
        f"Return one JSON object matching this schema: {json.dumps(schema)}.\n"
        'Example empty certificate: {"blocks":[]}. Each feasible certificate scores its '
        "number of blocks, so submit partial packings too. Invalid certificates score zero. "
        "The upper bound is a counting bound, not a promise of attainability."
    )


def evaluate(seed: int, certificate: object) -> dict:
    """Check a parsed JSON value exactly; return feasibility, score, and instance scope."""
    graph = _instance(seed)
    scope = {"scope": graph.scope, "upper_bound": graph.bound}
    checked = _check(graph, certificate)
    if isinstance(checked, str):
        return {**scope, "valid": False, "score": 0, "reason": checked}
    return {**scope, "valid": True, "score": checked}


def _check(graph: "_Graph", certificate: object) -> int | str:
    if type(certificate) is not dict or len(certificate) != 1:
        return 'Expected a JSON object with exactly one key, "blocks".'
    key, blocks = next(iter(certificate.items()))
    if type(key) is not str or key != "blocks" or type(blocks) is not list:
        return 'Expected "blocks" to be a JSON array.'
    if len(blocks) > graph.bound:
        return f"Too many blocks: the counting upper bound is {graph.bound}."

    used = set()
    for i, block in enumerate(blocks):
        if type(block) is not list or len(block) != 4:
            return f"Block {i} must be an array of four vertices."
        if any(type(v) is not int or not 0 <= v < len(graph.neighbors) for v in block):
            return f"Block {i} contains a vertex that is not an integer in range."
        a, b, c, d = block
        if not a < b < c < d:
            return f"Block {i} must have distinct vertices in strictly increasing order."
        for pair in combinations(block, 2):
            u, v = pair
            if not (graph.neighbors[u] >> v) & 1:
                return f"Block {i} uses missing edge {pair}."
            if pair in used:
                return f"Block {i} uses edge {pair}, which an earlier block already uses."
            used.add(pair)
    return len(blocks)


@dataclass(frozen=True)
class _Graph:
    neighbors: tuple[int, ...]
    bound: int
    scope: str


def _instance(seed: int) -> _Graph:
    if type(seed) is not int:
        raise TypeError("seed must be an integer (not a boolean)")
    seed %= 1 << 64
    rng = Random(seed)
    n = 18 + rng.getrandbits(8) % 5
    neighbors = [0] * n
    edges = 0
    for a, b in combinations(range(n), 2):
        if rng.getrandbits(8) < 204:
            neighbors[a] |= 1 << b
            neighbors[b] |= 1 << a
            edges += 1
    # A block containing v claims three edges at v and contributes four vertex incidences.
    bound = sum(mask.bit_count() // 3 for mask in neighbors) // 4
    scope = (
        f"K4 edge packing, seed {seed}: {n} vertices, {edges} edges, "
        f"score upper bound {bound}."
    )
    return _Graph(tuple(neighbors), bound, scope)
