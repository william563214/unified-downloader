"""IDM-style multi-connection segmented HTTP download with resume.

When a connection finishes it splits the largest remaining incomplete segment
in half and reuses the free connection. Segment map is persisted beside the
.part file for restart resume. Falls back to single-connection when the host
does not advertise Accept-Ranges / HTTP 206.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from threading import Event, Lock
from typing import Any

import requests
from requests import Session

from udl.download.partial import (
    discard_partial,
    finish_partial,
    labels_of,
    part_info,
    saved_labels,
    segment_state_suffix,
)
from udl.download.rate import make_job_limiter, rate_limiter, throttle
from udl.events import emitter
from udl.naming import detect_media_type
from udl.network.adaptive import (
    classify_pressure,
    global_tuner,
    host_key_from_url,
    parse_retry_after,
    retry_delay,
    wait_retry,
)

# lowercase constants
default_connections = 8
default_per_host_cap = 8
min_segment_bytes = 256 * 1024
# for is_replaced
answers_needed = 16
refusals_allowed = 8  # in a row
clock_step = 1.1  # labels made from the time count seconds
segment_state_version = 1


@dataclass
class segment:
    """one byte range [start, end] inclusive end; done when current > end."""

    id: int
    start: int
    end: int
    current: int = 0

    @property
    def remaining(self) -> int:
        if self.current > self.end:
            return 0
        return self.end - self.current + 1

    @property
    def done(self) -> bool:
        return self.current > self.end

    @property
    def downloaded(self) -> int:
        if self.current <= self.start:
            return 0
        return min(self.current, self.end + 1) - self.start

    def to_dict(self) -> dict[str, int]:
        return {
            "id": self.id,
            "start": self.start,
            "end": self.end,
            "current": self.current,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> segment:
        return cls(
            id=int(data["id"]),
            start=int(data["start"]),
            end=int(data["end"]),
            current=int(data.get("current", data["start"])),
        )


@dataclass
class segment_state:
    """persisted multi-connection download state for one file."""

    version: int = segment_state_version
    url: str = ""
    total: int = 0
    labels: list[str] = field(default_factory=list)
    segments: list[segment] = field(default_factory=list)
    next_id: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "url": self.url,
            "total": self.total,
            "labels": self.labels,
            "segments": [s.to_dict() for s in self.segments],
            "next_id": self.next_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> segment_state:
        segs = [segment.from_dict(s) for s in (data.get("segments") or [])]
        next_id = int(data.get("next_id") or 0)
        if segs and next_id <= max(s.id for s in segs):
            next_id = max(s.id for s in segs) + 1
        return cls(
            version=int(data.get("version") or segment_state_version),
            url=str(data.get("url") or ""),
            total=int(data.get("total") or 0),
            labels=saved_labels(data),
            segments=segs,
            next_id=next_id,
        )

    def alloc_id(self) -> int:
        sid = self.next_id
        self.next_id += 1
        return sid

    def info(self) -> part_info:
        """shares the list of labels with this state."""
        return part_info(self.total, self.labels)

    def total_downloaded(self) -> int:
        return sum(s.downloaded for s in self.segments)


def state_path_for(tmp: Path) -> Path:
    return tmp.with_name(tmp.name + segment_state_suffix)


def load_state(path: Path) -> segment_state | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        return segment_state.from_dict(data)
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        return None


def save_state(path: Path, state: segment_state) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(state.to_dict(), ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    tmp.replace(path)


def saved_segments(tmp: Path) -> segment_state | None:
    """the state next to ``tmp`` when it describes bytes that are really there."""
    state = load_state(state_path_for(tmp)) if tmp.is_file() else None
    if state is None or not state.total_downloaded() or tmp.stat().st_size != state.total:
        return None
    return state


def initial_segments(total: int, connections: int) -> list[segment]:
    """split [0, total-1] into up to `connections` contiguous ranges."""
    if total <= 0:
        return []
    n = max(1, min(connections, total))
    # avoid tiny first pieces when file is small
    while n > 1 and (total // n) < min_segment_bytes:
        n -= 1
    segs: list[segment] = []
    base = total // n
    rem = total % n
    start = 0
    for i in range(n):
        length = base + (1 if i < rem else 0)
        end = start + length - 1
        segs.append(segment(id=i, start=start, end=end, current=start))
        start = end + 1
    return segs


def split_largest(state: segment_state) -> segment | None:
    """split the largest incomplete segment in half; return the new half or None."""
    candidates = [s for s in state.segments if not s.done and s.remaining >= min_segment_bytes * 2]
    if not candidates:
        return None
    target = max(candidates, key=lambda s: s.remaining)
    # split remaining bytes in half from current cursor
    remaining = target.remaining
    first_len = remaining // 2
    if first_len < min_segment_bytes:
        return None
    mid = target.current + first_len - 1
    new_start = mid + 1
    new_end = target.end
    if new_start > new_end:
        return None
    target.end = mid
    new_seg = segment(
        id=state.alloc_id(),
        start=new_start,
        end=new_end,
        current=new_start,
    )
    state.segments.append(new_seg)
    return new_seg


def content_encoding(headers: Any, name: str = "") -> str | None:
    """the compression of a response body, or None when it is sent as is.

    Some servers label a stored ``.tar.gz`` this way; with ``name`` given, that
    counts as sent as is, because the compressed bytes are the file.
    """
    value = (headers.get("Content-Encoding") or "").strip().lower()
    if value in {"gzip", "x-gzip"} and name.lower().endswith(
        (".gz", ".tgz", ".gzip", ".svgz")
    ):
        return None
    return value if value and value != "identity" else None


def is_never_html(name: str) -> bool:
    """true for file names that cannot belong to a web page."""
    # .m4s: Bilibili stream parts
    return name.lower().endswith((".m4s", ".m2ts", ".iso", ".pdf")) or detect_media_type(
        name
    ) in {"video", "audio", "image", "archive", "program"}


def is_page_instead_of_file(
    headers: Any,
    name: str,
    info: part_info,
    *,
    expected_size: int | None,
    saved: part_info | None,
) -> bool:
    """true when a login page or a JSON error came back instead of the file."""
    content_type = (headers.get("Content-Type") or "").lower()
    if "text/html" in content_type:
        own_names: tuple[str, ...] = (".html", ".htm", ".xhtml")
    elif "json" in content_type:
        own_names = (".json",)
    else:
        return False
    known = saved.total if saved is not None else expected_size
    if headers.get("Content-Range") and info.total in (None, known):
        return False  # a piece of something; pages are sent whole
    # text/html is also what a download script sends when it sets no type
    disposition = (headers.get("Content-Disposition") or "").strip().lower()
    if disposition.startswith("attachment") or name.lower().endswith(own_names):
        return False
    if is_never_html(name):
        return True
    # other names may really be a page; then it is the one found earlier
    if saved is not None:
        same_size = info.total is not None and info.total == saved.total
        return not (same_size or saved.matches(info))
    if info.total is None:
        return expected_size == 0  # HEAD said so, and a file would be empty
    return expected_size is not None and info.total != expected_size


def is_text_answer(headers: Any) -> bool:
    """true when the body may be an error text."""
    content_type = (headers.get("Content-Type") or "").lower()
    return not content_type or any(t in content_type for t in ("text/", "json", "xml"))


def is_much_smaller(size: int | None, expected_size: int | None) -> bool:
    """true for an error text; a site's own size may be rounded, so allow for that."""
    return size is not None and expected_size is not None and size * 2 < expected_size


def retry_after_message(status: int, seconds: float) -> str:
    return f"HTTP {status}: the host asked to wait {int(seconds)} seconds before retrying"


def probe_validators(
    session: Session,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
    use_head: bool = True,
) -> dict[str, Any]:
    """lightweight HEAD/Range probe for size ETag Last-Modified Accept-Ranges."""
    req = dict(headers or {})
    response = None
    try:
        if use_head:
            response = session.head(url, headers=req, allow_redirects=True, timeout=timeout)
            if response.status_code in (403, 405, 501) or response.status_code >= 500:
                response = None
    except requests.RequestException:
        response = None
    if response is None or response.status_code >= 400:
        range_headers = dict(req)
        range_headers["Range"] = "bytes=0-0"
        response = session.get(
            url,
            headers=range_headers,
            allow_redirects=True,
            timeout=timeout,
            stream=True,
        )
        response.close()
    hdrs = response.headers
    total = None
    cr = hdrs.get("Content-Range")
    if cr and "/" in cr:
        t = cr.split("/")[-1].strip()
        if t.isdigit():
            total = int(t)
    if total is None:
        cl = hdrs.get("Content-Length")
        if cl and cl.isdigit() and response.status_code != 206:
            total = int(cl)
    accept = (hdrs.get("Accept-Ranges") or "").lower()
    accept_ranges = "bytes" in accept or response.status_code == 206
    return {
        "url": str(response.url or url),
        "total": total,
        "etag": hdrs.get("ETag") or hdrs.get("Etag"),
        "last_modified": hdrs.get("Last-Modified"),
        "accept_ranges": accept_ranges,
        "content_encoding": content_encoding(hdrs),
        "headers": hdrs,
        "status": response.status_code,
    }


def response_info(response: requests.Response, name: str) -> part_info:
    """size and version of the whole remote file, from a 206 or a 200 response."""
    headers = response.headers
    if response.status_code == 206:
        size = (headers.get("Content-Range") or "").rpartition("/")[2].strip()
    elif content_encoding(headers, name):
        size = ""  # Content-Length counts compressed bytes
    else:
        size = headers.get("Content-Length") or ""
    return part_info(
        total=int(size) if size.isdigit() else None,
        labels=labels_of(headers.get("ETag"), headers.get("Last-Modified")),
    )


def _starts_at(response: requests.Response, start: int, end: int) -> bool:
    """whether a 206 holds the wanted bytes, as far as it says so."""
    sent = re.match(r"bytes (\d+)-", response.headers.get("Content-Range") or "")
    if sent:
        return int(sent[1]) == start
    return response.headers.get("Content-Length") in (None, str(end - start + 1))


class cannot_tell(RuntimeError):
    """no usable answer to the question whether the file was replaced."""


class says_nothing(cannot_tell):
    """the answers are fine but give neither a size nor a version."""


def ask_remote(
    session: Session,
    url: str,
    name: str,
    saved: part_info,
    *,
    headers: dict[str, str] | None,
    timeout: float,
) -> tuple[part_info | None, int | None, float | None]:
    """size and labels of the file now, or None; the status; the wait asked for."""
    try:
        # closed unread, so that the next request makes a new connection
        with session.get(
            url, headers={**(headers or {}), "Range": "bytes=0-0"}, timeout=timeout, stream=True
        ) as response:
            info = response_info(response, name)
    except requests.RequestException:
        return None, None, None
    if (
        response.status_code in (200, 206)
        and not is_much_smaller(info.total, saved.total)
        and not is_page_instead_of_file(
            response.headers, name, info, expected_size=None, saved=saved
        )
    ):
        return info, response.status_code, None
    wait = None
    if classify_pressure(status=response.status_code):
        wait = parse_retry_after(response.headers.get("Retry-After"))
    return None, response.status_code, wait


def is_replaced(
    ask: Callable[[part_info], tuple[part_info | None, int | None, float | None]],
    saved: part_info,
    stated: part_info,
    *,
    cancel: Event | None,
    on_wait: Callable[[str], None],
) -> bool:
    """whether another version took the place of ``saved``; only for a resume.

    ``stated`` is the answer that raised the question.

    Behind a load balancer every node may have its own label, so a new one says
    little: the file is replaced when the saved labels are gone and a new one is
    still there a second later. Labels that never come back follow the clock or
    change every time; they are dropped from ``saved``.
    """

    def _answer() -> part_info:
        for attempt in range(refusals_allowed):
            if cancel is not None and cancel.is_set():
                raise InterruptedError("cancelled")
            info, status, wait = ask(saved)
            if info is not None:
                if info.total is None and not info.labels:
                    raise says_nothing("the server gives neither a size nor a version")
                return info
            if status in (403, 404):
                break
            if status is not None and wait is not None:
                on_wait(retry_after_message(status, wait))
            wait_retry(retry_delay(attempt, retry_after=wait), cancel)
        raise cannot_tell(f"HTTP {status}" if status else "no connection")

    earlier: list[part_info] = []
    for later in (False, True):
        if later:
            wait_retry(clock_step, cancel)
        found: list[part_info] = []
        while len(found) < answers_needed:
            info = _answer()
            if saved.matches(info):
                for seen in (*earlier, *found, info):
                    saved.remember(seen)
                return False
            if any(e.matches(info) for e in earlier):
                return True
            found.append(info)
        if any(saved.differs_in_size(f) for f in found):
            return True
        earlier = found
    if saved.differs_in_size(stated) and not any(f.total for f in earlier):
        raise says_nothing("only HEAD gives a size")
    saved.labels.clear()
    return False


def _probe_problem(
    probe: dict[str, Any],
    name: str,
    *,
    expected_size: int | None,
    saved: part_info | None,
) -> str | None:
    """why the probe answer does not describe the file, or None when it does."""
    if probe["status"] not in (200, 206):
        return f"HTTP {probe['status']}"
    info = part_info(probe["total"], labels_of(probe["etag"], probe["last_modified"]))
    if is_page_instead_of_file(
        probe["headers"], name, info, expected_size=expected_size, saved=saved
    ):
        return unexpected_page
    # an error text sent as 200 has a size, and maybe an ETag, of its own
    wanted = saved.total if saved else expected_size
    if not probe["content_encoding"] and is_much_smaller(info.total, wanted):
        return f"the answer has {info.total} bytes instead of {wanted}"
    return None


unexpected_page = "unexpected HTML or JSON response; the link may have expired"


@dataclass
class _runtime:
    state: segment_state
    lock: Lock = field(default_factory=Lock)
    cancel: Event | None = None
    last_save: float = 0.0
    last_emit: float = 0.0
    started: float = field(default_factory=time.perf_counter)
    bytes_at_start: int = 0
    # false until the first answer to a new download confirms the size
    version_known: bool = False
    # live AIMD worker cap (may drop below initial connections)
    worker_limit: int = default_connections
    host_key: str = "unknown"


def download_file_segmented(
    *,
    url: str,
    dest: Path,
    file_id: str,
    job_id: str,
    session: Session,
    connections: int = default_connections,
    retries: int = 5,
    timeout: float = 30.0,
    chunk_size: int = 64 * 1024,
    progress_interval: float = 0.25,
    cancel: Event | None = None,
    emit: emitter | None = None,
    headers: dict[str, str] | None = None,
    expected_size: int | None = None,
    etag: str | None = None,
    last_modified: str | None = None,
    accept_ranges: bool | None = None,
    asked_url: str | None = None,
    job_limiter: rate_limiter | None = None,
    state_save_interval: float = 1.0,
) -> Path:
    """multi-connection download into dest; returns final path.

    Falls back to raising ``SegmentedUnsupported`` when Range is unavailable
    so the caller can use the single-connection path.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    meta_path = state_path_for(tmp)

    if dest.exists() and dest.stat().st_size > 0:
        if emit:
            emit.done(job=job_id, file=file_id, path=str(dest))
        return dest

    def _announce(message: str) -> None:
        if emit and saved is not None:
            emit.progress(
                job=job_id,
                file=file_id,
                bytes=saved.total_downloaded(),
                total=saved.total,
                message=message,
            )

    def _ask(saved: part_info) -> tuple[part_info | None, int | None, float | None]:
        # the address given first: a redirect may lead to every node
        return ask_remote(
            session, asked_url or url, dest.name, saved, headers=headers, timeout=timeout
        )

    saved = saved_segments(tmp)
    use_head = True
    head_size: int | None = None
    for attempt in range(max(1, retries)):
        status, ra = None, None
        try:
            probe = probe_validators(
                session, url, headers=headers, timeout=timeout, use_head=use_head
            )
            if (
                use_head
                and saved is not None
                and probe["status"] == 200
                and _probe_problem(
                    probe, dest.name, expected_size=expected_size, saved=saved.info()
                )
            ):
                # HEAD may have a type or size of its own: ask for the file
                use_head = False
                if not is_much_smaller(probe["total"], saved.total):
                    head_size = probe["total"]
                probe = probe_validators(
                    session, url, headers=headers, timeout=timeout, use_head=False
                )
        except requests.RequestException as exc:
            problem: str | None = str(exc)
        else:
            status = probe["status"]
            problem = _probe_problem(
                probe,
                dest.name,
                expected_size=expected_size,
                saved=saved.info() if saved else None,
            )
            info = part_info(probe["total"], labels_of(probe["etag"], probe["last_modified"]))
            if info == part_info():
                info.total = head_size  # nothing else tells about a new version
            if (
                problem is None
                and saved is not None
                and (info.total is not None or info.labels)
            ):
                known = saved.info()
                # HEAD may be wrong or come from another node: ask for the file
                try:
                    if not known.matches(info) and is_replaced(
                        _ask, known, info, cancel=cancel, on_wait=_announce
                    ):
                        saved = None
                except cannot_tell as exc:
                    if not (isinstance(exc, says_nothing) and info.total == expected_size):
                        raise RuntimeError(
                            "cannot continue the download: cannot tell whether the file "
                            f"has changed ({exc}); if it has changed, remove {tmp.name}"
                        ) from exc
                    saved = None  # two answers to HEAD agree on the new size
        if problem is None:
            break
        if saved is None:
            # nothing to lose: the single connection does its own retries
            raise SegmentedUnsupported(problem)
        if status in (403, 404) or attempt + 1 >= retries:
            raise RuntimeError(
                f"cannot continue the download: {problem}; "
                f"if the file has changed, remove {tmp.name}"
            )
        if classify_pressure(status=status):
            ra = parse_retry_after(probe["headers"].get("Retry-After"))
        delay = retry_delay(attempt, retry_after=ra)
        if status is not None and ra is not None:
            _announce(retry_after_message(status, ra))
        wait_retry(delay, cancel)
    final_url = str(probe.get("url") or url)
    total = probe.get("total")
    if total is None:
        total = expected_size
    can_range = bool(probe.get("accept_ranges"))
    if accept_ranges is False:
        can_range = False
    if accept_ranges is True:
        can_range = True

    if saved is not None:
        # these worked before; the answers to the segments show if they still do
        total, can_range = saved.total, True
    elif probe.get("content_encoding"):
        # sizes and ranges count compressed bytes, not the file
        raise SegmentedUnsupported("server compresses the file")

    if not can_range or not total or int(total) <= 0:
        raise SegmentedUnsupported("server does not support ranged downloads")

    total = int(total)
    host = host_key_from_url(final_url)
    tuner = global_tuner()
    # adaptive suggest never exceeds caller ceiling (user max)
    ceiling = max(1, min(int(connections), default_per_host_cap, 32))
    adaptive_n = tuner.suggest(host, ceiling=ceiling, initial=ceiling)
    worker_n = max(1, min(adaptive_n, ceiling))

    if saved is None:
        conns = worker_n
        segs = initial_segments(total, conns)
        state = segment_state(
            url=final_url,
            total=total,
            labels=labels_of(
                probe.get("etag") or etag, probe.get("last_modified") or last_modified
            ),
            segments=segs,
            next_id=len(segs),
        )
        discard_partial(tmp)
        # preallocate sparse-ish file
        with tmp.open("wb") as fh:
            if total > 0:
                fh.truncate(total)
        save_state(meta_path, state)
    else:
        state = saved
        state.url = final_url

    rt = _runtime(
        state=state,
        cancel=cancel,
        bytes_at_start=state.total_downloaded(),
        version_known=saved is not None,
        worker_limit=worker_n,
        host_key=host,
    )
    limiter = job_limiter or make_job_limiter(None)
    # set when the other connections' work is useless too
    stop = Event()
    remote = state.info()
    # pool sized to user ceiling so AIMD can ramp up within the same download
    max_workers = max(1, min(ceiling, len([s for s in state.segments if not s.done]) or 1))

    def _emit_progress(force: bool = False, message: str | None = None) -> None:
        if not emit:
            return
        now = time.perf_counter()
        if not force and not message and (now - rt.last_emit) < progress_interval:
            return
        with rt.lock:
            downloaded = state.total_downloaded()
            segs_payload = [
                {
                    "id": s.id,
                    "start": s.start,
                    "end": s.end,
                    "current": s.current,
                    "downloaded": s.downloaded,
                    "total": s.end - s.start + 1,
                    "done": s.done,
                }
                for s in sorted(state.segments, key=lambda x: x.start)
            ]
        elapsed = max(now - rt.started, 1e-6)
        bps = max(0.0, (downloaded - rt.bytes_at_start) / elapsed)
        active = sum(
            1
            for s in segs_payload
            if not s["done"] and s["downloaded"] < s["total"]
        )
        with rt.lock:
            reported = min(active, rt.worker_limit) if active else rt.worker_limit
        emit.progress(
            job=job_id,
            file=file_id,
            bytes=downloaded,
            total=total,
            bps=bps,
            segments=segs_payload,
            connections=reported,
            message=message,
        )
        rt.last_emit = now

    def _maybe_save(force: bool = False) -> None:
        now = time.perf_counter()
        if not force and (now - rt.last_save) < state_save_interval:
            return
        with rt.lock:
            save_state(meta_path, state)
        rt.last_save = now

    def _apply_pressure(reason: str) -> None:
        new_limit = tuner.record_pressure(rt.host_key, reason)
        with rt.lock:
            rt.worker_limit = max(1, min(new_limit, ceiling))

    def _apply_success() -> None:
        new_limit = tuner.record_success(rt.host_key)
        with rt.lock:
            rt.worker_limit = max(1, min(new_limit, ceiling))

    def _remember(info: part_info, asked: float) -> None:
        """note the labels; during a download they decide nothing."""
        with rt.lock:
            if not rt.version_known:
                if remote.differs_in_size(info):
                    # the size found first was wrong; one connection needs none
                    raise SegmentedUnsupported("the size of the file is not certain")
                remote.labels.extend(v for v in info.labels if v not in remote.labels)
                rt.version_known = True
            remote.remember(info, asked)

    def _stop_if_resized() -> None:
        info = _ask(remote)[0]
        if info is not None and remote.differs_in_size(info):
            stop.set()
            raise remote_file_changed("the size of the file on the server has changed")

    def _download_one(seg_id: int) -> None:
        last_error: Exception | None = None
        attempt = -1
        while attempt + 1 < retries:
            attempt += 1
            if cancel is not None and cancel.is_set():
                raise InterruptedError("cancelled")
            if stop.is_set():
                return
            with rt.lock:
                seg = next((s for s in state.segments if s.id == seg_id), None)
                if seg is None or seg.done:
                    return
                start = seg.current
                end = seg.end
            if start > end:
                return
            req_headers = dict(headers or {})
            req_headers["Range"] = f"bytes={start}-{end}"
            asked = time.perf_counter()
            try:
                response = session.get(
                    final_url,
                    headers=req_headers,
                    stream=True,
                    timeout=timeout,
                )
            except requests.RequestException as exc:
                last_error = exc
                reason = classify_pressure(exc=exc)
                if reason:
                    _apply_pressure(reason)
                wait_retry(retry_delay(attempt), cancel)
                continue

            with response:
                if response.status_code not in (206, 200):
                    last_error = RuntimeError(f"HTTP {response.status_code}")
                    if response.status_code == 416:
                        if not rt.version_known:
                            raise SegmentedUnsupported("server refuses the ranges")
                        _stop_if_resized()
                    if response.status_code in (403, 404):
                        break
                    reason = classify_pressure(status=response.status_code)
                    ra = None
                    if reason:
                        _apply_pressure(reason)
                        ra = parse_retry_after(response.headers.get("Retry-After"))
                    delay = retry_delay(attempt, retry_after=ra)
                    if ra is not None:
                        _emit_progress(
                            message=retry_after_message(response.status_code, ra)
                        )
                    wait_retry(delay, cancel)
                    continue
                info = response_info(response, dest.name)
                wrong: str | None = None
                if is_page_instead_of_file(
                    response.headers,
                    dest.name,
                    info,
                    expected_size=expected_size,
                    saved=remote,
                ):
                    wrong = unexpected_page
                elif is_much_smaller(info.total, total) and (
                    rt.version_known or is_text_answer(response.headers)
                ):
                    # an error text sent as 200
                    wrong = f"the answer has {info.total} bytes instead of {total}"
                elif response.status_code == 206 and not _starts_at(response, start, end):
                    wrong = "the answer is for another part of the file"
                if wrong is not None:
                    last_error = RuntimeError(wrong)
                    wait_retry(retry_delay(attempt), cancel)
                    continue
                if content_encoding(response.headers):
                    raise SegmentedUnsupported("server compresses the file")
                if response.status_code == 200 and (start > 0 or info.total is None):
                    # server ignored Range — not usable for segmented
                    raise SegmentedUnsupported("server ignored Range header")
                if rt.version_known and remote.differs_in_size(info):
                    last_error = RuntimeError("the server sends files of different sizes")
                    response.close()
                    _stop_if_resized()
                    wait_retry(retry_delay(attempt), cancel)
                    continue
                _remember(info, asked)

                offset = start
                try:
                    with tmp.open("r+b") as fh:
                        fh.seek(offset)
                        for chunk in response.iter_content(chunk_size=chunk_size):
                            if cancel is not None and cancel.is_set():
                                raise InterruptedError("cancelled")
                            if stop.is_set():
                                return
                            if not chunk:
                                continue
                            # do not write past segment end
                            with rt.lock:
                                seg = next(
                                    (s for s in state.segments if s.id == seg_id),
                                    None,
                                )
                                if seg is None:
                                    return
                                remain = seg.end - offset + 1
                                if remain <= 0:
                                    return
                                if len(chunk) > remain:
                                    chunk = chunk[:remain]
                            throttle(len(chunk), limiter)
                            fh.write(chunk)
                            fh.flush()  # the state must not claim what a kill would lose
                            offset += len(chunk)
                            with rt.lock:
                                seg = next(
                                    (s for s in state.segments if s.id == seg_id),
                                    None,
                                )
                                if seg is not None:
                                    seg.current = offset
                            _emit_progress()
                            _maybe_save()
                            if offset > end:
                                break
                except InterruptedError:
                    _maybe_save(force=True)
                    raise
                except OSError as exc:
                    last_error = exc
                    reason = classify_pressure(exc=exc)
                    if reason:
                        _apply_pressure(reason)
                    if offset > start:
                        attempt = 0  # it brought something: the others count anew
                    wait_retry(retry_delay(attempt), cancel)
                    continue

            with rt.lock:
                seg = next((s for s in state.segments if s.id == seg_id), None)
                finished = seg is not None and seg.current > seg.end
                partial = seg is not None and seg.current > start
            # outside the lock: these helpers take it themselves
            if finished:
                _apply_success()
                _maybe_save(force=True)
                return
            if partial:
                # partial progress kept; retry remaining
                last_error = RuntimeError("incomplete segment read")
                attempt = 0
                wait_retry(retry_delay(attempt), cancel)
                continue
            last_error = last_error or RuntimeError("segment download stalled")
            wait_retry(retry_delay(attempt), cancel)

        if cancel is not None and cancel.is_set():
            raise InterruptedError("cancelled")
        raise RuntimeError(f"segment {seg_id} failed: {last_error}")

    try:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            inflight: dict[Future[None], int] = {}

            def _submit_pending() -> None:
                with rt.lock:
                    pending = [s for s in state.segments if not s.done]
                    active_ids = set(inflight.values())
                    free_slots = max(0, rt.worker_limit - len(inflight))
                    for seg in pending:
                        if free_slots <= 0:
                            break
                        if seg.id in active_ids:
                            continue
                        fut = pool.submit(_download_one, seg.id)
                        inflight[fut] = seg.id
                        free_slots -= 1

            _submit_pending()
            _emit_progress(force=True)

            while inflight:
                if cancel is not None and cancel.is_set():
                    for fut in list(inflight):
                        fut.cancel()
                    raise InterruptedError("cancelled")
                done_futs = [f for f in inflight if f.done()]
                if not done_futs:
                    time.sleep(0.05)
                    continue
                for fut in done_futs:
                    inflight.pop(fut)
                    # _download_one already retries; surface failure to caller
                    try:
                        fut.result()
                    except (SegmentedUnsupported, remote_file_changed):
                        stop.set()
                        raise

                    # dynamic split: reuse freed connection on the largest remnant
                    with rt.lock:
                        new_seg = None
                        if len(inflight) < rt.worker_limit:
                            new_seg = split_largest(state)
                        if new_seg is not None:
                            save_state(meta_path, state)
                    _submit_pending()
                    _emit_progress()

            with rt.lock:
                incomplete = [s for s in state.segments if not s.done]
            if incomplete:
                raise RuntimeError(
                    f"{len(incomplete)} segment(s) incomplete after worker pool exit"
                )

        with rt.lock:
            downloaded = state.total_downloaded()
        if downloaded != total:
            # verify file size as well
            actual = tmp.stat().st_size if tmp.is_file() else 0
            if actual != total:
                raise RuntimeError(
                    f"size mismatch: got {downloaded}/{actual} expected {total}"
                )

        _emit_progress(force=True)
        finish_partial(tmp, dest)
        if emit:
            emit.done(job=job_id, file=file_id, path=str(dest))
        return dest
    except InterruptedError:
        _maybe_save(force=True)
        raise
    except SegmentedUnsupported:
        raise
    except Exception:
        _maybe_save(force=True)
        raise


class SegmentedUnsupported(RuntimeError):
    """raised when the remote does not support multi-connection Range downloads."""


class remote_file_changed(RuntimeError):
    """the size of the file changed during the download."""


# silence unused asdict lint when helpers grow
_ = asdict
