/** Kept by the app (`iwara-sync.json`), so reading it does not start the core. */
export type SyncState = {
  /** the next automatic sync is one interval after this (ms, clock time) */
  timerFrom: number | null;
  finishedAt: number | null;
  auto: boolean;
  subscriptions: number;
  newTotal: number;
  enqueuedTotal: number;
  /** subscriptions that failed */
  failed: string[];
  /** subscriptions without a turn, as the sync stopped before them */
  skipped: string[];
  /** first error */
  error: string | null;
  /** subscriptions with more new videos than one sync reads */
  incomplete: string[];
};

/** 0 = off */
export const auto_sync_labels: Record<number, string> = {
  0: "關閉",
  60: "每 1 小時",
  180: "每 3 小時",
  360: "每 6 小時",
  720: "每 12 小時",
  1440: "每 24 小時",
};

/** An interval the menu does not offer (edited or imported file) means off. */
export function autoSyncMinutes(value: unknown): number {
  return typeof value === "number" && value in auto_sync_labels ? value : 0;
}

/** Due at once when never synced, or when the clock was put back since. */
export function nextSyncAt(
  timerFrom: number | null,
  minutes: number,
  now: number,
): number {
  if (timerFrom == null || timerFrom > now) return now;
  return timerFrom + minutes * 60_000;
}

export type SyncDeps = {
  /** current settings; no folder means nothing can be queued */
  settings: () => { minutes: number; output: string };
  readState: () => Promise<SyncState>;
  /** starts the core */
  sync: (auto: boolean, output: string) => Promise<SyncState>;
  onRunning: (running: boolean) => void;
};

/** Manual and automatic syncs share this, so only one of them runs. */
export function createSyncer(deps: SyncDeps) {
  let running = false;

  /** null when another sync is running */
  async function run(auto: boolean): Promise<SyncState | null> {
    if (running) return null;
    running = true;
    deps.onRunning(true);
    try {
      return await deps.sync(auto, deps.settings().output);
    } finally {
      running = false;
      deps.onRunning(false);
    }
  }

  /** Called on a timer; starts the core only when a sync is due. */
  async function check(): Promise<void> {
    const { minutes, output } = deps.settings();
    if (!minutes || !output.trim() || running) return;
    const { timerFrom } = await deps.readState();
    const now = Date.now();
    if (now >= nextSyncAt(timerFrom, minutes, now)) await run(true);
  }

  return { run, check };
}
