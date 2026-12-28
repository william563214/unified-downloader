"""Iwara local subscriptions and custom home sections in SQLite.

Local author/playlist subscriptions plus optional import of account
following (see ``import_following_authors``).
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from itertools import count
from typing import Any

from udl.extractors.iwara import iwara_origin
from udl.extractors.iwara_auth import iwara_login_expired
from udl.extractors.iwara_browse import annotate_local_status, iwara_browser
from udl.extractors.iwara_filters import apply_filters, browse_filters, filters_from_args
from udl.store.queue import queue_job, save_queue_job

# iwara_subscription_items.settled: a finished sync covered everything down to
# this item, so a later one stops here. Guests do not see private videos, so what
# a guest finished says nothing to a sync with a login.
unsettled = 0
settled_guest = 1
settled_login = 2

# iwara_subscriptions.login_level
login_used = 1  # synced with a login before: without one, say so
login_synced = 2  # and such a sync finished

# pages with new videos that one sync reads to reach the last finished one
catch_up_pages = 20

# the whole network, once two subscriptions in a row meet them; an HTTP 5xx, also
# iwara_unreachable, is an answer about one
network_errors = (
    "cloudflare_challenge:",
    "cloudflare_blocked:",
    "iwara_unreachable: could not reach Iwara",
)

# last_checked_at; milliseconds keep the order of quick syncs
_now = "strftime('%Y-%m-%d %H:%M:%f', 'now')"


class iwara_sync_busy(RuntimeError):
    """another process is syncing the same database."""


@dataclass
class subscription:
    id: int
    kind: str
    key: str
    title: str
    remote_id: str | None = None
    enabled: bool = True
    last_checked_at: str | None = None
    last_seen_video_id: str | None = None
    filter_json: dict[str, Any] = field(default_factory=dict)
    new_count: int = 0
    created_at: str | None = None
    updated_at: str | None = None
    login_level: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "key": self.key,
            "title": self.title,
            "remote_id": self.remote_id,
            "enabled": self.enabled,
            "last_checked_at": self.last_checked_at,
            "last_seen_video_id": self.last_seen_video_id,
            "filters": self.filter_json,
            "new_count": self.new_count,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "source_url": (
                f"{iwara_origin}/profile/{self.key}"
                if self.kind == "author"
                else f"{iwara_origin}/playlist/{self.key}"
            ),
        }


@dataclass
class home_section:
    id: int
    name: str
    query_kind: str
    query_value: str
    sort: str = "date"
    rating: str | None = None
    enabled: bool = True
    position: int = 0
    filter_json: dict[str, Any] = field(default_factory=dict)
    created_at: str | None = None
    updated_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "query_kind": self.query_kind,
            "query_value": self.query_value,
            "sort": self.sort,
            "rating": self.rating,
            "enabled": self.enabled,
            "position": self.position,
            "filters": self.filter_json,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _row_sub(row: sqlite3.Row) -> subscription:
    raw = row["filter_json"] or "{}"
    try:
        filters = json.loads(raw)
    except json.JSONDecodeError:
        filters = {}
    return subscription(
        id=int(row["id"]),
        kind=row["kind"],
        key=row["key"],
        title=row["title"] or row["key"],
        remote_id=row["remote_id"],
        enabled=bool(row["enabled"]),
        last_checked_at=row["last_checked_at"],
        last_seen_video_id=row["last_seen_video_id"],
        filter_json=filters if isinstance(filters, dict) else {},
        new_count=int(row["new_count"] or 0),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        login_level=row["login_level"],
    )


def _row_section(row: sqlite3.Row) -> home_section:
    raw = row["filter_json"] or "{}"
    try:
        filters = json.loads(raw)
    except json.JSONDecodeError:
        filters = {}
    return home_section(
        id=int(row["id"]),
        name=row["name"],
        query_kind=row["query_kind"],
        query_value=row["query_value"] or "",
        sort=row["sort"] or "date",
        rating=row["rating"],
        enabled=bool(row["enabled"]),
        position=int(row["position"] or 0),
        filter_json=filters if isinstance(filters, dict) else {},
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def add_subscription(
    conn: sqlite3.Connection,
    *,
    kind: str,
    key: str,
    title: str | None = None,
    remote_id: str | None = None,
    filters: dict[str, Any] | None = None,
) -> subscription:
    kind = kind.strip().lower()
    if kind in {"user", "profile"}:
        kind = "author"
    if kind not in {"author", "playlist"}:
        raise ValueError(f"unsupported subscription kind: {kind}")
    key = key.strip().lstrip("@").strip("/")
    if not key:
        raise ValueError("empty subscription key")
    title = (title or key).strip() or key
    conn.execute(
        """
        insert into iwara_subscriptions (
          kind, key, title, remote_id, enabled, filter_json, updated_at
        ) values (?, ?, ?, ?, 1, ?, datetime('now'))
        on conflict(kind, key) do update set
          title=excluded.title,
          remote_id=coalesce(excluded.remote_id, iwara_subscriptions.remote_id),
          enabled=1,
          filter_json=coalesce(excluded.filter_json, iwara_subscriptions.filter_json),
          updated_at=datetime('now')
        """,
        (
            kind,
            key,
            title,
            remote_id,
            json.dumps(filters or {}, ensure_ascii=False),
        ),
    )
    conn.commit()
    row = conn.execute(
        "select * from iwara_subscriptions where kind = ? and key = ?",
        (kind, key),
    ).fetchone()
    return _row_sub(row)


def list_subscriptions(
    conn: sqlite3.Connection,
    *,
    enabled_only: bool = False,
) -> list[subscription]:
    sql = "select * from iwara_subscriptions"
    if enabled_only:
        sql += " where enabled = 1"
    sql += " order by updated_at desc, id desc"
    return [_row_sub(row) for row in conn.execute(sql).fetchall()]


def import_following_authors(
    conn: sqlite3.Connection,
    *,
    use_cloudflare_bypass: bool = False,
    max_pages: int = 100,
) -> dict[str, Any]:
    """import the logged-in account's following list into local subscriptions."""
    from udl.extractors.iwara_auth import (
        iwara_auth_error,
        list_following,
        normalize_following_entry,
        whoami,
    )

    account = whoami(use_cloudflare_bypass=use_cloudflare_bypass)
    if not account.logged_in or not account.user_id:
        message = account.warning or "iwara_login_required: login required to import following"
        raise iwara_auth_error(*message.split(": ", 1))

    rows = list_following(
        account.user_id,
        max_pages=max_pages,
        use_cloudflare_bypass=use_cloudflare_bypass,
    )
    added: list[dict[str, Any]] = []
    updated: list[dict[str, Any]] = []
    skipped = 0
    for row in rows:
        entry = normalize_following_entry(row)
        if entry is None:
            skipped += 1
            continue
        existing = conn.execute(
            "select id from iwara_subscriptions where kind = ? and key = ?",
            ("author", entry["username"]),
        ).fetchone()
        sub = add_subscription(
            conn,
            kind="author",
            key=entry["username"],
            title=entry["name"],
            remote_id=entry["user_id"] or None,
        )
        payload = sub.to_dict()
        if existing is None:
            added.append(payload)
        else:
            updated.append(payload)
    return {
        "account": account.to_dict(),
        "fetched": len(rows),
        "added": len(added),
        "updated": len(updated),
        "skipped": skipped,
        "subscriptions_added": added,
        "subscriptions_updated": updated,
    }


def remove_subscription(conn: sqlite3.Connection, sub_id: int) -> bool:
    cur = conn.execute("delete from iwara_subscriptions where id = ?", (sub_id,))
    conn.execute("delete from iwara_subscription_items where source_id = ?", (sub_id,))
    conn.commit()
    return cur.rowcount > 0


def set_subscription_enabled(
    conn: sqlite3.Connection,
    sub_id: int,
    enabled: bool,
) -> subscription | None:
    conn.execute(
        """
        update iwara_subscriptions
        set enabled = ?, updated_at = datetime('now')
        where id = ?
        """,
        (1 if enabled else 0, sub_id),
    )
    conn.commit()
    row = conn.execute(
        "select * from iwara_subscriptions where id = ?", (sub_id,)
    ).fetchone()
    return _row_sub(row) if row else None


def list_new_items(
    conn: sqlite3.Connection,
    *,
    source_id: int | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    clauses = ["seen = 0"]
    params: list[Any] = []
    if source_id is not None:
        clauses.append("source_id = ?")
        params.append(source_id)
    where = " and ".join(clauses)
    rows = conn.execute(
        f"""
        select * from iwara_subscription_items
        where {where}
        order by discovered_at desc
        limit ?
        """,
        [*params, max(1, min(limit, 500))],
    ).fetchall()
    items: list[dict[str, Any]] = []
    for row in rows:
        payload = {}
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except json.JSONDecodeError:
            payload = {}
        item = {
            "id": row["id"],
            "source_id": row["source_id"],
            "video_id": row["video_id"],
            "title": row["title"],
            "discovered_at": row["discovered_at"],
            "seen": bool(row["seen"]),
            "enqueued": bool(row["enqueued"]),
            **(payload if isinstance(payload, dict) else {}),
        }
        items.append(item)
    return annotate_local_status(conn, items)


def mark_items_seen(
    conn: sqlite3.Connection,
    *,
    source_id: int | None = None,
    video_ids: list[str] | None = None,
) -> int:
    if video_ids:
        placeholders = ",".join("?" for _ in video_ids)
        cur = conn.execute(
            f"""
            update iwara_subscription_items
            set seen = 1
            where video_id in ({placeholders})
            """,
            video_ids,
        )
    elif source_id is not None:
        cur = conn.execute(
            "update iwara_subscription_items set seen = 1 where source_id = ?",
            (source_id,),
        )
    else:
        cur = conn.execute("update iwara_subscription_items set seen = 1 where seen = 0")
    # refresh new_count
    if source_id is not None:
        conn.execute(
            """
            update iwara_subscriptions
            set new_count = (
              select count(*) from iwara_subscription_items
              where source_id = ? and seen = 0
            ),
            updated_at = datetime('now')
            where id = ?
            """,
            (source_id, source_id),
        )
    else:
        conn.execute(
            """
            update iwara_subscriptions
            set new_count = (
              select count(*) from iwara_subscription_items
              where source_id = iwara_subscriptions.id and seen = 0
            ),
            updated_at = datetime('now')
            """
        )
    conn.commit()
    return cur.rowcount


def _filters_from_stored(raw: dict[str, Any] | None) -> browse_filters | None:
    if not raw:
        return None
    return filters_from_args(
        min_likes=raw.get("min_likes"),
        max_likes=raw.get("max_likes"),
        min_views=raw.get("min_views"),
        max_views=raw.get("max_views"),
        date_from=raw.get("date_from"),
        date_to=raw.get("date_to"),
        include_tags=",".join(raw.get("include_tags") or [])
        if isinstance(raw.get("include_tags"), list)
        else raw.get("include_tags"),
        exclude_tags=",".join(raw.get("exclude_tags") or [])
        if isinstance(raw.get("exclude_tags"), list)
        else raw.get("exclude_tags"),
        title=",".join(raw.get("title_keywords") or [])
        if isinstance(raw.get("title_keywords"), list)
        else raw.get("title") or raw.get("title_keywords"),
        title_mode=str(raw.get("title_mode") or "all"),
        rating=raw.get("rating"),
    )


@contextmanager
def _sync_lock(conn: sqlite3.Connection) -> Iterator[None]:
    """one sync at a time across the app, "import and sync" and the CLI.

    The lock is an open transaction on a file next to the database, so the OS
    releases it even when the process is killed.
    """
    db_file = conn.execute("pragma database_list").fetchone()[2]
    lock = sqlite3.connect(f"{db_file}.iwara-sync", timeout=0, isolation_level=None)
    try:
        try:
            lock.execute("begin exclusive")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise
            raise iwara_sync_busy("iwara sync already running") from exc
        yield
    finally:
        lock.close()


def sync_subscription(
    conn: sqlite3.Connection,
    browser: iwara_browser,
    sub: subscription,
    *,
    output_dir: str,
    enqueue: bool = True,
    max_pages: int = 5,
    cloudflare_bypass: bool = False,
    quality: str | None = None,
) -> dict[str, Any]:
    """fetch the videos added since the last finished sync and optionally enqueue them.

    ``max_pages`` is how far a first sync reads. Later ones read on to a settled
    item, at most ``catch_up_pages`` at a time; the next sync gets further, as
    pages of known videos do not count.
    """
    filters = _filters_from_stored(sub.filter_json)
    new_items: list[dict[str, Any]] = []
    found: set[str] = set()
    on_pages: set[str] = set()
    newest_id: str | None = None
    error: str | None = None
    incomplete = False

    used_login = logged_in = browser.logged_in()
    # the first sync with a login looks again at what a guest could not see
    min_pages = max_pages if logged_in and sub.login_level < login_synced else 1
    stop_level = settled_login if logged_in else settled_guest
    first_sync = not conn.execute(
        "select 1 from iwara_subscription_items where source_id = ? and settled > 0 limit 1",
        (sub.id,),
    ).fetchone()
    reached = False
    catch_up = max(catch_up_pages, max_pages)

    for page in count():
        if sub.kind == "author":
            result = browser.author(sub.key, page=page, sort="date")
        else:
            result = browser.playlist(sub.key, page=page)
        if result.error:
            error = result.error
            break
        # logged out meanwhile: this page may lack private videos
        logged_in = logged_in and bool(browser.extractor.token)
        ids = {str(item.get("video_id") or "") for item in result.items}
        if ids <= on_pages:  # empty, or the site repeats its last page
            break
        on_pages |= ids
        fresh = False
        for item in apply_filters(result.items, filters) if filters else result.items:
            vid = str(item.get("video_id") or "")
            # a page shifts when a video is posted meanwhile, repeating an item
            if not vid or vid in found:
                continue
            if newest_id is None:
                newest_id = vid
            known = conn.execute(
                """
                select settled from iwara_subscription_items
                where source_id = ? and video_id = ?
                """,
                (sub.id, vid),
            ).fetchone()
            if known is None:
                found.add(vid)
                new_items.append(item)
                fresh = True
            elif known["settled"] >= stop_level:
                reached = True
                if page + 1 >= min_pages:
                    break
        if not result.has_more:
            break
        if reached:
            if page + 1 >= min_pages:
                break
        elif first_sync:
            if page + 1 >= max_pages:
                break
        elif fresh:
            catch_up -= 1
            if catch_up <= 0:
                incomplete = True
                break

    finished = newest_id is not None and not error and not incomplete
    if not logged_in and (used_login or sub.login_level) and not error:
        # public videos are still added, but what the login covered stays as it was
        error = str(iwara_login_expired())

    annotate_local_status(conn, new_items)
    enqueued = 0
    for item in new_items:
        vid = str(item.get("video_id") or "")
        conn.execute(
            """
            insert or ignore into iwara_subscription_items (
              source_id, video_id, title, payload_json, seen, enqueued, settled
            ) values (?, ?, ?, ?, 0, 0, 0)
            """,
            (
                sub.id,
                vid,
                item.get("title"),
                json.dumps(item, ensure_ascii=False),
            ),
        )
        if enqueue and item.get("local_status") not in {"downloaded", "queued"}:
            job_id = str(uuid.uuid4())
            url = str(item.get("canonical_url") or f"{iwara_origin}/video/{vid}")
            save_queue_job(
                conn,
                queue_job(
                    id=job_id,
                    url=url,
                    output_dir=output_dir,
                    status="queued",
                    site="iwara",
                    title=str(item.get("title") or vid),
                    quality=quality,
                    cloudflare_bypass=cloudflare_bypass,
                    metadata={
                        "item_id": vid,
                        "site": "iwara",
                        "title": item.get("title"),
                        "author": item.get("author"),
                        "canonical_url": url,
                        "thumbnail_url": item.get("thumbnail_url"),
                    },
                    options={"source": "iwara_subscription", "subscription_id": sub.id},
                ),
            )
            conn.execute(
                """
                update iwara_subscription_items
                set enqueued = 1 where source_id = ? and video_id = ?
                """,
                (sub.id, vid),
            )
            enqueued += 1
            item["local_status"] = "queued"

    if finished:
        # a first sync is where every later one stops, with or without a login
        level = settled_login if logged_in or first_sync else settled_guest
        conn.execute(
            """
            update iwara_subscription_items set settled = ?
            where source_id = ? and settled < ?
            """,
            (level, sub.id, level),
        )
    login_level = 0
    if used_login:
        login_level = login_synced if finished and logged_in else login_used
    conn.execute(
        f"""
        update iwara_subscriptions
        set last_checked_at = {_now},
            last_seen_video_id = coalesce(?, last_seen_video_id),
            login_level = max(login_level, ?),
            new_count = (
              select count(*) from iwara_subscription_items
              where source_id = ? and seen = 0
            ),
            updated_at = datetime('now')
        where id = ?
        """,
        (newest_id if finished and not error else None, login_level, sub.id, sub.id),
    )
    conn.commit()
    return {
        "subscription_id": sub.id,
        "kind": sub.kind,
        "key": sub.key,
        "new_count": len(new_items),
        "enqueued": enqueued,
        "newest_video_id": newest_id,
        "error": error,
        # older new videos remain; the next sync goes on with them
        "incomplete": incomplete,
        "items": new_items,
    }


def _failed(sub: subscription, error: str) -> dict[str, Any]:
    return {"subscription_id": sub.id, "kind": sub.kind, "key": sub.key, "error": error}


def sync_all_subscriptions(
    conn: sqlite3.Connection,
    browser: iwara_browser,
    *,
    output_dir: str,
    enqueue: bool = True,
    max_pages: int = 5,
    cloudflare_bypass: bool = False,
    quality: str | None = None,
) -> dict[str, Any]:
    with _sync_lock(conn):
        started = conn.execute(f"select {_now}").fetchone()[0]
        subs = list_subscriptions(conn, enabled_only=True)
        # longest unchecked first, so a sync that stops early goes on there next time;
        # a time in the future (the clock was put back) says nothing
        subs.sort(
            key=lambda s: (
                s.last_checked_at if s.last_checked_at and s.last_checked_at <= started else "",
                s.id,
            )
        )
        results = []
        blocked: str | None = None
        network_failures = 0
        for sub in subs:
            if blocked:
                results.append({**_failed(sub, blocked), "skipped": True})
                continue
            try:
                result = sync_subscription(
                    conn,
                    browser,
                    sub,
                    output_dir=output_dir,
                    enqueue=enqueue,
                    max_pages=max_pages,
                    cloudflare_bypass=cloudflare_bypass,
                    quality=quality,
                )
            except Exception as exc:  # noqa: BLE001
                # one broken subscription must not stop the others
                conn.rollback()
                conn.execute(
                    f"update iwara_subscriptions set last_checked_at = {_now} where id = ?",
                    (sub.id,),
                )
                conn.commit()
                result = _failed(sub, str(exc) or type(exc).__name__)
            results.append(result)
            error = str(result["error"] or "")
            login_failure = browser.extractor.login_failure
            network_failures = network_failures + 1 if error.startswith(network_errors) else 0
            rate_limited = error.startswith("iwara_rate_limited:")
            # every further request would meet the same obstacle
            if login_failure or rate_limited or network_failures == 2:
                blocked = error
            if rate_limited and len(results) > 1:
                # the ones before used up the limit, maybe every time: it goes first next
                # time. Limited as the first one, it does count as checked
                conn.execute(
                    "update iwara_subscriptions set last_checked_at = ? where id = ?",
                    (sub.last_checked_at, sub.id),
                )
                conn.commit()
            if login_failure:
                # there was a login: once it is gone, the next syncs must still say so
                conn.execute(
                    "update iwara_subscriptions set login_level = ? where login_level = 0",
                    (login_used,),
                )
                conn.commit()
    return {
        "subscriptions": len(subs),
        "new_total": sum(int(r.get("new_count") or 0) for r in results),
        "enqueued_total": sum(int(r.get("enqueued") or 0) for r in results),
        "results": results,
    }


def enqueue_videos(
    conn: sqlite3.Connection,
    items: list[dict[str, Any]],
    *,
    output_dir: str,
    cloudflare_bypass: bool = False,
    quality: str | None = None,
    skip_downloaded: bool = True,
) -> dict[str, Any]:
    annotate_local_status(conn, items)
    enqueued = 0
    skipped = 0
    jobs: list[dict[str, Any]] = []
    for item in items:
        vid = str(item.get("video_id") or item.get("item_id") or "")
        if not vid:
            continue
        if skip_downloaded and item.get("local_status") == "downloaded":
            skipped += 1
            continue
        if item.get("local_status") == "queued":
            skipped += 1
            continue
        job_id = str(uuid.uuid4())
        url = str(item.get("canonical_url") or f"{iwara_origin}/video/{vid}")
        job = queue_job(
            id=job_id,
            url=url,
            output_dir=output_dir,
            status="queued",
            site="iwara",
            title=str(item.get("title") or vid),
            quality=quality,
            cloudflare_bypass=cloudflare_bypass,
            metadata={
                "item_id": vid,
                "site": "iwara",
                "title": item.get("title"),
                "author": item.get("author"),
                "canonical_url": url,
                "thumbnail_url": item.get("thumbnail_url"),
            },
            options={"source": "iwara_browse"},
        )
        save_queue_job(conn, job)
        enqueued += 1
        item["local_status"] = "queued"
        jobs.append(job.to_dict())
    return {"enqueued": enqueued, "skipped": skipped, "jobs": jobs}


# ── custom home sections ─────────────────────────────────────────────────────


def add_home_section(
    conn: sqlite3.Connection,
    *,
    name: str,
    query_kind: str,
    query_value: str = "",
    sort: str = "date",
    rating: str | None = None,
    filters: dict[str, Any] | None = None,
    position: int | None = None,
) -> home_section:
    kind = query_kind.strip().lower()
    if kind not in {"home", "search", "tag", "author", "playlist"}:
        raise ValueError(f"unsupported home section kind: {kind}")
    name = (name or "").strip() or f"{kind}:{query_value or sort}"
    if position is None:
        row = conn.execute(
            "select coalesce(max(position), -1) + 1 from iwara_home_sections"
        ).fetchone()
        position = int(row[0] if row else 0)
    cur = conn.execute(
        """
        insert into iwara_home_sections (
          name, query_kind, query_value, sort, rating, enabled, position, filter_json
        ) values (?, ?, ?, ?, ?, 1, ?, ?)
        """,
        (
            name,
            kind,
            query_value or "",
            sort or "date",
            rating,
            position,
            json.dumps(filters or {}, ensure_ascii=False),
        ),
    )
    conn.commit()
    row = conn.execute(
        "select * from iwara_home_sections where id = ?",
        (cur.lastrowid,),
    ).fetchone()
    return _row_section(row)


def list_home_sections(
    conn: sqlite3.Connection,
    *,
    enabled_only: bool = False,
) -> list[home_section]:
    sql = "select * from iwara_home_sections"
    if enabled_only:
        sql += " where enabled = 1"
    sql += " order by position asc, id asc"
    return [_row_section(row) for row in conn.execute(sql).fetchall()]


def remove_home_section(conn: sqlite3.Connection, section_id: int) -> bool:
    cur = conn.execute("delete from iwara_home_sections where id = ?", (section_id,))
    conn.commit()
    return cur.rowcount > 0


def fetch_home_section(
    browser: iwara_browser,
    section: home_section,
    *,
    page: int = 0,
    limit: int = 32,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    filters = _filters_from_stored(section.filter_json)
    rating = section.rating
    kind = section.query_kind
    if kind == "home":
        result = browser.home(
            sort=section.sort,
            page=page,
            limit=limit,
            rating=rating,
            filters=filters,
        )
    elif kind == "search":
        result = browser.search(
            section.query_value,
            page=page,
            limit=limit,
            sort=(
                section.sort
                if section.sort in {"relevance", "date", "views", "likes"}
                else "relevance"
            ),
            rating=rating,
            filters=filters,
        )
    elif kind == "tag":
        result = browser.tag(
            section.query_value,
            page=page,
            limit=limit,
            sort=section.sort,
            rating=rating,
            filters=filters,
        )
    elif kind == "author":
        result = browser.author(
            section.query_value,
            page=page,
            limit=limit,
            sort=section.sort,
            rating=rating,
            filters=filters,
        )
    elif kind == "playlist":
        result = browser.playlist(
            section.query_value,
            page=page,
            limit=limit,
            filters=filters,
        )
    else:
        return {"section": section.to_dict(), "error": f"unknown kind {kind}"}
    payload = result.to_dict()
    if conn is not None and payload.get("items"):
        annotate_local_status(conn, payload["items"])
    payload["section"] = section.to_dict()
    return payload
