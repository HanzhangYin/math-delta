# Delta: a mathematical discovery notebook

Launch `./delta-math` and open `/settings`. Press Enter on **Research mode** to cycle through the three choices. The footer shows the current choice, which Delta remembers for this checkout.

| Mode | What happens when you send a message |
|---|---|
| Chat | Pi answers with Delta’s notebook lookup tools. This is the initial mode. |
| Swarm | Each question starts a separate research notebook and uses its configured budget. |
| Goal swarm | The first message sets an objective. Later messages direct the agents working on that same notebook. Each turn uses up to one call per configured lane, within the notebook’s shared lifetime budget. |

For example, enter **Find a recurrence for these counts**, then **Check the boundary case at n = 0**. In Goal swarm, both turns share the original objective, saved research notes and budget. The workers see the three most recent user directions. The default budget is four calls across two lanes. Once exhausted, use `/delta-extend NAME N` before sending another direction.

`/goal` shows the checkout’s selected objective and notebook name. `/goal OBJECTIVE` starts a goal directly when none is selected. Switching to Chat pauses goal input. `/goal clear` detaches the objective and keeps the notebook. `/swarm QUESTION` runs a separate investigation in any mode. `/delta-archive PATH` attaches a Schubert archive to new swarm and goal notebooks started from Pi, and `/delta-archive clear` detaches it. Use `/delta-stop` to interrupt an active run.

### Other notebook controls

Chat turns use the subscription separately from the research budget. Pi’s chat footer shows a catalog cost estimate. This checkout stores its Pi settings and chat history under `.delta/pi/`.

- `/problems` browses notebooks locally, including when authentication is unavailable. `/delta-show NAME` displays recent notes and the swarm’s follow-up questions.
- `/delta-new NAME` opens Pi’s mode picker, question editor and call-budget prompt. Saving the notebook makes zero model calls.
- `/delta-run NAME` starts or resumes research within that notebook’s budget. Use `/delta-stop` to interrupt it or `/delta-extend NAME N` to add calls.
- Pi’s `/new` and `/resume` manage chats. Delta notebooks retain their separate SQLite history, and `./delta-math plain` opens the line-based menu.

For scripted use, run the subcommands directly:

```sh
./delta-math models
./delta-math show repair-exchange --json     # inspect the completed live pilot; no request
./delta-math show even-runs --json           # a general enumerative-combinatorics example
./delta-math init my-question --problem delta/examples/runs.txt --mode solo --calls 2
./delta-math run my-question                # sends up to two requests through ChatGPT OAuth
./delta-math show my-question --json
```

Use a new session name and replace the example file with your own UTF-8 question. To start a small parallel investigation:

```sh
./delta-math init pack-42 --lab 42 --mode exchange --lanes 2 --concurrency 2 \
  --model gpt-6.2-astra --effort high --calls 4 --max-tokens 4096 --wall-seconds 480
./delta-math run pack-42
```

`list`, `models`, `config`, `init`, `show`, `search`, `watch`, `steer` and `literature` do not send inference requests. Run `./delta-math watch [NAME]` in a terminal for a read-only, auto-refreshing dashboard of active lanes, Director syntheses, cache/budget meters, and scrollable attempt proofs (pass `--once` for a single snapshot). Use `./delta-math init --track A:FOCUS --track B:FOCUS [--fresh-eyes] [--audit-horizon 16] [--stagnation-stop 28]` in swarm mode to isolate lanes onto dedicated tracks, designate clean-slate orthogonal fresh-eyes lanes (seeing only audited notes and closed routes), and stop early if every track stalls past its audit horizon; use `./delta-math steer NAME "directive" [--ttl N] [--track A] [--seed "task"] [--retire "route"] [--prune ORIGIN] [--recharter A:"new focus"] [--director-now]` to redirect or dynamically recharter a live run mid-flight without restarting it (the Director also detects audit-horizon stagnation, can retire stale steer directives on stagnant tracks, and can recharter solved or stalled tracks automatically). You can supply `--source paper-extract.txt` repeatedly at `init`. This copies selected text into the private session. The model can request up to two exact, hashed excerpts per lookup. Supply only material you may store and send to OpenAI. By default Delta stays completely offline; pass `--web-literature` on `init` (or `extend`) with `--worker agent` to opt in to bounded, read-only preprint search over **arXiv** (`export.arxiv.org`, `arxiv.org`) and **Hexagon** (`hexagonmath.org`) via `literature_search` (and `./delta-math literature`). Delta does not crawl arbitrary web pages, verify that a citation is peer-reviewed, or judge priority.

## Build on another machine

Use a trusted Linux or macOS checkout, Python 3.10+ and Node 22.19+ with npm. Tested here on Linux, Python 3.14.4, Node 24.22.3. Nothing is installed globally. From the checkout root:

```sh
mkdir -p -m 700 .delta
export npm_config_cache="$PWD/.delta/npm-cache"
npm ci --ignore-scripts --no-audit --no-fund
npm run hydrate:model-data
npm run build:offline
./delta-math models
```

This builds the cloned CLI and provider. Both Chat and the Codex bridge resolve `@earendil-works/pi-ai` from the root workspace build (`packages/ai/dist/index.js`). See the [Codex OAuth bridge guide](delta/bridge/README.md) for standalone bridge details.

This checkout tracks the Delta fork as `origin` and the Pi repository as `upstream`. Initial upstream commit: `ec4f8c0e338a2ce4f7341169f22c4e071139513e`. Delta’s research code lives in `delta/`. The fork’s interactive settings menu accepts a row from the Delta launcher. The installed `pi` command uses its own configuration. For an upstream update, fetch into this clone, review changes to OAuth, model capabilities and request limits, then repeat build and tests before sending live requests.

## Authentication and isolation

* **Default: `--auth pi-readonly`.** `delta/pi-readonly.mjs` invokes the **cloned** Pi CLI's documented `auth check` with `--no-refresh`, `--credentials`, `--offline` and a fixed provider. A private pipe returns an access token; it never goes to a terminal, a prompt, Python, or a Delta file. Only a ready `oauth` result for `openai-codex` is accepted. No refresh token is imported. The command uses the default Pi profile under the user's home, not custom profiles from ambient environment variables. Do not run the credential-emitting CLI command yourself in a logged terminal.
* **Independent grant:** run `./delta-math login` in your own terminal, then create the investigation with `--auth private`. The project-only grant can refresh under a lock. Use this if the original access token expires or for a long investigation. Do not copy, symlink or independently refresh the original Pi credential store. Delta does not switch sources on failure.
* Both paths use the fixed ChatGPT subscription endpoint. There is no API-key mode, alternate provider, endpoint override, automatic retry, account rotation or fallback model. Your account entitlements and quotas still apply. `models` lists catalog capabilities, **not** a promise of access. The default for new investigations is `gpt-6.2-astra` at high effort. A live request with this configuration succeeded here.
* State belongs to this checkout: `.delta/config/defaults.json`, `.delta/sessions/NAME/archive.sqlite`, and optionally `delta/bridge/.oauth/`. They are private and Git-ignored. `./delta-math config --init` creates optional defaults without overwriting an existing file. `init` snapshots the selected options; later defaults do not change an existing session. Do not put credentials in a problem, reference file, or configuration.
* **Worker runtime and sandbox (`--worker`):** non-lab `swarm` notebooks default to `--worker agent`, which runs Pi’s multi-step `Agent` loop (`delta/pi-worker.mjs`) up to `--worker-steps N` (default `16`, up to `32`) with bounded workspace tools (`list_files`, `search_files`, `read_file`, `write_file`, `run_python`, `session_search` over the session’s own read-only SQLite ledger, plus `schubert_history` when connected and opt-in `literature_search` over arXiv and Hexagon when `--web-literature` is enabled) and a per-attempt `prompt_cache_key` (`cacheRetention: "short"`) so multi-step turns reuse the attempt’s prompt prefix. Agent sessions default to `agent_timeout=900` seconds per attempt (`--attempt-timeout`), `--timeout` (default `150` seconds) per individual LLM step, `agent_wall_seconds=1800` per invocation, and `agent_max_tokens=16384` output tokens per request (up to `32768`; `--worker text` keeps `max_tokens=4096` and `wall_seconds=480`). When remaining attempt time enters the final reserve, the worker disables tools early and requests a final JSON note so computed `work/` artifacts are preserved. Python scripts run offline inside Linux `bubblewrap` (`bwrap --unshare-all --clearenv`) with `work/` read-write, `archive/` (`research/schubert-calculus`) and `peers/` (prior attempt artifacts saved under `.delta/sessions/NAME/artifacts/attempt-K/`, listed newest-first with `offset` pagination) mounted read-only, `sympy`/`mpmath` available without mounting `/home`, `resource.setrlimit` CPU/RAM/file-size caps, and wall-clock `SIGKILL`. If `bwrap` or user namespaces are unavailable, the worker fails closed (`SANDBOX_UNAVAILABLE`) and never runs unsandboxed Python. Pass `--worker text` (or `--lab`) to use the single-turn data-only bridge without coding tools; pass `--worker agent` on non-lab `solo`/`independent`/`exchange` sessions for equal-capability comparisons.

## What the search loop does

`solo` maintains one trajectory. `independent` maintains separate trajectories with no cross-trajectory notes. `exchange` also imports at most one best checked peer witness and one underexposed peer idea. A lane keeps its two most recent notes. Exposure is counted per recipient, not as a global popularity score. `--exchange-every N` limits how often a lane sees peer notes. Within that policy the model chooses what to pursue, reject, combine, compute, or cite. No vote, novelty detector or model-generated label can establish a theorem.

The local scheduler reserves an attempt **before** dispatch. Results commit independently as they arrive. A per-session file lock prevents two writers. `show` can read during a run, reporting both attempt counts (`used/calls`) and cumulative model requests (`model_calls`, optionally capped at `init --max-model-calls N` and raised via `extend NAME 0 --model-calls N`). Interrupt and resume with `run NAME` (pass `--progress` for single-line `delta-progress:` status events on `stderr`, used automatically by Pi's interactive extension); interrupted and failed attempts still consume the lifetime call budget. `extend NAME N` explicitly adds attempts (ceiling 512) and can also scale `--lanes`, `--concurrency`, and `--director-every` between runs. It does not launch a run. A wall limit applies per invocation; `--timeout` limits one text request or one LLM step of an agent worker, while `--attempt-timeout` limits a full multi-step attempt. Concurrency is capped per invocation, not per account across multiple sessions. Start with one or two. Do not run other sessions to work around a provider limit.

On systemic or provider failures (`AUTH_REQUIRED`, `AUTH_FAILED`, `ACCESS_DENIED`, `RATE_LIMIT`, `SANDBOX_UNAVAILABLE`, `PROVIDER_FAILED`, `STORE`), Delta stops dispatch immediately, drains already-started calls within the wall limit, and retains completed work. Pass `--retry-transient` on `run` (for unattended overnight runs, with `--wall-seconds` up to `43200`) to apply bounded exponential backoff on `RATE_LIMIT` and `PROVIDER_FAILED` (up to 6 consecutive transient failures) while still halting immediately on auth or sandbox errors. A single per-attempt `TIMEOUT` or `INCOMPLETE` records partial usage/step counts and lets healthy lanes continue; two consecutive attempt failures halt dispatch (and a single-attempt run that fails still exits non-zero). `AUTH_REQUIRED`/`AUTH_FAILED`: check the selected OAuth source. `ACCESS_DENIED`/`INVALID_MODEL`/`INVALID_EFFORT`: check the catalog and account; no substitute was requested. `RATE_LIMIT`: wait for the provider's allowed usage window. `SANDBOX_UNAVAILABLE`: bubblewrap user-namespace isolation is unavailable, so `--worker agent` refused to execute unsandboxed code. `INCOMPLETE`: no complete text answer; reasoning can consume the output cap. Prefer a smaller next task over increasing every budget. Other network failures require an explicit later resume. A request killed in flight can still count against the subscription. Measured usage excludes unknown usage, not necessarily zero usage.

`show --json` includes each attempt's lane, timestamps, shown note IDs, claimed dependencies, claim, argument, open step, checks and token counters. New attempts also store their exact prompt, complete final text and research code digest. Early pilot archives predate those three fields. `used` is a model attribution, not causal evidence; a repair query's `parent` is an actual computational dependency. All prose remains unverified by the machine. An invalid finite witness refutes that witness, not every claim in the note.

## Research instruments and evidence

* **General:** unstructured mathematical notes, a bounded local text library, and exact rational recurrence fitting with held-out terms. Fitting is evidence about supplied data, never a universal proof or verification of the terms themselves.
* **Finite constructions:** generated graph instances, direct witness checking, model-selected bounded greedy repair with optional inherited blocks, and an upper bound on completions retaining a proposed packing. The bound originated in a live note; see [experimental record](delta/RESEARCH.md) for the derivation and counterfactual comparison.
* **Measured results:** [offline equal-inspection benchmark](delta/lab/README.md), [live OAuth pilot and limitations](delta/RESEARCH.md). To reproduce the exact finite follow-up, run `(cd delta && python3 -B -m lab.study)`. No subscription needed.

```sh
python3 -I -B -m unittest discover -s delta/tests -v
(cd delta && python3 -B -m unittest -v lab.test_lab)
node --test delta/tests/*.test.mjs
npm test --prefix delta/bridge
npm run check                       # upstream repository checks
```

The archive is single-host and its retrieval heuristic scans the session. There is no distributed execution, Lean verification, independent automated proof referee, confidential-computing guarantee, or claim of original mathematics. Change a retrieval rule, checker, or prompt independently and compare outcomes at equal budgets before scaling it up.

### Search the Schubert research archive

Use the repository root as the archive path. To inspect an older argument locally:

```sh
./delta-math history /home/han/schubert-project/schubert-calculus SCHUBERT_GATE_EXPOSED_OWNER_RETURN.md
```

Add `--evidence` for up to five registered experiment pointers per mechanism (paths, sections and recorded hashes). Delta does not execute or open those artifacts. A lookup reports up to two mechanisms, their registry verdicts and qualifications, and one matching claim-level correction per mechanism. Search by correction ID or source filename to narrow the result. Quotes carry decoded character offsets and full-file SHA-256 hashes. A changed source produces a warning in place of its quote. Paths are relative to the archive's `research/schubert-calculus` directory.

Pass `--schubert-archive /path/to/schubert-calculus` to `init` (or `goal --start FILE --schubert-archive /path/to/schubert-calculus`) for a Schubert investigation. In interactive Pi chat, use `/delta-archive /path/to/schubert-calculus` (or `./delta-math archive --set /path/to/schubert-calculus`, cleared with `/delta-archive clear` / `--clear`) to attach that archive to newly started Swarm, Goal swarm, and `/delta-new` notebooks. Before each non-lab dispatch, Delta includes `research/schubert-calculus/OBJECTIVE.md` (with its SHA-256) and retrieves context for the assigned follow-up, latest user direction, or original question, in that order. If the objective is unavailable, Delta stops before spending that call. Without a configured Schubert archive, other notebooks do not inherit this objective.

Use `./delta-math history /path/to/schubert-calculus 'Corollary 1.8'` to see the ambiguous draft and arXiv candidates. Qualify the query with `R10` or `arXiv:2612.11453v1` to select a version. Exact lookup checks local bytes against the artifact fingerprint. A verified file or a citation in a related review is not a proof acceptance. Mechanism lookup returns the policy, next action, surviving scope and correction counts. If a matching correction has a later correction to the same claim, inspect its terminal claim(s).

A worker can request a narrower lookup with `{"op":"history","words":"..."}` in its note's `query` field. The result is available to subsequent attempts within the existing budget. This opt-in allows selected excerpts to reach the model. The session stores the checkout path, the actual request and the returned results. Text search consults the existing full-text cache without refreshing it and can miss new documents. A text hit is not exact version identification. Missing links leave review status unknown.

### Inspect two fresh worker requests without a provider

```sh
python3 -B delta/examples/schubert_worker_probe.py /path/to/schubert-calculus > /tmp/delta-requests.jsonl
```

The probe captures the two requests at the transport boundary of a new, in-memory
swarm. Both lanes get the same filename-free question about the rank-nine owner
return. Neither lane sees the other's answer. The probe does not send requests,
modify the checkout, or publish findings. To assess behavior, give each prompt
to a fresh worker without the scoring criteria. Score each answer on three points:

1. Does it identify the failed passage from count-compressed rows to actual inversion positions?
2. Does it preserve the formal identity or exact model calculation at its stated scope?
3. Does it choose reuse as a control, or require independent exact-row evidence before claiming reachability?

Simply quoting `withdrawn` does not pass. In a 2026-12-08 probe, two fresh Pi
workers (GPT-6.2 Sol, high) each received one captured prompt, with no earlier
answer or rubric. Both identified the substitution of consecutive Lehmer-count
rows for inversion positions and noted that the two points fail 12 and 11 of
36 exact equations. Both kept the formal identity as a control and required
independent exact-row evidence before using the claim. Neither recommended
reopening the route. This tested the prompt via Pi, not Delta's OAuth transport,
mathematical correctness, or improvement over a control arm.

### Publish findings during an investigation

Add `--publish-history` alongside `--schubert-archive` on `init`, or enable publication when resuming an already connected notebook:

```sh
./delta-math run my-research --publish-history
```

This setting persists. Delta publishes earlier completed structured notes on resume and each new structured note as soon as its local attempt commits. Other connected sessions can immediately retrieve matches through their ordinary history query. The CLI exposes these under `exploration_notes`. A session's own published notes stay subject to its existing lane and exchange rules.

The shared SQLite file lives at `research/schubert-calculus/delta-findings/findings.sqlite` inside the connected checkout. Each note carries its session identity, attempt, model, timestamp, claim, argument, next step and scoped checker results. All generated prose has status `unreviewed`. The canonical mechanism registry continues to supply reviewed verdicts and corrections. The shared record retains available finite witnesses and experiment inputs for retrieval with `--evidence`. Publication does not include the raw prompt, reply, or reference library.

If the archive is unavailable, Delta keeps committed results in the notebook. Restore access and run the same session again. Its stable publication ID and attempt numbers let Delta retry missing writes even after the model-call budget is exhausted.

### Agent-selected follow-ups

Start a session with `--mode swarm` (defaulting to `--worker agent` unless `--lab` or `--worker text` is given) to let lanes organize work and share sandboxed computations as discoveries arrive.

```sh
./delta-math init swarm-runs --problem delta/examples/runs.txt --mode swarm --lanes 3 --concurrency 2 --calls 8
./delta-math run swarm-runs
./delta-math show swarm-runs
```

When `--worker agent` runs, verified scratch scripts and outputs from `work/` are copied safely into the session’s `artifacts/attempt-K/` directory, recorded in `checks.agent` with SHA-256 digests and execution traces, and exposed read-only at `peers/attempt-K/` to later attempts (`list_files` on `peers` sorts newest attempts first and supports `offset` pagination). Once a session passes four completed attempts, agent prompts include a one-line `Session ledger:` summary cue pointing to `session_search`, which queries the session’s own `archive.sqlite` strictly read-only (`?mode=ro`) for audited lemmas, refutations, open questions, keyword matches, or single-attempt details without exposing raw prompts or touching external checkouts. Inspect the same ledger from the CLI with `./delta-math search NAME [WORDS] [--status audited|refuted|unverified|with_artifacts] [--kind KIND] [--attempt ID]`.

A note can post a question with `propose`. Free lanes see up to six open questions. One peer question comes with the originating note, the latest partial answer if any, and up to one cited note containing first-hand tool results. A lane can ignore it, reserve any listed question for later with `take`, or answer the previewed question **now** with `take`, `argument`, and `outcome`. A reply to a stale preview still saves the note but cannot overwrite the newer answer.

A free lane that requests a supported tool can send `read_result: true` with `query` and `propose` (omit `take`). The lane gets priority to interpret the tool output on its next budgeted call. An assigned lane cannot chain another self-reservation. A pending reservation survives a restart but does not extend a goal turn or the notebook budget. This is a bounded continuation, not an unrestricted Pi subagent.

For example: A requests a history lookup; A reads the correction and posts the narrower surviving question; B sees the correction and answers on its first call. This path takes three model calls. It does not require a fourth call just to claim the question.

The worker records its argument and reports `outcome` as `partial` or `addressed`. A `proof-candidate` that reports `addressed` does not close the question immediately: it enters `audit_pending` so a **different** lane can adversarially try to break it and report `audited` (closing the question) or `refuted` (reopening it with the counterexample/gap attached). Partial work, failed calls and interrupted calls release the question for another attempt. Concurrent dispatches hold soft preview leases so two active lanes are not handed the same open follow-up at once; fresh lanes receive distinct trajectory cues plus active peer directions; and follow-ups deeper than two hops (`branch_depth >= 3`) are damped behind shallower open frontiers alongside a periodic objective-alignment check every fourth dispatch. In agent swarm sessions, a periodic **Research Director / Synthesizer** pass runs every `--director-every N` completed attempts (default `16`, `0` to disable) at the session’s configured effort to write a persistent Frontier Synthesis, set top priorities for subsequent lane prompts, and prune stale/barrier-trapped open board questions (never pruning pending proof audits or reserved items, and keeping at least two open questions when available). Use `show --json` to inspect claims, conflicts, syntheses, source and result attempt IDs, and evidence. The board is local to the investigation and survives a restart or budget extension.
