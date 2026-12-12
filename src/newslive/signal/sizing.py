"""한도 가격과 주문 수량. 규칙은 `docs/spec.md` 2절."""
from __future__ import annotations

import math

from newslive.signal.types import OrderPlan, SizingParams

# (이 가격 미만, 호가 단위). 2023-01-25 이후 유가증권·코스닥 공통
_TICK_TABLE = ((2_000, 1), (5_000, 5), (20_000, 10), (50_000, 50), (200_000, 100), (500_000, 500))
_TOP_TICK = 1_000


def tick_size(price: float) -> int:
    for below, tick in _TICK_TABLE:
        if price < below:
            return tick
    return _TOP_TICK


def ceil_to_tick(price: float) -> int:
    t = tick_size(price)
    # 1e-9: 실수 오차로 이미 호가 단위에 맞는 가격이 한 칸 더 올라가는 것을 막는다
    return math.ceil(price / t - 1e-9) * t


def limit_price(last: float, upper_limit: float, buffer: float) -> int:
    """현재가에 여유율을 더한 뒤 호가 단위로 올리고, 상한가를 넘지 않게 한다."""
    return min(int(upper_limit), ceil_to_tick(last * (1.0 + buffer)))


def plan_order(code: str, last: float, upper_limit: float, params: SizingParams = SizingParams()) -> OrderPlan | None:
    """한 칸의 매수 계획. 한 주가 칸보다 비싸면 None(그 칸은 현금으로 둔다).

    수량을 한도 가격으로 나눠 구한다. 지정가 주문의 증거금이 한도 가격으로 잡히므로,
    세 주문의 증거금 합이 자본을 넘어 주문이 거부되는 일을 막기 위해서다.
    """
    slot = params.capital / params.slots
    lp = limit_price(last, upper_limit, params.limit_buffer)
    if lp <= 0:
        return None
    qty = math.floor(slot / lp)
    if qty < 1:
        return None
    return OrderPlan(code=code, limit_price=lp, qty=qty)


def cap_quantity(qty: int, expected_auction_qty: int | None, cap: float) -> int:
    """예상 체결 수량의 일정 비율까지만 산다. 예상 수량을 모르면 그대로 둔다."""
    if expected_auction_qty is None:
        return qty
    return min(qty, math.floor(cap * expected_auction_qty + 1e-9))
