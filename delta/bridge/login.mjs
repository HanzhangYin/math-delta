// Interactive Pi OAuth. Only the operator's terminal receives sign-in instructions.

import { createInterface } from "node:readline/promises";
import { setTimeout as delay } from "node:timers/promises";
import { BridgeError } from "./protocol.mjs";

const LOGIN_DEADLINE_MS = 16 * 60 * 1000;

export async function signIn(models, provider, input, output) {
	if (!input.isTTY || !output.isTTY) throw new BridgeError("LOGIN_TTY");
	const controller = new AbortController();
	const { signal } = controller;
	const cancel = () => controller.abort(new BridgeError("CANCELLED"));
	const timeout = setTimeout(cancel, LOGIN_DEADLINE_MS);
	const callbackHost = process.env.PI_OAUTH_CALLBACK_HOST;
	process.env.PI_OAUTH_CALLBACK_HOST = "127.0.0.1";
	process.on("SIGINT", cancel);
	try {
		await models.login(provider, "oauth", {
			signal,
			prompt: async (prompt) => {
				if (prompt.type === "select") return selectLogin(input, output, prompt.options, signal, cancel);
				if (prompt.type !== "manual_code") throw new BridgeError("LOGIN_FAILED");
				// Wait for the browser callback. Never read pasted codes or redirect URLs.
				await delay(LOGIN_DEADLINE_MS, undefined, { signal: AbortSignal.any([signal, prompt.signal ?? signal]) });
				throw new BridgeError("CANCELLED");
			},
			notify: (event) => notify(output, event),
		});
		output.write("Codex sign-in saved for this checkout.\n");
	} catch (error) {
		if (signal.aborted) throw signal.reason;
		throw new BridgeError(error.code === "auth" ? "STORE" : "LOGIN_FAILED");
	} finally {
		process.off("SIGINT", cancel);
		clearTimeout(timeout);
		if (callbackHost === undefined) delete process.env.PI_OAUTH_CALLBACK_HOST;
		else process.env.PI_OAUTH_CALLBACK_HOST = callbackHost;
	}
}

async function selectLogin(input, output, options, signal, cancel) {
	const terminal = createInterface({ input, output, terminal: true });
	terminal.on("SIGINT", cancel);
	terminal.on("close", cancel);
	try {
		const answer = (await terminal.question("Codex sign-in: [1] Browser (default), [2] Device code: ", { signal })).trim();
		const method = answer === "" || answer === "1" ? "browser" : answer === "2" ? "device_code" : undefined;
		if (!options.some(({ id }) => id === method)) throw new BridgeError("LOGIN_FAILED");
		return method;
	} finally {
		terminal.off("close", cancel);
		terminal.close();
	}
}

function notify(output, event) {
	if (event.type === "auth_url") {
		const url = new URL(event.url);
		if (url.origin !== "https://auth.openai.com" || url.pathname !== "/oauth/authorize" || url.username || url.password) {
			throw new BridgeError("LOGIN_FAILED");
		}
		output.write(`Open this address in your browser: ${url.href}\nWait for the callback on port 1455.\n`);
	} else if (event.type === "device_code") {
		if (event.verificationUri !== "https://auth.openai.com/codex/device" || !/^[A-Z0-9-]{1,32}$/i.test(event.userCode)) {
			throw new BridgeError("LOGIN_FAILED");
		}
		output.write(`Open ${event.verificationUri} in your browser.\nEnter this code: ${event.userCode}\n`);
	}
}
