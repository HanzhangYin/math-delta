// Interactive Delta workspace built on the same scrollback renderer and editor as Pi.
import { execFile } from "node:child_process";
import { randomUUID } from "node:crypto";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import {
	CombinedAutocompleteProvider, Container, Editor, Loader, matchesKey, ProcessTerminal,
	SelectList, Spacer, Text, TuiMainScreen,
} from "../packages/tui/dist/index.js";

const launcher = fileURLToPath(new URL("../delta-math", import.meta.url));
const paint = (code) => (text) => `\x1b[${code}m${text}\x1b[0m`;
const accent = paint(36), muted = paint(90), bold = paint(1);
const safe = (value) => String(value).replace(/[\x00-\x09\x0b-\x1f\x7f-\x9f]/g, " ");
const selectTheme = { selectedPrefix: accent, selectedText: bold, description: muted, scrollInfo: muted, noMatch: muted };
const commands = [
	["new", "Start a new question, optionally with a session name"], ["resume", "Open a saved notebook"],
	["mode", "Choose the research mode for a new question"], ["budget", "Set the call budget for a new question"],
	["problems", "Browse saved problems and see connected sources"], ["run", "Run the current session"], ["show", "Inspect recent notes and follow-ups"],
	["extend", "Add calls to the current session"], ["help", "Show commands"], ["quit", "Leave Delta"],
].map(([name, description]) => ({ name, description }));

const ui = new TuiMainScreen(new ProcessTerminal());
const transcript = new Container(), controls = new Container(), footer = new Text("", 1, 0);
const editor = new Editor(ui, { borderColor: accent, selectList: selectTheme }, { paddingX: 1 });
editor.setAutocompleteProvider(new CombinedAutocompleteProvider(commands, process.cwd()));
let session, draftName, draftMode = "exchange", draftCalls, defaults, child, busy = false, picking = false;

function cli(args) {
	return new Promise((resolve, reject) => {
		child = execFile(launcher, args, { maxBuffer: 4 * 1024 * 1024 }, (error, stdout, stderr) => {
			child = undefined;
			if (error) reject(new Error(stderr.trim() || error.message));
			else resolve(stdout.trim());
		});
	});
}

function line(text) {
	transcript.addChild(new Text(text, 1, 0));
	ui.requestRender();
}

function focusEditor() {
	picking = false;
	controls.clear();
	controls.addChild(editor);
	ui.setFocus(editor);
	const cfg = session || defaults;
	const budget = session ? `${session.used}/${session.calls} calls` : `${draftCalls ?? defaults.calls} calls available`;
	footer.setText(muted(safe(`${session?.session || draftName || "New question"} · ${session?.mode || draftMode} · ${budget}   ${cfg.model} (${cfg.effort})`)));
	ui.requestRender();
}

function choose(title, items, select) {
	const menu = new SelectList(items, 10, selectTheme);
	picking = true;
	controls.clear();
	controls.addChild(new Text(bold(title) + muted("   ↑↓ select · Enter choose · Esc cancel"), 1, 0));
	controls.addChild(menu);
	ui.setFocus(menu);
	menu.onCancel = focusEditor;
	menu.onSelect = (item) => { focusEditor(); void perform(() => select(item.value)); };
	ui.requestRender();
}

async function display(name) {
	session = JSON.parse(await cli(["show", name, "--overview"]));
	transcript.clear();
	line(bold("You") + "\n" + safe(session.problem));
	for (const note of session.notes) {
		line("\n" + accent(`Delta · lane ${note.lane} · #${note.id} · ${note.state}`) +
			"\n" + safe(note.text) + (note.argument ? "\n" + safe(note.argument) : "") +
			(note.checks.length ? muted("\nRecorded checks: " + safe(note.checks.join(", "))) : ""));
	}
	for (const q of session.questions) line(muted(`Follow-up #${q.origin} (${q.state}) `) + safe(q.question));
	if (!session.used) line(muted("\nReady. Type /run to start this investigation."));
}

async function browseProblems() {
	const problems = JSON.parse(await cli(["list", "--problems"]));
	line(accent("Delta") + "\n" + safe(`This checkout has ${problems.length} saved research notebook${problems.length === 1 ? "" : "s"}.`));
	if (session) {
		line(safe(`Sources for ${session.session}: ${[...(session.sources || []), session.schubert_archive].filter(Boolean).join(", ") || "none attached"}.`));
	} else {
		line(muted("Open a notebook to inspect its question. References and archives are attached per session."));
	}
	if (problems.length) {
		choose("Saved problems", problems.map(p => ({ value: p.name, label: safe(p.name), description: safe(p.problem) })), display);
	}
}

async function submit(value) {
	const [cmd, arg, ...extra] = value.split(/\s+/);
	const question = value.trim().toLowerCase().replace(/[?.!]+$/, "").replace(/\s+/g, " ");
	if (/^(?:(?:what|which) (?:research )?(?:problems|questions|notebooks|sessions) (?:can (?:you|i) (?:access|open|see)|are (?:available|saved)(?: here)?)|(?:list|show)(?: me)? (?:the |my )?(?:available |saved )?(?:problems|notebooks|sessions))$/.test(question)) {
		return browseProblems();
	}
	if (!value.startsWith("/")) {
		if (session) { line(muted("Use /new before entering another research question. Press ↑ to recall your text.")); return; }
		const name = draftName || "research-" + randomUUID().slice(0, 8);
		const dir = await mkdtemp(join(tmpdir(), "delta-question-"));
		try {
			const path = join(dir, "question.txt");
			await writeFile(path, value, { mode: 0o600 });
			const args = ["init", name, "--problem", path, "--mode", draftMode];
			if (draftCalls) args.push("--calls", draftCalls);
			await cli(args);
		} catch (error) {
			editor.setText(value);
			throw error;
		} finally { await rm(dir, { recursive: true, force: true }); }
		await display(name);
		return;
	}
	if (extra.length) throw new Error("Use /help to see available commands.");
	switch (cmd) {
		case "/quit": close(); return;
		case "/help": line(commands.map(c => accent("/" + c.name) + "  " + c.description).join("\n")); return;
		case "/new":
			if (arg && !/^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$/.test(arg)) throw new Error("Use a session name of 1–64 letters, digits, underscores or hyphens.");
			session = undefined; draftName = arg; transcript.clear(); line(muted("Enter a research question.")); return;
		case "/mode":
			if (session) throw new Error("Choose /new to set a new session’s mode.");
			choose("Research mode", ["solo","independent","exchange","swarm"].map(value => ({ value, label: value })), value => { draftMode = value; }); return;
		case "/budget":
			if (session) throw new Error("Use /extend N to add calls to this session.");
			if (!/^\d+$/.test(arg || "") || +arg < 1 || +arg > 512) throw new Error("Use /budget N with 1–512 calls.");
			draftCalls = arg; return;
		case "/problems": return browseProblems();
		case "/resume": return arg ? display(arg) : browseProblems();
		case "/extend": case "/run": case "/show":
			if (!session) throw new Error("Enter a question or use /resume to open a session.");
			if (cmd === "/extend") await cli(["extend", session.session, arg || ""]);
			if (cmd === "/run") {
				controls.clear();
				const loader = new Loader(ui, accent, muted, "Investigating…  Ctrl+C interrupts");
				controls.addChild(loader);
				try { await cli(["run", session.session]); }
				catch (error) { await display(session.session); throw error; }
				finally { loader.stop(); }
			}
			await display(session.session); return;
		default: throw new Error("Unknown command. Type /help.");
	}
}

async function perform(fn) {
	if (busy) return;
	busy = true;
	try { await fn(); }
	catch (error) { line(paint(31)(safe(error.message))); }
	finally { busy = false; if (!picking) focusEditor(); }
}

function close() {
	child?.kill("SIGINT");
	ui.stop();
	process.exit(0);
}
defaults = JSON.parse((await cli(["config"])).split("\n").slice(1).join("\n"));
ui.addChild(new Text(bold("Delta") + muted("  mathematical discovery notebook"), 1, 1));
ui.addChild(transcript);
ui.addChild(new Spacer(1));
ui.addChild(controls);
ui.addChild(footer);
line(muted("Enter a research question · /problems browse notebooks · /mode choose mode · /help"));
editor.onSubmit = value => { if (value) { editor.addToHistory(value); void perform(() => submit(value)); } };
ui.addInputListener(data => {
	if (matchesKey(data, "ctrl+c")) {
		if (busy) child?.kill("SIGINT");
		else if (picking) focusEditor();
		else if (editor.getText()) editor.setText("");
		else close();
		ui.requestRender();
		return { consume: true };
	}
	if (busy) return { consume: true };
	if (matchesKey(data, "ctrl+d") && !editor.getText() && !picking) close();
});
process.once("SIGTERM", close);
process.once("SIGHUP", close);
focusEditor();
ui.start();
