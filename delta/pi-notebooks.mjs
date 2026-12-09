// Expose Delta's existing CLI through Pi's native command, tool and status APIs.
import { Type } from "typebox";
import { randomUUID } from "node:crypto";
import { execFile } from "node:child_process";
import { readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { basename, join } from "node:path";
import { fileURLToPath } from "node:url";

const launcher = fileURLToPath(new URL("../delta-math", import.meta.url));
const clean = (value) => String(value).replace(/[\x00-\x09\x0b-\x1f\x7f-\x9f]/g, " ");
const validName = /^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$/;

// Wait for the child to exit even after an interrupt, so SQLite can release its writer lock.
function cli(args, signal) {
	signal?.throwIfAborted();
	return new Promise((resolve, reject) => {
		const child = execFile(launcher, args, { maxBuffer: 4 * 1024 * 1024 }, (error, stdout, stderr) => {
			signal?.removeEventListener("abort", interrupt);
			if (error) reject(new Error(clean(stderr.trim() || (signal?.aborted ? "Interrupted." : "Delta command failed."))));
			else resolve(stdout.trim());
		});
		const interrupt = () => child.kill("SIGINT");
		signal?.addEventListener("abort", interrupt, { once: true });
	});
}

async function withProblemFile(problem, action) {
	const dir = await mkdtemp(join(tmpdir(), "delta-question-"));
	try {
		const path = join(dir, "question.txt");
		await writeFile(path, problem, { mode: 0o600 });
		return await action(path);
	} finally { await rm(dir, { recursive: true, force: true }); }
}

export function notebooks(pi, publishSettings, { marker = new URL("../.delta/pi/swarm-enabled", import.meta.url), runCli = cli } = {}) {
	const createNotebook = (name, mode, problem, calls, schubertArchive) =>
		withProblemFile(problem, path =>
			runCli([
				"init", name, "--mode", mode, "--problem", path,
				...(calls ? ["--calls", calls] : []),
				...(schubertArchive ? ["--schubert-archive", schubertArchive] : []),
			]));
	let mode;
	let goal;
	let setting;
	let archivePath;
	function modeStatus(ctx) {
		setting.currentValue = mode;
		const archiveLabel = archivePath ? ` · archive:${clean(basename(archivePath))}` : "";
		if (mode === "Goal swarm") {
			if (goal) {
				const title = clean(goal.problem).replace(/\s+/g, " ").slice(0, 70);
				const goalArchive = goal.schubert_archive ? ` · archive:${clean(basename(goal.schubert_archive))}` : "";
				ctx.ui.setStatus("delta-mode", `${mode} · ${title}${goalArchive} · /settings`);
			} else {
				ctx.ui.setStatus("delta-mode", `${mode} · enter an objective${archiveLabel} · /settings`);
			}
		} else if (mode === "Swarm") {
			ctx.ui.setStatus("delta-mode", `${mode}${archiveLabel} · /settings`);
		} else {
			ctx.ui.setStatus("delta-mode", `${mode} · /settings`);
		}
	}
	function setMode(value, ctx) {
		const temp = new URL(marker.href + "." + randomUUID());
		try {
			if (value === "Chat") rmSync(marker, { force: true });
			else {
				// An empty marker is the original one-question swarm preference.
				writeFileSync(temp, value === "Swarm" ? "" : value, { mode: 0o600 });
				renameSync(temp, marker);
			}
			mode = value;
		} catch (error) {
			ctx.ui.notify("Could not save research mode: " + clean(error.message), "error");
		} finally { rmSync(temp, { force: true }); }
		modeStatus(ctx);
	}
	const list = async (signal) => JSON.parse(await runCli(["list", "--problems"], signal));
	const overview = async (name, signal) => {
		if (!validName.test(name)) throw new Error("Enter a valid notebook name.");
		return JSON.parse(await runCli(["show", name, "--overview"], signal));
	};
	const status = (ctx, n) => ctx.ui.setStatus("delta", n
		? clean(`Delta · ${n.session} · ${n.mode} · ${n.used}/${n.calls} calls`) : undefined);
	pi.on("session_start", async (_event, ctx) => {
		try {
			mode = readFileSync(marker, "utf8") === "Goal swarm" ? "Goal swarm" : "Swarm";
		} catch (error) {
			if (error.code !== "ENOENT") throw error;
			mode = "Chat";
		}
		setting = {
			id: "delta-research-mode",
			label: "Research mode",
			description: "Chat normally, start a swarm per question, or keep one goal across messages.",
			currentValue: mode,
			values: ["Chat", "Swarm", "Goal swarm"],
			onChange: value => setMode(value, ctx),
		};
		publishSettings([setting]);
		goal = JSON.parse(await runCli(["goal"]));
		const savedArchive = JSON.parse(await runCli(["archive"]));
		if (savedArchive?.warning) {
			archivePath = undefined;
			ctx.ui.notify(clean(savedArchive.warning), "warning");
		} else {
			archivePath = savedArchive?.path;
		}
		modeStatus(ctx);
		status(ctx);
	});
	pi.registerTool({
		name: "delta_list", label: "Delta notebooks", description: "List saved problem names and previews, 20 per page.",
		parameters: Type.Object({ offset: Type.Optional(Type.Integer({ minimum: 0 })) }),
		async execute(_id, { offset = 0 }, signal) {
			const rows = await list(signal);
			return { content: [{ type: "text", text: JSON.stringify({ total: rows.length, notebooks: rows.slice(offset, offset + 20) }) }], details: {} };
		},
	});
	pi.registerTool({
		name: "delta_show", label: "Inspect Delta notebook", description: "Read one saved problem, mode, budget, recent notes and follow-up questions.",
		parameters: Type.Object({ name: Type.String({ pattern: validName.source }) }),
		async execute(_id, { name }, signal) {
			return { content: [{ type: "text", text: JSON.stringify(await overview(name, signal)) }], details: {} };
		},
	});

	function command(name, description, handler) {
		pi.registerCommand(name, { description, async handler(args, ctx) {
			try { await handler(args.trim(), ctx); }
			catch (error) { ctx.ui.notify(clean(error.message), "error"); }
		} });
	}

	async function inspect(name, ctx) {
		const n = await overview(name);
		status(ctx, n);
		ctx.ui.notify(clean([n.session + " · " + n.problem, ...n.notes.map(a => `#${a.id} ${a.state}: ${a.text}\n${a.argument}`),
			...n.questions.map(q => `Follow-up (${q.state}): ${q.question}`)].join("\n\n")), "info");
	}

	command("problems", "Browse saved Delta notebooks locally", async (_args, ctx) => {
		const rows = await list();
		if (!rows.length) return ctx.ui.notify("No saved notebooks. Use /delta-new to create one.", "info");
		const choice = await ctx.ui.select("Delta notebooks", rows.map(r => clean(r.name + "  " + r.problem)));
		if (choice) await inspect(choice.split("  ")[0], ctx);
	});
	command("delta-show", "Inspect a notebook: /delta-show NAME", inspect);
	command("delta-new", "Create a budgeted notebook: /delta-new NAME", async (name, ctx) => {
		if (!validName.test(name)) throw new Error("Use /delta-new NAME (letters, digits, underscores or hyphens).");
		const mode = await ctx.ui.select("Research mode", ["swarm", "exchange", "independent", "solo"]);
		if (!mode) return;
		const problem = await ctx.ui.editor("Research question");
		if (!problem?.trim()) return;
		const calls = await ctx.ui.input("Research call budget (1–512, leave empty for checkout default)");
		if (calls === undefined) return;
		if (calls && !/^\d+$/.test(calls)) throw new Error("Enter an integer call budget.");
		await createNotebook(name, mode, problem, calls, archivePath);
		await inspect(name, ctx);
	});

	let running;
	pi.on("session_shutdown", async () => {
		if (running) {
			running.controller.abort();
			await running.done;
		}
	});
	function startRun(name, ctx, problem, goalTurn = false) {
		if (running) throw new Error("A research run is active in this chat.");
		const controller = new AbortController();
		const done = (async () => {
			let followUp;
			if (goalTurn) {
				if (goal) {
					followUp = problem;
				} else {
					goal = JSON.parse(await withProblemFile(problem, path =>
						runCli(["goal", "--start", path, ...(archivePath ? ["--schubert-archive", archivePath] : [])])));
					modeStatus(ctx);
				}
				name = goal.session;
			} else if (problem) {
				await createNotebook(name, "swarm", problem, undefined, archivePath);
			}
			const n = await overview(name, controller.signal);
			ctx.ui.setStatus("delta", clean(`Running ${name} · ${n.mode} · /delta-stop`));
			try {
				const args = ["run", name];
				if (goalTurn) args.push("--goal-turn");
				if (followUp) await withProblemFile(followUp, path => runCli([...args, "--follow-up", path], controller.signal));
				else await runCli(args, controller.signal);
			} finally {
				await inspect(name, ctx);
			}
		})().catch(error => ctx.ui.notify(clean(error.message), "error")).finally(() => { running = undefined; });
		running = { controller, done };
	}

	pi.on("input", (event, ctx) => {
		const problem = event.text.trim();
		if (mode === "Chat" || event.source !== "interactive" || problem.startsWith("/") || problem.startsWith("!")) {
			return { action: "continue" };
		}
		if (event.images?.length) {
			ctx.ui.notify("Swarm accepts text. Select Chat in /settings to send an image in chat.", "warning");
		} else if (running) {
			ctx.ui.notify("A swarm is running. Wait for its notes or use /delta-stop.", "warning");
		} else if (problem && mode === "Goal swarm") {
			startRun(undefined, ctx, problem, true);
		} else if (problem) {
			startRun("swarm-" + randomUUID().slice(0, 8), ctx, problem);
		}
		return { action: "handled" };
	});
	command("swarm", "Toggle swarm mode, or investigate one question with /swarm QUESTION", (problem, ctx) => {
		if (!problem) return setMode(mode === "Swarm" ? "Chat" : "Swarm", ctx);
		startRun("swarm-" + randomUUID().slice(0, 8), ctx, problem);
	});
	command("goal", "Show the active goal, start one with /goal OBJECTIVE, or detach it with /goal clear", async (text, ctx) => {
		if (running) throw new Error("Wait for this run or use /delta-stop.");
		goal = JSON.parse(await runCli(text === "clear" ? ["goal", "--clear"] : ["goal"]));
		modeStatus(ctx);
		if (!text || text === "clear") {
			ctx.ui.notify(goal ? clean(goal.session + " · " + goal.problem) : "No active goal. Use /goal OBJECTIVE.", "info");
			return;
		}
		if (goal) throw new Error("A goal is already active. Select Goal swarm to continue it, or use /goal clear.");
		setMode("Goal swarm", ctx);
		if (mode === "Goal swarm") startRun(undefined, ctx, text, true);
	});
	command("delta-archive", "Show, attach or clear the Schubert archive for new swarm runs: /delta-archive [PATH|clear]", async (text, ctx) => {
		if (!text) {
			const saved = JSON.parse(await runCli(["archive"]));
			if (saved?.warning) {
				archivePath = undefined;
				modeStatus(ctx);
				ctx.ui.notify(clean(saved.warning), "warning");
			} else {
				archivePath = saved?.path;
				modeStatus(ctx);
				ctx.ui.notify(
					archivePath
						? clean(`Schubert archive for new swarm runs: ${archivePath}`)
						: "No Schubert archive attached. Use /delta-archive PATH.",
					"info",
				);
			}
			return;
		}
		if (running) throw new Error("Wait for this run or use /delta-stop.");
		if (text === "clear") {
			await runCli(["archive", "--clear"]);
			archivePath = undefined;
			modeStatus(ctx);
			ctx.ui.notify("Detached Schubert archive for new swarm runs.", "info");
			return;
		}
		const saved = JSON.parse(await runCli(["archive", "--set", text]));
		archivePath = saved.path;
		modeStatus(ctx);
		ctx.ui.notify(
			clean(`Attached Schubert archive for new swarm runs: ${archivePath}${goal ? " (the active goal keeps its existing archive)" : ""}`),
			"info",
		);
	});
	command("delta-run", "Start or resume research: /delta-run NAME", (name, ctx) => startRun(name, ctx));
	command("delta-stop", "Interrupt this chat's active research run", async (_args, ctx) => {
		if (running) running.controller.abort();
		else ctx.ui.notify("No research run is active in this chat.", "info");
	});
	command("delta-extend", "Add research calls: /delta-extend NAME N", async (args, ctx) => {
		const [name, calls, extra] = args.split(/\s+/);
		if (!validName.test(name) || !/^\d+$/.test(calls) || extra) throw new Error("Use /delta-extend NAME N.");
		ctx.ui.notify(await runCli(["extend", name, calls]), "info");
		status(ctx, await overview(name));
	});
}
