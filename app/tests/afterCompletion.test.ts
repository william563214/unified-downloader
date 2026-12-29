import assert from "node:assert/strict";
import test from "node:test";
import { blocksPower, finishedQueues } from "../src/scheduler.ts";

const job = (status: string, queueName?: string) => ({ status, queueName }) as any;
const queue = (name: string, after_completion: string) => ({ name, after_completion }) as any;
const names = (seen: Set<string>, jobs: any[], ...queues: any[]) =>
  finishedQueues(seen, jobs, queues).map((q) => q.name);

test("only queues seen with unfinished work finish, and only once", () => {
  const seen = new Set<string>();
  const off = queue("default", "shutdown");
  // finished long before the action was chosen
  assert.deepEqual(names(seen, [job("done")], off), []);
  assert.deepEqual(names(seen, [job("done"), job("running")], off), []);
  assert.deepEqual(names(seen, [job("done"), job("error")], off), ["default"]);
  assert.deepEqual(names(seen, [job("done"), job("error")], off), []);
});

test("choosing an action after the queue finished does not fire it", () => {
  const seen = new Set<string>();
  names(seen, [job("running")], queue("default", "none"));
  assert.deepEqual(names(seen, [job("done")], queue("default", "none")), ["default"]);
  assert.deepEqual(names(seen, [job("done")], queue("default", "shutdown")), []);
});

test("work seen before the first scheduler answer still counts", () => {
  const seen = new Set<string>();
  names(seen, [job("running")]);
  names(seen, [job("done")]);
  assert.deepEqual(names(seen, [job("done")], queue("default", "sleep")), ["default"]);
});

test("stopping the computer waits for running jobs of other queues", () => {
  const seen = new Set<string>();
  const queues = [queue("default", "shutdown"), queue("night", "notify")];
  names(seen, [job("running"), job("running", "night")], ...queues);
  assert.deepEqual(names(seen, [job("done"), job("running", "night")], ...queues), []);
  assert.deepEqual(names(seen, [job("done"), job("done", "night")], ...queues), [
    "default",
    "night",
  ]);
  // a notice does not have to wait
  names(seen, [job("running"), job("running", "night")], ...queues);
  assert.deepEqual(names(seen, [job("running"), job("done", "night")], ...queues), ["night"]);
});

test("running jobs and waiting jobs that can start block the countdown", () => {
  const blocks = (jobs: any[], active = true) =>
    blocksPower(jobs, "default", [{ ...queue("default", "shutdown"), active }]);
  assert.equal(blocks([job("done"), job("cancelled")]), false);
  assert.equal(blocks([job("queued", "night")]), false);
  assert.equal(blocks([job("queued")]), true);
  assert.equal(blocks([job("paused")]), true);
  assert.equal(blocks([job("running", "night")], false), true);
  // a finished run-once queue or a closed window: that job is not going to start
  assert.equal(blocks([job("queued")], false), false);
  assert.equal(blocks([job("paused")], false), false);
});
