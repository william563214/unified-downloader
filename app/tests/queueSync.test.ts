import assert from "node:assert/strict";
import test from "node:test";
import {
  jobToQueueRow,
  mergeQueueRows,
  queueRowToJob,
} from "../src/queueSync.ts";

const row = (id: string, status: string, extra = {}) => ({
  id,
  url: `https://example.com/${id}`,
  output_dir: "/out",
  status,
  ...extra,
});
const job = (id: string, status: string, extra = {}) =>
  ({ ...queueRowToJob(row(id, "queued"), ""), status, ...extra }) as any;
const fresh = () => false;

test("options survive a round trip without the password", () => {
  const saved = jobToQueueRow(
    job("a", "queued", {
      codec: "av1",
      audioOnly: true,
      queueName: "night",
      extractPasswordMode: "single",
      extractPassword: "secret",
    }),
  );
  assert.ok(!JSON.stringify(saved).includes("secret"));
  const restored = queueRowToJob(
    { ...row("a", "queued"), queue_name: "night", options: { request: saved.request as any } },
    "",
  );
  assert.equal(restored.codec, "av1");
  assert.equal(restored.audioOnly, true);
  assert.equal(restored.queueName, "night");
  assert.equal(restored.extractPasswordMode, "list");
});

test("imports queued and paused rows, not running or finished ones", () => {
  const rows = ["queued", "paused", "running", "done", "cancelled"].map((s) => row(s, s));
  const out = mergeQueueRows([], rows, fresh);
  assert.deepEqual(out.map((j) => [j.id, j.status]), [
    ["queued", "queued"],
    ["paused", "paused"],
  ]);
});

test("applies external pause, cancel and resume", () => {
  const out = mergeQueueRows(
    [job("a", "running"), job("b", "queued"), job("c", "paused")],
    [row("a", "paused"), row("b", "cancelled"), row("c", "queued")],
    fresh,
  );
  assert.deepEqual(out.map((j) => j.status), ["paused", "cancelled", "queued"]);
});

test("ignores stale snapshots, stopping jobs and jobs still resolving", () => {
  const jobs = [
    job("a", "running"),
    job("b", "paused", { stopping: true }),
    job("c", "running"),
  ];
  const rows = [row("a", "paused"), row("b", "queued"), row("c", "queued"), row("d", "queued")];
  assert.equal(mergeQueueRows(jobs, rows, (id) => id === "a" || id === "d"), jobs);
});

test("requeues a finished job only from a snapshot taken after it finished", () => {
  const finishedAt = 100;
  const merge = (snapshotAt: number) =>
    mergeQueueRows([job("a", "done")], [row("a", "queued")], () => finishedAt >= snapshotAt);
  assert.equal(merge(90)[0].status, "done");
  assert.equal(merge(110)[0].status, "queued");
});
