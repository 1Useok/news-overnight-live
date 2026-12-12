"""주문 경로 시험: 원장, 주문 서비스, 내부 모의 체결을 함께 돌린다."""
from __future__ import annotations

import asyncio
from datetime import date

import pytest

from newslive.clock import FakeClock, at
from newslive.oms.drivers.sim import SimDriver
from newslive.oms.ledger import Ledger
from newslive.oms.risk import KillSwitch, PreTrade, RiskLimits
from newslive.oms.service import OrderService
from newslive.oms.types import (BrokerOrder, ExecutionReport, OrderState, OrderType, PlaceResult, PlaceStatus, ReportKind, Side)

DAY = date(2026, 12, 14)
NEXT = date(2026, 12, 15)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def env(tmp_path):
    clock = FakeClock(at(DAY, 15, 20, 10))
    ledger = Ledger(tmp_path / "ledger.db")
    kill = KillSwitch(tmp_path / "KILL", tmp_path / "kill.json")
    driver = SimDriver(tmp_path / "sim.json", clock)
    service = OrderService(ledger, driver, PreTrade(ledger, kill, RiskLimits()), kill, clock)
    run(driver.subscribe_reports(service.on_report))
    return clock, ledger, kill, driver, service, tmp_path


class FlakyDriver:
    """응답을 주지 않거나 통보를 빠뜨리는 브로커."""

    name = "flaky"

    def __init__(self):
        self.placed, self.result, self.book, self.held = [], PlaceResult(PlaceStatus.TIMEOUT), [], {}

    async def place(self, req):
        self.placed.append(req)
        return self.result

    async def cancel(self, *a):
        return True

    async def orders(self, day):
        return list(self.book)

    async def positions(self):
        return dict(self.held)

    async def subscribe_reports(self, handler):
        self.handler = handler

    async def close(self): ...


def flaky_service(tmp_path, clock):
    ledger = Ledger(tmp_path / "l.db")
    kill = KillSwitch(tmp_path / "KILL", tmp_path / "kill.json")
    driver = FlakyDriver()
    return ledger, kill, driver, OrderService(ledger, driver, PreTrade(ledger, kill, RiskLimits()), kill, clock)


def test_buy_fills_at_close_and_sells_at_next_open(env):
    clock, ledger, _, driver, service, _ = env
    rec = run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    assert rec.state is OrderState.ACCEPTED
    run(driver.settle_auction({"005930": (59_500, 1_000_000)}, at(DAY, 15, 30), expire_buys=True))
    rec = ledger.get(rec.client_order_id)
    assert (rec.state, rec.filled_qty, rec.avg_price) == (OrderState.FILLED, 10, 59_500)
    assert run(service.reconcile(DAY, final=True)) == []

    clock.set(at(NEXT, 8, 40, 5))
    sell = run(service.submit(NEXT, "005930", Side.SELL, 10, OrderType.MARKET))
    run(driver.settle_auction({"005930": (60_100, 500_000)}, at(NEXT, 9, 0), expire_buys=False))
    assert ledger.get(sell.client_order_id).state is OrderState.FILLED
    assert ledger.positions() == {}
    assert ledger.cumulative_pnl(0.00015, 0.00215) == pytest.approx(601_000 * (1 - 0.00215) - 595_000 * 1.00015)


def test_limit_below_close_does_not_fill_and_expires(env):
    _, ledger, _, driver, service, _ = env
    rec = run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    run(driver.settle_auction({"005930": (60_100, 1_000_000)}, at(DAY, 15, 30), expire_buys=True))
    rec = ledger.get(rec.client_order_id)
    assert (rec.state, rec.filled_qty, rec.canceled_qty) == (OrderState.CANCELED, 0, 10)


def test_large_share_of_auction_fills_one_tick_worse(env):
    _, ledger, _, driver, service, _ = env
    rec = run(service.submit(DAY, "000100", Side.BUY, 60, OrderType.LIMIT, 10_500))
    run(driver.settle_auction({"000100": (10_000, 1_000)}, at(DAY, 15, 30), expire_buys=True))   # 내 주문이 거래량의 6%
    assert ledger.get(rec.client_order_id).avg_price == 10_010


def test_same_intent_is_sent_only_once(env):
    _, ledger, _, driver, service, _ = env
    first = run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    again = run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    assert first.client_order_id == again.client_order_id
    assert len(run(driver.orders(DAY))) == 1


@pytest.mark.parametrize("hhmmss, ok", [((15, 20, 4), False), ((15, 20, 5), True), ((15, 29, 30), True), ((15, 29, 31), False)])
def test_buy_only_inside_auction_window(env, hhmmss, ok):
    clock, _, _, _, service, _ = env
    clock.set(at(DAY, *hhmmss))
    rec = run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    assert (rec.state is OrderState.ACCEPTED) == ok
    if not ok:
        assert rec.state is OrderState.BLOCKED


def test_pretrade_blocks_oversized_fourth_and_market_buys(env):
    _, _, _, _, service, _ = env
    assert run(service.submit(DAY, "000001", Side.BUY, 12, OrderType.LIMIT, 60_000)).state is OrderState.BLOCKED   # 72만원 > 칸의 105%
    assert run(service.submit(DAY, "000002", Side.BUY, 1, OrderType.MARKET)).state is OrderState.BLOCKED
    for code in ("000003", "000004", "000005"):
        assert run(service.submit(DAY, code, Side.BUY, 10, OrderType.LIMIT, 60_000)).state is OrderState.ACCEPTED
    assert run(service.submit(DAY, "000006", Side.BUY, 10, OrderType.LIMIT, 60_000)).state is OrderState.BLOCKED


def test_kill_switch_blocks_buys_but_not_sells(env):
    clock, ledger, kill, driver, service, tmp_path = env
    run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    run(driver.settle_auction({"005930": (59_500, 1_000_000)}, at(DAY, 15, 30), expire_buys=True))
    (tmp_path / "KILL").write_text("")
    clock.set(at(NEXT, 15, 21))
    assert run(service.submit(NEXT, "000660", Side.BUY, 1, OrderType.LIMIT, 100_000)).state is OrderState.BLOCKED
    clock.set(at(NEXT, 8, 41))
    assert run(service.submit(NEXT, "005930", Side.SELL, 10, OrderType.MARKET)).state is OrderState.ACCEPTED


def test_reduce_cancels_only_the_excess(env):
    _, ledger, _, driver, service, _ = env
    rec = run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    assert run(service.reduce(rec.client_order_id, 4))
    rec = ledger.get(rec.client_order_id)
    assert (rec.state, rec.leaves, rec.canceled_qty) == (OrderState.ACCEPTED, 4, 6)
    run(driver.settle_auction({"005930": (59_500, 1_000_000)}, at(DAY, 15, 30), expire_buys=True))
    assert ledger.get(rec.client_order_id).filled_qty == 4


def test_timeout_is_resolved_by_query_before_any_resend(tmp_path):
    clock = FakeClock(at(DAY, 15, 20, 10))
    ledger, _, driver, service = flaky_service(tmp_path, clock)
    rec = run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    assert rec.state is OrderState.UNKNOWN
    run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    assert len(driver.placed) == 1                       # 접수 여부를 모르는 동안에는 다시 보내지 않는다

    driver.book = [BrokerOrder("0000000729", "005930", Side.BUY, 10, 0, 0.0, False)]
    run(service.resolve_unknown(DAY))
    rec = ledger.get(rec.client_order_id)
    assert (rec.state, rec.broker_order_id) == (OrderState.ACCEPTED, "0000000729")


def test_unknown_order_absent_at_broker_can_be_resent(tmp_path):
    clock = FakeClock(at(DAY, 15, 20, 10))
    ledger, _, driver, service = flaky_service(tmp_path, clock)
    rec = run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    run(service.resolve_unknown(DAY))
    assert ledger.get(rec.client_order_id).state is OrderState.INTENT
    driver.result = PlaceResult(PlaceStatus.ACCEPTED, broker_order_id="11", broker_org_no="06010")
    assert run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000)).state is OrderState.ACCEPTED
    assert len(driver.placed) == 2


def test_restart_between_send_and_response(tmp_path):
    """'보냈다'까지 기록하고 죽은 경우. 다시 뜬 프로세스는 조회로 확인하고, 접수돼 있으면 다시 보내지 않는다."""
    clock = FakeClock(at(DAY, 15, 20, 10))
    ledger, _, driver, service = flaky_service(tmp_path, clock)
    rec = run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    ledger._db.execute("UPDATE orders SET state = 'SENT' WHERE client_order_id = ?", (rec.client_order_id,))
    driver.book = [BrokerOrder("729", "005930", Side.BUY, 10, 0, 0.0, False)]
    run(service.recover(DAY))
    assert ledger.get(rec.client_order_id).state is OrderState.ACCEPTED
    run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    assert len(driver.placed) == 1


def test_fill_report_arriving_before_order_response(tmp_path):
    clock = FakeClock(at(DAY, 15, 20, 10))
    ledger, _, driver, service = flaky_service(tmp_path, clock)
    run(service.on_report(ExecutionReport(ReportKind.FILL, "0000000011", "005930", Side.BUY, 10, 59_900.0, at(DAY, 15, 30), "x1")))
    driver.result = PlaceResult(PlaceStatus.ACCEPTED, broker_order_id="11", broker_org_no="06010")
    rec = run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    assert ledger.get(rec.client_order_id).state is OrderState.FILLED


def test_reconcile_fills_in_missed_reports_and_flags_mismatch(tmp_path):
    clock = FakeClock(at(DAY, 15, 20, 10))
    ledger, kill, driver, service = flaky_service(tmp_path, clock)
    driver.result = PlaceResult(PlaceStatus.ACCEPTED, broker_order_id="11", broker_org_no="06010")
    rec = run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    run(service.on_report(ExecutionReport(ReportKind.FILL, "11", "005930", Side.BUY, 4, 59_000.0, at(DAY, 15, 30), "a")))
    run(service.on_report(ExecutionReport(ReportKind.FILL, "11", "005930", Side.BUY, 4, 59_000.0, at(DAY, 15, 30), "a")))   # 중복 통보
    assert ledger.get(rec.client_order_id).filled_qty == 4

    driver.book = [BrokerOrder("0000000011", "005930", Side.BUY, 10, 7, 59_300.0, False)]   # 3주 체결 통보가 빠졌다
    driver.held = {"005930": 7}
    assert run(service.reconcile(DAY, final=True)) == []
    rec = ledger.get(rec.client_order_id)
    assert (rec.state, rec.filled_qty, rec.canceled_qty) == (OrderState.CANCELED, 7, 3)
    assert rec.avg_price == pytest.approx(59_300.0)

    driver.held = {"005930": 5}                                                             # 브로커 보유가 원장보다 적다
    assert run(service.reconcile(DAY, final=True))
    assert kill.reason() is not None


def test_ledger_survives_restart(tmp_path):
    clock = FakeClock(at(DAY, 15, 20, 10))
    ledger, _, driver, service = flaky_service(tmp_path, clock)
    driver.result = PlaceResult(PlaceStatus.ACCEPTED, broker_order_id="11", broker_org_no="06010")
    rec = run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    ledger.close()
    reopened = Ledger(tmp_path / "l.db")
    assert reopened.get(rec.client_order_id).state is OrderState.ACCEPTED
    assert [t["event"] for t in reopened.transitions(rec.client_order_id)] == ["INTENT", "SEND", "ACK_ACCEPT"]


# ---- 부분 취소, 중복·역순 통보, 다시 보내기, 동시 실행 ----

def test_partially_canceled_order_stays_alive_through_reconcile(env):
    """일부만 취소한 주문을 대조가 '취소된 주문'으로 닫아 버리면, 남은 수량의 체결을 원장이 받지 못한다."""
    _, ledger, kill, driver, service, _ = env
    rec = run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    assert run(service.reduce(rec.client_order_id, 4))
    assert run(service.reconcile(DAY, final=False)) == []
    rec = ledger.get(rec.client_order_id)
    assert (rec.state, rec.leaves) == (OrderState.ACCEPTED, 4)
    run(driver.settle_auction({"005930": (59_500, 1_000_000)}, at(DAY, 15, 30), expire_buys=True))
    rec = ledger.get(rec.client_order_id)
    assert (rec.state, rec.filled_qty, rec.canceled_qty) == (OrderState.FILLED, 4, 6)
    assert run(service.reconcile(DAY, final=True)) == [] and kill.reason() is None


def test_reconcile_fills_in_a_missed_partial_cancel(tmp_path):
    clock = FakeClock(at(DAY, 15, 20, 10))
    ledger, kill, driver, service = flaky_service(tmp_path, clock)
    driver.result = PlaceResult(PlaceStatus.ACCEPTED, broker_order_id="11", broker_org_no="06010")
    rec = run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    driver.book = [BrokerOrder("11", "005930", Side.BUY, 10, 0, 0.0, canceled_qty=6)]   # 취소 통보가 빠졌다
    assert run(service.reconcile(DAY, final=False)) == []
    rec = ledger.get(rec.client_order_id)
    assert (rec.state, rec.canceled_qty, rec.leaves) == (OrderState.ACCEPTED, 6, 4)

    driver.book = [BrokerOrder("11", "005930", Side.BUY, 10, 4, 59_500.0, canceled_qty=6)]
    driver.held = {"005930": 4}
    assert run(service.reconcile(DAY, final=True)) == []
    assert ledger.get(rec.client_order_id).state is OrderState.FILLED and kill.reason() is None


def test_duplicate_cancel_report_is_applied_once(tmp_path):
    clock = FakeClock(at(DAY, 15, 20, 10))
    ledger, kill, driver, service = flaky_service(tmp_path, clock)
    driver.result = PlaceResult(PlaceStatus.ACCEPTED, broker_order_id="11", broker_org_no="06010")
    rec = run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    cancel = ExecutionReport(ReportKind.CANCELED, "11", "005930", Side.BUY, 3, 0.0, at(DAY, 15, 28, 31), "11:CANCELED:152831:3:0")
    run(service.on_report(cancel))
    run(service.on_report(cancel))
    assert ledger.get(rec.client_order_id).canceled_qty == 3
    run(service.on_report(ExecutionReport(ReportKind.FILL, "11", "005930", Side.BUY, 7, 59_900.0, at(DAY, 15, 30), "f1")))
    assert ledger.get(rec.client_order_id).state is OrderState.FILLED and kill.reason() is None


def test_request_that_never_left_can_be_sent_again(tmp_path):
    """인증 실패처럼 요청이 나가지 않은 경우를 '거부'로 굳히면 같은 날 그 주문을 다시 낼 길이 없다."""
    clock = FakeClock(at(DAY, 15, 20, 10))
    ledger, _, driver, service = flaky_service(tmp_path, clock)
    driver.result = PlaceResult(PlaceStatus.NOT_SENT, code="AUTH", message="토큰 발급 실패")
    rec = run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    assert rec.state is OrderState.INTENT
    driver.result = PlaceResult(PlaceStatus.ACCEPTED, broker_order_id="11", broker_org_no="06010")
    assert run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000)).state is OrderState.ACCEPTED
    assert [t["event"] for t in ledger.transitions(rec.client_order_id)] == ["INTENT", "SEND", "TIMEOUT", "NOT_FOUND", "SEND", "ACK_ACCEPT"]


def test_reports_out_of_order_do_not_trip_the_kill_switch(tmp_path):
    clock = FakeClock(at(DAY, 15, 20, 10))
    ledger, kill, driver, service = flaky_service(tmp_path, clock)
    driver.result = PlaceResult(PlaceStatus.ACCEPTED, broker_order_id="11", broker_org_no="06010")
    rec = run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    run(service.on_report(ExecutionReport(ReportKind.FILL, "11", "005930", Side.BUY, 10, 59_900.0, at(DAY, 15, 30), "f1")))
    run(service.on_report(ExecutionReport(ReportKind.ACCEPTED, "11", "005930", Side.BUY, 10, 0.0, at(DAY, 15, 20, 6), "a1")))   # 접수 통보가 늦게 옴
    assert ledger.get(rec.client_order_id).state is OrderState.FILLED and kill.reason() is None

    # 조회로 먼저 채운 체결의 통보가 뒤늦게 와도 두 번 세지 않고, 차단 스위치도 켜지 않는다
    driver.result = PlaceResult(PlaceStatus.ACCEPTED, broker_order_id="12", broker_org_no="06010")
    other = run(service.submit(DAY, "000660", Side.BUY, 5, OrderType.LIMIT, 100_000))
    driver.book = [BrokerOrder("11", "005930", Side.BUY, 10, 10, 59_900.0), BrokerOrder("12", "000660", Side.BUY, 5, 5, 99_000.0)]
    driver.held = {"005930": 10, "000660": 5}
    assert run(service.reconcile(DAY, final=True)) == []
    run(service.on_report(ExecutionReport(ReportKind.FILL, "12", "000660", Side.BUY, 5, 99_000.0, at(DAY, 15, 30), "late")))
    assert ledger.get(other.client_order_id).filled_qty == 5 and kill.reason() is None

    # 반대로, 종료된 주문에 원장이 모르는 체결이 오면 켠다
    run(service.on_report(ExecutionReport(ReportKind.FILL, "11", "005930", Side.BUY, 1, 59_900.0, at(DAY, 15, 30), "extra")))
    assert kill.reason() is not None


def test_two_processes_cannot_both_send_the_same_order(tmp_path):
    """두 프로세스가 같은 주문을 동시에 '보냄'으로 바꾸려 하면 한쪽만 성공한다."""
    from newslive.oms.types import EventType, InvalidTransition, OrderEvent, OrderRequest
    a, b = Ledger(tmp_path / "l.db"), Ledger(tmp_path / "l.db")
    req = OrderRequest("newscto-20261214-B-005930", "005930", Side.BUY, 10, OrderType.LIMIT, 60_000)
    now = at(DAY, 15, 20, 10)
    assert a.intent(req, DAY, now).state is OrderState.INTENT and b.intent(req, DAY, now).state is OrderState.INTENT
    a.transition(req.client_order_id, OrderEvent(EventType.SEND), now)
    with pytest.raises(InvalidTransition):
        b.transition(req.client_order_id, OrderEvent(EventType.SEND), now)
    assert [t["event"] for t in a.transitions(req.client_order_id)] == ["INTENT", "SEND"]


def test_order_found_by_query_keeps_what_cancel_needs(tmp_path):
    clock = FakeClock(at(DAY, 15, 20, 10))
    ledger, _, driver, service = flaky_service(tmp_path, clock)
    rec = run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))       # 응답 없음 → UNKNOWN
    driver.book = [BrokerOrder("729", "005930", Side.BUY, 10, 0, 0.0, org_no="06010")]
    run(service.resolve_unknown(DAY))
    rec = ledger.get(rec.client_order_id)
    assert (rec.broker_order_id, rec.broker_org_no) == ("729", "06010")   # 조직번호가 없으면 부분 취소를 낼 수 없다


def test_reconcile_rechecks_before_tripping_and_flags_unknown_holdings(tmp_path):
    clock = FakeClock(at(DAY, 15, 20, 10))
    ledger, kill, driver, service = flaky_service(tmp_path, clock)
    driver.result = PlaceResult(PlaceStatus.ACCEPTED, broker_order_id="11", broker_org_no="06010")
    rec = run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    run(service.on_report(ExecutionReport(ReportKind.FILL, "11", "005930", Side.BUY, 10, 59_900.0, at(DAY, 15, 30), "f1")))

    # 조회가 통보보다 한 박자 늦다: 첫 조회에는 체결이 없고 두 번째 조회에는 있다
    stale, fresh = [BrokerOrder("11", "005930", Side.BUY, 10, 0, 0.0)], [BrokerOrder("11", "005930", Side.BUY, 10, 10, 59_900.0)]
    answers = iter([stale, fresh])

    async def lagging(day):
        return next(answers)

    driver.orders, driver.held = lagging, {"005930": 10}
    assert run(service.reconcile(DAY, final=True)) == [] and kill.reason() is None

    # 오늘 주문한 종목을 브로커가 원장보다 많이 들고 있으면 원장이 모르는 체결이 있다는 뜻이다
    async def settled(day):
        return fresh

    driver.orders, driver.held = settled, {"005930": 13}
    assert any("브로커 보유 13주" in p for p in run(service.reconcile(DAY, final=True)))
    assert kill.reason() is not None


def test_sim_fill_rules_at_the_edges(env):
    clock, ledger, _, driver, service, _ = env
    # 한 호가 불리한 체결가가 한도 가격을 넘으면 체결되지 않는다(지정가보다 비싸게 사지 않는다)
    rec = run(service.submit(DAY, "000100", Side.BUY, 60, OrderType.LIMIT, 10_000))
    run(driver.settle_auction({"000100": (10_000, 1_000)}, at(DAY, 15, 30), expire_buys=True))
    assert ledger.get(rec.client_order_id).filled_qty == 0

    # 5,000원에서 한 호가 아래는 4,995원이다(5,000원 미만의 호가 단위는 5원)
    buy = run(service.submit(DAY, "000200", Side.BUY, 100, OrderType.LIMIT, 5_100))
    run(driver.settle_auction({"000200": (5_000, 1_000_000)}, at(DAY, 15, 30), expire_buys=True))
    assert ledger.get(buy.client_order_id).filled_qty == 100
    clock.set(at(NEXT, 8, 40, 5))
    sell = run(service.submit(NEXT, "000200", Side.SELL, 100, OrderType.MARKET))
    # 이미 매도를 걸어 둔 수량은 다시 팔 수 없다
    assert run(driver.place(sell.request)).status is PlaceStatus.REJECTED
    run(driver.settle_auction({"000200": (5_000, 1_000)}, at(NEXT, 9, 0), expire_buys=False))   # 내 주문이 거래량의 10%
    assert ledger.get(sell.client_order_id).avg_price == 4_995


def test_sim_orders_do_not_carry_over_to_the_next_day(env):
    clock, ledger, _, driver, service, _ = env
    run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    run(driver.settle_auction({"005930": (59_500, 1_000_000)}, at(DAY, 15, 30), expire_buys=True))
    clock.set(at(NEXT, 8, 40, 5))
    sell = run(service.submit(NEXT, "005930", Side.SELL, 10, OrderType.MARKET))
    run(driver.settle_auction({"005930": (60_000, 4)}, at(NEXT, 9, 0), expire_buys=False))   # 거래량이 4주뿐이라 4주만 체결
    assert ledger.get(sell.client_order_id).filled_qty == 4

    third = date(2026, 12, 16)
    run(driver.settle_auction({"005930": (61_000, 1_000_000)}, at(third, 9, 0), expire_buys=False))
    assert ledger.get(sell.client_order_id).filled_qty == 4            # 전날 남은 주문은 다음 날 체결되지 않는다
    assert run(driver.positions()) == {"005930": 6} and ledger.positions() == {"005930": 6}
