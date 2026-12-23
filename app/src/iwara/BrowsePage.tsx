import { useState } from "react";
import { invoke } from "@tauri-apps/api/core";
import { humanizeError } from "../errors";
import { PreviewModal } from "./PreviewModal";
import type { BrowsePage as BrowsePayload, IwaraVideo, RatingFilter } from "./types";
import { VideoGrid } from "./VideoGrid";

type Mode = "search" | "tag" | "author" | "playlist";

const modes: { value: Mode; label: string; placeholder: string }[] = [
  { value: "search", label: "關鍵字", placeholder: "輸入關鍵字" },
  { value: "tag", label: "標籤", placeholder: "輸入標籤" },
  { value: "author", label: "作者", placeholder: "輸入使用者名稱" },
  { value: "playlist", label: "播放清單", placeholder: "輸入播放清單 ID" },
];

// text search and listings accept different sorts (see iwara_browse.py)
const searchSorts = [
  { value: "relevance", label: "相關" },
  { value: "date", label: "最新" },
  { value: "views", label: "觀看" },
  { value: "likes", label: "讚數" },
];
const listSorts = [
  { value: "date", label: "最新" },
  { value: "trending", label: "趨勢" },
  { value: "popularity", label: "熱門" },
  { value: "views", label: "觀看" },
  { value: "likes", label: "讚數" },
];

type Request = {
  mode: Mode;
  query: string;
  sort: string;
  rating: RatingFilter;
  minLikes: string;
  minViews: string;
  excludeTags: string;
  titleKw: string;
  year: string;
  month: string;
};

const emptyRequest: Request = {
  mode: "search",
  query: "",
  sort: "relevance",
  rating: "all",
  minLikes: "",
  minViews: "",
  excludeTags: "",
  titleKw: "",
  year: "",
  month: "",
};

const filterKeys = ["minLikes", "minViews", "excludeTags", "titleKw", "year"] as const;

const firstYear = 2014;
const years = Array.from(
  { length: new Date().getFullYear() - firstYear + 1 },
  (_, i) => String(firstYear + i),
).reverse();
const months = Array.from({ length: 12 }, (_, i) => String(i + 1).padStart(2, "0"));

type Props = {
  downloadDir: string;
  cloudflareBypass: boolean;
  onEnqueueStarted?: () => void;
};

export function BrowsePage({ downloadDir, cloudflareBypass, onEnqueueStarted }: Props) {
  const [draft, setDraft] = useState<Request>(emptyRequest);
  // what the results on screen were fetched with; paging must not use the draft
  const [shown, setShown] = useState<Request | null>(null);
  const [showFilters, setShowFilters] = useState(false);
  const [page, setPage] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<BrowsePayload | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [preview, setPreview] = useState<IwaraVideo | null>(null);

  const sorts = draft.mode === "search" ? searchSorts : listSorts;
  // a playlist has a fixed order
  const sortable = draft.mode !== "playlist";
  // the server has no date filter for playlists
  const datable = draft.mode !== "playlist";
  const activeFilters = filterKeys.filter(
    (key) => draft[key].trim() && (key !== "year" || datable),
  ).length;
  const items = result?.items ?? [];

  async function runBrowse(request: Request, nextPage = 0) {
    const query = request.query.trim();
    if (!query) {
      setError("請輸入查詢內容");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const payload = await invoke<BrowsePayload>("iwara_browse", {
        action: request.mode,
        query,
        page: nextPage,
        limit: 32,
        sort: request.sort,
        rating: request.rating === "all" ? null : request.rating,
        cloudflareBypass,
        minLikes: request.minLikes.trim() ? Number(request.minLikes) : null,
        minViews: request.minViews.trim() ? Number(request.minViews) : null,
        excludeTags: request.excludeTags.trim() || null,
        title: request.titleKw.trim() || null,
        date:
          request.mode !== "playlist" && request.year
            ? [request.year, request.month].filter(Boolean).join("-")
            : null,
      });
      if (payload?.error) {
        setError(humanizeError(payload.error));
      }
      setResult(payload);
      setShown(request);
      setPage(nextPage);
      setSelected(new Set());
    } catch (e) {
      setError(humanizeError(String(e)));
      setResult(null);
      setShown(null);
    } finally {
      setBusy(false);
    }
  }

  function changeMode(mode: Mode) {
    const allowed = mode === "search" ? searchSorts : listSorts;
    setDraft((d) => ({
      ...d,
      mode,
      sort: allowed.some((s) => s.value === d.sort) ? d.sort : allowed[0].value,
    }));
  }

  /** sort and rating apply at once when results are already on screen */
  function applyNow(patch: Partial<Request>) {
    setDraft((d) => ({ ...d, ...patch }));
    if (shown) {
      const next = { ...shown, ...patch };
      if (shown.mode === draft.mode) void runBrowse(next);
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

  async function enqueueSelected() {
    if (selected.size === 0) return;
    if (!downloadDir.trim()) {
      setError("請先在設定中指定下載目錄");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await invoke("iwara_enqueue", {
        videoIds: Array.from(selected),
        output: downloadDir,
        cloudflareBypass,
      });
      onEnqueueStarted?.();
      if (shown) await runBrowse(shown, page);
    } catch (e) {
      setError(humanizeError(String(e)));
    } finally {
      setBusy(false);
    }
  }

  async function subscribeAuthor(username: string) {
    try {
      await invoke("iwara_subscribe", {
        target: username,
        kind: "author",
      });
    } catch (e) {
      setError(humanizeError(String(e)));
    }
  }

  return (
    <section className="composer settings iwara-page" aria-label="Iwara 瀏覽">
      <div className="queue-head">
        <h2>Iwara 瀏覽</h2>
      </div>

      <form
        className="iwara-search"
        onSubmit={(e) => {
          e.preventDefault();
          void runBrowse(draft);
        }}
      >
        <input
          aria-label="查詢"
          value={draft.query}
          onChange={(e) => setDraft((d) => ({ ...d, query: e.target.value }))}
          placeholder={modes.find((m) => m.value === draft.mode)?.placeholder}
        />
        <button type="submit" className="primary" disabled={busy}>
          {busy ? "載入中…" : "搜尋"}
        </button>
      </form>

      <div className="iwara-toolbar">
        <div className="iwara-chips" role="group" aria-label="搜尋類型">
          {modes.map((m) => (
            <button
              key={m.value}
              type="button"
              className="iwara-chip"
              aria-pressed={draft.mode === m.value}
              onClick={() => changeMode(m.value)}
            >
              {m.label}
            </button>
          ))}
        </div>
        <select
          aria-label="分級"
          value={draft.rating}
          disabled={busy}
          onChange={(e) => applyNow({ rating: e.target.value as RatingFilter })}
        >
          <option value="all">全部分級</option>
          <option value="general">SFW</option>
          <option value="ecchi">NSFW</option>
        </select>
        <button
          type="button"
          className="iwara-chip"
          aria-expanded={showFilters}
          onClick={() => setShowFilters((v) => !v)}
        >
          篩選{activeFilters > 0 ? `（${activeFilters}）` : ""}
        </button>
      </div>

      {sortable ? (
        <div className="iwara-chips" role="group" aria-label="排序">
          {sorts.map((s) => (
            <button
              key={s.value}
              type="button"
              className="iwara-chip"
              aria-pressed={draft.sort === s.value}
              disabled={busy}
              onClick={() => applyNow({ sort: s.value })}
            >
              {s.label}
            </button>
          ))}
        </div>
      ) : null}

      {showFilters ? (
        <form
          className="iwara-filters"
          onSubmit={(e) => {
            e.preventDefault();
            void runBrowse(draft);
          }}
        >
          {datable ? (
            <>
              <label className="field compact">
                <span>年份</span>
                <select
                  value={draft.year}
                  onChange={(e) => {
                    const year = e.target.value;
                    setDraft((d) => ({ ...d, year, month: year ? d.month : "" }));
                  }}
                >
                  <option value="">不限</option>
                  {years.map((y) => (
                    <option key={y} value={y}>
                      {y} 年
                    </option>
                  ))}
                </select>
              </label>
              <label className="field compact">
                <span>月份</span>
                <select
                  value={draft.month}
                  disabled={!draft.year}
                  onChange={(e) => {
                    const month = e.target.value;
                    setDraft((d) => ({ ...d, month }));
                  }}
                >
                  <option value="">不限</option>
                  {months.map((m) => (
                    <option key={m} value={m}>
                      {Number(m)} 月
                    </option>
                  ))}
                </select>
              </label>
            </>
          ) : null}
          <label className="field compact">
            <span>最低讚數</span>
            <input
              value={draft.minLikes}
              onChange={(e) => setDraft((d) => ({ ...d, minLikes: e.target.value }))}
              inputMode="numeric"
            />
          </label>
          <label className="field compact">
            <span>最低觀看</span>
            <input
              value={draft.minViews}
              onChange={(e) => setDraft((d) => ({ ...d, minViews: e.target.value }))}
              inputMode="numeric"
            />
          </label>
          <label className="field compact">
            <span>排除標籤</span>
            <input
              value={draft.excludeTags}
              onChange={(e) =>
                setDraft((d) => ({ ...d, excludeTags: e.target.value }))
              }
              placeholder="逗號分隔"
            />
          </label>
          <label className="field compact">
            <span>標題關鍵字</span>
            <input
              value={draft.titleKw}
              onChange={(e) => setDraft((d) => ({ ...d, titleKw: e.target.value }))}
            />
          </label>
          <div className="iwara-chips">
            <button type="submit" className="ghost compact" disabled={busy}>
              套用
            </button>
            <button
              type="button"
              className="ghost compact"
              disabled={activeFilters === 0}
              onClick={() =>
                setDraft((d) => ({
                  ...d,
                  minLikes: "",
                  minViews: "",
                  excludeTags: "",
                  titleKw: "",
                  year: "",
                  month: "",
                }))
              }
            >
              清除
            </button>
          </div>
        </form>
      ) : null}

      {error ? <p className="error-text">{error}</p> : null}

      {shown ? (
        <>
          <div className="iwara-toolbar">
            <button
              type="button"
              className="primary compact"
              disabled={busy || selected.size === 0}
              onClick={() => void enqueueSelected()}
            >
              加入佇列（{selected.size}）
            </button>
            <div className="iwara-chips">
              <button
                type="button"
                className="ghost compact"
                disabled={busy || page <= 0}
                onClick={() => void runBrowse(shown, page - 1)}
              >
                上一頁
              </button>
              <span className="muted">第 {page + 1} 頁</span>
              <button
                type="button"
                className="ghost compact"
                disabled={busy || !result?.has_more}
                onClick={() => void runBrowse(shown, page + 1)}
              >
                下一頁
              </button>
            </div>
          </div>
          <VideoGrid
            items={items}
            selected={selected}
            onToggle={toggle}
            onPreview={setPreview}
            onSubscribeAuthor={(u) => void subscribeAuthor(u)}
          />
        </>
      ) : null}

      <PreviewModal
        video={preview}
        cloudflareBypass={cloudflareBypass}
        onClose={() => setPreview(null)}
      />
    </section>
  );
}
