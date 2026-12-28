import assert from "node:assert/strict";
import test from "node:test";
import { statusReader } from "../src/scheduler.ts";

const status = (queue = {}, quota = {}) =>
  ({
    quota: { enabled: false, ...quota },
    queues: [
      {
        queue: {
          day_spec: "daily",
          start_time: null,
          end_time: null,
          speed_profile: null,
          ...queue,
        },
      },
    ],
  }) as any;

function setup(answer: any, stamp: string | null = "a") {
  const env = { stamp, starts: 0 };
  const read = statusReader(
    async () => {
      env.starts += 1;
      return answer;
    },
    async () => env.stamp,
  );
  return { env, read };
}

test("the core starts again only after the queue file changed", async () => {
  const { env, read } = setup(status());
  const first = await read(null);
  // same object, same time: changes made in the app since then still win
  assert.equal(await read(null), first);
  assert.equal(env.starts, 1);

  env.stamp = "b";
  assert.notEqual(await read(null), first);
  assert.equal(env.starts, 2);

  await read("1M");
  assert.equal(env.starts, 3);
});

test("schedules, quotas and an unreadable file are always asked", async () => {
  const cases = [
    setup(status({ start_time: "22:00" })),
    setup(status({ end_time: "06:00" })),
    setup(status({ day_spec: "weekdays" })),
    setup(status({ day_spec: [0, 1] })),
    setup(status({ speed_profile: "night" })),
    setup(status({}, { enabled: true })),
    setup(status(), null),
  ];
  for (const { env, read } of cases) {
    await read(null);
    await read(null);
    assert.equal(env.starts, 2);
  }
});

test("an unchanged file is asked again after five minutes", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: 1_000 });
  const { env, read } = setup(status());
  await read(null);
  t.mock.timers.tick(5 * 60 * 1000 - 1);
  await read(null);
  assert.equal(env.starts, 1);

  t.mock.timers.tick(1);
  assert.equal((await read(null)).startedAt, 301_000);
  assert.equal(env.starts, 2);
});

test("a change while the core answers is picked up next time", async (t) => {
  t.mock.timers.enable({ apis: ["Date"], now: 1_000 });
  let stamp = "a";
  let starts = 0;
  const read = statusReader(
    async () => {
      starts += 1;
      if (starts === 1) {
        t.mock.timers.tick(2_000);
        stamp = "b";
      }
      return status();
    },
    async () => stamp,
  );
  // time from before asking: changes made in the app meanwhile still win
  assert.equal((await read(null)).startedAt, 1_000);
  await read(null);
  assert.equal(starts, 2);
});
