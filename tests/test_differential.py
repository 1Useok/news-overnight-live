"""구현과 독립 대조 구현을 무작위 입력으로 비교한다.

두 구현은 `docs/spec.md`만 보고 따로 작성했다. 한쪽이 명세를 잘못 읽었거나 명세가 모호하면 여기서 출력이 갈린다.
입력은 경계(등락률 구간 끝, 호가 단위가 바뀌는 가격, 동점)에 일부러 몰아서 만든다.
"""
from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

import pytest

from newslive.oms import state_machine
from newslive.oms.types import EventType, InvalidTransition, OrderEvent, OrderState, OrderStatus
from newslive.signal import select as sel
from newslive.signal import sizing
from newslive.signal.types import FirmDay, MarketSnapshot, QuoteSnapshot, SelectionParams, SizingParams
from tests.oracle import reference as ref

KST = timezone(timedelta(hours=9))
T0 = datetime(2026, 12, 14, 15, 19, 40, tzinfo=KST)
EDGE_PRICES = [1_999, 2_000, 4_995, 5_000, 19_990, 20_000, 49_950, 50_000, 199_900, 200_000, 499_500, 500_000]
EDGE_RETS = [0.0299999, 0.03, 0.0300001, 0.0999999, 0.10, 0.1000001, 0.2939, 0.294, 0.30, -0.05, 0.0]


def _quote(rng: random.Random, code: str) -> QuoteSnapshot:
    base = rng.choice(EDGE_PRICES) if rng.random() < 0.3 else rng.randint(500, 800_000)
    ret = rng.choice(EDGE_RETS) if rng.random() < 0.5 else rng.uniform(-0.1, 0.32)
    last = base * (1 + ret) if rng.random() < 0.9 else rng.choice([0, -1, base])
    return QuoteSnapshot(
        code=code, last=last, base=base if rng.random() < 0.97 else 0,
        upper_limit=base * 1.3 if rng.random() < 0.9 else last,
        mcap_prev=rng.choice([None, 5e11, 1e12 - 1, 1e12, 3e12]),
        halted=rng.random() < 0.05, flagged=rng.random() < 0.05,
        ts=T0 - timedelta(seconds=rng.choice([0, 5, 10, 10.001, 30, -2])),
    )


def _case(rng: random.Random):
    codes = [f"{i:06d}" for i in rng.sample(range(1, 400), rng.randint(0, 25))]
    scores = [0.5, 0.61, 0.61, 0.7, 0.7000001, None, float("nan")]
    firm_days = [FirmDay(c, rng.choice(scores) if rng.random() < 0.6 else rng.random(), rng.randint(1, 4)) for c in codes]
    quotes = {c: _quote(rng, c) for c in codes if rng.random() < 0.95}
    prev = 2_700.0
    market = MarketSnapshot(kospi_last=rng.choice([prev - 1, prev, prev + 1]), kospi_prev_close=prev, ts=T0)
    params = SelectionParams(top_n=rng.choice([1, 3, 5]))
    return firm_days, quotes, market, params


def _same(a, b) -> bool:
    """NaN 점수가 든 판정끼리도 같다고 보도록 문자열로 비교한다."""
    return repr(a) == repr(b)


@pytest.mark.parametrize("seed", range(300))
def test_select_matches_reference(seed):
    firm_days, quotes, market, params = _case(random.Random(seed))
    assert _same(sel.select(firm_days, quotes, market, T0, params), ref.select(firm_days, quotes, market, T0, params))


def test_sizing_matches_reference():
    rng = random.Random(11)
    prices = EDGE_PRICES + [p + d for p in EDGE_PRICES for d in (-1, 1)] + [rng.randint(100, 900_000) for _ in range(3000)]
    for last in prices:
        assert sizing.tick_size(last) == ref.tick_size(last)
        assert sizing.ceil_to_tick(last * 1.03) == ref.ceil_to_tick(last * 1.03)
        for buffer in (0.0, 0.01, 0.03, 0.05):
            upper = sizing.ceil_to_tick(last * rng.choice([1.02, 1.3]))
            assert sizing.limit_price(last, upper, buffer) == ref.limit_price(last, upper, buffer)
            params = SizingParams(limit_buffer=buffer, capital=rng.choice([2_000_000, 500_000]))
            assert sizing.plan_order("000001", last, upper, params) == ref.plan_order("000001", last, upper, params)
    for _ in range(3000):
        qty, exp = rng.randint(0, 500), rng.choice([None, 0, rng.randint(0, 5000)])
        assert sizing.cap_quantity(qty, exp, 0.10) == ref.cap_quantity(qty, exp, 0.10)


def _step(fn, status, event):
    try:
        return fn(status, event)
    except InvalidTransition:
        return "invalid"


@pytest.mark.parametrize("seed", range(300))
def test_state_machine_matches_reference(seed):
    """무작위 이벤트 열을 두 구현에 똑같이 먹인다. 매 단계의 결과(예외 포함)가 같아야 한다."""
    rng = random.Random(seed)
    qty = rng.randint(1, 12)
    status = OrderStatus(OrderState.INTENT, qty)
    for _ in range(40):
        event = OrderEvent(rng.choice(list(EventType)), rng.choice([0, 1, 1, 2, qty, qty + 1]))
        mine, theirs = _step(state_machine.apply, status, event), _step(ref.apply, status, event)
        assert mine == theirs, (status, event)
        if mine != "invalid":
            status = mine
            assert 0 <= status.leaves <= status.qty   # 어떤 이벤트 열에서도 수량 보존이 깨지지 않는다


def test_every_state_event_pair_matches_reference():
    for state in OrderState:
        for kind in EventType:
            for filled, canceled, q in ((0, 0, 1), (2, 1, 2), (2, 1, 7), (0, 0, 10), (9, 0, 1)):
                status, event = OrderStatus(state, 10, filled, canceled), OrderEvent(kind, q)
                assert _step(state_machine.apply, status, event) == _step(ref.apply, status, event), (status, event)
