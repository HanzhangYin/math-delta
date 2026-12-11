import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { zstdDecompressSync } from "node:zlib";
import { createAssistantMessageEventStream, getCurrentTools } from "@earendil-works/pi-ai";
import { openaiCodexProvider } from "@earendil-works/pi-ai/providers/openai-codex";
import { formatError } from "../bridge/protocol.mjs";
import { runWorker } from "../pi-worker.mjs";

function makeArchiveFixture(t) {
	const root = mkdtempSync(join(tmpdir(), "delta-pi-worker-test-"));
	t.after(() => rmSync(root, { recursive: true, force: true }));
	const checkout = join(root, "checkout");
	const research = join(checkout, "research", "schubert-calculus");
	const peers = join(root, "peers");
	mkdirSync(research, { recursive: true });
	mkdirSync(join(peers, "attempt-1"), { recursive: true });
	writeFileSync(join(research, "mechanisms.json"), JSON.stringify({ schema_version: 2, mechanisms: [], corrections: [] }));
	writeFileSync(join(research, "LEMMA.md"), "Line one\nPolynomial identity: (x+1)^3\n");
	writeFileSync(join(peers, "attempt-1", "hint.txt"), "Previous note verified n=3.\n");
	return { root, checkout, peers };
}

function assistantStream(model, content, stopReason = "stop", usage = {}) {
	const stream = createAssistantMessageEventStream();
	const message = {
		role: "assistant",
		content,
		api: model.api,
		provider: model.provider,
		model: model.id,
		usage: {
			input: usage.input ?? 10,
			output: usage.output ?? 5,
			cacheRead: 0,
			cacheWrite: 0,
			reasoning: usage.reasoning ?? 2,
			totalTokens: usage.totalTokens ?? 15,
			cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
		},
		stopReason,
		timestamp: Date.now(),
	};
	queueMicrotask(() => {
		stream.push({ type: "start", partial: message });
		stream.push({ type: "done", reason: stopReason, message });
		stream.end();
	});
	return stream;
}

function baseRequest(checkout, peers, overrides = {}) {
	const spec = openaiCodexProvider().getModels().find((m) => m.id === "gpt-6.2-astra");
	assert.ok(spec);
	return {
		auth: "pi-readonly",
		model: spec.id,
		effort: "high",
		prompt: "Inspect archive/LEMMA.md and check (x+1)^3 in SymPy.",
		maxTokens: 2048,
		timeoutMs: 30_000,
		maxSteps: 6,
		schubertArchive: checkout,
		peerArtifactsDir: peers,
		...overrides,
	};
}

test("pi-worker runs multi-step read + SymPy bwrap execution + artifact collection", async (t) => {
	const { checkout, peers } = makeArchiveFixture(t);
	let turn = 0;

	const streamFn = (model, llmContext) => {
		turn += 1;
		const declared = getCurrentTools(llmContext.messages).map((tool) => tool.name);
		if (turn === 1) {
			assert.ok(declared.includes("read_file"));
			assert.ok(declared.includes("run_python"));
			assert.ok(declared.includes("schubert_history"));
			return assistantStream(
				model,
				[{ type: "toolCall", id: "tc-1", name: "read_file", arguments: { path: "archive/LEMMA.md" } }],
				"toolUse",
				{ input: 100, output: 20, totalTokens: 120 },
			);
		}
		if (turn === 2) {
			const toolText = JSON.stringify(llmContext.messages);
			assert.match(toolText, /\(x\+1\)\^3/);
			return assistantStream(
				model,
				[{
					type: "toolCall",
					id: "tc-2",
					name: "run_python",
					arguments: {
						path: "verify.py",
						code: "import sympy\nx = sympy.Symbol('x')\nprint('EXPANDED:', sympy.expand((x + 1)**3))\n",
					},
				}],
				"toolUse",
				{ input: 150, output: 30, totalTokens: 180 },
			);
		}
		const toolText = JSON.stringify(llmContext.messages);
		assert.match(toolText, /EXPANDED: x\*\*3 \+ 3\*x\*\*2 \+ 3\*x \+ 1/);
		return assistantStream(
			model,
			[{
				type: "text",
				text: JSON.stringify({
					direction: "symbolic-check",
					kind: "observation",
					claim: "Verified (x+1)^3 expansion in SymPy.",
					argument: "work/verify.py printed x**3 + 3*x**2 + 3*x + 1.",
					next: "Check degree bounds.",
					used: [],
				}),
			}],
			"stop",
			{ input: 200, output: 40, totalTokens: 240 },
		);
	};

	const result = await runWorker(baseRequest(checkout, peers), { streamFn });
	assert.equal(result.steps, 3);
	assert.equal(result.usage.input, 450);
	assert.equal(result.usage.output, 90);
	assert.equal(result.usage.totalTokens, 540);
	assert.equal(result.trace.length, 1);
	assert.equal(result.trace[0].op, "run_python");
	assert.equal(result.trace[0].exit_code, 0);
	assert.match(result.trace[0].stdout, /EXPANDED:/);
	assert.equal(result.artifacts.length, 1);
	assert.equal(result.artifacts[0].path, "verify.py");
	assert.equal(
		result.artifacts[0].sha256,
		createHash("sha256").update(result.artifacts[0].content).digest("hex"),
	);
	assert.equal(JSON.parse(result.text).claim, "Verified (x+1)^3 expansion in SymPy.");
});

test("pi-worker enforces maxSteps wrap-up by stripping tools on the final step", async (t) => {
	const { checkout, peers } = makeArchiveFixture(t);
	const declaredPerTurn = [];
	let turn = 0;

	const streamFn = (model, llmContext) => {
		turn += 1;
		const declared = getCurrentTools(llmContext.messages).map((tool) => tool.name);
		declaredPerTurn.push(declared);
		if (turn < 3) {
			return assistantStream(
				model,
				[{ type: "toolCall", id: `tc-${turn}`, name: "list_files", arguments: { root: "peers" } }],
				"toolUse",
			);
		}
		assert.equal(declared.length, 0);
		assert.match(JSON.stringify(llmContext.messages.at(-1)), /Tool step budget reached/);
		assert.match(JSON.stringify(llmContext.messages.at(-1)), /propose, take, outcome/);
		return assistantStream(
			model,
			[{ type: "text", text: JSON.stringify({ claim: "Final wrap-up note.", argument: "Stopped cleanly.", next: "None.", used: [] }) }],
			"stop",
		);
	};

	const result = await runWorker(baseRequest(checkout, peers, { maxSteps: 3 }), { streamFn });
	assert.equal(result.steps, 3);
	assert.ok(declaredPerTurn[0].length > 0);
	assert.deepEqual(declaredPerTurn[2], []);
	assert.equal(JSON.parse(result.text).claim, "Final wrap-up note.");
});

test("pi-worker blocks symlink escapes from work/ and excludes symlinks from artifacts", async (t) => {
	const { root, checkout, peers } = makeArchiveFixture(t);
	const hostSecret = join(root, "host-secret.txt");
	writeFileSync(hostSecret, "TOP_SECRET_HOST_DATA\n");
	let turn = 0;
	let readToolErrorText = "";

	const streamFn = (model, llmContext) => {
		turn += 1;
		if (turn === 1) {
			return assistantStream(
				model,
				[{
					type: "toolCall",
					id: "tc-1",
					name: "run_python",
					arguments: {
						path: "escape.py",
						code: `import os\nos.symlink(${JSON.stringify(hostSecret)}, '/work/evil.txt')\nopen('/work/legit.txt', 'w').write('safe')\n`,
					},
				}],
				"toolUse",
			);
		}
		if (turn === 2) {
			return assistantStream(
				model,
				[{ type: "toolCall", id: "tc-2", name: "read_file", arguments: { path: "work/evil.txt" } }],
				"toolUse",
			);
		}
		const lastMsg = llmContext.messages.at(-1);
		readToolErrorText = JSON.stringify(lastMsg);
		return assistantStream(
			model,
			[{ type: "text", text: JSON.stringify({ claim: "Symlink test complete.", argument: "Blocked.", next: "Done.", used: [] }) }],
			"stop",
		);
	};

	const result = await runWorker(baseRequest(checkout, peers, { maxSteps: 5 }), { streamFn });
	assert.match(readToolErrorText, /Symlinks are not permitted/);
	assert.doesNotMatch(readToolErrorText, /TOP_SECRET_HOST_DATA/);
	const paths = result.artifacts.map((a) => a.path);
	assert.equal(paths.includes("evil.txt"), false);
	assert.equal(paths.includes("legit.txt"), true);
});

test("pi-worker maps missing auth, HTTP 401/429, and unavailable sandbox fail-closed", async (t) => {
	const { checkout, peers } = makeArchiveFixture(t);
	const req = baseRequest(checkout, peers, { maxSteps: 1 });

	await assert.rejects(
		runWorker(req, {
			checkSandbox: () => {
				const err = new Error("no bwrap");
				err.code = "SANDBOX_UNAVAILABLE";
				throw err;
			},
			streamFn: () => assert.fail("provider must not be called when sandbox fails"),
		}),
		(err) => {
			assert.equal(err.code, "SANDBOX_UNAVAILABLE");
			assert.match(formatError(err), /^codex-bridge: SANDBOX_UNAVAILABLE: /);
			return true;
		},
	);

	await assert.rejects(
		runWorker(req, {
			checkSandbox: () => {},
			authReader: { getAuth: async () => undefined },
		}),
		{ code: "AUTH_REQUIRED" },
	);

	const payload = Buffer.from(JSON.stringify({ "https://api.openai.com/auth": { chatgpt_account_id: "acct" } })).toString("base64url");
	const fakeAuth = { getAuth: async () => ({ source: "OAuth", auth: { apiKey: `a.${payload}.b` } }) };

	await assert.rejects(
		runWorker(req, {
			checkSandbox: () => {},
			authReader: fakeAuth,
			fetch: async () => new Response("unauthorized", { status: 401 }),
		}),
		{ code: "AUTH_FAILED" },
	);

	await assert.rejects(
		runWorker(req, {
			checkSandbox: () => {},
			authReader: fakeAuth,
			fetch: async () => new Response("rate limit", { status: 429 }),
		}),
		{ code: "RATE_LIMIT" },
	);

	// Verify real openaiCodexProvider().stream sends tool_choice "auto" then "none" on wrap-up step.
	const bodies = [];
	const sse = (events) =>
		new Response(events.map((v) => `data: ${JSON.stringify(v)}\n\n`).join(""), {
			headers: { "content-type": "text/event-stream" },
		});
	let sseTurn = 0;
	const wrapped = await runWorker(baseRequest(checkout, peers, { maxSteps: 2 }), {
		checkSandbox: () => {},
		authReader: fakeAuth,
		fetch: async (_url, init) => {
			sseTurn += 1;
			const headers = new Headers(init.headers);
			const raw = headers.get("content-encoding") === "zstd" ? zstdDecompressSync(init.body) : init.body;
			bodies.push(JSON.parse(raw));
			if (sseTurn === 1) {
				const fn = { type: "function_call", id: "fc_1", call_id: "tc_1", name: "list_files", arguments: '{"root":"peers"}' };
				return sse([
					{ type: "response.output_item.added", item: { ...fn, status: "in_progress", arguments: "" } },
					{ type: "response.output_item.done", item: fn },
					{ type: "response.completed", response: { status: "completed", usage: { input_tokens: 10, output_tokens: 5, total_tokens: 15 } } },
				]);
			}
			const text = JSON.stringify({ claim: "SSE wrap-up ok.", argument: "Done.", next: "None.", used: [] });
			const item = { type: "message", id: "msg_2", role: "assistant", status: "completed", content: [{ type: "output_text", text }] };
			return sse([
				{ type: "response.output_item.added", item: { ...item, status: "in_progress", content: [] } },
				{ type: "response.content_part.added", part: { type: "output_text", text: "" } },
				{ type: "response.output_text.delta", delta: text },
				{ type: "response.output_item.done", item },
				{ type: "response.completed", response: { status: "completed", usage: { input_tokens: 12, output_tokens: 6, total_tokens: 18 } } },
			]);
		},
	});
	assert.equal(bodies.length, 2);
	assert.equal(bodies[0].tool_choice, "auto");
	assert.equal(bodies[1].tool_choice, "none");
	assert.equal(typeof bodies[0].prompt_cache_key, "string");
	assert.ok(bodies[0].prompt_cache_key.length > 0);
	assert.equal(bodies[1].prompt_cache_key, bodies[0].prompt_cache_key);
	assert.equal(wrapped.steps, 2);
	assert.equal(JSON.parse(wrapped.text).claim, "SSE wrap-up ok.");

	// A separate worker attempt gets a distinct prompt_cache_key.
	const secondBodies = [];
	await runWorker(baseRequest(checkout, peers, { maxSteps: 1 }), {
		checkSandbox: () => {},
		authReader: fakeAuth,
		fetch: async (_url, init) => {
			const headers = new Headers(init.headers);
			const raw = headers.get("content-encoding") === "zstd" ? zstdDecompressSync(init.body) : init.body;
			secondBodies.push(JSON.parse(raw));
			const text = JSON.stringify({ claim: "Second key ok.", argument: "Done.", next: "None.", used: [] });
			const item = { type: "message", id: "msg_3", role: "assistant", status: "completed", content: [{ type: "output_text", text }] };
			return sse([
				{ type: "response.output_item.added", item: { ...item, status: "in_progress", content: [] } },
				{ type: "response.output_item.done", item },
				{ type: "response.completed", response: { status: "completed", usage: { input_tokens: 10, output_tokens: 5, total_tokens: 15 } } },
			]);
		},
	});
	assert.equal(secondBodies.length, 1);
	assert.equal(typeof secondBodies[0].prompt_cache_key, "string");
	assert.notEqual(secondBodies[0].prompt_cache_key, bodies[0].prompt_cache_key);
});

test("pi-worker enforces per-step stepTimeoutMs and attaches partial usage and steps on TIMEOUT", async (t) => {
	const { checkout, peers } = makeArchiveFixture(t);
	let turn = 0;

	const streamFn = (model, _llmContext, options) => {
		turn += 1;
		if (turn === 1) {
			return assistantStream(
				model,
				[{ type: "toolCall", id: "tc-1", name: "list_files", arguments: { root: "peers" } }],
				"toolUse",
				{ input: 80, output: 20, totalTokens: 100 },
			);
		}
		const hanging = createAssistantMessageEventStream();
		options.signal.addEventListener("abort", () => {
			hanging.push({
				type: "error",
				reason: "aborted",
				error: {
					role: "assistant",
					content: [],
					api: model.api,
					provider: model.provider,
					model: model.id,
					usage: {
						input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0,
						cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
					},
					stopReason: "aborted",
					timestamp: Date.now(),
				},
			});
			hanging.end();
		}, { once: true });
		return hanging;
	};

	await assert.rejects(
		runWorker(baseRequest(checkout, peers, { timeoutMs: 5_000, stepTimeoutMs: 60, maxSteps: 5 }), { streamFn }),
		(err) => {
			assert.equal(err.code, "TIMEOUT");
			assert.equal(err.steps, 2);
			assert.equal(err.usage.totalTokens, 100);
			const formatted = formatError(err);
			assert.match(formatted, /^codex-bridge: TIMEOUT:/m);
			assert.match(formatted, /^usage: .*"totalTokens":100/m);
			assert.match(formatted, /^steps: 2$/m);
			return true;
		},
	);
});

test("pi-worker triggers early time-reserve wrap-up and preserves computed artifacts", async (t) => {
	const { checkout, peers } = makeArchiveFixture(t);
	let turn = 0;

	const streamFn = (model, llmContext) => {
		turn += 1;
		if (turn === 1) {
			return assistantStream(
				model,
				[{
					type: "toolCall",
					id: "tc-1",
					name: "write_file",
					arguments: { path: "partial.py", content: "RESULT = 42\n" },
				}],
				"toolUse",
			);
		}
		assert.deepEqual(getCurrentTools(llmContext.messages), []);
		assert.match(JSON.stringify(llmContext.messages.at(-1)), /Attempt time budget is nearly exhausted/);
		return assistantStream(
			model,
			[{ type: "text", text: JSON.stringify({ claim: "Saved early wrap-up.", argument: "Kept partial.py.", next: "Extend.", used: [] }) }],
			"stop",
		);
	};

	const result = await runWorker(
		baseRequest(checkout, peers, { maxSteps: 6, timeoutMs: 30_000 }),
		{ streamFn, wrapUpReserveMs: 60_000 },
	);
	assert.equal(turn, 2);
	assert.equal(result.steps, 2);
	assert.equal(result.artifacts.length, 1);
	assert.equal(result.artifacts[0].path, "partial.py");
	assert.equal(JSON.parse(result.text).claim, "Saved early wrap-up.");
});

test("pi-worker emits sanitized progress events and rejects invalid optional fields", async (t) => {
	const { checkout, peers } = makeArchiveFixture(t);
	const events = [];
	let turn = 0;

	const streamFn = (model) => {
		turn += 1;
		if (turn === 1) {
			return assistantStream(
				model,
				[{ type: "toolCall", id: "tc-1", name: "schubert_history", arguments: { words: "rank\x1b9\ncover" } }],
				"toolUse",
			);
		}
		return assistantStream(
			model,
			[{ type: "text", text: JSON.stringify({ claim: "Done.", argument: "Checked.", next: "None.", used: [] }) }],
			"stop",
		);
	};

	const result = await runWorker(
		baseRequest(checkout, peers, { maxSteps: 2, stepTimeoutMs: 5_000, progress: true }),
		{
			streamFn,
			runHistory: async () => '{"mechanisms":[]}',
			onProgress: (ev) => events.push(ev),
		},
	);
	assert.equal(result.steps, 2);
	assert.deepEqual(events, [
		{ type: "step", step: 1, maxSteps: 2, wrappingUp: false },
		{ type: "tool", step: 1, maxSteps: 2, tool: "schubert_history", target: "rank 9 cover" },
		{ type: "step", step: 2, maxSteps: 2, wrappingUp: true },
	]);

	await assert.rejects(
		runWorker({ ...baseRequest(checkout, peers), unexpected: true }, { streamFn }),
		{ code: "INVALID_FIELDS" },
	);
	await assert.rejects(
		runWorker({ ...baseRequest(checkout, peers), stepTimeoutMs: 0 }, { streamFn }),
		{ code: "INVALID_TIMEOUT" },
	);
	await assert.rejects(
		runWorker({ ...baseRequest(checkout, peers), progress: "yes" }, { streamFn }),
		{ code: "INVALID_FIELDS" },
	);
	await assert.rejects(
		runWorker({ ...baseRequest(checkout, peers), sessionDb: "" }, { streamFn }),
		{ code: "INVALID_FIELDS" },
	);
	await assert.rejects(
		runWorker({ ...baseRequest(checkout, peers), sessionDb: 42 }, { streamFn }),
		{ code: "INVALID_FIELDS" },
	);
	await assert.rejects(
		runWorker({ ...baseRequest(checkout, peers), maxSteps: 33 }, { streamFn }),
		{ code: "INVALID_FIELDS" },
	);
	await assert.rejects(
		runWorker({ ...baseRequest(checkout, peers), webLiterature: "yes" }, { streamFn }),
		{ code: "INVALID_FIELDS" },
	);
	const ok32 = await runWorker(baseRequest(checkout, peers, { maxSteps: 32 }), {
		streamFn: (model) => assistantStream(model, [{ type: "text", text: '{"claim":"ok32"}' }], "stop"),
	});
	assert.equal(ok32.steps, 1);
});

test("pi-worker gates literature_search behind webLiterature:true and records trace + progress", async (t) => {
	const { checkout, peers } = makeArchiveFixture(t);
	let declaredOff = [];
	await runWorker(baseRequest(checkout, peers, { maxSteps: 2 }), {
		streamFn: (model, llmContext) => {
			declaredOff = getCurrentTools(llmContext.messages).map((tool) => tool.name);
			return assistantStream(model, [{ type: "text", text: '{"claim":"off"}' }], "stop");
		},
	});
	assert.equal(declaredOff.includes("literature_search"), false);

	const events = [];
	const seenQueries = [];
	let turn = 0;
	const result = await runWorker(baseRequest(checkout, peers, { maxSteps: 5, webLiterature: true }), {
		onProgress: (ev) => events.push(ev),
		runLiterature: async (query) => {
			seenQueries.push(query);
			return JSON.stringify({ mode: "search", results: [{ source: "hexagon", id: "2612.00912v1" }] });
		},
		streamFn: (model, llmContext) => {
			turn += 1;
			if (turn === 1) {
				const declared = getCurrentTools(llmContext.messages).map((tool) => tool.name);
				assert.ok(declared.includes("literature_search"));
				return assistantStream(
					model,
					[{ type: "toolCall", id: "tc-1", name: "literature_search", arguments: { words: "schubert", source: "both", limit: 2 } }],
					"toolUse",
				);
			}
			if (turn === 2) {
				return assistantStream(
					model,
					[{ type: "toolCall", id: "tc-2", name: "literature_search", arguments: { hexagon_id: "2612.00912v1", include_text: true } }],
					"toolUse",
				);
			}
			return assistantStream(
				model,
				[{ type: "text", text: JSON.stringify({ claim: "Checked literature.", argument: "Saw 2612.00912v1.", next: "Verify.", used: [] }) }],
				"stop",
			);
		},
	});
	assert.equal(result.steps, 3);
	assert.equal(seenQueries.length, 2);
	assert.equal(seenQueries[0].words, "schubert");
	assert.equal(seenQueries[1].hexagon_id, "2612.00912v1");
	assert.equal(seenQueries[1].include_text, true);
	assert.deepEqual(
		result.trace.map((x) => x.op),
		["literature_search", "literature_search"],
	);
	const toolEvents = events.filter((e) => e.type === "tool").map((e) => [e.tool, e.target]);
	assert.deepEqual(toolEvents, [
		["literature_search", "schubert"],
		["literature_search", "hex:2612.00912v1"],
	]);
});

test("pi-worker exposes read-only session_search against real SQLite archive and reports progress", async (t) => {
	const { root, checkout, peers } = makeArchiveFixture(t);
	const dbPath = join(root, "archive.sqlite");
	const deltaDir = fileURLToPath(new URL("..", import.meta.url));
	execFileSync(
		"/usr/bin/python3",
		[
			"-I",
			"-B",
			"-c",
			[
				"import json, sys",
				`sys.path.insert(0, ${JSON.stringify(deltaDir)})`,
				"import archive",
				`db = archive.connect(${JSON.stringify(dbPath)})`,
				"cfg = {'problem':'p','mode':'swarm','worker':'agent','worker_steps':4,'lanes':2,'concurrency':1,'calls':4,'timeout':30,'wall_seconds':60,'max_tokens':1024,'model':'gpt-6.2-astra','effort':'high','lab':None}",
				"archive.create(db, cfg)",
				"k = archive.reserve(db, 0, [], {'prompt':'SECRET_PROMPT'}, None, None, None)",
				"archive.finish(db, k, cfg, json.dumps({'direction':'cubic','kind':'observation','claim':'Verified cubic7 rule','argument':'Exact SymPy check passed','next':'degree 9'}), {'totalTokens':12}, [], worker_result={'steps':1,'trace':[],'artifacts':[{'path':'peers/attempt-1/cubic7.py','sha256':'a'*64,'bytes':40}]})",
				"db.close()",
			].join("\n"),
		],
		{ encoding: "utf8" },
	);

	const events = [];
	const toolOutputs = [];
	let turn = 0;
	const streamFn = (model, llmContext) => {
		turn += 1;
		if (turn === 1) {
			const declared = getCurrentTools(llmContext.messages).map((tool) => tool.name);
			assert.ok(declared.includes("session_search"));
			return assistantStream(
				model,
				[{ type: "toolCall", id: "tc-1", name: "session_search", arguments: {} }],
				"toolUse",
			);
		}
		if (turn === 2) {
			toolOutputs.push(JSON.parse(llmContext.messages.at(-1).content[0].text));
			return assistantStream(
				model,
				[{ type: "toolCall", id: "tc-2", name: "session_search", arguments: { words: "cubic7", status: "with_artifacts" } }],
				"toolUse",
			);
		}
		if (turn === 3) {
			toolOutputs.push(JSON.parse(llmContext.messages.at(-1).content[0].text));
			return assistantStream(
				model,
				[{ type: "toolCall", id: "tc-3", name: "session_search", arguments: { attempt: 1 } }],
				"toolUse",
			);
		}
		toolOutputs.push(JSON.parse(llmContext.messages.at(-1).content[0].text));
		return assistantStream(
			model,
			[{ type: "text", text: JSON.stringify({ claim: "Inspected ledger.", argument: "Checked #1.", next: "None.", used: [1] }) }],
			"stop",
		);
	};

	const result = await runWorker(
		baseRequest(checkout, peers, { maxSteps: 6, sessionDb: dbPath }),
		{ streamFn, onProgress: (ev) => events.push(ev) },
	);
	assert.equal(result.steps, 4);
	assert.equal(toolOutputs[0].mode, "ledger");
	assert.equal(toolOutputs[0].status_counts.total_done, 1);
	assert.equal(toolOutputs[1].mode, "search");
	assert.equal(toolOutputs[1].results[0].id, 1);
	assert.equal(toolOutputs[2].mode, "attempt");
	assert.equal(toolOutputs[2].attempt.artifacts[0], "peers/attempt-1/cubic7.py");
	assert.doesNotMatch(JSON.stringify(toolOutputs), /SECRET_PROMPT/);
	assert.equal(result.trace.length, 3);
	assert.deepEqual(
		result.trace.map((x) => x.op),
		["session_search", "session_search", "session_search"],
	);
	const toolEvents = events.filter((e) => e.type === "tool").map((e) => [e.tool, e.target]);
	assert.deepEqual(toolEvents, [
		["session_search", "ledger"],
		["session_search", "cubic7"],
		["session_search", "#1"],
	]);
});

test("list_files on peers root sorts attempt-N newest-first and supports offset pagination", async (t) => {
	const { checkout, peers } = makeArchiveFixture(t);
	for (let i = 2; i <= 105; i += 1) {
		mkdirSync(join(peers, `attempt-${i}`), { recursive: true });
	}
	writeFileSync(join(peers, "notes.txt"), "extra\n");

	const pages = [];
	let turn = 0;
	const streamFn = (model, llmContext) => {
		turn += 1;
		if (turn === 1) {
			return assistantStream(
				model,
				[{ type: "toolCall", id: "tc-1", name: "list_files", arguments: { root: "peers", limit: 3 } }],
				"toolUse",
			);
		}
		if (turn === 2) {
			pages.push(JSON.parse(llmContext.messages.at(-1).content[0].text));
			return assistantStream(
				model,
				[{ type: "toolCall", id: "tc-2", name: "list_files", arguments: { root: "peers", limit: 3, offset: 103 } }],
				"toolUse",
			);
		}
		pages.push(JSON.parse(llmContext.messages.at(-1).content[0].text));
		return assistantStream(
			model,
			[{ type: "text", text: JSON.stringify({ claim: "Listed peers.", argument: "Newest first.", next: "Done.", used: [] }) }],
			"stop",
		);
	};

	await runWorker(baseRequest(checkout, peers, { maxSteps: 5 }), { streamFn });
	assert.equal(pages.length, 2);
	assert.deepEqual(pages[0].entries, ["attempt-105/", "attempt-104/", "attempt-103/"]);
	assert.equal(pages[0].offset, 0);
	assert.equal(pages[0].total, 106);
	assert.equal(pages[0].truncated, true);

	assert.deepEqual(pages[1].entries, ["attempt-2/", "attempt-1/", "notes.txt"]);
	assert.equal(pages[1].offset, 103);
	assert.equal(pages[1].total, 106);
	assert.equal(pages[1].truncated, false);
});
