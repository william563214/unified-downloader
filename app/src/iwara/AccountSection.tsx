import { useCallback, useEffect, useState } from "react";
import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import { humanizeError } from "../errors";

type AccountInfo = {
  logged_in?: boolean;
  username?: string | null;
  name?: string | null;
  email?: string | null;
  user_id?: string | null;
  ok?: boolean;
  error?: string;
  // the account could not be checked, but the login is kept
  warning?: string | null;
};

type Props = {
  cloudflareBypass: boolean;
  downloadDir?: string;
  showImport?: boolean;
  onImported?: () => void;
};

export function AccountSection({
  cloudflareBypass,
  downloadDir,
  showImport = false,
  onImported,
}: Props) {
  const [account, setAccount] = useState<AccountInfo | null>(null);
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [byToken, setByToken] = useState(false);
  const [token, setToken] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    setBusy(true);
    setError(null);
    try {
      const info = await invoke<AccountInfo>("iwara_whoami", {
        cloudflareBypass,
      });
      setAccount(info);
      const problem = info.error || info.warning;
      if (problem) setError(humanizeError(problem));
    } catch (e) {
      setError(humanizeError(String(e)));
    } finally {
      setBusy(false);
    }
  }, [cloudflareBypass]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  useEffect(() => {
    const ended = () => {
      setAccount({ logged_in: false });
      setMessage(null);
      setError(humanizeError(null, "iwara_login_expired"));
    };
    const unlisten = [
      listen("iwara-login-expired", ended),
      // a download found out
      listen<{ line: { code?: string } }>("udl-event", (event) => {
        if (event.payload.line.code === "iwara_login_expired") ended();
      }),
    ];
    return () => {
      for (const stop of unlisten) void stop.then((off) => off());
    };
  }, []);

  async function doLogin() {
    if (byToken && !token.trim()) {
      setError("請先貼上 Token");
      return;
    }
    if (!byToken && (!email.trim() || !password)) {
      setError("請輸入帳號與密碼");
      return;
    }
    setBusy(true);
    setError(null);
    setMessage(null);
    try {
      const result = await invoke<{ ok?: boolean; account?: AccountInfo; error?: string }>(
        byToken ? "iwara_login_token" : "iwara_login",
        byToken
          ? { token, cloudflareBypass }
          : { email: email.trim(), password, cloudflareBypass },
      );
      if (result?.error) {
        setError(humanizeError(result.error));
        return;
      }
      setPassword("");
      setToken("");
      setByToken(false);
      if (result?.account) {
        setAccount({ ...result.account, logged_in: true });
        if (result.account.warning) setError(humanizeError(result.account.warning));
      } else {
        await refresh();
      }
      setMessage("已登入；憑證僅存在作業系統鑰匙圈");
    } catch (e) {
      setError(humanizeError(String(e)));
    } finally {
      setBusy(false);
    }
  }

  async function doLogout() {
    setBusy(true);
    setError(null);
    setMessage(null);
    try {
      const result = await invoke<{ error?: string }>("iwara_logout", {});
      if (result?.error) {
        setError(humanizeError(result.error));
        return;
      }
      setAccount({ logged_in: false });
      setMessage("已登出並清除鑰匙圈中的 Iwara 憑證");
    } catch (e) {
      setError(humanizeError(String(e)));
    } finally {
      setBusy(false);
    }
  }

  async function importFollowing(withSync: boolean) {
    setBusy(true);
    setError(null);
    setMessage(null);
    try {
      const result = await invoke<{
        added?: number;
        updated?: number;
        fetched?: number;
        sync?: { new_total?: number; enqueued_total?: number };
        error?: string;
      }>("iwara_import_following", {
        cloudflareBypass,
        sync: withSync,
        output: downloadDir || null,
      });
      if (result.error) {
        setError(humanizeError(result.error));
        return;
      }
      const parts = [
        `已取得 ${result.fetched ?? 0} 位`,
        `新增 ${result.added ?? 0}`,
        `更新 ${result.updated ?? 0}`,
      ];
      if (result.sync) {
        parts.push(
          `同步新內容 ${result.sync.new_total ?? 0}／入佇列 ${result.sync.enqueued_total ?? 0}`,
        );
      }
      setMessage(parts.join(" · "));
      onImported?.();
    } catch (e) {
      setError(humanizeError(String(e)));
    } finally {
      setBusy(false);
    }
  }

  const loggedIn = Boolean(account?.logged_in);

  return (
    <div className="iwara-account">
      <h3>Iwara 帳號</h3>
      <p className="hint">
        憑證與 token 只寫入作業系統鑰匙圈（udl.secrets），不會寫入設定檔。
      </p>
      {loggedIn ? (
        <p className="muted">
          已登入：{account?.name || account?.username || account?.email || "帳號"}
          {account?.username ? ` (@${account.username})` : ""}
        </p>
      ) : (
        <p className="muted">尚未登入（公開內容仍可瀏覽／下載）</p>
      )}

      {!loggedIn && byToken ? (
        <>
          <p className="hint">
            用電腦瀏覽器登入 www.iwara.tv，按 F12 開啟開發者工具，到「應用程式」（Firefox
            為「儲存空間」）→「本機儲存空間」→ https://www.iwara.tv，複製 <code>token</code>{" "}
            的值（不是 accessToken）貼到下方。Token 等同密碼，請勿分享；過期後需重新貼上。先前保存的
            Iwara 帳號密碼會被移除。
          </p>
          <div className="settings-grid">
            <label className="field compact">
              <span>Token</span>
              <input
                type="password"
                autoComplete="off"
                value={token}
                onChange={(e) => setToken(e.target.value)}
                disabled={busy}
              />
            </label>
          </div>
        </>
      ) : null}
      {!loggedIn && !byToken ? (
        <div className="settings-grid">
          <label className="field compact">
            <span>Email／使用者名稱</span>
            <input
              autoComplete="username"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              disabled={busy}
            />
          </label>
          <label className="field compact">
            <span>密碼</span>
            <input
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              disabled={busy}
            />
          </label>
        </div>
      ) : null}

      <div className="row-actions">
        {loggedIn ? (
          <button type="button" className="ghost" disabled={busy} onClick={() => void doLogout()}>
            登出
          </button>
        ) : (
          <>
            <button
              type="button"
              className="primary"
              disabled={busy}
              onClick={() => void doLogin()}
            >
              登入
            </button>
            <button
              type="button"
              className="ghost"
              disabled={busy}
              onClick={() => {
                setByToken(!byToken);
                setToken("");
                setError(null);
              }}
            >
              {byToken ? "改用帳號密碼" : "改用 Token 登入"}
            </button>
          </>
        )}
        <button type="button" className="ghost" disabled={busy} onClick={() => void refresh()}>
          檢查工作階段
        </button>
        {showImport && loggedIn ? (
          <>
            <button
              type="button"
              className="ghost"
              disabled={busy}
              onClick={() => void importFollowing(false)}
            >
              匯入 Following
            </button>
            <button
              type="button"
              className="primary"
              disabled={busy}
              onClick={() => void importFollowing(true)}
            >
              匯入並同步
            </button>
          </>
        ) : null}
      </div>

      {message ? <p className="muted">{message}</p> : null}
      {error ? <p className="error-text">{error}</p> : null}
    </div>
  );
}
