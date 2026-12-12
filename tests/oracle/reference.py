"""명세(`docs/spec.md`)만을 근거로 작성한 대조용 독립 구현."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
import math

from newslive.oms.types import (
    TERMINAL_STATES,
    EventType,
    InvalidTransition,
    OrderEvent,
    OrderState,
    OrderStatus,
)
from newslive.signal.types import (
    Decision,
    FirmDay,
    MarketSnapshot,
    OrderPlan,
    QuoteSnapshot,
    Reason,
    SelectionParams,
    SizingParams,
)

_SIMPLE_TRANSITIONS: dict[tuple[OrderState, EventType], OrderState] = {
    (OrderState.INTENT, EventType.SEND): OrderState.SENT,
    (OrderState.INTENT, EventType.BLOCK): OrderState.BLOCKED,
    (OrderState.SENT, EventType.ACK_ACCEPT): OrderState.ACCEPTED,
    (OrderState.SENT, EventType.ACK_REJECT): OrderState.REJECTED,
    (OrderState.SENT, EventType.TIMEOUT): OrderState.UNKNOWN,
    (OrderState.SENT, EventType.FOUND): OrderState.ACCEPTED,
    (OrderState.UNKNOWN, EventType.FOUND): OrderState.ACCEPTED,
    (OrderState.UNKNOWN, EventType.ACK_ACCEPT): OrderState.ACCEPTED,
    (OrderState.UNKNOWN, EventType.ACK_REJECT): OrderState.REJECTED,
    (OrderState.UNKNOWN, EventType.NOT_FOUND): OrderState.INTENT,
    (OrderState.ACCEPTED, EventType.ACK_ACCEPT): OrderState.ACCEPTED,
    (OrderState.PARTIAL, EventType.ACK_ACCEPT): OrderState.PARTIAL,
    (OrderState.ACCEPTED, EventType.FOUND): OrderState.ACCEPTED,
    (OrderState.PARTIAL, EventType.FOUND): OrderState.PARTIAL,
}


def select(
    firm_days: Sequence[FirmDay],
    quotes: Mapping[str, QuoteSnapshot],
    market: MarketSnapshot,
    decided_at: datetime,
    params: SelectionParams = SelectionParams(),
) -> list[Decision]:
    """명세 순서대로 탈락 사유를 판정하고 통과 종목에 순위를 매긴다."""
    is_down_day = market.kospi_last < market.kospi_prev_close
    passed: list[tuple[FirmDay, float]] = []
    rejected: list[Decision] = []

    for fd in firm_days:
        quote = quotes.get(fd.code)

        # 점수 결측이어도 사후 분석용으로 유효 시세의 등락률은 남긴다.
        if fd.score is None or math.isnan(fd.score):
            if quote is not None and quote.last > 0 and quote.base > 0:
                ret_no_score: float | None = quote.last / quote.base - 1.0
            else:
                ret_no_score = None
            rejected.append(
                Decision(
                    code=fd.code,
                    reason=Reason.NO_SCORE,
                    rank=None,
                    score=fd.score,
                    n_articles=fd.n_articles,
                    ret=ret_no_score,
                )
            )
            continue

        if quote is None:
            rejected.append(
                Decision(
                    code=fd.code,
                    reason=Reason.NO_QUOTE,
                    rank=None,
                    score=fd.score,
                    n_articles=fd.n_articles,
                    ret=None,
                )
            )
            continue

        if quote.last <= 0 or quote.base <= 0:
            rejected.append(
                Decision(
                    code=fd.code,
                    reason=Reason.BAD_QUOTE,
                    rank=None,
                    score=fd.score,
                    n_articles=fd.n_articles,
                    ret=None,
                )
            )
            continue

        ret = quote.last / quote.base - 1.0

        if (decided_at - quote.ts).total_seconds() > params.quote_max_age_s:
            rejected.append(
                Decision(
                    code=fd.code,
                    reason=Reason.STALE_QUOTE,
                    rank=None,
                    score=fd.score,
                    n_articles=fd.n_articles,
                    ret=ret,
                )
            )
            continue

        if quote.halted:
            rejected.append(
                Decision(
                    code=fd.code,
                    reason=Reason.HALTED,
                    rank=None,
                    score=fd.score,
                    n_articles=fd.n_articles,
                    ret=ret,
                )
            )
            continue

        if quote.flagged:
            rejected.append(
                Decision(
                    code=fd.code,
                    reason=Reason.FLAGGED,
                    rank=None,
                    score=fd.score,
                    n_articles=fd.n_articles,
                    ret=ret,
                )
            )
            continue

        if ret >= params.limit_up_r or quote.last >= quote.upper_limit:
            rejected.append(
                Decision(
                    code=fd.code,
                    reason=Reason.LIMIT_UP,
                    rank=None,
                    score=fd.score,
                    n_articles=fd.n_articles,
                    ret=ret,
                )
            )
            continue

        if not (params.r_min <= ret <= params.r_max):
            rejected.append(
                Decision(
                    code=fd.code,
                    reason=Reason.RET_OUT_OF_BAND,
                    rank=None,
                    score=fd.score,
                    n_articles=fd.n_articles,
                    ret=ret,
                )
            )
            continue

        # 백테스트 규칙에 맞춰 시가총액 결측은 대형주로 취급하지 않는다.
        if (
            is_down_day
            and quote.mcap_prev is not None
            and quote.mcap_prev >= params.big_cap
        ):
            rejected.append(
                Decision(
                    code=fd.code,
                    reason=Reason.BIG_CAP_DOWN_DAY,
                    rank=None,
                    score=fd.score,
                    n_articles=fd.n_articles,
                    ret=ret,
                )
            )
            continue

        passed.append((fd, ret))

    passed.sort(key=lambda item: (-item[0].score, -item[0].n_articles, item[0].code))  # type: ignore[operator]

    ranked: list[Decision] = []
    for rank, (fd, ret) in enumerate(passed, start=1):
        reason = Reason.SELECTED if rank <= params.top_n else Reason.RANK_CUTOFF
        ranked.append(
            Decision(
                code=fd.code,
                reason=reason,
                rank=rank,
                score=fd.score,
                n_articles=fd.n_articles,
                ret=ret,
            )
        )

    rejected.sort(key=lambda d: d.code)
    return ranked + rejected


def tick_size(price: float) -> int:
    """2023-01-25 이후 유가증권·코스닥 공통 호가 단위를 반환한다."""
    if price < 2_000:
        return 1
    if price < 5_000:
        return 5
    if price < 20_000:
        return 10
    if price < 50_000:
        return 50
    if price < 200_000:
        return 100
    if price < 500_000:
        return 500
    return 1_000


def ceil_to_tick(price: float) -> int:
    """부동소수 오차로 한 틱 과도하게 올라가지 않도록 보정해 호가 단위로 올림한다."""
    t = tick_size(price)
    return math.ceil(price / t - 1e-9) * t


def limit_price(last: float, upper_limit: float, buffer: float) -> int:
    """지정가 주문이 상한가를 넘지 않도록 한도 가격을 상한가로 제한한다."""
    return min(int(upper_limit), ceil_to_tick(last * (1.0 + buffer)))


def plan_order(
    code: str,
    last: float,
    upper_limit: float,
    params: SizingParams = SizingParams(),
) -> OrderPlan | None:
    """증거금 합이 자본을 넘지 않도록 한 칸 금액을 한도 가격으로 나눠 수량을 정한다."""
    slot = params.capital / params.slots
    lp = limit_price(last, upper_limit, params.limit_buffer)
    # 0 나눗셈을 막기 위해 수량 계산 전에 한도 가격을 먼저 확인한다.
    if lp <= 0:
        return None
    qty = math.floor(slot / lp)
    if qty < 1:
        return None
    return OrderPlan(code=code, limit_price=lp, qty=qty)


def cap_quantity(qty: int, expected_auction_qty: int | None, cap: float) -> int:
    """단일가 예상 체결 수량의 상한 비율을 넘지 않도록 주문 수량을 줄인다."""
    if expected_auction_qty is None:
        return qty
    return min(qty, math.floor(cap * expected_auction_qty + 1e-9))


def apply(status: OrderStatus, event: OrderEvent) -> OrderStatus:
    """명세의 상태 전이표에 따라 다음 주문 상태를 계산한다."""
    if status.state in TERMINAL_STATES:
        raise InvalidTransition(
            f"종료 상태 {status.state.value}에서 {event.type.value} 전이는 불가"
        )

    key = (status.state, event.type)
    if key in _SIMPLE_TRANSITIONS:
        next_state = _SIMPLE_TRANSITIONS[key]
        if next_state == status.state:
            return status
        return replace(status, state=next_state)

    # 체결 통보가 주문 응답보다 먼저 도착할 수 있어 SENT·UNKNOWN도 허용한다.
    if event.type == EventType.FILL and status.state in (
        OrderState.SENT,
        OrderState.UNKNOWN,
        OrderState.ACCEPTED,
        OrderState.PARTIAL,
    ):
        if not (1 <= event.qty <= status.leaves):
            raise InvalidTransition(
                f"체결 수량 범위 위반: qty={event.qty}, leaves={status.leaves}"
            )
        new_filled = status.filled_qty + event.qty
        new_leaves = status.qty - new_filled - status.canceled_qty
        next_state = OrderState.FILLED if new_leaves == 0 else OrderState.PARTIAL
        return replace(status, state=next_state, filled_qty=new_filled)

    if event.type == EventType.CANCEL_CONFIRMED and status.state in (
        OrderState.ACCEPTED,
        OrderState.PARTIAL,
    ):
        if not (1 <= event.qty <= status.leaves):
            raise InvalidTransition(
                f"취소 수량 범위 위반: qty={event.qty}, leaves={status.leaves}"
            )
        new_canceled = status.canceled_qty + event.qty
        new_leaves = status.qty - status.filled_qty - new_canceled
        next_state = OrderState.CANCELED if new_leaves == 0 else status.state
        return replace(status, state=next_state, canceled_qty=new_canceled)

    if event.type == EventType.EXPIRE and status.state in (
        OrderState.ACCEPTED,
        OrderState.PARTIAL,
    ):
        return replace(
            status,
            state=OrderState.CANCELED,
            canceled_qty=status.canceled_qty + status.leaves,
        )

    raise InvalidTransition(
        f"허용되지 않은 전이: {status.state.value} + {event.type.value}"
    )
