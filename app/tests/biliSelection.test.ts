import assert from "node:assert/strict";
import { test } from "node:test";
import {
  addAll,
  choiceFor,
  expandFirst,
  partFor,
  preselectedPart,
  rangeError,
  selectParts,
} from "../src/biliSelection.ts";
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

test("one number is a range, unreadable text downloads nothing", () => {
  const pages = (range: string) => selectParts(probe(6), all(6), { ...none, range });
  assert.equal(pages(" 3 ")?.checkedPages, "3");
  assert.equal(pages("all")?.checkedPages, null);
  for (const text of ["1,3", "1~5", "3-", "x"]) {
    assert.equal(pages(text), null);
    assert.ok(rangeError(text));
  }
  for (const text of ["", "3", "1-5", "5 - 1"]) assert.equal(rangeError(text), null);
});

test("a full page of a longer list is sent by id", () => {
  const page = (total_pages: number) =>
    selectParts(probe(2, { pagination: { current_page: 1, total_pages } }, bv), all(2), none);
  assert.equal(page(3)?.checkedItems, "BV1,BV2");
  assert.equal(page(1)?.checkedItems, null);
});

test("an episode link that was not probed names its own episode", () => {
  const link = (kind: string) => `https://www.bilibili.com/${kind}`;
  const probed = { requested: link("bangumi/play/ep71") };
  assert.equal(partFor(link("bangumi/play/ep71"), probed, "3", "all"), "3");
  assert.equal(partFor(link("bangumi/play/ep74"), probed, "3", "all"), null);
  assert.equal(partFor(link("cheese/play/ep5?x=1"), null, "", "all"), null);
  assert.equal(partFor(link("bangumi/play/ss5"), probed, "3", "all"), "all");
});

test("a blocked episode link leaves the choice to the user", () => {
  const part = (kind: string, default_part: number | null, count = 3) =>
    preselectedPart({ kind, default_part, parts: Array(count).fill({}) }, "");
  for (const kind of ["bangumi", "cheese"]) {
    assert.equal(part(kind, null), "");
    assert.equal(part(kind, null, 1), "");
  }
  assert.equal(part("bangumi", 2), "2");
  assert.equal(part("video", 1), "all");
  assert.equal(part("video", 1, 1), "1");
  for (const url of ["https://www.bilibili.com/bangumi/play/ep72", "https://b23.tv/x"]) {
    assert.equal(partFor(url, { requested: url }, "", "all"), null);
    assert.equal(partFor(url, { requested: url }, "1", "all"), "1");
  }
});

test("a list of lists has to be expanded first", () => {
  assert.ok(expandFirst({ kind: "followed_bangumi" }));
  assert.equal(expandFirst({ kind: "followed_bangumi", pagination: { expanded: true } }), null);
  assert.equal(expandFirst({ kind: "space" }), null);
});

test("everything that was not queued is named", () => {
  const items = [
    { ...probe(1), title: "short", url: "a" },
    { ...probe(5), title: "long", url: "b" },
    { ...probe(1), title: "folders", url: "c", kind: "followed_bangumi" },
    { ...probe(1), title: "broken", url: "d", error: "x" },
  ];
  const queued: string[] = [];
  const add = (range: string) =>
    addAll(items, (item) => {
      if (!selectParts(item, all(5), { ...none, range })) return false;
      queued.push(item.title!);
      return true;
    });
  const text = add("3") ?? "";
  assert.deepEqual(queued, ["long"]);
  assert.ok(text.includes("「short」沒有符合條件") && text.includes("「folders」未加入"));
  assert.ok(!text.includes("long") && !text.includes("broken"));
  assert.equal(addAll([items[1]], () => true), null);
});

test("many notices are shortened", () => {
  const files = Array.from({ length: 500 }, () => ({ metadata: { extra: { notice: "甲乙丙" } } }));
  const text = skippedVideos({ files }) ?? "";
  assert.ok(text.includes("共 500 則") && text.length < 40);
});
