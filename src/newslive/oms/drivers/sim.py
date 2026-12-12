"""내부 모의 체결 Driver.

주문을 밖으로 보내지 않고, 실제 단일가(종가·시가)와 그 거래량이 정해진 뒤에 체결을 계산한다.
체결 가정은 백테스트의 체결 제약과 같다.
- 매수 지정가는 단일가가 한도 가격 이하일 때만 체결된다.
- 내 체결 금액이 단일가 거래대금의 일정 비율(5%)을 넘으면 한 호가 불리하게 체결된다고 본다.
- 단일가 거래량보다 많이는 체결되지 않는다.
상태를 파일에 남기므로 오후에 산 것을 다음 날 아침 실행이 이어받는다.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path

from newslive.clock import Clock
from newslive.oms.drivers.base import ReportHandler
from newslive.oms.types import (BrokerOrder, ExecutionReport, OrderRequest, OrderType, PlaceResult, PlaceStatus, ReportKind, Side)
from newslive.signal.sizing import tick_size


@dataclass
class _SimOrder:
    broker_order_id: str
    day: str
    code: str
    side: str
    qty: int
    order_type: str
    limit_price: int | None
    filled_qty: int = 0
    fill_value: float = 0.0
    canceled_qty: int = 0

    @property
    def leaves(self) -> int:
        return self.qty - self.filled_qty - self.canceled_qty


class SimDriver:
    name = "sim"

    def __init__(self, state_file: Path, clock: Clock, impact_threshold: float = 0.05) -> None:
        self._path, self._clock, self._threshold = state_file, clock, impact_threshold
        self._orders: list[_SimOrder] = []
        self._positions: dict[str, int] = {}
        self._seq = 0
        self._handler: ReportHandler | None = None
        if state_file.exists():
            raw = json.loads(state_file.read_text(encoding="utf-8"))
            self._orders = [_SimOrder(**o) for o in raw["orders"]]
            self._positions, self._seq = raw["positions"], raw["seq"]

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        data = {"orders": [asdict(o) for o in self._orders], "positions": self._positions, "seq": self._seq}
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._path)   # 쓰다가 죽어도 이전 파일이 깨지지 않게

    async def place(self, req: OrderRequest) -> PlaceResult:
        if req.side is Side.SELL and self._positions.get(req.code, 0) < req.qty:
            return PlaceResult(PlaceStatus.REJECTED, code="SIM", message="보유 수량 부족")
        self._seq += 1
        order = _SimOrder(f"S{self._seq:07d}", self._clock.now().date().isoformat(), req.code, req.side.value, req.qty, req.order_type.value, req.limit_price)
        self._orders.append(order)
        self._save()
        return PlaceResult(PlaceStatus.ACCEPTED, broker_order_id=order.broker_order_id, broker_org_no="SIM")

    async def cancel(self, broker_order_id: str, broker_org_no: str, code: str, qty: int | None) -> bool:
        order = next((o for o in self._orders if o.broker_order_id == broker_order_id), None)
        if order is None or order.leaves <= 0:
            return False
        cut = order.leaves if qty is None else min(qty, order.leaves)
        order.canceled_qty += cut
        self._save()
        await self._emit(order, ReportKind.CANCELED, cut, 0.0, self._clock.now())
        return True

    async def settle_auction(self, prices: dict[str, tuple[float, int]], when: datetime, *, expire_buys: bool) -> None:
        """단일가가 정해진 뒤 부른다. `prices`는 종목별 (단일가, 단일가 거래량)."""
        for order in [o for o in self._orders if o.leaves > 0]:
            # 가격을 받지 못한 종목은 체결시키지 않는다. 매수라면 아래에서 소멸 처리되어 다음 단일가로 넘어가지 않는다
            price, volume = prices.get(order.code, (0.0, 0))
            buy = order.side == Side.BUY.value
            crosses = order.order_type == OrderType.MARKET.value or (order.limit_price >= price if buy else order.limit_price <= price)
            qty = min(order.leaves, int(volume)) if crosses and price > 0 else 0
            if qty > 0:
                adverse = qty * price > self._threshold * price * volume
                fill = price + (tick_size(price) if adverse else 0) * (1 if buy else -1)
                order.filled_qty += qty
                order.fill_value += fill * qty
                self._positions[order.code] = self._positions.get(order.code, 0) + (qty if buy else -qty)
                await self._emit(order, ReportKind.FILL, qty, fill, when)
            if expire_buys and buy and order.leaves > 0:
                cut, order.canceled_qty = order.leaves, order.canceled_qty + order.leaves
                await self._emit(order, ReportKind.CANCELED, cut, 0.0, when)
        self._positions = {c: q for c, q in self._positions.items() if q}
        self._save()

    async def _emit(self, order: _SimOrder, kind: ReportKind, qty: int, price: float, when: datetime) -> None:
        if self._handler is not None:
            exec_id = f"{order.broker_order_id}:{kind.value}:{order.filled_qty}:{order.canceled_qty}"
            await self._handler(ExecutionReport(kind, order.broker_order_id, order.code, Side(order.side), qty, price, when, exec_id))

    async def orders(self, day: date) -> list[BrokerOrder]:
        return [BrokerOrder(o.broker_order_id, o.code, Side(o.side), o.qty, o.filled_qty,
                            o.fill_value / o.filled_qty if o.filled_qty else 0.0, o.canceled_qty > 0)
                for o in self._orders if o.day == day.isoformat()]

    async def positions(self) -> dict[str, int]:
        return dict(self._positions)

    async def subscribe_reports(self, handler: ReportHandler) -> None:
        self._handler = handler

    async def close(self) -> None:
        self._save()
