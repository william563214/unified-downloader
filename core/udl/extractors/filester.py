"""Filester extractor (filester.me).

Clean-room implementation against Filester public HTML and ticket APIs.
Does not copy source from sintaxx/filester-downloader (unlicensed).
Public ticket endpoints also appear in PaaaulZ/CyberdropBunkrDownloader
(GPL-3.0) which uses POST /v2/api/public/view — protocol credit only.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlparse

from bs4 import BeautifulSoup, Tag

from udl.extractors.base import extract_result, extracted_file, extractor
from udl.metadata import item_metadata
from udl.naming import sanitize_component
from udl.network import (
    classify_pressure,
    global_tuner,
    host_key_from_url,
    parse_retry_after,
    request,
    request_error,
    retry_delay,
    send,
)

filester_origin = "https://filester.me"
filester_download_api = f"{filester_origin}/v2/api/public/download"
filester_view_api = f"{filester_origin}/v2/api/public/view"
filester_timeout = 20.0
filester_retries = 5
filester_max_folder_pages = 500
slug_re = re.compile(r"^[A-Za-z0-9_-]+$")
download_file_re = re.compile(
    r"downloadFile\s*\(\s*['\"]([A-Za-z0-9_-]+)['\"]\s*\)",
    re.I,
)
slug_path_re = re.compile(r"/d/([A-Za-z0-9_-]+)", re.I)
page_info_re = re.compile(
    r"(?:page\s*)?(\d+)\s*(?:of|/)\s*(\d+)",
    re.I,
)
size_unit_re = re.compile(
    r"^\s*([\d.,]+)\s*(B|KB|MB|GB|TB|KiB|MiB|GiB|TiB)?\s*$",
    re.I,
)
size_multipliers = {
    "b": 1,
    "kb": 1000,
    "mb": 1000**2,
    "gb": 1000**3,
    "tb": 1000**4,
    "kib": 1024,
    "mib": 1024**2,
    "gib": 1024**3,
    "tib": 1024**4,
}


def parse_size(raw: str | None) -> int | None:
    """parse human size or integer bytes into an int."""
    if raw is None:
        return None
    text = str(raw).strip().replace(",", "")
    if not text:
        return None
    if text.isdigit():
        return int(text)
    matched = size_unit_re.match(text)
    if not matched:
        return None
    number = float(matched.group(1))
    unit = (matched.group(2) or "b").lower()
    factor = size_multipliers.get(unit)
    if factor is None:
        return None
    return int(number * factor)


def encode_path_segments(path: str) -> str:
    """URL-encode each path segment while preserving slashes."""
    cleaned = str(path or "").lstrip("/")
    if not cleaned:
        return ""
    return "/".join(quote(segment, safe="") for segment in cleaned.split("/"))


def build_media_url(
    payload: dict[str, Any],
    *,
    download: bool,
) -> str:
    """build a direct media URL from a public ticket response."""
    server = str(payload.get("server") or "").rstrip("/")
    file_path = str(payload.get("file") or "").lstrip("/")
    token = str(payload.get("token") or "")
    if not server or not file_path or not token:
        raise RuntimeError("filester ticket response missing server/file/token")
    query: dict[str, str] = {"token": token}
    if download:
        query["download"] = "true"
        name = payload.get("name")
        if name:
            query["n"] = str(name)
    encoded_file = encode_path_segments(file_path)
    # quote_via keeps token encoding explicit; quote() already applied to path
    return f"{server}/v2/{encoded_file}?{urlencode(query, quote_via=quote)}"


def extract_slug_from_text(text: str | None) -> str | None:
    if not text:
        return None
    matched = download_file_re.search(text) or slug_path_re.search(text)
    if not matched:
        return None
    slug = matched.group(1)
    return slug if slug_re.match(slug) else None


def parse_page_count(soup: BeautifulSoup) -> int | None:
    """read total pages from span.page-info when present."""
    for node in soup.select("span.page-info"):
        text = node.get_text(" ", strip=True)
        matched = page_info_re.search(text)
        if matched:
            total = int(matched.group(2))
            return max(1, total)
    return None


def next_page_url(soup: BeautifulSoup, current_url: str) -> str | None:
    """find the next folder page link if pagination continues."""
    current = urlparse(current_url)
    try:
        current_page = int(parse_qs_page(current.query) or 1)
    except ValueError:
        current_page = 1

    for link in soup.select("a.page-link"):
        if not isinstance(link, Tag):
            continue
        href = link.get("href")
        if not href:
            continue
        absolute = urljoin(current_url, str(href))
        parsed = urlparse(absolute)
        page = parse_qs_page(parsed.query)
        if page is None:
            continue
        try:
            page_num = int(page)
        except ValueError:
            continue
        if page_num == current_page + 1:
            return absolute

    # also accept rel=next style links
    for link in soup.select('a.page-link[rel="next"], a[rel="next"].page-link'):
        href = link.get("href") if isinstance(link, Tag) else None
        if href:
            return urljoin(current_url, str(href))
    return None


def parse_qs_page(query: str) -> str | None:
    values = parse_qs(query).get("page")
    if not values:
        return None
    return values[0]


def folder_page_url(folder_id: str, page: int) -> str:
    base = f"{filester_origin}/f/{folder_id}"
    if page <= 1:
        return base
    return f"{base}?{urlencode({'page': page})}"


def extract_folder_title(soup: BeautifulSoup, folder_id: str) -> str:
    node = soup.select_one("h1.folder-title")
    if node is not None:
        title = node.get_text(" ", strip=True)
        if title:
            return title
    title_tag = soup.title
    if title_tag is not None:
        raw = title_tag.get_text(" ", strip=True)
        # strip common " | filester.me" suffixes
        cleaned = re.split(r"\s*[|\-–—]\s*filester", raw, maxsplit=1, flags=re.I)[0]
        cleaned = cleaned.strip()
        if cleaned and cleaned.lower() not in {"page not found", "not found"}:
            return cleaned
    return folder_id


def parse_file_items(soup: BeautifulSoup) -> list[dict[str, Any]]:
    """collect unique file items from a folder HTML page."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for node in soup.select("div.file-item"):
        if not isinstance(node, Tag):
            continue
        slug = None
        for attr in ("data-slug", "data-file-slug", "data-id"):
            raw = node.get(attr)
            if raw and slug_re.match(str(raw)):
                slug = str(raw)
                break
        if slug is None:
            slug = extract_slug_from_text(node.get("onclick"))
        if slug is None:
            for child in node.select("[onclick], a[href]"):
                if not isinstance(child, Tag):
                    continue
                slug = extract_slug_from_text(child.get("onclick"))
                if slug is None:
                    slug = extract_slug_from_text(child.get("href"))
                if slug:
                    break
        if not slug or slug in seen:
            continue
        seen.add(slug)
        name = node.get("data-name")
        size = parse_size(node.get("data-size") if node.get("data-size") else None)
        date = node.get("data-date")
        items.append(
            {
                "slug": slug,
                "name": str(name).strip() if name else None,
                "size": size,
                "date": str(date).strip() if date else None,
            }
        )
    return items


class filester_extractor(extractor):
    site = "filester"
    label = "Filester"
    status = "implemented"
    kind_hint = "folder|file"
    _VALID_URL = (
        r"(?i)https?://(?:www\.)?filester\.me/d/[A-Za-z0-9_-]+(?:[/?#]|$)",
        r"(?i)https?://(?:www\.)?filester\.me/f/[A-Za-z0-9_-]+(?:[/?#]|$)",
    )

    def resolve(
        self,
        url: str,
        *,
        password: str | None = None,
    ) -> extract_result:
        del password  # public links only
        matched = self._match_valid_url(url)
        if matched is None:
            raise ValueError(f"not a filester URL: {url}")
        parsed = urlparse(url.strip())
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) < 2:
            raise ValueError(f"invalid filester URL: {url}")
        kind, ident = parts[0].lower(), parts[1]
        if not slug_re.match(ident):
            raise ValueError(f"invalid filester id in URL: {url}")
        if kind == "d":
            return self._resolve_file(ident, page_url=url.strip())
        if kind == "f":
            return self._resolve_folder(ident, page_url=url.strip())
        raise ValueError(f"unsupported filester path: {url}")

    def _resolve_file(self, slug: str, *, page_url: str) -> extract_result:
        ticket = self._resolve_ticket(slug, referer=page_url)
        name = sanitize_component(str(ticket.get("name") or f"{slug}.bin"))
        size = parse_size(str(ticket["size"])) if ticket.get("size") is not None else None
        if size is None and isinstance(ticket.get("file_size"), (int, float, str)):
            size = parse_size(str(ticket.get("file_size")))
        direct = build_media_url(ticket, download=bool(ticket.get("_download", True)))
        referer = page_url if page_url.startswith("http") else f"{filester_origin}/d/{slug}"
        file_meta = item_metadata(
            site=self.site,
            item_id=slug,
            canonical_url=f"{filester_origin}/d/{slug}",
            title=name,
            upload_date=str(ticket["created_at"]) if ticket.get("created_at") else None,
            extra={"slug": slug, "file_count": 1},
        )
        return extract_result(
            site=self.site,
            title=name,
            files=[
                extracted_file(
                    url=direct,
                    name=name,
                    size=size,
                    headers={"Referer": referer},
                    meta={"slug": slug},
                    metadata=file_meta,
                )
            ],
            kind="file",
            meta={"slug": slug},
            metadata=file_meta,
        )

    def _resolve_folder(self, folder_id: str, *, page_url: str) -> extract_result:
        collected: list[dict[str, Any]] = []
        seen_slugs: set[str] = set()
        seen_pages: set[str] = set()
        title = folder_id
        total_pages: int | None = None
        page = 1
        next_url: str | None = folder_page_url(folder_id, page)

        while next_url and page <= filester_max_folder_pages:
            normalized = self._normalize_page_key(next_url)
            if normalized in seen_pages:
                break
            seen_pages.add(normalized)

            soup = self._fetch_html(next_url)
            if page == 1:
                title = extract_folder_title(soup, folder_id)
                total_pages = parse_page_count(soup)

            for item in parse_file_items(soup):
                slug = item["slug"]
                if slug in seen_slugs:
                    continue
                seen_slugs.add(slug)
                collected.append(item)

            if total_pages is not None and page >= total_pages:
                break

            nxt = next_page_url(soup, next_url)
            if nxt is None and total_pages is not None and page < total_pages:
                nxt = folder_page_url(folder_id, page + 1)
            if nxt is None:
                # stop when a page yields nothing new and no next link
                break
            page += 1
            next_url = nxt

        if not collected:
            raise RuntimeError(f"no downloadable files in filester folder: {folder_id}")

        folder_name = sanitize_component(title)
        files: list[extracted_file] = []
        reserved: set[str] = set()
        referer = page_url if page_url.startswith("http") else f"{filester_origin}/f/{folder_id}"

        for item in collected:
            slug = item["slug"]
            ticket = self._resolve_ticket(slug, referer=referer)
            raw_name = str(ticket.get("name") or item.get("name") or f"{slug}.bin")
            name = sanitize_component(raw_name)
            stem = PurePosixPath(name).stem
            suffix = PurePosixPath(name).suffix
            n = 1
            while name.lower() in reserved:
                name = sanitize_component(f"{stem}_{n}{suffix}")
                n += 1
            reserved.add(name.lower())

            size = item.get("size")
            if size is None and ticket.get("size") is not None:
                size = parse_size(str(ticket.get("size")))
            direct = build_media_url(ticket, download=bool(ticket.get("_download", True)))
            files.append(
                extracted_file(
                    url=direct,
                    name=name,
                    relative_dir=folder_name,
                    size=size if isinstance(size, int) else None,
                    headers={"Referer": referer},
                    meta={"slug": slug, "date": item.get("date")},
                    metadata=item_metadata(
                        site=self.site,
                        item_id=slug,
                        canonical_url=f"{filester_origin}/d/{slug}",
                        title=name,
                        collection=title,
                        collection_id=folder_id,
                        upload_date=str(item["date"]) if item.get("date") else None,
                        extra={"slug": slug},
                    ),
                )
            )

        job_meta = item_metadata(
            site=self.site,
            item_id=folder_id,
            canonical_url=f"{filester_origin}/f/{folder_id}",
            title=title,
            collection=title,
            collection_id=folder_id,
            extra={"folder_id": folder_id, "file_count": len(files)},
        )
        return extract_result(
            site=self.site,
            title=title,
            files=files,
            kind="folder",
            meta={"folder_id": folder_id, "pages": len(seen_pages)},
            metadata=job_meta,
        )

    def _resolve_ticket(self, slug: str, *, referer: str) -> dict[str, Any]:
        """POST /download then fall back to /view on failure."""
        try:
            payload = self._post_ticket(filester_download_api, slug, referer=referer)
            payload["_download"] = True
            return payload
        except RuntimeError:
            payload = self._post_ticket(filester_view_api, slug, referer=referer)
            payload["_download"] = False
            return payload

    def _post_ticket(
        self,
        api_url: str,
        slug: str,
        *,
        referer: str,
    ) -> dict[str, Any]:
        body = json.dumps({"file_slug": slug}).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Referer": referer or f"{filester_origin}/",
            "Origin": filester_origin,
        }
        host = host_key_from_url(api_url)
        tuner = global_tuner()
        last_error: Exception | None = None
        for attempt in range(filester_retries):
            try:
                resp = send(
                    request(
                        api_url,
                        data=body,
                        headers=headers,
                        extensions={"timeout": filester_timeout},
                    )
                )
            except request_error as exc:
                last_error = exc
                reason = classify_pressure(exc=exc)
                if reason:
                    tuner.record_pressure(host, reason)
                time.sleep(retry_delay(attempt))
                continue

            try:
                status = int(resp.status)
                retry_after_hdr = resp.headers.get("Retry-After")
                raw = resp.read()
            finally:
                resp.close()

            if status in (429, 503):
                last_error = RuntimeError(f"HTTP {status} from filester ticket API")
                tuner.record_pressure(host, f"http_{status}")
                ra = parse_retry_after(retry_after_hdr)
                time.sleep(retry_delay(attempt, retry_after=ra))
                continue
            if status >= 400:
                last_error = RuntimeError(
                    f"filester ticket HTTP {status} for slug {slug}"
                )
                if status in (403, 404):
                    break
                time.sleep(retry_delay(attempt))
                continue

            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                last_error = exc
                time.sleep(retry_delay(attempt))
                continue

            if not isinstance(payload, dict):
                last_error = RuntimeError("filester ticket response is not an object")
                time.sleep(retry_delay(attempt))
                continue
            if payload.get("success") is False:
                message = payload.get("message") or payload.get("error") or "unknown"
                raise RuntimeError(f"filester declined slug {slug}: {message}")
            if not (
                payload.get("server") and payload.get("file") and payload.get("token")
            ):
                last_error = RuntimeError("filester ticket missing fields")
                time.sleep(retry_delay(attempt))
                continue
            return payload

        if last_error is not None:
            raise RuntimeError(f"filester ticket failed for {slug}: {last_error}") from last_error
        raise RuntimeError(f"filester ticket failed for {slug}")

    def _fetch_html(self, url: str) -> BeautifulSoup:
        host = host_key_from_url(url)
        tuner = global_tuner()
        last_error: Exception | None = None
        headers = {
            "Accept": "text/html,application/xhtml+xml",
            "Referer": f"{filester_origin}/",
        }
        for attempt in range(filester_retries):
            try:
                resp = send(
                    request(
                        url,
                        headers=headers,
                        extensions={"timeout": filester_timeout},
                    )
                )
            except request_error as exc:
                last_error = exc
                reason = classify_pressure(exc=exc)
                if reason:
                    tuner.record_pressure(host, reason)
                time.sleep(retry_delay(attempt))
                continue
            try:
                status = int(resp.status)
                retry_after_hdr = resp.headers.get("Retry-After")
                raw = resp.read()
            finally:
                resp.close()
            if status in (429, 503):
                last_error = RuntimeError(f"HTTP {status} fetching {url}")
                tuner.record_pressure(host, f"http_{status}")
                ra = parse_retry_after(retry_after_hdr)
                time.sleep(retry_delay(attempt, retry_after=ra))
                continue
            if status >= 400:
                last_error = RuntimeError(f"HTTP {status} fetching {url}")
                if status in (403, 404):
                    break
                time.sleep(retry_delay(attempt))
                continue
            return BeautifulSoup(raw, "html.parser")
        raise RuntimeError(f"failed to fetch filester page: {url}") from last_error

    @staticmethod
    def _normalize_page_key(url: str) -> str:
        parsed = urlparse(url)
        page = parse_qs_page(parsed.query) or "1"
        path = parsed.path.rstrip("/") or "/"
        return f"{parsed.netloc.lower()}{path}?page={page}"
