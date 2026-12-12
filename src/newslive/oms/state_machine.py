"""주문 상태 전이. 규칙은 `docs/spec.md` 3절.

상태는 이 함수로만 바뀐다. 표에 없는 전이는 조용히 넘기지 않고 예외를 낸다.
원장과 브로커가 어긋났다는 신호이므로 호출한 쪽에서 주문을 멈추고 알려야 한다.
"""
from __future__ import annotations

from dataclasses import replace

from newslive.oms.types import TERMINAL_STATES, EventType, InvalidTransition, OrderEvent, OrderState, OrderStatus

S, E = OrderState, EventType

# 수량이 바뀌지 않는 전이
_SIMPLE: dict[tuple[OrderState, EventType], OrderState] = {
    (S.INTENT, E.SEND): S.SENT,
    (S.INTENT, E.BLOCK): S.BLOCKED,
    (S.SENT, E.ACK_ACCEPT): S.ACCEPTED,
    (S.SENT, E.ACK_REJECT): S.REJECTED,
    (S.SENT, E.TIMEOUT): S.UNKNOWN,
    (S.SENT, E.FOUND): S.ACCEPTED,
    (S.UNKNOWN, E.FOUND): S.ACCEPTED,
    (S.UNKNOWN, E.ACK_ACCEPT): S.ACCEPTED,
    (S.UNKNOWN, E.ACK_REJECT): S.REJECTED,
    (S.UNKNOWN, E.NOT_FOUND): S.INTENT,
    # 접수 통보가 두 번 오거나 조회로 다시 확인된 경우
    (S.ACCEPTED, E.ACK_ACCEPT): S.ACCEPTED,
    (S.PARTIAL, E.ACK_ACCEPT): S.PARTIAL,
    (S.ACCEPTED, E.FOUND): S.ACCEPTED,
    (S.PARTIAL, E.FOUND): S.PARTIAL,
}
# 체결 통보는 주문 응답보다 먼저 올 수 있어 SENT·UNKNOWN에서도 받는다
_FILLABLE = frozenset({S.SENT, S.UNKNOWN, S.ACCEPTED, S.PARTIAL})
_WORKING = frozenset({S.ACCEPTED, S.PARTIAL})


def apply(status: OrderStatus, event: OrderEvent) -> OrderStatus:
    state, kind = status.state, event.type
    if state in TERMINAL_STATES:
        raise InvalidTransition(f"{state.value}는 종료 상태다: {kind.value}")

    nxt = _SIMPLE.get((state, kind))
    if nxt is not None:
        return replace(status, state=nxt)

    if kind is E.FILL and state in _FILLABLE:
        _check_qty(status, event)
        filled = status.filled_qty + event.qty
        done = status.qty - filled - status.canceled_qty == 0
        return replace(status, state=S.FILLED if done else S.PARTIAL, filled_qty=filled)

    if kind is E.CANCEL_CONFIRMED and state in _WORKING:
        _check_qty(status, event)
        canceled = status.canceled_qty + event.qty
        done = status.qty - status.filled_qty - canceled == 0
        return replace(status, state=S.CANCELED if done else state, canceled_qty=canceled)

    if kind is E.EXPIRE and state in _WORKING:
        return replace(status, state=S.CANCELED, canceled_qty=status.canceled_qty + status.leaves)

    raise InvalidTransition(f"{state.value}에서 {kind.value}는 허용되지 않는다")


def _check_qty(status: OrderStatus, event: OrderEvent) -> None:
    if not 1 <= event.qty <= status.leaves:
        raise InvalidTransition(f"{event.type.value} 수량 {event.qty}이 남은 수량 {status.leaves}을 벗어난다")
