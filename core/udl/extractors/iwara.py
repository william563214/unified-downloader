"""Iwara extractor.

Ported / adapted from Moeary/IwaraTool
https://github.com/Moeary/IwaraTool
commit 1e98c96c422a169699c0d16bcab49b8a7f5238d5
License: MIT

Decoupled from PySide6 / QSettings. Public content works without login.
Bearer access token may come from CLI ``--token`` or ``udl.secrets``
session (see ``iwara_auth``). Credentials are never written to plain files.
API requests go through curl_cffi, which connects the way Chrome does; without
it they go through requests. Files keep using the shared download engine.
Cloudflare challenge bypass (cloudscraper) is opt-in and off by default.
"""

from __future__ import annotations

import re
import time
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlparse

from requests import Response, Session
from requests.utils import get_environ_proxies, select_proxy

from udl.extractors.base import extract_result, extracted_file, extractor
from udl.extractors.iwara_xversion import (
    iter_x_versions,
    iwara_xversion_error,
    merge_salts,
    x_version_rotate_hint,
)
from udl.metadata import item_metadata
from udl.network import (
    active_network,
    apply_to_session,
    default_user_agent,
    proxies_for_requests,
)

# api hosts from upstream endpoints.py
iwara_api = "https://api.iwara.tv"
iwara_api_alt = "https://apiq.iwara.tv"
iwara_origin = "https://www.iwara.tv"
# connect, read. curl_cffi takes the sum as the limit for the whole request,
# which 30 s would cut short on a slow proxy; _curl_session ends a stalled one
iwara_timeout = (30.0, 60.0)
iwara_stall_seconds = 30
# one video of a list that keeps answering 5xx: later tries, seconds before each
# round, and how many such videos a list may leave out
iwara_video_retries = 2
iwara_retry_pause = 2.0
iwara_max_skipped = 3
iwara_max_pages = 100
iwara_page_limit = 32
# quality ladder matches upstream VideoApiMixin._pick_download_quality
iwara_qualities = ("Source", "540", "360")
iwara_default_quality = "Source"
iwara_user_agent = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
default_api_headers = {
    "Accept": "application/json, text/plain, */*",
    "Origin": iwara_origin,
    "Referer": f"{iwara_origin}/",
    "X-Site": "www.iwara.tv",
    "User-Agent": iwara_user_agent,
}
invalid_chars = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def sanitize_filename(name: str) -> str:
    cleaned = invalid_chars.sub("_", name).strip().rstrip(".")
    return cleaned or "download.bin"


def matches(url: str) -> bool:
    return iwara_extractor.suitable(url)


def parse_iwara_url(url: str) -> tuple[str, str] | None:
    """return ``(kind, value)`` for video / playlist / user profile urls.

    kind is one of ``video`` ``playlist`` ``user``. Search/tag listing urls
    are out of v0.2 scope.
    """
    parsed = urlparse(url.strip())
    host = (parsed.netloc or "").lower()
    if "iwara.tv" not in host and "iwara.ai" not in host:
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return None
    lower = [p.lower() for p in parts]

    def _next_after(key: str) -> str | None:
        try:
            idx = lower.index(key)
        except ValueError:
            return None
        if idx + 1 >= len(parts):
            return None
        return parts[idx + 1]

    video_id = _next_after("video")
    if video_id:
        return "video", video_id
    playlist_id = _next_after("playlist")
    if playlist_id:
        return "playlist", playlist_id
    username = _next_after("user") or _next_after("profile")
    if username:
        return "user", username
    return None


class iwara_access_error(RuntimeError):
    """the connection or the login failed, which says nothing about the video.

    The message starts with ``code``; the GUI translates by it. Never put a
    token, password or proxy URL in the message.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class iwara_unavailable_error(iwara_access_error):
    """no answer, or one that only says to come back later: 429 and 5xx."""


class iwara_server_error(iwara_unavailable_error):
    """HTTP 5xx: the only failure that one broken video can cause by itself."""

    def __init__(self, status: int) -> None:
        super().__init__("iwara_unreachable", f"Iwara is not working (HTTP {status})")
        self.status = status


class iwara_forbidden_error(RuntimeError):
    """Iwara itself refused: this account may not see the item."""

    code = "iwara_forbidden"


def _curl_session() -> Any | None:
    """a curl_cffi session that connects like Chrome, or None when it cannot load."""
    try:
        from curl_cffi import CurlOpt

        from udl.network.curl_session import curl_session

        session = curl_session(
            impersonate="chrome",
            curl_options={
                CurlOpt.LOW_SPEED_LIMIT: 1,
                CurlOpt.LOW_SPEED_TIME: iwara_stall_seconds,
            },
        )
    except Exception:  # noqa: BLE001 — not installed, or something it needs does not load
        return None
    # curl_cffi sends the User-Agent that matches its handshake
    session.headers.update({k: v for k, v in default_api_headers.items() if k != "User-Agent"})
    # curl reads only the proxy environment variables, never the system settings,
    # and reads them even when no proxy is wanted; "" turns that off
    proxies = proxies_for_requests()
    if proxies is None:
        proxies = get_environ_proxies(iwara_api)
    session.proxies = {"all": select_proxy(iwara_api, proxies) or ""}
    return session


def _make_session(*, use_cloudflare_bypass: bool) -> Any:
    """build HTTP session. cloudscraper only when explicitly enabled."""
    ua = active_network().user_agent
    if use_cloudflare_bypass:
        try:
            import cloudscraper
        except ImportError as exc:
            raise RuntimeError(
                "Iwara Cloudflare bypass requires optional dependency "
                "'cloudscraper' (uv pip install cloudscraper). "
                "Bypass stays off by default."
            ) from exc
        session = cloudscraper.create_scraper(
            browser={"browser": "chrome", "platform": "windows", "mobile": False}
        )
    else:
        session = _curl_session()
        if session is not None:
            if ua and ua != default_user_agent:
                session.headers["User-Agent"] = ua
            return session
        session = Session()
    session.headers.update(default_api_headers)
    apply_to_session(session)
    return session


# Cloudflare names itself in the title of a block page. Programs may instead get
# one line of text, or JSON with this flag.
_cloudflare_block = re.compile(
    r"<title>[^<]*\bcloudflare\b|\A\s*error code: 1\d{3}\b|\"cloudflare_error\"\s*:\s*true", re.I
)


def raise_if_cloudflare(resp: Response) -> None:
    """raise when Cloudflare answered in place of Iwara."""
    challenged = (resp.headers.get("cf-mitigated") or "").lower() == "challenge"
    blocked = False
    if not challenged and resp.status_code == 403:
        text = (resp.text or "")[:4000]
        challenged = "<title>just a moment" in text.lower()
        blocked = bool(_cloudflare_block.search(text))
    if challenged:
        raise iwara_access_error(
            "cloudflare_challenge",
            "Cloudflare asks this network to prove it is a person, which this app cannot do. "
            "Switch to another network or proxy node. If only signing in fails, "
            "sign in with a token from your browser.",
        )
    if blocked:
        raise iwara_access_error(
            "cloudflare_blocked",
            "Cloudflare blocks the current network from Iwara. "
            "Switch to another network or proxy node. If only signing in fails, "
            "sign in with a token from your browser.",
        )


class iwara_extractor(extractor):
    site = "iwara"
    label = "Iwara"
    status = "implemented"
    kind_hint = "video|playlist|profile"
    _VALID_URL = r"(?i)https?://(?:[^/]+\.)?(?:iwara\.tv|iwara\.ai)(?:[/?#]|$|/.*)"

    def __init__(
        self,
        *,
        preferred_quality: str = iwara_default_quality,
        token: str | None = None,
        use_cloudflare_bypass: bool = False,
        extra_salts: Sequence[str] | None = None,
        max_pages: int = iwara_max_pages,
    ) -> None:
        self.preferred_quality = preferred_quality or iwara_default_quality
        # optional override otherwise load from udl.secrets session
        self._token_override = (token or "").strip() or None
        self.token = self._token_override
        self.use_cloudflare_bypass = bool(use_cloudflare_bypass)
        self.extra_salts = tuple(extra_salts or ())
        self.max_pages = max(1, int(max_pages))
        self._login_error: Exception | None = None
        # why the login could not be renewed; a subscription sync stops on it
        self.login_failure: iwara_access_error | None = None
        self._session = _make_session(use_cloudflare_bypass=self.use_cloudflare_bypass)

    def configure(
        self,
        *,
        quality: str | None = None,
        token: str | None = None,
        cloudflare_bypass: bool | None = None,
    ) -> None:
        """apply CLI / GUI options without rebuilding the extractor."""
        if quality:
            self.preferred_quality = quality
        if token is not None:
            self._token_override = token.strip() or None
            self.token = self._token_override
        if cloudflare_bypass is not None and cloudflare_bypass != self.use_cloudflare_bypass:
            self.use_cloudflare_bypass = bool(cloudflare_bypass)
            self._session = _make_session(use_cloudflare_bypass=self.use_cloudflare_bypass)

    def _ensure_session_token(self, *, rejected: str | None = None) -> None:
        """attach keychain access token when no explicit --token override.

        A login that cannot be renewed fails the request. Going on as a guest
        would report private videos as unavailable and hide them from a sync.
        """
        if self._token_override:
            self.token = self._token_override
            return
        from udl.extractors.iwara_auth import ensure_access_token, iwara_login_expired

        if self._login_error is not None:
            raise self._login_error
        try:
            self.token = ensure_access_token(
                use_cloudflare_bypass=self.use_cloudflare_bypass,
                session=self._session,
                rejected=rejected,
            )
        except iwara_access_error as exc:
            self.login_failure = exc
            if isinstance(exc, iwara_login_expired):
                # the stored login is gone now; do not finish this job as a guest
                self._login_error = exc
            raise

    def resolve(
        self,
        url: str,
        *,
        password: str | None = None,
    ) -> extract_result:
        del password
        parsed = parse_iwara_url(url)
        if parsed is None:
            raise ValueError(
                f"unsupported Iwara URL (need /video/ /playlist/ or /profile/): {url}"
            )
        kind, value = parsed
        if kind == "video":
            return self._resolve_video(value)
        if kind == "playlist":
            return self._resolve_playlist(value)
        if kind == "user":
            return self._resolve_user(value)
        raise ValueError(f"unsupported Iwara URL kind: {kind}")

    # ── auth / HTTP ──────────────────────────────────────────────────────────

    def _auth_headers(self) -> dict[str, str]:
        if not self._token_override:
            self._ensure_session_token()
        if self.token:
            return {"Authorization": f"Bearer {self.token}"}
        return {}

    def _get(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Response:
        """GET with the login attached; an access token Iwara rejects is renewed once."""
        auth = self._auth_headers()
        resp = self._get_once(url, params=params, headers={**auth, **(headers or {})})
        if resp.status_code != 401 or not auth or self._token_override:
            return resp
        resp.close()
        self._ensure_session_token(rejected=self.token)
        return self._get_once(
            url, params=params, headers={**self._auth_headers(), **(headers or {})}
        )

    def _get_once(self, url: str, **kwargs: Any) -> Response:
        """GET an answer about the item; anything else raises ``iwara_access_error``."""
        try:
            resp = self._session.get(url, timeout=iwara_timeout, **kwargs)
        except OSError as exc:  # both requests and curl_cffi errors
            # the type only: the text is curl's own and may name the proxy
            raise iwara_unavailable_error(
                "iwara_unreachable", f"could not reach Iwara ({type(exc).__name__})"
            ) from None
        try:
            raise_if_cloudflare(resp)
            if resp.status_code == 429:
                raise iwara_unavailable_error(
                    "iwara_rate_limited", "too many requests (HTTP 429); wait and retry"
                )
            if resp.status_code >= 500:
                raise iwara_server_error(resp.status_code)
        except iwara_access_error:
            resp.close()
            raise
        return resp

    def _get_json(self, url: str, *, params: dict[str, Any] | None = None) -> Any:
        resp = self._get(url, params=params)
        try:
            try:
                data = resp.json()
            except ValueError as exc:
                raise RuntimeError(
                    f"Iwara API did not return JSON (HTTP {resp.status_code})"
                ) from exc
            if resp.status_code == 403:
                reason = data.get("message") if isinstance(data, dict) else None
                raise iwara_forbidden_error(
                    f"iwara_forbidden: Iwara refused access ({reason or 'HTTP 403'}); "
                    "log in with an account that can view it"
                )
            if resp.status_code >= 400:
                preview = " ".join((resp.text or "").strip().split())[:200]
                raise RuntimeError(f"HTTP {resp.status_code}: {preview or resp.reason}")
            return data
        finally:
            resp.close()

    # ── listing helpers ──────────────────────────────────────────────────────

    def _get_user_id(self, username: str) -> str:
        data = self._get_json(f"{iwara_api}/profile/{username}")
        if not isinstance(data, dict):
            raise RuntimeError(f"unexpected profile response for {username}")
        uid = (data.get("user") or {}).get("id") if isinstance(data.get("user"), dict) else None
        if not uid:
            raise RuntimeError(f"profile did not return user.id for {username}")
        return str(uid)

    def _list_user_videos(self, user_id: str) -> list[dict[str, Any]]:
        videos: list[dict[str, Any]] = []
        for page in range(self.max_pages + 1):
            data = self._get_json(
                f"{iwara_api}/videos",
                params={
                    "page": page,
                    "sort": "date",
                    "user": user_id,
                    "limit": iwara_page_limit,
                },
            )
            results = data.get("results", []) if isinstance(data, dict) else []
            if not isinstance(results, list) or not results:
                break
            videos.extend(item for item in results if isinstance(item, dict))
            if len(results) < iwara_page_limit:
                break
        return videos

    def _list_playlist_videos(self, playlist_id: str) -> tuple[str, list[dict[str, Any]]]:
        videos: list[dict[str, Any]] = []
        title = playlist_id
        for page in range(self.max_pages + 1):
            data = self._get_json(
                f"{iwara_api}/playlist/{playlist_id}",
                params={"page": page, "limit": iwara_page_limit},
            )
            if not isinstance(data, dict):
                break
            if page == 0:
                title = str(data.get("title") or data.get("name") or playlist_id)
            results = data.get("results", [])
            if not isinstance(results, list) or not results:
                break
            videos.extend(item for item in results if isinstance(item, dict))
            if len(results) < iwara_page_limit:
                break
        return title, videos

    def _get_video_info(self, video_id: str) -> dict[str, Any]:
        error: Exception | None = None
        for root in (iwara_api, iwara_api_alt):
            try:
                data = self._get_json(f"{root}/video/{video_id}")
            except iwara_unavailable_error as exc:
                # the other host may work, but only this answer counts otherwise;
                # a 5xx gives way to a failure that is not about this video
                if error is None or isinstance(error, iwara_server_error):
                    error = exc
                continue
            except iwara_access_error:
                raise
            except Exception as exc:  # noqa: BLE001
                error = error or exc
                if isinstance(error, iwara_unavailable_error):
                    continue
                if "404" in str(exc) or "not found" in str(exc).lower():
                    raise RuntimeError(
                        "video not found or not visible without login "
                        f"(id={video_id})"
                    ) from exc
                continue
            if not isinstance(data, dict):
                raise RuntimeError(f"unexpected video response type: {type(data).__name__}")
            return data
        raise error or RuntimeError(f"failed to fetch video {video_id}")

    # ── quality / download URL ───────────────────────────────────────────────

    def _fetch_file_sources(self, file_url: str) -> list[dict[str, Any]]:
        salts = merge_salts(self.extra_salts)
        last_error = ""
        saw_reject = False
        unavailable: iwara_unavailable_error | None = None
        for _salt, x_version in iter_x_versions(file_url, salts):
            resp = None
            try:
                resp = self._get(file_url, headers={"X-Version": x_version})
                if resp.status_code in (401, 403):
                    saw_reject = True
                    last_error = f"HTTP {resp.status_code}"
                    continue
                if resp.status_code != 200:
                    last_error = f"HTTP {resp.status_code}: {(resp.text or '')[:200]}"
                    continue
                try:
                    data = resp.json()
                except ValueError:
                    last_error = "file source response was not JSON"
                    saw_reject = True
                    continue
                if isinstance(data, list) and data:
                    return [item for item in data if isinstance(item, dict)]
                last_error = f"empty or non-list file sources: {data!r}"
            except iwara_unavailable_error as exc:
                if unavailable is None or isinstance(unavailable, iwara_server_error):
                    unavailable = exc
            except RuntimeError:
                raise
            except Exception as exc:  # noqa: BLE001
                last_error = str(exc)
            finally:
                if resp is not None:
                    resp.close()
        if unavailable is not None:
            raise unavailable
        if saw_reject:
            raise iwara_xversion_error(x_version_rotate_hint)
        raise RuntimeError(
            f"failed to get Iwara file sources: {last_error or 'unknown error'}"
        )

    def _pick_download_url(
        self,
        sources: list[dict[str, Any]],
        preferred: str,
    ) -> tuple[str, str]:
        sources_map = {
            str(s.get("name", "")).lower(): s for s in sources if isinstance(s, dict)
        }
        try:
            start = iwara_qualities.index(preferred)
        except ValueError:
            start = 0
        order = list(iwara_qualities[start:])
        for quality in order:
            entry = sources_map.get(quality.lower())
            if not entry:
                continue
            src = entry.get("src")
            raw = src.get("download", "") if isinstance(src, dict) else ""
            if not raw:
                continue
            dl_url = f"https:{raw}" if str(raw).startswith("//") else str(raw)
            return dl_url, str(entry.get("name") or quality)
        names = [s.get("name", "?") for s in sources]
        raise RuntimeError(
            f"no usable quality (tried {order}; server returned {names})"
        )

    def _download_headers(self) -> dict[str, str]:
        headers = {
            "Referer": f"{iwara_origin}/",
            "Origin": iwara_origin,
            "User-Agent": iwara_user_agent,
        }
        headers.update(self._auth_headers())
        return headers

    def _metadata_from_video_info(
        self,
        video_info: dict[str, Any],
        *,
        quality: str | None = None,
        collection: str | None = None,
        collection_id: str | None = None,
    ) -> item_metadata:
        video_id = str(video_info.get("id") or video_info.get("video_id") or "")
        title = str(video_info.get("title") or video_id or "video")
        user = video_info.get("user") if isinstance(video_info.get("user"), dict) else {}
        author = None
        if isinstance(user, dict):
            author = str(user.get("name") or user.get("username") or "") or None
        tags: list[str] = []
        raw_tags = video_info.get("tags") or []
        if isinstance(raw_tags, list):
            for tag in raw_tags:
                if isinstance(tag, dict):
                    label = tag.get("id") or tag.get("name") or tag.get("label")
                    if label:
                        tags.append(str(label))
                elif tag:
                    tags.append(str(tag))
        thumb = None
        file_obj = video_info.get("file") if isinstance(video_info.get("file"), dict) else {}
        if isinstance(file_obj, dict):
            thumb = file_obj.get("id")
        thumbnail_url = None
        if thumb:
            thumbnail_url = f"https://i.iwara.tv/image/thumbnail/{thumb}/thumbnail-00.jpg"
        created = video_info.get("createdAt") or video_info.get("updatedAt")
        duration = video_info.get("file", {}).get("duration") if isinstance(
            video_info.get("file"), dict
        ) else video_info.get("duration")
        return item_metadata(
            site=self.site,
            item_id=video_id or None,
            canonical_url=f"{iwara_origin}/video/{video_id}" if video_id else None,
            title=title,
            author=author,
            upload_date=str(created) if created else None,
            tags=tags,
            description=str(video_info.get("body") or "") or None,
            duration=float(duration) if duration is not None else None,
            resolution=quality,
            thumbnail_url=thumbnail_url,
            view_count=_int_or_none(video_info.get("numViews")),
            like_count=_int_or_none(video_info.get("numLikes")),
            collection=collection,
            collection_id=collection_id,
            extra={"rating": video_info.get("rating"), "private": video_info.get("private")},
        )

    def _file_from_video_info(
        self,
        video_info: dict[str, Any],
        *,
        collection: str | None = None,
        collection_id: str | None = None,
    ) -> extracted_file:
        video_id = str(video_info.get("id") or video_info.get("video_id") or "video")
        title = str(video_info.get("title") or video_id)
        unavailable = self._unavailable_reason(video_info)
        if unavailable:
            raise RuntimeError(unavailable)
        file_url = str(video_info.get("fileUrl") or "")
        sources = self._fetch_file_sources(file_url)
        dl_url, quality = self._pick_download_url(sources, self.preferred_quality)
        name = sanitize_filename(f"{title}_{video_id}.mp4")
        return extracted_file(
            url=dl_url,
            name=name,
            relative_dir="",
            headers=self._download_headers(),
            meta={"video_id": video_id, "quality": quality, "title": title},
            metadata=self._metadata_from_video_info(
                video_info,
                quality=quality,
                collection=collection,
                collection_id=collection_id,
            ),
        )

    @staticmethod
    def _unavailable_reason(video_info: dict[str, Any]) -> str | None:
        file_url = str(video_info.get("fileUrl") or "")
        if file_url:
            return None
        embed = str(video_info.get("embedUrl") or "")
        message = str(video_info.get("message") or "")
        private = bool(video_info.get("private"))
        if "youtube" in embed or "youtu.be" in embed:
            return f"external embed cannot be downloaded: {embed}"
        if message == "errors.privateVideo" or private:
            return (
                "private video — login required "
                "(udl iwara login, or pass --token)"
            )
        return "API did not return fileUrl (hidden processing or no permission)"

    def _stub_id(self, item: dict[str, Any]) -> str | None:
        vid = item.get("id") or item.get("video_id")
        return str(vid) if vid else None

    # ── resolve entrypoints ──────────────────────────────────────────────────

    def _resolve_video(self, video_id: str) -> extract_result:
        info = self._get_video_info(video_id)
        file = self._file_from_video_info(info)
        title = str(info.get("title") or video_id)
        return extract_result(
            site=self.site,
            title=title,
            files=[file],
            kind="video",
            meta={"video_id": video_id, "quality": file.meta.get("quality")},
            metadata=file.metadata,
        )

    def _resolve_playlist(self, playlist_id: str) -> extract_result:
        title, stubs = self._list_playlist_videos(playlist_id)
        files, skipped = self._files_from_stubs(
            stubs,
            relative_dir=sanitize_filename(title),
            collection=title,
            collection_id=playlist_id,
        )
        if not files:
            raise RuntimeError(f"playlist {playlist_id} has no downloadable videos")
        return extract_result(
            site=self.site,
            title=title,
            files=files,
            kind="playlist",
            meta={"playlist_id": playlist_id},
            metadata=item_metadata(
                site=self.site,
                item_id=playlist_id,
                canonical_url=f"{iwara_origin}/playlist/{playlist_id}",
                title=title,
                collection=title,
                collection_id=playlist_id,
                extra={"file_count": len(files), "skipped": skipped},
            ),
        )

    def _resolve_user(self, username: str) -> extract_result:
        user_id = self._get_user_id(username)
        stubs = self._list_user_videos(user_id)
        folder = sanitize_filename(username)
        files, skipped = self._files_from_stubs(
            stubs,
            relative_dir=folder,
            collection=username,
            collection_id=user_id,
        )
        if not files:
            raise RuntimeError(f"user {username} has no downloadable public videos")
        return extract_result(
            site=self.site,
            title=username,
            files=files,
            kind="profile",
            meta={"username": username, "user_id": user_id},
            metadata=item_metadata(
                site=self.site,
                item_id=user_id,
                canonical_url=f"{iwara_origin}/profile/{username}",
                title=username,
                author=username,
                collection=username,
                collection_id=user_id,
                extra={"file_count": len(files), "skipped": skipped},
            ),
        )

    def _files_from_stubs(
        self,
        stubs: list[dict[str, Any]],
        *,
        relative_dir: str,
        collection: str | None = None,
        collection_id: str | None = None,
    ) -> tuple[list[extracted_file], list[dict[str, str]]]:
        """the files, and the videos left out because Iwara keeps answering 5xx.

        A video is left out only when it alone is broken. The job fails when two
        fail with no working video in between, when more than ``iwara_max_skipped``
        fail, when a working one stopped working, and on any other failure that
        is not about the video.
        """
        videos = [(vid, stub) for stub in stubs if (vid := self._stub_id(stub))]
        files: dict[int, extracted_file] = {}
        errors: list[str] = []
        broken: dict[int, iwara_server_error] = {}

        def load(index: int) -> None:
            extracted = self._file_from_video_info(
                self._get_video_info(videos[index][0]),
                collection=collection,
                collection_id=collection_id,
            )
            extracted.relative_dir = relative_dir
            files[index] = extracted

        for attempt in range(1 + iwara_video_retries):
            todo = sorted(broken) if attempt else range(len(videos))
            if attempt and todo:
                time.sleep(iwara_retry_pause)
            previous_broken = False
            for index in todo:
                try:
                    load(index)
                    previous_broken = False
                except iwara_server_error as exc:
                    broken[index] = exc
                    if not attempt and (previous_broken or len(broken) > iwara_max_skipped):
                        raise
                    previous_broken = True
                    continue
                except iwara_access_error:
                    # not about this video: fail the job instead of dropping the video
                    raise
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{videos[index][0]}: {exc}")
                broken.pop(index, None)
        if broken:
            if not files:
                raise next(iter(broken.values()))
            load(max(files))  # raises when Iwara as a whole stopped working meanwhile
        if not files and errors:
            raise RuntimeError(
                "no downloadable videos; first errors: " + "; ".join(errors[:3])
            )
        skipped = [
            {
                "id": videos[index][0],
                "title": str(videos[index][1].get("title") or videos[index][0]),
                "reason": f"HTTP {exc.status}",
            }
            for index, exc in sorted(broken.items())
        ]
        return [files[index] for index in sorted(files)], skipped


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
