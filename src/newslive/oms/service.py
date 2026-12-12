"""주문 서비스: 전략과 브로커 사이의 유일한 통로.

전략은 "이 종목을 몇 주, 얼마 이하에 산다"만 말한다. 식별자 발급, 사전 점검, 전송, 응답 처리, 체결 반영, 대조는 여기서 한다.

재시작해도 같은 주문이 두 번 나가지 않게 하는 장치:
1. 주문 식별자는 `전략-날짜-방향-종목`으로 정해져 있어 같은 의도는 항상 같은 값이다.
2. 전송 전에 원장에 먼저 기록한다. 원장에 이미 진행된 기록이 있으면 다시 보내지 않는다.
3. 응답을 못 받은 주문은 UNKNOWN으로 두고, 브로커에 조회해 없다는 것을 확인한 뒤에만 다시 보낼 수 있다.
"""
from __future__ import annotations

import logging
from datetime import date, timedelta

from newslive.clock import Clock
from newslive.oms.drivers.base import Driver
from newslive.oms.ledger import Ledger, OrderRecord
from newslive.oms.risk import KillSwitch, PreTrade
from newslive.oms.types import (BrokerOrder, EventType, ExecutionReport, InvalidTransition, OrderEvent, OrderRequest,
                                OrderState, OrderType, PlaceStatus, ReportKind, Side)

log = logging.getLogger(__name__)
E = EventType
_WORKING = (OrderState.ACCEPTED, OrderState.PARTIAL)
_OWN_CODES_DAYS = 14   # 이 기간에 주문한 종목의 계좌 보유분은 이 전략의 것으로 보고 원장과 맞춘다


class OrderService:
    def __init__(self, ledger: Ledger, driver: Driver, pretrade: PreTrade, kill_switch: KillSwitch, clock: Clock,
                 strategy: str = "newscto") -> None:
        self.ledger, self.driver = ledger, driver
        self._pretrade, self._kill, self._clock, self._strategy = pretrade, kill_switch, clock, strategy
        self._orphans: list[ExecutionReport] = []   # 아직 어느 주문인지 모르는 체결 보고

    def client_order_id(self, day: date, side: Side, code: str, attempt: int = 1) -> str:
        """같은 의도는 항상 같은 값. `attempt`는 거부된 매도를 같은 날 다시 낼 때만 2 이상이 된다."""
        base = f"{self._strategy}-{day:%Y%m%d}-{side.value[0]}-{code}"
        return base if attempt <= 1 else f"{base}-{attempt}"

    async def submit(self, day: date, code: str, side: Side, qty: int, order_type: OrderType,
                     limit_price: int | None = None, *, attempt: int = 1) -> OrderRecord:
        req = OrderRequest(self.client_order_id(day, side, code, attempt), code, side, qty, order_type, limit_price)
        rec = self.ledger.intent(req, day, self._clock.now())
        if rec.state is not OrderState.INTENT:
            return rec   # 이미 보냈거나 끝난 주문

        if (reason := self._pretrade.check(rec.request, day, self._clock.now())) is not None:
            log.warning("주문 차단 %s: %s", rec.client_order_id, reason)
            return self.ledger.transition(rec.client_order_id, OrderEvent(E.BLOCK), self._clock.now(), note=reason)

        # 원장에 '보냈다'를 먼저 쓰고 보낸다. 반대 순서면 전송 직후 죽었을 때 보낸 사실이 남지 않는다
        self.ledger.transition(rec.client_order_id, OrderEvent(E.SEND), self._clock.now())
        result = await self.driver.place(rec.request)
        now = self._clock.now()
        if result.status is PlaceStatus.ACCEPTED:
            rec = self.ledger.transition(rec.client_order_id, OrderEvent(E.ACK_ACCEPT), now, broker_order_id=result.broker_order_id,
                                         broker_org_no=result.broker_org_no)
            await self._replay_orphans(day)
            return rec
        if result.status is PlaceStatus.REJECTED:
            return self.ledger.transition(rec.client_order_id, OrderEvent(E.ACK_REJECT), now, note=f"{result.code} {result.message}".strip())
        if result.status is PlaceStatus.NOT_SENT:
            # 요청이 나가지 않았다. 브로커에 없다는 것이 확실하므로 '보내기 전'으로 되돌려 다시 보낼 수 있게 한다
            self.ledger.transition(rec.client_order_id, OrderEvent(E.TIMEOUT), now, note=result.message)
            return self.ledger.transition(rec.client_order_id, OrderEvent(E.NOT_FOUND), now, note="요청이 나가지 않았다")
        return self.ledger.transition(rec.client_order_id, OrderEvent(E.TIMEOUT), now, note=result.message)

    async def on_report(self, report: ExecutionReport) -> None:
        """브로커가 보낸 체결 보고를 원장에 반영한다. 원장은 이 경로와 대조(`reconcile`)로만 바뀐다."""
        day = report.ts.date()
        rec = self.ledger.by_broker_id(report.broker_order_id, day)
        if rec is None:
            # 주문 응답보다 체결 보고가 먼저 온 경우. 주문번호를 알게 되면 다시 반영한다
            self._orphans.append(report)
            return
        if report.kind is ReportKind.ACCEPTED and rec.state in (*_WORKING, OrderState.FILLED, OrderState.CANCELED):
            return   # 접수 통보가 체결·취소 통보보다 늦게 온 경우. 이미 접수 이후의 상태다
        if report.kind is ReportKind.REJECTED and rec.state in _WORKING:
            # 접수된 뒤에 온 거부 통보. 무엇이 거부됐는지(주문인지 취소 요청인지) 통보만으로는 확실하지 않으므로 조회에 맡긴다
            log.warning("접수된 주문에 거부 통보가 옴 %s. 대조에서 확정한다", rec.client_order_id)
            return
        now = self._clock.now()
        try:
            if report.kind is ReportKind.FILL:
                self.ledger.report(rec.client_order_id, OrderEvent(E.FILL, report.qty), now, price=report.price, exec_id=report.exec_id)
            elif report.kind is ReportKind.CANCELED:
                self.ledger.report(rec.client_order_id, OrderEvent(E.CANCEL_CONFIRMED, report.qty), now, exec_id=report.exec_id)
            else:
                event = OrderEvent(E.ACK_ACCEPT if report.kind is ReportKind.ACCEPTED else E.ACK_REJECT)
                self.ledger.transition(rec.client_order_id, event, now)
        except InvalidTransition as exc:
            # 원장이 아는 상태와 브로커의 보고가 맞지 않는다. 더 사지 않고 사람이 보게 한다
            log.error("체결 보고를 반영할 수 없음 %s: %s", rec.client_order_id, exc)
            self._kill.activate(f"상태 불일치 {rec.client_order_id}: {exc}", now)

    async def _replay_orphans(self, day: date) -> None:
        pending, self._orphans = self._orphans, []
        for report in pending:
            await self.on_report(report)

    async def reduce(self, client_order_id: str, target_qty: int) -> bool:
        """걸려 있는 주문의 남은 수량을 target_qty까지 줄인다(부분 취소)."""
        rec = self.ledger.get(client_order_id)
        if rec is None or rec.state not in _WORKING or target_qty >= rec.leaves:
            return False
        cut = rec.leaves - max(target_qty, 0)
        try:
            return await self.driver.cancel(rec.broker_order_id, rec.broker_org_no, rec.code, None if cut == rec.leaves else cut)
        except Exception as exc:   # 취소 실패가 그 뒤의 대조와 기록을 막아서는 안 된다
            log.warning("취소 요청 실패 %s: %s", client_order_id, exc)
            return False

    async def recover(self, day: date) -> None:
        """재시작 직후 한 번 부른다. 전송 중에 죽어 SENT로 남은 주문을 UNKNOWN으로 바꾸고 조회로 확인한다."""
        for rec in self.ledger.orders(day):
            if rec.state is OrderState.SENT:
                self.ledger.transition(rec.client_order_id, OrderEvent(E.TIMEOUT), self._clock.now(), note="재시작 시 응답 미확인")
        await self.resolve_unknown(day)

    async def resolve_unknown(self, day: date) -> None:
        unknown = [r for r in self.ledger.orders(day) if r.state is OrderState.UNKNOWN]
        if not unknown:
            return
        broker = await self.driver.orders(day)
        claimed = {r.broker_order_id.lstrip("0") for r in self.ledger.orders(day) if r.broker_order_id}
        for rec in unknown:
            # 브로커는 내 식별자를 모른다. 하루에 같은 종목·방향 주문은 하나뿐이므로 종목·방향·수량으로 찾는다
            # 한 주도 체결되지 않고 전부 취소·거부된 주문은 짝으로 삼지 않는다. 그런 주문이라면 다시 보내는 것이 맞다
            match = next((b for b in broker if b.code == rec.code and b.side is rec.side and b.qty == rec.qty
                          and not _dead(b) and b.broker_order_id.lstrip("0") not in claimed), None)
            now = self._clock.now()
            if match is None:
                self.ledger.transition(rec.client_order_id, OrderEvent(E.NOT_FOUND), now, note="브로커 조회에 없음")
            else:
                claimed.add(match.broker_order_id.lstrip("0"))
                self.ledger.transition(rec.client_order_id, OrderEvent(E.FOUND), now, broker_order_id=match.broker_order_id,
                                       broker_org_no=match.org_no)
        await self._replay_orphans(day)

    async def reconcile(self, day: date, *, final: bool) -> list[str]:
        """원장을 브로커 조회 결과와 맞춘다. 어긋난 점을 문장으로 돌려준다(빈 목록이면 일치).

        체결 통보는 실시간이지만 빠질 수 있다. 장이 끝난 뒤의 주문체결 조회를 최종 기준으로 삼아 빠진 체결과 취소를 채운다.
        `final=True`이면 그날 더는 체결될 수 없는 주문의 남은 수량을 소멸 처리한다.

        조회끼리도, 조회와 통보도 순간적으로 어긋나 보일 수 있다(잔고에는 반영됐는데 주문 조회에는 아직인 경우 등).
        어긋남이 보이면 잠깐 뒤에 한 번 더 맞춰 보고, 그래도 남으면 차단 스위치를 켠다.
        소멸 처리는 되돌릴 수 없으므로 어긋남이 없을 때만 한다.
        """
        problems = await self._reconcile_once(day, last=False)
        if problems:
            await self._clock.sleep_until(self._clock.now() + timedelta(seconds=2))
            problems = await self._reconcile_once(day, last=True)
        if problems:
            self._kill.activate("대조 불일치: " + " / ".join(problems[:3]), self._clock.now())
            return problems
        if final:
            for rec in self.ledger.orders(day):
                if rec.state in _WORKING:
                    self.ledger.transition(rec.client_order_id, OrderEvent(E.EXPIRE), self._clock.now(), note="장 종료")
        return problems

    async def _reconcile_once(self, day: date, *, last: bool) -> list[str]:
        await self.resolve_unknown(day)
        problems: list[str] = []
        broker: dict[str, BrokerOrder] = {b.broker_order_id.lstrip("0"): b for b in await self.driver.orders(day)}
        held = await self.driver.positions()
        # 여기부터 끝까지는 기다리는 지점이 없다. 원장을 읽고 고치는 사이에 통보가 끼어들지 못한다
        mine: set[str] = set()
        for rec in self.ledger.orders(day):
            if not rec.broker_order_id:
                continue
            key = rec.broker_order_id.lstrip("0")
            mine.add(key)
            b = broker.get(key)
            if b is None:
                problems.append(f"{rec.client_order_id}: 원장에는 있는데 브로커 조회에 없다")
                continue
            now = self._clock.now()
            try:
                if b.filled_qty > rec.filled_qty:
                    missing = b.filled_qty - rec.filled_qty
                    # 통보가 빠진 체결. 개별 체결가를 모르므로 평균가에서 역산한 값을 쓴다
                    price = (b.avg_price * b.filled_qty - rec.fill_value) / missing
                    if price <= 0:
                        price = b.avg_price
                    if price <= 0:
                        problems.append(f"{rec.client_order_id}: 조회로 채운 체결 {missing}주의 체결가를 알 수 없다")
                        # 다시 확인할 기회가 남아 있으면 반영을 미룬다. 마지막에도 모르면 수량은 반영한다(보유분은 팔 수 있어야 한다).
                        # 값은 주문의 한도 가격으로 적어 두고, 위의 문제로 차단 스위치가 켜져 사람이 고치게 된다
                        price = float(rec.limit_price or 0) if last else 0.0
                    if price > 0 or last:
                        rec = self.ledger.transition(rec.client_order_id, OrderEvent(E.FILL, missing), now, price=price,
                                                     exec_id=f"recon:{rec.client_order_id}:{b.filled_qty}", note="조회로 채운 체결")
                elif b.filled_qty < rec.filled_qty:
                    problems.append(f"{rec.client_order_id}: 원장 체결 {rec.filled_qty} > 브로커 체결 {b.filled_qty}")
                if rec.state in _WORKING and b.canceled_qty > rec.canceled_qty:
                    # 통보가 빠진 취소. 취소된 만큼만 줄인다. 일부만 취소된 주문은 나머지가 아직 체결될 수 있다
                    self.ledger.transition(rec.client_order_id, OrderEvent(E.CANCEL_CONFIRMED, b.canceled_qty - rec.canceled_qty),
                                           now, note="조회로 채운 취소")
            except InvalidTransition as exc:
                problems.append(f"{rec.client_order_id}: {exc}")
        # 체결 없이 전부 취소·거부된 남의 주문은 보유분에 영향이 없으므로 문제로 보지 않는다
        problems += [f"브로커 주문 {b.broker_order_id}({b.code} {b.side.value} {b.qty}주)이 원장에 없다"
                     for key, b in broker.items() if key not in mine and not _dead(b)]

        ledger_held = self.ledger.positions()
        for code, qty in ledger_held.items():
            if held.get(code, 0) < qty:
                problems.append(f"{code}: 원장 보유 {qty}주 > 브로커 보유 {held.get(code, 0)}주")
        for code in sorted(self.ledger.codes_since(day - timedelta(days=_OWN_CODES_DAYS))):
            # 최근에 주문한 종목을 브로커가 더 많이 들고 있다면 원장이 모르는 체결이 있다는 뜻이다.
            # 오늘 주문한 종목만 보면, 어제 체결을 놓친 종목은 영영 드러나지 않는다
            if held.get(code, 0) > ledger_held.get(code, 0):
                problems.append(f"{code}: 브로커 보유 {held.get(code, 0)}주 > 원장 보유 {ledger_held.get(code, 0)}주")
        return problems


def _dead(b: BrokerOrder) -> bool:
    return b.filled_qty == 0 and b.canceled_qty >= b.qty
