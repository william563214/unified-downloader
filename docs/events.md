# JSON-lines 事件協定（v0.5／v0.9-D）

`udl get URL -o DIR --json` 與 Tauri sidecar 透過 **stdout 每行一個 JSON 物件** 溝通。
人類可读訊息寫入 stderr；GUI 只解析 stdout。

查機器可讀 schema：`udl schema`。

統一 metadata 欄位見 `docs/metadata.md`；事件可用選用物件 `metadata` 攜帶。

## 通用欄位

| 欄位 | 型別 | 說明 |
|------|------|------|
| `ev` | string | 事件種類 |

## 事件一覽

### `resolve`（`udl resolve URL --json`）

```json
{"ev":"resolve","site":"bilibili","kind":"video|bangumi","url":"https://…","supported":true,"message":null}
```

### `expand`（`udl probe URL --json --expand-all`）

Bilibili 清單翻頁／巢狀展開進度（在最終 `probe` 之前可能多筆）。

```json
{"ev":"expand","phase":"space","current":2,"total":5,"message":"UP space page 2/5"}
```

### `warning`（`udl get URL --json`）

下載照常進行，但有內容沒拿到（例如清單裡的多分 P 影片只下載第 1 P、彈幕未嵌入）。
`message` 涵蓋這個任務到目前為止的提示（超過 3 則時只列前 3 則與總數），顯示最後一筆即可；各檔案的完整文字存在 `metadata.extra.notice`。
續傳或重試時，先前留下的提示會再發一次，此時沒有 `file`。

```json
{"ev":"warning","job":"<job-id>","file":"<job-id>:0","message":"「標題」只下載第 1 P，還有 29 個分 P 沒下載"}
```

### `probe`（`udl probe URL --json`）

不下載，只取中繼資料（供 GUI 分 P／畫質選擇）。

```json
{
  "ev": "probe",
  "site": "bilibili",
  "kind": "video",
  "title": "…",
  "url": "https://…",
  "parts": [{"page": 1, "cid": 123, "title": "P1", "bvid": "BV…"}],
  "qualities": [{"qn": 32, "label": "480P"}],
  "default_part": 1,
  "default_quality": 32,
  "message": null,
  "metadata": {"site":"bilibili","item_id":"BV…","title":"…","author":"…"}
}
```

### `job`

一個下載任務開始（已解析出檔案清單、套用去重策略後）。

```json
{"ev":"job","id":"<job-id>","site":"bilibili","title":"…","url":"https://…","files":1,"metadata":{…},"already_downloaded":false}
```

### `file`

即將下載的單一檔案，或後處理產出的 sidecar（NFO／封面）。

```json
{"ev":"file","job":"<job-id>","id":"<job-id>:0","name":"a.mp4","total":null,"path":"/out/…","index":0,"metadata":{…},"already_downloaded":false}
```

後處理產物會帶 `role`：

```json
{"ev":"file","job":"<job-id>","id":"<job-id>:0:nfo","name":"a.nfo","path":"/out/a.nfo","role":"nfo","metadata":{…}}
{"ev":"file","job":"<job-id>","id":"<job-id>:0:cover","name":"a-poster.jpg","path":"/out/a-poster.jpg","role":"cover","metadata":{…}}
```

### `duplicate`（v0.5）

歷史或本機路徑判定為重複時發出（策略：skip／overwrite／rename）。

```json
{
  "ev": "duplicate",
  "job": "<job-id>",
  "file": "<file-id>",
  "action": "skip",
  "already_downloaded": true,
  "message": "already downloaded",
  "path": "/out/a.mp4",
  "matched_by": "site_item_id",
  "metadata": {…}
}
```

### `progress`

下載進度（約每 0.25s 節流一次）。Bilibili DASH 影／音分軌下載時，`file` 可能帶 `:v`／`:a` 後綴。

```json
{"ev":"progress","job":"<job-id>","file":"<file-id>","bytes":4096,"total":12345,"bps":1048576.0}
```

多連線分段（v0.9-A）時可附帶各區段資訊：

```json
{
  "ev": "progress",
  "job": "<job-id>",
  "file": "<file-id>",
  "bytes": 1048576,
  "total": 10485760,
  "bps": 2097152.0,
  "connections": 4,
  "segments": [
    {"id": 0, "start": 0, "end": 2621439, "current": 2621440, "downloaded": 2621440, "total": 2621440, "done": true},
    {"id": 1, "start": 2621440, "end": 5242879, "current": 3145728, "downloaded": 524288, "total": 2621440, "done": false}
  ]
}
```

HLS／DASH 片段下載（v0.10）可附帶：

```json
{"ev":"progress","job":"<job-id>","file":"<file-id>","bytes":4096,"bps":1048576.0,"fragment_index":3,"fragment_count":120}
```

### `merging`

後處理合併階段（例如 FFmpeg 合併 DASH 影＋音）。GUI 可顯示「合併中」。

```json
{"ev":"merging","job":"<job-id>","file":"<file-id>","path":"/out/a.mp4","message":"merging DASH video+audio with FFmpeg"}
```

### `postprocess`（v0.5-D）

NFO／封面下載／嵌入等下載後步驟。成功或失敗都會發出；失敗另有 `error`。

```json
{"ev":"postprocess","job":"<job-id>","file":"<job-id>:0","step":"nfo","path":"/out/a.nfo","role":"nfo","message":"nfo written","ok":true}
{"ev":"postprocess","job":"<job-id>","file":"<job-id>:0","step":"cover","path":"/out/a-poster.jpg","role":"cover","message":"cover saved","ok":true}
{"ev":"postprocess","job":"<job-id>","file":"<job-id>:0","step":"embed_cover","path":"/out/a.mp4","role":"cover","message":"cover embedded","ok":true}
```

`step`：`chain`／`nfo`／`cover`／`embed_cover`／`hook`／`exec`／`move`／`extracting`／`extracted`／`failed`／`skip`。

後處理順序見 `docs/postprocessor-chain.md`（v0.10）。

### `checksum`（v0.9-D）

下載後摘要比對（MD5／SHA-1／SHA-256）。

```json
{"ev":"checksum","job":"<job-id>","file":"<file-id>","ok":true,"algo":"sha256","expected":"…","actual":"…","source":"metadata|sidecar|cli","path":"/out/a.mp4"}
```

不符時另發 `error`（`code=checksum_mismatch`），工作失敗並進修復中心。

### `hook`（v0.9-D）

可選下載後指令／掃毒結果。

```json
{"ev":"hook","job":"<job-id>","file":"<file-id>","path":"/out/a.mp4","ok":true,"command":"clamscan …","exit_code":0,"duration_ms":120,"timed_out":false}
```

### `extracting`／`extracted`／`failed`（自動解壓 ZIP）

下載完成且校驗／hook 通過後的 ZIP 解壓階段。詳見 `docs/auto-extract.md`。

```json
{"ev":"extracting","job":"<job-id>","file":"<file-id>","path":"/out/a.zip","dest":"/out/a"}
{"ev":"extracted","job":"<job-id>","file":"<file-id>","path":"/out/a.zip","dest":"/out/a","members":3,"deleted_archive":false}
{"ev":"failed","job":"<job-id>","file":"<file-id>","path":"/out/a.zip","phase":"extract","code":"needs_password","message":"zip is password-protected"}
```

`failed` 的 `phase` 為 `extract` 時表示解壓失敗；同時會發 `error`（`code` 如 `needs_password`／`zip_slip`／`zip_bomb`／`extract_failed`）。`postprocess` 的 `step` 亦可能為 `extracting`／`extracted`／`failed`（`role=extract`）。

### `page`（v0.9-D）

`udl page URL --json`：網頁候選連結清單。

```json
{"ev":"page","url":"https://…","title":"…","count":3,"candidates":[{"url":"…","name":"a.mp4","source":"a","kind":"video","extension":"mp4","size":123}]}
```

### `done`

單一檔案完成，或整個 job 結束。

檔案完成：

```json
{"ev":"done","job":"<job-id>","file":"<file-id>","path":"/out/a.mp4","skipped":false,"already_downloaded":false,"metadata":{…},"sha256":null,"size":null}
```

Job 結束：

```json
{"ev":"done","job":"<job-id>","path":"/out","ok":1,"failed":0,"metadata":{…}}
```

### `error`

```json
{"ev":"error","job":"<job-id>","file":"<file-id>","message":"…","code":"download_failed"}
```

常見 `code`：`unsupported`、`resolve_failed`、`download_failed`、`ffmpeg_missing`、`merge_failed`、`mega_tool_missing`、`nfo_failed`、`cover_failed`、`postprocess_failed`、`checksum_mismatch`、`hook_failed`、`hook_timeout`、`exec_failed`、`move_failed`、`extract_failed`、`needs_password`、`zip_slip`、`zip_symlink`、`zip_bomb`。

### `cancel`

```json
{"ev":"cancel","job":"<job-id>","status":"cancelled|paused"}
```

## GUI 注意

- 一行一個 JSON；忽略空行與非 JSON 行（寫入日誌即可）
- 暫停／取消：`udl queue set-status <id>[,<id>…] paused|cancelled`；執行中的 `udl get` 每 0.5 秒讀取自己的佇列狀態並停止。SIGINT 視為取消；SIGTERM（程式結束）會把任務改回 `queued`，下次啟動續傳
- 結束碼：`0` 全成功、`1` 有失敗、`2` 不支援、`130` 取消
- Bilibili：先 `resolve` 再 `probe`，把選中的 `--quality`／`--part` 傳給 `get`
- 歷史／佇列：`udl history …`、`udl queue …`（SQLite 在 app data dir）
- 去重：`udl get … --on-duplicate skip|overwrite|rename`
