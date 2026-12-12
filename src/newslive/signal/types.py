"""신호 계산의 입력·출력 타입.

선정(`select`)과 수량(`sizing`)은 이 타입만 주고받는 순수 함수다. 규칙은 `docs/spec.md`에 있다.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum


@dataclass(frozen=True)
class FirmDay:
    """하루치 기사에서 나온 종목별 점수."""

    code: str             # 6자리 종목코드
    score: float | None   # 가격반응 기사를 뺀 기사 점수의 평균. 그런 기사가 없으면 None
    n_articles: int       # 장중 기사 수(가격반응 기사 포함)


@dataclass(frozen=True)
class QuoteSnapshot:
    """결정 시점(15:19)의 종목 시세."""

    code: str
    last: float               # 현재가
    base: float               # 기준가(전일 종가, 권리락 반영)
    upper_limit: float        # 상한가
    mcap_prev: float | None   # 전일 시가총액(원). 모르면 None
    halted: bool              # 거래정지
    flagged: bool             # 관리종목, 투자경고 이상, 정리매매 등
    ts: datetime              # 시세를 받은 시각(시간대 포함)


@dataclass(frozen=True)
class MarketSnapshot:
    kospi_last: float
    kospi_prev_close: float
    ts: datetime


@dataclass(frozen=True)
class SelectionParams:
    r_min: float = 0.03            # 당일 등락률 하한(포함)
    r_max: float = 0.10            # 당일 등락률 상한(포함)
    limit_up_r: float = 0.294      # 이 이상 오른 종목은 상한가로 보고 뺀다
    big_cap: float = 1e12          # KOSPI가 내린 날 빼는 시가총액 기준(원, 이상)
    top_n: int = 3
    quote_max_age_s: float = 10.0  # 결정 시각 기준 시세 허용 나이(초)


class Reason(str, Enum):
    SELECTED = "SELECTED"
    NO_SCORE = "NO_SCORE"
    NO_QUOTE = "NO_QUOTE"
    BAD_QUOTE = "BAD_QUOTE"
    STALE_QUOTE = "STALE_QUOTE"
    HALTED = "HALTED"
    FLAGGED = "FLAGGED"
    LIMIT_UP = "LIMIT_UP"
    RET_OUT_OF_BAND = "RET_OUT_OF_BAND"
    BIG_CAP_DOWN_DAY = "BIG_CAP_DOWN_DAY"
    RANK_CUTOFF = "RANK_CUTOFF"


@dataclass(frozen=True)
class Decision:
    """후보 하나에 대한 판정. 입력 종목마다 하나씩 나온다."""

    code: str
    reason: Reason
    rank: int | None      # 조건을 통과한 종목들 안에서의 순위(1부터). 탈락이면 None
    score: float | None
    n_articles: int
    ret: float | None     # last / base - 1. 시세가 없거나 잘못됐으면 None


@dataclass(frozen=True)
class SizingParams:
    capital: float = 2_000_000
    slots: int = 3
    limit_buffer: float = 0.03       # 한도 가격 = 현재가 × (1 + limit_buffer)
    participation_cap: float = 0.10  # 예상 체결 수량 대비 내 주문 상한


@dataclass(frozen=True)
class OrderPlan:
    code: str
    limit_price: int
    qty: int
