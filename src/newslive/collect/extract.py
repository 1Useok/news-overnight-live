"""기사 HTML에서 본문 평문과 메타데이터를 추출한다."""
from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
import re

from lxml import etree, html

from newslive.collect.outlets import ExtractionRules, get_outlet
from newslive.collect.sitemap import KST

# 문단·블록 경계에서만 줄바꿈을 넣어 인라인 태그가 단어를 끊지 않게 한다
_BLOCK_TAGS: frozenset[str] = frozenset({
    "address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt",
    "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4",
    "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre", "section",
    "table", "tbody", "td", "tfoot", "th", "thead", "tr", "ul",
})

_WHITESPACE_RE = re.compile(r"[\s\u00a0\u200b\ufeff]+")


class ExtractionError(Exception):
    """기사 HTML 추출 과정에서 생기는 오류."""


class BodyNotFoundError(ExtractionError):
    """설정한 본문 컨테이너가 HTML에 없을 때 발생한다."""


def _parse_html(html_text: str) -> html.HtmlElement:
    if not html_text or not html_text.strip():
        raise BodyNotFoundError("빈 HTML 문서")
    try:
        return html.fromstring(html_text)
    except (etree.ParserError, ValueError) as exc:
        raise BodyNotFoundError(f"HTML 파싱 실패: {exc}") from exc


def _find_container(doc: html.HtmlElement, rules: ExtractionRules) -> html.HtmlElement:
    for xp in rules.container_xpaths:
        matches = doc.xpath(xp)
        if matches:
            return matches[0]
    raise BodyNotFoundError("본문 컨테이너를 찾지 못함")


def _drop_unwanted(container: html.HtmlElement, rules: ExtractionRules) -> None:
    for xp in rules.drop_xpaths:
        for node in list(container.xpath(xp)):
            if node is container or node.getparent() is None:
                continue
            # drop_tree는 제거된 노드 뒤의 tail 텍스트를 살려 둔다
            node.drop_tree()


def _iter_text_chunks(node: html.HtmlElement) -> Iterator[str]:
    if not isinstance(node.tag, str):
        return
    is_block = node.tag.lower() in _BLOCK_TAGS
    if is_block:
        yield "\n"
    if node.text:
        yield node.text
    for child in node:
        yield from _iter_text_chunks(child)
        if child.tail:
            yield child.tail
    if is_block:
        yield "\n"


def _collapse_ws(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text).strip()


def extract_body(html_text: str, outlet: str) -> str:
    """언론사 규칙에 따라 불필요한 요소를 걷어 낸 평문 본문을 돌려준다."""
    rules = get_outlet(outlet).extraction
    doc = _parse_html(html_text)
    container = _find_container(doc, rules)
    _drop_unwanted(container, rules)

    raw_text = "".join(_iter_text_chunks(container))
    drop_res = [re.compile(pat, re.IGNORECASE) for pat in rules.drop_line_patterns]

    kept_lines: list[str] = []
    for raw_line in raw_text.splitlines():
        line = _collapse_ws(raw_line)
        if not line:
            continue
        if any(rx.search(line) for rx in drop_res):
            continue
        kept_lines.append(line)

    cleaned = " ".join(kept_lines)
    for pat in rules.strip_patterns:
        cleaned = re.sub(pat, "", cleaned, flags=re.IGNORECASE)
    return _collapse_ws(cleaned)


def body_200(text: str) -> str:
    """정제한 본문의 앞 200자를 돌려준다."""
    return text[:200]


def extract_article_meta(html_text: str, outlet: str) -> tuple[str | None, datetime | None]:
    """뉴스 태그가 없는 일별 사이트맵 보완 시 HTML 메타에서 제목과 게재 시각을 읽는다."""
    rules = get_outlet(outlet).extraction
    try:
        doc = _parse_html(html_text)
    except BodyNotFoundError:
        return None, None

    title: str | None = None
    for xp in (
        "//meta[@property='og:title']/@content",
        "//meta[@name='title']/@content",
        "//title/text()",
    ):
        vals = doc.xpath(xp)
        if vals:
            candidate = _collapse_ws(str(vals[0]))
            for suffix in rules.title_suffixes:
                if candidate.endswith(suffix):
                    candidate = candidate[: -len(suffix)].strip()
            if candidate:
                title = candidate
                break

    published_at: datetime | None = None
    for xp in (
        "//meta[@property='article:published_time']/@content",
        "//meta[@name='pubdate']/@content",
    ):
        vals = doc.xpath(xp)
        if vals:
            try:
                dt = datetime.fromisoformat(str(vals[0]).strip())
            except ValueError:
                continue
            if dt.tzinfo is not None and dt.utcoffset() is not None:
                published_at = dt.astimezone(KST)
                break

    return title, published_at
