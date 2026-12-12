"""구글 뉴스 사이트맵·일반 사이트맵·사이트맵 인덱스 파서."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from lxml import etree

from newslive.collect.types import ArticleRef

KST = timezone(timedelta(hours=9))

_NS = {
    "s": "http://www.sitemaps.org/schemas/sitemap/0.9",
    "n": "http://www.google.com/schemas/sitemap-news/0.9",
}


class SitemapParseError(ValueError):
    """사이트맵 XML 문서 자체를 읽을 수 없을 때 발생한다."""


@dataclass(frozen=True)
class SitemapIndexEntry:
    """사이트맵 인덱스의 하위 사이트맵 한 건."""

    url: str
    lastmod: str | None = None


def _parse_xml_root(xml: bytes) -> etree._Element:
    """외부 엔티티와 네트워크 접근을 막아 안전하게 XML을 파싱한다."""
    data = xml.strip()
    if not data:
        raise SitemapParseError("빈 사이트맵 XML")
    parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=False)
    try:
        return etree.fromstring(data, parser=parser)
    except etree.XMLSyntaxError as exc:
        raise SitemapParseError(f"잘못된 사이트맵 XML: {exc}") from exc


def _clean_text(value: str | None) -> str:
    if not value:
        return ""
    return " ".join(value.split())


def _parse_aware_kst(raw: str) -> datetime | None:
    """시간대가 붙은 ISO-8601 시각만 받아 KST로 맞춘다."""
    text = raw.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return None
    return dt.astimezone(KST)


def _is_http_url(url: str) -> bool:
    return url.startswith("http://") or url.startswith("https://")


def parse_news_sitemap(xml: bytes, outlet: str) -> list[ArticleRef]:
    """구글 뉴스 사이트맵에서 기사 목록을 꺼낸다.

    개별 항목에 필수 필드가 빠지거나 시각 형식이 틀려도 전체 파일을 실패시키지 않고 건너뛴다.
    """
    root = _parse_xml_root(xml)
    if etree.QName(root).localname != "urlset":
        return []

    refs: list[ArticleRef] = []
    for url_el in root.findall("s:url", _NS):
        loc = _clean_text(url_el.findtext("s:loc", namespaces=_NS))
        if not _is_http_url(loc):
            continue

        news_el = url_el.find("n:news", _NS)
        if news_el is None:
            continue

        title = _clean_text(news_el.findtext("n:title", namespaces=_NS))
        if not title:
            continue

        raw_pub = news_el.findtext("n:publication_date", namespaces=_NS) or ""
        published_at = _parse_aware_kst(raw_pub)
        if published_at is None:
            continue

        refs.append(
            ArticleRef(
                outlet=outlet,
                url=loc,
                title=title,
                published_at=published_at,
            )
        )
    return refs


def parse_sitemap_index(xml: bytes) -> list[SitemapIndexEntry]:
    """사이트맵 인덱스에서 하위 사이트맵 목록을 꺼낸다."""
    root = _parse_xml_root(xml)
    if etree.QName(root).localname != "sitemapindex":
        return []

    entries: list[SitemapIndexEntry] = []
    for sm_el in root.findall("s:sitemap", _NS):
        loc = _clean_text(sm_el.findtext("s:loc", namespaces=_NS))
        if not _is_http_url(loc):
            continue
        lastmod = _clean_text(sm_el.findtext("s:lastmod", namespaces=_NS)) or None
        entries.append(SitemapIndexEntry(url=loc, lastmod=lastmod))
    return entries


def parse_url_sitemap(xml: bytes) -> list[str]:
    """뉴스 태그 없이 `<loc>`만 들어 있는 일반 사이트맵에서 URL 목록을 꺼낸다."""
    root = _parse_xml_root(xml)
    if etree.QName(root).localname != "urlset":
        return []

    urls: list[str] = []
    for url_el in root.findall("s:url", _NS):
        loc = _clean_text(url_el.findtext("s:loc", namespaces=_NS))
        if _is_http_url(loc):
            urls.append(loc)
    return urls
