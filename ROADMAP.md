# ROADMAP — 整合下載器

更新日期：2026-12-28。已完成的項目見[開發紀錄](docs/roadmap-history.md)，各版變更見 [CHANGELOG](CHANGELOG.md)。

**現況**：`main` 為 0.10.0，尚未發布。Release 頁面只有 v0.4.0 與 v0.7.0 兩份草稿。**在 v0.10.0 發布前，不新增站點或功能。**

## 1. 發布 v0.10.0

### 打包

- [x] 版號與更新紀錄
- [x] Windows x64 在 GitHub 打包成功，內附的 `udl` 與 `gallery-dl` 可執行

### 實測（步驟見 [`docs/TESTING.md`](docs/TESTING.md)）

macOS 已測：一般直連、Iwara 公開影片、暫停與續傳、ZIP 解壓、從 v0.7.0 升級資料庫。

- [x] Windows：安裝、啟動、下載、暫停，以及下載中關閉後續傳（在 GitHub 的 Windows 環境測試，未含繁中實機）
- [x] 各站實際下載：Gofile、Bunkr、Filester、MEGA（單檔與資料夾）、Bilibili（在 macOS 用核心指令測試，未經介面）
- [x] 外部工具實際下載：gallery-dl、yt-dlp（同上）
- [ ] 需本人帳號：Bilibili 登入（含簡訊驗證）、Iwara 登入與私有影片
- [ ] NFO 與封面在 Kodi 或 Jellyfin 可正確讀取

### 公開

- [x] README 換上實際截圖
- [ ] 建立 `v0.10.0` tag，產生草稿 Release，確認安裝檔後公開
- [ ] 關閉 v0.7.0 的測試清單 [#15](https://github.com/william563214/unified-downloader/issues/15)，改以 `docs/TESTING.md` 為準

## 2. 後續開發（依優先順序）

先補可靠性，再加新功能。

| 順序 | 項目 | 目前狀況 | 完成條件 |
|---|---|---|---|
| 1 | **失敗自動重試** | 單次連線會重試，但任務失敗後要手動按重試 | 逾時、429、503 會延後重排，遵守 `Retry-After` 並有次數上限；配額與權限錯誤不重試 |
| 2 | **磁碟空間檢查** | 沒有檢查，空間不足時中途失敗 | 下載、合併與解壓前先檢查，不足時不開始並說明還缺多少 |
| 3 | **Iwara 連線與 Cloudflare 攔截** | 部分網路會被 Cloudflare 擋下，且只顯示籠統的錯誤 | API 與登入以瀏覽器的 TLS 握手連線，無法載入 curl_cffi 時退回原方式；403 分清楚真人驗證、封鎖網路與權限不足，前兩者說明可行做法，且不把影片當成不可下載 |
| 4 | **Iwara Token 登入** | 只能用帳密登入；登入被 Cloudflare 擋下時沒有其他辦法 | 可貼上瀏覽器裡已登入的 Token；保存方式與帳密相同，不出現在記錄、錯誤訊息、命令列參數或佇列資料 |
| 5 | **Iwara 登入失效處理** | 登入被 Iwara 作廢後仍顯示已登入，內容卻載入失敗 | 作廢後清除本機登入並提示重新登入；斷線、逾時、5xx 與 Cloudflare 攔截都不會登出 |
| 6 | **訂閱自動同步** | Iwara 訂閱只能手動同步 | 可設定間隔自動同步並加入佇列；間隔跨啟動累計，到期時於啟動後約半分鐘同步；之後再擴充到 Bilibili UP 主 |
| 7 | **瀏覽器擴充功能** | 規則格式已與 [download_classify](https://github.com/william563214/download_classify) 共用，擴充尚未開始 | Chrome／Edge 右鍵可把連結送進佇列；連線只限本機並需要 token |
| 8 | **yt-dlp 播放清單勾選** | 貼上播放清單時不能先挑選項目 | 先列出項目，勾選後再加入佇列 |
| 9 | **從瀏覽器讀取 cookies** | yt-dlp 只能指定 cookies 檔案 | 預設關閉，由使用者主動選擇瀏覽器；內容不寫入佇列或記錄 |
| 10 | **Iwara 時長篩選** | 搜尋結果已有時長資料，但不能用來篩選 | 瀏覽頁與訂閱同步都可設定最短與最長時間 |

瀏覽器擴充與 [intelligent-dam #86](https://github.com/william563214/intelligent-dam/issues/86) 的一鍵加入需求重疊，建議共用同一個擴充。

## 3. 維護工作

- [ ] **定期試跑發布打包**：平常的 CI 只在 Linux 編譯，打包問題要到發布時才會發現。先做 Windows；修改 `release.yml` 或打包腳本時自動試跑，另外每月一次
- [ ] **拆分 `App.tsx`**（5,808 行）：不單獨重寫，改到哪個頁面就拆出哪個頁面
- [ ] **決定片段下載引擎的去留**：`udl.download.fragment` 目前沒有站點使用。在有站點需要之前不擴充；下一版仍未使用就移除
- [ ] **自動更新**：程式已接好，但缺簽章金鑰而停用。要啟用需由維護者產生並保管金鑰（見 [`docs/updater.md`](docs/updater.md)）
- [ ] **安裝檔大小與效能**：從 v0.7.0 到 v0.10.0，Windows 安裝檔由 24 MB 增為 54 MB（含新增的 gallery-dl 約 15 MB）。先量測大小與核心效能、找出可移除的套件，再決定是否局部改用 Rust（[#28](https://github.com/william563214/unified-downloader/issues/28)，暫不執行）

## 4. 有明確需求再做

- macOS 安裝檔：暫緩，不列為 v0.10.0 的發布條件。本機打包已通過，但 GitHub 尚未成功打包（2026-12-23 三次都排不到 `macos-15` 機器），下載後首次開啟也未驗證
- 7z／RAR 解壓（目前只支援 ZIP）
- 新增原生站點：多數網站已可由 gallery-dl 與 yt-dlp 處理
- Apple 公證與 Windows 程式碼簽章：需要付費憑證；目前安裝時須手動允許

## 5. 不做

- 付費牆、VIP、區域限制與 MEGA 配額的繞過（含 SmartProxy、換 IP）
- DRM 與加密串流的解密或金鑰擷取
- 系統級下載攔截
- 用提高連線數規避站點限速、配額或服務條款；自動調整只會在站點要求時降低連線，且不超過使用者設定的上限
- 以 import 或複製原始碼的方式使用 gallery-dl（GPL-2.0-only，授權不相容）與 yt-dlp；兩者只以獨立程式呼叫
- 自行解析任意網站：交給 gallery-dl 與 yt-dlp
- Pixeldrain
- 移植 MegaBasterd 的介面
