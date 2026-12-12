"""사이트맵 파서 시험."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from newslive.collect.sitemap import (
    KST,
    SitemapIndexEntry,
    SitemapParseError,
    parse_news_sitemap,
    parse_sitemap_index,
    parse_url_sitemap,
)

FIXTURES = Path(__file__).parent / "fixtures" / "collect"


def test_parse_mk_news_sitemap_skips_malformed_and_normalizes_tz() -> None:
    xml = (FIXTURES / "mk_latest_sitemap.xml").read_bytes()
    refs = parse_news_sitemap(xml, "매일경제")

    assert len(refs) == 2
    assert refs[0].outlet == "매일경제"
    assert refs[0].url == "https://www.mk.co.kr/news/stock/9000001"
    assert refs[0].title == "가상전자, 신규 반도체 공장 증설 발표"
    assert refs[0].published_at == datetime(2026, 12, 11, 9, 0, 0, tzinfo=KST)

    # UTC Z 표기(06:00Z)가 KST 15:00+09:00으로 변환되는지 확인한다
    assert refs[1].url == "https://www.mk.co.kr/news/business/9000002"
    assert refs[1].published_at == datetime(2026, 12, 11, 15, 0, 0, tzinfo=KST)
    assert refs[1].published_at.utcoffset() == timedelta(hours=9)


def test_parse_herald_cdata_and_whitespace() -> None:
    xml = (FIXTURES / "herald_latest_sitemap.xml").read_bytes()
    refs = parse_news_sitemap(xml, "헤럴드경제")

    assert len(refs) == 2
    assert refs[0].outlet == "헤럴드경제"
    assert refs[0].title == "한빛바이오, 임상 3상 중간 결과 공개…글로벌 판권 논의"
    assert refs[0].published_at == datetime(2026, 12, 11, 10, 30, 45, tzinfo=KST)

    # CDATA 안의 연속 공백·줄바꿈도 단일 공백으로 정리한다
    assert refs[1].title == "가온에너지, 해외 배터리 합작법인 설립"
    assert refs[1].published_at == datetime(2026, 12, 11, 14, 59, 59, tzinfo=KST)


def test_parse_news_sitemap_negative_offset_converted_to_kst() -> None:
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"
            xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">
      <url>
        <loc>https://www.mk.co.kr/news/world/9000100</loc>
        <news:news>
          <news:publication_date>2026-12-10T20:00:00-05:00</news:publication_date>
          <news:title>뉴욕 증시 마감 요약</news:title>
        </news:news>
      </url>
    </urlset>
    """.encode("utf-8")
    refs = parse_news_sitemap(xml, "매일경제")
    assert len(refs) == 1
    expected = datetime(2026, 12, 10, 20, 0, 0, tzinfo=timezone(timedelta(hours=-5))).astimezone(KST)
    assert refs[0].published_at == expected
    assert refs[0].published_at == datetime(2026, 12, 11, 10, 0, 0, tzinfo=KST)


def test_parse_news_sitemap_invalid_xml_raises() -> None:
    with pytest.raises(SitemapParseError):
        parse_news_sitemap(b"<urlset><broken>", "매일경제")
    with pytest.raises(SitemapParseError):
        parse_news_sitemap(b"   ", "매일경제")


def test_parse_sitemap_index_and_plain_url_sitemap() -> None:
    idx_xml = (FIXTURES / "mk_daily_index.xml").read_bytes()
    entries = parse_sitemap_index(idx_xml)
    assert entries == [
        SitemapIndexEntry(url="https://www.mk.co.kr/sitemap/daily-articles/20261211", lastmod="2026-12-11"),
        SitemapIndexEntry(url="https://www.mk.co.kr/sitemap/daily-articles/20261210", lastmod=None),
    ]

    plain_xml = (FIXTURES / "mk_daily_urls.xml").read_bytes()
    assert parse_news_sitemap(plain_xml, "매일경제") == []
    assert parse_url_sitemap(plain_xml) == [
        "https://www.mk.co.kr/news/stock/9000010",
        "https://www.mk.co.kr/news/business/9000011",
    ]
