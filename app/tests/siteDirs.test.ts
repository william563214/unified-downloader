import assert from "node:assert/strict";
import test from "node:test";
import { allOutputDirs, needsResolve, outputDirFor } from "../src/siteDirs.ts";

const settings = {
  downloadDir: "/dl",
  siteDirs: { iwara: "/ext/iwara", mega: " ", ytdlp: "/dl" },
};

test("a source folder wins, blank and unknown sources use the default", () => {
  assert.equal(outputDirFor(settings, "iwara"), "/ext/iwara");
  assert.equal(outputDirFor(settings, "mega"), "/dl");
  assert.equal(outputDirFor(settings, "unknown"), "/dl");
  assert.equal(outputDirFor(settings, null), "/dl");
});

test("all folders are listed once", () => {
  assert.deepEqual(allOutputDirs(settings), ["/dl", "/ext/iwara"]);
});

test("only ambiguous URLs need the resolver, and only when it matters", () => {
  assert.equal(needsResolve(settings, "direct"), true);
  assert.equal(needsResolve(settings, "iwara"), false);
  assert.equal(needsResolve({ downloadDir: "/dl", siteDirs: {} }, "direct"), false);
});
