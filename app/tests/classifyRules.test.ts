import assert from "node:assert/strict";
import test from "node:test";
import { exportDownloadClassifyJson, importDownloadClassifyJson } from "../src/settings.ts";

const settings = (rules: unknown[]) => ({ classificationRules: rules }) as any;
const roundTrip = (rules: unknown[], edit = (_: any) => {}) => {
  const data = JSON.parse(exportDownloadClassifyJson(settings(rules)));
  edit(data);
  const out = importDownloadClassifyJson(JSON.stringify(data), settings([]));
  return JSON.parse(JSON.stringify(out.classificationRules));
};
const rule = (match: object, action: object) => ({
  id: "r",
  name: "r",
  enabled: true,
  priority: 40,
  kind: "custom",
  match,
  action,
});

test("export keeps every condition and action", () => {
  const rules = [
    rule({ site: "iwara", duration_min: 600, hosts: ["iwara.tv"] }, { type: "folder", folder: "L" }),
    rule({ title_regex: "sample" }, { type: "skip" }),
    rule({ author: "A" }, { type: "folder_and_template", folder: "T", template: "{title}" }),
  ];
  assert.deepEqual(roundTrip(rules), rules);
});

test("edits made in download_classify win", () => {
  const before = rule({ hosts: ["old.com"], author: "A" }, { type: "folder", folder: "Old" });
  const [after] = roundTrip([before], (data) => {
    data.rules[0].matchers = { extension: ["zip"] };
    data.rules[0].target_folder = "New";
  });
  assert.deepEqual(after.match, { author: "A", extensions: ["zip"] });
  assert.deepEqual(after.action, { type: "folder", folder: "New" });
});
