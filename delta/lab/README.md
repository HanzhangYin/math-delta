# K4 packing: controlled discovery testbed

Pack as many edge-disjoint 4-cliques as possible into a seeded graph on 18–22 vertices. Two cliques can share a vertex but cannot share an edge. A locally useful clique may block several compatible cliques in another packing, so adding or transplanting blocks is not always helpful.

## API

From the repository root, set `PYTHONPATH=delta`, or run from `delta/`. The lab uses only the Python 3.10+ standard library.

```python
from lab import problem, evaluate

prompt = problem(42)  # Full graph, objective, certificate schema, and scoring rule.
result = evaluate(42, {"blocks": []})  # Pass a parsed JSON value, not JSON text.
assert result["valid"] and result["score"] == 0
```

The seed must be an `int` (not a `bool`) and is reduced modulo `2**64`. The `scope` string identifies the normalized seed, graph size and counting bound. Each valid block raises the `score` by one. An infeasible or malformed input has `valid: false`, `score: 0`, and a `reason`; a genuine empty packing has `valid: true`, `score: 0`. The checker takes no claims about score or optimality from a certificate. It checks exactly six edges per block and looks for any edge used more than once. It rejects a list longer than the displayed `upper_bound` without inspecting its contents. That bound is valid because a vertex of degree `d` can occur in at most `floor(d/3)` blocks, and each block uses four vertices. A valid certificate that attains this bound proves optimality for its seed; a score below it is a lower bound only.

## Offline experiment

Run from `delta/`. Add `--json` for every paired trial and checkpoint, including the best certificate at each checkpoint.

```sh
python3 -B -m unittest -v lab.test_lab
python3 -B -m lab.experiment                         # Seeds 0–31, exchange every 32 steps
python3 -B -m lab.experiment --start-seed 32         # Disjoint replication, same cadence
python3 -B -m lab.experiment --epochs 768 --steps 1  # Seeds 0–31, exchange every step
```

Each graph has two search repeats, with four workers per repeat and stochastic choices aligned across arms. A worker forces a random clique into its current packing, dropping all conflicts, and inspects 20 refill cliques. It keeps non-worsening updates and accepts a loss of one block with probability 1/8. It saves its best packing separately. All workers start empty. The result of a trial is the largest archived packing, checked again by `evaluate`.

- **Independent:** workers never exchange packings.
- **Clone:** starting after the first epoch, every worker restarts each epoch from the previous population's best packing (ties use the first worker). Workers retain their individual archives.
- **Graft:** starting after the first epoch, each worker gets the previous worker's archived packing in a ring. Four of its 20 refill proposals per step come from that donor, sampled with replacement. The donor's proposals displace random proposals rather than adding work. Unlike cloning, incompatible donor cliques cannot remove existing blocks.

A candidate inspection is one anchor eviction or refill compatibility check using a precomputed clique-conflict mask. Each arm spends exactly 64,512 inspections per trial at the final checkpoint; arms also match at every checkpoint within a schedule. All workers draw the same random values in their paired arms, even when a sharing arm substitutes a donor proposal. Each graph's conflict index is precomputed once and is available to all arms. This controls search inspections, not elapsed time: the extra work to package and exchange archives is not charged. No models, external solvers, or network services take part.

### Results

Final checkpoint, Python 3.14.4. There are 64 paired trials per setting. W/T/L are counts relative to independent on the same graph and repeat. Distance is mean pairwise Jaccard distance between workers' final *current* clique sets; 0 means identical, 1 means no clique in common.

| Seeds / exchange frequency | Arm | Mean score | Mean paired change | W/T/L | Distance |
|---|---|---:|---:|---:|---:|
| 0–31 / 32 steps | Independent | 16.38 | — | — | .990 |
| | Clone | 17.70 | +1.328 | 52/10/2 | .372 |
| | Graft | 16.50 | +.125 | 16/38/10 | .989 |
| 32–63 / 32 steps | Independent | 17.11 | — | — | .993 |
| | Clone | 18.55 | +1.438 | 56/8/0 | .368 |
| | Graft | 17.19 | +.078 | 18/32/14 | .992 |
| 0–31 / every step | Independent | 16.38 | — | — | .990 |
| | Clone | 17.38 | +1.000 | 46/15/3 | .012 |
| | Graft | 16.53 | +.156 | 25/23/16 | .991 |

Clone beat independent on most paired trials in both seed sets, but did not win on every trial. More frequent cloning did worse on the same problem seeds and inspection budget, and left workers with almost identical packings. Cloning back to a saved best after each step also discards any sideways or downhill moves not recorded in that archive; the distance measurement alone does not explain the score difference. Graft preserved diversity but yielded only a small average improvement and lost some trials. No arm reached the counting bound. These are results for one search rule and graph family, not a claim about model collaboration or the true packing optima. In particular, two repeats on one graph are not two independent graph samples.
