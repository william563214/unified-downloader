import assert from "node:assert/strict";
import test from "node:test";
import { contrast, readableAccent } from "../src/theme.ts";

// macOS accent colours, graphite to pink
const accents = [
  [140, 140, 140],
  [255, 82, 87],
  [247, 130, 27],
  [255, 198, 0],
  [98, 186, 70],
  [0, 122, 255],
  [165, 80, 167],
  [247, 79, 158],
] as [number, number, number][];

test("every system accent stays readable as text and as a button", () => {
  for (const accent of accents) {
    const light = readableAccent(accent, "light");
    assert.ok(contrast(light, [245, 245, 245]) >= 4.5, `light text ${accent}`);
    assert.ok(contrast(light, [255, 255, 255]) >= 4.5, `light button ${accent}`);
    const dark = readableAccent(accent, "dark");
    assert.ok(contrast(dark, [42, 42, 42]) >= 4.5, `dark text ${accent}`);
    assert.ok(contrast(dark, [0, 0, 0]) >= 4.5, `dark button ${accent}`);
  }
});
