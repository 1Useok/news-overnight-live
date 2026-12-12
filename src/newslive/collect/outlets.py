"""언론사별 사이트맵·본문 추출 설정.

정제 규칙을 코드가 아닌 데이터로 분리해 두어,
나중에 기준 데이터셋과 대조해 규칙을 미세 조정하기 쉽게 한다.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

# 본문 컨테이너 안에서 매체와 무관하게 항상 걷어 내는 비본문 태그
_COMMON_DROP_XPATHS: tuple[str, ...] = (
    ".//script",
    ".//style",
    ".//noscript",
    ".//iframe",
    ".//figure",
    ".//figcaption",
    ".//button",
    ".//aside",
    ".//form",
    ".//svg",
    ".//template",
)


@dataclass(frozen=True)
class ExtractionRules:
    """기사 HTML에서 본문 평문만 남기기 위한 데이터 기반 규칙."""

    container_xpaths: tuple[str, ...]   # 우선순위 순으로 시도할 본문 컨테이너 XPath
    drop_xpaths: tuple[str, ...]        # 컨테이너 안에서 제거할 노드의 XPath
    drop_line_patterns: tuple[str, ...] # 줄 단위로 제거할 정규식(기자 이메일·저작권 등)
    strip_patterns: tuple[str, ...]     # 본문 끝에 붙어 나오는 문구를 지우는 정규식
    title_suffixes: tuple[str, ...] = ()  # og:title 뒤 매체명 접미사 정리용


@dataclass(frozen=True)
class OutletConfig:
    """단일 언론사의 수집 경로와 본문 추출 설정."""

    name: str
    host: str
    sitemap_urls: tuple[str, ...]
    extraction: ExtractionRules
    daily_sitemap_url_pattern: str | None = None  # latest 사이트맵이 당일 시작 시각에 못 미칠 때의 일별 보완 경로
    daily_sitemap_index_url: str | None = None
    exclude_url_patterns: tuple[str, ...] = ()    # 목록에는 나오지만 수집 대상이 아닌 기사(영문판, 광고성 기사 등)

    def in_scope(self, url: str) -> bool:
        return not any(re.search(pattern, url) for pattern in self.exclude_url_patterns)

    def daily_sitemap_url(self, day: date) -> str | None:
        """지정한 날짜의 일별 사이트맵 URL을 돌려준다."""
        if self.daily_sitemap_url_pattern is None:
            return None
        return self.daily_sitemap_url_pattern.format(day=day)


OUTLETS: dict[str, OutletConfig] = {
    "매일경제": OutletConfig(
        name="매일경제",
        host="www.mk.co.kr",
        sitemap_urls=("https://www.mk.co.kr/sitemap/latest-articles/",),
        daily_sitemap_url_pattern="https://www.mk.co.kr/sitemap/daily-articles/{day:%Y%m%d}",
        daily_sitemap_index_url="https://www.mk.co.kr/sitemap/daily-articles/",
        # 영문판(다른 사이트로 넘어간다)과 광고성 기사 묶음. 연구에 쓴 기사 자료에도 없는 종류다
        exclude_url_patterns=(r"/news/english/", r"/news/pick/"),
        extraction=ExtractionRules(
            container_xpaths=(
                ".//div[contains(concat(' ', normalize-space(@class), ' '), ' news_cnt_detail_wrap ')]",
                ".//*[@itemprop='articleBody']",
            ),
            drop_xpaths=_COMMON_DROP_XPATHS + (
                ".//*[contains(concat(' ', normalize-space(@class), ' '), ' mid_title ')]",
                ".//*[contains(concat(' ', normalize-space(@class), ' '), ' thumb_area ')]",
                ".//*[contains(concat(' ', normalize-space(@class), ' '), ' border_org ')]",
                ".//*[contains(concat(' ', normalize-space(@class), ' '), ' is_blind ')]",
                ".//*[@id='refTotal']",
                ".//*[contains(@class, 'ad_box') or contains(@class, 'ad_wrap') or contains(@class, 'ad-area') or contains(@class, 'google_ad')]",
                ".//*[contains(@class, 'rel_news') or contains(@class, 'related') or contains(@class, 'relation')]",
                ".//*[contains(@class, 'copyright') or contains(@class, 'c_copy')]",
            ),
            drop_line_patterns=(
                r"^\s*[\w.+-]+@mk\.co\.kr\s*$",
                r"^\s*[\w.+-]+@[\w-]+\.[\w.-]+\s*$",
                r"^\s*\[?\s*[가-힣]{2,4}\s*(?:특파원|인턴)?\s*기자\s*[\(\[]?\s*[\w.+-]+@[\w-]+\.[\w.-]+\s*[\)\]]?\s*\]?\s*$",
                r"무단\s*전재\s*(?:및|·)?\s*재배포\s*금지",
                r"^\s*\[?\s*ⓒ\s*매일경제",
                r"^\s*Copyright\s*ⓒ?",
            ),
            strip_patterns=(
                r"\s*\[?\s*ⓒ\s*매일경제[^\]]*무단\s*전재[^\]]*금지\s*\]?\s*$",
                r"\s*<?\s*저작권자\s*©?[^.>]*무단\s*전재[^.>]*금지\s*>?\s*$",
                r"\s+[\w.+-]+@mk\.co\.kr\s*$",
            ),
            title_suffixes=(" - 매일경제",),
        ),
    ),
    "헤럴드경제": OutletConfig(
        name="헤럴드경제",
        host="biz.heraldcorp.com",
        sitemap_urls=("https://biz.heraldcorp.com/sitemap/latest-articles",),
        daily_sitemap_url_pattern="https://biz.heraldcorp.com/sitemap/articles/{day:%Y}/{day:%Y%m%d}",
        daily_sitemap_index_url="https://biz.heraldcorp.com/sitemap/articles/{day:%Y}",
        extraction=ExtractionRules(
            container_xpaths=(
                ".//*[@id='articleText']",
                ".//article[contains(concat(' ', normalize-space(@class), ' '), ' article-body ')]",
                ".//*[@itemprop='articleBody']",
            ),
            drop_xpaths=_COMMON_DROP_XPATHS + (
                ".//*[contains(concat(' ', normalize-space(@class), ' '), ' article-subtitle ')]",
                ".//*[contains(concat(' ', normalize-space(@class), ' '), ' article-mtitle ')]",
                ".//*[contains(concat(' ', normalize-space(@class), ' '), ' article-photo-wrap ')]",
                ".//*[contains(@class, 'article-openlink')]",
                ".//*[contains(concat(' ', normalize-space(@class), ' '), ' google_news ')]",
                ".//*[contains(@class, 'ad_box') or contains(@class, 'ad_wrap') or contains(@class, 'ad-area') or contains(@class, 'article-ad')]",
                ".//*[contains(@class, 'related') or contains(@class, 'relation')]",
                ".//*[contains(@class, 'copyright')]",
            ),
            drop_line_patterns=(
                r"^\s*[\w.+-]+@heraldcorp\.com\s*$",
                r"^\s*[\w.+-]+@[\w-]+\.[\w.-]+\s*$",
                r"무단\s*전재\s*(?:및|·)?\s*재배포\s*금지",
                r"^\s*\[?\s*ⓒ\s*헤럴드경제",
                r"^\s*Copyright\s*ⓒ?",
            ),
            strip_patterns=(
                r"\s*\[?\s*ⓒ\s*헤럴드경제[^\]]*무단\s*전재[^\]]*금지\s*\]?\s*$",
                r"\s*<?\s*저작권자\s*©?[^.>]*무단\s*전재[^.>]*금지\s*>?\s*$",
                r"\s+[\w.+-]+@heraldcorp\.com\s*$",
            ),
            title_suffixes=(" - 헤럴드경제",),
        ),
    ),
}

DEFAULT_OUTLETS: tuple[str, ...] = ("매일경제", "헤럴드경제")


def get_outlet(name: str) -> OutletConfig:
    """언론사 이름으로 설정을 조회한다."""
    try:
        return OUTLETS[name]
    except KeyError as exc:
        raise ValueError(f"지원하지 않는 언론사: {name!r}") from exc
