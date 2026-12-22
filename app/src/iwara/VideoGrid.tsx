import type { IwaraVideo, LocalStatus } from "./types";

function statusLabel(status?: LocalStatus): string {
  switch (status) {
    case "downloaded":
      return "已下載";
    case "queued":
      return "佇列中";
    default:
      return "";
  }
}

function formatDuration(seconds?: number | null): string {
  if (!seconds || seconds <= 0) return "";
  const total = Math.round(seconds);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = String(total % 60).padStart(2, "0");
  return h > 0 ? `${h}:${String(m).padStart(2, "0")}:${s}` : `${m}:${s}`;
}

const compactNumber = new Intl.NumberFormat("zh-TW", { notation: "compact" });

type Props = {
  items: IwaraVideo[];
  selected: Set<string>;
  onToggle: (id: string) => void;
  onPreview: (item: IwaraVideo) => void;
  onSubscribeAuthor?: (username: string) => void;
  /** video ids to mark as new */
  newIds?: Set<string>;
  emptyText?: string;
};

export function VideoGrid({
  items,
  selected,
  onToggle,
  onPreview,
  onSubscribeAuthor,
  newIds,
  emptyText = "沒有結果",
}: Props) {
  if (items.length === 0) {
    return <p className="muted">{emptyText}</p>;
  }
  return (
    <div className="iwara-grid" role="list">
      {items.map((item) => {
        const id = item.video_id;
        const checked = selected.has(id);
        const status = statusLabel(item.local_status);
        const duration = formatDuration(item.duration);
        const stats = [
          item.view_count != null
            ? `觀看 ${compactNumber.format(item.view_count)}`
            : "",
          item.like_count != null
            ? `讚 ${compactNumber.format(item.like_count)}`
            : "",
        ].filter(Boolean);
        const byline = [
          item.author || item.author_username || "—",
          item.upload_date?.slice(0, 10) ?? "",
        ].filter(Boolean);
        return (
          <article
            key={id}
            className={`iwara-card ${checked ? "selected" : ""}`}
            role="listitem"
          >
            <div className="iwara-thumb">
              <button
                type="button"
                className="iwara-cover"
                onClick={() => onPreview(item)}
                aria-label={`預覽 ${item.title}`}
              >
                {item.thumbnail_url ? (
                  <img
                    src={item.thumbnail_url}
                    alt=""
                    loading="lazy"
                    referrerPolicy="no-referrer"
                  />
                ) : (
                  <span className="iwara-thumb-empty" />
                )}
              </button>
              <label className="iwara-check">
                <input
                  type="checkbox"
                  checked={checked}
                  onChange={() => onToggle(id)}
                  aria-label={`選取 ${item.title}`}
                />
              </label>
              {status ? (
                <span className={`iwara-badge ${item.local_status}`}>{status}</span>
              ) : newIds?.has(id) ? (
                <span className="iwara-badge new">新</span>
              ) : null}
              {duration ? <span className="iwara-duration">{duration}</span> : null}
            </div>
            <div className="iwara-meta">
              <h3 title={item.title}>{item.title}</h3>
              <p>{byline.join(" · ")}</p>
              {stats.length > 0 ? <p>{stats.join(" · ")}</p> : null}
              {onSubscribeAuthor && (item.author_username || item.author) ? (
                <button
                  type="button"
                  className="linkish"
                  onClick={() =>
                    onSubscribeAuthor(String(item.author_username || item.author))
                  }
                >
                  訂閱作者
                </button>
              ) : null}
            </div>
          </article>
        );
      })}
    </div>
  );
}
