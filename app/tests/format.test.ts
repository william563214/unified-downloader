import assert from "node:assert/strict";
import test from "node:test";
import { formatUtcTime, keptFilesNote, requeueNote } from "../src/format.ts";

test("database times are shown in local time", () => {
  process.env.TZ = "Asia/Taipei";
  assert.equal(formatUtcTime("2026-12-23 20:48:22"), "2026-12-24 04:48:22");
  assert.equal(formatUtcTime("unknown"), "unknown");
});

test("files that were kept are named", () => {
  assert.equal(keptFilesNote([]), "");
  assert.equal(keptFilesNote(undefined), "");
  assert.match(keptFilesNote(["/a/m.mp4"]), /沒有刪除.*下載後內容有變.*\/a\/m\.mp4$/);
  assert.match(keptFilesNote(["1", "2", "3", "4", "5", "6"]), /1、2、3、4、5 等 6 個$/);
});

test("repair says why an item was not queued", () => {
  assert.equal(requeueNote(undefined), "");
  const note = requeueNote([
    { reason: "intact copy exists", paths: ["/a/f (1).bin"] },
    { reason: "NFO and cover files are not downloaded again", paths: ["/a/v.nfo"] },
  ]);
  assert.match(note, /完好的檔案.*f \(1\)\.bin。NFO.*v\.nfo$/);
});
