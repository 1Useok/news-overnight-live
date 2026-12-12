"""주문 전 점검과 차단 스위치.

원칙은 두 가지다. 매수는 의심스러우면 하지 않는다. 매도는 막지 않는다(보유분을 줄이는 주문이므로).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path

from newslive.oms.ledger import Ledger
from newslive.oms.types import OrderRequest, OrderState, OrderType, Side


class KillSwitch:
    """신규 매수를 막는 스위치. 두 가지 방법으로 켜진다.

    - 사람이 실행 폴더에 `KILL` 파일을 만든다.
    - 시스템이 이상(원장과 브로커 불일치, 허용되지 않는 상태 전이)을 발견해 스스로 켠다.
    한 번 켜지면 프로세스가 다시 떠도 켜진 채로 남는다. 원인을 확인한 사람이 파일을 지워야 풀린다.
    """

    def __init__(self, manual_file: Path, state_file: Path) -> None:
        self._manual, self._state = manual_file, state_file

    def reason(self) -> str | None:
        if self._manual.exists():
            return "수동 정지 파일"
        if self._state.exists():
            try:
                return json.loads(self._state.read_text(encoding="utf-8")).get("reason", "알 수 없는 사유")
            except (ValueError, AttributeError, OSError):
                return "차단 기록을 읽을 수 없다"   # 읽지 못하면 켜진 것으로 본다
        return None

    def activate(self, reason: str, now: datetime) -> None:
        if self._state.exists():
            return   # 처음 켜진 사유를 덮어쓰지 않는다
        self._state.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._state.with_name(self._state.name + ".tmp")
        tmp.write_text(json.dumps({"reason": reason, "at": now.isoformat()}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self._state)


@dataclass(frozen=True)
class RiskLimits:
    capital: float = 2_000_000
    slots: int = 3
    max_notional_ratio: float = 1.05      # 한 주문 금액은 칸 금액의 이 배수 이하
    max_buys_per_day: int = 3
    buy_from: time = time(15, 20, 5)      # 이보다 일찍 보내면 접속매매에서 바로 체결될 수 있다
    buy_until: time = time(15, 29, 30)
    sell_from: time = time(8, 40, 0)      # 이보다 일찍 보내면 장전 시간외 종가 매매와 섞일 수 있다
    sell_until: time = time(15, 20, 0)
    pause_loss: float = -0.10             # 누적 손익이 자본의 이 비율 이하이면 신규 매수 정지
    buy_fee: float = 0.00015
    sell_fee: float = 0.00215


class PreTrade:
    def __init__(self, ledger: Ledger, kill_switch: KillSwitch, limits: RiskLimits = RiskLimits()) -> None:
        self._ledger, self._kill, self._limits = ledger, kill_switch, limits

    def check(self, req: OrderRequest, day: date, now: datetime) -> str | None:
        """막아야 하면 사유를, 통과면 None을 돌려준다."""
        lim, t = self._limits, now.timetz().replace(tzinfo=None)
        if now.date() != day:
            return f"거래일 {day}의 주문을 {now.date()}에 보내려 함"
        if req.exchange != "KRX":
            return f"거래소 {req.exchange}: 단일가 매매는 KRX로만 낸다"
        if req.qty < 1:
            return "수량이 1 미만"

        if req.side is Side.SELL:
            if not lim.sell_from <= t <= lim.sell_until:
                return f"매도 시간 창({lim.sell_from}~{lim.sell_until}) 밖"
            # 이미 내놓은 매도 주문의 남은 수량은 다시 팔 수 없다
            free = self._ledger.positions().get(req.code, 0) - self._ledger.on_offer(req.code, day)
            return None if req.qty <= free else f"매도 수량 {req.qty}이 팔 수 있는 수량 {free}보다 많다"

        if (reason := self._kill.reason()) is not None:
            return f"차단 스위치: {reason}"
        if not lim.buy_from <= t <= lim.buy_until:
            return f"매수 시간 창({lim.buy_from}~{lim.buy_until}) 밖"
        if req.order_type is not OrderType.LIMIT or not req.limit_price:
            return "매수는 지정가로만 낸다"
        slot = lim.capital / lim.slots
        if req.qty * req.limit_price > slot * lim.max_notional_ratio:
            return f"주문 금액 {req.qty * req.limit_price:,}원이 칸 금액의 {lim.max_notional_ratio:.0%}를 넘는다"
        dead = (OrderState.BLOCKED, OrderState.REJECTED)
        buys = [o for o in self._ledger.orders(day)
                if o.side is Side.BUY and o.state not in dead and o.client_order_id != req.client_order_id]
        if len(buys) >= lim.max_buys_per_day:
            return f"하루 매수 {lim.max_buys_per_day}종목 한도"
        pnl = self._ledger.cumulative_pnl(lim.buy_fee, lim.sell_fee)
        if pnl <= lim.pause_loss * lim.capital:
            return f"누적 손익 {pnl:,.0f}원: 정지 기준({lim.pause_loss:.0%}) 이하"
        return None
