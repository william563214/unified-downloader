import type { BiliPart, BiliProbe } from "./BilibiliParse";

export type PartFilters = {
  title: string;
  durationMin: string;
  durationMax: string;
  range: string;
};

export type Selection = {
  part: string;
  /** part numbers of a video, comma-separated */
  checkedPages: string | null;
  /** list entries by id, because positions change when something is added */
  checkedItems: string | null;
  /** the page of the list that was probed */
  listPage: number | null;
  expandAll: boolean;
};

/** null: no range; undefined: not readable, so nothing may be downloaded */
function parseRange(text: string): number[] | null | undefined {
  const value = text.trim();
  if (!value || value.toLowerCase() === "all") return null;
  const match = value.match(/^(\d+)(?:\s*-\s*(\d+))?$/);
  return match ? [Number(match[1]), Number(match[2] ?? match[1])] : undefined;
}

export function rangeError(text: string): string | null {
  return parseRange(text) === undefined
    ? "P 範圍格式不正確，請填單一數字或起訖，例如 3 或 1-5"
    : null;
}

const folder_kinds = new Set([
  "followed_bangumi",
  "favorite_folders",
  "subscribed_collections",
]);

/** the entries are lists themselves, which cannot be downloaded as they are */
export function expandFirst(probe: {
  kind: string | null;
  pagination?: { expanded?: boolean } | null;
}): string | null {
  return probe.kind && folder_kinds.has(probe.kind) && !probe.pagination?.expanded
    ? "這個清單的項目不是影片，請先到 Bilibili 頁按「展開全部頁」再加入佇列"
    : null;
}

/** adds the usable items; tells which were left out, and why */
export function addAll(
  items: BiliProbe[],
  add: (item: BiliProbe) => boolean,
): string | null {
  const left = items.flatMap((item) => {
    if (item.error || !item.url) return [];
    const name = `「${item.title || item.url}」`;
    const problem = expandFirst(item);
    if (problem) return [`${name}未加入：${problem}`];
    return add(item) ? [] : [`${name}沒有符合條件的項目，未加入`];
  });
  return left.join("；") || null;
}

export function filterParts(parts: BiliPart[], filters: PartFilters): BiliPart[] {
  const title = filters.title.trim().toLowerCase();
  const min = filters.durationMin ? Number(filters.durationMin) : NaN;
  const max = filters.durationMax ? Number(filters.durationMax) : NaN;
  const range = parseRange(filters.range);
  if (range === undefined) return [];
  return parts.filter(
    (p) =>
      (!title || (p.title || "").toLowerCase().includes(title)) &&
      (Number.isNaN(min) || (p.duration ?? 0) >= min) &&
      (Number.isNaN(max) || (p.duration ?? 0) <= max) &&
      (!range || (p.page >= Math.min(...range) && p.page <= Math.max(...range))),
  );
}

/** exactly the entries that are both ticked and shown; null when there are none */
export function selectParts(
  probe: BiliProbe,
  ticked: ReadonlySet<number>,
  filters: PartFilters,
): Selection | null {
  const parts = probe.parts ?? [];
  const picked = filterParts(parts, filters).filter((p) => ticked.has(p.page));
  if (!picked.length) return null;
  const expandAll = Boolean(probe.pagination?.expanded);
  // the rest of a longer list can move into this page before the job runs
  const whole = expandAll || (probe.pagination?.total_pages ?? 1) <= 1;
  const everything =
    whole && picked.length === parts.length && !probe.pagination?.filtered;
  const byId = picked.every((p) => p.item);
  return {
    part: "all",
    // ponytail: ids go on the command line; about 2,400 of them fit on Windows
    checkedItems: !everything && byId ? picked.map((p) => p.item).join(",") : null,
    checkedPages: !everything && !byId ? picked.map((p) => p.page).join(",") : null,
    listPage: expandAll ? null : (probe.pagination?.current_page ?? null),
    expandAll,
  };
}

/** what was picked for the probed link says nothing about any other link */
export function choiceFor(
  url: string,
  probed: { requested?: string } | null,
  picked: string,
  fallback: string,
): string | null {
  return (probed?.requested === url && picked) || fallback || null;
}

/** "" when the linked episode cannot be downloaded: the user has to pick one */
export function preselectedPart(
  probe: { kind: string | null; default_part: number | null; parts: unknown[] },
  fallback: string,
): string {
  if (probe.default_part === null) return "";
  return probe.kind === "bangumi" || probe.parts.length <= 1
    ? String(probe.default_part)
    : fallback || "all";
}

/** an episode link that was not probed: the core picks the episode it names */
export function partFor(
  url: string,
  probed: { requested?: string } | null,
  picked: string,
  fallback: string,
): string | null {
  if (probed?.requested === url && !picked) return null;
  const episode = /\/(bangumi|cheese)\/play\/ep\d+/i.test(url);
  return choiceFor(url, probed, picked, episode ? "" : fallback);
}
