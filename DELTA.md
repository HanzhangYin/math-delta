# Delta: a mathematical discovery notebook

Launch `./delta-math` and open `/settings`. Press Enter on **Research mode** to cycle through the three choices. The footer shows the current choice, which Delta remembers for this checkout.

| Mode | What happens when you send a message |
|---|---|
| Chat | Pi answers with Delta’s notebook lookup tools. This is the initial mode. |
| Swarm | Each question starts a separate research notebook and uses its configured budget. |
| Goal swarm | The first message sets an objective. Later messages direct the agents working on that same notebook. Each turn uses up to one call per configured lane, within the notebook’s shared lifetime budget. |

For example, enter **Find a recurrence for these counts**, then **Check the boundary case at n = 0**. In Goal swarm, both turns share the original objective, saved research notes and budget. The workers see the three most recent user directions. The default budget is four calls across two lanes. Once exhausted, use `/delta-extend NAME N` before sending another direction.

`/goal` shows the checkout’s selected objective and notebook name. `/goal OBJECTIVE` starts a goal directly when none is selected. Switching to Chat pauses goal input. `/goal clear` detaches the objective and keeps the notebook. `/swarm QUESTION` runs a separate investigation in any mode. Use `/delta-stop` to interrupt an active run.

### Other notebook controls

Chat turns use the subscription separately from the research budget. Pi’s chat footer shows a catalog cost estimate. This checkout stores its Pi settings and chat history under `.delta/pi/`.

- `/problems` browses notebooks locally, including when authentication is unavailable. `/delta-show NAME` displays recent notes and the swarm’s follow-up questions.
- `/delta-new NAME` opens Pi’s mode picker, question editor and call-budget prompt. Saving the notebook makes zero model calls.
- `/delta-run NAME` starts or resumes research within that notebook’s budget. Use `/delta-stop` to interrupt it or `/delta-extend NAME N` to add calls.
- Pi’s `/new` and `/resume` manage chats. Delta notebooks retain their separate SQLite history. `./delta-math notebook` opens the earlier notebook-only editor and `./delta-math plain` opens the line-based menu.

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

`list`, `models`, `config`, `init` and `show` do not send inference requests. You can supply `--source paper-extract.txt` repeatedly at `init`. This copies selected text into the private session. The model can request up to two exact, hashed excerpts per lookup. Supply only material you may store and send to OpenAI. Delta does not crawl the web, verify that a citation exists, or judge priority.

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

This builds the cloned CLI and provider. If a local `delta/bridge/node_modules/` exists, Node uses its lockfile-pinned Pi AI package instead of the built workspace provider. Both used version 1.7.0 here. The [private-login-only bridge](delta/bridge/README.md) also works without a full workspace build. That shortcut does **not** build the cloned CLI needed for `pi-readonly`.

The branch is `delta/main`, with the official `badlogic/pi-mono` URL retained as `upstream`. Initial upstream commit: `ec4f8c0e338a2ce4f7341169f22c4e071139513e`. Delta’s research code lives in `delta/`. The fork’s interactive settings menu accepts a row from the Delta launcher. The installed `pi` command uses its own configuration. For an upstream update, fetch into this clone, review changes to OAuth, model capabilities and request limits, then repeat build and tests before sending live requests.

## Authentication and isolation

* **Default: `--auth pi-readonly`.** `delta/pi-readonly.mjs` invokes the **cloned** Pi CLI's documented `auth check` with `--no-refresh`, `--credentials`, `--offline` and a fixed provider. A private pipe returns an access token; it never goes to a terminal, a prompt, Python, or a Delta file. Only a ready `oauth` result for `openai-codex` is accepted. No refresh token is imported. The command uses the default Pi profile under the user's home, not custom profiles from ambient environment variables. Do not run the credential-emitting CLI command yourself in a logged terminal.
* **Independent grant:** run `./delta-math login` in your own terminal, then create the investigation with `--auth private`. The project-only grant can refresh under a lock. Use this if the original access token expires or for a long investigation. Do not copy, symlink or independently refresh the original Pi credential store. Delta does not switch sources on failure.
* Both paths use the fixed ChatGPT subscription endpoint. There is no API-key mode, alternate provider, endpoint override, automatic retry, account rotation or fallback model. Your account entitlements and quotas still apply. `models` lists catalog capabilities, **not** a promise of access. The default for new investigations is `gpt-6.2-astra` at high effort. A live request with this configuration succeeded here.
* State belongs to this checkout: `.delta/config/defaults.json`, `.delta/sessions/NAME/archive.sqlite`, and optionally `delta/bridge/.oauth/`. They are private and Git-ignored. `./delta-math config --init` creates optional defaults without overwriting an existing file. `init` snapshots the selected options; later defaults do not change an existing session. Do not put credentials in a problem, reference file, or configuration.
* Research workers have no model-callable shell, filesystem, plugin, arbitrary Python, or network tool. Trusted host code executes only bounded, data-only operations. This is **not** a sandbox for running untrusted code; do not add an `exec` tool in its place. Development used Pi subagents; running Delta does not install a subagent extension or spawn coding agents.

## What the search loop does

`solo` maintains one trajectory. `independent` maintains separate trajectories with no cross-trajectory notes. `exchange` also imports at most one best checked peer witness and one underexposed peer idea. A lane keeps its two most recent notes. Exposure is counted per recipient, not as a global popularity score. `--exchange-every N` limits how often a lane sees peer notes. Within that policy the model chooses what to pursue, reject, combine, compute, or cite. No vote, novelty detector or model-generated label can establish a theorem.

The local scheduler reserves an attempt **before** dispatch. Results commit independently as they arrive. A per-session file lock prevents two writers. `show` can read during a run. Interrupt and resume with `run NAME`; interrupted and failed attempts still consume the lifetime call budget. `extend NAME N` explicitly adds attempts (ceiling 512). It does not launch a run. A wall limit applies per invocation; `--timeout` limits one request. Concurrency is capped per invocation, not per account across multiple sessions. Start with one or two. Do not run other sessions to work around a provider limit.

On a provider failure Delta stops dispatch, drains already-started calls within the wall limit and retains completed work. `AUTH_REQUIRED`/`AUTH_FAILED`: check the selected OAuth source. `ACCESS_DENIED`/`INVALID_MODEL`/`INVALID_EFFORT`: check the catalog and account; no substitute was requested. `RATE_LIMIT`: wait for the provider's allowed usage window. `INCOMPLETE`: no complete text answer; reasoning can consume the output cap. Prefer a smaller next task over increasing every budget. Other network failures require an explicit later resume. A request killed in flight can still count against the subscription. Measured usage excludes unknown usage, not necessarily zero usage.

`show --json` includes each attempt's lane, timestamps, shown note IDs, claimed dependencies, claim, argument, open step, checks and token counters. New attempts also store their exact prompt, complete final text and research code digest. Early pilot archives predate those three fields. `used` is a model attribution, not causal evidence; a repair query's `parent` is an actual computational dependency. All prose remains unverified by the machine. An invalid finite witness refutes that witness, not every claim in the note.

## Research instruments and evidence

* **General:** unstructured mathematical notes, a bounded local text library, and exact rational recurrence fitting with held-out terms. Fitting is evidence about supplied data, never a universal proof or verification of the terms themselves.
* **Finite constructions:** generated graph instances, direct witness checking, model-selected bounded greedy repair with optional inherited blocks, and an upper bound on completions retaining a proposed packing. The bound originated in a live note; see [experimental record](delta/RESEARCH.md) for the derivation and counterfactual comparison.
* **Measured results:** [offline equal-inspection benchmark](delta/lab/README.md), [live OAuth pilot and limitations](delta/RESEARCH.md). To reproduce the exact finite follow-up, run `(cd delta && python3 -B -m lab.study)`. No subscription needed.

```sh
python3 -I -B -m unittest discover -s delta/tests -v
(cd delta && python3 -B -m unittest -v lab.test_lab)
node --test delta/tests/auth.test.mjs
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

Pass `--schubert-archive /home/han/schubert-project/schubert-calculus` to `init` to enable the same lookup during research. A model requests it with `{"op":"history","words":"..."}` in its note's `query` field. The result is recorded locally and available to subsequent attempts within the existing budget. This opt-in allows selected excerpts to reach the model. The session stores the checkout path and returned results. Each query reads the current registry and consults the existing full-text cache without refreshing it. The cache can miss new documents. Broad queries return candidates, and missing links leave review status unknown.

### Publish findings during an investigation

Add `--publish-history` alongside `--schubert-archive` on `init`, or enable publication when resuming an already connected notebook:

```sh
./delta-math run my-research --publish-history
```

This setting persists. Delta publishes earlier completed structured notes on resume and each new structured note as soon as its local attempt commits. Other connected sessions can immediately retrieve matches through their ordinary history query. The CLI exposes these under `exploration_notes`. A session's own published notes stay subject to its existing lane and exchange rules.

The shared SQLite file lives at `research/schubert-calculus/delta-findings/findings.sqlite` inside the connected checkout. Each note carries its session identity, attempt, model, timestamp, claim, argument, next step and scoped checker results. All generated prose has status `unreviewed`. The canonical mechanism registry continues to supply reviewed verdicts and corrections. The shared record retains available finite witnesses and experiment inputs for retrieval with `--evidence`. Publication does not include the raw prompt, reply, or reference library.

If the archive is unavailable, Delta keeps committed results in the notebook. Restore access and run the same session again. Its stable publication ID and attempt numbers let Delta retry missing writes even after the model-call budget is exhausted.

### Agent-selected follow-ups

Start a session with `--mode swarm` to let lanes organize work on discoveries as they arrive.

```sh
./delta-math init swarm-runs --problem delta/examples/runs.txt --mode swarm --lanes 3 --concurrency 2 --calls 8
./delta-math run swarm-runs
./delta-math show swarm-runs
```

Each structured note can post one concrete question with `propose`. Other lanes see a bounded list of questions alongside their own research context. A lane can volunteer by returning `take` with a displayed question ID, or continue its independent work. Delta accepts the first available claim when it commits the note. The winning lane gets priority for its next call, with the originating note, its checks and the latest partial result. Posting, choosing and reporting all use ordinary research calls within the session budget.

The worker records its argument and reports `outcome` as `partial` or `addressed`. Partial work, failed calls and interrupted calls release the question for another attempt. An addressed question records the agent's judgment, with any checker output attached to the result note. Use `show --json` to inspect claims, conflicts, source and result attempt IDs, and evidence. The board is local to the investigation and survives a restart or budget extension.
