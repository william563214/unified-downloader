import { type ChangeEvent, useRef, useState } from "react";
import { statusLabel } from "./errors";
import { formatBytes, formatEta, formatSpeed, jobProgress, siteTone } from "./format";
import type { JobRow, QueueFilter } from "./jobTypes";

type Props = {
  jobs: JobRow[];
  filter: QueueFilter;
  selected: Set<string>;
  maxConcurrent: number;
  onFilterChange: (f: QueueFilter) => void;
  onMaxConcurrentChange: (n: number) => void;
  onToggleSelect: (clientId: string) => void;
  onSelectAllVisible: () => void;
  onClearSelection: () => void;
  onPause: (job: JobRow) => void;
  onResume: (job: JobRow) => void;
  onCancel: (job: JobRow) => void;
  onRetry: (job: JobRow) => void;
  onReorder: (clientId: string, direction: -1 | 1) => void;
  onOpenFolder: (path: string) => void;
  onOpenRepair: () => void;
  onBulkPause: () => void;
  onBulkCancel: () => void;
  onBulkRetry: () => void;
  onBulkClearFinished: () => void;
};

function matchesFilter(job: JobRow, filter: QueueFilter): boolean {
  switch (filter) {
    case "active":
      return job.status === "running";
    case "queued":
      return job.status === "queued";
    case "paused":
      return job.status === "paused";
    case "failed":
      return job.status === "error" || job.status === "cancelled";
    case "done":
      return job.status === "done";
    default:
      return true;
  }
}

/** Half-typed numbers must not start downloads: applies on Enter or on leaving. */
function LimitInput({
  value,
  onChange,
}: {
  value: number;
  onChange: (n: number) => void;
}) {
  const [text, setText] = useState<string | null>(null);
  const timer = useRef<number | undefined>(undefined);

  function apply(typed: string | null) {
    window.clearTimeout(timer.current);
    setText(null);
    const n = Number(typed);
    if (Number.isInteger(n) && n >= 1 && n <= 8 && n !== value) onChange(n);
  }

  function edit(e: ChangeEvent<HTMLInputElement>) {
    const typed = e.target.value;
    setText(typed);
    window.clearTimeout(timer.current);
    // the arrows give no input type; they apply after a short pause
    if (!(e.nativeEvent as InputEvent).inputType) {
      timer.current = window.setTimeout(() => apply(typed), 500);
    }
  }

  return (
    <input
      type="number"
      min={1}
      max={8}
      value={text ?? value}
      onChange={edit}
      onBlur={() => apply(text)}
      onKeyDown={(e) => {
        if (e.key === "Enter") apply(text);
      }}
    />
  );
}

export function QueueDashboard({
  jobs,
  filter,
  selected,
  maxConcurrent,
  onFilterChange,
  onMaxConcurrentChange,
  onToggleSelect,
  onSelectAllVisible,
  onClearSelection,
  onPause,
  onResume,
  onCancel,
  onRetry,
  onReorder,
  onOpenFolder,
  onOpenRepair,
  onBulkPause,
  onBulkCancel,
  onBulkRetry,
  onBulkClearFinished,
}: Props) {
  const visible = jobs.filter((j) => matchesFilter(j, filter));
  const counts = {
    all: jobs.length,
    active: jobs.filter((j) => j.status === "running").length,
    queued: jobs.filter((j) => j.status === "queued").length,
    paused: jobs.filter((j) => j.status === "paused").length,
    failed: jobs.filter((j) => j.status === "error" || j.status === "cancelled").length,
    done: jobs.filter((j) => j.status === "done").length,
  };

  return (
    <section className="queue queue-dashboard" aria-label="統一佇列">
      <div className="queue-head">
        <div>
          <h2>統一佇列</h2>
          <p>
            {jobs.length === 0
              ? "尚未有任務"
              : `進行中 ${counts.active} · 排隊 ${counts.queued} · 暫停 ${counts.paused} · 失敗 ${counts.failed}`}
          </p>
        </div>
        <label className="field compact concurrency-inline">
          <span>並發</span>
          <LimitInput value={maxConcurrent} onChange={onMaxConcurrentChange} />
        </label>
      </div>

      <div className="queue-filters" role="tablist" aria-label="佇列篩選">
        {(
          [
            ["all", "全部"],
            ["active", "進行中"],
            ["queued", "排隊"],
            ["paused", "暫停"],
            ["failed", "失敗"],
            ["done", "完成"],
          ] as const
        ).map(([id, label]) => (
          <button
            key={id}
            type="button"
            role="tab"
            aria-selected={filter === id}
            className={filter === id ? "chip active" : "chip"}
            onClick={() => onFilterChange(id)}
          >
            {label} {counts[id]}
          </button>
        ))}
      </div>

      {jobs.length > 0 && (
        <div className="queue-bulk actions">
          <button type="button" className="ghost" onClick={onSelectAllVisible}>
            全選可見
          </button>
          {selected.size > 0 && (
            <>
              <button type="button" className="ghost" onClick={onClearSelection}>
                清除選取
              </button>
              <button type="button" className="ghost" onClick={onBulkPause}>
                批次暫停
              </button>
              <button type="button" className="ghost danger" onClick={onBulkCancel}>
                批次取消
              </button>
              <button type="button" className="ghost" onClick={onBulkRetry}>
                批次重試
              </button>
            </>
          )}
          {counts.done > 0 && (
            <button type="button" className="ghost" onClick={onBulkClearFinished}>
              清除已完成
            </button>
          )}
        </div>
      )}

      {visible.length === 0 ? (
        <div className="empty">
          <p>此篩選下沒有任務。可貼上多個網址、拖放連結，或從各站點頁加入佇列。</p>
        </div>
      ) : (
        <ul className="jobs">
          {visible.map((job, index) => {
            const progress = jobProgress(job.files);
            const isSelected = selected.has(job.clientId);
            return (
              <li key={job.clientId} className={isSelected ? "job selected" : "job"}>
                <div className="job-top">
                  <label className="check job-select">
                    <input
                      type="checkbox"
                      checked={isSelected}
                      onChange={() => onToggleSelect(job.clientId)}
                    />
                  </label>
                  <span className={`badge ${siteTone(job.site)}`}>{job.site}</span>
                  <div className="job-title">
                    <strong>{job.title}</strong>
                    <span>{job.url}</span>
                  </div>
                  <div className="job-actions">
                    <button
                      type="button"
                      className="ghost"
                      disabled={index === 0 && filter === "all"}
                      onClick={() => onReorder(job.clientId, -1)}
                      title="上移"
                    >
                      ↑
                    </button>
                    <button
                      type="button"
                      className="ghost"
                      onClick={() => onReorder(job.clientId, 1)}
                      title="下移"
                    >
                      ↓
                    </button>
                    {job.status === "running" && (
                      <>
                        <button type="button" className="ghost" onClick={() => onPause(job)}>
                          暫停
                        </button>
                        <button type="button" className="ghost danger" onClick={() => onCancel(job)}>
                          取消
                        </button>
                      </>
                    )}
                    {job.status === "queued" && (
                      <button type="button" className="ghost danger" onClick={() => onCancel(job)}>
                        取消
                      </button>
                    )}
                    {job.status === "paused" && (
                      <button type="button" className="ghost" disabled={job.stopping} onClick={() => onResume(job)}>
                        繼續
                      </button>
                    )}
                    {(job.status === "error" || job.status === "cancelled") && (
                      <button type="button" className="ghost" disabled={job.stopping} onClick={() => onRetry(job)}>
                        重試
                      </button>
                    )}
                    {job.files.some((f) => f.path) && (
                      <button
                        type="button"
                        className="ghost"
                        onClick={() => {
                          const file = job.files.find((f) => f.path);
                          if (file?.path) onOpenFolder(file.path);
                        }}
                      >
                        開啟檔案
                      </button>
                    )}
                    <button type="button" className="ghost" onClick={() => onOpenFolder(job.output)}>
                      開啟資料夾
                    </button>
                  </div>
                </div>

                {(job.status === "running" || job.files.length > 0) && (
                  <div className="job-progress">
                    <div className="file-meta">
                      <span className="name">整體進度</span>
                      <span className="stats">
                        {formatBytes(progress.bytes)}
                        {progress.total > 0 ? ` / ${formatBytes(progress.total)}` : ""}
                        {" · "}
                        {formatSpeed(progress.bps)}
                        {" · ETA "}
                        {formatEta(progress.etaSec)}
                        {" · "}
                        {progress.pct.toFixed(0)}%
                        {(() => {
                          const conns = job.files
                            .map((f) => f.connections)
                            .filter((n): n is number => typeof n === "number" && n > 0);
                          if (!conns.length) return "";
                          const totalConns = conns.reduce((a, b) => a + b, 0);
                          return ` · ${totalConns} 連線`;
                        })()}
                      </span>
                    </div>
                    <div className="bar" aria-hidden>
                      <i style={{ width: `${progress.pct}%` }} />
                    </div>
                  </div>
                )}

                <ul className="files">
                  {job.files.length === 0 && job.status === "running" && (
                    <li className="file muted">解析中…</li>
                  )}
                  {job.files.length === 0 && job.status === "queued" && (
                    <li className="file muted">排隊等待中…</li>
                  )}
                  {job.files.map((file) => {
                    const pct =
                      file.total && file.total > 0
                        ? Math.min(100, (file.bytes / file.total) * 100)
                        : file.status === "done"
                          ? 100
                          : file.status === "merging"
                            ? 95
                            : file.status === "extracting"
                              ? 97
                              : 0;
                    const remain =
                      file.total && file.total > file.bytes && file.bps > 0
                        ? (file.total - file.bytes) / file.bps
                        : null;
                    return (
                      <li key={file.id} className="file">
                        <div className="file-meta">
                          <span className="name">{file.name}</span>
                          <span className="stats">
                            {formatBytes(file.bytes)}
                            {file.total != null ? ` / ${formatBytes(file.total)}` : ""}
                            {" · "}
                            {formatSpeed(file.bps)}
                            {" · ETA "}
                            {formatEta(remain)}
                            {file.connections != null && file.connections > 0
                              ? ` · ${file.connections} 連線`
                              : ""}
                            {" · "}
                            {file.alreadyDownloaded
                              ? "已下載"
                              : file.needsPassword
                                ? "需要 ZIP 密碼"
                                : statusLabel(file.status)}
                          </span>
                        </div>
                        {file.message && file.status !== "active" && (
                          <p className="hint">{file.message}</p>
                        )}
                        <div className="bar" aria-hidden>
                          <i
                            style={{
                              width: `${
                                file.status === "skipped" || file.alreadyDownloaded ? 100 : pct
                              }%`,
                            }}
                          />
                        </div>
                        {file.segments &&
                          file.segments.length > 0 &&
                          file.status === "active" &&
                          file.total != null &&
                          file.total > 0 && (
                            <div
                              className="segment-bar"
                              title={
                                file.connections
                                  ? `${file.connections} 連線 · ${file.segments.length} 分段`
                                  : `${file.segments.length} 分段`
                              }
                              aria-label="分段進度"
                            >
                              {file.segments.map((seg) => {
                                const span = Math.max(1, seg.end - seg.start + 1);
                                const filled = Math.min(100, (seg.downloaded / span) * 100);
                                return (
                                  <span
                                    key={seg.id}
                                    className={`segment-cell${seg.done ? " done" : ""}`}
                                    style={{ flexGrow: span, flexBasis: 0 }}
                                    title={`#${seg.id} ${formatBytes(seg.downloaded)} / ${formatBytes(span)}`}
                                  >
                                    <i style={{ width: `${filled}%` }} />
                                  </span>
                                );
                              })}
                            </div>
                          )}
                        {file.message && file.status === "error" && (
                          <p className="error">{file.message}</p>
                        )}
                        {file.message &&
                          (file.status === "skipped" || file.alreadyDownloaded) && (
                            <p className="hint">{file.message}</p>
                          )}
                      </li>
                    );
                  })}
                </ul>

                <p className="job-foot">
                  狀態：{statusLabel(job.status)}
                  {job.ok != null ? ` · 成功 ${job.ok}` : ""}
                  {job.failed != null ? ` · 失敗 ${job.failed}` : ""}
                  {job.message && job.status !== "error" ? ` · ${job.message}` : ""}
                </p>
                {job.skipped && <p className="hint">{job.skipped}</p>}
                {job.status === "error" && (
                  <div className="job-error-box">
                    {job.message && <p className="error">{job.message}</p>}
                    <button type="button" className="ghost" onClick={onOpenRepair}>
                      開啟修復
                    </button>
                  </div>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
