/** The service template drops privileges and keeps newly written state private. */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const service = readFileSync(fileURLToPath(new URL("../../systemd/phone-steward.service", import.meta.url)), "utf8");

describe("systemd/phone-steward.service (template)", () => {
	it("runs as the dedicated phone-steward account, never as root", () => {
		expect(service).toMatch(/^User=phone-steward$/m);
		expect(service).toMatch(/^Group=phone-steward$/m);
	});

	it("gives newly created state files owner-only permissions", () => {
		expect(service).toMatch(/^UMask=0077$/m);
	});
});
