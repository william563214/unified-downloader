import { useCallback, useEffect, useRef, useState } from "react";
import { invoke } from "@tauri-apps/api/core";
import { humanizeError } from "../errors";
import { formatLocalTime, formatUtcTime } from "../format";
import { AccountSection } from "./AccountSection";
import { auto_sync_labels, nextSyncAt, type SyncState } from "./autoSync";
import { PreviewModal } from "./PreviewModal";
import type { BrowsePage, IwaraSubscription, IwaraVideo } from "./types";
import { VideoGrid } from "./VideoGrid";

type Props = {
  downloadDir: string;
  cloudflareBypass: boolean;
  /** 0 = off */
  autoSyncMinutes: number;
  /** a manual or automatic sync is running */
  syncing: boolean;
  onSync: () => Promise<SyncState | null>;
  onEnqueueStarted?: () => void;
};

export function SubscriptionsPage({
  downloadDir,
  cloudflareBypass,
  autoSyncMinutes,
  syncing,
  onSync,
  onEnqueueStarted,
}: Props) {
  const [subs, setSubs] = useState<IwaraSubscription[]>([]);
  const [newItems, setNewItems] = useState<IwaraVideo[]>([]);
  const [target, setTarget] = useState("");
  const [kind, setKind] = useState<"auto" | "author" | "playlist">("auto");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [preview, setPreview] = useState<IwaraVideo | null>(null);
  // null = new videos from every subscription
  const [active, setActive] = useState<IwaraSubscription | null>(null);
  const [works, setWorks] = useState<BrowsePage | null>(null);
  const [page, setPage] = useState(0);
  const [loadingWorks, setLoadingWorks] = useState(false);
  const [onlyMissing, setOnlyMissing] = useState(false);
  const requestRef = useRef(0);
  const [syncState, setSyncState] = useState<SyncState | null>(null);

  const refresh = useCallback(async (keepSelected = false) => {
    setBusy(true);
    setError(null);
    try {
      const [list, news, sync] = await Promise.all([
        invoke<IwaraSubscription[]>("iwara_subscriptions", {}),
        invoke<{ items: IwaraVideo[] }>("iwara_new_items", { limit: 500 }),
        invoke<SyncState>("iwara_sync_state"),
      ]);
      setSyncState(sync);
      setSubs(Array.isArray(list) ? list : []);
      setNewItems(Array.isArray(news?.items) ? news.items : []);
      if (!keepSelected) setSelected(new Set());
    } catch (e) {
      setError(humanizeError(String(e)));
    } finally {
      setBusy(false);
    }
  }, []);

  // on opening the page, and again after every sync; an automatic one can end
  // while the user is picking videos
  useEffect(() => {
    if (!syncing) void refresh(true);
  }, [refresh, syncing]);

  async function openSub(sub: IwaraSubscription | null, nextPage = 0) {
    // a slow reply for the previous subscription must not replace this one
    const request = ++requestRef.current;
    setActive(sub);
    setSelected(new Set());
    setPage(nextPage);
    setError(null);
    setWorks(null);
    if (!sub) {
      setLoadingWorks(false);
      return;
    }
    setLoadingWorks(true);
    try {
      const payload = await invoke<BrowsePage>("iwara_browse", {
        action: sub.kind,
        query: sub.key,
        page: nextPage,
        limit: 32,
        sort: "date",
        rating: null,
        cloudflareBypass,
        minLikes: null,
        minViews: null,
        excludeTags: null,
        title: null,
      });
      if (request !== requestRef.current) return;
      if (payload?.error) setError(humanizeError(payload.error));
      setWorks(payload);
    } catch (e) {
      if (request === requestRef.current) setError(humanizeError(String(e)));
    } finally {
      if (request === requestRef.current) setLoadingWorks(false);
    }
  }

  async function addSub() {
    if (!target.trim()) return;
    setBusy(true);
    setError(null);
    try {
      await invoke("iwara_subscribe", { target: target.trim(), kind });
      setTarget("");
      await refresh();
    } catch (e) {
      setError(humanizeError(String(e)));
      setBusy(false);
    }
  }

  async function removeSub(id: number) {
    setBusy(true);
    try {
      await invoke("iwara_unsubscribe", { id });
      if (active?.id === id) void openSub(null);
      await refresh();
    } catch (e) {
      setError(humanizeError(String(e)));
      setBusy(false);
    }
  }

  async function syncNow() {
    if (!downloadDir.trim()) {
      setError("請先在設定中指定下載目錄");
      return;
    }
    setError(null);
    try {
      const result = await onSync();
      // stay here otherwise: the result is shown on this page
      if (result?.enqueuedTotal) onEnqueueStarted?.();
    } catch (e) {
      setError(humanizeError(String(e)));
    }
  }

  function toggle(id: string) {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  async function enqueue(videoIds: string[]) {
    if (videoIds.length === 0) return;
    if (!downloadDir.trim()) {
      setError("請先在設定中指定下載目錄");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await invoke("iwara_enqueue", {
        videoIds,
        output: downloadDir,
        cloudflareBypass,
      });
      onEnqueueStarted?.();
      await refresh();
    } catch (e) {
      setError(humanizeError(String(e)));
      setBusy(false);
    }
  }

  async function markSeen() {
    setBusy(true);
    try {
      await invoke("iwara_mark_seen", {
        sourceId: active?.id ?? null,
      });
      await refresh();
    } catch (e) {
      setError(humanizeError(String(e)));
      setBusy(false);
    }
  }

  const failed = syncState?.failed ?? [];
  const skipped = syncState?.skipped ?? [];
  const incomplete = syncState?.incomplete ?? [];
  const names = (keys: string[]) =>
    keys.slice(0, 3).join("、") + (keys.length > 3 ? "…" : "");
  const nextSync = nextSyncAt(syncState?.timerFrom ?? null, autoSyncMinutes, Date.now());

  const newIds = new Set(newItems.map((item) => item.video_id));
  // two subscriptions can list the same video
  const uniqueNew = [
    ...new Map(newItems.map((item) => [item.video_id, item])).values(),
  ];
  const source = active ? (works?.items ?? []) : uniqueNew;
  const isMissing = (item: IwaraVideo) =>
    item.local_status !== "downloaded" && item.local_status !== "queued";
  const visible = onlyMissing ? source.filter(isMissing) : source;
  const missing = visible.filter(isMissing);

  return (
    <section className="composer settings iwara-page" aria-label="Iwara 訂閱">
      <div className="queue-head">
        <h2>Iwara 訂閱</h2>
        <p>本機訂閱作者／播放清單；登入後可匯入帳號 Following 並批次同步</p>
      </div>

      <AccountSection
        cloudflareBypass={cloudflareBypass}
        downloadDir={downloadDir}
        showImport
        onImported={() => void refresh()}
      />

      <div className="settings-grid">
        <label className="field compact">
          <span>類型</span>
          <select
            value={kind}
            onChange={(e) => setKind(e.target.value as typeof kind)}
          >
            <option value="auto">自動偵測</option>
            <option value="author">作者</option>
            <option value="playlist">播放清單</option>
          </select>
        </label>
        <label className="field compact grow">
          <span>作者／URL／播放清單</span>
          <input
            value={target}
            onChange={(e) => setTarget(e.target.value)}
            placeholder="username 或 https://www.iwara.tv/…"
          />
        </label>
      </div>

      <div className="row-actions">
        <button type="button" className="primary" disabled={busy} onClick={() => void addSub()}>
          新增訂閱
        </button>
        <button type="button" className="ghost" disabled={busy || syncing} onClick={() => void syncNow()}>
          {syncing ? "同步中…" : "立即同步"}
        </button>
        <button type="button" className="ghost" disabled={busy} onClick={() => void refresh()}>
          重新整理
        </button>
      </div>

      <p className="muted">
        上次同步：
        {syncState?.finishedAt
          ? `${formatLocalTime(syncState.finishedAt)}（${syncState.auto ? "自動" : "手動"}）` +
            (syncState.error && syncState.subscriptions === 0
              ? "，失敗"
              : `，檢查 ${syncState.subscriptions} 個訂閱，新內容 ${syncState.newTotal}，加入佇列 ${syncState.enqueuedTotal}`)
          : "尚無紀錄"}
        <br />
        自動同步：
        {!autoSyncMinutes
          ? "關閉，可在「設定 → 帳號 · Iwara」開啟"
          : !downloadDir.trim()
            ? "尚未設定下載目錄，不會執行"
            : `${auto_sync_labels[autoSyncMinutes]}，下次預計 ${
                nextSync <= Date.now() ? "即將開始" : formatLocalTime(nextSync)
              }`}
      </p>
      {incomplete.length > 0 ? (
        <p className="muted">
          {`${incomplete.length} 個訂閱的新影片較多（${names(incomplete)}），這次先加入較新的部分，其餘在下次同步繼續補齊`}
        </p>
      ) : null}
      {syncState?.error ? (
        <p className="error-text">
          {failed.length > 0
            ? `${failed.length} 個訂閱同步失敗（${names(failed)}）：`
            : "同步失敗："}
          {humanizeError(syncState.error)}
        </p>
      ) : null}
      {skipped.length > 0 ? (
        <p className="muted">
          {`同步提早停止，${skipped.length} 個訂閱這次沒輪到（${names(skipped)}），下次優先檢查`}
        </p>
      ) : null}
      {error ? <p className="error-text">{error}</p> : null}

      <div className="iwara-sub-panes">
        <nav className="iwara-sub-nav" aria-label="訂閱清單">
          <button
            type="button"
            className="iwara-sub-item"
            aria-current={active === null}
            onClick={() => void openSub(null)}
          >
            <strong>全部新內容</strong>
            {uniqueNew.length > 0 ? (
              <span className="iwara-count">{uniqueNew.length}</span>
            ) : null}
          </button>
          {subs.map((s) => (
            <button
              key={s.id}
              type="button"
              className="iwara-sub-item"
              aria-current={active?.id === s.id}
              onClick={() => void openSub(s)}
            >
              <span>
                <strong>{s.title}</strong>
                <small className="muted">
                  {s.kind === "playlist" ? "播放清單" : `@${s.key}`}
                </small>
              </span>
              {s.new_count ? (
                <span className="iwara-count">{s.new_count}</span>
              ) : null}
            </button>
          ))}
          {subs.length === 0 ? <p className="muted">尚無訂閱</p> : null}
        </nav>

        <div className="iwara-sub-works">
          <div className="iwara-toolbar">
            <div>
              <h3>{active ? active.title : "全部新內容"}</h3>
              {active?.last_checked_at ? (
                <small className="muted">上次檢查 {formatUtcTime(active.last_checked_at)}</small>
              ) : null}
            </div>
            {active ? (
              <button
                type="button"
                className="ghost danger compact"
                disabled={busy}
                onClick={() => void removeSub(active.id)}
              >
                移除訂閱
              </button>
            ) : null}
          </div>
          <div className="iwara-toolbar">
            <div className="iwara-chips">
              <button
                type="button"
                className="primary compact"
                disabled={
                  busy || (selected.size === 0 && missing.length === 0)
                }
                onClick={() =>
                  void enqueue(
                    selected.size > 0
                      ? [...selected]
                      : missing.map((item) => item.video_id),
                  )
                }
              >
                {selected.size > 0
                  ? `下載選取（${selected.size}）`
                  : `下載目前顯示（${missing.length}）`}
              </button>
              <button
                type="button"
                className="iwara-chip"
                aria-pressed={onlyMissing}
                onClick={() => {
                  setOnlyMissing((v) => !v);
                  setSelected(new Set());
                }}
              >
                只看未下載
              </button>
              <button
                type="button"
                className="ghost compact"
                disabled={
                  busy || (active ? !active.new_count : uniqueNew.length === 0)
                }
                onClick={() => void markSeen()}
              >
                {active ? "標為已讀" : "全部標為已讀"}
              </button>
            </div>
            {active ? (
              <div className="iwara-chips">
                <button
                  type="button"
                  className="ghost compact"
                  disabled={loadingWorks || page <= 0}
                  onClick={() => void openSub(active, page - 1)}
                >
                  上一頁
                </button>
                <span className="muted">第 {page + 1} 頁</span>
                <button
                  type="button"
                  className="ghost compact"
                  disabled={loadingWorks || !works?.has_more}
                  onClick={() => void openSub(active, page + 1)}
                >
                  下一頁
                </button>
              </div>
            ) : null}
          </div>
          <VideoGrid
            items={visible}
            selected={selected}
            onToggle={toggle}
            onPreview={setPreview}
            newIds={newIds}
            emptyText={
              loadingWorks ? "載入中…" : active ? "沒有結果" : "沒有新內容"
            }
          />
        </div>
      </div>

      <PreviewModal
        video={preview}
        cloudflareBypass={cloudflareBypass}
        onClose={() => setPreview(null)}
      />
    </section>
  );
}
