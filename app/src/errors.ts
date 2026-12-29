/** Map udl / sidecar errors to zh-TW strings for the queue UI. */

const code_messages: Record<string, string> = {
  unsupported: "此網址尚未支援或無法辨識",
  resolve_failed: "解析失敗，請確認連結是否有效",
  download_failed: "下載失敗，請稍後重試",
  ffmpeg_missing: "找不到 FFmpeg，請至設定下載或指定路徑",
  ffmpeg_provision_failed: "FFmpeg 自動下載失敗，請檢查網路後重試",
  merge_failed: "影音合併失敗（FFmpeg）",
  login_required: "需要登入才能取得此內容（本應用不繞過付費牆）",
  paywall: "此內容受付費／大會員限制，無法下載",
  region_locked: "此內容有地區限制，無法下載",
  cloudflare: "遇到 Cloudflare 挑戰；可在設定中選用繞過（預設關閉）",
  cloudflare_challenge:
    "Cloudflare 要求真人驗證，程式無法代為通過。請換一個網路或代理節點；若只有登入被擋，可改用 Token 登入",
  cloudflare_blocked:
    "Cloudflare 封鎖了目前的網路。請換一個網路或代理節點；若只有登入被擋，可改用 Token 登入",
  iwara_forbidden:
    "Iwara 不允許目前的身分檢視此內容；若為私有或好友限定，請登入有權限的帳號",
  iwara_login_expired: "Iwara 登入已失效並已登出，請重新登入",
  iwara_login_required: "請先登入 Iwara",
  iwara_unreachable: "連不上 Iwara 或沒有正常回應，請檢查網路或代理後重試；登入狀態不受影響",
  iwara_bad_login: "Iwara 帳號或密碼錯誤",
  iwara_login_refused: "Iwara 拒絕這次登入，請稍後再試或改用 Token 登入",
  iwara_rate_limited: "Iwara 暫時限制了請求次數，請稍後再試",
  iwara_busy: "另一個程序正在更新 Iwara 登入，請稍後再試",
  iwara_login_changed: "處理途中已登出 Iwara，請重試",
  iwara_token_invalid:
    "Iwara 不接受這個 Token，請在已登入的瀏覽器重新複製 token 的值（不是 accessToken）",
  iwara_token_expired: "這個 Token 已過期，請在瀏覽器重新登入後再複製",
  mega_tool_missing: "找不到 MEGA 工具，請安裝 megatools 或 MEGAcmd（或改用內建後端）",
  mega_quota: "MEGA 傳輸配額已用盡，請等待重置（不支援繞過）",
  mega_integrity: "MEGA 檔案完整性檢查失敗（CBC-MAC）",
  mega_auth: "MEGA 登入或工作階段失效",
  mega_link: "MEGA 連結無效或缺少金鑰",
  mega_api_error: "MEGA API 錯誤",
  gallerydl_tool_missing:
    "找不到 gallery-dl，請安裝（pip/brew）或在設定指定路徑；發行版可能已附獨立程式",
  gallerydl_disabled: "gallery-dl 備援已停用",
  ytdlp_tool_missing:
    "找不到 yt-dlp，請至設定下載官方 binary 或安裝／指定路徑",
  ytdlp_disabled: "yt-dlp 備援已停用",
  ytdlp_provision_failed: "yt-dlp 自動下載失敗，請檢查網路後重試",
  cancelled: "已取消",
  checksum_mismatch: "校驗碼不符",
  hook_failed: "下載後掃毒／指令失敗",
  extract_failed: "ZIP 解壓失敗",
  needs_password: "ZIP 需要密碼",
  zip_slip: "ZIP 含不安全路徑（已拒絕）",
  zip_symlink: "ZIP 含符號連結（已拒絕）",
  zip_bomb: "ZIP 解壓大小／壓縮比超限（已拒絕）",
};

const text_patterns: Array<[RegExp, string]> = [
  [/iwara sync already running/i, "另一個 Iwara 同步正在進行，請稍後再試"],
  [/ffmpeg not found/i, code_messages.ffmpeg_missing],
  [/ffmpeg_missing/i, code_messages.ffmpeg_missing],
  [/checksum mismatch/i, "FFmpeg 校驗失敗，檔案可能損壞或被竄改"],
  [/unsupported/i, code_messages.unsupported],
  [/cloudflare/i, code_messages.cloudflare],
  [/paywall|premium|大会员|大會員/i, code_messages.paywall],
  [/login|cookie|認証|認證/i, code_messages.login_required],
  [/timed?\s*out|timeout/i, "連線逾時，請檢查網路後重試"],
  [/connection|network|dns/i, "網路連線失敗，請稍後重試"],
  [/permission|denied|access/i, "沒有權限存取檔案或資料夾"],
  [/no space|disk/i, "磁碟空間不足"],
];

export function humanizeError(
  message?: string | null,
  code?: string | null,
): string {
  if (code && code_messages[code]) {
    const base = code_messages[code];
    if (message && message.trim() && !message.includes(code)) {
      return `${base}（${message.trim()}）`;
    }
    return base;
  }
  const raw = (message || "").trim();
  if (!raw) return "發生未知錯誤";
  // the core starts these messages with the code
  const named = raw.match(/\b((?:iwara|cloudflare)_[a-z_]+):/);
  if (named && code_messages[named[1]]) return code_messages[named[1]];
  for (const [re, text] of text_patterns) {
    if (re.test(raw)) return text;
  }
  return raw;
}

export function statusLabel(
  status: string,
): string {
  switch (status) {
    case "queued":
      return "排隊中";
    case "running":
    case "active":
      return "下載中";
    case "paused":
      return "已暫停";
    case "merging":
      return "合併中";
    case "extracting":
      return "解壓中";
    case "done":
      return "完成";
    case "error":
      return "失敗";
    case "cancelled":
      return "已取消";
    case "skipped":
      return "已下載（略過）";
    case "downloaded":
      return "已下載，後處理未完成";
    default:
      return status;
  }
}
