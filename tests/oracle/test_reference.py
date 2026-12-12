"""명세(`docs/spec.md`) 기준 대조 구현의 단위 시험."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math

import pytest

from newslive.oms.types import (
    TERMINAL_STATES,
    EventType,
    InvalidTransition,
    OrderEvent,
    OrderState,
    OrderStatus,
)
from newslive.signal.types import (
    FirmDay,
    MarketSnapshot,
    OrderPlan,
    QuoteSnapshot,
    Reason,
    SelectionParams,
    SizingParams,
)
from tests.oracle.reference import (
    apply,
    cap_quantity,
    ceil_to_tick,
    limit_price,
    plan_order,
    select,
    tick_size,
)

KST = timezone(timedelta(hours=9))
DECIDED_AT = datetime(2026, 4, 15, 15, 19, 0, tzinfo=KST)


def _quote(
    code: str = "005930",
    *,
    last: float = 10_500.0,
    base: float = 10_000.0,
    upper_limit: float = 13_000.0,
    mcap_prev: float | None = 5e11,
    halted: bool = False,
    flagged: bool = False,
    ts: datetime = DECIDED_AT,
) -> QuoteSnapshot:
    return QuoteSnapshot(
        code=code,
        last=last,
        base=base,
        upper_limit=upper_limit,
        mcap_prev=mcap_prev,
        halted=halted,
        flagged=flagged,
        ts=ts,
    )


def _market(kospi_last: float = 2_600.0, kospi_prev: float = 2_590.0) -> MarketSnapshot:
    return MarketSnapshot(
        kospi_last=kospi_last,
        kospi_prev_close=kospi_prev,
        ts=DECIDED_AT,
    )


# ---------------------------------------------------------------------------
# 1. 선정(select)
# ---------------------------------------------------------------------------


class TestSelect:
    def test_empty_input(self) -> None:
        assert select([], {}, _market(), DECIDED_AT) == []

    def test_no_score_none_and_nan_ret_handling(self) -> None:
        # 점수 결측이어도 2~3번(유효 시세) 통과 시 ret가 채워져야 한다.
        firm_days = [
            FirmDay("000001", None, 2),
            FirmDay("000002", float("nan"), 1),
            FirmDay("000003", None, 3),
            FirmDay("000004", None, 4),
            FirmDay("000005", None, 5),
        ]
        quotes = {
            # 오래되고 정지된 시세라도 last>0, base>0이면 ret 계산 대상이다.
            "000001": _quote(
                "000001",
                last=10_500.0,
                base=10_000.0,
                halted=True,
                ts=DECIDED_AT - timedelta(seconds=60),
            ),
            "000002": _quote("000002", last=10_400.0, base=10_000.0),
            # 000003은 시세 없음
            "000004": _quote("000004", last=0.0, base=10_000.0),
            "000005": _quote("000005", last=10_000.0, base=-1.0),
        }

        decisions = select(firm_days, quotes, _market(), DECIDED_AT)
        by_code = {d.code: d for d in decisions}

        assert [d.code for d in decisions] == [
            "000001",
            "000002",
            "000003",
            "000004",
            "000005",
        ]
        for code in by_code:
            assert by_code[code].reason == Reason.NO_SCORE
            assert by_code[code].rank is None

        assert by_code["000001"].ret == 10_500.0 / 10_000.0 - 1.0
        assert math.isnan(by_code["000002"].score)  # type: ignore[arg-type]
        assert by_code["000002"].ret == 10_400.0 / 10_000.0 - 1.0
        assert by_code["000003"].ret is None
        assert by_code["000004"].ret is None
        assert by_code["000005"].ret is None

    @pytest.mark.parametrize(
        ("last", "base"),
        [(0.0, 10_000.0), (-5.0, 10_000.0), (10_000.0, 0.0), (10_000.0, -10.0)],
    )
    def test_bad_quote(self, last: float, base: float) -> None:
        fd = FirmDay("000001", 0.9, 2)
        decisions = select(
            [fd],
            {"000001": _quote("000001", last=last, base=base)},
            _market(),
            DECIDED_AT,
        )
        assert len(decisions) == 1
        assert decisions[0].reason == Reason.BAD_QUOTE
        assert decisions[0].ret is None
        assert decisions[0].rank is None

    def test_stale_quote_boundary_and_timezone(self) -> None:
        # 정확히 quote_max_age_s(10초)까지는 통과, 초과는 탈락.
        utc_exact = (DECIDED_AT - timedelta(seconds=10)).astimezone(timezone.utc)
        stale_ts = DECIDED_AT - timedelta(seconds=10, microseconds=1)
        firm_days = [FirmDay("000001", 0.8, 1), FirmDay("000002", 0.8, 1)]
        quotes = {
            "000001": _quote("000001", ts=utc_exact),
            "000002": _quote("000002", ts=stale_ts),
        }
        decisions = select(firm_days, quotes, _market(), DECIDED_AT)
        by_code = {d.code: d for d in decisions}

        assert by_code["000001"].reason == Reason.SELECTED
        assert by_code["000002"].reason == Reason.STALE_QUOTE
        assert by_code["000002"].ret == 10_500.0 / 10_000.0 - 1.0

    def test_rejection_priority_order(self) -> None:
        # 여러 탈락 조건이 동시에 걸릴 때 명세 표의 앞선 사유가 우선한다.
        down_market = _market(kospi_last=2_500.0, kospi_prev=2_600.0)
        firm_days = [
            FirmDay("01", None, 1),  # 1 vs 2..9
            FirmDay("02", 0.9, 1),   # 2(시세 없음)
            FirmDay("03", 0.9, 1),   # 3 vs 4..9
            FirmDay("04", 0.9, 1),   # 4 vs 5..9
            FirmDay("05", 0.9, 1),   # 5 vs 6..9
            FirmDay("06", 0.9, 1),   # 6 vs 7..9
            FirmDay("07", 0.9, 1),   # 7 vs 8..9
            FirmDay("08", 0.9, 1),   # 8 vs 9
            FirmDay("09", 0.9, 1),   # 9
        ]
        stale_ts = DECIDED_AT - timedelta(seconds=30)
        quotes = {
            "03": _quote("03", last=0.0, base=10_000.0, halted=True, flagged=True, ts=stale_ts),
            "04": _quote("04", last=13_000.0, base=10_000.0, upper_limit=13_000.0, mcap_prev=2e12, halted=True, flagged=True, ts=stale_ts),
            "05": _quote("05", last=13_000.0, base=10_000.0, upper_limit=13_000.0, mcap_prev=2e12, halted=True, flagged=True),
            "06": _quote("06", last=13_000.0, base=10_000.0, upper_limit=13_000.0, mcap_prev=2e12, flagged=True),
            "07": _quote("07", last=13_000.0, base=10_000.0, upper_limit=13_000.0, mcap_prev=2e12),
            "08": _quote("08", last=12_000.0, base=10_000.0, upper_limit=13_000.0, mcap_prev=2e12),
            "09": _quote("09", last=10_500.0, base=10_000.0, upper_limit=13_000.0, mcap_prev=2e12),
        }

        decisions = select(firm_days, quotes, down_market, DECIDED_AT)
        expected = [
            ("01", Reason.NO_SCORE),
            ("02", Reason.NO_QUOTE),
            ("03", Reason.BAD_QUOTE),
            ("04", Reason.STALE_QUOTE),
            ("05", Reason.HALTED),
            ("06", Reason.FLAGGED),
            ("07", Reason.LIMIT_UP),
            ("08", Reason.RET_OUT_OF_BAND),
            ("09", Reason.BIG_CAP_DOWN_DAY),
        ]
        assert [(d.code, d.reason) for d in decisions] == expected

    def test_limit_up_conditions(self) -> None:
        # ret >= limit_up_r 또는 last >= upper_limit 어느 한쪽만 맞아도 LIMIT_UP이다.
        firm_days = [
            FirmDay("01", 0.9, 1),  # ret == 0.294, last < upper_limit
            FirmDay("02", 0.9, 1),  # ret < 0.294이지만 last == upper_limit
            FirmDay("03", 0.9, 1),  # ret == 0.2939, last < upper_limit -> RET_OUT_OF_BAND
        ]
        quotes = {
            "01": _quote("01", last=12_940.0, base=10_000.0, upper_limit=13_000.0),
            "02": _quote("02", last=10_500.0, base=10_000.0, upper_limit=10_500.0),
            "03": _quote("03", last=12_939.0, base=10_000.0, upper_limit=13_000.0),
        }
        decisions = select(firm_days, quotes, _market(), DECIDED_AT)
        by_code = {d.code: d for d in decisions}
        assert by_code["01"].reason == Reason.LIMIT_UP
        assert by_code["02"].reason == Reason.LIMIT_UP
        assert by_code["03"].reason == Reason.RET_OUT_OF_BAND

    def test_return_band_boundaries_exact_float(self) -> None:
        # 배정밀도 그대로(last / base - 1.0) 구간 포함 여부를 판정한다.
        # 10300 / 10000 - 1.0 == 0.030000000000000027 (>= 0.03, 통과)
        # 11000 / 10000 - 1.0 == 0.10000000000000009 (> 0.10, 이탈)
        params = SelectionParams(r_min=0.03, r_max=0.10, top_n=10)
        base = 10_000.0
        # 2진 부동소수로 정확히 0.03, 0.10이 나오는 값 대신,
        # 명세 식이 정확히 일치하는 경계와 미묘한 이탈 사례를 모두 검증한다.
        exact_min_last = (1.0 + 0.03) * 1.0  # base=1.0 -> ret == 0.030000000000000027
        just_below_min = math.nextafter(1.03, 0.0)  # 1.03 직전 값 -> ret < 0.03
        exact_max_last = 1.0 + 0.10  # 1.1 -> 1.1 - 1.0 == 0.10000000000000009 > 0.10
        just_below_max = math.nextafter(1.10, 0.0)  # 1.0999999999999999 -> ret < 0.10

        firm_days = [
            FirmDay("01", 0.9, 1),
            FirmDay("02", 0.9, 1),
            FirmDay("03", 0.9, 1),
            FirmDay("04", 0.9, 1),
            FirmDay("05", 0.9, 1),
            FirmDay("06", 0.9, 1),
        ]
        quotes = {
            "01": _quote("01", last=10_299.0, base=base),
            "02": _quote("02", last=10_300.0, base=base),
            "03": _quote("03", last=exact_min_last, base=1.0, upper_limit=2.0),
            "04": _quote("04", last=just_below_min, base=1.0, upper_limit=2.0),
            "05": _quote("05", last=exact_max_last, base=1.0, upper_limit=2.0),
            "06": _quote("06", last=just_below_max, base=1.0, upper_limit=2.0),
        }
        decisions = select(firm_days, quotes, _market(), DECIDED_AT, params)
        by_code = {d.code: d for d in decisions}

        assert by_code["01"].reason == Reason.RET_OUT_OF_BAND
        assert by_code["02"].reason == Reason.SELECTED
        assert by_code["03"].reason == Reason.SELECTED
        assert by_code["04"].reason == Reason.RET_OUT_OF_BAND
        assert by_code["05"].reason == Reason.RET_OUT_OF_BAND
        assert by_code["06"].reason == Reason.SELECTED

        # 2진수로 정확히 표현되는 r_min=0.0625(1/16), r_max=0.125(1/8) 경계 포함 확인
        binary_params = SelectionParams(r_min=0.0625, r_max=0.125, top_n=10)
        b_days = [FirmDay("a", 0.5, 1), FirmDay("b", 0.5, 1)]
        b_quotes = {
            "a": _quote("a", last=1_062.5, base=1_000.0),
            "b": _quote("b", last=1_125.0, base=1_000.0),
        }
        b_decisions = select(b_days, b_quotes, _market(), DECIDED_AT, binary_params)
        assert all(d.reason == Reason.SELECTED for d in b_decisions)

    def test_down_day_market_cap_rule(self) -> None:
        firm_days = [
            FirmDay("01", 0.9, 1),  # mcap == big_cap
            FirmDay("02", 0.8, 1),  # mcap > big_cap
            FirmDay("03", 0.7, 1),  # mcap < big_cap
            FirmDay("04", 0.6, 1),  # mcap is None
        ]
        quotes = {
            "01": _quote("01", mcap_prev=1e12),
            "02": _quote("02", mcap_prev=1e12 + 1.0),
            "03": _quote("03", mcap_prev=1e12 - 1.0),
            "04": _quote("04", mcap_prev=None),
        }
        params = SelectionParams(top_n=10)

        # 하락일: big_cap 이상만 제외, 결측은 통과
        down = {
            d.code: d.reason
            for d in select(firm_days, quotes, _market(2_599.9, 2_600.0), DECIDED_AT, params)
        }
        assert down == {
            "01": Reason.BIG_CAP_DOWN_DAY,
            "02": Reason.BIG_CAP_DOWN_DAY,
            "03": Reason.SELECTED,
            "04": Reason.SELECTED,
        }

        # 보합일(같음): 하락일이 아니므로 모두 통과
        flat = {
            d.code: d.reason
            for d in select(firm_days, quotes, _market(2_600.0, 2_600.0), DECIDED_AT, params)
        }
        assert all(r == Reason.SELECTED for r in flat.values())

        # 상승일: 모두 통과
        up = {
            d.code: d.reason
            for d in select(firm_days, quotes, _market(2_600.1, 2_600.0), DECIDED_AT, params)
        }
        assert all(r == Reason.SELECTED for r in up.values())

    def test_tie_breaking_rank_cutoff_and_return_order(self) -> None:
        # 정렬: score 내림차순, n_articles 내림차순, code 오름차순.
        # 반환: 순위 종목(순위 순) 뒤 탈락 종목(code 오름차순).
        firm_days = [
            FirmDay("900002", None, 1),   # 탈락(NO_SCORE)
            FirmDay("000003", 0.8, 5),    # 2위 (score=0.8, n=5)
            FirmDay("000002", 0.8, 2),    # 3위 (score=0.8, n=2, code=000002)
            FirmDay("000001", 0.8, 2),    # 3위보다 앞: code 오름차순이므로 실제로 3위, 000002가 4위
            FirmDay("000010", 0.95, 1),   # 1위
            FirmDay("100001", 0.5, 10),   # 탈락(NO_QUOTE)
            FirmDay("000005", 0.7, 9),    # 5위
        ]
        quotes = {
            code: _quote(code)
            for code in ("000001", "000002", "000003", "000005", "000010")
        }
        decisions = select(
            firm_days,
            quotes,
            _market(),
            DECIDED_AT,
            SelectionParams(top_n=3),
        )

        assert [(d.code, d.reason, d.rank) for d in decisions] == [
            ("000010", Reason.SELECTED, 1),
            ("000003", Reason.SELECTED, 2),
            ("000001", Reason.SELECTED, 3),
            ("000002", Reason.RANK_CUTOFF, 4),
            ("000005", Reason.RANK_CUTOFF, 5),
            ("100001", Reason.NO_QUOTE, None),
            ("900002", Reason.NO_SCORE, None),
        ]


# ---------------------------------------------------------------------------
# 2. 수량(tick_size, ceil_to_tick, limit_price, plan_order, cap_quantity)
# ---------------------------------------------------------------------------


class TestSizing:
    @pytest.mark.parametrize(
        ("price", "expected"),
        [
            (1.0, 1),
            (1_999.99, 1),
            (2_000.0, 5),
            (4_999.99, 5),
            (5_000.0, 10),
            (19_999.99, 10),
            (20_000.0, 50),
            (49_999.99, 50),
            (50_000.0, 100),
            (199_999.99, 100),
            (200_000.0, 500),
            (499_999.99, 500),
            (500_000.0, 1_000),
            (1_234_567.0, 1_000),
        ],
    )
    def test_tick_size_boundaries(self, price: float, expected: int) -> None:
        assert tick_size(price) == expected

    @pytest.mark.parametrize(
        ("price", "expected"),
        [
            (1_999.0, 1_999),
            (1_999.1, 2_000),
            (2_000.0, 2_000),
            (2_000.1, 2_005),
            (4_996.0, 5_000),
            (5_000.0, 5_000),
            (5_001.0, 5_010),
            (19_991.0, 20_000),
            (20_000.0, 20_000),
            (20_001.0, 20_050),
            (49_951.0, 50_000),
            (50_000.0, 50_000),
            (50_001.0, 50_100),
            (199_901.0, 200_000),
            (200_000.0, 200_000),
            (200_001.0, 200_500),
            (499_501.0, 500_000),
            (500_000.0, 500_000),
            (500_001.0, 501_000),
            # 7000 * 1.03 == 7210.000000000001 -> -1e-9 보정으로 7210 유지
            (7_000.0 * 1.03, 7_210),
        ],
    )
    def test_ceil_to_tick(self, price: float, expected: int) -> None:
        result = ceil_to_tick(price)
        assert isinstance(result, int)
        assert result == expected

    def test_limit_price_and_upper_limit_cap(self) -> None:
        assert limit_price(10_000.0, 13_000.0, 0.03) == 10_300
        # 버퍼 적용가가 상한가를 넘으면 상한가로 잘린다.
        assert limit_price(12_800.0, 13_000.0, 0.03) == 13_000
        # 20,000원 이상 호가단위 50원 올림 확인
        assert limit_price(20_010.0, 26_000.0, 0.03) == 20_650

    def test_plan_order_normal_and_none_cases(self) -> None:
        params = SizingParams(capital=2_000_000, slots=3, limit_buffer=0.03)
        plan = plan_order("005930", 10_000.0, 13_000.0, params)
        # slot = 666666.666..., lp = 10300, qty = floor(666666.666... / 10300) = 64
        assert plan == OrderPlan(code="005930", limit_price=10_300, qty=64)
        assert plan.qty * plan.limit_price <= params.capital / params.slots

        # 한 주 가격이 한 칸 금액을 넘으면 None
        assert plan_order("005930", 700_000.0, 900_000.0, params) is None
        # lp <= 0이면 예외 없이 None
        assert plan_order("005930", 0.0, 13_000.0, params) is None
        assert plan_order("005930", -100.0, 13_000.0, params) is None
        assert plan_order("005930", 10_000.0, 0.0, params) is None
        assert plan_order("005930", 10_000.0, -50.0, params) is None

    def test_cap_quantity(self) -> None:
        assert cap_quantity(50, None, 0.10) == 50
        assert cap_quantity(50, 300, 0.10) == 30
        assert cap_quantity(20, 300, 0.10) == 20
        assert cap_quantity(50, 0, 0.10) == 0
        # 0.29 * 100 == 28.999999999999996 -> +1e-9 보정으로 29
        assert cap_quantity(50, 100, 0.29) == 29


# ---------------------------------------------------------------------------
# 3. 주문 상태(apply)
# ---------------------------------------------------------------------------

_VALID_STATE_EVENTS: set[tuple[OrderState, EventType]] = {
    (OrderState.INTENT, EventType.SEND),
    (OrderState.INTENT, EventType.BLOCK),
    (OrderState.SENT, EventType.ACK_ACCEPT),
    (OrderState.SENT, EventType.ACK_REJECT),
    (OrderState.SENT, EventType.TIMEOUT),
    (OrderState.SENT, EventType.FOUND),
    (OrderState.SENT, EventType.FILL),
    (OrderState.UNKNOWN, EventType.FOUND),
    (OrderState.UNKNOWN, EventType.ACK_ACCEPT),
    (OrderState.UNKNOWN, EventType.ACK_REJECT),
    (OrderState.UNKNOWN, EventType.NOT_FOUND),
    (OrderState.UNKNOWN, EventType.FILL),
    (OrderState.ACCEPTED, EventType.ACK_ACCEPT),
    (OrderState.ACCEPTED, EventType.FOUND),
    (OrderState.ACCEPTED, EventType.FILL),
    (OrderState.ACCEPTED, EventType.CANCEL_CONFIRMED),
    (OrderState.ACCEPTED, EventType.EXPIRE),
    (OrderState.PARTIAL, EventType.ACK_ACCEPT),
    (OrderState.PARTIAL, EventType.FOUND),
    (OrderState.PARTIAL, EventType.FILL),
    (OrderState.PARTIAL, EventType.CANCEL_CONFIRMED),
    (OrderState.PARTIAL, EventType.EXPIRE),
}


class TestStateMachine:
    @pytest.mark.parametrize(
        ("start_state", "event_type", "expected_state"),
        [
            (OrderState.INTENT, EventType.SEND, OrderState.SENT),
            (OrderState.INTENT, EventType.BLOCK, OrderState.BLOCKED),
            (OrderState.SENT, EventType.ACK_ACCEPT, OrderState.ACCEPTED),
            (OrderState.SENT, EventType.ACK_REJECT, OrderState.REJECTED),
            (OrderState.SENT, EventType.TIMEOUT, OrderState.UNKNOWN),
            (OrderState.SENT, EventType.FOUND, OrderState.ACCEPTED),
            (OrderState.UNKNOWN, EventType.FOUND, OrderState.ACCEPTED),
            (OrderState.UNKNOWN, EventType.ACK_ACCEPT, OrderState.ACCEPTED),
            (OrderState.UNKNOWN, EventType.ACK_REJECT, OrderState.REJECTED),
            (OrderState.UNKNOWN, EventType.NOT_FOUND, OrderState.INTENT),
            (OrderState.ACCEPTED, EventType.ACK_ACCEPT, OrderState.ACCEPTED),
            (OrderState.PARTIAL, EventType.ACK_ACCEPT, OrderState.PARTIAL),
            (OrderState.ACCEPTED, EventType.FOUND, OrderState.ACCEPTED),
            (OrderState.PARTIAL, EventType.FOUND, OrderState.PARTIAL),
        ],
    )
    def test_simple_transitions(
        self,
        start_state: OrderState,
        event_type: EventType,
        expected_state: OrderState,
    ) -> None:
        filled = 3 if start_state == OrderState.PARTIAL else 0
        status = OrderStatus(state=start_state, qty=10, filled_qty=filled)
        nxt = apply(status, OrderEvent(event_type))
        assert nxt == OrderStatus(
            state=expected_state,
            qty=10,
            filled_qty=filled,
            canceled_qty=0,
        )

    @pytest.mark.parametrize(
        "start_state",
        [OrderState.SENT, OrderState.UNKNOWN, OrderState.ACCEPTED, OrderState.PARTIAL],
    )
    def test_fill_partial_and_full(self, start_state: OrderState) -> None:
        initial_filled = 2 if start_state == OrderState.PARTIAL else 0
        status = OrderStatus(state=start_state, qty=10, filled_qty=initial_filled)

        # 부분 체결 -> PARTIAL
        part = apply(status, OrderEvent(EventType.FILL, qty=3))
        assert part == OrderStatus(
            state=OrderState.PARTIAL,
            qty=10,
            filled_qty=initial_filled + 3,
            canceled_qty=0,
        )

        # 남은 수량 전량 체결 -> FILLED
        full = apply(status, OrderEvent(EventType.FILL, qty=status.leaves))
        assert full == OrderStatus(
            state=OrderState.FILLED,
            qty=10,
            filled_qty=10,
            canceled_qty=0,
        )
        assert full.leaves == 0

    @pytest.mark.parametrize("start_state", [OrderState.ACCEPTED, OrderState.PARTIAL])
    def test_cancel_confirmed_partial_and_full(self, start_state: OrderState) -> None:
        initial_filled = 4 if start_state == OrderState.PARTIAL else 0
        status = OrderStatus(state=start_state, qty=10, filled_qty=initial_filled)

        # 부분 취소 -> 상태 유지(ACCEPTED면 ACCEPTED, PARTIAL이면 PARTIAL)
        part_cancel = apply(status, OrderEvent(EventType.CANCEL_CONFIRMED, qty=2))
        assert part_cancel == OrderStatus(
            state=start_state,
            qty=10,
            filled_qty=initial_filled,
            canceled_qty=2,
        )
        assert part_cancel.leaves == status.leaves - 2

        # 남은 수량 전량 취소 -> CANCELED (PARTIAL이었다면 filled_qty > 0 유지)
        full_cancel = apply(
            status, OrderEvent(EventType.CANCEL_CONFIRMED, qty=status.leaves)
        )
        assert full_cancel == OrderStatus(
            state=OrderState.CANCELED,
            qty=10,
            filled_qty=initial_filled,
            canceled_qty=status.leaves,
        )
        assert full_cancel.leaves == 0

    @pytest.mark.parametrize("start_state", [OrderState.ACCEPTED, OrderState.PARTIAL])
    def test_expire(self, start_state: OrderState) -> None:
        initial_filled = 3 if start_state == OrderState.PARTIAL else 0
        status = OrderStatus(
            state=start_state, qty=10, filled_qty=initial_filled, canceled_qty=2
        )
        expired = apply(status, OrderEvent(EventType.EXPIRE))
        assert expired == OrderStatus(
            state=OrderState.CANCELED,
            qty=10,
            filled_qty=initial_filled,
            canceled_qty=2 + status.leaves,
        )
        assert expired.leaves == 0

    @pytest.mark.parametrize("state", list(OrderState))
    @pytest.mark.parametrize("event_type", list(EventType))
    def test_all_invalid_state_event_pairs(
        self, state: OrderState, event_type: EventType
    ) -> None:
        if (state, event_type) in _VALID_STATE_EVENTS:
            return
        qty = 1 if event_type in (EventType.FILL, EventType.CANCEL_CONFIRMED) else 0
        # 종료 상태 포함, 표에 없는 모든 조합은 InvalidTransition이어야 한다.
        filled = 10 if state == OrderState.FILLED else (3 if state == OrderState.PARTIAL else 0)
        canceled = 10 if state == OrderState.CANCELED else 0
        status = OrderStatus(
            state=state, qty=10, filled_qty=filled, canceled_qty=canceled
        )
        with pytest.raises(InvalidTransition):
            apply(status, OrderEvent(event_type, qty=qty))

    @pytest.mark.parametrize("terminal", list(TERMINAL_STATES))
    @pytest.mark.parametrize("event_type", list(EventType))
    def test_terminal_states_reject_everything_even_with_leaves(
        self, terminal: OrderState, event_type: EventType
    ) -> None:
        status = OrderStatus(state=terminal, qty=10, filled_qty=0, canceled_qty=0)
        with pytest.raises(InvalidTransition):
            apply(status, OrderEvent(event_type, qty=1))

    @pytest.mark.parametrize("bad_qty", [-5, 0, 6, 10])
    @pytest.mark.parametrize(
        ("state", "event_type"),
        [
            (OrderState.SENT, EventType.FILL),
            (OrderState.UNKNOWN, EventType.FILL),
            (OrderState.ACCEPTED, EventType.FILL),
            (OrderState.PARTIAL, EventType.FILL),
            (OrderState.ACCEPTED, EventType.CANCEL_CONFIRMED),
            (OrderState.PARTIAL, EventType.CANCEL_CONFIRMED),
        ],
    )
    def test_quantity_bounds_rejected(
        self, state: OrderState, event_type: EventType, bad_qty: int
    ) -> None:
        # leaves = 10 - 3 - 2 = 5 -> 허용 범위는 1..5
        status = OrderStatus(state=state, qty=10, filled_qty=3, canceled_qty=2)
        with pytest.raises(InvalidTransition):
            apply(status, OrderEvent(event_type, qty=bad_qty))

    def test_multi_step_lifecycle_keeps_qty_constant(self) -> None:
        s = OrderStatus(state=OrderState.INTENT, qty=10)
        s = apply(s, OrderEvent(EventType.SEND))
        s = apply(s, OrderEvent(EventType.TIMEOUT))
        s = apply(s, OrderEvent(EventType.NOT_FOUND))
        assert s.state == OrderState.INTENT
        s = apply(s, OrderEvent(EventType.SEND))
        s = apply(s, OrderEvent(EventType.FOUND))
        assert s.state == OrderState.ACCEPTED
        s = apply(s, OrderEvent(EventType.CANCEL_CONFIRMED, qty=2))
        assert s == OrderStatus(state=OrderState.ACCEPTED, qty=10, filled_qty=0, canceled_qty=2)
        s = apply(s, OrderEvent(EventType.FILL, qty=3))
        assert s == OrderStatus(state=OrderState.PARTIAL, qty=10, filled_qty=3, canceled_qty=2)
        s = apply(s, OrderEvent(EventType.ACK_ACCEPT))
        assert s == OrderStatus(state=OrderState.PARTIAL, qty=10, filled_qty=3, canceled_qty=2)
        s = apply(s, OrderEvent(EventType.EXPIRE))
        assert s == OrderStatus(state=OrderState.CANCELED, qty=10, filled_qty=3, canceled_qty=7)
        assert s.leaves == 0
