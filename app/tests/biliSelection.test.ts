import assert from "node:assert/strict";
import { test } from "node:test";
import { choiceFor, selectParts } from "../src/biliSelection.ts";
import { skippedVideos } from "../src/jobTypes.ts";
import { jobToQueueRow, queueRowToJob } from "../src/queueSync.ts";

const none = { title: "", durationMin: "", durationMax: "", range: "" };
const probe = (count: number, extra = {}, id?: (n: number) => string) =>
  ({
    parts: Array.from({ length: count }, (_, i) => ({
      page: i + 1,
      title: `t${i + 1}`,
      duration: (i + 1) * 60,
      ...(id ? { item: id(i + 1) } : {}),
    })),
    ...extra,
  }) as any;
const bv = (n: number) => `BV${n}`;
const all = (count: number) => new Set(Array.from({ length: count }, (_, i) => i + 1));

test("gaps between ticked parts stay gaps", () => {
  const picked = selectParts(probe(10), new Set([9, 2]), none);
  assert.equal(picked?.part, "all");
  assert.equal(picked?.checkedPages, "2,9");
  assert.equal(picked?.checkedItems, null);
});

test("one tick in an expanded list is one item, by id", () => {
  const list = probe(300, { pagination: { expanded: true, current_page: 1 } }, bv);
  const picked = selectParts(list, new Set([7]), none);
  assert.deepEqual(picked, {
    part: "all",
    checkedItems: "BV7",
    checkedPages: null,
    listPage: null,
    expandAll: true,
  });
});

test("everything ticked needs no list, unless the probe left something out", () => {
  const pagination = { expanded: true };
  assert.equal(selectParts(probe(3, { pagination }, bv), all(3), none)?.checkedItems, null);
  const filtered = probe(3, { pagination: { ...pagination, filtered: true } }, bv);
  assert.equal(selectParts(filtered, all(3), none)?.checkedItems, "BV1,BV2,BV3");
});

test("the probed list page goes along", () => {
  const list = probe(10, { pagination: { current_page: 3 } }, bv);
  assert.equal(selectParts(list, all(10), none)?.listPage, 3);
});

test("hidden items are not downloaded", () => {
  const long = { ...none, durationMin: "300" };
  assert.equal(selectParts(probe(6), all(6), long)?.checkedPages, "5,6");
  const ranged = { ...none, range: "4-2", title: "T3" };
  assert.equal(selectParts(probe(6), all(6), ranged)?.checkedPages, "3");
  assert.equal(selectParts(probe(6), new Set([1]), long), null);
});

test("the probed link's part and quality stay with that link", () => {
  const probed = { requested: "a" };
  assert.equal(choiceFor("a", probed, "32", "80"), "32");
  assert.equal(choiceFor("a", probed, "", "80"), "80");
  assert.equal(choiceFor("b", probed, "32", ""), null);
  assert.equal(choiceFor("b", null, "1", "all"), "all");
});

test("a restored job keeps its selection", () => {
  const picked = { checkedPages: "2,9", checkedItems: "BV1", listPage: 3 };
  const row = { id: "a", url: "u", output_dir: "/o", status: "queued" };
  const saved = jobToQueueRow({ ...queueRowToJob(row as any, ""), ...picked });
  const job = queueRowToJob({ ...row, options: { request: saved.request } } as any, "");
  assert.deepEqual(
    [job.checkedPages, job.checkedItems, job.listPage],
    ["2,9", "BV1", 3],
  );
});

test("notices of the job and of its files are shown", () => {
  assert.equal(skippedVideos({ extra: { notice: "甲" } }), "甲");
  const files = [{ metadata: { extra: { notice: "乙" } } }, { metadata: {} }, {}];
  assert.equal(skippedVideos({ extra: { notice: "甲" }, files }), "甲；乙");
});
