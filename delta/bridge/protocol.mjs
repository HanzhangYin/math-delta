// The bridge command and JSON protocol. Never print an input or provider error.

const MESSAGES = {
	USAGE: "Use models, login, or ask.",
	INVALID_JSON: "Send one UTF-8 JSON object on stdin (at most 8 MiB).",
	INVALID_FIELDS: "Send exactly model, effort, prompt, maxTokens, and timeoutMs.",
	INVALID_MODEL: "Select an id from the models command.",
	INVALID_EFFORT: "Select an effort listed for this model.",
	INVALID_PROMPT: "Send a non-empty prompt string.",
	INVALID_MAX_TOKENS: "Use an integer maxTokens from 16 to the model's maxTokens.",
	INVALID_TIMEOUT: "Use an integer timeoutMs from 1 to 2147483647.",
	AUTH_REQUIRED: "No usable OAuth authorization from the selected credential source.",
	ACCESS_DENIED: "Codex denied access to this model or endpoint. No substitute was requested.",
	AUTH_FAILED: "Codex authorization failed. Run the bridge login command again.",
	STORE: "Cannot use the bridge's private credential store. Check its type, owner, and permissions.",
	LOGIN_TTY: "Run login directly in an interactive terminal.",
	LOGIN_FAILED: "Codex sign-in failed. Check your account and try login again.",
	TIMEOUT: "The Codex request timed out.",
	CANCELLED: "The operation was cancelled.",
	RATE_LIMIT: "Codex rejected the request because of a rate or usage limit.",
	INCOMPLETE: "Codex did not return a complete text answer.",
	PROVIDER_FAILED: "Codex could not complete the request.",
	SANDBOX_UNAVAILABLE: "The local bubblewrap sandbox is unavailable. Cannot run coding workers unsandboxed.",
	INTERNAL: "The bridge could not complete the operation.",
};

export class BridgeError extends Error {
	constructor(code) {
		super(MESSAGES[code]);
		this.code = code;
	}
}

export function formatError(error) {
	const code = error instanceof BridgeError && Object.hasOwn(MESSAGES, error.code) ? error.code : "INTERNAL";
	let counters = "";
	if (code === "INCOMPLETE" || code === "TIMEOUT") {
		if (error.usage && typeof error.usage === "object") {
			const safe = {};
			for (const k of ["input", "output", "cacheRead", "cacheWrite", "reasoning", "totalTokens"]) {
				const n = error.usage[k];
				if (Number.isSafeInteger(n) && n >= 0) safe[k] = n;
			}
			counters += `usage: ${JSON.stringify(safe)}\n`;
		}
		if (Number.isSafeInteger(error.steps) && error.steps >= 0) {
			counters += `steps: ${error.steps}\n`;
		}
	}
	return `codex-bridge: ${code}: ${MESSAGES[code]}\n${counters}`;
}

/** Run one command. The adapter supplies only the Codex catalog, auth, and text completion. */
export async function runBridge(args, { stdin, stdout, stderr }, client) {
	try {
		if (args.length !== 1) throw new BridgeError("USAGE");
		switch (args[0]) {
			case "models":
				stdout.write(`${JSON.stringify({ provider: "openai-codex", models: client.models })}\n`);
				break;
			case "login":
				await client.login(stdin, stderr);
				break;
			case "ask": {
				const request = validateRequest(await readRequest(stdin), client.models);
				const result = await client.ask(request);
				stdout.write(`${JSON.stringify(result)}\n`);
				break;
			}
			default:
				throw new BridgeError("USAGE");
		}
		return 0;
	} catch (error) {
		stderr.write(formatError(error));
		return 1;
	}
}

async function readRequest(stdin) {
	try {
		const chunks = [];
		let length = 0;
		for await (const chunk of stdin) {
			const bytes = Buffer.from(chunk);
			length += bytes.length;
			if (length > 8 * 1024 * 1024) throw new BridgeError("INVALID_JSON");
			chunks.push(bytes);
		}
		return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks, length)));
	} catch {
		throw new BridgeError("INVALID_JSON");
	}
}

function validateRequest(request, models) {
	const fields = ["model", "effort", "prompt", "maxTokens", "timeoutMs"];
	if (
		request === null || typeof request !== "object" || Array.isArray(request) ||
		Object.keys(request).length !== fields.length || !fields.every((field) => Object.hasOwn(request, field))
	) {
		throw new BridgeError("INVALID_FIELDS");
	}
	const { model, effort, prompt, maxTokens, timeoutMs } = request;
	const spec = models.find(({ id }) => id === model);
	if (!spec) throw new BridgeError("INVALID_MODEL");
	if (!spec.efforts.includes(effort)) throw new BridgeError("INVALID_EFFORT");
	if (typeof prompt !== "string" || !prompt.trim()) throw new BridgeError("INVALID_PROMPT");
	if (!Number.isSafeInteger(maxTokens) || maxTokens < 16 || maxTokens > spec.maxTokens) {
		throw new BridgeError("INVALID_MAX_TOKENS");
	}
	if (!Number.isSafeInteger(timeoutMs) || timeoutMs < 1 || timeoutMs > 2_147_483_647) {
		throw new BridgeError("INVALID_TIMEOUT");
	}
	return { model, effort, prompt, maxTokens, timeoutMs };
}
