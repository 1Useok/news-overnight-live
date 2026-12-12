"""SQLite 기사 저장소 시험."""
from __future__ import annotations

from datetime import date, datetime, time, timezone
from pathlib import Path

from newslive.collect.sitemap import KST
from newslive.collect.store import ArticleStore
from newslive.collect.types import Article, ArticleRef


def _dt(y: int, m: int, d: int, hh: int, mm: int = 0, ss: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, ss, tzinfo=KST)


def test_upsert_refs_preserves_first_seen_at_and_counts_new_only(tmp_path: Path) -> None:
    db_path = tmp_path / "news.sqlite"
    with ArticleStore(db_path) as store:
        ref1 = ArticleRef("매일경제", "https://www.mk.co.kr/news/stock/1", "기사 1", _dt(2026, 12, 11, 9, 30))
        ref2 = ArticleRef("매일경제", "https://www.mk.co.kr/news/stock/2", "기사 2", _dt(2026, 12, 11, 10, 0))

        seen_first = _dt(2026, 12, 11, 9, 31)
        assert store.upsert_refs([ref1, ref1], seen_first) == 1
        assert store.first_seen_at(ref1.url) == seen_first

        seen_later = _dt(2026, 12, 11, 10, 5)
        assert store.upsert_refs([ref1, ref2], seen_later) == 1
        # 기존 기사의 first_seen_at은 덮어쓰지 않아야 한다
        assert store.first_seen_at(ref1.url) == seen_first
        assert store.first_seen_at(ref2.url) == seen_later


def test_window_boundaries_inclusive_and_utc_conversion() -> None:
    with ArticleStore(":memory:") as store:
        day = date(2026, 12, 11)
        refs = [
            ArticleRef("매일경제", "https://www.mk.co.kr/news/stock/before", "이전", _dt(2026, 12, 11, 8, 59, 59)),
            ArticleRef("매일경제", "https://www.mk.co.kr/news/stock/start", "시작 경계", _dt(2026, 12, 11, 9, 0, 0)),
            # UTC 00:00:00 == KST 09:00:00
            ArticleRef(
                "헤럴드경제",
                "https://biz.heraldcorp.com/article/utc_start",
                "UTC 시작",
                datetime(2026, 12, 11, 0, 0, 0, tzinfo=timezone.utc),
            ),
            ArticleRef("매일경제", "https://www.mk.co.kr/news/stock/end", "종료 경계", _dt(2026, 12, 11, 15, 0, 0)),
            ArticleRef("매일경제", "https://www.mk.co.kr/news/stock/after", "이후", _dt(2026, 12, 11, 15, 0, 1)),
        ]
        store.upsert_refs(refs, _dt(2026, 12, 11, 15, 1))

        pending = store.pending(day, time(9, 0), time(15, 0))
        urls = [r.url for r in pending]
        assert urls == [
            "https://biz.heraldcorp.com/article/utc_start",
            "https://www.mk.co.kr/news/stock/start",
            "https://www.mk.co.kr/news/stock/end",
        ]
        assert len(store.pending(day, time(9, 0), time(15, 0), limit=2)) == 2


def test_retry_attempt_limit_and_fetch_stats() -> None:
    with ArticleStore(":memory:") as store:
        day = date(2026, 12, 11)
        ref_ok = ArticleRef("매일경제", "https://www.mk.co.kr/news/stock/ok", "성공", _dt(2026, 12, 11, 10, 0))
        ref_fail = ArticleRef("매일경제", "https://www.mk.co.kr/news/stock/fail", "실패", _dt(2026, 12, 11, 10, 1))
        store.upsert_refs([ref_ok, ref_fail], _dt(2026, 12, 11, 10, 2))

        # 2번 실패할 때까지는 pending에 남아 재시도 대상이 된다
        store.mark_failed(ref_fail.url, "timeout 1", _dt(2026, 12, 11, 10, 3))
        store.mark_failed(ref_fail.url, "timeout 2", _dt(2026, 12, 11, 10, 4))
        assert [r.url for r in store.pending(day, time(9, 0), time(15, 0))] == [ref_ok.url, ref_fail.url]

        # 3번째 실패 이후에는 attempts == 3이므로 pending에서 빠진다
        store.mark_failed(ref_fail.url, "timeout 3", _dt(2026, 12, 11, 10, 5))
        assert [r.url for r in store.pending(day, time(9, 0), time(15, 0))] == [ref_ok.url]

        art = Article(
            outlet="매일경제",
            url=ref_ok.url,
            title=ref_ok.title,
            published_at=ref_ok.published_at,
            first_seen_at=_dt(2026, 12, 11, 10, 2),
            body_200="가상 본문 요약",
            content_sha256="a" * 64,
            fetched_at=_dt(2026, 12, 11, 10, 6),
        )
        store.save_article(art)
        # 같은 기사를 두 번 저장해도 멱등해야 한다
        store.save_article(art)

        saved = store.articles(day, time(9, 0), time(15, 0))
        assert saved == [art]
        assert store.pending(day, time(9, 0), time(15, 0)) == []

        stats = store.fetch_stats(day, time(9, 0), time(15, 0))
        assert stats == {"매일경제": {"refs": 2, "fetched": 1, "failed": 1}}


def test_daily_counts_skips_empty_days_and_respects_before_day() -> None:
    with ArticleStore(":memory:") as store:
        # 12/04(1건), 12/07(2건), 12/08(3건), 12/10(4건), 12/11(당일 5건)
        plan = [
            (date(2026, 12, 4), 1),
            (date(2026, 12, 7), 2),
            (date(2026, 12, 8), 3),
            (date(2026, 12, 10), 4),
            (date(2026, 12, 11), 5),
        ]
        for d, count in plan:
            for i in range(count):
                pub = datetime.combine(d, time(10, i), tzinfo=KST)
                url = f"https://www.mk.co.kr/news/stock/{d:%Y%m%d}_{i}"
                store.save_article(
                    Article(
                        outlet="매일경제",
                        url=url,
                        title=f"기사 {i}",
                        published_at=pub,
                        first_seen_at=pub,
                        body_200="본문",
                        content_sha256="b" * 64,
                        fetched_at=pub,
                    )
                )
        # 실패한 항목은 daily_counts에 포함되지 않아야 한다
        failed_ref = ArticleRef("매일경제", "https://www.mk.co.kr/news/stock/fail_1209", "실패", _dt(2026, 12, 9, 10, 0))
        store.upsert_refs([failed_ref], _dt(2026, 12, 9, 10, 1))
        store.mark_failed(failed_ref.url, "err", _dt(2026, 12, 9, 10, 2))

        assert store.daily_counts("매일경제", date(2026, 12, 11), 20) == [1, 2, 3, 4]
        assert store.daily_counts("매일경제", date(2026, 12, 11), 2) == [3, 4]
        assert store.daily_counts("헤럴드경제", date(2026, 12, 11), 20) == []
