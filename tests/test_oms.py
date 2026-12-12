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
    run(driver.settle_auction({"005930": (59_500, 1_000_000)}, at(DAY, 15, 30), side=Side.BUY))
    rec = ledger.get(rec.client_order_id)
    assert (rec.state, rec.filled_qty, rec.avg_price) == (OrderState.FILLED, 10, 59_500)
    assert run(service.reconcile(DAY, final=True)) == []

    clock.set(at(NEXT, 8, 40, 5))
    sell = run(service.submit(NEXT, "005930", Side.SELL, 10, OrderType.MARKET))
    run(driver.settle_auction({"005930": (60_100, 500_000)}, at(NEXT, 9, 0), side=Side.SELL))
    assert ledger.get(sell.client_order_id).state is OrderState.FILLED
    assert ledger.positions() == {}
    assert ledger.cumulative_pnl(0.00015, 0.00215) == pytest.approx(601_000 * (1 - 0.00215) - 595_000 * 1.00015)


def test_limit_below_close_does_not_fill_and_expires(env):
    _, ledger, _, driver, service, _ = env
    rec = run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    run(driver.settle_auction({"005930": (60_100, 1_000_000)}, at(DAY, 15, 30), side=Side.BUY))
    rec = ledger.get(rec.client_order_id)
    assert (rec.state, rec.filled_qty, rec.canceled_qty) == (OrderState.CANCELED, 0, 10)


def test_large_share_of_auction_fills_one_tick_worse(env):
    _, ledger, _, driver, service, _ = env
    rec = run(service.submit(DAY, "000100", Side.BUY, 60, OrderType.LIMIT, 10_500))
    run(driver.settle_auction({"000100": (10_000, 1_000)}, at(DAY, 15, 30), side=Side.BUY))   # 내 주문이 거래량의 6%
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
    run(driver.settle_auction({"005930": (59_500, 1_000_000)}, at(DAY, 15, 30), side=Side.BUY))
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
    run(driver.settle_auction({"005930": (59_500, 1_000_000)}, at(DAY, 15, 30), side=Side.BUY))
    assert ledger.get(rec.client_order_id).filled_qty == 4


def test_timeout_is_resolved_by_query_before_any_resend(tmp_path):
    clock = FakeClock(at(DAY, 15, 20, 10))
    ledger, _, driver, service = flaky_service(tmp_path, clock)
    rec = run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    assert rec.state is OrderState.UNKNOWN
    run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    assert len(driver.placed) == 1                       # 접수 여부를 모르는 동안에는 다시 보내지 않는다

    driver.book = [BrokerOrder("0000000729", "005930", Side.BUY, 10, 0, 0.0)]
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
    driver.book = [BrokerOrder("729", "005930", Side.BUY, 10, 0, 0.0)]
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

    driver.book = [BrokerOrder("0000000011", "005930", Side.BUY, 10, 7, 59_300.0)]   # 3주 체결 통보가 빠졌다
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
    run(driver.settle_auction({"005930": (59_500, 1_000_000)}, at(DAY, 15, 30), side=Side.BUY))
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


def test_two_processes_cannot_both_send_the_same_order(tmp_path, monkeypatch):
    """두 프로세스가 같은 주문을 동시에 '보냄'으로 바꾸려 하면 한쪽만 성공한다.

    첫째가 원장을 읽고 아직 쓰기 전인 순간에 둘째를 끼워 넣는다. 읽기와 쓰기가 한 묶음이 아니면 둘 다 성공한다.
    """
    import threading

    from newslive.oms import state_machine
    from newslive.oms.types import EventType, InvalidTransition, OrderEvent, OrderRequest
    first = Ledger(tmp_path / "l.db")
    req = OrderRequest("newscto-20261214-B-005930", "005930", Side.BUY, 10, OrderType.LIMIT, 60_000)
    now = at(DAY, 15, 20, 10)
    first.intent(req, DAY, now)
    outcome, threads = [], []

    def second():
        other = Ledger(tmp_path / "l.db")
        try:
            other.transition(req.client_order_id, OrderEvent(EventType.SEND), now)
            outcome.append("sent")
        except InvalidTransition:
            outcome.append("refused")
        finally:
            other.close()

    real = state_machine.apply

    def apply_while_the_other_tries(status, event):
        if not threads:
            threads.append(threading.Thread(target=second))
            threads[0].start()
            threads[0].join(timeout=0.3)   # 쓰기 잠금이 있으면 둘째는 여기서 기다린다
        return real(status, event)

    monkeypatch.setattr(state_machine, "apply", apply_while_the_other_tries)
    first.transition(req.client_order_id, OrderEvent(EventType.SEND), now)
    threads[0].join()
    assert outcome == ["refused"]
    assert [t["event"] for t in first.transitions(req.client_order_id)] == ["INTENT", "SEND"]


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
    run(driver.settle_auction({"000100": (10_000, 1_000)}, at(DAY, 15, 30), side=Side.BUY))
    assert ledger.get(rec.client_order_id).filled_qty == 0

    # 5,000원에서 한 호가 아래는 4,995원이다(5,000원 미만의 호가 단위는 5원)
    buy = run(service.submit(DAY, "000200", Side.BUY, 100, OrderType.LIMIT, 5_100))
    run(driver.settle_auction({"000200": (5_000, 1_000_000)}, at(DAY, 15, 30), side=Side.BUY))
    assert ledger.get(buy.client_order_id).filled_qty == 100
    clock.set(at(NEXT, 8, 40, 5))
    sell = run(service.submit(NEXT, "000200", Side.SELL, 100, OrderType.MARKET))
    # 이미 매도를 걸어 둔 수량은 다시 팔 수 없다
    assert run(driver.place(sell.request)).status is PlaceStatus.REJECTED
    run(driver.settle_auction({"000200": (5_000, 1_000)}, at(NEXT, 9, 0), side=Side.SELL))   # 내 주문이 거래량의 10%
    assert ledger.get(sell.client_order_id).avg_price == 4_995


def test_sim_orders_do_not_carry_over_to_the_next_day(env):
    clock, ledger, _, driver, service, _ = env
    run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    run(driver.settle_auction({"005930": (59_500, 1_000_000)}, at(DAY, 15, 30), side=Side.BUY))
    clock.set(at(NEXT, 8, 40, 5))
    sell = run(service.submit(NEXT, "005930", Side.SELL, 10, OrderType.MARKET))
    run(driver.settle_auction({"005930": (60_000, 4)}, at(NEXT, 9, 0), side=Side.SELL))   # 거래량이 4주뿐이라 4주만 체결
    assert ledger.get(sell.client_order_id).filled_qty == 4

    third = date(2026, 12, 16)
    run(driver.settle_auction({"005930": (61_000, 1_000_000)}, at(third, 9, 0), side=Side.SELL))
    assert ledger.get(sell.client_order_id).filled_qty == 4            # 전날 남은 주문은 다음 날 체결되지 않는다
    assert run(driver.positions()) == {"005930": 6} and ledger.positions() == {"005930": 6}


# ---- 통보와 조회가 서로 다른 순서로 같은 일을 알려 줄 때 ----

def accepted(service, driver, code="005930", qty=10, oid="11", price=60_000):
    driver.result = PlaceResult(PlaceStatus.ACCEPTED, broker_order_id=oid, broker_org_no="06010")
    return run(service.submit(DAY, code, Side.BUY, qty, OrderType.LIMIT, price))


def fill(oid, code, qty, price, exec_id, side=Side.BUY):
    return ExecutionReport(ReportKind.FILL, oid, code, side, qty, price, at(DAY, 15, 30), exec_id)


def test_final_reconcile_waits_for_the_broker_views_to_agree_before_expiring(tmp_path):
    clock = FakeClock(at(DAY, 15, 20, 10))
    ledger, kill, driver, service = flaky_service(tmp_path, clock)
    rec = accepted(service, driver)
    clock.set(at(DAY, 15, 30, 40))
    # 잔고에는 체결이 반영됐는데 주문 조회에는 아직이다. 2초 뒤의 조회에는 반영돼 있다
    answers = iter([[BrokerOrder("11", "005930", Side.BUY, 10, 0, 0.0)], [BrokerOrder("11", "005930", Side.BUY, 10, 10, 59_900.0)]])

    async def lagging(day):
        return next(answers)

    driver.orders, driver.held = lagging, {"005930": 10}
    assert run(service.reconcile(DAY, final=True)) == []
    rec = ledger.get(rec.client_order_id)
    assert (rec.state, rec.filled_qty) == (OrderState.FILLED, 10) and kill.reason() is None
    assert clock.now() == at(DAY, 15, 30, 42)   # 한 번 더 보기 전에 기다렸다


def test_final_reconcile_does_not_expire_an_order_it_cannot_explain(tmp_path):
    clock = FakeClock(at(DAY, 15, 20, 10))
    ledger, kill, driver, service = flaky_service(tmp_path, clock)
    rec = accepted(service, driver)
    driver.book, driver.held = [BrokerOrder("11", "005930", Side.BUY, 10, 0, 0.0)], {"005930": 10}   # 끝내 어긋난 채다
    assert run(service.reconcile(DAY, final=True))
    # 소멸시키지 않는다. 소멸시키면 뒤늦게 조회에 나타난 체결을 받을 수 없게 된다
    assert ledger.get(rec.client_order_id).state is OrderState.ACCEPTED and kill.reason() is not None

    driver.book = [BrokerOrder("11", "005930", Side.BUY, 10, 10, 59_900.0)]
    assert run(service.reconcile(DAY, final=True)) == []
    assert ledger.get(rec.client_order_id).state is OrderState.FILLED and ledger.positions() == {"005930": 10}


def test_fill_whose_price_is_unknown_is_retried_then_flagged(tmp_path):
    clock = FakeClock(at(DAY, 15, 20, 10))
    ledger, kill, driver, service = flaky_service(tmp_path, clock)
    rec = accepted(service, driver)
    # 처음에는 평균가가 비어 있고 다시 보면 채워져 있다. 0원짜리 체결을 적지 않는다
    answers = iter([[BrokerOrder("11", "005930", Side.BUY, 10, 10, 0.0)], [BrokerOrder("11", "005930", Side.BUY, 10, 10, 59_900.0)]])

    async def filling_in(day):
        return next(answers)

    driver.orders, driver.held = filling_in, {"005930": 10}
    assert run(service.reconcile(DAY, final=False)) == []
    assert ledger.get(rec.client_order_id).avg_price == pytest.approx(59_900.0) and kill.reason() is None

    # 끝내 값을 모르면: 수량은 반영해 팔 수 있게 하고(값은 한도 가격), 사람이 보도록 멈춘다
    ledger, kill, driver, service = flaky_service(tmp_path / "b", clock)
    rec = accepted(service, driver)
    driver.book, driver.held = [BrokerOrder("11", "005930", Side.BUY, 10, 10, 0.0)], {"005930": 10}
    assert any("체결가" in p for p in run(service.reconcile(DAY, final=False)))
    rec = ledger.get(rec.client_order_id)
    assert (rec.filled_qty, rec.avg_price) == (10, 60_000) and kill.reason() is not None


def test_fill_report_arriving_after_the_query_counted_it_is_not_counted_again(tmp_path):
    clock = FakeClock(at(DAY, 15, 20, 10))
    ledger, kill, driver, service = flaky_service(tmp_path, clock)
    rec = accepted(service, driver)
    driver.book, driver.held = [BrokerOrder("11", "005930", Side.BUY, 10, 4, 59_000.0)], {"005930": 4}
    assert run(service.reconcile(DAY, final=False)) == []            # 조회가 4주 체결을 먼저 알려 줬다
    run(service.on_report(fill("11", "005930", 4, 59_000.0, "ws1")))   # 그 4주의 통보가 뒤늦게 왔다
    assert ledger.get(rec.client_order_id).filled_qty == 4
    run(service.on_report(fill("11", "005930", 4, 59_000.0, "ws1")))   # 같은 통보가 또 왔다
    run(service.on_report(fill("11", "005930", 6, 59_500.0, "ws2")))   # 나머지 6주
    rec = ledger.get(rec.client_order_id)
    assert (rec.state, rec.filled_qty, rec.fill_value) == (OrderState.FILLED, 10, 4 * 59_000 + 6 * 59_500)
    assert kill.reason() is None


def test_cancel_report_arriving_after_the_query_counted_it_is_not_counted_again(tmp_path):
    clock = FakeClock(at(DAY, 15, 20, 10))
    ledger, kill, driver, service = flaky_service(tmp_path, clock)
    rec = accepted(service, driver)
    driver.book = [BrokerOrder("11", "005930", Side.BUY, 10, 0, 0.0, 3)]
    assert run(service.reconcile(DAY, final=False)) == []            # 조회가 3주 취소를 먼저 알려 줬다
    cancel = ExecutionReport(ReportKind.CANCELED, "11", "005930", Side.BUY, 3, 0.0, at(DAY, 15, 28, 31), "c1")
    run(service.on_report(cancel))
    assert ledger.get(rec.client_order_id).leaves == 7                 # 두 번 줄이지 않는다
    run(service.on_report(fill("11", "005930", 7, 59_900.0, "f1")))
    assert ledger.get(rec.client_order_id).state is OrderState.FILLED

    # 장이 끝나 소멸 처리한 주문의 취소 통보가 뒤늦게 와도 불일치가 아니다
    other = accepted(service, driver, "000660", 5, "12", 100_000)
    clock.set(at(DAY, 15, 30, 40))
    driver.book = [BrokerOrder("11", "005930", Side.BUY, 10, 7, 59_900.0, 3), BrokerOrder("12", "000660", Side.BUY, 5, 0, 0.0)]
    driver.held = {"005930": 7}
    assert run(service.reconcile(DAY, final=True)) == []
    assert ledger.get(other.client_order_id).state is OrderState.CANCELED
    run(service.on_report(ExecutionReport(ReportKind.CANCELED, "12", "000660", Side.BUY, 5, 0.0, at(DAY, 15, 30, 41), "c2")))
    assert kill.reason() is None


def test_holding_from_a_fill_missed_yesterday_is_flagged_today(tmp_path):
    clock = FakeClock(at(DAY, 15, 20, 10))
    ledger, kill, driver, service = flaky_service(tmp_path, clock)
    rec = accepted(service, driver)
    clock.set(at(DAY, 15, 30, 40))
    driver.book = [BrokerOrder("11", "005930", Side.BUY, 10, 0, 0.0)]   # 조회 전체가 늦어 체결이 보이지 않았다
    assert run(service.reconcile(DAY, final=True)) == []
    assert ledger.get(rec.client_order_id).state is OrderState.CANCELED and ledger.positions() == {}

    clock.set(at(NEXT, 8, 20))
    driver.book, driver.held = [], {"005930": 10}                        # 다음 날 계좌에는 10주가 있다
    assert any("브로커 보유 10주" in p for p in run(service.reconcile(NEXT, final=False)))
    assert kill.reason() is not None


def test_second_sell_cannot_reuse_shares_already_on_offer(tmp_path):
    clock = FakeClock(at(DAY, 15, 20, 10))
    ledger, _, driver, service = flaky_service(tmp_path, clock)
    accepted(service, driver)
    run(service.on_report(fill("11", "005930", 10, 59_900.0, "f1")))
    clock.set(at(NEXT, 8, 40, 10))
    driver.result = PlaceResult(PlaceStatus.ACCEPTED, broker_order_id="21", broker_org_no="06010")
    assert run(service.submit(NEXT, "005930", Side.SELL, 10, OrderType.MARKET)).state is OrderState.ACCEPTED
    again = run(service.submit(NEXT, "005930", Side.SELL, 10, OrderType.MARKET, attempt=2))
    assert again.state is OrderState.BLOCKED and len(driver.placed) == 2   # 매수 한 건, 매도 한 건만 나갔다


def test_dead_broker_orders_are_neither_matched_nor_flagged(tmp_path):
    clock = FakeClock(at(DAY, 15, 20, 10))
    ledger, kill, driver, service = flaky_service(tmp_path, clock)
    rec = run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))     # 응답 없음
    driver.book = [BrokerOrder("9", "005930", Side.BUY, 10, 0, 0.0, 10)]                # 한 주도 체결되지 않고 전량 거부된 주문
    assert run(service.reconcile(DAY, final=False)) == [] and kill.reason() is None
    assert ledger.get(rec.client_order_id).state is OrderState.INTENT                   # 죽은 주문에 이어 붙이지 않는다. 다시 보낼 수 있다


def test_reject_notice_for_an_accepted_order_is_left_to_the_query(tmp_path):
    clock = FakeClock(at(DAY, 15, 20, 10))
    ledger, kill, driver, service = flaky_service(tmp_path, clock)
    rec = accepted(service, driver)
    run(service.on_report(ExecutionReport(ReportKind.REJECTED, "11", "005930", Side.BUY, 10, 0.0, at(DAY, 15, 20, 12), "r1")))
    assert ledger.get(rec.client_order_id).state is OrderState.ACCEPTED and kill.reason() is None
    driver.book = [BrokerOrder("11", "005930", Side.BUY, 10, 0, 0.0, 10)]
    assert run(service.reconcile(DAY, final=False)) == []
    assert ledger.get(rec.client_order_id).state is OrderState.CANCELED


def test_sim_settles_an_auction_once_and_only_for_orders_placed_in_time(env):
    clock, ledger, _, driver, service, _ = env
    run(service.submit(DAY, "005930", Side.BUY, 10, OrderType.LIMIT, 60_000))
    run(service.submit(DAY, "000200", Side.BUY, 100, OrderType.LIMIT, 5_100))
    run(driver.settle_auction({"005930": (59_500, 1_000_000), "000200": (5_000, 1_000_000)}, at(DAY, 15, 30), side=Side.BUY))
    opens, nine = {"005930": (60_000, 4), "000200": (5_000, 1_000_000)}, at(NEXT, 9, 0)

    clock.set(at(NEXT, 8, 40, 10))
    early = run(service.submit(NEXT, "005930", Side.SELL, 10, OrderType.MARKET))
    clock.set(at(NEXT, 9, 5))
    late = run(service.submit(NEXT, "000200", Side.SELL, 100, OrderType.MARKET))        # 시가 단일가가 끝난 뒤에 낸 주문
    run(driver.settle_auction(opens, at(NEXT, 9, 5), side=Side.SELL, auction_at=nine))
    assert ledger.get(early.client_order_id).filled_qty == 4 and ledger.get(late.client_order_id).filled_qty == 0

    run(driver.settle_auction(opens, at(NEXT, 9, 6), side=Side.SELL, auction_at=nine))   # 다시 실행돼 같은 단일가를 또 부른 경우
    assert ledger.get(early.client_order_id).filled_qty == 4
    run(service.reduce(early.client_order_id, 0))
    clock.set(at(NEXT, 9, 15))
    again = run(service.submit(NEXT, "005930", Side.SELL, 6, OrderType.MARKET, attempt=2))
    run(driver.settle_auction(opens, at(NEXT, 9, 16), side=Side.SELL, auction_at=nine))
    # 그날의 종가 단일가도 매도 주문을 체결시키지 않는다
    run(driver.settle_auction({"005930": (60_500, 1_000_000)}, at(NEXT, 15, 30), side=Side.BUY))
    assert ledger.get(again.client_order_id).filled_qty == 0 and ledger.positions() == {"005930": 6, "000200": 100}
