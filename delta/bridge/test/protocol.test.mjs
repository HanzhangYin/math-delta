import assert from "node:assert/strict";
import { Readable } from "node:stream";
import { test } from "node:test";
import { BridgeError, formatError, runBridge } from "../protocol.mjs";

const catalog = [{ id: "fixture-model", name: "Fixture", efforts: ["low", "high"], maxTokens: 4096, contextWindow: 16384 }];
const valid = { model: "fixture-model", effort: "high", prompt: "A theorem.\n", maxTokens: 32, timeoutMs: 50 };

async function run(args, input, methods = {}) {
	let stdout = "";
	let stderr = "";
	const status = await runBridge(args, {
		stdin: Readable.from([input]),
		stdout: { write: (text) => { stdout += text; } },
		stderr: { write: (text) => { stderr += text; } },
	}, { models: catalog, ...methods });
	return { status, stdout, stderr };
}

test("models lists the catalog without touching auth or model completion", async () => {
	const result = await run(["models"], "");
	assert.equal(result.status, 0);
	assert.equal(result.stderr, "");
	assert.deepEqual(JSON.parse(result.stdout), { provider: "openai-codex", models: catalog });
});

test("ask preserves the prompt and writes one JSON object", async () => {
	const response = { text: "A proof.\nSecond line.", usage: { input: 12, output: 18 } };
	const result = await run(["ask"], JSON.stringify(valid), { ask: (request) => {
		assert.deepEqual(request, valid);
		return response;
	} });
	assert.equal(result.status, 0);
	assert.equal(result.stderr, "");
	assert.equal(result.stdout.split("\n").length, 2);
	assert.deepEqual(JSON.parse(result.stdout), response);
});

test("invalid requests do not reach the adapter", async () => {
	const cases = [
		["{} {}", "INVALID_JSON"],
		[Buffer.from([0xff]), "INVALID_JSON"],
		[Buffer.alloc(8 * 1024 * 1024 + 1), "INVALID_JSON"],
		["null", "INVALID_FIELDS"],
		[JSON.stringify({ ...valid, apiKey: "must-not-echo" }), "INVALID_FIELDS"],
		[JSON.stringify({ ...valid, model: "openai/fixture-model" }), "INVALID_MODEL"],
		[JSON.stringify({ ...valid, effort: "medium" }), "INVALID_EFFORT"],
		[JSON.stringify({ ...valid, prompt: "\n" }), "INVALID_PROMPT"],
		[JSON.stringify({ ...valid, maxTokens: 15 }), "INVALID_MAX_TOKENS"],
		[JSON.stringify({ ...valid, maxTokens: 4097 }), "INVALID_MAX_TOKENS"],
		[JSON.stringify({ ...valid, timeoutMs: 0 }), "INVALID_TIMEOUT"],
	];
	for (const [input, code] of cases) {
		const result = await run(["ask"], input);
		assert.equal(result.status, 1);
		assert.equal(result.stdout, "");
		assert.ok(result.stderr.startsWith(`codex-bridge: ${code}: `), result.stderr);
		assert.doesNotMatch(result.stderr, /must-not-echo/);
	}
});

test("unknown errors and command arguments are never printed", async () => {
	const failure = await run(["ask"], JSON.stringify(valid), { ask: () => { throw new Error("must-not-echo"); } });
	assert.deepEqual(failure, { status: 1, stdout: "", stderr: "codex-bridge: INTERNAL: The bridge could not complete the operation.\n" });
	const command = await run(["login", "must-not-echo"], "");
	assert.match(command.stderr, /^codex-bridge: USAGE:/);
	assert.doesNotMatch(command.stderr, /must-not-echo/);
});

test("formatError emits sanitized usage and steps for TIMEOUT and INCOMPLETE only", () => {
	const timeoutErr = new BridgeError("TIMEOUT");
	timeoutErr.usage = { input: 10, output: -1, totalTokens: 15, extra: 99 };
	timeoutErr.steps = 2;
	assert.equal(
		formatError(timeoutErr),
		'codex-bridge: TIMEOUT: The Codex request timed out.\nusage: {"input":10,"totalTokens":15}\nsteps: 2\n',
	);

	const incompleteErr = new BridgeError("INCOMPLETE");
	incompleteErr.usage = { input: 5, output: 3 };
	incompleteErr.steps = -1;
	assert.equal(
		formatError(incompleteErr),
		'codex-bridge: INCOMPLETE: Codex did not return a complete text answer.\nusage: {"input":5,"output":3}\n',
	);

	const rateErr = new BridgeError("RATE_LIMIT");
	rateErr.usage = { input: 5 };
	rateErr.steps = 2;
	assert.equal(
		formatError(rateErr),
		"codex-bridge: RATE_LIMIT: Codex rejected the request because of a rate or usage limit.\n",
	);
});
