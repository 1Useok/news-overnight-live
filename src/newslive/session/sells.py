"""매도 결과를 산 날의 기록에 붙인다.

매도 주문과 체결은 원장에 있다. 이 함수는 원장을 읽어 기록을 다시 쓸 뿐이므로 몇 번을 불러도 결과가 같다.
시가 실행이 체결 뒤, 기록을 쓰기 전에 죽었어도 다시 실행하면 빠진 매도 내용이 채워진다.
"""
from __future__ import annotations

from datetime import date

from newslive.oms.types import Side
from newslive.session.runtime import Runtime


def _bp(x: float | None) -> float | None:
    return None if x is None else round(x * 1e4, 2)


def record_sells(rt: Runtime, day: date, opened: dict[str, tuple[float, int]] | None = None, *,
                 notes: list[str] | None = None, problems: list[str] | None = None) -> tuple[list[dict], set[date]]:
    """`day`에 낸 매도 주문을 종목별 매수일의 결과 기록에 반영한다. (오늘의 매도 행, 고친 기록의 날짜들)을 돌려준다.

    한 매수일의 종목들이 여러 날에 나뉘어 팔릴 수 있다(시가가 정해지지 않은 종목은 다음 거래일에 판다).
    그래서 다른 날에 판 행은 그대로 두고 오늘의 행만 바꿔 넣은 뒤 합계를 다시 낸다.
    """
    fee = rt.settings.limits
    today = day.isoformat()
    rows: list[dict] = []
    for rec in rt.ledger.orders(day):
        if rec.side is not Side.SELL:
            continue
        buy = rt.ledger.last_buy(rec.code, day)
        open_price, open_volume = (opened or {}).get(rec.code, (None, None))
        sell_avg, buy_avg, qty = rec.avg_price, (buy.avg_price if buy else None), rec.filled_qty
        done = bool(qty and sell_avg and buy_avg)
        rows.append({
            "code": rec.code, "name": rt.name(rec.code), "buy_date": buy.day.isoformat() if buy else None, "sell_date": today,
            "order_qty": rec.qty, "qty": qty, "state": rec.state.value, "buy_avg": buy_avg, "sell_avg": sell_avg,
            "open": open_price, "open_volume": open_volume,
            "slippage_bp": _bp(sell_avg / open_price - 1) if sell_avg and open_price else None,
            "ret_gross_bp": _bp(sell_avg / buy_avg - 1) if done else None,
            "pnl_net": round(qty * (sell_avg * (1 - fee.sell_fee) - buy_avg * (1 + fee.buy_fee))) if done else None,
        })

    touched: set[date] = set()
    for buy_date in sorted({x["buy_date"] for x in rows if x["buy_date"]}):
        prev = rt.journal.read(date.fromisoformat(buy_date), "result") or {}
        earlier = prev.get("sells", [])
        if opened is None:
            # 장중에 다시 부른 경우에는 시가를 새로 알 수 없다. 아침에 적어 둔 값을 이어 쓴다
            known = {x["code"]: x for x in earlier if x.get("sell_date", prev.get("sell_date")) == today and x.get("open")}
            for x in rows:
                if (old := known.get(x["code"])) is not None:
                    x["open"], x["open_volume"] = old["open"], old.get("open_volume")
                    x["slippage_bp"] = _bp(x["sell_avg"] / x["open"] - 1) if x["sell_avg"] else None
        kept = [x for x in earlier if x.get("sell_date", prev.get("sell_date")) != today]
        merged = kept + [x for x in rows if x["buy_date"] == buy_date]
        settled = [x["pnl_net"] for x in merged if x.get("pnl_net") is not None]
        payload: dict = {
            "sell_date": today, "sells": merged,
            "sell_value": round(sum((x.get("sell_avg") or 0) * x.get("qty", 0) for x in merged)),
            "pnl_net": sum(settled) if settled else None,   # 하나도 팔지 못했으면 0이 아니라 '없음'이다
        }
        if notes is not None:
            payload["sell_notes"] = notes
        if problems is not None:
            payload["sell_reconcile_problems"] = problems
        rt.journal.write_result(date.fromisoformat(buy_date), payload)
        touched.add(date.fromisoformat(buy_date))
    return rows, touched
