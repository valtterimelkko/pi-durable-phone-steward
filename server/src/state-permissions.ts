/** Primary-state permissions: the service account's records are never group/world-readable. */
import { chmodSync, existsSync, mkdirSync } from "node:fs";

export function prepareStateDir(stateDir: string): void {
	mkdirSync(stateDir, { recursive: true, mode: 0o700 });
	chmodSync(stateDir, 0o700);
}

export function protectStateDb(dbPath: string): void {
	for (const suffix of ["", "-wal", "-shm"]) {
		const path = `${dbPath}${suffix}`;
		if (existsSync(path)) chmodSync(path, 0o600);
	}
}
