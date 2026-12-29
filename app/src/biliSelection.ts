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

export function filterParts(parts: BiliPart[], filters: PartFilters): BiliPart[] {
  const title = filters.title.trim().toLowerCase();
  const min = filters.durationMin ? Number(filters.durationMin) : NaN;
  const max = filters.durationMax ? Number(filters.durationMax) : NaN;
  const range = filters.range.trim().match(/^(\d+)\s*-\s*(\d+)$/)?.slice(1).map(Number);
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
  const everything = picked.length === parts.length && !probe.pagination?.filtered;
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
