"""수집 기사 목록과 본문 요약을 보관하는 SQLite 저장소."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, time, timedelta
from pathlib import Path
import sqlite3

from newslive.collect.sitemap import KST
from newslive.collect.types import Article, ArticleRef

MAX_ATTEMPTS = 3

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS article_refs (
    url TEXT PRIMARY KEY,
    outlet TEXT NOT NULL,
    title TEXT NOT NULL,
    published_at TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    fetch_status TEXT NOT NULL DEFAULT 'PENDING',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    last_attempt_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_article_refs_pub
    ON article_refs (published_at);

CREATE INDEX IF NOT EXISTS idx_article_refs_outlet_pub
    ON article_refs (outlet, published_at);

CREATE TABLE IF NOT EXISTS article_bodies (
    url TEXT PRIMARY KEY REFERENCES article_refs(url) ON DELETE CASCADE,
    body_200 TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outlet_status (
    day TEXT NOT NULL,
    outlet TEXT NOT NULL,
    blocked INTEGER NOT NULL DEFAULT 0,
    block_reason TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (day, outlet)
);
"""


def _to_kst_iso(dt: datetime) -> str:
    """시간대가 붙은 시각만 받아 KST ISO-8601 문자열로 통일한다."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"시간대 없는 시각은 저장할 수 없음: {dt!r}")
    return dt.astimezone(KST).isoformat()


def _from_iso(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(KST)


def _day_bounds_iso(day: date) -> tuple[str, str]:
    day_start = datetime.combine(day, time(0, 0, 0), tzinfo=KST)
    next_day_start = day_start + timedelta(days=1)
    return day_start.isoformat(), next_day_start.isoformat()


class ArticleStore:
    """기사 목록(refs), 본문(bodies), 매체 상태를 SQLite에 멱등하게 저장한다."""

    def __init__(self, path: str | Path) -> None:
        self._path = str(path)
        if self._path != ":memory:":
            Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if self._path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(_SCHEMA_SQL)
        self._conn.commit()

    def __enter__(self) -> ArticleStore:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def close(self) -> None:
        """데이터베이스 연결을 닫는다."""
        self._conn.close()

    def upsert_refs(self, refs: Iterable[ArticleRef], seen_at: datetime) -> int:
        """목록에서 본 기사를 등록하고 새로 추가된 건수를 돌려준다.

        이미 있는 URL은 `first_seen_at`과 수집 상태를 덮어쓰지 않는다.
        """
        seen_iso = _to_kst_iso(seen_at)
        inserted = 0
        with self._conn:
            cur = self._conn.cursor()
            for ref in refs:
                pub_iso = _to_kst_iso(ref.published_at)
                cur.execute(
                    """
                    INSERT INTO article_refs (
                        url, outlet, title, published_at, first_seen_at, fetch_status, attempts
                    )
                    VALUES (?, ?, ?, ?, ?, 'PENDING', 0)
                    ON CONFLICT(url) DO NOTHING
                    """,
                    (ref.url, ref.outlet, ref.title, pub_iso, seen_iso),
                )
                inserted += cur.rowcount
        return inserted

    def pending(
        self,
        day: date,
        start: time,
        end: time,
        limit: int | None = None,
        *,
        outlet: str | None = None,
    ) -> list[ArticleRef]:
        """지정한 날의 [start, end] KST 구간 중 본문 미수집·시도 횟수 미만 기사를 돌려준다."""
        day_lo, day_hi = _day_bounds_iso(day)
        win_start = datetime.combine(day, start, tzinfo=KST)
        win_end = datetime.combine(day, end, tzinfo=KST)

        params: list[object] = [day_lo, day_hi, MAX_ATTEMPTS]
        outlet_clause = ""
        if outlet is not None:
            outlet_clause = "AND r.outlet = ?"
            params.append(outlet)

        rows = self._conn.execute(
            f"""
            SELECT r.outlet, r.url, r.title, r.published_at
            FROM article_refs r
            LEFT JOIN article_bodies b ON b.url = r.url
            WHERE r.published_at >= ?
              AND r.published_at < ?
              AND b.url IS NULL
              AND r.fetch_status NOT IN ('FETCHED', 'SKIPPED')
              AND r.attempts < ?
              {outlet_clause}
            ORDER BY r.published_at ASC, r.url ASC
            """,
            params,
        ).fetchall()

        result: list[ArticleRef] = []
        for row in rows:
            pub_dt = _from_iso(row["published_at"])
            if win_start <= pub_dt <= win_end:
                result.append(
                    ArticleRef(
                        outlet=row["outlet"],
                        url=row["url"],
                        title=row["title"],
                        published_at=pub_dt,
                    )
                )
                if limit is not None and len(result) >= limit:
                    break
        return result

    def save_article(self, article: Article) -> None:
        """수집 완료된 본문 요약을 저장한다. 같은 기사로 다시 불러도 상태가 바뀌지 않는다."""
        pub_iso = _to_kst_iso(article.published_at)
        seen_iso = _to_kst_iso(article.first_seen_at)
        fetched_iso = _to_kst_iso(article.fetched_at)
        with self._conn:
            # 목록 등록 없이 바로 저장하는 경우에도 외래키가 깨지지 않게 refs를 먼저 보장한다
            self._conn.execute(
                """
                INSERT INTO article_refs (
                    url, outlet, title, published_at, first_seen_at, fetch_status, attempts, last_error
                )
                VALUES (?, ?, ?, ?, ?, 'FETCHED', 1, NULL)
                ON CONFLICT(url) DO UPDATE SET
                    attempts = CASE
                        WHEN article_refs.fetch_status = 'FETCHED' THEN article_refs.attempts
                        ELSE article_refs.attempts + 1
                    END,
                    fetch_status = 'FETCHED',
                    last_error = NULL
                """,
                (article.url, article.outlet, article.title, pub_iso, seen_iso),
            )
            self._conn.execute(
                """
                INSERT INTO article_bodies (url, body_200, content_sha256, fetched_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(url) DO UPDATE SET
                    body_200 = excluded.body_200,
                    content_sha256 = excluded.content_sha256,
                    fetched_at = excluded.fetched_at
                WHERE article_bodies.body_200 != excluded.body_200
                   OR article_bodies.content_sha256 != excluded.content_sha256
                   OR article_bodies.fetched_at != excluded.fetched_at
                """,
                (article.url, article.body_200, article.content_sha256, fetched_iso),
            )

    def mark_failed(self, url: str, error: str, at: datetime) -> None:
        """본문 수집 실패와 시도 횟수를 기록한다."""
        at_iso = _to_kst_iso(at)
        with self._conn:
            self._conn.execute(
                """
                UPDATE article_refs
                SET attempts = attempts + 1,
                    fetch_status = 'FAILED',
                    last_error = ?,
                    last_attempt_at = ?
                WHERE url = ?
                  AND fetch_status != 'FETCHED'
                """,
                (error, at_iso, url),
            )

    def mark_skipped(self, url: str, reason: str, at: datetime) -> None:
        """수집 대상이 아닌 기사로 표시한다. 다시 시도하지 않고, 실패로도 세지 않는다."""
        with self._conn:
            self._conn.execute(
                """
                UPDATE article_refs
                SET fetch_status = 'SKIPPED',
                    last_error = ?,
                    last_attempt_at = ?
                WHERE url = ?
                  AND fetch_status != 'FETCHED'
                """,
                (reason, _to_kst_iso(at), url),
            )

    def articles(
        self,
        day: date,
        start: time,
        end: time,
        *,
        outlet: str | None = None,
    ) -> list[Article]:
        """지정한 날의 [start, end] KST 구간에 수집 완료된 기사를 시간순으로 돌려준다."""
        day_lo, day_hi = _day_bounds_iso(day)
        win_start = datetime.combine(day, start, tzinfo=KST)
        win_end = datetime.combine(day, end, tzinfo=KST)

        params: list[object] = [day_lo, day_hi]
        outlet_clause = ""
        if outlet is not None:
            outlet_clause = "AND r.outlet = ?"
            params.append(outlet)

        rows = self._conn.execute(
            f"""
            SELECT
                r.outlet, r.url, r.title, r.published_at, r.first_seen_at,
                b.body_200, b.content_sha256, b.fetched_at
            FROM article_refs r
            JOIN article_bodies b ON b.url = r.url
            WHERE r.published_at >= ?
              AND r.published_at < ?
              {outlet_clause}
            ORDER BY r.published_at ASC, r.url ASC
            """,
            params,
        ).fetchall()

        result: list[Article] = []
        for row in rows:
            pub_dt = _from_iso(row["published_at"])
            if win_start <= pub_dt <= win_end:
                result.append(
                    Article(
                        outlet=row["outlet"],
                        url=row["url"],
                        title=row["title"],
                        published_at=pub_dt,
                        first_seen_at=_from_iso(row["first_seen_at"]),
                        body_200=row["body_200"],
                        content_sha256=row["content_sha256"],
                        fetched_at=_from_iso(row["fetched_at"]),
                    )
                )
        return result

    def daily_counts(self, outlet: str, before_day: date, n_days: int) -> list[int]:
        """`before_day` 이전으로 수집 기록이 있는 최근 `n_days`일의 일별 본문 수집 건수를 돌려준다."""
        if n_days <= 0:
            return []
        rows = self._conn.execute(
            """
            SELECT substr(r.published_at, 1, 10) AS pub_day, COUNT(*) AS cnt
            FROM article_refs r
            JOIN article_bodies b ON b.url = r.url
            WHERE r.outlet = ?
              AND r.fetch_status = 'FETCHED'
              AND substr(r.published_at, 1, 10) < ?
            GROUP BY pub_day
            ORDER BY pub_day DESC
            LIMIT ?
            """,
            (outlet, before_day.isoformat(), n_days),
        ).fetchall()
        # 오래된 날부터 최신 날 순서로 반환한다
        return [int(row["cnt"]) for row in reversed(rows)]

    def fetch_stats(self, day: date, start: time, end: time) -> dict[str, dict[str, int]]:
        """지정 구간에서 언론사별 목록(refs)·본문 완료(fetched)·실패(failed) 건수를 집계한다."""
        day_lo, day_hi = _day_bounds_iso(day)
        win_start = datetime.combine(day, start, tzinfo=KST)
        win_end = datetime.combine(day, end, tzinfo=KST)

        rows = self._conn.execute(
            """
            SELECT r.outlet, r.published_at, r.fetch_status, b.url AS body_url
            FROM article_refs r
            LEFT JOIN article_bodies b ON b.url = r.url
            WHERE r.published_at >= ?
              AND r.published_at < ?
            """,
            (day_lo, day_hi),
        ).fetchall()

        stats: dict[str, dict[str, int]] = {}
        for row in rows:
            pub_dt = _from_iso(row["published_at"])
            if not (win_start <= pub_dt <= win_end) or row["fetch_status"] == "SKIPPED":
                continue
            bucket = stats.setdefault(row["outlet"], {"refs": 0, "fetched": 0, "failed": 0})
            bucket["refs"] += 1
            if row["fetch_status"] == "FETCHED" and row["body_url"] is not None:
                bucket["fetched"] += 1
            elif row["fetch_status"] == "FAILED":
                bucket["failed"] += 1
        return stats

    def known_urls(self, urls: Iterable[str]) -> set[str]:
        """주어진 URL 중 이미 저장소에 등록된 것들을 돌려준다."""
        url_list = list(dict.fromkeys(urls))
        if not url_list:
            return set()
        found: set[str] = set()
        # SQLite 변수 한도(기본 999)를 넘지 않게 나눠 조회한다
        chunk_size = 500
        for i in range(0, len(url_list), chunk_size):
            chunk = url_list[i : i + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"SELECT url FROM article_refs WHERE url IN ({placeholders})",
                chunk,
            ).fetchall()
            found.update(row["url"] for row in rows)
        return found

    def first_seen_at(self, url: str) -> datetime | None:
        """이미 등록된 URL의 `first_seen_at`을 돌려준다."""
        row = self._conn.execute(
            "SELECT first_seen_at FROM article_refs WHERE url = ?",
            (url,),
        ).fetchone()
        if row is None:
            return None
        return _from_iso(row["first_seen_at"])

    def record_outlet_status(
        self,
        day: date,
        outlet: str,
        *,
        blocked: bool,
        reason: str | None = None,
        at: datetime,
    ) -> None:
        """당일 매체 차단 여부를 기록한다. 값이 같으면 행을 건드리지 않는다."""
        day_str = day.isoformat()
        blocked_int = 1 if blocked else 0
        at_iso = _to_kst_iso(at)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO outlet_status (day, outlet, blocked, block_reason, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(day, outlet) DO UPDATE SET
                    blocked = excluded.blocked,
                    block_reason = excluded.block_reason,
                    updated_at = excluded.updated_at
                WHERE outlet_status.blocked != excluded.blocked
                   OR COALESCE(outlet_status.block_reason, '') != COALESCE(excluded.block_reason, '')
                """,
                (day_str, outlet, blocked_int, reason, at_iso),
            )

    def is_outlet_blocked(self, day: date, outlet: str) -> tuple[bool, str | None]:
        """지정한 날에 해당 매체가 차단 상태였는지와 사유를 돌려준다."""
        row = self._conn.execute(
            "SELECT blocked, block_reason FROM outlet_status WHERE day = ? AND outlet = ?",
            (day.isoformat(), outlet),
        ).fetchone()
        if row is None:
            return False, None
        return bool(row["blocked"]), row["block_reason"]
