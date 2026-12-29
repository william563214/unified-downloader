import assert from "node:assert/strict";
import test from "node:test";
import { finishedJob } from "../src/jobTypes.ts";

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
