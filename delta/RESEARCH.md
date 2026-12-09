# Investigation 001: exchange an object or exchange an obstruction?

**Finding.** In the small live pilot, giving the second trajectory the first one's construction did not raise the best packing score. What it transferred instead was an idea for ruling out completions. That idea survived a mathematical check and became an executable research instrument. This is evidence of a useful intermediate result, not evidence that collaboration beats a single model.

## Why this architecture

A chat transcript intermixes conjectures, definitions, attempts, and tool output. Copying it to everyone spends input tokens and can spread the first attractive mistake. Independent restarts avoid contagion, but discard a good reduction or witness. Delta tests a middle ground: restart from the question and a **small set of attributable mathematical notes**, including both checkable objects and ideas without a score. The experiment can disable exchange without changing the underlying model or tool set.

Sources of design hypotheses, not validation of Delta:

* [FunSearch (Romera-Paredes et al.)](https://deepmind.google/discover/blog/funsearch-making-new-discoveries-in-mathematical-sciences-using-large-language-models/): pair proposals with a deterministic evaluator. Here the model can specify a bounded experiment; we do not run generated programs or treat the finite evaluator as a proof referee.
* [MAP-Elites (Mouret & Clune)](https://arxiv.org/abs/1504.04909): preserve qualitatively different candidates rather than filtering solely by the objective. Delta's unscored slot is a small test of this principle, not an implementation of MAP-Elites. Free-text direction labels are a weak diversity proxy.
* [Scaling LLM Test-Time Compute Optimally (Snell et al.)](https://arxiv.org/abs/2408.03314): allocation depends on the problem and verifier. Isolate reasoning effort, number of attempts, parallelism and communication as different experimental variables. Equal attempt counts are not equal token consumption.

Pi source investigated: `packages/agent/src/agent-loop.ts` (context preparation, tool cycles, continuation), `packages/coding-agent/src/core/{sdk,session-manager,auth-storage,model-runtime}.ts`, `core/compaction/`, `core/extensions/`, `core/tools/`, `examples/sdk/` and `examples/extensions/subagent/`. The SDK defaults can discover resources, persist conversation trees and run coding tools. These are useful for development but a poor experimental control. Delta uses neither global session discovery nor conversational compaction. It selects mathematical artifacts explicitly. The bridge uses pi-ai's provider-owned OAuth, catalog and streaming API. `src/cli/auth-check.ts` and `ReadOnlyAuthStorage` provided a supported non-refreshing reuse path; `print-bearer-token` may refresh and was not used. See [Pi CLI auth options](../packages/coding-agent/docs/cli.md) and [OpenAI's Codex auth guide](https://developers.openai.com/codex/auth).

## Experiments and revisions, in order

1. **Development:** two Pi subagents, verified catalog ID `openai-codex/gpt-6.2-sol`, thinking `high`, investigated OAuth and a checkable lab independently. The development roles were not carried into the research scheduler. No experimental extension was installed in Pi.
2. **Offline control:** four stochastic search trajectories on generated K4 edge-packing instances. Independent restarts, periodically cloning the best state, and grafting peer proposals each used exactly 64,512 candidate inspections per paired trial. Across seeds 0–31 and two repeats, periodic cloning beat independent in 52 trials, tied in 10 and lost in two. It gained 1.328 blocks on average. More frequent cloning had a smaller gain and nearly eliminated final-state diversity. A disjoint seed set reproduced the periodic-clone advantage. Grafting showed little gain. See [methods, all arms and reproduction commands](lab/README.md). These are not language-model trials. Inspection matching excludes communication overhead.
3. **Live, direct construction, seed 489:** a high-effort call with a 4,096 output-token cap failed without an archive card. The initial wrapper lost the specific failure code. A one-question OAuth smoke test succeeded. After better error classification, both medium-effort arms stopped after their first call with `INCOMPLETE` under the same cap. The arms never reached an exchange step. No scores or token counts were imputed. Old failed sessions remain visible via `list`.
4. **Revision:** instead of asking the model to enumerate by hand, let it select a conflict ordering, tie width, random seed, and optional inherited packing for **one** bounded local experiment. Exact evaluation always checks the resulting certificate. This changes the research task; it is not a controlled claim that a tool improved inference.
5. **Live paired pilot:** same graph, model (`gpt-6.2-sol`), medium effort, two lanes, two allowed calls, one call at a time within each arm, 2,048 output tokens/call, 90 seconds/call and 185 seconds/arm. The arms ran contemporaneously. Lane 1 received lane 0's card only in `exchange`. Scores below are for complete witnesses, not the model's own assertions.

| Session | Scores in dispatch order | Best | Seconds to first positive witness | Reported total tokens |
| --- | --- | ---: | ---: | ---: |
| `repair-independent` | 16, 16 | 16 | 13.73 | 2,727 |
| `repair-exchange` | 16, 15 | 16 | 17.70 | 4,860 |

One instance, one stochastic run per arm, matched **caps**, unequal realized tokens. In both arms the first call chose the literal sample query in the prompt. The second independent call repeated it exactly. The shared call kept ten blocks, released six and filled back to fifteen. No improvement in incumbent score. These numbers do not estimate a speedup. The reproduction in `lab/study.py` replays the mathematical operations, not nondeterministic model text or latency.

6. **Revision from the pilot:** remove the literal seeded proposal from the prompt. Supply a deterministic, different default salt per attempt, while allowing explicit replay. Retain archives across declining moves. Make exchange cadence configurable. Save prompt, reply and code digest on new attempts. Record available usage on incomplete output. The historical measurements above precede these changes; they are not measurements of the revised prompt.

## A useful result below the objective score

Each K4 consumes three edges at every one of its four vertices. For the initial graph the sum of the integer degree capacities `floor(d(v)/3)` is 78. Thus 19 blocks is a valid upper bound, not a known optimum. A solution with 19 blocks would use 76 vertex incidences, leaving only two unused capacity slots. This was the first shared note's observation.

The second note proposed a local obstruction. Here is the check, independent of the model's confidence. Fix a feasible partial packing P. Delete its used edges to obtain H. Discard vertices of H of degree below three when searching for new cliques. For any vertex v, every added K4 through v contributes a triangle on the remaining neighbors of v. Distinct such triangles have disjoint vertex sets: otherwise the two K4s would reuse the edge from v to their common neighbor. If t(v) is the maximum number of vertex-disjoint triangles there, at most t(v) new blocks can contain v. Summing and dividing by four gives

    final number of blocks <= |P| + floor(sum_v t(v) / 4).

This bound applies **only to extensions retaining all of P**. To compute t(v), branch on an available vertex: skip it or take a triangle containing it. For more than 14 vertices supported on local triangles, the implementation safely relaxes t(v) to `floor(supported_vertices/3)` instead of doing an expensive search. A relaxation can only weaken the upper bound. `delta/tests/test_bounds.py` also compares the bound with exhaustive small-graph packings.

On the original 16-block witness, take successive prefixes in construction order. At nine retained blocks the degree bound is still 19, but the triangle bound is 18. At eleven it is 17, and at fourteen it is 16. Thus searching for 19 while retaining those first nine blocks is futile: **some earlier choice must change**. This is substantially more actionable than three models agreeing that the partial packing looks promising. It does not rule out a size-19 packing of the original graph.

A fixed, no-model follow-up tried 128 seeded repairs, saving only improvements. The third repair found 17 blocks. The independently checked instance interval from this investigation is **17 to 19**. The model alone did not find the size-17 witness. Reproduce the witnesses, bounds, and improvement trace:

```sh
cd delta
python3 -B -m lab.study
```

The local triangle argument follows directly from edge-disjointness. We have **not** established that it is new in packing theory. It is new to this session relative to the degree-only checker, not a claim to research priority.

## General-problem control

A final single `gpt-6.2-sol` call at high effort used 1,070 total tokens on `examples/runs.txt`, outside the graph lab. It produced a generating function with a unique-decomposition argument. Let A=1/(1-x) mark optional end zeros, Z=x/(1-x) mark a positive internal gap, and R=x/(1-x³) mark an allowed run of ones. The zero-run words contribute A. Words with 2k runs of ones, k≥1, contribute A² R^(2k) Z^(2k-1). The sum is A + A²R²Z/(1-(RZ)²). This independently checks the model's displayed formula as a formal power series. `test_evidence.py` also enumerates all words through length 14 and checks the coefficient identity. The archive still labels the model's argument as a candidate. This is a functionality control, not a novel enumerative result or a comparison of collaboration modes.

## Next falsifiable experiment

Preselect disjoint graph seeds. Compare solo continuation, two independent lanes, and exchange with/without the residual-bound feedback. Include **the same repair heuristic without a model**. Fix the available local operations, call/output caps, effort, wall limit and provider concurrency before running; also report the actual tokens and rank evaluations. Pair by seed, randomize arm order, and report failures as well as incumbent scores. Primary outcome: time and tokens to the first replayable improvement over a fixed greedy start. Secondary: how often a transferred obstruction eliminates a dead end **before** expensive repair attempts. For unrestricted proof problems, have a blinded human or formal checker adjudicate claims and consult literature before claiming novelty. Do not scale concurrency until these controls show a benefit.

### Swarm handoff pilot

The three-call `swarm-followup-pilot` session used two lanes, concurrency one, GPT-6.2 Astra and medium effort. Its binary-string question explicitly encouraged posting and taking a recurrence check. Lane 0 proposed testing the sequence 1, 2, 3, 5, 8, 13. Lane 1 claimed that question and received the next call with lane 0's note. The exact checker fit coefficients (1, 1) on the first four supplied terms and predicted both reserved terms. The worker marked the outcome partial and claimed a second question concerning the initial term. Both the finite result and the outstanding work were recorded when the budget ended. This exercises agent-directed handoff. Relative discovery speed remains unmeasured.

### Handoff regression: carry the evidence, not only the conclusion

`tests/test_swarm_handoff.py` exercises a three-call path with scripted replies: one lane requests a check, interprets it, then offers a narrower question that another lane answers immediately. A Schubert variant queries the real archive by mathematical terms and checks the memory passed to the second lane, separately from that lane’s automatic lookup. The transferred note contains the withdrawn claim, its correction, both source fingerprints and the `reuse_only` policy. Run `DELTA_TEST_SCHUBERT=/path/to/schubert-calculus python3 -IB -m unittest discover -s delta/tests -p test_swarm_handoff.py` from the checkout root. This checks delivery and budget accounting, not whether a model makes the right inference. The equal-budget solo/independent/swarm comparison remains the next research test.
