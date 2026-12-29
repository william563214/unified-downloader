"""Global networking settings: proxy user-agent speed limits aria2.

Process-wide config is set by the CLI (or GUI-spawned sidecar) and consumed
by the shared HTTP engine extractors and external tool wrappers.
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlparse, urlunparse

from requests import Session

from udl.paths import app_data_dir
from udl.secrets import aria2_secret_key, get_secret, proxy_password_key

# lowercase constants per project convention
default_user_agent = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
proxy_mode_none = "none"
proxy_mode_system = "system"
proxy_mode_custom = "custom"
app_settings_env = "UDL_APP_SETTINGS"

re_speed = re.compile(
    r"^\s*(?P<num>[\d.]+)\s*(?P<unit>[kmgt]i?b?|b)?(?:/?s)?\s*$",
    re.I,
)


@dataclass
class network_settings:
    """process-wide / per-invocation network options."""

    user_agent: str = default_user_agent
    proxy_mode: str = proxy_mode_none
    # custom proxy base URL without credentials e.g. http://host:8080 socks5://127.0.0.1:1080
    proxy_url: str | None = None
    proxy_username: str | None = None
    # password normally loaded from keyring; may be set for one-shot CLI
    proxy_password: str | None = None
    # overall process speed cap in bytes/sec; None = unlimited
    speed_limit_bps: int | None = None
    # optional per-job cap in bytes/sec
    job_speed_limit_bps: int | None = None
    aria2_enabled: bool = False
    aria2_rpc_url: str = "http://127.0.0.1:6800/jsonrpc"
    aria2_rpc_secret: str | None = None
    # multi-connection segmented downloads (v0.9-A); aria2 still optional backend
    segmented_enabled: bool = True
    # starting connections per file (AIMD initial; IDM-style dynamic segmentation)
    connections: int = 8
    # hard cap per host (adaptive never exceeds this)
    per_host_connections: int = 8
    # global connection budget across active downloads in this process
    global_max_connections: int = 24
    # per-host AIMD adaptive concurrency (reduce on 429/503/reset/timeout)
    adaptive_concurrency: bool = True
    # when True also use segmented for site extractors that yield plain HTTP
    # (gofile bunkr filester iwara mega always excluded)
    segmented_for_sites: bool = False
    # fragment backend for HLS/DASH/HTTP segment lists: native | aria2c | ffmpeg
    # (aria2 JSON-RPC above remains the optional whole-file backend)
    external_downloader: str = "native"
    # concurrent fragment downloads for native backend
    concurrent_fragments: int = 1
    # bilibili CDN / Host (shared networking settings; used by bili stream download)
    # preferred CDN hostnames e.g. upos-sz-mirrorcos.bilivideo.com
    cdn_hosts: list[str] = field(default_factory=list)
    # when True put replaced CDN URLs ahead of original playurl hosts
    prefer_cdn_replace: bool = False
    # optional Host header override for media downloads (empty = unset)
    custom_host: str | None = None
    # curl_cffi browser impersonation: opt-in / off by default (same policy as Cloudflare)
    impersonate: bool = False
    # target e.g. chrome / chrome131 / safari; ignored when impersonate is False
    impersonate_target: str | None = None
    # preferred RequestHandler backend: auto / requests / urllib / curl_cffi
    request_handler: str = "auto"


_active: network_settings = network_settings()
_warned_proxy_password = False
# Kept for the whole run: the user may change the proxy settings meanwhile, and
# MEGA opens new connections until the end of a job.
_run_passwords: dict[tuple[Any, ...], str] = {}


def active_network() -> network_settings:
    return _active


def configure_network(settings: network_settings) -> None:
    """replace the process-wide network settings."""
    global _active
    _active = settings
    _run_passwords.clear()
    try:
        from udl.network.adaptive import configure_adaptive_from_network

        configure_adaptive_from_network(settings)
    except Exception:  # noqa: BLE001 — adaptive is best-effort
        pass


def update_network(**kwargs: Any) -> network_settings:
    """patch and return the active network settings."""
    global _active
    _active = replace(_active, **kwargs)
    try:
        from udl.network.adaptive import configure_adaptive_from_network

        configure_adaptive_from_network(_active)
    except Exception:  # noqa: BLE001
        pass
    return _active


def parse_speed_limit(raw: str | int | float | None) -> int | None:
    """parse human speed like 1M 512K 1024 into bytes/sec. None/0/empty = unlimited."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        value = int(raw)
        return value if value > 0 else None
    text = str(raw).strip()
    if not text or text.lower() in {"0", "off", "none", "unlimited", "-"}:
        return None
    m = re_speed.match(text)
    if not m:
        raise ValueError(f"invalid speed limit: {raw}")
    num = float(m.group("num"))
    unit = (m.group("unit") or "b").lower()
    # accept 1M / 1MB / 1MiB / 512K etc
    if unit in {"ki", "mi", "gi", "ti"}:
        unit = unit + "b"
    mult = {
        "b": 1,
        "k": 1000,
        "kb": 1000,
        "kib": 1024,
        "m": 1000**2,
        "mb": 1000**2,
        "mib": 1024**2,
        "g": 1000**3,
        "gb": 1000**3,
        "gib": 1024**3,
        "t": 1000**4,
        "tb": 1000**4,
        "tib": 1024**4,
    }.get(unit)
    if mult is None:
        raise ValueError(f"invalid speed unit in: {raw}")
    bps = int(num * mult)
    return bps if bps > 0 else None


def format_speed_kib(bps: int | None) -> int | None:
    """megatools --limit-speed expects KiB/s integer."""
    if bps is None or bps <= 0:
        return None
    return max(1, int(round(bps / 1024.0)))


def _proxy_identity(url: str | None, username: str | None) -> tuple[Any, ...] | None:
    """scheme, host, port and user of a proxy; None when there is no proxy."""
    raw = (url or "").strip()
    if not raw:
        return None
    try:
        parsed = urlparse(raw if "://" in raw else f"http://{raw}")
        scheme = parsed.scheme.lower()
        port = parsed.port or {"http": 80, "https": 443}.get(scheme, 1080)
    except ValueError:
        return None
    user = (username or "").strip() or unquote(parsed.username or "")
    return scheme, parsed.hostname, port, user


def _saved_proxy_identity() -> tuple[Any, ...] | None:
    """the proxy in the app settings, which the stored password belongs to."""
    # the app names its file, because it does not follow UDL_DATA_DIR
    path = Path(os.environ.get(app_settings_env) or app_data_dir() / "settings.json")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return _proxy_identity(raw.get("proxyUrl"), raw.get("proxyUsername"))
    except (OSError, ValueError, AttributeError):
        return None


def resolve_proxy_password(settings: network_settings | None = None) -> str | None:
    """password given for this run, else the stored one if it is for this proxy."""
    global _warned_proxy_password
    cfg = settings or _active
    if cfg.proxy_password:
        return cfg.proxy_password
    current = _proxy_identity(cfg.proxy_url, cfg.proxy_username)
    if current in _run_passwords:
        return _run_passwords[current]
    stored = get_secret(proxy_password_key)
    if not stored:
        return None
    if current is not None and current == _saved_proxy_identity():
        _run_passwords[current] = stored
        return stored
    if not _warned_proxy_password:
        _warned_proxy_password = True
        print(
            "udl: the stored proxy password is not used because this proxy differs "
            "from the one saved in the app settings; use --proxy-password",
            file=sys.stderr,
        )
    return None


def resolve_aria2_secret(settings: network_settings | None = None) -> str | None:
    cfg = settings or _active
    if cfg.aria2_rpc_secret:
        return cfg.aria2_rpc_secret
    return get_secret(aria2_secret_key)


def build_proxy_url(settings: network_settings | None = None) -> str | None:
    """return a requests/curl-compatible proxy URL for custom mode else None."""
    cfg = settings or _active
    if cfg.proxy_mode != proxy_mode_custom:
        return None
    raw = (cfg.proxy_url or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = f"http://{raw}"
    parsed = urlparse(raw)
    username = (cfg.proxy_username or "").strip() or unquote(parsed.username or "")
    password = resolve_proxy_password(cfg) or unquote(parsed.password or "")
    if not username and not password:
        return raw

    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"  # IPv6
    port = f":{parsed.port}" if parsed.port else ""
    user = quote(username, safe="")
    if password:
        auth = f"{user}:{quote(password, safe='')}@"
    else:
        auth = f"{user}@"
    netloc = f"{auth}{host}{port}"
    return urlunparse(parsed._replace(netloc=netloc))


aria2_proxy_message = "aria2 only supports HTTP proxies; using the built-in downloader"


def aria2_supports_proxy(settings: network_settings | None = None) -> bool:
    """false when aria2 would ignore the custom proxy and connect directly."""
    cfg = settings or _active
    if cfg.proxy_mode != proxy_mode_custom:
        return True
    identity = _proxy_identity(cfg.proxy_url, None)
    return identity is None or identity[0] == "http"


def proxies_for_requests(settings: network_settings | None = None) -> dict[str, str | None] | None:
    """map for Session.proxies. None means leave requests defaults."""
    cfg = settings or _active
    mode = (cfg.proxy_mode or proxy_mode_none).lower()
    if mode == proxy_mode_none:
        return {"http": None, "https": None}
    if mode == proxy_mode_system:
        return None
    url = build_proxy_url(cfg)
    if not url:
        return {"http": None, "https": None}
    return {"http": url, "https": url, "all": url}


def apply_to_session(session: Session, settings: network_settings | None = None) -> Session:
    """apply proxy + User-Agent to an existing requests Session."""
    cfg = settings or _active
    if cfg.user_agent:
        session.headers["User-Agent"] = cfg.user_agent
    mode = (cfg.proxy_mode or proxy_mode_none).lower()
    if mode == proxy_mode_system:
        session.trust_env = True
        # clear any previous explicit proxies so env / system apply
        session.proxies.clear()
    elif mode == proxy_mode_custom:
        session.trust_env = False
        proxies = proxies_for_requests(cfg) or {}
        session.proxies.clear()
        session.proxies.update({k: v for k, v in proxies.items() if v})
    else:
        session.trust_env = False
        session.proxies.clear()
        session.proxies.update({"http": None, "https": None})  # type: ignore[dict-item]
    return session


def external_env(settings: network_settings | None = None) -> dict[str, str]:
    """environment variables for child processes that honour HTTP(S)_PROXY."""
    cfg = settings or _active
    env = dict(os.environ)
    mode = (cfg.proxy_mode or proxy_mode_none).lower()
    if mode == proxy_mode_none:
        for key in (
            "http_proxy",
            "https_proxy",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "all_proxy",
            "ALL_PROXY",
        ):
            env.pop(key, None)
        env["NO_PROXY"] = "*"
        env["no_proxy"] = "*"
    elif mode == proxy_mode_custom:
        url = build_proxy_url(cfg)
        if url:
            env["http_proxy"] = url
            env["https_proxy"] = url
            env["HTTP_PROXY"] = url
            env["HTTPS_PROXY"] = url
            env["all_proxy"] = url
            env["ALL_PROXY"] = url
    # system mode: leave parent env as-is
    if cfg.user_agent:
        env["UDL_USER_AGENT"] = cfg.user_agent
    return env


def effective_job_limit_bps(job_limit: int | None = None) -> int | None:
    """combine global and optional job limits into the tighter cap."""
    global_bps = _active.speed_limit_bps
    job_bps = job_limit if job_limit is not None else _active.job_speed_limit_bps
    limits = [b for b in (global_bps, job_bps) if b is not None and b > 0]
    if not limits:
        return None
    return min(limits)


@dataclass
class network_cli_bundle:
    """parsed CLI networking flags ready for configure_network."""

    settings: network_settings = field(default_factory=network_settings)


def settings_from_cli_args(args: Any) -> network_settings:
    """build network_settings from an argparse namespace."""
    ua = getattr(args, "user_agent", None) or default_user_agent
    proxy_mode = (getattr(args, "proxy_mode", None) or proxy_mode_none).lower()
    proxy_url = getattr(args, "proxy", None)
    # allow --proxy URL shorthand to imply custom mode
    if proxy_url and proxy_mode == proxy_mode_none:
        low = str(proxy_url).strip().lower()
        if low in {proxy_mode_none, proxy_mode_system}:
            proxy_mode = low
            proxy_url = None
        else:
            proxy_mode = proxy_mode_custom
    speed = parse_speed_limit(getattr(args, "speed_limit", None))
    job_speed = parse_speed_limit(getattr(args, "job_speed_limit", None))
    aria2_enabled = bool(getattr(args, "aria2", False))
    aria2_url = getattr(args, "aria2_rpc", None) or "http://127.0.0.1:6800/jsonrpc"
    aria2_secret = getattr(args, "aria2_secret", None)
    connections = getattr(args, "connections", None)
    if connections is None:
        connections = 8
    else:
        connections = max(1, min(int(connections), 32))
    per_host = getattr(args, "per_host_connections", None)
    if per_host is None:
        per_host = connections
    else:
        per_host = max(1, min(int(per_host), 32))
    global_max = getattr(args, "global_max_connections", None)
    if global_max is None:
        global_max = 24
    else:
        global_max = max(1, min(int(global_max), 128))
    adaptive = getattr(args, "adaptive_concurrency", None)
    if adaptive is None:
        adaptive_concurrency = not bool(getattr(args, "no_adaptive_concurrency", False))
    else:
        adaptive_concurrency = bool(adaptive)
    if bool(getattr(args, "no_adaptive_concurrency", False)):
        adaptive_concurrency = False
    segmented_enabled = not bool(getattr(args, "no_segmented", False))
    if getattr(args, "segmented", None) is False:
        segmented_enabled = False
    segmented_for_sites = bool(getattr(args, "segmented_for_sites", False))
    external_downloader = (
        getattr(args, "external_downloader", None) or "native"
    )
    external_downloader = str(external_downloader).strip().lower() or "native"
    if external_downloader not in {"native", "aria2c", "ffmpeg"}:
        external_downloader = "native"
    concurrent_fragments = getattr(args, "concurrent_fragments", None)
    if concurrent_fragments is None:
        concurrent_fragments = 1
    else:
        concurrent_fragments = max(1, min(int(concurrent_fragments), 32))
    cdn_raw = getattr(args, "cdn_hosts", None) or getattr(args, "bili_cdn", None)
    cdn_hosts: list[str] = []
    if cdn_raw:
        cdn_hosts = [p.strip() for p in str(cdn_raw).split(",") if p.strip()]
    custom_host = getattr(args, "custom_host", None) or getattr(args, "bili_host", None)
    prefer_cdn = bool(
        getattr(args, "prefer_cdn", False) or getattr(args, "bili_prefer_cdn", False)
    )
    impersonate_raw = getattr(args, "impersonate", None)
    impersonate = False
    impersonate_target: str | None = None
    if impersonate_raw is not None and impersonate_raw is not False:
        impersonate = True
        if isinstance(impersonate_raw, str) and impersonate_raw.strip():
            impersonate_target = impersonate_raw.strip()
        else:
            impersonate_target = "chrome"
    handler = getattr(args, "request_handler", None) or "auto"
    handler = str(handler).strip().lower() or "auto"
    return network_settings(
        user_agent=str(ua),
        proxy_mode=proxy_mode,
        proxy_url=str(proxy_url).strip() if proxy_url else None,
        proxy_username=getattr(args, "proxy_user", None) or None,
        proxy_password=getattr(args, "proxy_password", None) or None,
        speed_limit_bps=speed,
        job_speed_limit_bps=job_speed,
        aria2_enabled=aria2_enabled,
        aria2_rpc_url=str(aria2_url),
        aria2_rpc_secret=str(aria2_secret) if aria2_secret else None,
        segmented_enabled=segmented_enabled,
        connections=connections,
        per_host_connections=per_host,
        global_max_connections=global_max,
        adaptive_concurrency=adaptive_concurrency,
        segmented_for_sites=segmented_for_sites,
        external_downloader=external_downloader,
        concurrent_fragments=concurrent_fragments,
        cdn_hosts=cdn_hosts,
        prefer_cdn_replace=prefer_cdn or bool(cdn_hosts),
        custom_host=str(custom_host).strip() if custom_host else None,
        impersonate=impersonate,
        impersonate_target=impersonate_target,
        request_handler=handler,
    )
