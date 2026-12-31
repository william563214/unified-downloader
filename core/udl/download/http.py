"""Shared HTTP download engine with resume retries concurrency and cancel."""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event

import requests
from requests import Response, Session
from urllib3.exceptions import HTTPError

from udl.download.partial import (
    discard_partial,
    finish_partial,
    load_part_info,
    part_info,
    save_part_info,
)
from udl.download.rate import (
    configure_global_limiter,
    make_job_limiter,
    rate_limiter,
    throttle,
)
from udl.download.segmented import (
    SegmentedUnsupported,
    ask_remote,
    cannot_tell,
    content_encoding,
    default_connections,
    download_file_segmented,
    is_much_smaller,
    is_page_instead_of_file,
    is_replaced,
    is_text_answer,
    remote_file_changed,
    response_info,
    retry_after_message,
    saved_segments,
    state_path_for,
    unexpected_page,
)
from udl.events import emitter
from udl.network import (
    active_download_guard,
    active_network,
    apply_to_session,
    classify_pressure,
    default_user_agent,
    global_tuner,
    host_key_from_url,
    parse_retry_after,
    retry_delay,
    wait_retry,
)

# defaults (lowercase constants per project convention)
# small enough that slow links still show progress and stop promptly
default_chunk_size = 64 * 1024
default_timeout = 30.0
default_retries = 5
default_workers = 3

# sites that must not use multi-connection segmented downloads
# (auth cookies signed URLs or non-HTTP backends)
segmented_excluded_sites = frozenset({"gofile", "bunkr", "filester", "iwara", "mega"})


@dataclass
class download_options:
    """options for a batch of HTTP downloads."""

    output_dir: Path
    workers: int = default_workers
    retries: int = default_retries
    timeout: float = default_timeout
    chunk_size: int = default_chunk_size
    user_agent: str = default_user_agent
    headers: dict[str, str] | None = None
    cancel: Event | None = None
    progress_interval: float = 0.25
    # per-job speed cap (bytes/sec); global cap comes from network_settings
    speed_limit_bps: int | None = None
    aria2_enabled: bool | None = None
    aria2_rpc_url: str | None = None
    aria2_rpc_secret: str | None = None
    # multi-connection segmented (IDM-style); None = follow network_settings
    segmented: bool | None = None
    connections: int | None = None
    per_host_connections: int | None = None
    global_max_connections: int | None = None
    adaptive_concurrency: bool | None = None
    # fragment / external backend (native | aria2c | ffmpeg); None = network
    external_downloader: str | None = None
    concurrent_fragments: int | None = None
    # filled by engine
    _job_limiter: rate_limiter | None = field(default=None, repr=False, compare=False)


@dataclass
class download_item:
    """one remote file to fetch."""

    url: str
    dest: Path
    file_id: str
    name: str
    expected_size: int | None = None
    headers: dict[str, str] | None = None
    etag: str | None = None
    last_modified: str | None = None
    accept_ranges: bool | None = None
    # before a redirect, which may lead to another host each time; only for the
    # question whether the file was replaced
    asked_url: str | None = None


ProgressCb = Callable[[str, int, int | None, float], None]


def options_from_network(
    output_dir: Path,
    *,
    workers: int = default_workers,
    retries: int = default_retries,
    cancel: Event | None = None,
    headers: dict[str, str] | None = None,
    speed_limit_bps: int | None = None,
    segmented: bool | None = None,
    connections: int | None = None,
) -> download_options:
    """build download_options seeded from active network_settings."""
    net = active_network()
    job_limit = speed_limit_bps
    if job_limit is None:
        job_limit = net.job_speed_limit_bps
    configure_global_limiter(net.speed_limit_bps)
    conns = connections if connections is not None else net.connections
    return download_options(
        output_dir=output_dir,
        workers=workers,
        retries=retries,
        cancel=cancel,
        headers=headers,
        user_agent=net.user_agent or default_user_agent,
        speed_limit_bps=job_limit,
        aria2_enabled=net.aria2_enabled,
        aria2_rpc_url=net.aria2_rpc_url,
        aria2_rpc_secret=net.aria2_rpc_secret,
        # None = decide later via should_use_segmented (site-aware)
        segmented=segmented,
        connections=conns,
        per_host_connections=net.per_host_connections,
        global_max_connections=net.global_max_connections,
        adaptive_concurrency=net.adaptive_concurrency,
        external_downloader=net.external_downloader,
        concurrent_fragments=net.concurrent_fragments,
        _job_limiter=make_job_limiter(job_limit),
    )


def effective_connections(opts: download_options, url: str | None = None) -> int:
    """resolve connection count; optionally AIMD-tuned per host."""
    net = active_network()
    conns = opts.connections if opts.connections is not None else net.connections
    host_cap = (
        opts.per_host_connections
        if opts.per_host_connections is not None
        else net.per_host_connections
    )
    conns = int(conns or default_connections)
    host_cap = int(host_cap or default_connections)
    ceiling = max(1, min(conns, host_cap, 32))
    adaptive = (
        opts.adaptive_concurrency
        if opts.adaptive_concurrency is not None
        else net.adaptive_concurrency
    )
    if not adaptive or not url:
        return ceiling
    tuner = global_tuner()
    global_max = (
        opts.global_max_connections
        if opts.global_max_connections is not None
        else net.global_max_connections
    )
    tuner.configure(
        initial=conns,
        per_host_max=host_cap,
        global_max=int(global_max or 24),
        enabled=True,
    )
    return tuner.suggest(url, ceiling=ceiling, initial=conns)


def should_use_segmented(opts: download_options, *, site: str | None = None) -> bool:
    """decide whether multi-connection segmented download is allowed.

    - denylist sites (gofile bunkr filester iwara mega) never use segmented
    - opts.segmented True/False forces on/off (still respects denylist)
    - otherwise follow network.segmented_enabled
    - non-direct sites also need network.segmented_for_sites
    """
    if site and site in segmented_excluded_sites:
        return False
    net = active_network()
    if opts.segmented is False:
        return False
    if opts.segmented is True:
        return True
    if not net.segmented_enabled:
        return False
    if site and site != "direct" and not net.segmented_for_sites:
        return False
    # direct (or unknown) with segmented_enabled
    return True


def _make_session(opts: download_options) -> Session:
    session = Session()
    headers = {
        "User-Agent": opts.user_agent,
        "Accept": "*/*",
        # sizes and ranges must count the bytes that are written to disk
        "Accept-Encoding": "identity",
        "Connection": "keep-alive",
    }
    if opts.headers:
        headers.update(opts.headers)
    session.headers.update(headers)
    apply_to_session(session)
    # keep explicit User-Agent from opts after apply_to_session
    session.headers["User-Agent"] = opts.user_agent
    return session


def _is_cancelled(cancel: Event | None) -> bool:
    return cancel is not None and cancel.is_set()


def _resumed_info(
    response: Response, part_size: int, name: str, saved: part_info
) -> part_info | None:
    """what a 206 continues at ``part_size``; None when it does not say so."""
    if content_encoding(response.headers, name):
        return None
    info = response_info(response, name)
    sent = response.headers.get("Content-Range")
    if sent:
        match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+|\*)", sent)
        if match is None or int(match[1]) != part_size:
            return None
        end = int(match[2]) + 1
    else:
        end = part_size + int(response.headers.get("Content-Length") or 0)
        if end != saved.total:
            return None
    if info.total is None and saved.total is not None:
        if end > saved.total:
            return None  # a larger file
        if end == saved.total:
            info.total = end
    return info


def saved_info(tmp: Path) -> part_info | None:
    """the remote file that ``tmp`` holds a part of."""
    if state_path_for(tmp).is_file():
        state = saved_segments(tmp)
        return state.info() if state else None
    return load_part_info(tmp) if tmp.is_file() and tmp.stat().st_size else None


def _refusal(
    response: Response,
    info: part_info,
    saved: part_info | None,
    *,
    expected_size: int | None,
    saved_bytes: int,
    part_is_useless: bool,
) -> str | None:
    """why a 200 must not replace the saved part, or None when it is the file."""
    got = "an unknown number of" if info.total is None else info.total
    if saved is None or saved.total is None:
        # sites may give a rounded or wrong size: only an error text is refused
        wanted = max(expected_size or 0, saved_bytes)
        if is_much_smaller(info.total, wanted) and is_text_answer(response.headers):
            return f"the server sent {got} bytes instead of {wanted}"
        return None
    if saved.matches(info) or (
        info.total is not None
        and not is_much_smaller(info.total, saved.total)
        and (info.total == saved.total or info.labels or part_is_useless)
    ):
        return None
    return f"the server sent {got} bytes instead of {saved.total}"


def _iter_body(response: Response, chunk_size: int, name: str) -> Iterator[bytes]:
    """the file's bytes: decoded, unless the compressed bytes are the file."""
    headers = response.headers
    if not content_encoding(headers) or content_encoding(headers, name):
        yield from response.iter_content(chunk_size=chunk_size)
        return
    try:
        yield from response.raw.stream(chunk_size, decode_content=False)
    except HTTPError as exc:
        raise requests.ConnectionError(exc) from exc


def download_file(
    item: download_item,
    opts: download_options,
    session: Session | None = None,
    *,
    job_id: str,
    emit: emitter | None = None,
) -> Path:
    """download one file with Range resume and retries. returns final path."""
    # prefer aria2 when enabled and reachable; only fall back if unreachable
    aria2_client = None
    try:
        from udl.download.aria2 import download_file_aria2, try_aria2_client

        aria2_client = try_aria2_client(
            opts, emit=emit, job_id=job_id, file_id=item.file_id
        )
    except Exception:  # noqa: BLE001 — treat as unreachable
        aria2_client = None
    if aria2_client is not None:
        try:
            return download_file_aria2(
                item, opts, aria2_client, job_id=job_id, emit=emit
            )
        finally:
            aria2_client.close()

    own_session = session is None
    session = session or _make_session(opts)
    cancel = opts.cancel
    dest = item.dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    job_limiter = opts._job_limiter or make_job_limiter(opts.speed_limit_bps)

    if dest.exists() and dest.stat().st_size > 0:
        if emit:
            emit.done(job=job_id, file=item.file_id, path=str(dest))
        if own_session:
            session.close()
        return dest

    # multi-connection segmented path (falls back on SegmentedUnsupported)
    # callers (base/direct) set opts.segmented via should_use_segmented(site=...)
    conns = effective_connections(opts, item.url)
    expected_size = item.expected_size or None  # some servers answer HEAD with 0
    # saved segments are finished here even when the host limit has dropped to one
    # and a .part of the single connection is finished by a single connection
    has_segments = state_path_for(tmp).is_file()
    if opts.segmented is True and (
        has_segments or (conns > 1 and saved_info(tmp) is None)
    ):
        for start_over in (True, False):
            try:
                with active_download_guard():
                    path = download_file_segmented(
                        url=item.url,
                        dest=dest,
                        file_id=item.file_id,
                        job_id=job_id,
                        session=session,
                        connections=conns,
                        retries=opts.retries,
                        timeout=opts.timeout,
                        chunk_size=opts.chunk_size,
                        progress_interval=opts.progress_interval,
                        cancel=cancel,
                        emit=emit,
                        headers=item.headers,
                        expected_size=item.expected_size,
                        etag=item.etag,
                        last_modified=item.last_modified,
                        accept_ranges=item.accept_ranges,
                        asked_url=item.asked_url,
                        job_limiter=job_limiter,
                    )
                if own_session:
                    session.close()
                return path
            except SegmentedUnsupported:
                break
            except Exception as exc:
                if isinstance(exc, remote_file_changed):
                    discard_partial(tmp)
                    if start_over:
                        continue
                    break  # it keeps growing: one answer has a fixed length
                if own_session:
                    session.close()
                raise

    def _ask(saved: part_info) -> tuple[part_info | None, int | None, float | None]:
        return ask_remote(
            session,
            item.asked_url or item.url,
            dest.name,
            saved,
            headers=item.headers,
            timeout=opts.timeout,
        )

    def _is_resized(saved: part_info) -> bool:
        now = _ask(saved)[0]
        return now is not None and saved.differs_in_size(now)

    def _announce(message: str) -> None:
        if emit:
            emit.progress(
                job=job_id,
                file=item.file_id,
                bytes=part_size,
                total=expected_size,
                bps=0,
                message=message,
            )

    last_error: Exception | None = None
    host = host_key_from_url(item.url)
    tuner = global_tuner()
    try:
        with active_download_guard():
            # Saved bytes stay until the server really sends the file again.
            from_start = False  # they cannot be continued
            checked = False  # .part is of the version that the server has now
            resized = False
            known: part_info | None = None
            attempt = 0
            while attempt < opts.retries:
                if _is_cancelled(cancel):
                    raise InterruptedError("cancelled")

                saved = saved_info(tmp)
                if saved is not None and saved == known:
                    saved = known  # it also has the labels of the last answer
                known = saved
                part_size = 0
                if (
                    saved is not None
                    # a later run has nothing to check an answer against
                    and (checked or saved != part_info())
                    and not from_start
                    and not state_path_for(tmp).is_file()
                ):
                    part_size = tmp.stat().st_size
                req_headers: dict[str, str] = {}
                if item.headers:
                    req_headers.update(item.headers)
                if part_size > 0:
                    req_headers["Range"] = f"bytes={part_size}-"

                try:
                    response = session.get(
                        item.url,
                        headers=req_headers,
                        stream=True,
                        timeout=opts.timeout,
                    )
                except requests.RequestException as exc:
                    last_error = exc
                    reason = classify_pressure(exc=exc)
                    if reason:
                        tuner.record_pressure(host, reason)
                    wait_retry(retry_delay(attempt), cancel)
                    attempt += 1
                    continue

                with response:
                    status = response.status_code
                    if status == 416 and saved is not None and part_size > 0:
                        # one server may be wrong, but not if the size is another now
                        response.close()
                        from_start = (
                            part_size == saved.total  # nothing left to ask for
                            or attempt + 2 >= opts.retries
                            or _is_resized(saved)
                        )
                        if from_start:
                            continue
                    if status not in (200, 206):
                        last_error = RuntimeError(f"HTTP {status} for {item.url}")
                        if status in (403, 404):
                            break
                        reason = classify_pressure(status=status)
                        ra = None
                        if reason:
                            tuner.record_pressure(host, reason)
                            ra = parse_retry_after(
                                response.headers.get("Retry-After")
                            )
                        delay = retry_delay(attempt, retry_after=ra)
                        if ra is not None:
                            _announce(retry_after_message(status, ra))
                        wait_retry(delay, cancel)
                        attempt += 1
                        continue

                    info = response_info(response, dest.name)
                    hint = ""
                    if saved is not None:
                        hint = f"; if the file has changed, remove {tmp.name}"
                    if is_page_instead_of_file(
                        response.headers,
                        dest.name,
                        info,
                        expected_size=item.expected_size,
                        saved=saved,
                    ):
                        last_error = RuntimeError(unexpected_page + hint)
                        wait_retry(retry_delay(attempt), cancel)
                        attempt += 1
                        continue

                    if status == 206 and part_size > 0 and saved is not None:
                        resumed = _resumed_info(response, part_size, dest.name, saved)
                        if resumed is None:
                            from_start = True  # costs no attempt
                            continue
                        ask_first = (
                            not checked
                            and (resumed.total is not None or resumed.labels)
                            and not saved.matches(resumed)
                        )
                        if ask_first:
                            response.close()
                            try:
                                from_start = is_replaced(
                                    _ask, saved, resumed, cancel=cancel, on_wait=_announce
                                )
                            except cannot_tell as exc:
                                last_error = RuntimeError(
                                    f"cannot tell whether the file has changed ({exc}){hint}"
                                )
                                break
                            checked = True
                            save_part_info(tmp, saved)
                            continue
                        checked = True
                        if saved.differs_in_size(resumed):
                            last_error = RuntimeError(
                                f"the server sends files of different sizes{hint}"
                            )
                            response.close()
                            if not _is_resized(saved):
                                wait_retry(retry_delay(attempt), cancel)
                                attempt += 1
                            elif resized:
                                break
                            else:
                                from_start = resized = True
                            continue
                        saved.remember(resumed)
                        save_part_info(tmp, saved)
                        info = resumed

                    if status == 200:
                        problem = _refusal(
                            response,
                            info,
                            saved,
                            expected_size=expected_size,
                            saved_bytes=tmp.stat().st_size if saved else 0,
                            part_is_useless=from_start,
                        )
                        if problem is not None:
                            last_error = RuntimeError(problem + hint)
                            wait_retry(retry_delay(attempt), cancel)
                            attempt += 1
                            continue

                    if status == 200 or part_size == 0:
                        # the whole file: a server without Range starts over
                        discard_partial(tmp)
                        part_size = 0
                        from_start = False
                        checked = True
                        if not content_encoding(response.headers, dest.name):
                            save_part_info(tmp, info)

                    total = info.total
                    if total is None and not content_encoding(
                        response.headers, dest.name
                    ):
                        total = (saved.total if saved and part_size else None) or expected_size

                    try:
                        _write_stream(
                            response,
                            tmp,
                            name=dest.name,
                            part_size=part_size,
                            total=total,
                            opts=opts,
                            job_id=job_id,
                            file_id=item.file_id,
                            emit=emit,
                            job_limiter=job_limiter,
                        )
                    except InterruptedError:
                        raise
                    except OSError as exc:
                        last_error = exc
                        if load_part_info(tmp) is None:
                            discard_partial(tmp)
                        reason = classify_pressure(exc=exc)
                        if reason:
                            tuner.record_pressure(host, reason)
                        wait_retry(retry_delay(attempt), cancel)
                        attempt += 1
                        continue

                    size = tmp.stat().st_size
                    if size != total and (
                        total is not None
                        or (
                            is_much_smaller(size, expected_size)
                            and is_text_answer(response.headers)
                        )
                    ):
                        last_error = RuntimeError(
                            f"size mismatch: got {size} expected {total or expected_size}"
                        )
                        # a shorter file is what a lost connection leaves
                        # but it may also be an error text that says nothing about itself
                        error_text = (
                            info == part_info()
                            and is_text_answer(response.headers)
                            and is_much_smaller(size, total)
                        )
                        if (
                            total is None
                            or size > total
                            or error_text
                            or not load_part_info(tmp)
                        ):
                            discard_partial(tmp)
                        # some servers limit the length of an answer
                        short = total is not None and 0 < part_size < size < total
                        attempt = 0 if short and not error_text else attempt + 1
                        continue

                    tuner.record_success(host)
                    finish_partial(tmp, dest)
                    if emit:
                        emit.progress(
                            job=job_id,
                            file=item.file_id,
                            bytes=dest.stat().st_size if dest.is_file() else 0,
                            total=total,
                            connections=1,
                        )
                        emit.done(job=job_id, file=item.file_id, path=str(dest))
                    return dest
    finally:
        if own_session:
            session.close()

    if _is_cancelled(cancel):
        raise InterruptedError("cancelled")
    raise RuntimeError(f"failed to download {item.name}: {last_error}")


def _write_stream(
    response: Response,
    tmp: Path,
    *,
    name: str,
    part_size: int,
    total: int | None,
    opts: download_options,
    job_id: str,
    file_id: str,
    emit: emitter | None,
    job_limiter: rate_limiter | None = None,
) -> None:
    downloaded = part_size
    start = time.perf_counter()
    last_emit = 0.0
    with tmp.open("ab") as fh:
        for chunk in _iter_body(response, opts.chunk_size, name):
            if _is_cancelled(opts.cancel):
                raise InterruptedError("cancelled")
            if not chunk:
                continue
            throttle(len(chunk), job_limiter)
            fh.write(chunk)
            downloaded += len(chunk)
            now = time.perf_counter()
            if emit and (now - last_emit) >= opts.progress_interval:
                elapsed = max(now - start, 1e-6)
                bps = (downloaded - part_size) / elapsed
                emit.progress(
                    job=job_id,
                    file=file_id,
                    bytes=downloaded,
                    total=total,
                    bps=bps,
                )
                last_emit = now
    if emit:
        elapsed = max(time.perf_counter() - start, 1e-6)
        bps = (downloaded - part_size) / elapsed
        emit.progress(
            job=job_id,
            file=file_id,
            bytes=downloaded,
            total=total,
            bps=bps,
        )


def download_many(
    items: list[download_item],
    opts: download_options,
    *,
    job_id: str,
    emit: emitter | None = None,
) -> tuple[int, int]:
    """download multiple files with a shared thread pool. returns (ok, failed)."""
    if not items:
        return 0, 0

    configure_global_limiter(active_network().speed_limit_bps)
    if opts._job_limiter is None and opts.speed_limit_bps:
        opts._job_limiter = make_job_limiter(opts.speed_limit_bps)

    # probe aria2 once; if down, all files use built-in
    aria2 = None
    try:
        from udl.download.aria2 import try_aria2_client

        aria2 = try_aria2_client(
            opts, emit=emit, job_id=job_id, file_id=items[0].file_id
        )
    except Exception:  # noqa: BLE001
        aria2 = None
    if aria2 is None:
        # prevent per-file re-probe inside download_file
        opts.aria2_enabled = False

    session = _make_session(opts)
    ok = 0
    failed = 0
    try:
        workers = max(1, min(opts.workers, len(items)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {}
            for item in items:
                if aria2 is not None:
                    from udl.download.aria2 import download_file_aria2

                    fut = pool.submit(
                        download_file_aria2,
                        item,
                        opts,
                        aria2,
                        job_id=job_id,
                        emit=emit,
                    )
                else:
                    fut = pool.submit(
                        download_file,
                        item,
                        opts,
                        session,
                        job_id=job_id,
                        emit=emit,
                    )
                futures[fut] = item
            for fut in as_completed(futures):
                item = futures[fut]
                if _is_cancelled(opts.cancel):
                    break
                try:
                    fut.result()
                    ok += 1
                except InterruptedError:
                    failed += 1
                    if emit:
                        emit.cancel(job=job_id)
                    break
                except Exception as exc:  # noqa: BLE001 — surface per-file errors
                    failed += 1
                    if emit:
                        emit.error(
                            job=job_id,
                            file=item.file_id,
                            message=str(exc),
                            code="download_failed",
                        )
    finally:
        session.close()
        if aria2 is not None:
            aria2.close()
    return ok, failed
