"""Tests for the public certificate contract and the paired offline protocol."""

import json
import unittest
from itertools import combinations
from random import Random

from . import evaluate, problem
from .experiment import Config, run


def _read_prompt(seed: int) -> tuple[int, set[tuple[int, int]], dict]:
    prompt = problem(seed)
    n = int(prompt.split("through ")[1].split(",")[0]) + 1
    missing = json.loads(prompt.split("missing pairs: ")[1].split(".\n")[0])
    schema = json.loads(prompt.split("matching this schema: ")[1].split(".\n")[0])
    edges = set(combinations(range(n), 2)) - {tuple(pair) for pair in missing}
    return n, edges, schema


class CheckerTests(unittest.TestCase):
    def test_scope_seed_and_schema(self) -> None:
        seed = 41
        n, edges, schema = _read_prompt(seed)
        result = evaluate(seed, {"blocks": []})
        degrees = [sum(v in edge for edge in edges) for v in range(n)]
        self.assertIs(result["valid"], True)
        self.assertEqual(result["score"], 0)
        self.assertEqual(result["upper_bound"], sum(d // 3 for d in degrees) // 4)
        self.assertEqual(result["scope"], problem(seed).splitlines()[0])
        self.assertEqual(schema["required"], ["blocks"])
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["properties"]["blocks"]["maxItems"], result["upper_bound"])
        self.assertEqual(problem(seed), problem(seed + 2**64))
        self.assertEqual(evaluate(-1, {"blocks": []}), evaluate(2**64 - 1, {"blocks": []}))
        self.assertNotEqual(_read_prompt(seed)[:2], _read_prompt(seed + 1)[:2])
        for bad in (True, 1.0, "1", None):
            with self.subTest(seed=bad), self.assertRaises(TypeError):
                problem(bad)
            with self.subTest(seed=bad), self.assertRaises(TypeError):
                evaluate(bad, {"blocks": []})

    def test_reuse_vertex_not_edge(self) -> None:
        n, edges, _ = _read_prompt(0)
        cliques = [c for c in combinations(range(n), 4) if set(combinations(c, 2)) <= edges]
        a = cliques[0]
        for overlap in (0, 1, 2, 3, 4):
            with self.subTest(overlap=overlap):
                b = next(c for c in cliques if len(set(a) & set(c)) == overlap)
                for pair in ((a, b), (b, a)):
                    result = evaluate(0, {"blocks": [list(block) for block in pair]})
                    self.assertIs(result["valid"], overlap < 2)
                    self.assertEqual(result["score"], 2 if overlap < 2 else 0)
                    if not result["valid"]:
                        self.assertIn("already uses", result["reason"])

    def test_bad_shapes_early_bound_and_vertex_checks(self) -> None:
        bound = evaluate(0, {"blocks": []})["upper_bound"]
        cases = (
            (None, "JSON object"),
            ('{"blocks":[]}', "JSON object"),
            ({}, "JSON object"),
            ({"blocks": [], "score": 99}, "JSON object"),
            ({"fake": []}, "JSON array"),
            ({"blocks": ()}, "JSON array"),
            ({"blocks": [None] * (bound + 1)}, "Too many blocks"),
            ({"blocks": [[0, 1, 2]]}, "four vertices"),
            ({"blocks": [(0, 1, 2, 3)]}, "four vertices"),
            ({"blocks": [[0, True, 2, 3]]}, "integer in range"),
            ({"blocks": [[0, 1.0, 2, 3]]}, "integer in range"),
            ({"blocks": [[0, 1, 2, 9999]]}, "integer in range"),
            ({"blocks": [[-1, 0, 1, 2]]}, "integer in range"),
            ({"blocks": [[0, 2, 1, 3]]}, "increasing"),
            ({"blocks": [[0, 1, 1, 3]]}, "increasing"),
        )
        for cert, reason in cases:
            with self.subTest(cert=cert):
                result = evaluate(0, cert)
                self.assertIs(result["valid"], False)
                self.assertEqual(result["score"], 0)
                self.assertIn(reason, result["reason"])
        cyclic = []
        cyclic.append(cyclic)
        self.assertIs(evaluate(0, {"blocks": cyclic})["valid"], False)

    def test_exact_against_packing_definition_in_rendered_graph(self) -> None:
        rng = Random(17)
        for seed in range(8):
            n, edges, _ = _read_prompt(seed)
            cliques = [c for c in combinations(range(n), 4) if set(combinations(c, 2)) <= edges]
            missing_edge = next(c for c in combinations(range(n), 4) if c not in cliques)
            self.assertIn("missing edge", evaluate(seed, {"blocks": [list(missing_edge)]})["reason"])
            for _ in range(40):
                blocks = rng.choices(cliques, k=rng.randrange(1, 7))
                pairs = [p for block in blocks for p in combinations(block, 2)]
                expected = len(set(pairs)) == len(pairs) and set(pairs) <= edges
                cert = {"blocks": [list(block) for block in blocks]}
                snapshot = json.loads(json.dumps(cert))
                result = evaluate(seed, cert)
                self.assertIs(result["valid"], expected)
                self.assertEqual(result["score"], len(blocks) if expected else 0)
                self.assertEqual(cert, snapshot)


class ExperimentTests(unittest.TestCase):
    def test_reproducible_aligned_control_and_budgets(self) -> None:
        config = Config(seeds=2, repeats=2, workers=3, epochs=4, steps=6, repair=5)
        report = run(config)
        self.assertEqual(report, run(config))
        self.assertEqual(len(report["trials"]), 36)
        traces = {}
        for row in report["trials"]:
            key = (row["seed"], row["repeat"], row["arm"])
            self.assertEqual(row["inspections"], 3 * row["epoch"] * 6 * 6)
            self.assertLessEqual(row["score"], row["upper_bound"])
            replay = evaluate(row["seed"], row["certificate"])
            self.assertIs(replay["valid"], True)
            self.assertEqual(replay["score"], row["score"])
            traces.setdefault(key, []).append(row["score"])
        for (seed, repeat, _), trace in traces.items():
            self.assertEqual(trace[0], traces[seed, repeat, "independent"][0])
            self.assertEqual(trace, sorted(trace))
        for row in report["summary"]:
            self.assertEqual(row["wins"] + row["ties"] + row["losses"], 4)
            if row["epoch"] == 1 or row["arm"] == "independent":
                self.assertEqual(row["mean_change"], 0)

    def test_cadence_does_not_change_independent_search(self) -> None:
        def independent_at_end(epochs: int, steps: int) -> dict:
            report = run(Config(seeds=1, repeats=1, workers=2, epochs=epochs, steps=steps))
            row = next(r for r in report["trials"] if r["arm"] == "independent" and r["epoch"] == epochs)
            return {key: val for key, val in row.items() if key != "epoch"}

        self.assertEqual(independent_at_end(4, 6), independent_at_end(24, 1))

    def test_bad_configuration(self) -> None:
        for config in (Config(workers=1), Config(repair=0), Config(seeds=-1)):
            with self.subTest(config=config), self.assertRaises(ValueError):
                run(config)


if __name__ == "__main__":
    unittest.main()
