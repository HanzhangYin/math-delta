import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { checkSandbox, runPythonInSandbox } from "../sandbox.mjs";

function makeScratch(t) {
	const dir = mkdtempSync(join(tmpdir(), "delta-sandbox-test-"));
	t.after(() => rmSync(dir, { recursive: true, force: true }));
	const workDir = join(dir, "work");
	const archiveDir = join(dir, "archive");
	const peerDir = join(dir, "peers");
	mkdirSync(workDir, { recursive: true });
	mkdirSync(archiveDir, { recursive: true });
	mkdirSync(join(peerDir, "attempt-1"), { recursive: true });
	writeFileSync(join(archiveDir, "note.txt"), "archive-fixture\n");
	writeFileSync(join(peerDir, "attempt-1", "seed.txt"), "peer-fixture\n");
	return { workDir, archiveDir, peerDir };
}

test("sandbox runs Python with SymPy and matches script SHA-256", async (t) => {
	checkSandbox();
	const { workDir, archiveDir, peerDir } = makeScratch(t);
	const code = "import sympy\nx = sympy.Symbol('x')\nprint(sympy.expand((x + 1)**3))\n";
	writeFileSync(join(workDir, "poly.py"), code);
	const expectedSha = createHash("sha256").update(code).digest("hex");

	const res = await runPythonInSandbox({ workDir, relPath: "poly.py", archiveDir, peerDir });
	assert.equal(res.exit_code, 0);
	assert.equal(res.timed_out, false);
	assert.equal(res.path, "work/poly.py");
	assert.equal(res.sha256, expectedSha);
	assert.equal(res.stdout.trim(), "x**3 + 3*x**2 + 3*x + 1");
	assert.equal(res.stderr, "");
});

test("sandbox enforces read-only mounts, hidden /home, scrubbed env, and offline network", async (t) => {
	const { workDir, archiveDir, peerDir } = makeScratch(t);
	const prevSecret = process.env.DELTA_SENTINEL_SECRET;
	process.env.DELTA_SENTINEL_SECRET = "must-not-leak";
	t.after(() => {
		if (prevSecret === undefined) delete process.env.DELTA_SENTINEL_SECRET;
		else process.env.DELTA_SENTINEL_SECRET = prevSecret;
	});

	const script = [
		"import os, socket",
		"assert open('/archive/note.txt').read().strip() == 'archive-fixture'",
		"assert open('/peers/attempt-1/seed.txt').read().strip() == 'peer-fixture'",
		"assert not os.path.exists('/home')",
		"assert 'DELTA_SENTINEL_SECRET' not in os.environ",
		"for p in ('/archive/pwn.txt', '/peers/pwn.txt'):",
		"    try:",
		"        open(p, 'w').write('x')",
		"        raise AssertionError(f'unexpected write to {p}')",
		"    except OSError:",
		"        pass",
		"try:",
		"    s = socket.create_connection(('1.1.1.1', 80), timeout=1)",
		"    s.close()",
		"    raise AssertionError('network unexpectedly reachable')",
		"except OSError:",
		"    pass",
		"open('/work/out.txt', 'w').write('ok\\n')",
		"print('ISOLATION_OK')",
	].join("\n");
	writeFileSync(join(workDir, "check.py"), script);

	const res = await runPythonInSandbox({ workDir, relPath: "check.py", archiveDir, peerDir });
	assert.equal(res.exit_code, 0, res.stderr);
	assert.equal(res.stdout.trim(), "ISOLATION_OK");
	assert.equal(readFileSync(join(workDir, "out.txt"), "utf8"), "ok\n");
});

test("sandbox enforces wall timeout, memory limit, and stream truncation", async (t) => {
	const { workDir } = makeScratch(t);

	writeFileSync(join(workDir, "spin.py"), "while True:\n    pass\n");
	const timed = await runPythonInSandbox({ workDir, relPath: "spin.py", timeoutMs: 250, cpuSeconds: 2 });
	assert.equal(timed.timed_out, true);
	assert.notEqual(timed.exit_code, 0);

	writeFileSync(join(workDir, "oom.py"), "buf = bytearray(256 * 1024 * 1024)\nprint(len(buf))\n");
	const oom = await runPythonInSandbox({ workDir, relPath: "oom.py", memBytes: 64 * 1024 * 1024, timeoutMs: 5000 });
	assert.notEqual(oom.exit_code, 0);

	writeFileSync(join(workDir, "noisy.py"), "print('A' * 40000)\n");
	const noisy = await runPythonInSandbox({ workDir, relPath: "noisy.py", timeoutMs: 5000 });
	assert.equal(noisy.exit_code, 0);
	assert.equal(noisy.stdout_truncated, true);
	assert.ok(Buffer.byteLength(noisy.stdout, "utf8") <= 32 * 1024);
});
