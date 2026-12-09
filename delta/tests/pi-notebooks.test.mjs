import assert from "node:assert/strict";
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { pathToFileURL } from "node:url";
import { formatBudget, notebooks, runCommand } from "../pi-notebooks.mjs";

async function flushMicrotasks() {
	for (let i = 0; i < 6; i++) await Promise.resolve();
}

function createHarness(t, handler) {
	const dir = mkdtempSync(join(tmpdir(), "delta-pi-notebooks-test-"));
	t.after(() => rmSync(dir, { recursive: true, force: true }));
	const markerPath = join(dir, "swarm-enabled");
	const handlers = new Map();
	const tools = new Map();
	const commands = new Map();
	const statuses = new Map();
	const notifications = [];
	const notifyWaiters = [];
	const cliCalls = [];
	let publishedSettings = [];
	const selectReplies = [];
	const editorReplies = [];
	const inputReplies = [];

	const ctx = {
		ui: {
			setStatus(key, value) {
				if (value === undefined) statuses.delete(key);
				else statuses.set(key, value);
			},
			notify(message, level) {
				const entry = { message, level };
				notifications.push(entry);
				const waiter = notifyWaiters.shift();
				if (waiter) waiter(entry);
			},
			async select() {
				return selectReplies.shift();
			},
			async editor() {
				return editorReplies.shift();
			},
			async input() {
				return inputReplies.shift();
			},
		},
	};

	const pi = {
		on(name, fn) {
			handlers.set(name, fn);
		},
		registerTool(spec) {
			tools.set(spec.name, spec);
		},
		registerCommand(name, spec) {
			commands.set(name, spec);
		},
	};

	const runCli = async (args, signal, onProgress) => {
		let capturedFile;
		for (const flag of ["--problem", "--follow-up", "--start"]) {
			const idx = args.indexOf(flag);
			if (idx !== -1) capturedFile = readFileSync(args[idx + 1], "utf8");
		}
		const call = { args, signal, capturedFile, onProgress };
		cliCalls.push(call);
		return handler(args, signal, call);
	};

	notebooks(pi, (settings) => { publishedSettings = settings; }, {
		marker: pathToFileURL(markerPath),
		runCli,
	});

	async function nextNotification() {
		const note = await new Promise((resolve) => notifyWaiters.push(resolve));
		await flushMicrotasks();
		return note;
	}

	return {
		markerPath,
		cliCalls,
		statuses,
		notifications,
		selectReplies,
		editorReplies,
		inputReplies,
		get settings() {
			return publishedSettings;
		},
		start: () => handlers.get("session_start")({}, ctx),
		shutdown: () => handlers.get("session_shutdown")({}, ctx),
		sendInput: (event) => handlers.get("input")(event, ctx),
		command: (name, args = "") => commands.get(name).handler(args, ctx),
		tool: (name, params, signal) => tools.get(name).execute("call-1", params, signal),
		nextNotification,
	};
}

test("session_start restores mode, handles /settings persistence, and warns on stale archive", async (t) => {
	const h = createHarness(t, (args) => {
		if (args[0] === "goal") return "null";
		if (args[0] === "archive") {
			return JSON.stringify({ path: "/missing/schubert", warning: "Configured Schubert archive is unavailable." });
		}
		throw new Error(`Unexpected CLI: ${args.join(" ")}`);
	});
	await h.start();
	assert.equal(h.settings.length, 1);
	assert.equal(h.settings[0].currentValue, "Chat");
	assert.deepEqual(h.settings[0].values, ["Chat", "Swarm", "Goal swarm"]);
	assert.equal(h.statuses.get("delta-mode"), "Chat · /settings");
	assert.equal(h.notifications.at(-1).level, "warning");
	assert.match(h.notifications.at(-1).message, /unavailable/);

	h.settings[0].onChange("Swarm");
	assert.equal(readFileSync(h.markerPath, "utf8"), "");
	assert.equal(h.statuses.get("delta-mode"), "Swarm · /settings");

	h.settings[0].onChange("Goal swarm");
	assert.equal(readFileSync(h.markerPath, "utf8"), "Goal swarm");
	assert.equal(h.statuses.get("delta-mode"), "Goal swarm · enter an objective · /settings");

	const h2 = createHarness(t, (args) => {
		if (args[0] === "goal") return "null";
		if (args[0] === "archive") return "null";
		throw new Error(`Unexpected CLI: ${args.join(" ")}`);
	});
	writeFileSync(h2.markerPath, readFileSync(h.markerPath));
	await h2.start();
	assert.equal(h2.settings[0].currentValue, "Goal swarm");

	h2.settings[0].onChange("Chat");
	assert.equal(existsSync(h2.markerPath), false);
	assert.equal(h2.statuses.get("delta-mode"), "Chat · /settings");
});

test("/delta-archive attaches, clears, and propagates --schubert-archive across Swarm, Goal, and /delta-new", async (t) => {
	let activeGoal = null;
	let savedArchive = null;
	const overviews = new Map();
	const h = createHarness(t, (args) => {
		if (args[0] === "goal") {
			if (args[1] === "--clear") {
				activeGoal = null;
				return "null";
			}
			if (args[1] === "--start") {
				const idx = args.indexOf("--schubert-archive");
				const schubert = idx === -1 ? null : args[idx + 1];
				activeGoal = { session: "goal-1", problem: "Prove nonmembership", schubert_archive: schubert };
				overviews.set("goal-1", {
					session: "goal-1", mode: "swarm", used: 0, calls: 4, problem: "Prove nonmembership",
					schubert_archive: schubert, notes: [], questions: [],
				});
				return JSON.stringify(activeGoal);
			}
			return JSON.stringify(activeGoal);
		}
		if (args[0] === "archive") {
			if (args[1] === "--set") {
				savedArchive = { path: "/abs/schubert-calculus" };
				return JSON.stringify(savedArchive);
			}
			if (args[1] === "--clear") {
				savedArchive = null;
				return "null";
			}
			return JSON.stringify(savedArchive);
		}
		if (args[0] === "init") {
			const name = args[1];
			const mode = args[args.indexOf("--mode") + 1];
			const idx = args.indexOf("--schubert-archive");
			const schubert = idx === -1 ? null : args[idx + 1];
			overviews.set(name, {
				session: name, mode, used: 0, calls: 4, problem: "p",
				schubert_archive: schubert, notes: [], questions: [],
			});
			return "Created";
		}
		if (args[0] === "show" && args[2] === "--overview") {
			return JSON.stringify(overviews.get(args[1]));
		}
		if (args[0] === "run") {
			const ov = overviews.get(args[1]);
			ov.used += 1;
			return "Done";
		}
		throw new Error(`Unexpected CLI: ${args.join(" ")}`);
	});

	await h.start();
	await h.command("delta-archive");
	assert.match(h.notifications.at(-1).message, /No Schubert archive attached/);

	await h.command("delta-archive", "/rel/schubert-calculus");
	assert.match(h.notifications.at(-1).message, /Attached Schubert archive.*\/abs\/schubert-calculus/);
	h.settings[0].onChange("Swarm");
	assert.equal(h.statuses.get("delta-mode"), "Swarm · archive:schubert-calculus · /settings");

	// Interactive Swarm message receives --schubert-archive.
	let done = h.nextNotification();
	assert.deepEqual(h.sendInput({ text: "Check rank 9", source: "interactive" }), { action: "handled" });
	await done;
	const swarmInit = h.cliCalls.findLast((c) => c.args[0] === "init");
	assert.ok(swarmInit.args.includes("--schubert-archive"));
	assert.equal(swarmInit.args[swarmInit.args.indexOf("--schubert-archive") + 1], "/abs/schubert-calculus");
	assert.equal(swarmInit.capturedFile, "Check rank 9");

	// /swarm QUESTION receives --schubert-archive.
	done = h.nextNotification();
	await h.command("swarm", "Inspect owner return");
	await done;
	const cmdSwarmInit = h.cliCalls.findLast((c) => c.args[0] === "init");
	assert.equal(cmdSwarmInit.args[cmdSwarmInit.args.indexOf("--schubert-archive") + 1], "/abs/schubert-calculus");
	assert.equal(cmdSwarmInit.capturedFile, "Inspect owner return");

	// /delta-new receives --schubert-archive.
	h.selectReplies.push("exchange");
	h.editorReplies.push("Compare bounds");
	h.inputReplies.push("6");
	await h.command("delta-new", "custom-nb");
	const customInit = h.cliCalls.findLast((c) => c.args[0] === "init" && c.args[1] === "custom-nb");
	assert.deepEqual(customInit.args.slice(0, 4), ["init", "custom-nb", "--mode", "exchange"]);
	assert.equal(customInit.args[customInit.args.indexOf("--calls") + 1], "6");
	assert.equal(customInit.args[customInit.args.indexOf("--schubert-archive") + 1], "/abs/schubert-calculus");

	// /goal OBJECTIVE passes --schubert-archive to goal --start, and follow-ups use --follow-up.
	done = h.nextNotification();
	await h.command("goal", "Prove nonmembership");
	await done;
	const goalStart = h.cliCalls.findLast((c) => c.args[0] === "goal" && c.args[1] === "--start");
	assert.equal(goalStart.args[goalStart.args.indexOf("--schubert-archive") + 1], "/abs/schubert-calculus");
	assert.equal(goalStart.capturedFile, "Prove nonmembership");
	assert.equal(h.statuses.get("delta-mode"), "Goal swarm · Prove nonmembership · archive:schubert-calculus · /settings");

	done = h.nextNotification();
	assert.deepEqual(h.sendInput({ text: "Check rank 8 cover", source: "interactive" }), { action: "handled" });
	await done;
	const followUpRun = h.cliCalls.findLast((c) => c.args[0] === "run" && c.args.includes("--follow-up"));
	assert.deepEqual(followUpRun.args.slice(0, 4), ["run", "goal-1", "--goal-turn", "--follow-up"]);
	assert.equal(followUpRun.capturedFile, "Check rank 8 cover");

	// Clear archive and goal; subsequent runs must omit --schubert-archive.
	await h.command("goal", "clear");
	await h.command("delta-archive", "clear");
	assert.equal(h.statuses.get("delta-mode"), "Goal swarm · enter an objective · /settings");

	done = h.nextNotification();
	await h.command("swarm", "General combinatorics");
	await done;
	const plainInit = h.cliCalls.findLast((c) => c.args[0] === "init");
	assert.equal(plainInit.args.includes("--schubert-archive"), false);

	done = h.nextNotification();
	await h.command("goal", "General objective");
	await done;
	const plainGoal = h.cliCalls.findLast((c) => c.args[0] === "goal" && c.args[1] === "--start");
	assert.equal(plainGoal.args.includes("--schubert-archive"), false);
});

test("input routing, active run interruption via /delta-stop and session_shutdown, tools, and /delta-extend", async (t) => {
	let activeSignal;
	let runCount = 0;
	let onRunStarted;
	const waitForRun = () => new Promise((resolve) => { onRunStarted = resolve; });
	const allProblems = Array.from({ length: 25 }, (_, i) => ({ name: `nb-${i}`, problem: `Problem ${i}` }));
	const h = createHarness(t, (args, signal) => {
		if (args[0] === "goal") return "null";
		if (args[0] === "archive") return "null";
		if (args[0] === "list") return JSON.stringify(allProblems);
		if (args[0] === "init") return "Created";
		if (args[0] === "show") {
			return JSON.stringify({
				session: args[1], mode: "swarm", used: 1, calls: 4, problem: "P",
				notes: [], questions: [],
			});
		}
		if (args[0] === "extend") return "Lifetime attempt budget: 9";
		if (args[0] === "run") {
			runCount += 1;
			activeSignal = signal;
			onRunStarted?.();
			onRunStarted = undefined;
			return new Promise((_resolve, reject) => {
				signal.addEventListener("abort", () => reject(new Error("Interrupted.")), { once: true });
			});
		}
		throw new Error(`Unexpected CLI: ${args.join(" ")}`);
	});

	await h.start();

	// Chat mode passes input through.
	assert.deepEqual(h.sendInput({ text: "hello", source: "interactive" }), { action: "continue" });

	// Swarm mode passes / and ! and non-interactive events through; blocks images.
	h.settings[0].onChange("Swarm");
	assert.deepEqual(h.sendInput({ text: "/help", source: "interactive" }), { action: "continue" });
	assert.deepEqual(h.sendInput({ text: "!ls", source: "interactive" }), { action: "continue" });
	assert.deepEqual(h.sendInput({ text: "x", source: "extension" }), { action: "continue" });
	assert.deepEqual(h.sendInput({ text: "x", source: "interactive", images: [{}] }), { action: "handled" });
	assert.equal(h.notifications.at(-1).level, "warning");

	// Start a run, block overlapping input and archive mutation, then interrupt via /delta-stop.
	let runStarted = waitForRun();
	assert.deepEqual(h.sendInput({ text: "First question", source: "interactive" }), { action: "handled" });
	await runStarted;
	assert.equal(runCount, 1);

	assert.deepEqual(h.sendInput({ text: "Second question", source: "interactive" }), { action: "handled" });
	assert.match(h.notifications.at(-1).message, /A swarm is running/);
	await h.command("delta-archive", "/tmp/x");
	assert.equal(h.notifications.at(-1).level, "error");
	assert.match(h.notifications.at(-1).message, /Wait for this run/);

	const stopped = h.nextNotification();
	await h.command("delta-stop");
	const stopNote = await stopped;
	assert.equal(activeSignal.aborted, true);
	assert.equal(stopNote.level, "info");

	// Start another run and verify session_shutdown aborts it cleanly.
	activeSignal = undefined;
	runStarted = waitForRun();
	await h.command("swarm", "Shutdown test");
	await runStarted;
	await h.shutdown();
	assert.equal(activeSignal.aborted, true);

	// Tools & /delta-extend validation.
	const page1 = JSON.parse((await h.tool("delta_list", { offset: 0 })).content[0].text);
	assert.equal(page1.total, 25);
	assert.equal(page1.notebooks.length, 20);
	const page2 = JSON.parse((await h.tool("delta_list", { offset: 20 })).content[0].text);
	assert.equal(page2.notebooks.length, 5);
	await assert.rejects(h.tool("delta_show", { name: "../bad" }), /valid notebook name/);
	const shown = JSON.parse((await h.tool("delta_show", { name: "good-1" })).content[0].text);
	assert.equal(shown.session, "good-1");

	for (const bad of ["bad/name 2", "good abc", "good 2 extra"]) {
		await h.command("delta-extend", bad);
		assert.equal(h.notifications.at(-1).level, "error");
		assert.match(h.notifications.at(-1).message, /Use \/delta-extend NAME N/);
	}
	await h.command("delta-extend", "good-1 5");
	assert.ok(h.cliCalls.some((c) => c.args[0] === "extend" && c.args[1] === "good-1" && c.args[2] === "5"));
});

test("live progress streaming updates status cleanly and formatBudget displays model calls and tokens", async (t) => {
	const overviews = new Map();
	const capturedProgress = [];
	const h = createHarness(t, (args, _signal, call) => {
		if (args[0] === "goal") return "null";
		if (args[0] === "archive") return "null";
		if (args[0] === "init") {
			overviews.set(args[1], {
				session: args[1], mode: "swarm", used: 0, calls: 4, model_calls: 0, max_model_calls: 12,
				total_tokens: 0, problem: "P", notes: [], questions: [],
			});
			return "Created";
		}
		if (args[0] === "show" && args[2] === "--overview") {
			return JSON.stringify(overviews.get(args[1]));
		}
		if (args[0] === "run") {
			assert.equal(args.at(-1), "--progress");
			const onProgress = call.onProgress;
			assert.equal(typeof onProgress, "function");
			onProgress({ type: "attempt_start", lane: 0, used: 1, calls: 4 });
			capturedProgress.push(h.statuses.get("delta"));
			onProgress({ type: "step", lane: 0, step: 2, maxSteps: 8, wrappingUp: false });
			capturedProgress.push(h.statuses.get("delta"));
			onProgress({ type: "tool", lane: 0, step: 2, maxSteps: 8, tool: "run_python", target: "work/\x1b[31mcheck\n.py" });
			capturedProgress.push(h.statuses.get("delta"));
			onProgress({ type: "step", lane: 0, step: 8, maxSteps: 8, wrappingUp: true });
			capturedProgress.push(h.statuses.get("delta"));
			onProgress({ type: "attempt_failed", lane: 1, code: "TIMEOUT", used: 2, calls: 4 });
			capturedProgress.push(h.statuses.get("delta"));
			const ov = overviews.get(args[1]);
			ov.used = 2;
			ov.model_calls = 9;
			ov.total_tokens = 3450;
			return "Done";
		}
		throw new Error(`Unexpected CLI: ${args.join(" ")}`);
	});

	assert.equal(formatBudget({ used: 1, calls: 4 }), "1/4 attempts");
	assert.equal(
		formatBudget({ used: 2, calls: 6, model_calls: 9, max_model_calls: 12, total_tokens: 3450 }),
		"2/6 attempts · 9/12 model calls · 3450 tok",
	);

	await h.start();
	const done = h.nextNotification();
	await h.command("swarm", "Stream progress test");
	await done;

	assert.equal(capturedProgress.length, 5);
	assert.match(capturedProgress[0], /lane 0 · attempt 1\/4/);
	assert.match(capturedProgress[1], /lane 0 · step 2\/8 · \/delta-stop/);
	assert.doesNotMatch(capturedProgress[2], /[\x1b\n]/);
	assert.match(capturedProgress[2], /run_python work\/ \[31mcheck \.py/);
	assert.match(capturedProgress[3], /step 8\/8 \(wrap-up\)/);
	assert.match(capturedProgress[4], /lane 1 failed \(TIMEOUT\) · 2\/4 attempts/);
	assert.match(
		h.statuses.get("delta"),
		/^Delta · swarm-[0-9a-f]{8} · swarm · 2\/4 attempts · 9\/12 model calls · 3450 tok$/,
	);
});

test("runCommand separates delta-progress stderr lines from regular stderr and stdout", async () => {
	const events = [];
	const okOut = await runCommand(
		process.execPath,
		[
			"-e",
			[
				'process.stderr.write(\'delta-progress: {"type":"step","step":1,"maxSteps":3,"wrappingUp":false}\\n\');',
				'process.stderr.write("delta-progress: {not-json}\\n");',
				'process.stderr.write("nonfatal diagnostic\\n");',
				'process.stderr.write(\'delta-progress: {"type":"tool","step":1,"maxSteps":3,"tool":"run_python","target":"a.py"}\');',
				'process.stdout.write("  {\\"ok\\":true}\\n");',
			].join(""),
		],
		undefined,
		(ev) => events.push(ev),
	);
	assert.equal(okOut, '{"ok":true}');
	assert.deepEqual(events, [
		{ type: "step", step: 1, maxSteps: 3, wrappingUp: false },
		{ type: "tool", step: 1, maxSteps: 3, tool: "run_python", target: "a.py" },
	]);

	const failEvents = [];
	await assert.rejects(
		runCommand(
			process.execPath,
			[
				"-e",
				[
					'process.stderr.write(\'delta-progress: {"type":"step","step":1}\\n\');',
					'process.stderr.write("Stopped: AUTH_FAILED\\n");',
					"process.exit(1);",
				].join(""),
			],
			undefined,
			(ev) => failEvents.push(ev),
		),
		(err) => {
			assert.equal(err.message, "Stopped: AUTH_FAILED");
			assert.doesNotMatch(err.message, /delta-progress/);
			return true;
		},
	);
	assert.deepEqual(failEvents, [{ type: "step", step: 1 }]);
});
