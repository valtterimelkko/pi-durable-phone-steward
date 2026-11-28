/** The primary state directory and SQLite files are private to the service account. */
import { chmodSync, mkdirSync, statSync, writeFileSync } from "node:fs";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { prepareStateDir, protectStateDb } from "../src/state-permissions.ts";

let dir: string;
beforeEach(async () => {
	dir = await mkdtemp(join(tmpdir(), "ps-state-permissions-"));
});
afterEach(async () => {
	await rm(dir, { recursive: true, force: true });
});

function mode(path: string): number {
	return statSync(path).mode & 0o777;
}

describe("prepareStateDir", () => {
	it("creates the state directory private to the service account", () => {
		const state = join(dir, "created", "state");
		prepareStateDir(state);
		expect(mode(state)).toBe(0o700);
	});

	it("repairs an existing state directory left permissive by an older install", () => {
		const state = join(dir, "state");
		mkdirSync(state, { mode: 0o755 });
		chmodSync(state, 0o755);
		prepareStateDir(state);
		expect(mode(state)).toBe(0o700);
	});
});

describe("protectStateDb", () => {
	it("tightens steward.sqlite and its WAL/SHM companions to owner-only files", () => {
		const db = join(dir, "steward.sqlite");
		for (const suffix of ["", "-wal", "-shm"]) {
			writeFileSync(`${db}${suffix}`, "fixture");
			chmodSync(`${db}${suffix}`, 0o644);
		}
		protectStateDb(db);
		expect(mode(db)).toBe(0o600);
		expect(mode(`${db}-wal`)).toBe(0o600);
		expect(mode(`${db}-shm`)).toBe(0o600);
	});

	it("accepts a database whose WAL companions do not exist yet", () => {
		const db = join(dir, "steward.sqlite");
		writeFileSync(db, "fixture");
		chmodSync(db, 0o644);
		protectStateDb(db);
		expect(mode(db)).toBe(0o600);
	});
});
