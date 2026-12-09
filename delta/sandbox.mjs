// Kernel-enforced bubblewrap sandbox for running worker Python scripts offline.

import { execFileSync, spawn, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync, lstatSync, mkdirSync, readFileSync, realpathSync } from "node:fs";
import { isAbsolute, join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import { BridgeError } from "./bridge/protocol.mjs";

const RUNNER_PATH = fileURLToPath(new URL("./sandbox_runner.py", import.meta.url));
const STREAM_LIMIT = 32 * 1024;
const COMBINED_KILL_LIMIT = 256 * 1024;

let cachedUserSite;
let cachedBwrap;

function sandboxUnavailable(message) {
	const error = new BridgeError("SANDBOX_UNAVAILABLE");
	error.cause = message;
	return error;
}

function findBwrap() {
	if (cachedBwrap !== undefined) return cachedBwrap;
	if (existsSync("/usr/bin/bwrap")) {
		cachedBwrap = "/usr/bin/bwrap";
		return cachedBwrap;
	}
	try {
		const found = execFileSync("which", ["bwrap"], { encoding: "utf8", timeout: 2000 }).trim();
		cachedBwrap = found || null;
	} catch {
		cachedBwrap = null;
	}
	return cachedBwrap;
}

function findUserSite() {
	if (cachedUserSite !== undefined) return cachedUserSite;
	try {
		const site = execFileSync("/usr/bin/python3", ["-c", "import site; print(site.getusersitepackages())"], {
			encoding: "utf8",
			timeout: 3000,
		}).trim();
		cachedUserSite = site && existsSync(site) ? site : null;
	} catch {
		cachedUserSite = null;
	}
	return cachedUserSite;
}

function baseBwrapArgs() {
	const args = [
		"--unshare-all",
		"--die-with-parent",
		"--new-session",
		"--clearenv",
		"--setenv", "PATH", "/usr/bin:/bin",
		"--setenv", "HOME", "/work",
		"--setenv", "TMPDIR", "/work/.tmp",
		"--setenv", "PYTHONDONTWRITEBYTECODE", "1",
		"--setenv", "PYTHONHASHSEED", "0",
		"--ro-bind", "/usr", "/usr",
		"--ro-bind-try", "/lib", "/lib",
		"--ro-bind-try", "/lib64", "/lib64",
		"--ro-bind-try", "/bin", "/bin",
		"--ro-bind-try", "/etc/alternatives", "/etc/alternatives",
		"--ro-bind-try", "/etc/ld.so.cache", "/etc/ld.so.cache",
	];
	const userSite = findUserSite();
	if (userSite) args.push("--ro-bind", userSite, "/opt/py-site");
	args.push("--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp");
	return args;
}

/** Verify bubblewrap and user namespaces work before starting a coding worker. */
export function checkSandbox() {
	const bwrap = findBwrap();
	if (!bwrap) throw sandboxUnavailable("bwrap binary not found.");
	const probe = spawnSync(
		bwrap,
		[...baseBwrapArgs(), "--", "/usr/bin/python3", "-I", "-B", "-c", "pass"],
		{ encoding: "utf8", timeout: 5000 },
	);
	if (probe.error || probe.status !== 0) {
		throw sandboxUnavailable(`bwrap probe failed: ${(probe.stderr || probe.error?.message || "unknown").trim()}`);
	}
}

function normalizeScriptPath(workDir, relPath) {
	if (typeof relPath !== "string" || !relPath || relPath.includes("\0") || isAbsolute(relPath)) {
		throw new Error("Invalid relative Python script path.");
	}
	const clean = relPath.replace(/^\/+/, "");
	const workReal = realpathSync(workDir);
	const target = join(workReal, clean);
	if (lstatSync(target).isSymbolicLink()) {
		throw new Error("Python script cannot be a symlink.");
	}
	const targetReal = realpathSync(target);
	const rel = relative(workReal, targetReal);
	if (!rel || rel.startsWith("..") || isAbsolute(rel) || !lstatSync(targetReal).isFile()) {
		throw new Error("Python script must be a regular file inside work/.");
	}
	return { rel: rel.replaceAll("\\", "/"), bytes: readFileSync(targetReal) };
}

/** Run one Python script inside an offline bubblewrap sandbox with bounded CPU, RAM, and wall time. */
export async function runPythonInSandbox({
	workDir,
	relPath,
	archiveDir = null,
	peerDir = null,
	timeoutMs = 30_000,
	cpuSeconds = 25,
	memBytes = 1 << 30,
	maxFileBytes = 4 << 20,
	signal,
}) {
	signal?.throwIfAborted();
	const bwrap = findBwrap();
	if (!bwrap) throw sandboxUnavailable("bwrap binary not found.");

	const { rel, bytes } = normalizeScriptPath(workDir, relPath);
	const sha256 = createHash("sha256").update(bytes).digest("hex");
	mkdirSync(join(workDir, ".tmp"), { recursive: true, mode: 0o700 });

	const args = [
		...baseBwrapArgs(),
		"--ro-bind", RUNNER_PATH, "/opt/runner.py",
	];
	if (archiveDir && existsSync(archiveDir)) {
		args.push("--ro-bind", archiveDir, "/archive");
	}
	if (peerDir && existsSync(peerDir)) {
		args.push("--ro-bind", peerDir, "/peers");
	}
	args.push(
		"--bind", workDir, "/work",
		"--chdir", "/work",
		"--",
		"/usr/bin/python3", "-I", "-B", "/opt/runner.py",
		rel, String(cpuSeconds), String(memBytes), String(maxFileBytes),
	);

	const started = Date.now();
	return await new Promise((resolve, reject) => {
		const child = spawn(bwrap, args, {
			stdio: ["ignore", "pipe", "pipe"],
			env: {},
		});

		const stdoutChunks = [];
		const stderrChunks = [];
		let stdoutBytes = 0;
		let stderrBytes = 0;
		let totalBytes = 0;
		let stdoutTruncated = false;
		let stderrTruncated = false;
		let timedOut = false;
		let outputOverflow = false;
		let settled = false;

		const killChild = () => {
			if (!child.killed) {
				try {
					child.kill("SIGKILL");
				} catch {
					// Ignore race if child already exited.
				}
			}
		};

		const onAbort = () => {
			timedOut = true;
			killChild();
		};
		signal?.addEventListener("abort", onAbort, { once: true });

		const timer = setTimeout(() => {
			timedOut = true;
			killChild();
		}, Math.max(1, timeoutMs));

		const capture = (chunk, targetChunks, getLen, setLen, setTrunc) => {
			totalBytes += chunk.length;
			if (totalBytes > COMBINED_KILL_LIMIT) {
				outputOverflow = true;
				killChild();
			}
			const current = getLen();
			if (current >= STREAM_LIMIT) {
				setTrunc();
				return;
			}
			const remaining = STREAM_LIMIT - current;
			if (chunk.length > remaining) {
				targetChunks.push(chunk.subarray(0, remaining));
				setLen(STREAM_LIMIT);
				setTrunc();
			} else {
				targetChunks.push(chunk);
				setLen(current + chunk.length);
			}
		};

		child.stdout.on("data", (chunk) =>
			capture(chunk, stdoutChunks, () => stdoutBytes, (n) => { stdoutBytes = n; }, () => { stdoutTruncated = true; }));
		child.stderr.on("data", (chunk) =>
			capture(chunk, stderrChunks, () => stderrBytes, (n) => { stderrBytes = n; }, () => { stderrTruncated = true; }));

		child.once("error", (err) => {
			if (settled) return;
			settled = true;
			clearTimeout(timer);
			signal?.removeEventListener("abort", onAbort);
			reject(sandboxUnavailable(`Failed to launch bwrap: ${err.message}`));
		});

		child.once("close", (code, sig) => {
			if (settled) return;
			settled = true;
			clearTimeout(timer);
			signal?.removeEventListener("abort", onAbort);
			if (sig === "SIGXCPU") timedOut = true;
			const stdout = Buffer.concat(stdoutChunks).toString("utf8");
			let stderr = Buffer.concat(stderrChunks).toString("utf8");
			if (code !== 0 && /^bwrap:/m.test(stderr)) {
				reject(sandboxUnavailable(`bwrap sandbox failed: ${stderr.trim()}`));
				return;
			}
			if (outputOverflow) {
				stderr += (stderr ? "\n" : "") + "[killed: combined stdout/stderr exceeded 256 KiB]";
			}
			if (signal?.aborted) {
				reject(signal.reason instanceof Error ? signal.reason : new Error("Sandbox aborted."));
				return;
			}
			resolve({
				path: `work/${rel}`,
				sha256,
				exit_code: code ?? -1,
				timed_out: timedOut,
				duration_ms: Date.now() - started,
				stdout,
				stderr,
				stdout_truncated: stdoutTruncated,
				stderr_truncated: stderrTruncated,
			});
		});
	});
}
