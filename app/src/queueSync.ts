import type { JobRow } from "./jobTypes";
import type { QueueEntry } from "./settings";

/** job options kept in the queue DB; passwords are deliberately absent */
const requestKeys = [
  "codec",
  "audioQuality",
  "container",
  "danmaku",
  "subtitle",
  "subtitleLang",
  "embedDanmaku",
  "embedSubtitle",
  "filterTitle",
  "partRange",
  "checkedPages",
  "checkedItems",
  "listPage",
  "expandAll",
  "nodeNames",
  "megaSelect",
  "autoExtractOverride",
  "extractPasswordMode",
  "audioOnly",
] as const satisfies readonly (keyof JobRow)[];

export function jobToQueueRow(job: JobRow): Record<string, unknown> {
  const request: Record<string, unknown> = {};
  for (const key of requestKeys) {
    if (job[key] != null) request[key] = job[key];
  }
  // the one-off password is not saved, so a restored job uses the password list
  if (request.extractPasswordMode === "single") {
    request.extractPasswordMode = "list";
  }
  return {
    id: job.id,
    url: job.url,
    site: job.site,
    title: job.title,
    output_dir: job.output,
    quality: job.quality,
    part: job.part,
    cloudflare_bypass: Boolean(job.cloudflareBypass),
    queue_name: job.queueName || "default",
    request,
  };
}

export function queueRowToJob(row: QueueEntry, message: string): JobRow {
  const saved = (row.options?.request ?? {}) as Record<string, unknown>;
  const request = Object.fromEntries(
    requestKeys.filter((key) => key in saved).map((key) => [key, saved[key]]),
  ) as Partial<JobRow>;
  return {
    ...request,
    id: row.id,
    clientId: row.id,
    url: row.url,
    site: row.site || "unknown",
    title: row.title || row.site || "恢復任務",
    output: row.output_dir,
    quality: row.quality || null,
    part: row.part || null,
    cloudflareBypass: row.cloudflare_bypass ?? null,
    queueName: row.queue_name || "default",
    files: [],
    status: row.status === "paused" ? "paused" : "queued",
    message,
  };
}

/**
 * A row as shown after the page has loaded. `running` has the jobs whose process
 * this app still has; "running" in the DB can also be left over from a crash.
 */
export function restoredJob(row: QueueEntry, running: Set<string>): JobRow {
  if (row.status === "paused") return queueRowToJob(row, "可繼續");
  const job = queueRowToJob(row, "應用重啟後自動恢復");
  return running.has(row.id) ? { ...job, status: "running", message: undefined } : job;
}

/**
 * Apply a DB snapshot to the jobs on screen. Only changes made outside the GUI
 * (MCP, Iwara sync, repair, CLI) matter here: progress and results arrive as
 * events. `isStale` skips jobs the user changed after the snapshot was taken.
 */
export function mergeQueueRows(
  jobs: JobRow[],
  rows: QueueEntry[],
  isStale: (id: string) => boolean,
): JobRow[] {
  const byId = new Map(rows.map((r) => [r.id, r]));
  let changed = false;
  const merged = jobs.map((job) => {
    const row = byId.get(job.id);
    if (!row || job.stopping || isStale(job.id)) return job;
    const active = job.status === "queued" || job.status === "running";
    if (active && (row.status === "paused" || row.status === "cancelled")) {
      changed = true;
      const status: JobRow["status"] = row.status;
      return { ...job, status, message: "已由外部變更狀態" };
    }
    if (!active && row.status === "queued") {
      changed = true;
      return {
        ...job,
        status: "queued" as const,
        files: [],
        message: "已由外部重新排入",
      };
    }
    return job;
  });
  const known = new Set(jobs.map((j) => j.id));
  // rows already "running" belong to another process (e.g. a terminal)
  const added = rows
    .filter(
      (r) =>
        (r.status === "queued" || r.status === "paused") &&
        r.url &&
        r.output_dir &&
        !known.has(r.id) &&
        !isStale(r.id),
    )
    .map((r) => queueRowToJob(r, "由佇列同步加入"));
  return changed || added.length > 0 ? [...added, ...merged] : jobs;
}
