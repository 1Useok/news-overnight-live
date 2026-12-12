"""하루 순서 시험: 종가 실행과 다음 날 시가 실행을 가짜 시계와 대본 시세로 끝까지 돌린다.

정상 경로 하나와, 운용 중에 실제로 일어날 수 있는 일(중간에 죽음, 시세 조회 실패, 시계 어긋남, 휴장일,
시가가 늦게 정해짐, 기록 변조)을 하나씩 넣어 본다.
"""
from __future__ import annotations

import asyncio
import copy
import json
from dataclasses import replace
from datetime import date, timedelta

import pytest

from newslive import demo
from newslive.clock import FakeClock, at
from newslive.config import Settings
from newslive.oms.types import OrderState, Side
from newslive.session.close import run_close
from newslive.session.open import run_open

SCRIPT = json.loads(demo.SCRIPT.read_text(encoding="utf-8"))
DAY, NEXT = date.fromisoformat(SCRIPT["day"]), date.fromisoformat(SCRIPT["next_day"])


def run(coro):
    return asyncio.run(coro)


def start(root, when, script=SCRIPT, settings=None):
    """새 프로세스가 뜬 것처럼 부품을 처음부터 다시 만든다. 이어받는 것은 root 아래 파일뿐이다."""
    rt = demo.build(script, root, FakeClock(when), settings)
    run(rt.driver.subscribe_reports(rt.service.on_report))
    return rt


def buys(rt, day=DAY):
    return {o.code: o for o in rt.ledger.orders(day) if o.side is Side.BUY}


def test_full_cycle(tmp_path):
    rt = start(tmp_path, at(DAY, 14, 55))
    run(run_close(rt, DAY))
    d = rt.journal.read(DAY, "decision")
    reasons = {c["code"]: c["reason"] for c in d["candidates"]}
    assert [p["code"] for p in d["plans"]] == ["900010", "900020", "900030"]
    assert reasons["900050"] == "RET_OUT_OF_BAND" and reasons["900060"] == "LIMIT_UP"
    assert reasons["900070"] == "BIG_CAP_DOWN_DAY" and reasons["900080"] == "NO_SCORE" and reasons["900090"] == "FLAGGED"
    assert d["no_trade_reasons"] == []

    orders = buys(rt)
    assert orders["900010"].state is OrderState.FILLED and orders["900010"].filled_qty == 61
    # 예상 체결 1,200주의 10%인 120주까지만 남기고 취소했고, 체결 금액이 단일가 거래대금의 5%를 넘어 한 호가 불리하게 체결됐다
    assert orders["900020"].filled_qty == 120 and orders["900020"].canceled_qty == 35 and orders["900020"].avg_price == 4175
    # 종가(22,000)가 한도 가격(21,850)보다 높아 체결되지 않았다
    assert orders["900030"].filled_qty == 0 and orders["900030"].state is OrderState.CANCELED
    r = rt.journal.read(DAY, "result")
    assert r["reconcile_problems"] == [] and [b["missed_by_limit"] for b in r["buys"]] == [False, False, True]
    assert rt.kill.reason() is None
    rt.ledger.close()

    rt = start(tmp_path, at(NEXT, 8, 20))
    run(run_open(rt, NEXT))
    assert rt.ledger.positions() == {}
    r = rt.journal.read(DAY, "result")
    assert {x["code"]: x["qty"] for x in r["sells"]} == {"900010": 61, "900020": 120}
    assert r["pnl_net"] == sum(x["pnl_net"] for x in r["sells"])
    assert len(r["paper"]) == 3 and r["paper_ret_bp"] is not None
    assert rt.journal.verify_chain() == []
    index = (rt.journal.dir / "index.csv").read_text(encoding="utf-8").splitlines()
    assert len(index) == 2 and index[1].startswith(DAY.isoformat())

    # 같은 아침에 한 번 더 실행해도 다시 팔 것이 없다
    assert run(run_open(start(tmp_path, at(NEXT, 9, 5)), NEXT)) == {"skipped": "팔 것이 없다", "account_mismatch": []}


class Crash(BaseException):
    """프로세스가 죽는 것을 흉내 낸다. 일반 예외 처리에 잡히지 않는다."""


def test_restart_after_orders_does_not_resend(tmp_path):
    rt = start(tmp_path, at(DAY, 14, 55))

    async def die(code):
        raise Crash

    rt.market.auction = die   # 주문을 보낸 직후, 단일가를 지켜보는 중에 죽는다
    with pytest.raises(Crash):
        run(run_close(rt, DAY))
    sent = {c: o.broker_order_id for c, o in buys(rt).items()}
    first = rt.journal.read(DAY, "decision")
    assert len(sent) == 3 and all(sent.values())
    rt.ledger.close()

    rt = start(tmp_path, at(DAY, 15, 24))
    run(run_close(rt, DAY))
    assert {c: o.broker_order_id for c, o in buys(rt).items()} == sent    # 같은 주문이 그대로 있고 새 주문은 없다
    assert len(run(rt.driver.orders(DAY))) == 3
    assert rt.journal.read(DAY, "decision") == first                       # 결정은 다시 내리지 않는다
    assert buys(rt)["900010"].state is OrderState.FILLED


def test_restart_between_ledger_write_and_broker_response(tmp_path):
    rt = start(tmp_path, at(DAY, 14, 55))
    real_place = rt.driver.place

    async def die_after_send(req):
        await real_place(req)   # 브로커에는 도착했지만 응답을 받기 전에 죽는다
        raise Crash

    rt.driver.place = die_after_send
    with pytest.raises(Crash):
        run(run_close(rt, DAY))
    assert buys(rt)["900010"].state is OrderState.SENT
    rt.ledger.close()

    rt = start(tmp_path, at(DAY, 15, 21))
    run(run_close(rt, DAY))
    # 응답을 못 받은 주문은 브로커 조회로 찾아 이어 붙인다. 다시 보내지 않는다
    assert len(run(rt.driver.orders(DAY))) == 3
    assert buys(rt)["900010"].state is OrderState.FILLED and buys(rt)["900010"].filled_qty == 61


@pytest.mark.parametrize("setup, expected", [
    (lambda rt: (rt.settings.root / "KILL").write_text("stop"), "차단 스위치"),
    (lambda rt: rt.market.fail.add("kospi"), "시세 조회 실패"),
    (lambda rt: rt.market.fail.add("server_time"), "서버 시각 조회 실패"),
    (lambda rt: rt.market.fail.add("is_trading_day"), "거래일 여부"),
])
def test_no_buy_when_in_doubt(tmp_path, setup, expected):
    rt = start(tmp_path, at(DAY, 14, 55))
    setup(rt)
    run(run_close(rt, DAY))
    d = rt.journal.read(DAY, "decision")
    assert any(expected in reason for reason in d["no_trade_reasons"])
    assert buys(rt) == {} and run(rt.driver.orders(DAY)) == []   # 원장에도 브로커에도 주문이 없다


def test_no_buy_on_clock_skew(tmp_path):
    rt = start(tmp_path, at(DAY, 14, 55))
    real = rt.market.server_time

    async def skewed():
        return await real() + timedelta(seconds=5)

    rt.market.server_time = skewed
    run(run_close(rt, DAY))
    assert any("시계" in r for r in rt.journal.read(DAY, "decision")["no_trade_reasons"]) and buys(rt) == {}


def test_no_buy_on_special_session_day_or_bad_collection(tmp_path):
    rt = start(tmp_path / "a", at(DAY, 14, 55), settings=replace(Settings(), no_entry_days=frozenset({DAY})))
    run(run_close(rt, DAY))
    assert buys(rt) == {} and rt.journal.read(DAY, "decision")["plans"]   # 무엇을 샀을지는 기록에 남는다

    rt = start(tmp_path / "b", at(DAY, 14, 55))

    async def broken(day, now):
        raise RuntimeError("형태소 분석기 오류")

    rt.signal = broken
    run(run_close(rt, DAY))
    assert any("신호 계산 실패" in r for r in rt.journal.read(DAY, "decision")["no_trade_reasons"]) and buys(rt) == {}


def test_holiday_does_nothing(tmp_path):
    holiday = DAY - timedelta(days=3)   # 대본에 없는 평일
    rt = start(tmp_path, at(holiday, 14, 55))
    assert run(run_close(rt, holiday)) == {"skipped": "휴장일"}
    assert rt.journal.read(holiday, "decision") is None


def test_late_start_still_decides_once(tmp_path):
    # 15:25에 처음 실행돼도 단일가 시간에는 현재가가 움직이지 않으므로 같은 결정이 나온다
    rt = start(tmp_path, at(DAY, 15, 25))
    run(run_close(rt, DAY))
    assert sorted(buys(rt)) == ["900010", "900020", "900030"]

    # 매수 시간 창이 지난 뒤에 처음 실행되면 결정만 기록하고 주문은 내지 않는다
    rt = start(tmp_path / "late", at(DAY, 15, 29, 45))
    run(run_close(rt, DAY))
    d = rt.journal.read(DAY, "decision")
    assert buys(rt) == {} and any("시간 창" in r for r in d["no_trade_reasons"])
    assert d["candidates"] == [] and d["plans"] == []   # 늦은 시각의 시세로는 고르지 않는다


def test_delayed_open_and_unsold_position(tmp_path):
    script = copy.deepcopy(SCRIPT)
    script["quotes"]["900010"]["open_at"] = "09:03"   # 시가가 3분 늦게 정해진다
    script["quotes"]["900020"]["open"] = None          # 끝내 시가가 정해지지 않는다(거래정지 등)
    run(run_close(start(tmp_path, at(DAY, 14, 55), script), DAY))

    rt = start(tmp_path, at(NEXT, 8, 20), script)
    out = run(run_open(rt, NEXT))
    assert rt.ledger.positions() == {"900020": 120}
    assert any("900020" in note for note in out["sell_notes"])
    sells = {o.code: o for o in rt.ledger.orders(NEXT)}
    assert sells["900010"].state is OrderState.FILLED and sells["900020"].state is OrderState.CANCELED

    # 팔지 못한 보유분이 있으면 그날은 새로 사지 않는다
    script["day"], script["next_day"] = NEXT.isoformat(), (NEXT + timedelta(days=1)).isoformat()
    rt = start(tmp_path, at(NEXT, 14, 55), script)
    run(run_close(rt, NEXT))
    assert any("보유분" in r for r in rt.journal.read(NEXT, "decision")["no_trade_reasons"]) and buys(rt, NEXT) == {}


def test_journal_chain_detects_edit(tmp_path):
    script = copy.deepcopy(SCRIPT)
    run(run_close(start(tmp_path, at(DAY, 14, 55), script), DAY))
    run(run_open(start(tmp_path, at(NEXT, 8, 20), script), NEXT))
    script["day"], script["next_day"] = NEXT.isoformat(), (NEXT + timedelta(days=1)).isoformat()
    rt = start(tmp_path, at(NEXT, 14, 55), script)
    run(run_close(rt, NEXT))
    assert rt.journal.verify_chain() == []
    assert rt.journal.read(NEXT, "decision")["prev_hash"] == rt.journal.read(DAY, "decision")["hash"]

    path = rt.journal.dir / DAY.isoformat() / "decision.json"
    body = json.loads(path.read_text(encoding="utf-8"))
    body["plans"][0]["code"] = "900040"   # 지난 선정을 나중에 고친다
    path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    assert rt.journal.verify_chain() == [DAY.isoformat()]


# ---- 주문이 살아 있는 동안의 재시작, 매도 실패, 기록 누락 ----

def sells(rt, day=NEXT):
    return [o for o in rt.ledger.orders(day) if o.side is Side.SELL]


def shifted(script, day):
    """같은 대본을 하루 뒤로 옮긴다(둘째 날의 종가 실행과 셋째 날의 시가 실행용)."""
    out = copy.deepcopy(script)
    out["day"], out["next_day"] = day.isoformat(), (day + timedelta(days=1)).isoformat()
    return out


def test_restart_after_partial_cancel_keeps_the_rest_of_the_order(tmp_path):
    """참여율 상한으로 일부를 취소한 뒤 죽었다가 15:30 전에 다시 뜬다. 남은 120주는 체결되고 다음 날 팔려야 한다."""
    rt = start(tmp_path, at(DAY, 14, 55))
    real = rt.market.closes

    async def die_at_pre_close(codes):
        raise Crash

    rt.market.closes = die_at_pre_close   # 15:28:30의 부분 취소까지 마치고 15:29:50에 죽는다
    with pytest.raises(Crash):
        run(run_close(rt, DAY))
    assert (buys(rt)["900020"].state, buys(rt)["900020"].leaves) == (OrderState.ACCEPTED, 120)
    rt.ledger.close()

    rt = start(tmp_path, at(DAY, 15, 29, 52))
    run(run_close(rt, DAY))
    order = buys(rt)["900020"]
    assert (order.state, order.filled_qty, order.canceled_qty) == (OrderState.FILLED, 120, 35)
    assert rt.kill.reason() is None and rt.ledger.positions() == {"900010": 61, "900020": 120}
    cut = {b["code"]: b["cut_to"] for b in rt.journal.read(DAY, "result")["buys"]}
    assert cut == {"900010": None, "900020": 120, "900030": None}   # 줄인 것은 죽기 전의 실행이다. 그래도 기록에 남는다
    rt.ledger.close()

    rt = start(tmp_path, at(NEXT, 8, 20))
    run(run_open(rt, NEXT))
    assert rt.ledger.positions() == {} and run(rt.driver.positions()) == {}


def test_sell_with_no_response_is_checked_and_sent_again_before_the_open(tmp_path):
    from newslive.oms.types import PlaceResult, PlaceStatus
    run(run_close(start(tmp_path, at(DAY, 14, 55)), DAY))
    rt = start(tmp_path, at(NEXT, 8, 20))
    real, calls = rt.driver.place, []

    async def lossy(req):
        calls.append(req.code)
        if calls.count(req.code) == 1 and req.code == "900010":
            return PlaceResult(PlaceStatus.TIMEOUT, message="응답 없음")   # 요청이 브로커에 닿지 않았다
        return await real(req)

    rt.driver.place = lossy
    out = run(run_open(rt, NEXT))
    assert calls.count("900010") == 2 and rt.ledger.positions() == {} and out["unsold"] == {}
    assert all(o.state is OrderState.FILLED for o in sells(rt))
    assert len(run(rt.driver.orders(NEXT))) == 2   # 브로커에는 종목당 주문이 하나씩만 있다


def test_sell_that_reached_the_broker_is_not_sent_twice(tmp_path):
    run(run_close(start(tmp_path, at(DAY, 14, 55)), DAY))
    rt = start(tmp_path, at(NEXT, 8, 20))
    real = rt.driver.place
    from newslive.oms.types import PlaceResult, PlaceStatus

    calls = []

    async def answer_lost(req):
        calls.append(req.code)
        await real(req)   # 접수는 됐는데 응답을 받지 못했다
        return PlaceResult(PlaceStatus.TIMEOUT, message="응답 없음")

    rt.driver.place = answer_lost
    run(run_open(rt, NEXT))
    assert sorted(calls) == ["900010", "900020"]   # 종목당 한 번만 보냈다
    assert len(run(rt.driver.orders(NEXT))) == 2 and rt.ledger.positions() == {}


def test_rejected_sell_is_retried_when_open_is_run_again(tmp_path):
    from newslive.oms.types import PlaceResult, PlaceStatus
    run(run_close(start(tmp_path, at(DAY, 14, 55)), DAY))
    rt = start(tmp_path, at(NEXT, 8, 20))

    async def refuse(req):
        return PlaceResult(PlaceStatus.REJECTED, code="X", message="일시 장애")

    rt.driver.place = refuse
    out = run(run_open(rt, NEXT, replace_times(give_up=(8, 45))))
    assert out["unsold"] == {"900010": 61, "900020": 120} and any("거부" in n for n in out["sell_notes"])
    assert rt.journal.read(DAY, "result")["pnl_net"] is None   # 팔지 못했으면 손익은 0이 아니라 '없음'
    rt.ledger.close()

    rt = start(tmp_path, at(NEXT, 8, 50))   # 08:50에 사람이 다시 실행한다
    out = run(run_open(rt, NEXT))
    assert rt.ledger.positions() == {} and out["unsold"] == {}
    states = sorted((o.client_order_id[-8:], o.state.value) for o in sells(rt))
    assert states == [("900010-2", "FILLED"), ("900020-2", "FILLED"), ("S-900010", "REJECTED"), ("S-900020", "REJECTED")]
    assert rt.journal.read(DAY, "result")["pnl_net"] is not None


def replace_times(give_up):
    from datetime import time

    from newslive.session.open import OpenTimes
    return OpenTimes(first_check=time(*give_up), give_up=time(*give_up))


def test_open_restarted_after_the_fills_still_records_them(tmp_path):
    run(run_close(start(tmp_path, at(DAY, 14, 55)), DAY))
    rt = start(tmp_path, at(NEXT, 8, 20))
    real = rt.journal.write_result

    def die(day, payload):
        raise Crash

    rt.journal.write_result = die   # 체결은 원장에 들어갔고, 기록을 쓰기 직전에 죽는다
    with pytest.raises(Crash):
        run(run_open(rt, NEXT))
    assert rt.ledger.positions() == {} and "sells" not in rt.journal.read(DAY, "result")
    rt.ledger.close()

    rt = start(tmp_path, at(NEXT, 9, 2))
    run(run_open(rt, NEXT))
    r = rt.journal.read(DAY, "result")
    assert {x["code"]: x["qty"] for x in r["sells"]} == {"900010": 61, "900020": 120}
    assert r["pnl_net"] == sum(x["pnl_net"] for x in r["sells"]) and r["paper_ret_bp"] is not None
    assert len(run(rt.driver.orders(NEXT))) == 2


def test_sells_spread_over_two_days_are_all_kept(tmp_path):
    script = copy.deepcopy(SCRIPT)
    script["quotes"]["900020"]["open"] = None   # 둘째 날에는 시가가 정해지지 않는다
    run(run_close(start(tmp_path, at(DAY, 14, 55), script), DAY))
    run(run_open(start(tmp_path, at(NEXT, 8, 20), script), NEXT))
    first = Journal_read(tmp_path, DAY)
    assert {x["code"]: x["qty"] for x in first["sells"]} == {"900010": 61, "900020": 0}

    third = NEXT + timedelta(days=1)
    rt = start(tmp_path, at(third, 8, 20), shifted(SCRIPT, NEXT))   # 셋째 날에는 시가가 정해진다
    run(run_open(rt, third))
    r = rt.journal.read(DAY, "result")
    rows = [(x["code"], x["sell_date"], x["qty"]) for x in r["sells"]]
    assert rows == [("900010", NEXT.isoformat(), 61), ("900020", NEXT.isoformat(), 0), ("900020", third.isoformat(), 120)]
    assert r["pnl_net"] == sum(x["pnl_net"] for x in r["sells"] if x["pnl_net"] is not None)
    assert r["pnl_net"] != [x["pnl_net"] for x in r["sells"]][-1]   # 둘째 날에 판 종목의 손익이 지워지지 않았다
    assert rt.ledger.positions() == {}


def Journal_read(root, day):
    return json.loads((root / "journal" / day.isoformat() / "result.json").read_text(encoding="utf-8"))


def test_partial_fill_at_the_open_does_not_oversell_the_next_day(tmp_path):
    script = copy.deepcopy(SCRIPT)
    script["quotes"]["900010"]["open_expected_qty"] = 30   # 시가 단일가 거래량이 30주뿐이다
    run(run_close(start(tmp_path, at(DAY, 14, 55), script), DAY))
    rt = start(tmp_path, at(NEXT, 8, 20), script)
    out = run(run_open(rt, NEXT))
    assert rt.ledger.positions() == {"900010": 31} and any("30주만" in n for n in out["sell_notes"])
    assert [o.state for o in sells(rt) if o.code == "900010"] == [OrderState.CANCELED]   # 남은 주문은 거둔다
    rt.ledger.close()

    # 같은 날 다시 실행해도 이미 끝난 시가 단일가의 가격으로 더 팔리지는 않는다
    rt = start(tmp_path, at(NEXT, 9, 15), script)
    out = run(run_open(rt, NEXT))
    assert rt.ledger.positions() == {"900010": 31} and out["unsold"] == {"900010": 31}
    assert sum(o.filled_qty for o in sells(rt) if o.code == "900010") == 30
    rt.ledger.close()

    third = NEXT + timedelta(days=1)
    rt = start(tmp_path, at(third, 8, 20), shifted(SCRIPT, NEXT))
    run(run_open(rt, third))
    assert rt.ledger.positions() == {} and run(rt.driver.positions()) == {}   # 31주만 팔렸다. 음수 보유가 생기지 않는다
    assert sum(o.filled_qty for o in rt.ledger.orders(NEXT) + rt.ledger.orders(third) if o.code == "900010") == 61


def test_close_restarted_after_the_auction_does_not_invent_a_volume(tmp_path):
    rt = start(tmp_path, at(DAY, 14, 55))

    async def die(code):
        raise Crash

    rt.market.auction = die
    with pytest.raises(Crash):
        run(run_close(rt, DAY))
    rt.ledger.close()

    rt = start(tmp_path, at(DAY, 15, 30, 20))   # 단일가가 끝난 뒤에 다시 뜬다. 단일가 직전의 누적 거래량을 알 길이 없다
    run(run_close(rt, DAY))
    r = rt.journal.read(DAY, "result")
    assert r["auction_volume_known"] is False and all(b["auction_volume"] is None and b["participation"] is None for b in r["buys"])
    assert buys(rt)["900010"].filled_qty == 61   # 그래도 체결은 반영된다(거래량 0으로 보고 전부 미체결 처리하지 않는다)


def test_no_buy_when_too_many_quotes_are_missing(tmp_path):
    script = copy.deepcopy(SCRIPT)
    del script["quotes"]["900050"]   # 점수가 가장 높은 종목의 시세가 오지 않는다
    rt = start(tmp_path, at(DAY, 14, 55), script)
    run(run_close(rt, DAY))
    d = rt.journal.read(DAY, "decision")
    assert d["quotes_missing"] == ["900050"] and any("시세를 받지 못한" in r for r in d["no_trade_reasons"]) and buys(rt) == {}


def test_paper_return_is_not_built_from_a_later_open(tmp_path):
    run(run_close(start(tmp_path, at(DAY, 14, 55)), DAY))
    # 둘째 날 아침 실행을 건너뛰고 셋째 날에 처음 실행한다
    third = NEXT + timedelta(days=1)
    rt = start(tmp_path, at(third, 8, 20), shifted(SCRIPT, NEXT))
    run(run_open(rt, third))
    r = rt.journal.read(DAY, "result")
    assert rt.ledger.positions() == {}                                   # 보유분은 판다
    assert r["paper_ret_bp"] is None and "paper_note" in r               # 이틀 뒤 시가로 '하룻밤 수익률'을 만들지 않는다


def test_chain_flags_unreadable_and_misplaced_records(tmp_path):
    script = copy.deepcopy(SCRIPT)
    run(run_close(start(tmp_path, at(DAY, 14, 55), script), DAY))
    rt = start(tmp_path, at(NEXT, 14, 55), shifted(SCRIPT, NEXT))
    run(run_open(start(tmp_path, at(NEXT, 8, 20), script), NEXT))
    run(run_close(rt, NEXT))
    assert rt.journal.verify_chain() == []

    moved = rt.journal.dir / "2026-12-01"
    (rt.journal.dir / DAY.isoformat()).rename(moved)                     # 폴더 이름만 바꿔 날짜를 속인다
    assert "2026-12-01" in rt.journal.verify_chain()
    moved.rename(rt.journal.dir / DAY.isoformat())
    (rt.journal.dir / NEXT.isoformat() / "decision.json").write_text("{", encoding="utf-8")   # 깨진 파일
    assert rt.journal.verify_chain() == [NEXT.isoformat()]


# ---- 실행 도중에 들어오는 체결, 응답 없는 매수, 계좌에만 있는 보유분 ----

def test_buy_whose_answer_was_lost_is_still_capped(tmp_path):
    """접수는 됐는데 응답을 받지 못한 매수. 15:28:30 전에 조회로 이어 붙여야 참여율 점검에서 빠지지 않는다."""
    from newslive.oms.types import PlaceResult, PlaceStatus
    rt = start(tmp_path, at(DAY, 14, 55))
    real = rt.driver.place

    async def answer_lost(req):
        res = await real(req)
        return PlaceResult(PlaceStatus.TIMEOUT, message="응답 없음") if req.code == "900020" else res

    rt.driver.place = answer_lost
    run(run_close(rt, DAY))
    order = buys(rt)["900020"]
    assert (order.state, order.filled_qty, order.canceled_qty) == (OrderState.FILLED, 120, 35)
    assert len(run(rt.driver.orders(DAY))) == 3 and rt.kill.reason() is None


def test_open_that_died_with_a_sell_half_filled_is_closed_out_cleanly(tmp_path):
    """시가 실행이 일부만 팔린 주문을 거두기 전에 죽었다. 그날 종가 실행은 그 주문을 체결시키지 않고, 판 만큼은 기록한다."""
    script = copy.deepcopy(SCRIPT)
    script["quotes"]["900010"]["open_expected_qty"] = 30
    run(run_close(start(tmp_path, at(DAY, 14, 55), script), DAY))
    rt = start(tmp_path, at(NEXT, 8, 20), script)

    async def die(client_order_id, target):
        raise Crash

    rt.service.reduce = die
    with pytest.raises(Crash):
        run(run_open(rt, NEXT))
    assert [(o.state, o.filled_qty) for o in sells(rt) if o.code == "900010"] == [(OrderState.PARTIAL, 30)]
    rt.ledger.close()

    rt = start(tmp_path, at(NEXT, 14, 55), shifted(script, NEXT))
    run(run_close(rt, NEXT))
    assert [(o.state, o.filled_qty) for o in sells(rt) if o.code == "900010"] == [(OrderState.CANCELED, 30)]
    assert rt.ledger.positions() == {"900010": 31} and run(rt.driver.positions()) == {"900010": 31}
    sold = {x["code"]: x["qty"] for x in rt.journal.read(DAY, "result")["sells"]}
    assert sold == {"900010": 30, "900020": 120} and rt.kill.reason() is None
    assert buys(rt, NEXT) == {}   # 팔지 못한 보유분이 있어 그날은 사지 않았다


def test_sell_that_fills_during_the_close_run_reaches_the_record(tmp_path):
    """아침에 낸 매도가 종가 실행이 도는 동안 체결됐다. 마지막 대조가 원장에 넣은 체결이 기록에도 들어가야 한다."""
    from newslive.oms.types import ExecutionReport, ReportKind
    script = copy.deepcopy(SCRIPT)
    script["quotes"]["900010"]["open_expected_qty"] = 30
    run(run_close(start(tmp_path, at(DAY, 14, 55), script), DAY))
    rt = start(tmp_path, at(NEXT, 8, 20), script)

    async def die(client_order_id, target):
        raise Crash

    rt.service.reduce = die   # 실제 증권사에서처럼 남은 31주의 주문이 살아 있는 채로 아침 실행이 끝난다
    with pytest.raises(Crash):
        run(run_open(rt, NEXT))
    rt.ledger.close()

    rt = start(tmp_path, at(NEXT, 14, 55), shifted(script, NEXT))
    real = rt.market.closes

    async def fills_meanwhile(codes):
        order = next(o for o in rt.driver._orders if o.side == "SELL" and o.code == "900010")
        order.filled_qty, order.fill_value = 61, order.fill_value + 31 * 9_000
        rt.driver._positions.pop("900010")
        rt.market.closes = real
        await rt.service.on_report(ExecutionReport(ReportKind.FILL, order.broker_order_id, "900010", Side.SELL, 31, 9_000.0,
                                                   rt.clock.now(), "late-fill"))
        return await real(codes)

    rt.market.closes = fills_meanwhile
    run(run_close(rt, NEXT))
    row = next(x for x in rt.journal.read(DAY, "result")["sells"] if x["code"] == "900010")
    assert row["qty"] == 61 and row["pnl_net"] is not None and rt.ledger.positions() == {}


def test_sells_missing_from_the_record_are_restored_on_the_next_run(tmp_path):
    run(run_close(start(tmp_path, at(DAY, 14, 55)), DAY))
    run(run_open(start(tmp_path, at(NEXT, 8, 20)), NEXT))
    path = tmp_path / "journal" / DAY.isoformat() / "result.json"
    body = json.loads(path.read_text(encoding="utf-8"))
    sells_before = body.pop("sells")
    path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")   # 매도 내용이 기록에서 빠졌다

    rt = start(tmp_path, at(NEXT, 9, 30))
    assert run(run_open(rt, NEXT))["skipped"] == "팔 것이 없다"
    restored = rt.journal.read(DAY, "result")["sells"]
    assert [(x["code"], x["qty"], x["pnl_net"]) for x in restored] == [(x["code"], x["qty"], x["pnl_net"]) for x in sells_before]


def test_close_restarted_after_the_auction_uses_the_volume_saved_before_it(tmp_path):
    rt = start(tmp_path, at(DAY, 14, 55))
    real, calls = rt.market.closes, []

    async def die_on_second(codes):
        calls.append(1)
        if len(calls) == 2:
            raise Crash   # 15:29:50의 값은 받아 적었고, 15:30:40의 조회에서 죽는다
        return await real(codes)

    rt.market.closes = die_on_second
    with pytest.raises(Crash):
        run(run_close(rt, DAY))
    rt.ledger.close()

    rt = start(tmp_path, at(DAY, 15, 31))
    run(run_close(rt, DAY))
    r = rt.journal.read(DAY, "result")
    assert r["auction_volume_known"] is True and all(b["auction_volume"] is not None for b in r["buys"])
    assert next(b for b in r["buys"] if b["code"] == "900010")["participation"] is not None


def test_holding_the_ledger_does_not_know_about_is_reported_at_the_open(tmp_path):
    """어제 체결을 놓쳐 계좌에만 있는 보유분. 팔 것은 팔되, 조용히 넘어가지 않는다."""
    run(run_close(start(tmp_path, at(DAY, 14, 55)), DAY))
    rt = start(tmp_path, at(NEXT, 8, 20))
    rt.driver._positions["900030"] = 5   # 미체결로 끝난 줄 알았던 주문이 실제로는 5주 체결돼 있었다
    out = run(run_open(rt, NEXT))
    assert any("900030" in p and "브로커 보유 5주" in p for p in out["account_mismatch"]) and rt.kill.reason() is not None
    assert rt.ledger.positions() == {} and out["unsold"] == {}   # 원장이 아는 보유분의 매도는 막지 않는다


def test_buy_request_that_never_left_is_sent_once_more(tmp_path):
    from newslive.oms.types import PlaceResult, PlaceStatus
    rt = start(tmp_path, at(DAY, 14, 55))
    real, calls = rt.driver.place, []

    async def first_one_fails(req):
        calls.append(req.code)
        if calls.count(req.code) == 1 and req.code == "900010":
            return PlaceResult(PlaceStatus.NOT_SENT, code="AUTH", message="토큰 발급 실패")
        return await real(req)

    rt.driver.place = first_one_fails
    run(run_close(rt, DAY))
    assert calls.count("900010") == 2 and buys(rt)["900010"].state is OrderState.FILLED
    assert len(run(rt.driver.orders(DAY))) == 3
