"""시가 실행: 전일 종가에 산 종목을 시가 단일가에 판다.

08:20쯤 시작해 09:01쯤 끝난다(시가가 늦게 정해지는 종목이 있으면 09:10까지 기다린다).
무엇을 팔지는 원장에서 읽는다. 전날 프로세스가 어떻게 끝났든 원장에 남은 보유분이 곧 오늘 팔 것이다.

시각표(기본값)
    08:40:05  시장가 매도 전송(KRX 시가 단일가)
    09:00:20  시가와 거래량 확인, 대조
    09:10:00  그때까지 시가가 없는 종목은 미체결로 기록하고 끝낸다

매도는 보유분을 줄이는 주문이라 막지 않고, 실패하면 다시 시도한다.
- 응답을 받지 못했으면 브로커에 조회해, 접수돼 있으면 그대로 두고 없으면 다시 보낸다.
- 거부되거나 차단된 채 끝난 주문이 있으면, 다시 실행했을 때 새 식별자로 한 번 더 낸다(하루 3회까지).

끝나면 전일 기록에 매도 결과와 손익을 덧붙인다. 한 날짜의 기록이 '결정 → 매수 → 매도'의 한 바퀴가 된다.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, time, timedelta

from newslive.oms.ledger import OrderRecord
from newslive.oms.types import TERMINAL_STATES, OrderState, OrderType, Side
from newslive.session.close import safe_closes, save_private, watch_auction
from newslive.session.runtime import Runtime
from newslive.session.sells import _bp, record_sells

log = logging.getLogger(__name__)
_WORKING = (OrderState.ACCEPTED, OrderState.PARTIAL)
_NOT_AT_BROKER = (OrderState.INTENT, OrderState.UNKNOWN)
_AUCTION_AT = time(9, 0, 0)
MAX_SELL_ORDERS_PER_DAY = 3   # 종목당. 거부된 매도를 같은 날 다시 낼 수 있는 횟수의 상한
SEND_RETRIES = 5


@dataclass(frozen=True)
class OpenTimes:
    order: time = time(8, 40, 5)
    last_quote: time = time(8, 59, 50)
    first_check: time = time(9, 0, 20)
    give_up: time = time(9, 10, 0)
    auction_poll_s: int = 120
    retry_s: int = 20
    send_retry_s: int = 3


async def _sell(rt: Runtime, day: date, code: str, qty: int, times: OpenTimes) -> OrderRecord | None:
    """시장가 매도 한 건을 접수될 때까지 챙긴다."""
    clock, service = rt.clock, rt.service
    # 늦게 시작한 날에도 다시 시도할 시간은 준다
    deadline = max(rt.when(day, times.last_quote), clock.now() + timedelta(seconds=60))
    for attempt in range(1, MAX_SELL_ORDERS_PER_DAY + 1):
        earlier = rt.ledger.get(service.client_order_id(day, Side.SELL, code, attempt))
        if earlier is not None and earlier.state in TERMINAL_STATES:
            continue   # 앞선 실행에서 거부·차단·취소로 끝난 주문. 다음 식별자로 다시 낸다
        rec = await service.submit(day, code, Side.SELL, qty, OrderType.MARKET, attempt=attempt)
        for _ in range(SEND_RETRIES):
            if rec.state not in _NOT_AT_BROKER or clock.now() >= deadline:
                break
            await clock.sleep_until(clock.now() + timedelta(seconds=times.send_retry_s))
            try:
                await service.resolve_unknown(day)   # 접수돼 있으면 이어 붙이고, 없으면 '보내기 전'으로 되돌린다
            except Exception as exc:
                log.warning("주문 조회 실패 %s: %s", code, exc)
                continue
            rec = await service.submit(day, code, Side.SELL, qty, OrderType.MARKET, attempt=attempt)
        return rec
    return None


async def _gap_between(rt: Runtime, earlier: date, later: date) -> bool:
    """두 날짜 사이에 거래일이 끼어 있거나 그 여부를 확인하지 못했으면 True."""
    d = earlier + timedelta(days=1)
    while d < later:
        if await rt.trading_day(d) is not False:
            return True
        d += timedelta(days=1)
    return False


async def run_open(rt: Runtime, day: date, times: OpenTimes = OpenTimes()) -> dict:
    s, clock, service = rt.settings, rt.clock, rt.service
    await service.recover(day)
    tradable = await rt.trading_day(day)
    if tradable is False:   # 확인하지 못한 경우에는 진행한다. 매도는 막지 않는다
        log.info("%s: 휴장일", day)
        return {"skipped": "휴장일"}
    # 다시 실행된 경우에는 앞선 실행이 낸 주문의 체결을 먼저 원장에 반영해야 남은 보유분이 맞다.
    # 처음 실행이어도 계좌를 본다. 어제 체결을 놓쳐 원장이 모르는 보유분이 있으면 여기서 드러난다
    mismatch: list[str] = []
    try:
        mismatch = await service.reconcile(day, final=False)
    except Exception as exc:   # 대조를 못 했다고 매도를 미루지는 않는다
        if rt.ledger.orders(day):
            raise
        log.warning("시작할 때 계좌를 대조하지 못했다: %s", exc)
    if mismatch:
        log.error("계좌와 원장이 맞지 않는다: %s", mismatch)

    held = rt.ledger.positions()
    prev_day = rt.journal.latest_before(day)
    prev = rt.journal.read(prev_day, "decision") if prev_day else None
    prev_result = (rt.journal.read(prev_day, "result") if prev_day else None) or {}
    # 주문을 내지 못한 종목도 시가를 기록한다. '규칙대로 다 샀다면'의 성과를 실제 성과와 나란히 보기 위해서다
    paper_codes = [p["code"] for p in prev["plans"]] if prev and "paper" not in prev_result else []
    already = {o.code for o in rt.ledger.orders(day) if o.side is Side.SELL}
    if not held and not paper_codes:
        if already:   # 매도는 끝났다. 기록에 빠진 것이 있으면 채운다
            _, touched = record_sells(rt, day)
            rt.refresh()
            for d in sorted(touched):
                await rt.publish(d, ["result.json"], f"journal: {d.isoformat()} open ({day.isoformat()})")
        return {"skipped": "팔 것이 없다", "account_mismatch": mismatch}
    codes = sorted(set(held) | set(paper_codes) | already)

    notes: list[str] = []
    broker = await rt.driver.positions() if held else {}
    await clock.sleep_until(rt.when(day, times.order))
    for code, qty in sorted(held.items()):
        have = broker.get(code, 0)
        if have < qty:
            notes.append(f"{code}: 원장 보유 {qty}주, 브로커 보유 {have}주")
        if min(qty, have) < 1:
            continue
        rec = await _sell(rt, day, code, min(qty, have), times)
        if rec is None:
            notes.append(f"{code}: 오늘 낼 수 있는 매도 주문 {MAX_SELL_ORDERS_PER_DAY}건을 모두 썼다")
        else:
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
            await settle(fresh, clock.now(), side=Side.SELL, auction_at=rt.when(day, _AUCTION_AT))
        if len(opened) == len(codes) or clock.now() >= rt.when(day, times.give_up):
            break
        await clock.sleep_until(min(clock.now() + timedelta(seconds=times.retry_s), rt.when(day, times.give_up)))

    problems: list[str] = []
    if settle is None:
        problems = await service.reconcile(day, final=False)   # 통보가 빠졌더라도 조회로 체결을 채운 뒤에 판단한다
    for rec in [o for o in rt.ledger.orders(day) if o.side is Side.SELL]:
        if rec.state in _WORKING:
            if rec.code not in opened:
                notes.append(f"{rec.code}: {times.give_up:%H:%M}까지 시가가 정해지지 않았다")
            else:
                notes.append(f"{rec.code}: 시가 단일가에서 {rec.qty}주 중 {rec.filled_qty}주만 체결됐다")
            if settle is not None:
                # 모의 체결은 단일가만 흉내 낸다. 남은 주문을 거두고, 남은 보유분은 다음 거래일 시가에 다시 판다
                await service.reduce(rec.client_order_id, 0)
        elif rec.state in _NOT_AT_BROKER:
            notes.append(f"{rec.code}: 매도 주문이 접수되지 않았다({rec.state.value})")
        elif rec.state in (OrderState.REJECTED, OrderState.BLOCKED):
            notes.append(f"{rec.code}: 매도 주문이 {'거부' if rec.state is OrderState.REJECTED else '차단'}됐다")
    if settle is not None:
        problems = await service.reconcile(day, final=False)

    sells, touched = record_sells(rt, day, opened, notes=notes, problems=problems)
    unsold = rt.ledger.positions()
    if unsold:
        log.error("팔지 못한 보유분: %s", unsold)
    out = {"sell_date": day.isoformat(), "sells": sells, "sell_notes": notes, "sell_reconcile_problems": problems, "unsold": unsold,
           "account_mismatch": mismatch}
    save_private(rt, f"auction_open_{day.isoformat()}.json", series)

    if prev_day and paper_codes:
        # 가상 성과: 전일 선정 종목을 모두 종가에 사서 오늘 시가에 팔았다면(백테스트와 같은 가정, 비용 포함)
        closes = prev_result.get("closes", {})
        cost = s.limits.buy_fee + s.limits.sell_fee
        if await _gap_between(rt, prev_day, day):
            # 선정 다음 거래일의 시가를 놓쳤다. 며칠 뒤의 시가로 하룻밤 수익률을 만들지 않는다
            paper = [{"code": c, "close": closes.get(c, {}).get("close"), "open": None, "ret_net_bp": None} for c in paper_codes]
            rt.journal.write_result(prev_day, {"paper": paper, "paper_ret_bp": None, "paper_note": "다음 거래일 시가를 기록하지 못했다"})
            touched.add(prev_day)
        elif opened or tradable is True:   # 시가를 하나도 못 받았고 거래일인지도 모르면 쓰지 않고 다음 실행에 맡긴다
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

    rt.refresh()
    for d in sorted(touched):
        await rt.publish(d, ["result.json"], f"journal: {d.isoformat()} open ({day.isoformat()})")
    return out
