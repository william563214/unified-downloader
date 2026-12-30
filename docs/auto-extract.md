# 下載後自動解壓 ZIP

預設**關閉**。下載完成且校驗／掃毒 hook（若有設定）通過後，可將 ZIP 解壓到同目錄旁資料夾。

僅使用 Python 標準庫 `zipfile`（不新增依賴）。加密成員僅支援傳統 ZipCrypto，AES 加密會回報不支援；不破解、不做字典攻擊。

## 偵測

- 檔名以 `.zip` 結尾，或
- 檔名沒有副檔名，或結尾看不出類型（`.bin`、`.php`、`.asp`、`.aspx`、`.jsp`、`.cgi`、`v1.2` 這類純數字），且內容是完整的 ZIP（檔頭 magic bytes 為 `PK\x03\x04`）。數字結尾會再看前一段：`pack.zip.1` 會解壓，`report.docx.2` 不會

`.docx`、`.epub`、`.apk`、`.cbz` 等本身就是 ZIP 格式的檔案不會被解壓。分割壓縮檔的其中一段（如 `big.zip.001`）也不會。

## CLI

```bash
udl get URL -o DIR --auto-extract --json
udl get URL -o DIR --no-auto-extract
udl get URL -o DIR --auto-extract --extract-to subfolder   # 預設：archive 同名子資料夾
udl get URL -o DIR --auto-extract --extract-to same_folder
udl get URL -o DIR --auto-extract --extract-delete-zip     # 成功後刪原 ZIP（預設關）
udl get URL -o DIR --auto-extract --extract-max-uncompressed 4294967296 --extract-max-ratio 100
udl get URL -o DIR --auto-extract --extract-password-mode list
udl get URL -o DIR --auto-extract --extract-password-mode single --extract-password '…'
udl get URL -o DIR --auto-extract --extract-password-mode off
udl get URL -o DIR --auto-extract --no-extract-promote-password
```

### 有序密碼表（僅 udl.secrets）

```bash
udl zip-passwords list --json          # 不輸出明文
udl zip-passwords add 'secret' --label home
udl zip-passwords set <id> --password 'new' --label work
udl zip-passwords remove <id>
udl zip-passwords reorder id1,id2,id3
udl zip-passwords clear
```

修復中心重試：

```bash
udl repair fix retry-extract --issues '[…]' --extract-password '…' \
  --add-password-to-list --password-label home --json
```

## 設定（udl.config.json）

```json
{
  "auto_extract_zip": false,
  "extract_to": "subfolder",
  "extract_delete_zip": false,
  "extract_max_uncompressed": 4294967296,
  "extract_max_ratio": 100.0,
  "extract_promote_password": true
}
```

密碼**從不**寫入此檔；只存在 `udl.secrets` 鍵 `zip.passwords`（舊鍵 `zip.password` 會遷移進清單）。Windows 的單筆長度有限，因此 `zip.passwords` 只放順序與標籤，每組密碼各存一筆 `zip.passwords.<id>`。

## 安全

| 防護 | 行為 |
|------|------|
| Zip-slip | 拒絕 `..`、絕對路徑、跳脫目標目錄 |
| Symlink | 拒絕 Unix symlink 成員 |
| Zip bomb | 未壓縮總大小與壓縮比上限（可設定） |
| 加密 ZIP | 依有序密碼表嘗試；上限＝清單長度；失敗 `needs_password` |
| 既有檔案 | 同名子資料夾已有內容時改用 `名稱 (1)` 資料夾；同名檔案（含只差大小寫）改存為 `名稱 (1)`，不覆寫 |
| 損毀成員 | 中途失敗時移除這次寫出的檔案與資料夾，也不刪除原 ZIP |
| Windows 檔名 | 不能使用的字元（如 `:`、`?`）改為 `_`，並避開保留名稱 |

歷史／事件僅可記 `extracted with password N of M`（或同等訊息），**永不**記錄明文密碼。

## 檔名編碼

1. ZIP UTF-8 flag（bit 11）→ UTF-8  
2. 否則以 cp437 還原位元組，再嘗試 utf-8／cp932／gbk／cp950（日／簡中／繁中檔名常見）。

舊格式沒有標示編碼，只能推測，以下檔名仍可能解錯：

- 部分繁中檔名（如 `第01話`）會判斷成簡中；單一漢字緊接在英文字母後的繁中檔名（如 `A面`）也無法辨識
- 只有半形片假名、且濁音、長音或小字少於兩個的日文檔名（如 `ﾌｧｲﾙ`）會判斷成簡中；半形片假名後面接一個漢字或全形數字時（如 `ﾗｲﾌﾞ１`）也可能如此
- 全大寫且含 Ñ 的西班牙文檔名（如 `ÑOÑO`、`ÑANDU`）會判斷成繁中
- 含有 GB2312 以外罕用字的簡中檔名

## 事件

見 `docs/events.md`：`extracting`／`extracted`／`failed`（`phase=extract`）。失敗亦發 `error`，並寫入歷史 `extra.extract`；修復中心可 `retry-extract`。

成功後刪除原 ZIP 時，若把校驗或掃毒排在解壓之後，會等檢查都通過才刪除；檢查失敗則保留 ZIP，工作以錯誤結束。刪除後的步驟會略過這個 ZIP。解出的檔案在解壓時已套用分類規則與搬移模板。

## 分類規則 hook（#27）

解壓成功後呼叫 `after_extract_classify_hook`：以有效分類規則（網站／自訂／副檔名）依檔名類型與來源 URL 移動解壓成員到下載根目錄下的目標資料夾。分類失敗不影響解壓結果（best-effort）。詳見 `docs/naming-rules.md`。

## GUI

- 設定 →「自動解壓 ZIP」：全域開關、位置、刪除原檔、bomb 上限、成功後置頂密碼  
- 設定 →「ZIP 密碼表」：新增／編輯／排序／刪除（密文只走 keychain）  
- 新增下載：解壓覆寫 inherit／on／off；密碼模式 list／single／off  
- 佇列顯示「解壓中」；失敗可開修復中心一次性密碼重試，並可選加入清單  
