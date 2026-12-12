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
    assert run(run_open(start(tmp_path, at(NEXT, 9, 5)), NEXT)) == {"skipped": "팔 것이 없다"}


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
