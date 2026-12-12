"""15:19 시점의 종목 선정. 규칙은 `docs/spec.md` 1절.

입출력이 없는 순수 함수다. 같은 입력이면 언제 실행해도 같은 결과가 나오므로,
과거 날짜의 입력을 넣어 백테스트 선정과 같은지 확인할 수 있다.
"""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import datetime

from newslive.signal.types import Decision, FirmDay, MarketSnapshot, QuoteSnapshot, Reason, SelectionParams


def _has_score(score: float | None) -> bool:
    return score is not None and not math.isnan(score)


def _screen(fd: FirmDay, quote: QuoteSnapshot | None, down_day: bool, decided_at: datetime,
            p: SelectionParams) -> tuple[Reason | None, float | None]:
    """탈락 사유(없으면 None)와 당일 등락률을 돌려준다. 검사 순서가 곧 사유의 우선순위다."""
    usable = quote is not None and quote.last > 0 and quote.base > 0
    ret = quote.last / quote.base - 1.0 if usable else None
    if not _has_score(fd.score):
        return Reason.NO_SCORE, ret
    if quote is None:
        return Reason.NO_QUOTE, None
    if not usable:
        return Reason.BAD_QUOTE, None
    if (decided_at - quote.ts).total_seconds() > p.quote_max_age_s:
        return Reason.STALE_QUOTE, ret
    if quote.halted:
        return Reason.HALTED, ret
    if quote.flagged:
        return Reason.FLAGGED, ret
    if ret >= p.limit_up_r or quote.last >= quote.upper_limit:
        return Reason.LIMIT_UP, ret
    if not (p.r_min <= ret <= p.r_max):
        return Reason.RET_OUT_OF_BAND, ret
    if down_day and quote.mcap_prev is not None and quote.mcap_prev >= p.big_cap:
        return Reason.BIG_CAP_DOWN_DAY, ret
    return None, ret


def select(firm_days: Sequence[FirmDay], quotes: Mapping[str, QuoteSnapshot], market: MarketSnapshot,
           decided_at: datetime, params: SelectionParams = SelectionParams()) -> list[Decision]:
    down_day = market.kospi_last < market.kospi_prev_close
    passed: list[tuple[FirmDay, float]] = []
    dropped: list[Decision] = []
    for fd in firm_days:
        reason, ret = _screen(fd, quotes.get(fd.code), down_day, decided_at, params)
        if reason is None:
            passed.append((fd, ret))
        else:
            dropped.append(Decision(fd.code, reason, None, fd.score, fd.n_articles, ret))

    # 점수가 같으면 기사가 많은 쪽, 그것도 같으면 종목코드 순(실행할 때마다 순서가 달라지지 않게)
    passed.sort(key=lambda x: (-x[0].score, -x[0].n_articles, x[0].code))
    ranked = [
        Decision(fd.code, Reason.SELECTED if rank <= params.top_n else Reason.RANK_CUTOFF, rank, fd.score, fd.n_articles, ret)
        for rank, (fd, ret) in enumerate(passed, start=1)
    ]
    dropped.sort(key=lambda d: d.code)
    return ranked + dropped


def picks(decisions: Sequence[Decision]) -> list[Decision]:
    return [d for d in decisions if d.reason is Reason.SELECTED]
