"""Optional Supabase (Postgres) state store.

Enabled only when SUPABASE_DB_URL is set; otherwise every function is a
no-op / returns None and the bot keeps using its JSON files in data/. Every
failure degrades to that file fallback — the database must never be the
reason a cycle fails to run.

Tables (created on first use, RLS enabled with no policies so the public
publishable key cannot read or write them):
  momentum_entries  one row per tracked story signature (momentum.py state)
  article_snapshots every article seen by each hourly collect (raw RSS data)
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from typing import Iterator, Optional

from .config import log

SNAPSHOT_RETENTION_DAYS = 7

_SCHEMA = """
create table if not exists momentum_entries (
    id bigserial primary key,
    signature jsonb not null,
    buckets jsonb not null,
    updated_at timestamptz not null default now()
);
create table if not exists article_snapshots (
    id bigserial primary key,
    collected_at timestamptz not null default now(),
    feed text,
    title text not null,
    source text,
    link text,
    published_utc text,
    feed_position int
);
create index if not exists article_snapshots_collected_at_idx
    on article_snapshots (collected_at);
alter table momentum_entries enable row level security;
alter table article_snapshots enable row level security;
"""

_schema_ready = False


def enabled() -> bool:
    return bool(os.environ.get("SUPABASE_DB_URL"))


@contextmanager
def _conn() -> Iterator:
    global _schema_ready
    import psycopg2

    conn = psycopg2.connect(os.environ["SUPABASE_DB_URL"], connect_timeout=15)
    try:
        if not _schema_ready:
            with conn.cursor() as cur:
                cur.execute(_SCHEMA)
            conn.commit()
            _schema_ready = True
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def load_momentum() -> Optional[list[dict]]:
    """Return the stored entries, or None if the DB is off/unreachable
    (caller then falls back to the JSON file)."""
    if not enabled():
        return None
    try:
        with _conn() as conn, conn.cursor() as cur:
            cur.execute("select signature, buckets from momentum_entries order by id")
            return [{"signature": sig, "buckets": buckets} for sig, buckets in cur.fetchall()]
    except Exception as exc:  # noqa: BLE001
        log.warning("Supabase load failed (%s); falling back to JSON file.", exc)
        return None


def save_momentum(entries: list[dict]) -> bool:
    """Replace the stored entries. Returns False if the DB is off/failed."""
    if not enabled():
        return False
    try:
        with _conn() as conn, conn.cursor() as cur:
            cur.execute("delete from momentum_entries")
            cur.executemany(
                "insert into momentum_entries (signature, buckets) values (%s::jsonb, %s::jsonb)",
                [(json.dumps(e["signature"]), json.dumps(e["buckets"])) for e in entries],
            )
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("Supabase save failed (%s); falling back to JSON file.", exc)
        return False


def save_snapshot(articles: list[dict]) -> None:
    """Append this cycle's articles and prune old snapshots. Best-effort."""
    if not enabled() or not articles:
        return
    try:
        with _conn() as conn, conn.cursor() as cur:
            cur.executemany(
                "insert into article_snapshots "
                "(feed, title, source, link, published_utc, feed_position) "
                "values (%s, %s, %s, %s, %s, %s)",
                [
                    (a.get("feed"), a["title"], a.get("source"), a.get("link"),
                     a.get("published_utc"), i)
                    for i, a in enumerate(articles)
                ],
            )
            cur.execute(
                "delete from article_snapshots where collected_at < now() - make_interval(days => %s)",
                (SNAPSHOT_RETENTION_DAYS,),
            )
    except Exception as exc:  # noqa: BLE001
        log.warning("Supabase snapshot failed (%s); continuing.", exc)


def load_latest_snapshot(max_age_hours: float = 6.0) -> Optional[list[dict]]:
    """Articles from the most recent snapshot no older than `max_age_hours`.

    Used as a fallback when Google News is unreachable, so a post cycle can
    still rank (ages come from each article's own publish time, so freshness
    rules stay honest). Returns None if the DB is off, empty or stale.
    """
    if not enabled():
        return None
    try:
        with _conn() as conn, conn.cursor() as cur:
            cur.execute(
                "select feed, title, source, link, published_utc from article_snapshots "
                "where collected_at = (select max(collected_at) from article_snapshots) "
                "and collected_at > now() - make_interval(secs => %s) "
                "order by feed_position",
                (max_age_hours * 3600,),
            )
            rows = cur.fetchall()
        return [
            {"feed": f, "title": t, "source": s, "link": l, "published_utc": p}
            for f, t, s, l, p in rows
        ] or None
    except Exception as exc:  # noqa: BLE001
        log.warning("Supabase snapshot load failed (%s).", exc)
        return None
