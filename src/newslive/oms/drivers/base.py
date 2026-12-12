"""브로커로 나가는 명령(Driver)과 시세 조회(MarketData)의 인터페이스.

나머지 코드는 이 두 인터페이스만 안다. 내부 모의 체결, KIS 모의투자, KIS 실전은 모두 같은 `Driver`를 구현하므로
실행 방식을 바꿔도 전략·주문 서비스 코드는 바뀌지 않는다.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from datetime import date, datetime
from typing import Protocol

from newslive.oms.types import AuctionQuote, BrokerOrder, ExecutionReport, OrderRequest, PlaceResult
from newslive.signal.types import MarketSnapshot, QuoteSnapshot

ReportHandler = Callable[[ExecutionReport], Awaitable[None]]


class Driver(Protocol):
    name: str

    async def place(self, req: OrderRequest) -> PlaceResult:
        """주문을 보낸다. 응답을 못 받으면 예외가 아니라 TIMEOUT을 돌려준다."""

    async def cancel(self, broker_order_id: str, broker_org_no: str, code: str, qty: int | None) -> bool:
        """qty 주만큼 취소한다. None이면 남은 수량 전부."""

    async def orders(self, day: date) -> list[BrokerOrder]:
        """그날 낸 주문 전부(체결·미체결 포함). 대조와 UNKNOWN 해소에 쓴다."""

    async def positions(self) -> dict[str, int]:
        """보유 수량. 0주는 넣지 않는다."""

    async def subscribe_reports(self, handler: ReportHandler) -> None:
        """체결 보고를 handler로 넘기기 시작한다."""

    async def close(self) -> None: ...


class MarketData(Protocol):
    async def snapshots(self, codes: Iterable[str]) -> dict[str, QuoteSnapshot]:
        """종목별 현재 시세. 조회에 실패한 종목은 결과에서 빠진다."""

    async def kospi(self) -> MarketSnapshot: ...

    async def auction(self, code: str) -> AuctionQuote | None:
        """단일가 시간대의 예상 체결. 값이 없으면 None."""

    async def opens(self, codes: Iterable[str]) -> dict[str, float]:
        """당일 시가. 아직 시가가 없는 종목은 빠진다."""

    async def closes(self, codes: Iterable[str]) -> dict[str, tuple[float, int]]:
        """(현재가, 누적 거래량). 장 마감 뒤에는 현재가가 종가다."""

    async def is_trading_day(self, day: date) -> bool: ...

    async def server_time(self) -> datetime:
        """브로커 서버 시각(시계 차이 점검용)."""

    async def close(self) -> None: ...
