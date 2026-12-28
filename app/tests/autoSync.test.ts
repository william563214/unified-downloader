import assert from "node:assert/strict";
import test from "node:test";
import {
  autoSyncMinutes,
  createSyncer,
  nextSyncAt,
  type SyncState,
} from "../src/iwara/autoSync.ts";
import { default_settings, importSettingsJson } from "../src/settings.ts";

const hour = 3_600_000;
const start = 1_000 * hour;

const never: SyncState = {
  timerFrom: null,
  finishedAt: null,
  auto: false,
  subscriptions: 0,
  newTotal: 0,
  enqueuedTotal: 0,
  failed: [],
  error: null,
  skipped: [],
  incomplete: [],
};

/** The app around the syncer: a clock, the kept state and a counter for core starts. */
function setup(t: any, options: { minutes?: number; output?: string; last?: number | null }) {
  t.mock.timers.enable({ apis: ["Date"], now: start });
  const env = {
    minutes: options.minutes ?? 60,
    output: options.output ?? "/out",
    state: { ...never, timerFrom: options.last ?? null },
    starts: [] as boolean[],
    running: [] as boolean[],
    fail: false,
    hold: null as Promise<void> | null,
  };
  // a new syncer is what a restart of the app gives
  const open = () =>
    createSyncer({
      settings: () => env,
      readState: async () => env.state,
      sync: async (auto) => {
        env.starts.push(auto);
        await env.hold;
        // same rule as iwara_sync_outcome in lib.rs
        const timerFrom = env.fail && !auto ? env.state.timerFrom : Date.now();
        env.state = { ...never, auto, timerFrom, error: env.fail ? "offline" : null };
        return env.state;
      },
      onRunning: (running) => env.running.push(running),
    });
  /** checks every 30 seconds, as the app does */
  const pass = async (syncer: ReturnType<typeof open>, ms: number) => {
    for (let done = 0; done < ms; done += 30_000) {
      t.mock.timers.tick(30_000);
      await syncer.check();
    }
  };
  return { env, open, pass };
}

test("off by default, and for an interval the menu does not offer", async (t) => {
  assert.equal(default_settings.iwaraAutoSyncMinutes, 0);
  for (const value of [undefined, null, 0, 1, -60, "60", Number.NaN]) {
    assert.equal(autoSyncMinutes(value), 0);
  }
  assert.equal(autoSyncMinutes(180), 180);
  const imported = (minutes: number) =>
    importSettingsJson(JSON.stringify({ iwaraAutoSyncMinutes: minutes }), default_settings);
  assert.equal(imported(1).iwaraAutoSyncMinutes, 0);
  assert.equal(imported(60).iwaraAutoSyncMinutes, 60);

  const { env, open, pass } = setup(t, { minutes: 0 });
  await pass(open(), 48 * hour);
  assert.deepEqual(env.starts, []);
});

test("the core is not started before a sync is due", async (t) => {
  const { env, open, pass } = setup(t, { last: start });
  const syncer = open();
  await pass(syncer, hour - 30_000);
  assert.deepEqual(env.starts, []);
  await pass(syncer, 30_000);
  assert.deepEqual(env.starts, [true]);
});

test("no download folder: nothing is started", async (t) => {
  const { env, open, pass } = setup(t, { output: " " });
  await pass(open(), 2 * hour);
  assert.deepEqual(env.starts, []);
});

test("the interval goes on after a restart", async (t) => {
  const { env, open, pass } = setup(t, { last: start });
  await pass(open(), 40 * 60_000);
  const reopened = open();
  await pass(reopened, 19 * 60_000);
  assert.deepEqual(env.starts, []);
  await pass(reopened, 60_000);
  assert.deepEqual(env.starts, [true]);
});

test("several missed syncs are made up for once", async (t) => {
  const { env, open, pass } = setup(t, { last: start - 10 * hour });
  const syncer = open();
  await pass(syncer, 30_000);
  assert.deepEqual(env.starts, [true]);
  await pass(syncer, hour - 30_000);
  assert.deepEqual(env.starts, [true]);
});

test("manual and automatic syncs never overlap", async (t) => {
  const { env, open } = setup(t, {});
  const syncer = open();
  for (const first of [() => syncer.run(false), () => syncer.check()]) {
    let release = () => {};
    env.hold = new Promise((resolve) => (release = resolve));
    env.state = never;
    env.starts = [];
    env.running = [];
    const pending = first();
    await new Promise(setImmediate);
    await syncer.check();
    assert.equal(await syncer.run(false), null);
    assert.equal(env.starts.length, 1);
    assert.deepEqual(env.running, [true]);
    release();
    await pending;
    assert.deepEqual(env.running, [true, false]);
  }
});

test("a manual sync that starts during a check wins", async (t) => {
  const { env, open } = setup(t, {});
  const syncer = open();
  const check = syncer.check();
  await Promise.all([syncer.run(false), check]);
  assert.deepEqual(env.starts, [false]);
});

test("a manual sync restarts the interval", async (t) => {
  const { env, open, pass } = setup(t, { last: start });
  const syncer = open();
  await pass(syncer, 50 * 60_000);
  await syncer.run(false);
  await pass(syncer, 59 * 60_000);
  assert.deepEqual(env.starts, [false]);
  await pass(syncer, 60_000);
  assert.deepEqual(env.starts, [false, true]);
});

test("after a failure the next sync comes one interval later", async (t) => {
  const { env, open, pass } = setup(t, {});
  env.fail = true;
  const syncer = open();
  await pass(syncer, hour);
  assert.deepEqual(env.starts, [true]);
  assert.equal(env.state.error, "offline");
  await pass(syncer, hour);
  assert.deepEqual(env.starts, [true, true]);
});

test("an error while starting a sync does not block later ones", async () => {
  let calls = 0;
  const syncer = createSyncer({
    settings: () => ({ minutes: 60, output: "/out" }),
    readState: async () => never,
    sync: async () => {
      calls += 1;
      throw new Error("no answer");
    },
    onRunning: () => {},
  });
  await assert.rejects(syncer.run(false));
  await assert.rejects(syncer.run(false));
  assert.equal(calls, 2);
});

test("a clock that was put back does not hold up the next sync", async (t) => {
  assert.equal(nextSyncAt(start + 100 * hour, 60, start), start);
  const { env, open, pass } = setup(t, { last: start + 100 * hour });
  const syncer = open();
  await pass(syncer, 30_000);
  assert.deepEqual(env.starts, [true]);
  await pass(syncer, hour - 30_000);
  assert.deepEqual(env.starts, [true]);
});
