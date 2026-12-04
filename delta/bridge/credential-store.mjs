// Private, single-provider Pi CredentialStore. All writes use an exclusive local lock.

import { randomUUID } from "node:crypto";
import { constants } from "node:fs";
import { lstat, mkdir, open, rename, unlink } from "node:fs/promises";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { BridgeError } from "./protocol.mjs";

const PROVIDER = "openai-codex";
const AUTH_FILE = "auth.json";

export class CodexCredentialStore {
	constructor(directory) {
		this.directory = directory;
	}

	async read(providerId, { signal } = {}) {
		assertProvider(providerId);
		signal?.throwIfAborted();
		try {
			await this.checkDirectory();
			const file = await open(join(this.directory, AUTH_FILE), constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
			try {
				const stat = await file.stat();
				if (!stat.isFile() || stat.nlink !== 1 || !isPrivate(stat, 0o600) || stat.size > 64 * 1024) {
					throw new BridgeError("STORE");
				}
				return validateCredential(JSON.parse(await file.readFile({ encoding: "utf8", signal })));
			} finally {
				await file.close();
			}
		} catch (error) {
			signal?.throwIfAborted();
			if (error.code === "ENOENT") return undefined;
			throw new BridgeError("STORE");
		}
	}

	async list(options) {
		const credential = await this.read(PROVIDER, options);
		return credential ? [{ providerId: PROVIDER, type: "oauth" }] : [];
	}

	async modify(providerId, update, { signal } = {}) {
		assertProvider(providerId);
		return this.withLock(signal, async () => {
			const current = await this.read(providerId, { signal });
			const next = await update(current);
			// Pi may already have rotated the token. Persist it even if the request ended.
			if (next !== undefined) await this.save(validateCredential(next));
			return next ?? current;
		});
	}

	async delete(providerId, { signal } = {}) {
		assertProvider(providerId);
		await this.withLock(signal, async () => {
			await unlink(join(this.directory, AUTH_FILE)).catch((error) => {
				if (error.code !== "ENOENT") throw new BridgeError("STORE");
			});
		});
	}

	async checkDirectory() {
		const stat = await lstat(this.directory);
		if (!stat.isDirectory() || !isPrivate(stat, 0o700)) throw new BridgeError("STORE");
	}

	async withLock(signal, task) {
		signal?.throwIfAborted();
		try {
			await mkdir(this.directory, { mode: 0o700 }).catch((error) => {
				if (error.code !== "EEXIST") throw error;
			});
			await this.checkDirectory();
		} catch {
			throw new BridgeError("STORE");
		}

		const lockPath = join(this.directory, "auth.lock");
		let lock;
		while (!lock) {
			signal?.throwIfAborted();
			try {
				lock = await open(lockPath, "wx", 0o600);
			} catch (error) {
				if (error.code !== "EEXIST") throw new BridgeError("STORE");
				await delay(100, undefined, { signal });
			}
		}
		try {
			signal?.throwIfAborted();
			return await task();
		} finally {
			try {
				await lock.close();
			} finally {
				await unlink(lockPath);
			}
		}
	}

	async save(credential) {
		const temp = join(this.directory, `auth-${randomUUID()}.tmp`);
		try {
			const handle = await open(temp, "wx", 0o600);
			try {
				await handle.writeFile(`${JSON.stringify(credential)}\n`, "utf8");
				await handle.sync();
			} finally {
				await handle.close();
			}
			await rename(temp, join(this.directory, AUTH_FILE));
		} catch {
			await unlink(temp).catch(() => {});
			throw new BridgeError("STORE");
		}
	}
}

function assertProvider(providerId) {
	if (providerId !== PROVIDER) throw new BridgeError("STORE");
}

function isPrivate(stat, mode) {
	return typeof process.getuid === "function" && stat.uid === process.getuid() && (stat.mode & 0o7777) === mode;
}

function validateCredential(value) {
	if (
		value?.type !== "oauth" || typeof value.access !== "string" || !value.access ||
		typeof value.refresh !== "string" || !value.refresh ||
		!Number.isSafeInteger(value.expires) || value.expires < 1 ||
		typeof value.accountId !== "string" || !value.accountId
	) {
		throw new BridgeError("STORE");
	}
	const { type, access, refresh, expires, accountId } = value;
	return { type, access, refresh, expires, accountId };
}
