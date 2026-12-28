"""Iwara account session: login, token refresh, keychain storage.

Ported / adapted from Moeary/IwaraTool ``app/core/api/client.py`` login
and ``users.py`` following endpoints (MIT; see root NOTICE).

Credentials and tokens live only in ``udl.secrets`` (OS keychain / secure
file fallback). Never log email, password, or token values.
"""

from __future__ import annotations

import base64
import json
import re
import time
from dataclasses import dataclass
from typing import Any

from requests import Session

from udl.extractors.iwara import (
    _make_session,
    iwara_access_error,
    iwara_api,
    iwara_api_alt,
    iwara_timeout,
    raise_if_cloudflare,
)
from udl.secrets import delete_secret, get_secret, set_secret

# well-known keychain keys (lowercase per project convention)
iwara_email_key = "iwara.email"
iwara_password_key = "iwara.password"
iwara_user_token_key = "iwara.user_token"
iwara_access_token_key = "iwara.access_token"

# refresh a bit before JWT exp to avoid race with in-flight requests
_token_skew_seconds = 120


class iwara_auth_error(iwara_access_error):
    """login / token / session failures (message safe to show; no secrets)."""


class iwara_login_expired(iwara_auth_error):
    """Iwara no longer accepts the stored login; it has been cleared."""

    def __init__(self) -> None:
        super().__init__("iwara_login_expired", "Iwara ended this login; log in again")


def _unreachable(detail: str) -> iwara_auth_error:
    return iwara_auth_error(
        "iwara_unreachable", f"Iwara did not answer properly ({detail}); the login is kept"
    )


@dataclass
class iwara_account:
    """safe public profile for whoami / GUI (no tokens)."""

    user_id: str | None = None
    username: str | None = None
    name: str | None = None
    email: str | None = None
    logged_in: bool = False
    # why the account could not be checked although the login is kept
    warning: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "logged_in": self.logged_in,
            "user_id": self.user_id,
            "username": self.username,
            "name": self.name,
            "email": self.email,
            "warning": self.warning,
        }


def _b64url_json(segment: str) -> dict[str, Any] | None:
    raw = segment.encode("ascii")
    pad = b"=" * ((4 - len(raw) % 4) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(raw + pad).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def jwt_payload(token: str) -> dict[str, Any] | None:
    parts = (token or "").strip().split(".")
    if len(parts) < 2:
        return None
    return _b64url_json(parts[1])


def token_expired(token: str | None, *, skew: int = _token_skew_seconds) -> bool:
    if not token:
        return True
    payload = jwt_payload(token)
    if not payload:
        # opaque token without exp — treat as usable until API rejects
        return False
    exp = payload.get("exp")
    try:
        exp_i = int(exp)
    except (TypeError, ValueError):
        return False
    return exp_i <= int(time.time()) + int(skew)


_re_pasted_token = re.compile(r"(?:Bearer\s+)?([\w-]+\.[\w-]+\.[\w-]+)", re.ASCII | re.I)


def pasted_token(text: str) -> str | None:
    """the JWT in text copied from a browser, which may add quotes or ``Bearer``."""
    match = _re_pasted_token.fullmatch((text or "").strip().strip("\"'").strip())
    return match[1] if match else None


def _api_message(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    for key in ("message", "error", "msg"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _login_failure(message: str, status: int) -> iwara_auth_error:
    compact = (message or "").lower()
    if "invalidlogin" in compact:
        return iwara_auth_error("iwara_bad_login", "invalid username/email or password")
    if "too many" in compact or status == 429:
        return iwara_auth_error("iwara_rate_limited", "too many login attempts; wait and retry")
    if 400 <= status < 500 and message:
        return iwara_auth_error("iwara_login_refused", f"Iwara refused the login (HTTP {status})")
    return _unreachable(f"HTTP {status}")


def _token_rejected(status: int, data: Any) -> bool:
    """True when Iwara itself judged the token; a revoked one gets 403 errors.forbidden."""
    if not isinstance(data, dict):
        return False
    return status == 401 or (
        status in (400, 403)
        and _api_message(data).lower()
        in {
            "errors.forbidden",
            "errors.invalidtoken",
            "errors.invalidrefreshtoken",
            "errors.expiredtoken",
            "errors.tokenexpired",
        }
    )


def stored_email() -> str | None:
    value = get_secret(iwara_email_key)
    return value.strip() if value and value.strip() else None


def clear_iwara_secrets() -> None:
    for key in (
        iwara_email_key,
        iwara_password_key,
        iwara_user_token_key,
        iwara_access_token_key,
    ):
        delete_secret(key)


def _store_tokens(*, email: str, password: str, user_token: str, access_token: str) -> None:
    set_secret(iwara_email_key, email)
    set_secret(iwara_password_key, password)
    set_secret(iwara_user_token_key, user_token)
    set_secret(iwara_access_token_key, access_token)


def _send_json(
    session: Session,
    method: str,
    url: str,
    *,
    bearer: str | None = None,
    **kwargs: Any,
) -> tuple[int, Any]:
    """status and parsed JSON, or None when something other than the API answered."""
    headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
    try:
        resp = session.request(method, url, headers=headers, timeout=iwara_timeout, **kwargs)
    except OSError as exc:  # both requests and curl_cffi errors
        # the type only: the text may name the proxy
        raise _unreachable(type(exc).__name__) from None
    try:
        raise_if_cloudflare(resp)
        try:
            data: Any = resp.json()
        except ValueError:
            data = None
        return resp.status_code, data
    finally:
        resp.close()


def login(
    email: str,
    password: str,
    *,
    use_cloudflare_bypass: bool = False,
    session: Session | None = None,
) -> iwara_account:
    """email/password → user token → access token; persist via udl.secrets."""
    credential = (email or "").strip()
    secret = password or ""
    if not credential or not secret:
        raise iwara_auth_error("iwara_bad_login", "email/username and password are required")

    owns = session is None
    sess = session or _make_session(use_cloudflare_bypass=use_cloudflare_bypass)
    try:
        status, data = _send_json(
            sess,
            "POST",
            f"{iwara_api}/user/login",
            json={"email": credential, "password": secret},
        )
        user_token = data.get("token") if isinstance(data, dict) else None
        if not (200 <= status < 300 and isinstance(user_token, str) and user_token.strip()):
            raise _login_failure(_api_message(data), status)
        user_token = user_token.strip()
        access = refresh_access_token(
            user_token,
            session=sess,
            use_cloudflare_bypass=use_cloudflare_bypass,
        )
        _store_tokens(
            email=credential,
            password=secret,
            user_token=user_token,
            access_token=access,
        )
        return whoami(
            access_token=access,
            session=sess,
            use_cloudflare_bypass=use_cloudflare_bypass,
        )
    finally:
        if owns:
            sess.close()


def login_with_token(
    text: str,
    *,
    use_cloudflare_bypass: bool = False,
    session: Session | None = None,
) -> iwara_account:
    """sign in with the ``token`` a signed-in browser keeps; a failure changes nothing."""
    token = pasted_token(text)
    if not token:
        raise iwara_auth_error("iwara_token_invalid", "this is not an Iwara token")
    if token_expired(token):
        raise iwara_auth_error("iwara_token_expired", "this token has expired; copy a new one")
    owns = session is None
    sess = session or _make_session(use_cloudflare_bypass=use_cloudflare_bypass)
    try:
        try:
            access = refresh_access_token(token, session=sess)
        except iwara_login_expired:
            raise iwara_auth_error(
                "iwara_token_invalid", "Iwara did not accept this token; copy `token` again"
            ) from None
        # a saved password may belong to another account and would sign in to it later
        delete_secret(iwara_email_key)
        delete_secret(iwara_password_key)
        return whoami(access_token=access, session=sess)
    finally:
        if owns:
            sess.close()


def refresh_access_token(
    user_token: str,
    *,
    session: Session | None = None,
    use_cloudflare_bypass: bool = False,
) -> str:
    """POST /user/token with user Bearer → accessToken (media/API bearer).

    Raises ``iwara_login_expired`` when Iwara rejects the token, without
    touching the stored login: the caller knows whose token it was.
    """
    token = (user_token or "").strip()
    if not token:
        raise iwara_auth_error("iwara_token_invalid", "missing user token")
    owns = session is None
    sess = session or _make_session(use_cloudflare_bypass=use_cloudflare_bypass)
    try:
        status, data = _send_json(
            sess,
            "POST",
            f"{iwara_api}/user/token",
            json={},
            bearer=token,
        )
        if _token_rejected(status, data):
            raise iwara_login_expired()
        data = data if isinstance(data, dict) else {}
        access = data.get("accessToken") or data.get("token")
        if not (200 <= status < 300 and isinstance(access, str) and access.strip()):
            raise _unreachable(f"HTTP {status}")
        access = access.strip()
        set_secret(iwara_access_token_key, access)
        set_secret(iwara_user_token_key, token)
        return access
    finally:
        if owns:
            sess.close()


def logout() -> None:
    clear_iwara_secrets()


def _end_login(user_token: str | None) -> iwara_login_expired:
    """clear the stored login, unless another process has signed in meanwhile."""
    if get_secret(iwara_user_token_key) == user_token:
        clear_iwara_secrets()
    return iwara_login_expired()


def ensure_access_token(
    *,
    use_cloudflare_bypass: bool = False,
    session: Session | None = None,
    rejected: str | None = None,
) -> str | None:
    """return a usable access token from keychain, or None when nobody is logged in.

    ``rejected`` is an access token the API refused, to be replaced. A login that
    has run out is renewed with the saved password. One that Iwara revoked is
    cleared and raises ``iwara_login_expired``. Anything else that goes wrong
    raises ``iwara_access_error`` and leaves the login alone.
    """
    access = get_secret(iwara_access_token_key)
    if access and access.strip() != rejected and not token_expired(access):
        return access.strip()

    user_token = get_secret(iwara_user_token_key)
    email = get_secret(iwara_email_key)
    password = get_secret(iwara_password_key)
    if not (access or user_token or (email and password)):
        return None

    owns = session is None
    sess = session or _make_session(use_cloudflare_bypass=use_cloudflare_bypass)
    try:
        if user_token and not token_expired(user_token):
            try:
                return refresh_access_token(user_token, session=sess)
            except iwara_login_expired:
                raise _end_login(user_token) from None
        if not (email and password):
            raise _end_login(user_token)
        try:
            login(email, password, session=sess)
        except iwara_auth_error as exc:
            if exc.code in {"iwara_bad_login", "iwara_login_expired"}:
                raise _end_login(user_token) from None
            raise
        access = get_secret(iwara_access_token_key)
        return access.strip() if access else None
    finally:
        if owns:
            sess.close()


def whoami(
    *,
    access_token: str | None = None,
    session: Session | None = None,
    use_cloudflare_bypass: bool = False,
) -> iwara_account:
    """validate session and return a safe account summary.

    When Iwara cannot be asked the account stays logged in, with a ``warning``.
    """
    owns = session is None
    sess = session or _make_session(use_cloudflare_bypass=use_cloudflare_bypass)
    token = (access_token or "").strip() or None
    warning: str | None = None
    data: Any = None
    try:
        try:
            token = token or ensure_access_token(session=sess)
            if not token:
                return iwara_account(logged_in=False, email=stored_email())
            status, data = _send_json(sess, "GET", f"{iwara_api}/user", bearer=token)
            if status == 401:
                token = ensure_access_token(session=sess, rejected=token) or token
                status, data = _send_json(sess, "GET", f"{iwara_api}/user", bearer=token)
            if not (200 <= status < 300) or not isinstance(data, dict):
                raise _unreachable(f"HTTP {status}")
        except iwara_login_expired:
            raise
        except iwara_access_error as exc:
            warning = str(exc)
            # what the token itself says about the account
            data = jwt_payload(token or "") or {}
    finally:
        if owns:
            sess.close()

    user_obj = data.get("user") if isinstance(data.get("user"), dict) else data
    username = str(user_obj.get("username") or data.get("username") or "").strip() or None
    name = str(user_obj.get("name") or data.get("name") or "").strip() or username
    user_id = str(user_obj.get("id") or data.get("id") or data.get("sub") or "").strip() or None
    return iwara_account(
        logged_in=True,
        user_id=user_id,
        username=username,
        name=name,
        email=stored_email(),
        warning=warning,
    )


def list_following(
    user_id: str,
    *,
    access_token: str | None = None,
    max_pages: int = 100,
    use_cloudflare_bypass: bool = False,
    session: Session | None = None,
) -> list[dict[str, Any]]:
    """fetch users followed by ``user_id`` (requires login)."""
    uid = (user_id or "").strip()
    if not uid:
        raise iwara_auth_error("iwara_login_required", "missing user id")
    owns = session is None
    sess = session or _make_session(use_cloudflare_bypass=use_cloudflare_bypass)
    try:
        token = (access_token or "").strip() or ensure_access_token(
            use_cloudflare_bypass=use_cloudflare_bypass,
            session=sess,
        )
        if not token:
            raise iwara_auth_error("iwara_login_required", "login required to list following")

        users: list[dict[str, Any]] = []
        last_error: iwara_auth_error | None = None
        for root in (iwara_api, iwara_api_alt):
            users = []
            had_response = False
            for page in range(max(1, int(max_pages))):
                try:
                    status, data = _send_json(
                        sess,
                        "GET",
                        f"{root}/user/{uid}/following",
                        bearer=token,
                        params={"page": page, "limit": 50},
                    )
                except iwara_auth_error as exc:
                    last_error = exc
                    users = []
                    break
                had_response = True
                if status == 401:
                    token = ensure_access_token(session=sess, rejected=token) or token
                    status, data = _send_json(
                        sess,
                        "GET",
                        f"{root}/user/{uid}/following",
                        bearer=token,
                        params={"page": page, "limit": 50},
                    )
                if not (200 <= status < 300) or not isinstance(data, dict):
                    last_error = _unreachable(f"HTTP {status}")
                    users = []
                    break
                results = data.get("results", [])
                if not isinstance(results, list) or not results:
                    break
                for item in results:
                    if isinstance(item, dict):
                        users.append(item)
                if len(results) < 50:
                    break
            if had_response and not last_error:
                return users
            if had_response and users:
                return users
        if users:
            return users
        raise last_error or _unreachable("following list")
    finally:
        if owns:
            sess.close()


def normalize_following_entry(item: dict[str, Any]) -> dict[str, str] | None:
    """map a following API row to author username / id / display name."""
    user = item.get("user") if isinstance(item.get("user"), dict) else item
    if not isinstance(user, dict):
        return None
    username = str(user.get("username") or "").strip()
    if not username:
        return None
    name = str(user.get("name") or username).strip() or username
    user_id = str(user.get("id") or "").strip()
    return {
        "username": username,
        "name": name,
        "user_id": user_id,
    }
