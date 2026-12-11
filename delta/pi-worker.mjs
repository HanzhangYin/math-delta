// Sandboxed multi-step Pi Agent worker for Delta mathematical research notebooks.

import { Agent } from "@earendil-works/pi-agent-core";
import { createModels, getSupportedThinkingLevels } from "@earendil-works/pi-ai";
import { openaiCodexProvider } from "@earendil-works/pi-ai/providers/openai-codex";
import { randomUUID } from "node:crypto";
import { chmodSync, existsSync, lstatSync, mkdirSync, mkdtempSync, realpathSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { isAbsolute, join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import { CodexCredentialStore } from "./bridge/credential-store.mjs";
import { BridgeError, formatError } from "./bridge/protocol.mjs";
import { piReader } from "./pi-readonly.mjs";
import { checkSandbox, runPythonInSandbox } from "./sandbox.mjs";
import { collectArtifacts, createWorkerTools } from "./worker-tools.mjs";

const PROVIDER = "openai-codex";
const ENDPOINT = "https://chatgpt.com/backend-api/codex/responses";
const PRIVATE_OAUTH_DIR = fileURLToPath(new URL("./bridge/.oauth", import.meta.url));
const MAX_STDIN_BYTES = 8 * 1024 * 1024;
const REQUIRED_FIELDS = [
	"auth",
	"model",
	"effort",
	"prompt",
	"maxTokens",
	"timeoutMs",
	"maxSteps",
	"schubertArchive",
	"peerArtifactsDir",
];
const OPTIONAL_FIELDS = new Set(["stepTimeoutMs", "progress", "sessionDb", "webLiterature"]);

function sanitizeText(value, maxLen) {
	if (typeof value !== "string") return "";
	return value.replace(/[\x00-\x1f\x7f-\x9f]/g, " ").trim().slice(0, maxLen);
}

function toolTarget(toolName, args) {
	switch (toolName) {
		case "run_python":
		case "read_file":
		case "write_file":
			return sanitizeText(args?.path, 80);
		case "list_files": {
			const root = typeof args?.root === "string" ? args.root : "";
			const sub = typeof args?.path === "string" ? args.path.trim() : "";
			return sanitizeText(root ? (sub ? `${root}/${sub}` : root) : "", 80);
		}
		case "search_files":
			return sanitizeText(args?.root, 40);
		case "schubert_history":
			return sanitizeText(args?.words, 40);
		case "session_search": {
			if (Number.isSafeInteger(args?.attempt)) return `#${args.attempt}`;
			const label =
				(typeof args?.words === "string" && args.words.trim()) ||
				(typeof args?.status === "string" && args.status) ||
				"ledger";
			return sanitizeText(label, 40);
		}
		case "literature_search": {
			if (typeof args?.hexagon_id === "string" && args.hexagon_id.trim()) return sanitizeText(`hex:${args.hexagon_id}`, 40);
			if (typeof args?.arxiv_id === "string" && args.arxiv_id.trim()) return sanitizeText(`arxiv:${args.arxiv_id}`, 40);
			return sanitizeText(args?.words || args?.source || "preprints", 40);
		}
		default:
			return "";
	}
}

const SYSTEM_PROMPT = [
	"You are a mathematical research worker inside an isolated workspace.",
	"Available roots: work/ (read-write scratch directory), archive/ (read-only connected Schubert archive, when attached), and peers/ (read-only artifacts from earlier attempts, when present).",
	"Use list_files, search_files, read_file, write_file, run_python (plus session_search for earlier session findings/refutations, schubert_history, and literature_search for arXiv/Hexagon preprints when enabled) to inspect material and run exact computations with Python, SymPy, and mpmath.",
	"Only Python via run_python is directly runnable; do not probe for C/C++ compilers or write .c/.cpp files (only .py, .txt, .md, .json, .csv files in work/ are saved to peers/).",
	"Do not re-read archive/ files whose exact definitions and hashes are already captured in displayed notes or peers/ scripts; inspect peers/ artifacts and run focused Python checks early.",
	"Verify claims numerically/symbolically before asserting them, and distinguish computed outputs from conjectures.",
	"When finished (or immediately when told the step budget is reached), reply with ONLY one valid JSON object matching the schema requested in the prompt (direction, kind, claim, argument, next, used, and any swarm fields: propose, take, outcome).",
].join("\n");

function validateRequest(request, allowedModels, hasCustomModel) {
	if (
		request === null ||
		typeof request !== "object" ||
		Array.isArray(request) ||
		!REQUIRED_FIELDS.every((field) => Object.hasOwn(request, field)) ||
		!Object.keys(request).every((field) => REQUIRED_FIELDS.includes(field) || OPTIONAL_FIELDS.has(field))
	) {
		throw new BridgeError("INVALID_FIELDS");
	}
	const { auth, model, effort, prompt, maxTokens, timeoutMs, maxSteps, schubertArchive, peerArtifactsDir } = request;
	if (auth !== "pi-readonly" && auth !== "private") {
		throw new BridgeError("AUTH_REQUIRED");
	}
	if (!hasCustomModel) {
		const spec = allowedModels.get(model);
		if (!spec) throw new BridgeError("INVALID_MODEL");
		if (!getSupportedThinkingLevels(spec).includes(effort)) throw new BridgeError("INVALID_EFFORT");
		if (!Number.isSafeInteger(maxTokens) || maxTokens < 16 || maxTokens > spec.maxTokens) {
			throw new BridgeError("INVALID_MAX_TOKENS");
		}
	}
	if (typeof prompt !== "string" || !prompt.trim()) throw new BridgeError("INVALID_PROMPT");
	if (!Number.isSafeInteger(timeoutMs) || timeoutMs < 1 || timeoutMs > 2_147_483_647) {
		throw new BridgeError("INVALID_TIMEOUT");
	}
	if (Object.hasOwn(request, "stepTimeoutMs")) {
		const { stepTimeoutMs } = request;
		if (!Number.isSafeInteger(stepTimeoutMs) || stepTimeoutMs < 1 || stepTimeoutMs > 2_147_483_647) {
			throw new BridgeError("INVALID_TIMEOUT");
		}
	}
	if (Object.hasOwn(request, "progress") && typeof request.progress !== "boolean") {
		throw new BridgeError("INVALID_FIELDS");
	}
	if (!Number.isSafeInteger(maxSteps) || maxSteps < 1 || maxSteps > 32) {
		throw new BridgeError("INVALID_FIELDS");
	}
	if (schubertArchive !== null && (typeof schubertArchive !== "string" || !schubertArchive.trim())) {
		throw new BridgeError("INVALID_FIELDS");
	}
	if (peerArtifactsDir !== null && (typeof peerArtifactsDir !== "string" || !peerArtifactsDir.trim())) {
		throw new BridgeError("INVALID_FIELDS");
	}
	if (
		Object.hasOwn(request, "sessionDb") &&
		request.sessionDb !== null &&
		(typeof request.sessionDb !== "string" || !request.sessionDb.trim())
	) {
		throw new BridgeError("INVALID_FIELDS");
	}
	if (Object.hasOwn(request, "webLiterature") && typeof request.webLiterature !== "boolean") {
		throw new BridgeError("INVALID_FIELDS");
	}
	return request;
}

function resolveArchiveDir(schubertArchive) {
	if (!schubertArchive) return null;
	const base = realpathSync(schubertArchive);
	const archiveDir = join(base, "research", "schubert-calculus");
	const archiveReal = realpathSync(archiveDir);
	const rel = relative(base, archiveReal);
	if (!rel || rel.startsWith("..") || isAbsolute(rel)) {
		throw new Error("Archive path escapes checkout.");
	}
	const registry = join(archiveReal, "mechanisms.json");
	const st = lstatSync(registry);
	if (st.isSymbolicLink() || !st.isFile()) {
		throw new Error("Archive mechanisms.json missing.");
	}
	return archiveReal;
}

function resolvePeerDir(peerArtifactsDir) {
	if (!peerArtifactsDir || !existsSync(peerArtifactsDir)) return null;
	const st = lstatSync(peerArtifactsDir);
	if (st.isSymbolicLink() || !st.isDirectory()) return null;
	return realpathSync(peerArtifactsDir);
}

function resolveSessionDb(sessionDb) {
	if (!sessionDb || !existsSync(sessionDb)) return null;
	const st = lstatSync(sessionDb);
	if (st.isSymbolicLink() || !st.isFile()) return null;
	return realpathSync(sessionDb);
}

function createAuthReader(authSource) {
	if (authSource === "pi-readonly") return piReader;
	const models = createModels({
		credentials: new CodexCredentialStore(PRIVATE_OAUTH_DIR),
		authContext: { env: async () => undefined, fileExists: async () => false },
	});
	models.setProvider(openaiCodexProvider());
	return models;
}

function mapProviderError(error, defaultCode = "PROVIDER_FAILED") {
	if (error instanceof BridgeError) return error;
	return new BridgeError(defaultCode);
}

/** Run one bounded multi-step Pi Agent worker and return text, usage, step count, tool trace, and artifacts. */
export async function runWorker(rawRequest, deps = {}) {
	const provider = deps.provider ?? openaiCodexProvider();
	if (!deps.model && (provider.id !== PROVIDER || !provider.auth.oauth?.isSubscription || provider.auth.apiKey)) {
		throw new BridgeError("INTERNAL");
	}
	const allowed = new Map(
		provider
			.getModels()
			.filter(
				(entry) =>
					entry.provider === PROVIDER &&
					entry.api === "openai-codex-responses" &&
					entry.baseUrl === "https://chatgpt.com/backend-api" &&
					entry.compat?.supportsMaxOutputTokens !== false,
			)
			.map((entry) => [entry.id, entry]),
	);
	if (!deps.model && allowed.size === 0) throw new BridgeError("INTERNAL");

	const req = validateRequest(rawRequest, allowed, Boolean(deps.model));
	const model = deps.model ?? allowed.get(req.model);

	try {
		if (deps.checkSandbox) {
			deps.checkSandbox();
		} else if (!deps.runPython) {
			checkSandbox();
		}
	} catch (error) {
		if (error?.code === "SANDBOX_UNAVAILABLE" && !(error instanceof BridgeError)) {
			throw new BridgeError("SANDBOX_UNAVAILABLE");
		}
		throw error;
	}

	const archiveDir = resolveArchiveDir(req.schubertArchive);
	const peerDir = resolvePeerDir(req.peerArtifactsDir);
	const sessionDbPath = resolveSessionDb(req.sessionDb);
	const scratchRoot = mkdtempSync(join(tmpdir(), "delta-worker-"));
	chmodSync(scratchRoot, 0o700);
	const workDir = join(scratchRoot, "work");
	mkdirSync(workDir, { mode: 0o700 });

	const startedAt = Date.now();
	const attemptCacheKey = randomUUID();
	const remainingMs = () => Math.max(1, req.timeoutMs - (Date.now() - startedAt));
	const stepTimeoutMs = req.stepTimeoutMs ?? req.timeoutMs;
	const wrapUpReserveMs = deps.wrapUpReserveMs ?? Math.min(90_000, Math.floor(req.timeoutMs * 0.25));
	const trace = [];
	const usage = { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0 };
	let startedSteps = 0;
	let steps = 0;
	let toolsEnabled = req.maxSteps > 1;
	let fatalError = null;
	let timedOut = false;
	let activeStepCleanup = null;

	const emitProgress = (event) => {
		if (typeof deps.onProgress !== "function") return;
		try {
			deps.onProgress(event);
		} catch {
			// Progress hooks must never break the research worker.
		}
	};

	const authReader = deps.authReader ?? createAuthReader(req.auth);
	const fetchImpl = deps.fetch ?? globalThis.fetch;

	const defaultStreamFn = async (activeModel, llmContext, options) => {
		let auth;
		try {
			auth = await authReader.getAuth(PROVIDER, { signal: options?.signal });
		} catch (error) {
			if (options?.signal?.aborted) throw error;
			fatalError ??= new BridgeError(error?.code === "oauth" ? "AUTH_FAILED" : "STORE");
			throw fatalError;
		}
		if (!auth) {
			fatalError ??= new BridgeError("AUTH_REQUIRED");
			throw fatalError;
		}
		if (auth.source !== "OAuth" || !auth.auth?.apiKey) {
			fatalError ??= new BridgeError("AUTH_FAILED");
			throw fatalError;
		}
		options?.signal?.throwIfAborted();

		return provider.stream(activeModel, llmContext, {
			...options,
			apiKey: auth.auth.apiKey,
			maxTokens: req.maxTokens,
			reasoningEffort: req.effort === "off" ? "none" : req.effort,
			transport: "sse",
			toolChoice: toolsEnabled ? "auto" : "none",
			sessionId: attemptCacheKey,
			cacheRetention: "short",
			maxRetries: 0,
			fetch: (url, init) => {
				if (url !== ENDPOINT) {
					fatalError ??= new BridgeError("PROVIDER_FAILED");
					throw fatalError;
				}
				return fetchImpl(url, { ...init, signal: options?.signal ?? init?.signal, redirect: "error" });
			},
			onResponse: (response) => {
				if (response.status === 401) fatalError ??= new BridgeError("AUTH_FAILED");
				else if (response.status === 403 || response.status === 404) fatalError ??= new BridgeError("ACCESS_DENIED");
				else if (response.status === 429) fatalError ??= new BridgeError("RATE_LIMIT");
			},
		});
	};

	const tools = toolsEnabled
		? createWorkerTools({
				workDir,
				archiveDir,
				peerDir,
				schubertArchive: req.schubertArchive,
				sessionDb: sessionDbPath,
				webLiterature: req.webLiterature === true,
				remainingMs,
				runPython: deps.runPython ?? runPythonInSandbox,
				runHistory: deps.runHistory,
				runSessionSearch: deps.runSessionSearch,
				runLiterature: deps.runLiterature,
				trace,
			})
		: [];

	const baseStreamFn = deps.streamFn ?? defaultStreamFn;
	const streamFn = async (activeModel, llmContext, options) => {
		const stepController = new AbortController();
		const parentSignal = options?.signal;
		const onParentAbort = () => {
			stepController.abort(parentSignal?.reason ?? new BridgeError("CANCELLED"));
		};
		if (parentSignal?.aborted) {
			onParentAbort();
		} else {
			parentSignal?.addEventListener("abort", onParentAbort, { once: true });
		}
		const stepBudget = Math.max(1, Math.min(stepTimeoutMs, remainingMs()));
		const stepTimer = setTimeout(() => {
			timedOut = true;
			fatalError ??= new BridgeError("TIMEOUT");
			stepController.abort(fatalError);
			agent.abort();
		}, stepBudget);
		const cleanup = () => {
			clearTimeout(stepTimer);
			parentSignal?.removeEventListener("abort", onParentAbort);
			if (activeStepCleanup === cleanup) activeStepCleanup = null;
		};
		activeStepCleanup = cleanup;
		try {
			const stream = await baseStreamFn(activeModel, llmContext, {
				...options,
				signal: stepController.signal,
			});
			if (stream && typeof stream.result === "function") {
				stream.result().then(cleanup, cleanup);
			} else {
				cleanup();
			}
			return stream;
		} catch (error) {
			cleanup();
			throw error;
		}
	};

	const agent = new Agent({
		initialState: {
			systemPrompt: SYSTEM_PROMPT,
			model,
			thinkingLevel: req.effort,
			tools,
		},
		toolExecution: "sequential",
		streamFn,
		beforeToolCall: async () => {
			if (!toolsEnabled || steps >= req.maxSteps) {
				return { block: true, reason: "Step budget exhausted.", terminate: true };
			}
			return undefined;
		},
		prepareNextTurnWithContext: async (turnCtx) => {
			const hitStepCap = steps >= req.maxSteps - 1;
			const hitTimeReserve = steps >= 1 && wrapUpReserveMs > 0 && remainingMs() <= wrapUpReserveMs;
			if (toolsEnabled && (hitStepCap || hitTimeReserve)) {
				toolsEnabled = false;
				const wrapUpMessage = hitStepCap
					? "Tool step budget reached. Do not call any more tools. Reply now with one JSON object for your final research note summarizing your verified computations, claim, argument, open next step, and (when in swarm mode) your swarm fields (propose, take, outcome)."
					: "Attempt time budget is nearly exhausted. Do not call any more tools. Reply now with one JSON object for your final research note summarizing your verified computations, claim, argument, open next step, and (when in swarm mode) your swarm fields (propose, take, outcome).";
				return {
					context: { ...turnCtx.context, tools: [] },
					messages: [
						{
							role: "user",
							content: wrapUpMessage,
							timestamp: Date.now(),
						},
					],
				};
			}
			return undefined;
		},
	});

	agent.subscribe((event) => {
		if (event.type === "turn_start") {
			startedSteps += 1;
			emitProgress({
				type: "step",
				step: startedSteps,
				maxSteps: req.maxSteps,
				wrappingUp: !toolsEnabled,
			});
			return;
		}
		if (event.type === "tool_execution_start") {
			emitProgress({
				type: "tool",
				step: Math.max(1, startedSteps),
				maxSteps: req.maxSteps,
				tool: sanitizeText(event.toolName ?? "", 32),
				target: toolTarget(event.toolName, event.args),
			});
			return;
		}
		if (event.type === "turn_end" && event.message?.role === "assistant") {
			steps += 1;
			const u = event.message.usage;
			if (u && typeof u === "object") {
				for (const k of ["input", "output", "cacheRead", "cacheWrite", "totalTokens"]) {
					if (Number.isSafeInteger(u[k]) && u[k] >= 0) usage[k] += u[k];
				}
				if (Number.isSafeInteger(u.reasoning) && u.reasoning >= 0) {
					usage.reasoning = (usage.reasoning ?? 0) + u.reasoning;
				}
			}
		}
	});

	const timeoutTimer = setTimeout(() => {
		timedOut = true;
		fatalError ??= new BridgeError("TIMEOUT");
		agent.abort();
	}, req.timeoutMs);

	const onAbortSignal = () => {
		fatalError ??= mapProviderError(deps.signal?.reason, "CANCELLED");
		agent.abort();
	};
	deps.signal?.addEventListener("abort", onAbortSignal, { once: true });

	const attachPartialStats = (error) => {
		if (error instanceof BridgeError && (error.code === "TIMEOUT" || error.code === "INCOMPLETE")) {
			if (steps > 0 || usage.totalTokens > 0 || usage.input > 0 || usage.output > 0) {
				error.usage = usage;
			}
			error.steps = Math.max(steps, startedSteps);
		}
		return error;
	};

	try {
		await agent.prompt(req.prompt);
		if (fatalError) throw attachPartialStats(fatalError);
		if (timedOut) throw attachPartialStats(new BridgeError("TIMEOUT"));

		const lastAssistant = [...agent.state.messages].reverse().find((msg) => msg.role === "assistant");
		if (!lastAssistant) throw new BridgeError("PROVIDER_FAILED");
		if (lastAssistant.stopReason === "aborted") {
			throw attachPartialStats(new BridgeError(timedOut ? "TIMEOUT" : "CANCELLED"));
		}
		if (lastAssistant.stopReason === "error") {
			throw new BridgeError("PROVIDER_FAILED");
		}
		const text = lastAssistant.content
			.filter((part) => part.type === "text")
			.map((part) => part.text)
			.join("");
		if (lastAssistant.stopReason !== "stop" || !text.trim()) {
			throw attachPartialStats(new BridgeError("INCOMPLETE"));
		}
		const artifacts = collectArtifacts(workDir);
		return { text, usage, steps, trace: trace.slice(0, 32), artifacts };
	} catch (error) {
		throw attachPartialStats(error);
	} finally {
		activeStepCleanup?.();
		clearTimeout(timeoutTimer);
		deps.signal?.removeEventListener("abort", onAbortSignal);
		rmSync(scratchRoot, { recursive: true, force: true });
	}
}

async function readStdinRequest(stdin) {
	try {
		const chunks = [];
		let length = 0;
		for await (const chunk of stdin) {
			const bytes = Buffer.from(chunk);
			length += bytes.length;
			if (length > MAX_STDIN_BYTES) throw new BridgeError("INVALID_JSON");
			chunks.push(bytes);
		}
		return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks, length)));
	} catch (error) {
		if (error instanceof BridgeError) throw error;
		throw new BridgeError("INVALID_JSON");
	}
}

const isEntrypoint =
	process.argv[1] && realpathSync(process.argv[1]) === fileURLToPath(import.meta.url);

if (isEntrypoint) {
	const controller = new AbortController();
	const cancel = () => controller.abort(new BridgeError("CANCELLED"));
	process.once("SIGINT", cancel);
	process.once("SIGTERM", cancel);
	try {
		const rawRequest = await readStdinRequest(process.stdin);
		const workerDeps = { signal: controller.signal };
		if (rawRequest && typeof rawRequest === "object" && !Array.isArray(rawRequest) && rawRequest.progress === true) {
			workerDeps.onProgress = (event) => {
				process.stderr.write(`delta-progress: ${JSON.stringify(event)}\n`);
			};
		}
		const result = await runWorker(rawRequest, workerDeps);
		process.stdout.write(`${JSON.stringify(result)}\n`);
		process.exitCode = 0;
	} catch (error) {
		process.stderr.write(formatError(error));
		process.exitCode = 1;
	} finally {
		process.off("SIGINT", cancel);
		process.off("SIGTERM", cancel);
	}
}
