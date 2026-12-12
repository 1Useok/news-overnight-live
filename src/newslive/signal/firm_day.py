"""기사 점수를 종목-일 점수로 모은다.

종목 점수는 가격반응 기사(주가가 움직였다는 사실 자체를 전하는 기사)를 뺀 기사들의 평균이다.
기사 수는 가격반응 기사를 포함해 센다. 두 정의 모두 백테스트와 같다.
"""
from __future__ import annotations

from datetime import date, time

import pandas as pd

from newslive.signal.types import FirmDay

START, END = time(9, 0), time(15, 0)


def intraday(frame: pd.DataFrame, day: date, start: time = START, end: time = END) -> pd.DataFrame:
    """게재 시각이 그날 start~end(양 끝 포함)인 기사."""
    ts = pd.to_datetime(frame["timestamp"])
    lo, hi = pd.Timestamp.combine(day, start), pd.Timestamp.combine(day, end)
    return frame[(ts >= lo) & (ts <= hi)]


def aggregate(scored: pd.DataFrame) -> list[FirmDay]:
    """`scored`에는 gicode, nb_all, price_reaction_max_broad 열이 있어야 한다. 종목코드는 6자리로 돌려준다."""
    if scored.empty:
        return []
    work = scored.assign(_clean=scored["nb_all"].where(~scored["price_reaction_max_broad"].astype(bool)))
    grouped = work.groupby("gicode").agg(score=("_clean", "mean"), n_articles=("nb_all", "size"))
    return [
        FirmDay(code=str(code).removeprefix("A"), score=None if pd.isna(row.score) else float(row.score), n_articles=int(row.n_articles))
        for code, row in grouped.sort_index().iterrows()
    ]
