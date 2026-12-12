"""시가 실행: 전일 종가에 산 종목을 시가 단일가에 판다.

08:20쯤 시작해 09:01쯤 끝난다(시가가 늦게 정해지는 종목이 있으면 09:10까지 기다린다).
무엇을 팔지는 원장에서 읽는다. 전날 프로세스가 어떻게 끝났든 원장에 남은 보유분이 곧 오늘 팔 것이다.

시각표(기본값)
    08:40:05  시장가 매도 전송(KRX 시가 단일가)
    09:00:20  시가와 거래량 확인, 대조
    09:10:00  그때까지 시가가 없는 종목은 미체결로 기록하고 끝낸다

끝나면 전일 기록에 매도 결과와 손익을 덧붙인다. 한 날짜의 기록이 '결정 → 매수 → 매도'의 한 바퀴가 된다.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, time, timedelta

from newslive.oms.types import OrderState, OrderType, Side
from newslive.session.close import safe_closes, save_private, watch_auction
from newslive.session.runtime import Runtime

log = logging.getLogger(__name__)
_WORKING = (OrderState.ACCEPTED, OrderState.PARTIAL)


@dataclass(frozen=True)
class OpenTimes:
    order: time = time(8, 40, 5)
    last_quote: time = time(8, 59, 50)
    first_check: time = time(9, 0, 20)
    give_up: time = time(9, 10, 0)
    auction_poll_s: int = 120
    retry_s: int = 20


def _bp(x: float | None) -> float | None:
    return None if x is None else round(x * 1e4, 2)


async def run_open(rt: Runtime, day: date, times: OpenTimes = OpenTimes()) -> dict:
    s, clock, service = rt.settings, rt.clock, rt.service
    await service.recover(day)
    if await rt.trading_day(day) is False:   # 확인하지 못한 경우에는 진행한다. 매도는 막지 않는다
        log.info("%s: 휴장일", day)
        return {"skipped": "휴장일"}

    held = rt.ledger.positions()
    prev_day = rt.journal.latest_before(day)
    prev = rt.journal.read(prev_day, "decision") if prev_day else None
    prev_result = (rt.journal.read(prev_day, "result") if prev_day else None) or {}
    # 주문을 내지 못한 종목도 시가를 기록한다. '규칙대로 다 샀다면'의 성과를 실제 성과와 나란히 보기 위해서다
    paper_codes = [p["code"] for p in prev["plans"]] if prev and "paper" not in prev_result else []
    codes = sorted(set(held) | set(paper_codes))
    if not codes:
        return {"skipped": "팔 것이 없다"}

    notes: list[str] = []
    broker = await rt.driver.positions() if held else {}
    await clock.sleep_until(rt.when(day, times.order))
    ids: dict[str, str] = {}
    for code, qty in sorted(held.items()):
        have = broker.get(code, 0)
        if have < qty:
            notes.append(f"{code}: 원장 보유 {qty}주, 브로커 보유 {have}주")
        if min(qty, have) < 1:
            continue
        rec = await service.submit(day, code, Side.SELL, min(qty, have), OrderType.MARKET)
        ids[code] = rec.client_order_id
        log.info("매도 %s %d주 시장가 → %s", code, rec.qty, rec.state.value)

    series, expected = await watch_auction(rt, sorted(held), rt.when(day, times.last_quote), times.auction_poll_s)

    await clock.sleep_until(rt.when(day, times.first_check))
    settle = getattr(rt.driver, "settle_auction", None)
    opened: dict[str, tuple[float, int]] = {}
    while True:
        try:
            prices = await rt.market.opens(codes)
        except Exception as exc:
            log.warning("시가 조회 실패: %s", exc)
            prices = {}
        volumes = await safe_closes(rt, [c for c in prices if c not in opened])
        fresh = {}
        for code, price in prices.items():
            if code in opened or price <= 0:
                continue
            # 시가 단일가 거래량: 직전 예상 체결 수량이 있으면 그 값, 없으면 확인 시점의 누적 거래량(조금 크게 잡힌다)
            volume = expected.get(code, {}).get("expected_qty") or volumes.get(code, (0.0, 0))[1]
            fresh[code] = (price, int(volume))
        opened.update(fresh)
        if settle is not None and fresh:
            await settle(fresh, clock.now(), expire_buys=False)
        if len(opened) == len(codes) or clock.now() >= rt.when(day, times.give_up):
            break
        await clock.sleep_until(min(clock.now() + timedelta(seconds=times.retry_s), rt.when(day, times.give_up)))

    for code, cid in ids.items():
        rec = rt.ledger.get(cid)
        if code not in opened and rec is not None and rec.state in _WORKING:
            notes.append(f"{code}: {times.give_up:%H:%M}까지 시가가 정해지지 않았다")
            if settle is not None:
                await service.reduce(cid, 0)   # 모의 체결에서는 주문을 거둔다. 남은 보유분은 다음 거래일에 다시 판다
    problems = await service.reconcile(day, final=False)

    sells = []
    for code, cid in ids.items():
        rec, buy = rt.ledger.get(cid), rt.ledger.last_buy(code, day)
        open_price = opened.get(code, (None, None))[0]
        sell_avg, buy_avg = (rec.avg_price if rec else None), (buy.avg_price if buy else None)
        qty = rec.filled_qty if rec else 0
        done = bool(qty and sell_avg and buy_avg)
        sells.append({
            "code": code, "name": rt.name(code), "buy_date": buy.day.isoformat() if buy else None, "qty": qty,
            "state": rec.state.value if rec else "MISSING", "buy_avg": buy_avg, "sell_avg": sell_avg, "open": open_price,
            "open_volume": opened.get(code, (None, None))[1],
            "slippage_bp": _bp(sell_avg / open_price - 1) if sell_avg and open_price else None,
            "ret_gross_bp": _bp(sell_avg / buy_avg - 1) if done else None,
            "pnl_net": round(qty * (sell_avg * (1 - s.limits.sell_fee) - buy_avg * (1 + s.limits.buy_fee))) if done else None,
        })

    out = {"sell_date": day.isoformat(), "sells": sells, "sell_notes": notes, "sell_reconcile_problems": problems}
    save_private(rt, f"auction_open_{day.isoformat()}.json", series)
    touched: set[date] = set()
    for buy_date in sorted({x["buy_date"] for x in sells if x["buy_date"]}):
        rows = [x for x in sells if x["buy_date"] == buy_date]
        rt.journal.write_result(date.fromisoformat(buy_date), {
            **out, "sells": rows,
            "sell_value": round(sum((x["sell_avg"] or 0) * x["qty"] for x in rows)),
            "pnl_net": sum(x["pnl_net"] or 0 for x in rows),
        })
        touched.add(date.fromisoformat(buy_date))

    if prev_day and paper_codes:
        # 가상 성과: 전일 선정 종목을 모두 종가에 사서 오늘 시가에 팔았다면(백테스트와 같은 가정, 비용 포함)
        closes = prev_result.get("closes", {})
        cost = s.limits.buy_fee + s.limits.sell_fee
        paper = [{"code": c, "close": closes.get(c, {}).get("close"), "open": opened.get(c, (None, None))[0]} for c in paper_codes]
        for row in paper:
            row["ret_net_bp"] = _bp(row["open"] / row["close"] - 1 - cost) if row["open"] and row["close"] else None
        known = [r["ret_net_bp"] for r in paper if r["ret_net_bp"] is not None]
        rt.journal.write_result(prev_day, {
            "paper": paper,
            # 한 칸은 자본의 1/slots이므로, 빈 칸은 수익률 0으로 들어간다
            "paper_ret_bp": round(sum(known) / s.sizing.slots, 2) if len(known) == len(paper) else None,
        })
        touched.add(prev_day)

    rt.journal.rebuild_index()
    for d in sorted(touched):
        rt.publish(d, ["result.json"], f"journal: {d.isoformat()} open ({day.isoformat()})")
    return out
