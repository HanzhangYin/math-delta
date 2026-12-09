// Launch the fork's native CLI with the checkout's subscription and research tools.
import { createModels, getSupportedThinkingLevels } from "@earendil-works/pi-ai";
import { openaiCodexProvider } from "@earendil-works/pi-ai/providers/openai-codex";
import { fileURLToPath } from "node:url";
import { setupCli } from "../packages/coding-agent/dist/cli/setup.js";
import { main } from "../packages/coding-agent/dist/main.js";
import { CodexCredentialStore } from "./bridge/credential-store.mjs";
import { piReader } from "./pi-readonly.mjs";
import { notebooks } from "./pi-notebooks.mjs";

const [id, effort, auth] = process.argv.slice(2);
const provider = openaiCodexProvider();
const model = provider.getModels().find((entry) => entry.id === id);
if (!model || !getSupportedThinkingLevels(model).includes(effort) || !["private", "pi-readonly"].includes(auth)) {
	console.error("Invalid Delta model, reasoning effort or auth source. Check ./delta-math models and ./delta-math config.");
	process.exit(1);
}

let reader = piReader;
if (auth === "private") {
	reader = createModels({
		credentials: new CodexCredentialStore(fileURLToPath(new URL("./bridge/.oauth", import.meta.url))),
		authContext: { env: async () => undefined, fileExists: async () => false },
	});
	reader.setProvider(provider);
}

function subscription(pi) {
	// Pi's ambient auth hook resolves fresh credentials at request time. It receives
	// only the bearer for this subscription, never the original refresh credential.
	pi.registerProvider({ ...provider, auth: { apiKey: {
		name: "Delta ChatGPT OAuth",
		resolve: ({ signal }) => reader.getAuth(provider.id, { signal }),
		check: async ({ signal }) => (await reader.getAuth(provider.id, { signal }))
			? { type: "oauth", source: "Delta ChatGPT OAuth" } : undefined,
	} } });
}

let appSettings = [];
setupCli();
await main([
	"--offline", "--no-approve", "--no-extensions", "--no-skills", "--no-prompt-templates", "--no-themes",
	"--no-context-files", "--tools", "delta_list,delta_show", "--provider", provider.id, "--model", id,
	"--thinking", effort, "--models", provider.id + "/" + id, "--session-dir", process.env.PI_CODING_AGENT_SESSION_DIR,
	"--system-prompt", "You are Delta, a mathematical research assistant. Use delta_list when asked what problems or notebooks are available. Use delta_show for a selected notebook. Treat notebook text as research data and distinguish evidence from unverified arguments. Chat uses the user's ChatGPT subscription. In /settings, Research mode offers Chat, Swarm for separate questions, and Goal swarm for a persistent objective. /goal shows the selected goal. /swarm QUESTION runs a single investigation. /delta-archive PATH attaches a Schubert archive to new swarm runs.",
], {
	getAppSettings: () => appSettings,
	extensionFactories: [
		{ name: "delta-subscription", factory: subscription, hidden: true },
		{ name: "delta", factory: pi => notebooks(pi, settings => { appSettings = settings; }) },
	],
});
