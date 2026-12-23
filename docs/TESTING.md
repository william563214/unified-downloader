# 手動測試清單

發布前手動驗證用，涵蓋 v0.7.0 與之後尚未發布的功能。v0.7.0 當時的紀錄見 [issue #15](https://github.com/william563214/unified-downloader/issues/15)。

安裝檔**未簽章**；安裝步驟含 Gatekeeper／SmartScreen 繞過說明。

## 先跑自動化檢查

```bash
cd core && uv run ruff check udl tests && uv run pytest -q
cd app && npx tsc --noEmit && npm test && npm run build
```

已由測試涵蓋、不需逐項手測：佇列狀態保存與暫停／取消、直連與外部工具的路由、Iwara 年月篩選、命名模板與檔名清理、ZIP 解壓的安全限制與密碼判斷。其餘項目依下列清單手動確認。

---

## 安裝（未簽章）

### macOS arm64（.dmg）

- [ ] 下載並開啟 dmg，將 App 拖入 Applications
- [ ] 若 Gatekeeper 阻擋：對 App **按右鍵 → 打開**，或執行  
      `xattr -cr "/Applications/整合下載器.app"`（實際 App 名稱以安裝包為準）後再開啟
- [ ] App 可正常啟動，版本顯示與安裝檔相同

### Windows x64（NSIS）

- [ ] 執行安裝程式
- [ ] 若 SmartScreen 出現：「More info」→「Run anyway」
- [ ] 安裝完成後可啟動，版本顯示與安裝檔相同

---

## 基本下載（貼上網址）

對下列站點各貼至少一組公開 URL，確認解析、入隊、下載完成與歷史紀錄：

- [ ] Gofile
- [ ] Bunkr
- [ ] Iwara（公開片）
- [ ] Bilibili（匿名可看）
- [ ] MEGA（公開 file／folder）
- [ ] Filester（單檔與資料夾）
- [ ] 一般檔案直連（例如 `.zip`、`.mp4`），不應被 yt-dlp 或 gallery-dl 接走
- [ ] 一次貼上多個網址、將連結拖進視窗，都能加入佇列

---

## Bilibili

- [ ] QR 掃碼登入成功，帳號頁顯示使用者／VIP
- [ ] Cookie 貼上登入成功
- [ ] 簡訊登入：驗證視窗可載入題目，完成驗證後收到簡訊並登入成功
- [ ] 啟用「關閉視窗最小化到系統匣」後，驗證視窗關閉再開仍可使用
- [ ] 登出／重新整理 session
- [ ] 帳號清單：稍後再看／歷史／追番／訂閱合集／自己的收藏夾
- [ ] 畫質選擇（含登入後較高畫質；不可繞過 VIP／付費）
- [ ] 彈幕匯出（xml／ass／json）
- [ ] 字幕匯出（srt／lrc／txt／ass／json）

---

## Iwara

- [ ] 登入（email／password；憑證進 OS keychain）
- [ ] 私有／好友可見片可下載
- [ ] 匯入 Following
- [ ] 訂閱同步入佇列（sync）
- [ ] 瀏覽可依年份與月份篩選，結果的發布日期落在所選範圍
- [ ] 縮圖與影片預覽可顯示（須用安裝檔測試，開發模式不套用 CSP）
- [ ] 瀏覽／標籤搜尋結果顯示已下載徽章（downloaded／queued／not_downloaded）

---

## 歷史／佇列／去重／修復

- [ ] 歷史：搜尋、篩選（站點／狀態／日期）、刪除（可選刪檔）
- [ ] 去重：已下載項目以 skip 略過並顯示提示
- [ ] 佇列：App 重啟後未完成任務自動恢復／續傳
- [ ] 佇列：暫停／繼續／取消／重試、勾選後的批次操作、清除已完成
- [ ] 修復：scan 找出缺檔／`.part`／大小不符
- [ ] 修復：fix（requeue／relink／cleanup／remove-stale）行為正確
- [ ] orphan 掃描不會把輸出目錄內非本程式檔案大量誤報（僅已知副檔名＋忽略清單）

---

## 後處理／命名／網路

- [ ] NFO 寫入
- [ ] 封面：預設 per-file `*-poster.jpg`；若選 `folder.jpg`，同目錄多檔只寫一次
- [ ] 可選封面嵌入（mp4／mkv）
- [ ] 命名模板與分類規則生效（含衝突處理）
- [ ] 分類規則：依檔案類型與來源網址分資料夾；匯出後再匯入結果一致
- [ ] 各來源的下載資料夾：設定後，該來源的檔案存到指定目錄；手動選擇的目錄優先
- [ ] 後處理順序可在設定調整並生效
- [ ] 校驗：同目錄有 `.sha256` 時自動比對；不符則任務失敗並出現在修復中心
- [ ] 限速
- [ ] 代理三模式：none／system／custom
- [ ] aria2 JSON-RPC（可連則用；連不上回退內建）

---

## 外部工具

- [ ] 首次執行 FFmpeg 自動下載／校驗（checksum）後可用於合併
- [ ] MEGA：預設的內建客戶端可下載；改用外部工具而未安裝時，錯誤碼／安裝指引清楚
- [ ] MEGA 去重以 node handle＋size 判斷，不因粗粒度 handle 誤 skip

---

## gallery-dl（子行程備援）

- [ ] `udl gallerydl status`／設定頁「偵測 gallery-dl」可找到 bundled 或 PATH／手動路徑
- [ ] 缺少 gallery-dl 時：原生站仍可用；gallery-dl URL 清楚提示安裝（或落到 Direct）
- [ ] 非原生、gallery-dl 支援的公開 URL：佇列來源顯示 `gallery-dl`，可下載完成並進歷史
- [ ] 原生站點（Gofile／Bunkr／Filester／Iwara／Bilibili／MEGA）優先於 gallery-dl
- [ ] 設定停用 gallery-dl 後，上述 URL 不再走 gallery-dl
- [ ] cookies 檔與 keychain 帳密可傳入；log／事件不含密碼
- [ ] 全域限速／自訂代理對 gallery-dl 任務生效
- [ ] 可選 gallery-dl archive 開啟時略過已下載項（與 udl 去重並存）
- [ ] 設定可列出支援模組；發行包含獨立 gallery-dl 與 `LICENSE.gallery-dl`／SOURCE（或文件說明改自行安裝）
- [ ] **不**驗證付費牆／DRM／Cloudflare 繞過（應維持不可用／預設關）

---

## yt-dlp（子行程備援）

- [ ] 設定頁可安裝 yt-dlp（驗證 SHA2-256SUMS）並檢查更新；`uv run udl ytdlp status` 顯示可用
- [ ] 原生站與 gallery-dl 都不支援的影片網址：佇列來源顯示 `yt-dlp`，可下載完成並進歷史
- [ ] 畫質與僅音訊選項生效
- [ ] 設定停用 yt-dlp 後，上述網址不再走 yt-dlp

---

## 自動解壓 ZIP

- [ ] 設定開啟後，下載的 ZIP 自動解壓到同名子資料夾；單一任務可另行開啟或關閉
- [ ] 日文／中文檔名解壓後正確
- [ ] 加密 ZIP：密碼表含正確密碼時可解壓；沒有時任務提示需要密碼，修復中心可輸入一次性密碼重試
- [ ] log／歷史不含密碼明文

---

## 排程／頁面擷取

- [ ] 具名佇列只在設定的時段內啟動任務（含跨午夜時段）
- [ ] 完成後動作：通知會顯示；離開／睡眠／關機有 30 秒倒數且可取消
- [ ] 流量配額用盡時暫停，到下一個整點或隔日自動恢復
- [ ] 時段限速檔在對應時段生效
- [ ] 頁面擷取：貼上網頁網址可列出檔案，篩選並勾選後加入佇列

---

## 介面／系統整合

- [ ] 深色與淺色跟隨系統切換，文字與按鈕清楚可讀
- [ ] 視窗縮到最小寬度時，各頁沒有橫向捲動或擠成直排的文字
- [ ] 離線啟動時字型與版面正常
- [ ] 完成／失敗系統通知（可關閉）
- [ ] 系統匣圖示、關閉視窗最小化到系統匣（可關閉）
- [ ] 全域快捷鍵（預設關閉）：`Ctrl/Cmd+Shift+D` 將剪貼簿網址加入佇列；`Ctrl/Cmd+Shift+M` 僅下載音訊
- [ ] 設定匯出後再匯入結果一致，匯出檔不含密碼或 token

---

## MCP

- [ ] 設定未啟用時 `uv run udl mcp` 拒絕啟動；啟用後 Claude Desktop／Cursor 可連線
- [ ] 可加入下載、列出佇列、暫停／繼續／取消、搜尋歷史
- [ ] 指定下載目錄以外的輸出路徑會被拒絕；回應不含帳密或 cookie

---

## 簽核

| 欄位 | 內容 |
|------|------|
| 測試者 | |
| 平台／建置 | |
| 日期 | |
| 結果摘要 | |
