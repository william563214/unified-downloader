import assert from "node:assert/strict";
import test from "node:test";
import { formatUtcTime } from "../src/format.ts";

test("database times are shown in local time", () => {
  process.env.TZ = "Asia/Taipei";
  assert.equal(formatUtcTime("2026-12-23 20:48:22"), "2026-12-24 04:48:22");
  assert.equal(formatUtcTime("unknown"), "unknown");
});
