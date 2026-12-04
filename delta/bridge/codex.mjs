// Calls only Pi's built-in ChatGPT OAuth provider. No coding agent, tools, or model overrides.

import { createModels, getSupportedThinkingLevels, normalizeContext } from "@earendil-works/pi-ai";
import { openaiCodexProvider } from "@earendil-works/pi-ai/providers/openai-codex";
import { raceWithAbortSignal } from "@earendil-works/pi-ai/utils/abort";
import { CodexCredentialStore } from "./credential-store.mjs";
import { signIn } from "./login.mjs";
import { BridgeError } from "./protocol.mjs";

const PROVIDER = "openai-codex";
const ENDPOINT = "https://chatgpt.com/backend-api/codex/responses";

export function createCodexClient(directory, readOnlyAuth) {
	const credentials = new CodexCredentialStore(directory);
	const models = createModels({
		credentials,
		authContext: { env: async () => undefined, fileExists: async () => false },
	});
	const provider = openaiCodexProvider();
	if (provider.id !== PROVIDER || !provider.auth.oauth?.isSubscription || provider.auth.apiKey) {
		throw new BridgeError("INTERNAL");
	}
	models.setProvider(provider);

	const allowed = new Map(provider.getModels()
		.filter((model) => model.provider === PROVIDER && model.api === "openai-codex-responses" &&
			model.baseUrl === "https://chatgpt.com/backend-api" && model.compat?.supportsMaxOutputTokens !== false)
		.map((model) => [model.id, model]));
	if (allowed.size === 0) throw new BridgeError("INTERNAL");

	return {
		models: Array.from(allowed.values(), (model) => ({
			id: model.id,
			name: model.name,
			efforts: getSupportedThinkingLevels(model),
			maxTokens: model.maxTokens,
			contextWindow: model.contextWindow,
		})),
		login: (input, output) => signIn(models, PROVIDER, input, output),
		ask: (request) => ask(provider, readOnlyAuth ?? models, allowed.get(request.model), request),
	};
}

async function ask(provider, models, model, { effort, prompt, maxTokens, timeoutMs }) {
	const controller = new AbortController();
	const { signal } = controller;
	const timeout = setTimeout(() => controller.abort(new BridgeError("TIMEOUT")), timeoutMs);
	try {
		let auth;
		try {
			auth = await models.getAuth(PROVIDER, { signal });
		} catch (error) {
			if (signal.aborted) throw signal.reason;
			throw new BridgeError(error.code === "oauth" ? "AUTH_FAILED" : "STORE");
		}
		if (!auth) throw new BridgeError("AUTH_REQUIRED");
		if (auth.source !== "OAuth" || !auth.auth.apiKey) throw new BridgeError("AUTH_FAILED");
		signal.throwIfAborted();

		let status;
		const transcript = normalizeContext({ messages: [{ role: "user", content: prompt, timestamp: Date.now() }] });
		const result = await raceWithAbortSignal(provider.stream(model, transcript, {
			apiKey: auth.auth.apiKey, // This is Pi's field for the OAuth bearer token.
			signal,
			maxTokens,
			reasoningEffort: effort === "off" ? "none" : effort,
			transport: "sse",
			toolChoice: "none",
			cacheRetention: "none",
			maxRetries: 0,
			fetch: (url, init) => {
				if (url !== ENDPOINT) throw new BridgeError("PROVIDER_FAILED");
				return globalThis.fetch(url, { ...init, signal, redirect: "error" });
			},
			onResponse: (response) => { status = response.status; },
		}).result(), signal);

		if (status === 401) throw new BridgeError("AUTH_FAILED");
		if (status === 403 || status === 404) throw new BridgeError("ACCESS_DENIED");
		if (status === 429) throw new BridgeError("RATE_LIMIT");
		if (result.stopReason === "error" || result.stopReason === "aborted") throw new BridgeError("PROVIDER_FAILED");
		const text = result.content.filter((part) => part.type === "text").map((part) => part.text).join("");
		const { input, output, cacheRead, cacheWrite, reasoning, totalTokens } = result.usage;
		const usage = { input, output, cacheRead, cacheWrite, reasoning, totalTokens };
		if (result.stopReason !== "stop" || !text.trim()) {
			const error = new BridgeError("INCOMPLETE");
			error.usage = usage;
			throw error;
		}
		return { text, usage };
	} finally {
		clearTimeout(timeout);
	}
}
