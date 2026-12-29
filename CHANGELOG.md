# Changelog

## 0.10.0

### 升級時請注意

- 第一次開啟時，資料庫會自動升級到第 6 版（歷史、佇列與訂閱都會保留）。建議先結束程式並備份資料夾：macOS 為 `~/Library/Application Support/io.github.william563214.unified-downloader`，Windows 為 `%APPDATA%\io.github.william563214.unified-downloader`
- 沒有任何條件的自訂規則不再套用到所有檔案。若刻意用空白規則處理「其餘檔案」，請把檔名條件改成 `*`
- 一般檔案連結（`.zip`、`.mp4`、`.jpg` 等）改用內建直連下載，不再交給 gallery-dl 或 yt-dlp
- Iwara 的 `general`／`ecchi` 分級在 NFO 改寫入 `mpaa`，不再寫入 `rating` 與 `userrating`

### 介面與佇列

- 統一佇列：跨站顯示進度、速度與剩餘時間，可批次暫停、取消與重試；可縮到系統匣
- 佇列會保存任務與選項，關閉程式後可續傳；MCP、Iwara 訂閱與修復中心加入的任務不必重開程式就會開始
- 各來源可分別指定下載資料夾，未設定的使用預設資料夾
- 剪貼簿全域快捷鍵：可直接加入佇列或只下載音訊
- 黑白配色，強調色跟隨 macOS 系統設定；精簡頁首與導覽，未儲存的設定會固定顯示儲存列
- 字型改為內建，開啟程式時不再連線 Google Fonts

### 下載

- 內建 MEGA 客戶端，不必另外安裝工具
- 一般直連支援多連線分段下載與續傳，並依各網站的回應自動調整連線數
- Bilibili：彈幕分段、清單展開、互動影片與簡訊登入驗證
- Iwara：瀏覽頁可依年份與月份篩選；訂閱頁可只看未下載的作品
- Iwara：API 與登入改以瀏覽器的 TLS 握手連線（內附 curl_cffi），減少被 Cloudflare 誤擋；影片傳輸方式不變
- Iwara：可貼上瀏覽器裡已登入的 Token 登入，介面有取得步驟
- Iwara 訂閱自動同步：在「設定 → 帳號 · Iwara」選擇間隔（1～24 小時），新影片會自動加入佇列。預設關閉，只在程式開啟時執行；間隔會跨啟動累計。訂閱頁顯示上次同步的時間與結果，以及下次預計時間。macOS 14 以上會要求系統在視窗隱藏時不要暫停計時
- Iwara 訂閱同步：登入無法更新、連不上站點、被 Cloudflare 攔截或限流時，會提早停止並保留進度，沒輪到的訂閱下次優先檢查

### 修正

- Windows 上檔名或資料夾含中文、日文、表情符號等文字時，下載失敗或名稱變亂碼
- 程式當掉或被強制結束後，下載仍在背景執行
- 下載後的掃毒或自訂指令收到錯誤的檔案路徑（Windows；其他系統則是檔名含空白或引號時）
- 內建的 Windows Defender 掃毒設定找不到掃毒程式
- 歷史頁的時間顯示為 UTC，不是本機時間
- Bilibili 影片與音訊下載失敗（HTTP 403）
- Bunkr 檔名含 `&`、引號等字元時下載失敗（HTTP 404）
- 程式閒置時仍每 15 秒啟動一次核心；現在佇列沒有變動時，每 5 分鐘才查詢一次。啟用流量配額，或任一佇列設有時段、星期或限速設定檔時，仍會每 15 秒查詢
- 取消或暫停後，下載仍在背景執行
- 慢速網路時進度長時間不動，暫停也要等很久
- 檔名模板沒有寫副檔名時，「Episode 1.5」這類標題存檔後缺少副檔名；標題中的 `{…}` 會消失
- Iwara 關鍵字搜尋加上分級後，結果過少或整頁空白；部分縮圖無法顯示
- Iwara 被 Cloudflare 要求真人驗證或封鎖網路時，顯示原因與可行做法，不再和「沒有權限」混在一起
- Iwara 登入被站點作廢後仍顯示已登入；現在會登出並提示重新登入。斷線、逾時、5xx 與 Cloudflare 攔截不會登出
- Iwara 播放清單與作者頁解析途中遇到斷線、逾時、限流、Cloudflare 攔截或站點故障時，會默默略過影片；現在任務會失敗，可重試。只有單一影片持續回 5xx 時，重試後略過那一部，並在任務與歷史紀錄列出影片與原因。已刪除或沒有權限的影片仍會略過
- Iwara 更新登入途中登出或換帳號，舊登入會被寫回
- Iwara 登入失敗時仍顯示「已登入」，沒有說明原因
- Iwara 的瀏覽、登入與訂閱沒有套用設定裡的代理與 User-Agent
- Iwara 訂閱同步會漏掉影片：讀到一半失敗、新影片超過 5 頁（約 160 部），或登入失效後以訪客身分同步時，沒讀到的影片之後不會再補上。現在會接著補齊，數量很多時分幾次；登入失效期間會持續提示，重新登入後補上私有影片。升級前已漏掉的影片不會自動補上；登入後只會重新檢查最近 5 頁
- Iwara 訂閱同步會把已在佇列中的影片再加入一次
- Iwara 單一訂閱發生錯誤時，其餘訂閱可能不再同步；同步失敗時，介面也顯示成沒有新內容。現在會列出失敗的訂閱與原因
- Iwara 訂閱頁的「上次檢查」顯示為 UTC，不是本機時間
- 自訂代理沒有填帳號密碼時，連接埠被忽略而無法連線
- NFO 的日期不是播放器可讀的 `YYYY-MM-DD`
- macOS 安裝檔簽章不完整，下載後可能顯示「已損毀」而無法用右鍵開啟（仍未經 Apple 公證，首次開啟需手動允許）

### 安全

- 啟用內容安全政策（CSP），並限縮 Bilibili 驗證視窗的權限
- 移除前端未使用的 shell 權限
- 升級 vite，修補開發伺服器的重大弱點（GHSA-p4f5-76q4-ffq7）

### 各功能細節

- Filester 原生 extractor（`filester.me` 單檔／資料夾、公開 ticket API、分頁去重）；GUI／NOTICE／README；closes #49
- yt-dlp 通用備援：Unlicense 僅子行程（禁止 import）；router 順序 native → gallery-dl → yt-dlp → Direct（圖站仍優先 gallery-dl）
- Managed yt-dlp binary（Mac arm64／Win x64）＋ SHA2-256SUMS 驗證＋設定頁更新檢查；GUI 畫質／僅音訊；MCP `resolve_url` 顯示 yt-dlp（closes #44）
- 文件：`docs/yt-dlp.md`、NOTICE／README／ROADMAP；保留 commit `8973412` 設計靈感說明
- MCP：`udl mcp` stdio 伺服器（官方 `mcp` SDK；optional `--extra mcp`）供 Claude Desktop／Cursor 控制佇列與歷史
- Tools：add_download／list_queue／get_status／pause／resume／cancel／search_history／list_supported_sites／resolve_url；唯讀 queue／history resources
- 安全：不暴露憑證；MCP 無法開 Cloudflare／impersonation；輸出路徑限制在 download root；GUI 開關預設關＋可複製客戶端 JSON（closes #39）
- v0.10 共用片段下載基底（HLS／DASH／HTTP 分段）：續傳／重試／合併；接 v0.9-A 分段與 aria2 RPC
- 外部 aria2c／ffmpeg 子行程同一介面；加密串流清楚拒絕（closes #25）
- 文件：`docs/fragment-download.md`；NOTICE 記載 yt-dlp Unlicense commit `8973412`
- v0.10 自動分資料夾：檔案類型（副檔名／MIME／媒體類型）＋來源網址（網域／路徑）規則；priority 排序
- 規則 JSON 對齊 download_classify（`rules`／`site_rules`／`extension_rules`）；GUI 編輯／預覽／匯入匯出；下載路徑與 ZIP 解壓後套用（closes #27）
- v0.10：`udl.network` 抽象成 RequestHandler（urllib／requests／可選 curl_cffi／websockets）
- proxy、UA、限速集中於網路層；curl_cffi 指紋模擬選用預設關（同 Cloudflare；Iwara 的 API 與登入除外：預設使用；開啟 Cloudflare 繞過時改用 cloudscraper，無法載入時退回 requests）
- CLI `--impersonate`／`--request-handler`；GUI 網路設定；NOTICE 記載 yt-dlp Unlicense `8973412`（closes #24）
- Extractor 註冊表＋lazy 載入：每站 `_VALID_URL`；`scripts/make_lazy_extractors.py` 產生 stub；sidecar 啟動不 import 全部模組（closes #23；參考 yt-dlp Unlicense commit 8973412）
- v0.10：可設定順序的 postprocessor 鏈（checksum／av／extract／nfo／cover／move／exec）
- 輸出模板語法補強：`{field|default}`、替代欄位、`>` strftime、`%(…)s`（對齊 yt-dlp OUTPUT TEMPLATE）
- ZIP 解壓後分類 hook 與 move 步驟整合既有規則；GUI 可調 PP 順序
- 文件：`docs/postprocessor-chain.md`、naming-rules／NOTICE／ROADMAP（closes #26）
- ZIP 有序密碼表：依序試密（僅 udl.secrets）；成功可置頂；per-job list／single／off
- 修復中心一次性密碼重試並可選加入清單；歷史僅記 password N of M（closes #32）
- 下載後可選自動解壓 ZIP（全域預設關；per-job inherit／on／off）
- 核心 postprocessor：zip-slip／symlink／bomb 防護、日／中文檔名編碼、加密 ZIP needs_password
- 事件 `extracting`／`extracted`／`failed`；歷史與修復中心 `retry-extract`
- 文件：`docs/auto-extract.md`；ROADMAP／events 更新（closes #30）
- v0.9-C 排程：具名佇列、時段、完成後動作、流量配額、時段限速檔
- CLI `udl queue schedule …`；GUI「排程」頁；`docs/scheduler.md`
- gallery-dl 備援：GPL-2.0-only 僅子行程整合（禁止 import）；router 在 Direct 之前
- GUI 設定／佇列來源／支援模組清單；cookies／secrets／proxy／限速／可選 archive
- Release mere aggregation 打包獨立 gallery-dl（附 LICENSE／SOURCE）
- 文件：`docs/gallery-dl.md`、TESTING／NOTICE／ROADMAP 更新
- Download All：`udl page URL` 掃描網頁候選連結；GUI「頁面」勾選入佇列
- 下載後校驗 MD5／SHA-1／SHA-256（CLI／metadata／sidecar）；不符進修復中心
- 可選下載後掃毒／指令 hook（Defender／ClamAV 預設集，預設關閉）
- 文件：`docs/page-download.md`、`docs/checksum-hook.md`

## 0.7.0

- Bilibili v0.7 對齊 Bili23：多類型解析、彈幕／字幕／章節、codec、CDN／Host
- Bilibili QR／Cookie 登入與帳號清單（憑證進 OS keychain）
- Iwara v0.6 瀏覽／訂閱／登入／Following 匯入（含於本版安裝包）
- v0.5 全域基礎設施：metadata、歷史／佇列、命名／規則／修復、NFO／封面、網路限速／代理／aria2
- 桌面安裝包版本統一為 0.7.0（Python sidecar、Tauri、npm、Cargo）
- PyInstaller sidecar 補齊 keyring 平台後端、qrcode／Pillow 與 v0.7 模組 hidden imports
