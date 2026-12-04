import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtemp, rm } from "node:fs/promises";
import { join } from "node:path";
import { test } from "node:test";
import { zstdDecompressSync } from "node:zlib";
import { createCodexClient } from "../codex.mjs";
import { CodexCredentialStore } from "../credential-store.mjs";

const provider = "openai-codex";
const payload = Buffer.from(JSON.stringify({ "https://api.openai.com/auth": { chatgpt_account_id: "test-account" } })).toString("base64url");
const token = `test.${payload}.signature`;
const credential = (expires) => ({ type: "oauth", access: token, refresh: "test-refresh", accountId: "test-account", expires });

async function scratch(t, expires) {
	const root = await mkdtemp(join(import.meta.dirname, "../.test-scratch-"));
	t.after(() => rm(root, { recursive: true, force: true }));
	const directory = join(root, ".oauth");
	const store = new CodexCredentialStore(directory);
	if (expires !== undefined) await store.modify(provider, async () => credential(expires));
	const client = createCodexClient(directory);
	const spec = client.models.find((entry) => entry.efforts.includes("high"));
	assert.ok(spec);
	return { client, store, request: { model: spec.id, effort: "high", prompt: "Show a proof.", maxTokens: 64, timeoutMs: 1000 } };
}

function response(status = "completed") {
	const text = "A complete proof.";
	const item = { type: "message", id: "msg_test", role: "assistant", status: "completed", content: [{ type: "output_text", text }] };
	const events = [
		{ type: "response.output_item.added", item: { ...item, status: "in_progress", content: [] } },
		{ type: "response.content_part.added", part: { type: "output_text", text: "" } },
		{ type: "response.output_text.delta", delta: text },
		{ type: "response.output_item.done", item },
		{
			type: status === "incomplete" ? "response.incomplete" : "response.completed",
			response: {
				status,
				incomplete_details: status === "incomplete" ? { reason: "max_output_tokens" } : null,
				usage: { input_tokens: 5, output_tokens: 3, total_tokens: 8, input_tokens_details: { cached_tokens: 1 }, output_tokens_details: { reasoning_tokens: 2 } },
			},
		},
	];
	return new Response(events.map((value) => `data: ${JSON.stringify(value)}\n\n`).join(""), { headers: { "content-type": "text/event-stream" } });
}

test("the CLI lists the Codex catalog and rejects non-terminal login", () => {
	const entry = join(import.meta.dirname, "../main.mjs");
	const env = { PATH: process.env.PATH, OPENAI_API_KEY: "ignored-key" };
	const models = spawnSync(process.execPath, [entry, "models"], { encoding: "utf8", env });
	assert.equal(models.status, 0, models.stderr);
	assert.equal(models.stderr, "");
	const parsed = JSON.parse(models.stdout);
	assert.equal(parsed.provider, provider);
	assert.ok(parsed.models.length > 0);
	assert.ok(parsed.models.every(({ id, efforts }) => !id.includes("/") && efforts.length > 0));
	const login = spawnSync(process.execPath, [entry, "login"], { encoding: "utf8", env });
	assert.equal(login.status, 1);
	assert.equal(login.stdout, "");
	assert.match(login.stderr, /^codex-bridge: LOGIN_TTY:/);
});

test("ask cannot fall back to environment credentials", async (t) => {
	const { client, request } = await scratch(t);
	const key = process.env.OPENAI_API_KEY;
	process.env.OPENAI_API_KEY = "ignored-key";
	t.after(() => { if (key === undefined) delete process.env.OPENAI_API_KEY; else process.env.OPENAI_API_KEY = key; });
	const fetch = t.mock.method(globalThis, "fetch", async () => assert.fail("unexpected network request"));
	await assert.rejects(client.ask(request), { code: "AUTH_REQUIRED" });
	assert.equal(fetch.mock.callCount(), 0);
});

test("ask sends one OAuth-only text request with the exact effort and output limit", async (t) => {
	const { client, request } = await scratch(t, Date.now() + 3600_000);
	const fetch = t.mock.method(globalThis, "fetch", async (url, init) => {
		assert.equal(url, "https://chatgpt.com/backend-api/codex/responses");
		assert.equal(init.method, "POST");
		assert.equal(init.redirect, "error");
		const headers = new Headers(init.headers);
		assert.equal(headers.get("authorization"), `Bearer ${token}`);
		assert.equal(headers.get("chatgpt-account-id"), "test-account");
		const data = headers.get("content-encoding") === "zstd" ? zstdDecompressSync(init.body) : init.body;
		const body = JSON.parse(data);
		assert.equal(body.model, request.model);
		assert.equal(body.max_output_tokens, 64);
		assert.equal(body.reasoning.effort, "high");
		assert.equal(body.store, false);
		assert.equal(body.tools, undefined);
		assert.equal(body.tool_choice, "none");
		assert.match(JSON.stringify(body.input), /Show a proof\./);
		return response();
	});
	assert.deepEqual(await client.ask(request), { text: "A complete proof.", usage: { input: 4, output: 3, cacheRead: 1, cacheWrite: 0, reasoning: 2, totalTokens: 8 } });
	assert.equal(fetch.mock.callCount(), 1);
});

test("ask refreshes only the isolated OAuth credential", async (t) => {
	const { client, store, request } = await scratch(t, 1);
	const fetch = t.mock.method(globalThis, "fetch", async (url, init) => {
		if (url === "https://auth.openai.com/oauth/token") {
			assert.equal(init.body.get("grant_type"), "refresh_token");
			assert.equal(init.body.get("refresh_token"), "test-refresh");
			return Response.json({ access_token: token, refresh_token: "test-rotated", expires_in: 3600 });
		}
		assert.equal(url, "https://chatgpt.com/backend-api/codex/responses");
		return response();
	});
	await client.ask(request);
	await client.ask(request);
	assert.equal((await store.read(provider)).refresh, "test-rotated");
	assert.equal(fetch.mock.callCount(), 3);
});

test("ask aborts a hung response and never returns an incomplete answer", async (t) => {
	const { client, request } = await scratch(t, Date.now() + 3600_000);
	const fetch = t.mock.method(globalThis, "fetch", async (_url, { signal }) => {
		signal.throwIfAborted();
		return new Promise((_resolve, reject) => signal.addEventListener("abort", () => reject(signal.reason), { once: true }));
	});
	await assert.rejects(client.ask({ ...request, timeoutMs: 20 }), { code: "TIMEOUT" });
	fetch.mock.mockImplementation(async () => response("incomplete"));
	await assert.rejects(client.ask(request), { code: "INCOMPLETE" });
	fetch.mock.mockImplementation(async () => new Response("test error with private fields", { status: 429 }));
	await assert.rejects(client.ask(request), { code: "RATE_LIMIT" });
});
