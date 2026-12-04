// Process entry point. Credential location is fixed to this bridge's directory.

import { fileURLToPath } from "node:url";
import { createCodexClient } from "./codex.mjs";
import { formatError, runBridge } from "./protocol.mjs";

try {
	const client = createCodexClient(fileURLToPath(new URL("./.oauth", import.meta.url)));
	process.exitCode = await runBridge(process.argv.slice(2), process, client);
} catch (error) {
	process.stderr.write(formatError(error));
	process.exitCode = 1;
}
