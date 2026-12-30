export type SegmentInfo = {
  id: number;
  start: number;
  end: number;
  current: number;
  downloaded: number;
  total: number;
  done: boolean;
};

export type FileRow = {
  id: string;
  name: string;
  path?: string;
  total?: number;
  bytes: number;
  bps: number;
  segments?: SegmentInfo[];
  connections?: number;
  status:
    | "queued"
    | "active"
    | "merging"
    | "extracting"
    | "done"
    | "error"
    | "paused"
    | "cancelled"
    | "skipped";
  message?: string;
  alreadyDownloaded?: boolean;
  needsPassword?: boolean;
};

export type JobStatus =
  | "queued"
  | "running"
  | "paused"
  | "done"
  | "error"
  | "cancelled";

export type JobRow = {
  id: string;
  clientId: string;
  url: string;
  site: string;
  title: string;
  output: string;
  quality: string | null;
  part: string | null;
  cloudflareBypass: boolean | null;
  codec?: string | null;
  audioQuality?: string | null;
  container?: string | null;
  danmaku?: string | null;
  subtitle?: string | null;
  subtitleLang?: string | null;
  embedDanmaku?: boolean;
  embedSubtitle?: boolean;
  filterTitle?: string | null;
  partRange?: string | null;
  expandAll?: boolean;
  nodeNames?: string | null;
  megaSelect?: string | null;
  queueName?: string;
  autoExtractOverride?: "inherit" | "on" | "off";
  extractPasswordMode?: "list" | "single" | "off";
  extractPassword?: string | null;
  /** bilibili DASH audio-only remux when supported */
  audioOnly?: boolean;
  files: FileRow[];
  ok?: number;
  failed?: number;
  status: JobStatus;
  message?: string;
  /** videos the core left out of a list, and why */
  skipped?: string;
  /** paused / cancelled here, but its process has not exited yet */
  stopping?: boolean;
};

/** what the core's last "done" line says about the whole job */
export function finishedJob(job: JobRow, line: Record<string, unknown>): JobRow {
  const failed = typeof line.failed === "number" ? line.failed : job.failed;
  const missing = Number(failed) > 0;
  // job.message may come from a later file that went well ("extracted 3 files")
  const reason = missing && job.files.find((f) => f.status === "error")?.message;
  return {
    ...job,
    status: missing ? "error" : "done",
    ok: typeof line.ok === "number" ? line.ok : job.ok,
    failed,
    message:
      line.already_downloaded === true
        ? "已下載（略過）"
        : reason || job.message || (missing ? `${failed} 個檔案下載失敗` : undefined),
  };
}

/** true when this line ends a job with every file there: that uses up a run-once queue */
export function completesRun(job: JobRow, line: Record<string, unknown>): boolean {
  return (
    line.ev === "done" &&
    !line.file &&
    (job.status === "running" || job.status === "queued") &&
    finishedJob(job, line).status === "done"
  );
}

export type QueueFilter =
  | "all"
  | "active"
  | "queued"
  | "paused"
  | "failed"
  | "done";

/** the videos left out of a list, from job metadata or a history row */
export function skippedVideos(metadata: unknown): string | undefined {
  const videos = (
    metadata as {
      extra?: { skipped?: { title: string; reason: string }[] };
    } | null | undefined
  )?.extra?.skipped;
  if (!videos?.length) return undefined;
  const names = videos.map((v) => `${v.title}（${v.reason}）`).join("、");
  return `略過 ${videos.length} 部影片，重試後網站仍回報錯誤：${names}`;
}

/** doubles as the queue DB id, so it must be unique across restarts */
export function newJobId(): string {
  return crypto.randomUUID();
}
