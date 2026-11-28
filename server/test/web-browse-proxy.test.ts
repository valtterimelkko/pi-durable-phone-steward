/** Offline Python tests for the browser helper's enforcing proxy (no Chromium, no network). */
import { spawnSync } from "node:child_process";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

describe("server/scripts/web_browse.py enforcing proxy", () => {
	it("passes its controlled rebinding and request-rewrite tests", () => {
		const result = spawnSync("python3", ["scripts/web_browse_proxy_test.py"], {
			cwd: join(__dirname, ".."),
			encoding: "utf8",
			timeout: 20_000,
		});
		expect(result.stdout + result.stderr).not.toContain("Traceback");
		expect(result.status).toBe(0);
	});
});
