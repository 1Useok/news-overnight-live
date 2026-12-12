"""기사에서 종목-일 점수까지.

수집 → 기업 매핑 → 중복 제거 → 형태소 분석 → 가격반응 판정 → 점수 → 종목별 집계를 한 번에 돈다.
각 단계의 규칙은 연구 단계 코드 그대로이고(`newslive.text`), 여기서는 순서만 잇는다.
"""
from __future__ import annotations

import time as time_mod
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pandas as pd

from newslive.collect.collector import health, sync
from newslive.collect.fetch import PoliteClient
from newslive.collect.store import ArticleStore
from newslive.model.nb import FrozenNB
from newslive.signal import firm_day as fdm
from newslive.signal.types import FirmDay
from newslive.text.pipeline import Tagger, preprocess, to_frame

MAX_MISSING_RATE = 0.05   # 목록에는 있는데 본문을 못 받은 기사의 허용 비율


@dataclass(frozen=True)
class SignalResult:
    firm_days: list[FirmDay]
    funnel: dict[str, int]                    # 단계별 기사·종목 수
    collection: dict[str, dict[str, int]]     # 매체별 목록·본문·실패 건수
    problems: list[str]                       # 비어 있지 않으면 그날은 매수하지 않는다
    model_sha256: str
    notes: list[str] = field(default_factory=list)


class NewsSignal:
    def __init__(self, store: ArticleStore, client: PoliteClient, tagger: Tagger, model: FrozenNB,
                 listed: Collection[str], *, lookback_days: int = 3, archive_dir: Path | None = None,
                 sync_budget_s: float = 420.0) -> None:
        self._store, self._client, self._tagger, self._model = store, client, tagger, model
        self._listed = set(listed)            # 오늘 상장된 종목("A" + 6자리)
        self._lookback, self._archive = lookback_days, archive_dir
        self._budget = sync_budget_s          # 15:00:05에 시작해 15:07까지는 끝낸다. 점수 계산과 15:19 시세 조회가 뒤에 있다

    def collect(self, day: date, now: datetime) -> tuple[dict[str, dict[str, int]], list[str]]:
        """마지막 수집을 하고 그날 수집이 믿을 만한지 판정한다."""
        started = time_mod.monotonic()
        report = sync(self._store, self._client, now, day=day, budget_s=self._budget)
        left = self._budget - (time_mod.monotonic() - started)
        if any(o.error for o in report.outlets.values()) and left > 30:
            report = sync(self._store, self._client, now, day=day, budget_s=left)   # 일시적 오류일 수 있으므로 한 번만 다시 한다
        problems = [f"{name}: 마지막 수집 실패({o.error})" for name, o in report.outlets.items() if o.error]

        check = health(self._store, day)
        problems += [f"{o.outlet}: {o.reason}" for o in check.outlets.values() if not o.ok]
        stats = self._store.fetch_stats(day, fdm.START, fdm.END)
        for outlet, s in stats.items():
            # 실패로 끝난 기사뿐 아니라 아직 시도하지 못한 기사도 빠진 것으로 센다
            missing = s["refs"] - s["fetched"]
            if s["refs"] and missing / s["refs"] > MAX_MISSING_RATE:
                problems.append(f"{outlet}: 본문 미수집 {missing}/{s['refs']}건")
        return stats, list(dict.fromkeys(problems))

    def score(self, day: date) -> tuple[list[FirmDay], dict[str, int], pd.DataFrame]:
        """저장된 기사로 종목-일 점수를 만든다. 수집과 분리되어 있어 같은 날을 몇 번이든 다시 계산할 수 있다."""
        articles = []
        for k in range(self._lookback, -1, -1):
            # 지난 며칠의 기사를 함께 넣는 이유: 같은 기사가 며칠 뒤 다시 실리면 중복으로 걸러야 한다
            articles += self._store.articles(day - timedelta(days=k), time(0, 0), time(23, 59, 59))
        frame = to_frame(articles)
        today_raw = fdm.intraday(frame, day) if len(frame) else frame
        tagged = self._tagger.tag(frame, lambda _ymd: self._listed) if len(frame) else frame
        scored = preprocess(tagged) if len(tagged) else tagged
        if len(scored):
            scored["nb_all"] = self._model.score(scored["body_200_tokens"].tolist())
            today = fdm.intraday(scored, day)
        else:
            today = scored
        firm_days = fdm.aggregate(today) if len(today) else []
        funnel = {
            "articles": int(len(today_raw)),
            "single_firm": int(len(fdm.intraday(tagged, day))) if len(tagged) else 0,
            "after_dedup": int(len(today)),
            "price_reaction": int(today["price_reaction_max_broad"].sum()) if len(today) else 0,
            "firms": len(firm_days),
            "firms_scored": sum(1 for f in firm_days if f.score is not None),
        }
        return firm_days, funnel, today

    def run(self, day: date, now: datetime) -> SignalResult:
        stats, problems = self.collect(day, now)
        firm_days, funnel, today = self.score(day)
        if funnel["articles"] == 0:
            problems.append("장중 기사가 한 건도 없다")
        if self._archive is not None and len(today):
            # 기사 단위 기록은 비공개 폴더에만 둔다(원문이 들어 있다)
            self._archive.mkdir(parents=True, exist_ok=True)
            keep = ["news_id", "provider", "timestamp", "first_seen_at", "title", "body_200", "gicode", "nb_all", "price_reaction_max_broad"]
            today[keep].to_parquet(self._archive / f"{day.isoformat()}.parquet", index=False)
        return SignalResult(firm_days, funnel, stats, list(dict.fromkeys(problems)), self._model.sha256)
