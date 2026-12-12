"""수집 단계의 타입."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class ArticleRef:
    """목록(사이트맵)에서 본 기사 한 건. 본문은 아직 없다."""

    outlet: str               # "매일경제" | "헤럴드경제" (기존 자료의 언론사 표기와 같게)
    url: str
    title: str
    published_at: datetime    # 매체가 밝힌 게재 시각(KST, 시간대 포함)


@dataclass(frozen=True)
class Article:
    outlet: str
    url: str
    title: str
    published_at: datetime
    first_seen_at: datetime   # 수집기가 목록에서 처음 본 시각
    body_200: str             # 정제한 본문의 앞 200자
    content_sha256: str       # 정제한 본문 전체의 해시(나중에 고쳐졌는지 확인)
    fetched_at: datetime
