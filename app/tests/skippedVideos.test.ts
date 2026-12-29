import assert from "node:assert/strict";
import { test } from "node:test";
import { skippedVideos } from "../src/jobTypes.ts";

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
