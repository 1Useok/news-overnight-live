"""PoliteClient·수집기(sync)·건전성 점검(health) 시험."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
import hashlib
from pathlib import Path

import httpx
import pytest

from newslive.collect.collector import health, sync
from newslive.collect.extract import extract_body
from newslive.collect.fetch import USER_AGENT, FetchError, HostBlockedError, HttpStatusError, PoliteClient
from newslive.collect.sitemap import KST
from newslive.collect.store import ArticleStore
from newslive.collect.types import Article, ArticleRef

FIXTURES = Path(__file__).parent / "fixtures" / "collect"


class FakeClock:
    """실제 대기를 없애고 sleep 호출 기록만 남기는 가상 시계."""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _make_sitemap_xml(outlet_label: str, items: list[tuple[str, str, str]]) -> bytes:
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
        'xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">',
    ]
    for url, pub_iso, title in items:
        parts.append(
            f"<url><loc>{url}</loc><news:news>"
            f"<news:publication><news:name>{outlet_label}</news:name><news:language>ko</news:language></news:publication>"
            f"<news:publication_date>{pub_iso}</news:publication_date>"
            f"<news:title><![CDATA[\n{title}\n]]></news:title>"
            f"</news:news></url>"
        )
    parts.append("</urlset>")
    return "\n".join(parts).encode("utf-8")


def _mk_html(body_text: str, *, title: str = "가상 제목", pub_iso: str = "2026-12-11T09:10:00+09:00") -> str:
    return (
        f"<!DOCTYPE html><html><head>"
        f'<meta property="og:title" content="{title} - 매일경제">'
        f'<meta property="article:published_time" content="{pub_iso}">'
        f"</head><body>"
        f'<div class="news_cnt_detail_wrap" itemprop="articleBody">'
        f'<div class="mid_title">요약 부제</div>'
        f"<p>{body_text}</p>"
        f"</div></body></html>"
    )


def _herald_html(body_text: str, *, title: str = "가상 제목", pub_iso: str = "2026-12-11T10:10:00+09:00") -> str:
    return (
        f"<!DOCTYPE html><html><head>"
        f'<meta property="og:title" content="{title}">'
        f'<meta property="article:published_time" content="{pub_iso}">'
        f"</head><body>"
        f'<article class="article-view article-body" id="articleText" itemprop="articleBody">'
        f'<div class="article-subtitle type01"><p>부제</p></div>'
        f"<p>{body_text}</p>"
        f"<br>reporter@heraldcorp.com"
        f'<article class="google_news">Google News 에서 헤럴드경제 팔로우</article>'
        f"</article></body></html>"
    )


def test_polite_client_user_agent_rate_limit_and_robots_cache() -> None:
    seen_requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((str(request.url), request.headers.get("user-agent", "")))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(200, text="ok")

    clock = FakeClock()
    with httpx.Client(transport=httpx.MockTransport(handler)) as raw:
        client = PoliteClient(raw, clock=clock, sleep=clock.sleep)
        r1 = client.get("https://www.mk.co.kr/a")
        r2 = client.get("https://www.mk.co.kr/b")
        r3 = client.get("https://biz.heraldcorp.com/c")

    assert r1.status_code == 200 and r2.status_code == 200 and r3.status_code == 200
    # robots.txt는 호스트당 한 번만 요청한다
    urls = [u for u, _ in seen_requests]
    assert urls == [
        "https://www.mk.co.kr/robots.txt",
        "https://www.mk.co.kr/a",
        "https://www.mk.co.kr/b",
        "https://biz.heraldcorp.com/robots.txt",
        "https://biz.heraldcorp.com/c",
    ]
    assert all(ua == USER_AGENT for _, ua in seen_requests)
    # mk 호스트 3건(간격 2회) + herald 호스트 2건(간격 1회) = 총 3회 1초 대기
    assert clock.sleeps == [1.0, 1.0, 1.0]


def test_polite_client_robots_disallow_marks_host_blocked() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private/\n")
        return httpx.Response(200, text="should not fetch")

    clock = FakeClock()
    with httpx.Client(transport=httpx.MockTransport(handler)) as raw:
        client = PoliteClient(raw, clock=clock, sleep=clock.sleep)
        with pytest.raises(HostBlockedError):
            client.get("https://www.mk.co.kr/private/1")
        assert client.is_blocked("www.mk.co.kr")
        # 차단 이후 같은 호스트 요청은 네트워크를 타지 않고 즉시 차단 오류를 낸다
        with pytest.raises(HostBlockedError):
            client.get("https://www.mk.co.kr/news/stock/1")

    assert calls == ["https://www.mk.co.kr/robots.txt"]


def test_polite_client_403_blocks_without_retry_and_5xx_retries_twice() -> None:
    counts: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        counts[path] = counts.get(path, 0) + 1
        if path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        if path == "/forbidden":
            return httpx.Response(403)
        if path == "/flaky":
            if counts[path] <= 2:
                return httpx.Response(503)
            return httpx.Response(200, text="recovered")
        if path == "/always500":
            return httpx.Response(500)
        if path == "/timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if path == "/notfound":
            return httpx.Response(404)
        return httpx.Response(200)

    clock = FakeClock()
    with httpx.Client(transport=httpx.MockTransport(handler)) as raw:
        client = PoliteClient(raw, clock=clock, sleep=clock.sleep)

        # 503 두 번 뒤 3번째(최대 재시도 2회)에 성공
        assert client.get("https://www.mk.co.kr/flaky").text == "recovered"
        assert counts["/flaky"] == 3

        # 500은 최대 2회 재시도(총 3회 요청) 후 실패
        with pytest.raises(HttpStatusError) as exc_info:
            client.get("https://www.mk.co.kr/always500")
        assert exc_info.value.status_code == 500
        assert counts["/always500"] == 3

        # 타임아웃도 최대 2회 재시도(총 3회 요청) 후 실패
        with pytest.raises(FetchError):
            client.get("https://www.mk.co.kr/timeout")
        assert counts["/timeout"] == 3

        # 404는 재시도하지 않는다
        with pytest.raises(HttpStatusError) as exc_404:
            client.get("https://www.mk.co.kr/notfound")
        assert exc_404.value.status_code == 404
        assert counts["/notfound"] == 1

        # 403은 재시도 없이 즉시 호스트 차단
        with pytest.raises(HostBlockedError):
            client.get("https://www.mk.co.kr/forbidden")
        assert counts["/forbidden"] == 1
        assert client.is_blocked("www.mk.co.kr")
        with pytest.raises(HostBlockedError):
            client.get("https://www.mk.co.kr/after-block")
        assert "/after-block" not in counts


def test_sync_end_to_end_and_idempotent_rerun() -> None:
    day = date(2026, 12, 11)
    now1 = datetime(2026, 12, 11, 15, 0, 5, tzinfo=KST)
    now2 = datetime(2026, 12, 11, 15, 1, 0, tzinfo=KST)

    mk_body_raw = "가상전자 반도체 공장 증설 소식이 전해지며 협력사 주문 기대감이 커지고 있다. " * 6
    hr_body_raw = "[헤럴드경제=홍길동 기자] 한빛바이오가 글로벌 임상 중간 분석에서 유의미한 결과를 발표했다. " * 5

    mk_sm = _make_sitemap_xml(
        "매일경제",
        [
            ("https://www.mk.co.kr/news/stock/1", "2026-12-11T08:30:00+09:00", "장전 기사"),
            ("https://www.mk.co.kr/news/stock/2", "2026-12-11T09:00:00+09:00", "장중 시작 기사"),
            ("https://www.mk.co.kr/news/stock/3", "2026-12-11T15:00:00+09:00", "장중 마감 기사"),
        ],
    )
    hr_sm = _make_sitemap_xml(
        "헤럴드경제",
        [
            ("https://biz.heraldcorp.com/article/10", "2026-12-11T08:00:00+09:00", "장전 헤럴드"),
            ("https://biz.heraldcorp.com/article/11", "2026-12-11T11:20:00+09:00", "장중 헤럴드"),
        ],
    )

    routes: dict[str, tuple[int, bytes]] = {
        "https://www.mk.co.kr/robots.txt": (200, b"User-agent: *\nAllow: /\n"),
        "https://biz.heraldcorp.com/robots.txt": (200, b"User-agent: *\nAllow: /\n"),
        "https://www.mk.co.kr/sitemap/latest-articles/": (200, mk_sm),
        "https://biz.heraldcorp.com/sitemap/latest-articles": (200, hr_sm),
        "https://www.mk.co.kr/news/stock/2": (200, _mk_html(mk_body_raw).encode("utf-8")),
        "https://www.mk.co.kr/news/stock/3": (200, _mk_html("두 번째 장중 기사 본문입니다.").encode("utf-8")),
        "https://biz.heraldcorp.com/article/11": (200, _herald_html(hr_body_raw).encode("utf-8")),
    }
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested.append(url)
        status, content = routes.get(url, (404, b""))
        return httpx.Response(status, content=content)

    clock = FakeClock()
    with ArticleStore(":memory:") as store, httpx.Client(transport=httpx.MockTransport(handler)) as raw:
        client = PoliteClient(raw, clock=clock, sleep=clock.sleep)

        report1 = sync(store, client, now1, day=day)
        assert report1.outlets["매일경제"].refs_seen == 3
        assert report1.outlets["매일경제"].new_refs == 3
        assert report1.outlets["매일경제"].fetched == 2
        assert report1.outlets["매일경제"].failed == 0
        assert report1.outlets["매일경제"].blocked is False
        assert report1.outlets["매일경제"].latest_published_at == datetime(2026, 12, 11, 15, 0, 0, tzinfo=KST)

        assert report1.outlets["헤럴드경제"].refs_seen == 2
        assert report1.outlets["헤럴드경제"].fetched == 1
        assert report1.outlets["헤럴드경제"].blocked is False

        # 장전 기사(08:30, 08:00)는 본문을 요청하지 않아야 한다
        assert "https://www.mk.co.kr/news/stock/1" not in requested
        assert "https://biz.heraldcorp.com/article/10" not in requested

        # 본문 200자 및 전체 본문 SHA-256 검증
        saved = store.articles(day, time(9, 0), time(15, 0))
        assert len(saved) == 3
        mk_art = next(a for a in saved if a.url == "https://www.mk.co.kr/news/stock/2")
        expected_clean = extract_body(_mk_html(mk_body_raw), "매일경제")
        assert mk_art.body_200 == expected_clean[:200]
        assert mk_art.content_sha256 == hashlib.sha256(expected_clean.encode("utf-8")).hexdigest()
        assert mk_art.first_seen_at == now1

        # 두 번째 실행은 멱등해야 하며 본문을 다시 요청하지 않는다
        requested.clear()
        report2 = sync(store, client, now2, day=day)
        assert report2.outlets["매일경제"].new_refs == 0
        assert report2.outlets["매일경제"].fetched == 0
        assert report2.outlets["헤럴드경제"].new_refs == 0
        assert report2.outlets["헤럴드경제"].fetched == 0
        assert store.articles(day, time(9, 0), time(15, 0)) == saved
        # 사이트맵 2건만 다시 확인하고 기사 페이지는 요청하지 않았다
        assert requested == [
            "https://www.mk.co.kr/sitemap/latest-articles/",
            "https://biz.heraldcorp.com/sitemap/latest-articles",
        ]


def test_sync_uses_daily_sitemap_fallback_when_latest_too_short() -> None:
    day = date(2026, 12, 11)
    now = datetime(2026, 12, 11, 15, 0, 0, tzinfo=KST)

    # 매일경제 latest는 11:00까지만 커버 → 일별 plain <loc> 사이트맵으로 보완
    mk_latest = _make_sitemap_xml(
        "매일경제",
        [("https://www.mk.co.kr/news/stock/200", "2026-12-11T11:00:00+09:00", "오전 후반 기사")],
    )
    mk_daily_plain = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        b"<url><loc>https://www.mk.co.kr/news/stock/200</loc></url>"
        b"<url><loc>https://www.mk.co.kr/news/stock/199</loc></url>"
        b"</urlset>"
    )

    # 헤럴드경제 latest도 12:00까지만 커버 → 일별 news 사이트맵으로 보완
    hr_latest = _make_sitemap_xml(
        "헤럴드경제",
        [("https://biz.heraldcorp.com/article/200", "2026-12-11T12:00:00+09:00", "정오 기사")],
    )
    hr_daily_news = _make_sitemap_xml(
        "헤럴드경제",
        [("https://biz.heraldcorp.com/article/199", "2026-12-11T09:15:00+09:00", "장초반 기사")],
    )

    routes: dict[str, tuple[int, bytes]] = {
        "https://www.mk.co.kr/robots.txt": (200, b"User-agent: *\nAllow: /\n"),
        "https://biz.heraldcorp.com/robots.txt": (200, b"User-agent: *\nAllow: /\n"),
        "https://www.mk.co.kr/sitemap/latest-articles/": (200, mk_latest),
        "https://www.mk.co.kr/sitemap/daily-articles/20261211": (200, mk_daily_plain),
        "https://www.mk.co.kr/news/stock/199": (
            200,
            _mk_html("일별 보완 기사 본문", title="일별 보완 기사", pub_iso="2026-12-11T09:05:00+09:00").encode("utf-8"),
        ),
        "https://www.mk.co.kr/news/stock/200": (200, _mk_html("오전 후반 기사 본문").encode("utf-8")),
        "https://biz.heraldcorp.com/sitemap/latest-articles": (200, hr_latest),
        "https://biz.heraldcorp.com/sitemap/articles/2026/20261211": (200, hr_daily_news),
        "https://biz.heraldcorp.com/article/199": (200, _herald_html("[헤럴드경제=김기자] 장초반 본문").encode("utf-8")),
        "https://biz.heraldcorp.com/article/200": (200, _herald_html("[헤럴드경제=김기자] 정오 본문").encode("utf-8")),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        status, content = routes.get(str(request.url), (404, b""))
        return httpx.Response(status, content=content)

    clock = FakeClock()
    with ArticleStore(":memory:") as store, httpx.Client(transport=httpx.MockTransport(handler)) as raw:
        client = PoliteClient(raw, clock=clock, sleep=clock.sleep)
        report = sync(store, client, now, day=day)

        assert report.outlets["매일경제"].fetched == 2
        assert report.outlets["헤럴드경제"].fetched == 2
        urls = {a.url for a in store.articles(day, time(9, 0), time(15, 0))}
        assert urls == {
            "https://www.mk.co.kr/news/stock/199",
            "https://www.mk.co.kr/news/stock/200",
            "https://biz.heraldcorp.com/article/199",
            "https://biz.heraldcorp.com/article/200",
        }


def test_sync_one_outlet_blocked_does_not_stop_other() -> None:
    day = date(2026, 12, 11)
    now = datetime(2026, 12, 11, 15, 0, 0, tzinfo=KST)
    hr_sm = _make_sitemap_xml(
        "헤럴드경제",
        [
            ("https://biz.heraldcorp.com/article/1", "2026-12-11T08:00:00+09:00", "장전"),
            ("https://biz.heraldcorp.com/article/2", "2026-12-11T10:00:00+09:00", "장중 정상"),
        ],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.host == "www.mk.co.kr":
            if request.url.path == "/robots.txt":
                return httpx.Response(200, text="User-agent: *\nAllow: /\n")
            return httpx.Response(403)
        if url == "https://biz.heraldcorp.com/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        if url == "https://biz.heraldcorp.com/sitemap/latest-articles":
            return httpx.Response(200, content=hr_sm)
        if url == "https://biz.heraldcorp.com/article/2":
            return httpx.Response(200, text=_herald_html("[헤럴드경제=박기자] 정상 본문"))
        return httpx.Response(404)

    clock = FakeClock()
    with ArticleStore(":memory:") as store, httpx.Client(transport=httpx.MockTransport(handler)) as raw:
        client = PoliteClient(raw, clock=clock, sleep=clock.sleep)
        report = sync(store, client, now, day=day)

        assert report.outlets["매일경제"].blocked is True
        assert report.outlets["매일경제"].fetched == 0
        assert report.outlets["헤럴드경제"].blocked is False
        assert report.outlets["헤럴드경제"].fetched == 1

        h = health(store, day, start=time(9, 0), end=time(15, 0))
        assert h.outlets["매일경제"].ok is False
        assert "차단" in h.outlets["매일경제"].reason
        assert h.outlets["헤럴드경제"].ok is True
        assert h.ok is False


def test_sync_retry_preserves_first_seen_at() -> None:
    day = date(2026, 12, 11)
    now1 = datetime(2026, 12, 11, 10, 0, 0, tzinfo=KST)
    now2 = datetime(2026, 12, 11, 10, 30, 0, tzinfo=KST)
    mk_sm = _make_sitemap_xml(
        "매일경제",
        [
            ("https://www.mk.co.kr/news/stock/0", "2026-12-11T08:00:00+09:00", "장전"),
            ("https://www.mk.co.kr/news/stock/10", "2026-12-11T09:30:00+09:00", "재시도 대상"),
        ],
    )
    fail_phase = {"fail": True}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/robots.txt"):
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        if url == "https://www.mk.co.kr/sitemap/latest-articles/":
            return httpx.Response(200, content=mk_sm)
        if url == "https://www.mk.co.kr/news/stock/10":
            if fail_phase["fail"]:
                return httpx.Response(500)
            return httpx.Response(200, text=_mk_html("재시도 끝에 수집된 본문입니다."))
        return httpx.Response(404)

    clock = FakeClock()
    with ArticleStore(":memory:") as store, httpx.Client(transport=httpx.MockTransport(handler)) as raw:
        client = PoliteClient(raw, clock=clock, sleep=clock.sleep)

        r1 = sync(store, client, now1, day=day, outlets=["매일경제"])
        assert r1.outlets["매일경제"].failed == 1
        assert r1.outlets["매일경제"].fetched == 0

        fail_phase["fail"] = False
        r2 = sync(store, client, now2, day=day, outlets=["매일경제"])
        assert r2.outlets["매일경제"].fetched == 1
        assert r2.outlets["매일경제"].failed == 0

        arts = store.articles(day, time(9, 0), time(15, 0))
        assert len(arts) == 1
        assert arts[0].first_seen_at == now1
        assert arts[0].fetched_at == now2


def test_sync_mid_fetch_429_stops_host_immediately_and_other_outlet_continues() -> None:
    day = date(2026, 12, 11)
    now = datetime(2026, 12, 11, 15, 0, 0, tzinfo=KST)
    mk_sm = _make_sitemap_xml(
        "매일경제",
        [
            ("https://www.mk.co.kr/news/stock/0", "2026-12-11T08:00:00+09:00", "장전"),
            ("https://www.mk.co.kr/news/stock/1", "2026-12-11T09:10:00+09:00", "첫째"),
            ("https://www.mk.co.kr/news/stock/2", "2026-12-11T09:20:00+09:00", "둘째"),
            ("https://www.mk.co.kr/news/stock/3", "2026-12-11T09:30:00+09:00", "셋째"),
        ],
    )
    hr_sm = _make_sitemap_xml(
        "헤럴드경제",
        [
            ("https://biz.heraldcorp.com/article/0", "2026-12-11T08:00:00+09:00", "장전"),
            ("https://biz.heraldcorp.com/article/1", "2026-12-11T10:00:00+09:00", "정상"),
        ],
    )
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested.append(url)
        if url.endswith("/robots.txt"):
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        if url == "https://www.mk.co.kr/sitemap/latest-articles/":
            return httpx.Response(200, content=mk_sm)
        if url == "https://www.mk.co.kr/news/stock/1":
            return httpx.Response(200, text=_mk_html("첫째 본문"))
        if url == "https://www.mk.co.kr/news/stock/2":
            return httpx.Response(429)
        if url == "https://biz.heraldcorp.com/sitemap/latest-articles":
            return httpx.Response(200, content=hr_sm)
        if url == "https://biz.heraldcorp.com/article/1":
            return httpx.Response(200, text=_herald_html("[헤럴드경제=이기자] 정상 본문"))
        return httpx.Response(404)

    clock = FakeClock()
    with ArticleStore(":memory:") as store, httpx.Client(transport=httpx.MockTransport(handler)) as raw:
        client = PoliteClient(raw, clock=clock, sleep=clock.sleep)
        report = sync(store, client, now, day=day)

        assert report.outlets["매일경제"].blocked is True
        assert report.outlets["매일경제"].fetched == 1
        assert "https://www.mk.co.kr/news/stock/3" not in requested
        assert report.outlets["헤럴드경제"].blocked is False
        assert report.outlets["헤럴드경제"].fetched == 1


def test_sync_sitemap_500_one_outlet_does_not_stop_other() -> None:
    day = date(2026, 12, 11)
    now = datetime(2026, 12, 11, 15, 0, 0, tzinfo=KST)
    hr_sm = _make_sitemap_xml(
        "헤럴드경제",
        [
            ("https://biz.heraldcorp.com/article/0", "2026-12-11T08:00:00+09:00", "장전"),
            ("https://biz.heraldcorp.com/article/1", "2026-12-11T10:00:00+09:00", "정상"),
        ],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/robots.txt"):
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        if request.url.host == "www.mk.co.kr":
            return httpx.Response(500)
        if url == "https://biz.heraldcorp.com/sitemap/latest-articles":
            return httpx.Response(200, content=hr_sm)
        if url == "https://biz.heraldcorp.com/article/1":
            return httpx.Response(200, text=_herald_html("[헤럴드경제=최기자] 정상 본문"))
        return httpx.Response(404)

    clock = FakeClock()
    with ArticleStore(":memory:") as store, httpx.Client(transport=httpx.MockTransport(handler)) as raw:
        client = PoliteClient(raw, clock=clock, sleep=clock.sleep)
        report = sync(store, client, now, day=day)

        assert report.outlets["매일경제"].blocked is False
        assert report.outlets["매일경제"].error is not None
        assert report.outlets["매일경제"].fetched == 0
        assert report.outlets["헤럴드경제"].fetched == 1


def _seed_day(store: ArticleStore, outlet: str, day: date, fetched_n: int, failed_n: int = 0) -> None:
    for i in range(fetched_n):
        pub = datetime.combine(day, time(9, 0), tzinfo=KST) + timedelta(minutes=i)
        url = f"https://example.invalid/{outlet}/{day:%Y%m%d}/ok/{i}"
        store.save_article(
            Article(
                outlet=outlet,
                url=url,
                title=f"ok {i}",
                published_at=pub,
                first_seen_at=pub,
                body_200="본문",
                content_sha256="c" * 64,
                fetched_at=pub,
            )
        )
    for i in range(failed_n):
        pub = datetime.combine(day, time(13, 0), tzinfo=KST) + timedelta(minutes=i)
        url = f"https://example.invalid/{outlet}/{day:%Y%m%d}/fail/{i}"
        store.upsert_refs([ArticleRef(outlet, url, f"fail {i}", pub)], pub)
        store.mark_failed(url, "boom", pub)


def test_health_rules_history_ratio_fail_rate_zero_refs_and_blocked() -> None:
    day = date(2026, 12, 11)

    # 1) 이력 5일 미만이면 비율 점검 생략 + 메모 기록, 나머지 정상이면 ok=True
    with ArticleStore(":memory:") as store:
        for offset in (1, 2, 3):
            _seed_day(store, "매일경제", day - timedelta(days=offset), 20)
            _seed_day(store, "헤럴드경제", day - timedelta(days=offset), 20)
        _seed_day(store, "매일경제", day, 2)
        _seed_day(store, "헤럴드경제", day, 2)

        h = health(store, day, start=time(9, 0), end=time(15, 0))
        assert h.ok is True
        assert h.outlets["매일경제"].history_median is None
        assert h.outlets["매일경제"].notes

    # 2) 이력 5일 이상 + 당일 급감(< 30% * 중앙값) -> ok=False
    with ArticleStore(":memory:") as store:
        for offset in range(1, 6):
            _seed_day(store, "매일경제", day - timedelta(days=offset), 100)
            _seed_day(store, "헤럴드경제", day - timedelta(days=offset), 100)
        _seed_day(store, "매일경제", day, 29)  # 29 < 30.0
        _seed_day(store, "헤럴드경제", day, 30)  # 30 >= 30.0

        h = health(store, day, start=time(9, 0), end=time(15, 0))
        assert h.outlets["매일경제"].ok is False
        assert "급감" in h.outlets["매일경제"].reason
        assert h.outlets["헤럴드경제"].ok is True
        assert h.ok is False

    # 3) 실패율 초과(> 5%) -> ok=False
    with ArticleStore(":memory:") as store:
        _seed_day(store, "매일경제", day, fetched_n=18, failed_n=2)  # 2/20 = 10% > 5%
        _seed_day(store, "헤럴드경제", day, fetched_n=19, failed_n=1)  # 1/20 = 5% <= 5%

        h = health(store, day, start=time(9, 0), end=time(15, 0))
        assert h.outlets["매일경제"].ok is False
        assert "실패율" in h.outlets["매일경제"].reason
        assert h.outlets["헤럴드경제"].ok is True
        assert h.ok is False

    # 4) refs == 0 -> ok=False
    with ArticleStore(":memory:") as store:
        _seed_day(store, "매일경제", day, fetched_n=5)
        h = health(store, day, start=time(9, 0), end=time(15, 0))
        assert h.outlets["매일경제"].ok is True
        assert h.outlets["헤럴드경제"].ok is False
        assert "refs=0" in h.outlets["헤럴드경제"].reason
        assert h.ok is False


def _scope_handler(pages: dict[str, httpx.Response], seen: list[str]):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append(url)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return pages.get(url, httpx.Response(404, text="not found"))

    return handler


def test_sync_skips_out_of_scope_and_off_site_articles_without_counting_them_as_failures() -> None:
    day = date(2026, 12, 11)
    now = datetime(2026, 12, 11, 15, 0, 5, tzinfo=KST)
    body = "가상전자가 신규 설비 투자를 발표했다. " * 20
    pages = {
        "https://www.mk.co.kr/sitemap/latest-articles/": httpx.Response(200, content=_make_sitemap_xml("매일경제", [
            ("https://www.mk.co.kr/news/stock/1", "2026-12-11T09:10:00+09:00", "정상 기사"),
            ("https://www.mk.co.kr/news/english/2", "2026-12-11T09:20:00+09:00", "English edition"),
            ("https://www.mk.co.kr/news/pick/3", "2026-12-11T09:30:00+09:00", "광고성 기사"),
        ])),
        "https://www.mk.co.kr/news/stock/1": httpx.Response(200, text=_mk_html(body)),
        "https://biz.heraldcorp.com/sitemap/latest-articles": httpx.Response(200, content=_make_sitemap_xml("헤럴드경제", [
            ("https://biz.heraldcorp.com/article/10", "2026-12-11T10:10:00+09:00", "정상 기사"),
            ("https://biz.heraldcorp.com/article/11", "2026-12-11T10:20:00+09:00", "자매 매체 기사"),
        ])),
        "https://biz.heraldcorp.com/article/10": httpx.Response(200, text=_herald_html(body)),
        # 자매 매체 사이트로 넘어가는 기사
        "https://biz.heraldcorp.com/article/11": httpx.Response(301, headers={"location": "https://www.sister-site.example/article/11"}),
        "https://www.sister-site.example/article/11": httpx.Response(200, text="<html><body><div id='view_content'>다른 사이트</div></body></html>"),
    }
    seen: list[str] = []
    clock = FakeClock()
    with httpx.Client(transport=httpx.MockTransport(_scope_handler(pages, seen)), follow_redirects=True) as raw, ArticleStore(":memory:") as store:
        client = PoliteClient(raw, clock=clock, sleep=clock.sleep)
        report = sync(store, client, now, day=day)
        stats = store.fetch_stats(day, time(9, 0), time(15, 0))
        check = health(store, day)
        again = sync(store, client, now, day=day)

    # 영문판과 광고성 기사는 목록에도 올리지 않고 요청하지도 않는다
    assert not any("/english/" in u or "/pick/" in u for u in seen)
    assert stats == {"매일경제": {"refs": 1, "fetched": 1, "failed": 0}, "헤럴드경제": {"refs": 1, "fetched": 1, "failed": 0}}
    assert report.outlets["헤럴드경제"].failed == 0 and check.ok
    # 대상 밖으로 표시한 기사는 다음 수집에서 다시 요청하지 않는다
    assert again.outlets["헤럴드경제"].fetched == 0 and seen.count("https://biz.heraldcorp.com/article/11") == 1


def test_sync_stops_at_time_budget_and_leaves_rest_pending() -> None:
    day = date(2026, 12, 11)
    now = datetime(2026, 12, 11, 15, 0, 5, tzinfo=KST)
    body = "가상전자가 신규 설비 투자를 발표했다. " * 20
    items = [(f"https://www.mk.co.kr/news/stock/{i}", f"2026-12-11T09:{10 + i}:00+09:00", f"기사 {i}") for i in range(5)]
    early = [("https://www.mk.co.kr/news/stock/99", "2026-12-11T08:50:00+09:00", "장전 기사")]   # 목록이 장 시작 전까지 닿아 있다
    pages = {"https://www.mk.co.kr/sitemap/latest-articles/": httpx.Response(200, content=_make_sitemap_xml("매일경제", early + items)),
             **{url: httpx.Response(200, text=_mk_html(body)) for url, _, _ in items}}
    seen: list[str] = []
    clock = FakeClock()
    with httpx.Client(transport=httpx.MockTransport(_scope_handler(pages, seen))) as raw, ArticleStore(":memory:") as store:
        client = PoliteClient(raw, clock=clock, sleep=clock.sleep)
        report = sync(store, client, now, day=day, outlets=["매일경제"], budget_s=0.0)
        stats = store.fetch_stats(day, time(9, 0), time(15, 0))

    # 시간이 없으면 본문을 받지 않고 돌아온다. 목록은 남아 있어 건전성 점검이 '미수집'으로 잡는다
    assert report.outlets["매일경제"].fetched == 0 and "시간 제한" in report.outlets["매일경제"].error
    assert stats["매일경제"] == {"refs": 5, "fetched": 0, "failed": 0}
