"""주문 경로의 공통 타입.

세 가지를 타입에서부터 구분한다.
- 시장 시세(`AuctionQuote`): 남의 호가와 예상 체결. 주문 상태를 바꾸지 않는다.
- 주문 명령(`OrderRequest`): 내가 브로커에 보내는 것.
- 체결 보고(`ExecutionReport`): 내 주문에 대해 브로커가 알려 주는 것. 원장은 이것으로만 바뀐다.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class OrderType(str, Enum):
    LIMIT = "LIMIT"
    MARKET = "MARKET"


class OrderState(str, Enum):
    INTENT = "INTENT"        # 결정만 기록됨. 아직 보내지 않음
    BLOCKED = "BLOCKED"      # 사전 점검에서 막힘(종료)
    SENT = "SENT"            # 전송함. 응답 대기
    UNKNOWN = "UNKNOWN"      # 응답을 못 받음. 접수됐는지 모름
    ACCEPTED = "ACCEPTED"    # 브로커가 접수함
    PARTIAL = "PARTIAL"      # 일부 체결
    FILLED = "FILLED"        # 남은 수량 없이 체결(종료)
    REJECTED = "REJECTED"    # 브로커가 거부(종료)
    CANCELED = "CANCELED"    # 남은 수량이 취소되거나 장 종료로 소멸(종료)


TERMINAL_STATES = frozenset({OrderState.BLOCKED, OrderState.FILLED, OrderState.REJECTED, OrderState.CANCELED})


class EventType(str, Enum):
    SEND = "SEND"
    BLOCK = "BLOCK"
    ACK_ACCEPT = "ACK_ACCEPT"
    ACK_REJECT = "ACK_REJECT"
    TIMEOUT = "TIMEOUT"
    FOUND = "FOUND"                    # 조회해 보니 브로커에 있음
    NOT_FOUND = "NOT_FOUND"            # 조회해 보니 브로커에 없음
    FILL = "FILL"                      # qty만큼 체결
    CANCEL_CONFIRMED = "CANCEL_CONFIRMED"  # qty만큼 취소 확인
    EXPIRE = "EXPIRE"                  # 장 종료로 남은 수량 소멸


@dataclass(frozen=True)
class OrderEvent:
    type: EventType
    qty: int = 0


@dataclass(frozen=True)
class OrderStatus:
    """상태 기계가 다루는 최소 상태."""

    state: OrderState
    qty: int
    filled_qty: int = 0
    canceled_qty: int = 0

    @property
    def leaves(self) -> int:
        return self.qty - self.filled_qty - self.canceled_qty


class InvalidTransition(Exception):
    pass


@dataclass(frozen=True)
class OrderRequest:
    client_order_id: str          # 전략-날짜-방향-종목. 같은 의도는 항상 같은 값
    code: str
    side: Side
    qty: int
    order_type: OrderType
    limit_price: int | None = None
    exchange: str = "KRX"         # 단일가 매매는 KRX로 고정한다


class PlaceStatus(str, Enum):
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    TIMEOUT = "TIMEOUT"           # 응답을 받지 못함. 접수 여부를 조회로 확인해야 한다
    NOT_SENT = "NOT_SENT"         # 요청이 나가지 않았음이 확실함(인증 실패 등). 다시 보낼 수 있다


@dataclass(frozen=True)
class PlaceResult:
    status: PlaceStatus
    broker_order_id: str = ""
    broker_org_no: str = ""       # 정정·취소 때 필요한 주문 조직번호
    code: str = ""                # 거부 코드
    message: str = ""


class ReportKind(str, Enum):
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    FILL = "FILL"
    CANCELED = "CANCELED"


@dataclass(frozen=True)
class ExecutionReport:
    kind: ReportKind
    broker_order_id: str
    code: str
    side: Side
    qty: int                      # FILL: 이번 체결 수량, CANCELED: 취소된 수량, 그 외: 주문 수량
    price: float                  # FILL: 체결가. 그 외 0
    ts: datetime
    exec_id: str = ""             # 같은 보고가 두 번 와도 한 번만 반영하기 위한 값


@dataclass(frozen=True)
class BrokerOrder:
    """브로커 조회로 본 주문 한 건."""

    broker_order_id: str
    code: str
    side: Side
    qty: int
    filled_qty: int
    avg_price: float
    canceled_qty: int = 0         # 취소가 확인된 수량. 일부만 취소된 주문은 나머지가 아직 살아 있다
    org_no: str = ""              # 정정·취소 때 필요한 주문 조직번호

    @property
    def canceled(self) -> bool:
        return self.canceled_qty > 0


@dataclass(frozen=True)
class AuctionQuote:
    """단일가 시간대의 예상 체결."""

    code: str
    expected_price: float
    expected_qty: int             # 예상 체결 수량
    total_ask_qty: int
    total_bid_qty: int
    ts: datetime
