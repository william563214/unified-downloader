# Iwara 瀏覽／訂閱／帳號（v0.6）

對齊 Moeary/IwaraTool（MIT；上游 commit 見根目錄 `NOTICE`）。

- **v0.6-A**：公開搜尋／標籤／作者／播放清單／首頁、本機訂閱、篩選、預覽
- **v0.6-B**：帳號登入（email／password → token）、OS keychain、私有／好友可見片、Following 匯入＋批次同步

## 帳號（v0.6-B）

```bash
udl iwara login [--email E] [--password P] --json
udl iwara login --token-stdin          # 貼上瀏覽器的 Token；也可由 stdin 傳入
udl iwara logout --json
udl iwara whoami --json
udl iwara import-following [--sync -o DIR] --json
```

- 登入後會把 **email／password／user token／access token** 寫入 `udl.secrets`（OS keychain；無後端時才用 mode-0600 檔案後備）。**不會**寫進 `settings.json` 或日誌。
- **Token 登入**：帳密登入被 Cloudflare 擋下、瀏覽器卻能登入時使用。在電腦瀏覽器登入 www.iwara.tv，按 F12 → 「應用程式」（Firefox 為「儲存空間」）→「本機儲存空間」，複製 `token` 的值（不是 `accessToken`）。Token 等同密碼；保存位置與帳密相同，登入成功後會移除先前保存的帳密，過期後需重新貼上。Token 只經 stdin 傳給核心，不放在命令列參數。
- Access token 過期時會用 user token 呼叫 `POST /user/token` 刷新；user token 到期則用保存的帳密重新登入，沒有帳密就登出。
- **登入被 Iwara 作廢**（刷新時回 401 或 `errors.forbidden`）：清除本機登入資料並提示重新登入，不會自動用帳密重登。斷線、逾時、5xx、429 與 Cloudflare 攔截只回報錯誤，登入資料不動。
- CLI／GUI 下載與 browse／search／preview／sync 在未傳 `--token` 時會自動帶上 keychain session，因此帳號可見的私有／好友影片與搜尋結果會反映登入態。
- Cloudflare bypass 仍為 opt-in（`--cloudflare-bypass`／設定），預設關閉。

## 連線與 403

API 與登入請求用 curl_cffi 以 Chrome 的 TLS 握手連線，無法載入時退回 requests。影片等檔案仍走共用下載引擎。代理沿用設定。

| 情況 | 錯誤碼 | 做法 |
|---|---|---|
| Cloudflare 要求真人驗證 | `cloudflare_challenge` | 換網路或代理節點；只有登入被擋時改用 Token 登入 |
| Cloudflare 封鎖目前網路 | `cloudflare_blocked` | 同上 |
| Iwara 本身拒絕 | `iwara_forbidden` | 用有權限的帳號登入 |

不會自動通過真人驗證，也不會更換 IP 或輪替代理。解析播放清單或作者頁時遇到前兩種情況，整個任務會失敗並可重試，不會當成影片不可下載而略過。

## CLI（瀏覽／訂閱）

```bash
udl iwara search KEYWORD [--type videos|users|playlists] [--sort …] [--rating all|ecchi|general] --json
udl iwara tag TAG [--sort date|trending|popularity|views|likes] [--rating …] --json
udl iwara author USERNAME [--sort …] [--rating …] --json
udl iwara playlist PLAYLIST_ID --json
udl iwara home [--sort …] [--rating …] --json
udl iwara preview VIDEO_ID --json
udl iwara enqueue VIDEO_ID… -o DIR --json

udl iwara subscribe TARGET [--kind auto|author|playlist] --json
udl iwara subscriptions --json
udl iwara unsubscribe ID --json
udl iwara sync -o DIR --json
udl iwara new [--mark-seen] --json

udl iwara section-add NAME --kind home|search|tag|author|playlist [--value …] --json
udl iwara sections --json
udl iwara section-fetch ID --json
udl iwara section-remove ID --json
```

共用篩選旗標（browse／batch）：`--min-likes`、`--max-likes`、`--min-views`、`--max-views`、`--date-from`、`--date-to`、`--include-tags`、`--exclude-tags`、`--title`、`--title-mode all|any`。

結果預設會標註 `local_status`：`downloaded`／`queued`／`not_downloaded`（讀 SQLite history + 持久化 queue）。`--no-status` 可關閉。

## 訂閱同步

- 本機訂閱作者／播放清單（SQLite `iwara_subscriptions`）。
- `udl iwara import-following` 把帳號 Following 寫入同一張表；`--sync -o DIR` 可接著增量入佇列。
- `udl iwara sync -o DIR` 依 `last_seen_video_id` 增量抓新片，套用訂閱篩選後寫入 `iwara_subscription_items`，並可 enqueue。

- 已下載或已在佇列中的影片不會再加入。
- 單一訂閱失敗不影響其他訂閱；讀到一半失敗時，已讀到的影片照常加入，其餘的下次再補。
- 同一個資料庫一次只能有一個同步（介面、「匯入並同步」與終端機的 `udl iwara sync` 都算）。後來的會直接結束並回報 `iwara sync already running`。鎖定檔是資料庫旁的 `udl.sqlite3.iwara-sync`，程序結束時由系統釋放，不必手動刪除。

### 自動同步（GUI）

在「設定 → 帳號 · Iwara → 訂閱自動同步」選擇間隔，預設關閉。沿用手動同步的邏輯與各訂閱的篩選條件。

- 只在程式開啟時執行，不會安裝背景服務。每 30 秒檢查一次是否到期，檢查時只讀狀態檔，不啟動核心。
- 間隔跨啟動累計。啟動時已到期，約 30 秒後同步一次；錯過多次也只補一次。從未同步過視為已到期。
- 手動同步也會重新計時；全部失敗的手動同步則不影響原定時間。
- 自動同步失敗時，要等下一個間隔才會再試。
- 系統時間被往回調、上次同步變成未來時間時，視為已到期。
- 沒有設定下載目錄時不執行。
- 終端機的 `udl iwara sync` 不會更新介面上的時間與結果。

設定值是 `settings.json` 的 `iwaraAutoSyncMinutes`（分鐘，0 為關閉；不在選單內的值視為關閉）。上次同步的時間與結果存在同目錄的 `iwara-sync.json`，資料庫結構沒有改變。

## 修復中心（Iwara）

過期下載 URL 不需站點專用修補：對缺失／半成品／hash 不符的 history 列執行 `udl repair fix requeue`（GUI「修復」→ 重新入佇列）即可。佇列重跑時 extractor 會重新 resolve，並自動使用 keychain session（含私有片）。

## GUI

- **設定 → Iwara**：畫質、Cloudflare、訂閱自動同步、帳號登入／登出／檢查工作階段
- **Iwara → 訂閱**：匯入 Following、匯入並同步、本機訂閱列表、新內容
- **Iwara → 瀏覽／首頁**：瀏覽網格、SFW／NSFW、自訂區塊、HTML5 預覽

## 已知限制

- 部分網路對 `api.iwara.tv` 會收到 Cloudflare 403，改用 curl_cffi 也不一定能通過；登入與私有片需用本人帳號實測。
- 預覽依賴遠端 `view`／`download` URL；若被防盜鏈或 CF 擋下，播放器會失敗但不影響入佇列下載。
- 時長篩選列於 ROADMAP 後續開發。
