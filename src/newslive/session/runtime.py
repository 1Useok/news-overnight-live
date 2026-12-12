"""실행 순서 코드가 쓰는 부품 묶음.

종가 실행과 시가 실행은 이 묶음만 받는다. 실제 운용에서는 KIS 시세와 선택한 Driver가,
시험과 시연에서는 대본대로 움직이는 시세와 가짜 시계가 들어간다. 실행 순서 코드는 둘을 구분하지 않는다.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path

from newslive.clock import KST, Clock
from newslive.config import Settings
from newslive.market.master import Listing
from newslive.oms.drivers.base import Driver, MarketData
from newslive.oms.ledger import Ledger
from newslive.oms.risk import KillSwitch
from newslive.oms.service import OrderService
from newslive.report import summary
from newslive.report.journal import Journal, git_commit
from newslive.session.signal import SignalResult

log = logging.getLogger(__name__)


@dataclass
class Runtime:
    settings: Settings
    clock: Clock
    market: MarketData
    driver: Driver
    service: OrderService
    ledger: Ledger
    kill: KillSwitch
    journal: Journal
    signal: Callable[[date, datetime], Awaitable[SignalResult]]
    listings: Mapping[str, Listing] = field(default_factory=dict)   # 종목명과 시장 조치. 없어도 돈다
    work_dir: Path | None = None                                    # 비공개 보조 기록(단일가 예상 체결 추이 등)

    def name(self, code: str) -> str:
        listing = self.listings.get(code)
        return listing.name if listing else ""

    def when(self, day: date, t: time) -> datetime:
        return datetime.combine(day, t, tzinfo=KST)

    async def trading_day(self, day: date) -> bool | None:
        """거래일이면 True, 휴장일이면 False, 확인하지 못했으면 None."""
        if day.weekday() >= 5:
            return False
        try:
            return await self.market.is_trading_day(day)
        except Exception as exc:   # 조회 실패는 '모름'으로 다룬다. 매수는 하지 않고 매도는 진행한다
            log.warning("거래일 조회 실패: %s", exc)
            return None

    def refresh(self) -> None:
        """날짜별 기록에서 색인(`index.csv`)과 요약(`README.md`)을 다시 만든다."""
        self.journal.rebuild_index()
        summary.write(self.journal, self.settings.sizing.capital)

    async def publish(self, day: date, names: list[str], message: str, *, push: bool = True) -> None:
        """그날의 기록 파일을 커밋한다(설정에서 켠 경우).

        git은 별도 스레드에서 돌린다. 느려져도 체결 통보 연결과 시각표가 멈추지 않는다.
        주문 직전의 커밋은 `push=False`로 부른다. 원격 전송은 주문이 끝난 뒤의 커밋에서 함께 한다.
        """
        if not self.settings.git_commit:
            return
        paths = [self.journal.dir / day.isoformat() / n for n in names] + [self.journal.dir / "index.csv", self.journal.dir / "README.md"]
        await asyncio.to_thread(git_commit, self.settings.root, [p for p in paths if p.exists()], message,
                                push=push and self.settings.git_push)
