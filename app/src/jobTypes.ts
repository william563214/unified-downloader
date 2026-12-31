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
  checkedPages?: string | null;
  checkedItems?: string | null;
  listPage?: number | null;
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
  /** why nothing is moving, for files without a row: the page was loaded again */
  waiting?: string;
  /** what the core left out, and why */
  skipped?: string;
  /** paused / cancelled here, but its process has not exited yet */
  stopping?: boolean;
};

/** a "progress" line of a file that is not in the list, which is empty after a reload */
export function unlistedProgress(job: JobRow, line: Record<string, unknown>): JobRow {
  const waiting = line.message ? String(line.message) : undefined;
  return waiting === job.waiting ? job : { ...job, waiting };
}

/** a job whose process is about to start: nothing of an earlier run is left */
export function launchedJob(job: JobRow): JobRow {
  return { ...job, status: "running", message: undefined, waiting: undefined, files: [] };
}

/** what is shown beside the state of a job */
export function jobNote(job: JobRow): string | undefined {
  return job.message || (job.status === "running" ? job.waiting : undefined);
}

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

/** the items left out of a list or album, from job metadata or a history row */
export function skippedVideos(metadata: unknown): string | undefined {
  type Extra = {
    skipped?: { title: string; reason: string }[];
    notice?: string;
  };
  const row = metadata as {
    extra?: Extra;
    files?: { metadata?: { extra?: Extra } }[];
  } | null | undefined;
  const notices = [row, ...(row?.files ?? []).map((f) => f.metadata)].flatMap(
    (m) => m?.extra?.notice ?? [],
  );
  const videos = row?.extra?.skipped;
  if (videos?.length) {
    const names = videos.map((v) => `${v.title}（${v.reason}）`).join("、");
    notices.unshift(`略過 ${videos.length} 個項目，重試後網站仍回報錯誤：${names}`);
  }
  const more = notices.length > 3 ? `；…共 ${notices.length} 則提示` : "";
  return notices.slice(0, 3).join("；") + more || undefined;
}

/** a file of a job that was paused or cancelled; what it waited for is over */
export function stoppedFile(file: FileRow, status: "paused" | "cancelled"): FileRow {
  if (file.status === "done" || file.status === "error") return file;
  return {
    ...file,
    status,
    bps: 0,
    connections: undefined,
    message: file.alreadyDownloaded ? file.message : undefined,
  };
}

/** doubles as the queue DB id, so it must be unique across restarts */
export function newJobId(): string {
  return crypto.randomUUID();
}
