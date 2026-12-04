import assert from "node:assert/strict";
import { chmod, link, mkdir, mkdtemp, readFile, rm, stat, symlink, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { test } from "node:test";
import { CodexCredentialStore } from "../credential-store.mjs";

const PROVIDER = "openai-codex";
const fixture = { type: "oauth", access: "test-access", refresh: "test-refresh", expires: 1, accountId: "test-account" };

async function scratch(t) {
	const root = await mkdtemp(join(import.meta.dirname, "../.test-scratch-"));
	t.after(() => rm(root, { recursive: true, force: true }));
	const directory = join(root, ".oauth");
	return { root, directory, file: join(directory, "auth.json"), store: new CodexCredentialStore(directory) };
}

test("missing auth does not create a directory; credentials are owner-only", async (t) => {
	const { directory, file, store } = await scratch(t);
	assert.equal(await store.read(PROVIDER), undefined);
	await assert.rejects(stat(directory), { code: "ENOENT" });
	await store.modify(PROVIDER, async () => fixture);
	assert.equal((await stat(directory)).mode & 0o777, 0o700);
	assert.equal((await stat(file)).mode & 0o777, 0o600);
	assert.deepEqual(await store.read(PROVIDER), fixture);
	assert.deepEqual(await store.list(), [{ providerId: PROVIDER, type: "oauth" }]);
	await store.delete(PROVIDER);
	assert.deepEqual(await store.list(), []);
});

test("other provider credentials, hardlinks, and broad permissions are rejected", async (t) => {
	const { root, directory, file, store } = await scratch(t);
	await mkdir(directory, { mode: 0o700 });
	await writeFile(file, JSON.stringify({ [PROVIDER]: fixture }), { mode: 0o600 });
	await assert.rejects(store.read(PROVIDER), { code: "STORE" });
	await writeFile(file, JSON.stringify({ type: "api_key", key: "test-key" }));
	await assert.rejects(store.read(PROVIDER), { code: "STORE" });
	await writeFile(file, JSON.stringify(fixture));
	await chmod(file, 0o644);
	await assert.rejects(store.read(PROVIDER), { code: "STORE" });
	await chmod(file, 0o600);
	await link(file, join(root, "hardlink.json"));
	await assert.rejects(store.read(PROVIDER), { code: "STORE" });
	await assert.rejects(store.read("openai"), { code: "STORE" });
});

test("the store never traverses symlinks into a different credential store", async (t) => {
	const { root, directory, file, store } = await scratch(t);
	const outside = join(root, "other");
	const outsideFile = join(outside, "auth.json");
	const data = JSON.stringify(fixture);
	await mkdir(outside, { mode: 0o700 });
	await writeFile(outsideFile, data, { mode: 0o600 });
	await symlink(outside, directory);
	await assert.rejects(store.read(PROVIDER), { code: "STORE" });
	await assert.rejects(store.modify(PROVIDER, async () => fixture), { code: "STORE" });
	await rm(directory);
	await mkdir(directory, { mode: 0o700 });
	await symlink(outsideFile, file);
	await assert.rejects(store.read(PROVIDER), { code: "STORE" });
	await assert.rejects(store.modify(PROVIDER, async () => fixture), { code: "STORE" });
	assert.equal(await readFile(outsideFile, "utf8"), data);
});

test("contending refreshes see prior writes and can abort during the lock wait", async (t) => {
	const { store, directory } = await scratch(t);
	const other = new CodexCredentialStore(directory);
	await store.modify(PROVIDER, async () => fixture);
	const entered = Promise.withResolvers();
	const release = Promise.withResolvers();
	const rotated = { ...fixture, expires: 10, refresh: "test-rotated" };
	const first = store.modify(PROVIDER, async (current) => {
		assert.deepEqual(current, fixture);
		entered.resolve();
		await release.promise;
		return rotated;
	});
	await entered.promise;
	try {
		await assert.rejects(other.modify(PROVIDER, () => assert.fail("lock acquired"), { signal: AbortSignal.timeout(10) }), { name: "AbortError" });
	} finally {
		release.resolve();
		await first;
	}
	const seen = await other.modify(PROVIDER, async (current) => {
		assert.deepEqual(current, rotated);
		return undefined;
	});
	assert.deepEqual(seen, rotated);
});
