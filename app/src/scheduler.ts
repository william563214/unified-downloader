import type { JobRow } from "./jobTypes";
import type { QueueEntry } from "./settings";

export type AfterCompletion = "none" | "notify" | "quit" | "sleep" | "shutdown";
export type RepeatMode = "repeat" | "once";
export type DaySpec = "daily" | "weekdays" | "weekend" | number[];

export type NamedQueue = {
  name: string;
  enabled: boolean;
  max_concurrent: number;
  day_spec: DaySpec;
  start_time: string | null;
  end_time: string | null;
  repeat_mode: RepeatMode;
  once_completed_at: string | null;
  after_completion: AfterCompletion;
  speed_profile: string | null;
  created_at?: string | null;
  updated_at?: string | null;
};

export type SpeedWindow = {
  day_spec: DaySpec;
  start_time: string;
  end_time: string;
  speed_limit: string;
};

export type SpeedProfile = {
  name: string;
  default_speed_limit: string;
  windows: SpeedWindow[];
};

export type QuotaStatus = {
  enabled: boolean;
  exceeded: boolean;
  paused: boolean;
  paused_until: string | null;
  hour_used_mb: number;
  day_used_mb: number;
  hour_limit_mb: number | null;
  day_limit_mb: number | null;
  reason: string | null;
};

export type QueueRuntime = {
  name: string;
  active: boolean;
  max_concurrent: number;
  after_completion: AfterCompletion;
  speed_limit_bps: number | null;
  speed_limit: string | null;
  speed_profile: string | null;
  reason: string | null;
  queue: NamedQueue;
};

export type SchedulerStatus = {
  now: string;
  active: boolean;
  quota: QuotaStatus;
  queues: QueueRuntime[];
  global_speed_limit_bps: number | null;
  global_speed_limit: string | null;
  default_queue: string;
  jobs?: QueueEntry[];
};

export type ScheduleListPayload = {
  queues: NamedQueue[];
  status: SchedulerStatus;
};

export type PendingPowerAction = {
  action: AfterCompletion;
  queueName: string;
  seconds: number;
};

export const after_completion_labels: Record<AfterCompletion, string> = {
  none: "無",
  notify: "通知",
  quit: "結束應用程式",
  sleep: "進入睡眠",
  shutdown: "關機",
};

type JobState = Pick<JobRow, "status" | "queueName">;

const isUnfinished = ({ status }: JobState) =>
  status === "queued" || status === "running" || status === "paused";

/**
 * true while stopping the app or the computer would interrupt work: a running
 * job, or one waiting in this queue unless the queue starts nothing right now
 */
export function blocksPower(
  jobs: JobState[],
  queueName: string,
  queues: QueueRuntime[],
): boolean {
  const waits = queues.find((q) => q.name === queueName)?.active !== false;
  return jobs.some(
    (j) =>
      j.status === "running" ||
      (waits && isUnfinished(j) && (j.queueName || "default") === queueName),
  );
}

/**
 * Queues that finished since the last call. `seen` keeps the names of queues
 * with unfinished work, so jobs that ended long ago do not count again. A queue
 * that stops the computer afterwards waits for running jobs of other queues.
 */
export function finishedQueues(
  seen: Set<string>,
  jobs: JobState[],
  queues: QueueRuntime[],
): QueueRuntime[] {
  const unfinished = new Set(
    jobs.filter(isUnfinished).map((j) => j.queueName || "default"),
  );
  for (const name of unfinished) seen.add(name);
  return queues.filter(({ name, after_completion: action }) => {
    if (!seen.has(name) || unfinished.has(name)) return false;
    if (
      action !== "none" &&
      action !== "notify" &&
      jobs.some((j) => j.status === "running")
    ) {
      return false;
    }
    return seen.delete(name);
  });
}

export const day_spec_labels: Record<"daily" | "weekdays" | "weekend", string> = {
  daily: "每天",
  weekdays: "平日",
  weekend: "週末",
};

export function format_day_spec(spec: DaySpec): string {
  if (typeof spec === "string") {
    return day_spec_labels[spec] || spec;
  }
  const names = ["一", "二", "三", "四", "五", "六", "日"];
  return spec.map((d) => `週${names[d] || "?"}`).join("、");
}

export function empty_queue_draft(name = ""): NamedQueue {
  return {
    name,
    enabled: true,
    max_concurrent: 2,
    day_spec: "daily",
    start_time: null,
    end_time: null,
    repeat_mode: "repeat",
    once_completed_at: null,
    after_completion: "none",
    speed_profile: null,
  };
}

/** Time windows, speed profiles and quotas change the answer without a write. */
function followsClock({ quota, queues }: SchedulerStatus): boolean {
  return (
    quota.enabled ||
    queues.some(
      ({ queue }) =>
        queue.start_time ||
        queue.end_time ||
        queue.day_spec !== "daily" ||
        queue.speed_profile,
    )
  );
}

/** Asks again after this long, in case a change was skipped or not noticed. */
const maxStatusAgeMs = 5 * 60 * 1000;

/**
 * Reads the scheduler status, reusing the last answer while the queue file is
 * unchanged. Asking starts the core, and the packaged core unpacks itself
 * (56 MB) on every start. `stamp` is null when the file cannot be read.
 */
export function statusReader(
  ask: (speedLimit: string | null) => Promise<SchedulerStatus>,
  stamp: () => Promise<string | null>,
) {
  let last: { key: string; status: SchedulerStatus; startedAt: number } | null =
    null;
  return async (speedLimit: string | null) => {
    const startedAt = Date.now();
    // taken before asking, so a write in the meantime shows up next time
    const file = await stamp();
    const key = `${file} ${speedLimit}`;
    if (last?.key === key && startedAt - last.startedAt < maxStatusAgeMs) {
      return last;
    }
    const answer = { key, status: await ask(speedLimit), startedAt };
    last = file && !followsClock(answer.status) ? answer : null;
    return answer;
  };
}
