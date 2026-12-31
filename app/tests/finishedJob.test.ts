import assert from "node:assert/strict";
import test from "node:test";
import { completesRun, finishedJob } from "../src/jobTypes.ts";

const finish = (line: Record<string, unknown>, message?: string) => {
  const job = finishedJob({ id: "a", status: "running", files: [], message } as any, line);
  return [job.status, job.ok, job.failed, job.message];
};

test("a job with failed files is a failed job", () => {
  assert.deepEqual(finish({ ok: 2, failed: 0 }), ["done", 2, 0, undefined]);
  assert.deepEqual(finish({ ok: 1, failed: 2 }), ["error", 1, 2, "2 個檔案下載失敗"]);
  assert.deepEqual(finish({ ok: 0, failed: 1 }, "HTTP 404"), ["error", 0, 1, "HTTP 404"]);
  assert.deepEqual(finish({ ok: 1, failed: 0, already_downloaded: true }), [
    "done",
    1,
    0,
    "已下載（略過）",
  ]);
});

test("the reason of a failed job is the one of its failed file", () => {
  const files = [
    { id: "a:0", status: "error", message: "HTTP 404" },
    { id: "a:1", status: "done", message: "extracted 3 files" },
  ];
  const message = (failed: number, rows: unknown[]) =>
    finishedJob({ id: "a", status: "running", files: rows, message: "extracted 3 files" } as any, {
      ok: 1,
      failed,
    }).message;
  assert.equal(message(1, files), "HTTP 404");
  assert.equal(message(0, files.slice(1)), "extracted 3 files");
});

test("only a job that ends with all its files uses up a run-once queue", () => {
  const completes = (status: string, line: Record<string, unknown>) =>
    completesRun({ id: "a", status, files: [] } as any, { ev: "done", ok: 1, failed: 0, ...line });
  assert.equal(completes("running", {}), true);
  assert.equal(completes("running", { already_downloaded: true }), true);
  // a page reload shows a job that is still running as queued
  assert.equal(completes("queued", {}), true);
  assert.equal(completes("running", { file: "a:0" }), false);
  assert.equal(completes("running", { failed: 1 }), false);
  assert.equal(completes("running", { ev: "error" }), false);
  assert.equal(completes("cancelled", {}), false);
  assert.equal(completes("paused", {}), false);
});
