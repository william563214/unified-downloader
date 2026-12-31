import assert from "node:assert/strict";
import { test } from "node:test";
import { type FileRow, skippedVideos, stoppedFile } from "../src/jobTypes.ts";

test("videos left out of a list are named with the reason", () => {
  const skipped = [
    { id: "v1", title: "影片一", reason: "HTTP 500" },
    { id: "v2", title: "影片二", reason: "HTTP 503" },
  ];
  const text = skippedVideos({ extra: { file_count: 9, skipped } });
  assert.match(text ?? "", /略過 2 個項目.*影片一（HTTP 500）、影片二（HTTP 503）/);
});

test("nothing is said when nothing was left out", () => {
  for (const metadata of [undefined, null, {}, { extra: {} }, { extra: { skipped: [] } }]) {
    assert.equal(skippedVideos(metadata), undefined);
  }
});

test("skipped items and notices of the files are shown together", () => {
  const text = skippedVideos({
    extra: { skipped: [{ id: "a", title: "項目一", reason: "HTTP 503" }] },
    files: [{ metadata: { extra: { notice: "「甲」只下載第 1 P" } } }],
  });
  assert.match(text ?? "", /^略過 1 個項目.*項目一（HTTP 503）；「甲」只下載第 1 P$/);
});

test("a paused file no longer says that the host asked to wait", () => {
  const file: FileRow = {
    id: "j:0",
    name: "v.mp4",
    bytes: 5,
    bps: 9,
    status: "active",
    message: "HTTP 429: the host asked to wait 30 seconds before retrying",
  };
  const paused = stoppedFile(file, "paused");
  assert.deepEqual([paused.status, paused.message, paused.bps], ["paused", undefined, 0]);
  const failed: FileRow = { ...file, status: "error", message: "HTTP 403" };
  assert.equal(stoppedFile(failed, "paused"), failed);
  const had: FileRow = { ...file, status: "skipped", alreadyDownloaded: true, message: "已下載" };
  assert.equal(stoppedFile(had, "paused").message, "已下載");
});
