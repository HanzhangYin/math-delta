"""Paired offline search benchmark. Run with ``python -m lab.experiment`` from delta/."""

import argparse
import json
from dataclasses import asdict, dataclass
from itertools import combinations
from random import Random
from statistics import mean

from . import _instance, evaluate


@dataclass(frozen=True)
class Config:
    start_seed: int = 0
    seeds: int = 32
    repeats: int = 2
    workers: int = 4
    epochs: int = 24
    steps: int = 32
    repair: int = 20


@dataclass(frozen=True)
class _CandidateIndex:
    blocks: tuple[tuple[int, ...], ...]
    conflicts: tuple[int, ...]


def _index(seed: int) -> _CandidateIndex:
    graph = _instance(seed)
    n = len(graph.neighbors)
    edge_claimants = [0] * (n * n)
    blocks, edges_by_block = [], []
    for block in combinations(range(n), 4):
        pairs = tuple(combinations(block, 2))
        if not all((graph.neighbors[a] >> b) & 1 for a, b in pairs):
            continue
        bit = 1 << len(blocks)
        edges = tuple(n * a + b for a, b in pairs)
        for edge in edges:
            edge_claimants[edge] |= bit
        edges_by_block.append(edges)
        blocks.append(block)
    conflicts = []
    for edges in edges_by_block:
        mask = 0
        for edge in edges:
            mask |= edge_claimants[edge]
        # The mask includes the block itself, so the same lookup rejects duplicates.
        conflicts.append(mask)
    return _CandidateIndex(tuple(blocks), tuple(conflicts))


def _members(packing: int) -> tuple[int, ...]:
    indices = []
    while packing:
        low = packing & -packing
        indices.append(low.bit_length() - 1)
        packing ^= low
    return tuple(indices)


@dataclass
class _Worker:
    rng: Random
    current: int = 0
    best: int = 0
    inspections: int = 0

    def step(self, conflicts: tuple[int, ...], repair: int, donor: tuple[int, ...]) -> None:
        """Force one anchor, then inspect exactly `repair` possible additions."""
        n = len(conflicts)
        anchor = self.rng.randrange(n)
        pack = (self.current & ~conflicts[anchor]) | (1 << anchor)
        self.inspections += 1
        for slot in range(repair):
            candidate = self.rng.randrange(n)
            if slot < 4:
                # Draw even in control arms to align future random numbers across arms.
                draw = self.rng.getrandbits(32)
                if donor:
                    candidate = donor[draw % len(donor)]
            self.inspections += 1
            if not pack & conflicts[candidate]:
                pack |= 1 << candidate
        size = pack.bit_count()
        current_size = self.current.bit_count()
        downhill = self.rng.randrange(8) == 0
        if size >= current_size or (downhill and size == current_size - 1):
            self.current = pack
            if size > self.best.bit_count():
                self.best = pack


def _run(seed: int, repeat: int, config: Config, index: _CandidateIndex, arm: str) -> list[dict]:
    workers = [_Worker(Random(f"{seed}:{repeat}:{i}")) for i in range(config.workers)]
    checkpoints = {1, (config.epochs + 1) // 2, config.epochs}
    rows = []
    for epoch in range(1, config.epochs + 1):
        donors = [()] * len(workers)
        if epoch > 1:
            if arm == "clone":
                elite = max((w.best for w in workers), key=int.bit_count)
                for worker in workers:
                    worker.current = elite
            elif arm == "graft":
                # Use last epoch's archives: no worker can observe this epoch's moves.
                donors = [_members(workers[i - 1].best) for i in range(len(workers))]
        for worker, donor in zip(workers, donors):
            for _ in range(config.steps):
                worker.step(index.conflicts, config.repair, donor)
        if epoch not in checkpoints:
            continue
        winner = max((w.best for w in workers), key=int.bit_count)
        certificate = {"blocks": [list(index.blocks[i]) for i in _members(winner)]}
        result = evaluate(seed, certificate)
        inspections = sum(w.inspections for w in workers)
        expected = epoch * config.workers * config.steps * (config.repair + 1)
        if not result["valid"] or result["score"] != winner.bit_count():
            raise RuntimeError(f"Invalid benchmark construction: {result}")
        if inspections != expected:
            raise RuntimeError(f"Expected {expected} candidate inspections, got {inspections}")
        distances = [
            (a.current ^ b.current).bit_count() / max(1, (a.current | b.current).bit_count())
            for a, b in combinations(workers, 2)
        ]
        rows.append({
            "seed": seed, "repeat": repeat, "arm": arm, "epoch": epoch,
            "score": result["score"], "upper_bound": result["upper_bound"],
            "inspections": inspections, "mean_current_distance": mean(distances),
            "certificate": certificate,
        })
    return rows


def _summarize(rows: list[dict]) -> list[dict]:
    baseline = {
        (r["seed"], r["repeat"], r["epoch"]): r["score"]
        for r in rows if r["arm"] == "independent"
    }
    summary = []
    for epoch in sorted({r["epoch"] for r in rows}):
        for arm in ("independent", "clone", "graft"):
            group = [r for r in rows if r["arm"] == arm and r["epoch"] == epoch]
            diffs = [r["score"] - baseline[r["seed"], r["repeat"], epoch] for r in group]
            summary.append({
                "epoch": epoch, "arm": arm, "mean_score": mean(r["score"] for r in group),
                "mean_change": mean(diffs), "wins": sum(d > 0 for d in diffs),
                "ties": diffs.count(0), "losses": sum(d < 0 for d in diffs),
                "at_bound": sum(r["score"] == r["upper_bound"] for r in group),
                "inspections": group[0]["inspections"],
                "mean_current_distance": mean(r["mean_current_distance"] for r in group),
            })
    return summary


def run(config: Config) -> dict:
    """Return a reproducible paired comparison; check every reported winning certificate."""
    if min(config.seeds, config.repeats, config.epochs, config.steps, config.repair) < 1:
        raise ValueError("seeds, repeats, epochs, steps and repair must be positive")
    if config.workers < 2:
        raise ValueError("at least two workers are required for sharing")
    rows = []
    for seed in range(config.start_seed, config.start_seed + config.seeds):
        index = _index(seed)
        if not index.blocks:
            raise ValueError(f"Seed {seed} has no candidate cliques to inspect")
        for repeat in range(config.repeats):
            for arm in ("independent", "clone", "graft"):
                rows.extend(_run(seed, repeat, config, index, arm))
    return {"config": asdict(config), "summary": _summarize(rows), "trials": rows}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for key, value in asdict(Config()).items():
        parser.add_argument(f"--{key.replace('_', '-')}", type=int, default=value)
    parser.add_argument("--json", action="store_true", help="emit config, summary and paired trial rows")
    args = vars(parser.parse_args())
    as_json = args.pop("json")
    try:
        report = run(Config(**args))
    except ValueError as exc:
        parser.error(str(exc))
    if as_json:
        print(json.dumps(report, indent=2))
        return
    print(report["config"])
    print("epoch  inspections  arm          score     delta  W/T/L     bound  distance")
    for row in report["summary"]:
        wtl = f'{row["wins"]}/{row["ties"]}/{row["losses"]}'
        print(
            f'{row["epoch"]:5}  {row["inspections"]:11}  {row["arm"]:11}  '
            f'{row["mean_score"]:5.2f}  {row["mean_change"]:+8.3f}  {wtl:8}  '
            f'{row["at_bound"]:5}  {row["mean_current_distance"]:8.3f}'
        )


if __name__ == "__main__":
    main()
