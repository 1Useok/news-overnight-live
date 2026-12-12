"""종가 실행: 마지막 수집 → 점수 → 선정 → 결정 기록 → 종가 단일가 매수 → 대조 → 결과 기록.

하루에 한 번 14:55쯤 시작해 15:31쯤 끝난다. 어느 단계에서 죽어도 같은 명령을 다시 실행하면 이어서 진행한다.
- 결정 기록이 이미 있으면 다시 계산하지 않고 그 기록의 주문 계획을 쓴다(선정이 두 번 달라지지 않는다).
- 주문은 식별자가 정해져 있고 원장에 먼저 기록되므로 다시 실행해도 두 번 나가지 않는다.

시각표(기본값)
    15:00:05  마지막 수집과 점수 계산
    15:19:30  후보 종목 시세와 KOSPI 조회, 선정, 결정 기록 저장
    15:20:05  지정가 매수 전송(접속매매가 끝난 뒤)
    15:28:30  예상 체결 수량 대비 참여율 점검, 초과분 취소
    15:29:50  단일가 직전 누적 거래량 기록
    15:30:40  종가와 단일가 거래량 확인, 대조, 결과 기록
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta

from newslive.market.master import Listing
from newslive.oms.types import OrderState, OrderType, Side
from newslive.report.journal import write_atomic
from newslive.session.runtime import Runtime
from newslive.session.sells import record_sells
from newslive.session.signal import SignalResult
from newslive.signal.select import picks, select
from newslive.signal.sizing import cap_quantity, plan_order
from newslive.signal.types import OrderPlan, QuoteSnapshot

log = logging.getLogger(__name__)
_WORKING = (OrderState.ACCEPTED, OrderState.PARTIAL)
_WARNED = ("02", "03")   # 투자경고, 투자위험
_AUCTION_END = time(15, 30, 0)
MAX_QUOTES_MISSING = 0.05   # 점수 있는 종목 가운데 시세를 받지 못한 비율이 이보다 크면 그날은 사지 않는다


@dataclass(frozen=True)
class CloseTimes:
    final_sync: time = time(15, 0, 5)
    snapshot: time = time(15, 19, 30)
    order: time = time(15, 20, 5)
    cap_check: time = time(15, 28, 30)
    pre_close: time = time(15, 29, 50)
    post_close: time = time(15, 30, 40)
    auction_poll_s: int = 60


def _with_master(quote: QuoteSnapshot, listing: Listing | None) -> QuoteSnapshot:
    """시세 응답의 시장 조치와 종목 마스터의 시장 조치 중 하나라도 걸리면 제외한다."""
    if listing is None:
        return quote
    flagged = quote.flagged or listing.administrative or listing.liquidation or listing.warning_code in _WARNED
    return replace(quote, halted=quote.halted or listing.halted, flagged=flagged)


async def _decide(rt: Runtime, day: date, times: CloseTimes, tradable: bool | None) -> dict:
    s, clock = rt.settings, rt.clock
    reasons: list[str] = []
    if tradable is None:
        reasons.append("거래일 여부를 확인하지 못했다")
    if day in s.no_entry_days:
        reasons.append("거래 시간이 바뀌는 날 또는 그 전일")
    if (kill := rt.kill.reason()) is not None:
        reasons.append(f"차단 스위치: {kill}")
    if (held := rt.ledger.positions()):
        reasons.append(f"팔지 못한 보유분이 있다({', '.join(sorted(held))})")

    skew: float | None = None
    try:
        before = clock.now()
        server = await rt.market.server_time()
        middle = before + (clock.now() - before) / 2
        skew = (middle - server).total_seconds()   # 서버 시각은 초 단위로 잘려 오므로 1초까지는 차이가 아니다
        if abs(skew) > s.max_clock_skew_s:
            reasons.append(f"PC 시계와 서버 시각의 차이 {skew:+.1f}초")
    except Exception as exc:
        reasons.append(f"서버 시각 조회 실패: {type(exc).__name__}")

    # 매수 시간 창이 지난 뒤에 처음 실행됐다면 선정하지 않는다. 그 시각의 시세로 고른 종목은 규칙대로 고른 것이 아니다
    late = clock.now().timetz().replace(tzinfo=None) > s.limits.buy_until
    signal: SignalResult | None = None
    quotes: dict[str, QuoteSnapshot] = {}
    missing: list[str] = []
    kospi = None
    if late:
        reasons.append("매수 시간 창이 지난 뒤에 실행됐다")
    else:
        await clock.sleep_until(rt.when(day, times.final_sync))
        try:
            signal = await rt.signal(day, clock.now())
            reasons += signal.problems
        except Exception as exc:
            log.exception("신호 계산 실패")
            reasons.append(f"신호 계산 실패: {type(exc).__name__}")
    firm_days = signal.firm_days if signal else []

    if not late:
        await clock.sleep_until(rt.when(day, times.snapshot))
        try:
            scored = [f.code for f in firm_days if f.score is not None]
            raw = await rt.market.snapshots(scored)
            if (missing := [c for c in scored if c not in raw]):
                raw.update(await rt.market.snapshots(missing))   # 한 번 더 받아 본다
                missing = [c for c in scored if c not in raw]
            # 시세가 빠진 종목은 후보에서 빠진다. 많이 빠진 날에는 남은 종목이 '상위 3개'가 아닐 수 있으므로 사지 않는다
            if len(missing) > MAX_QUOTES_MISSING * len(scored):
                reasons.append(f"시세를 받지 못한 종목이 많다({len(missing)}/{len(scored)})")
            quotes = {code: _with_master(q, rt.listings.get(code)) for code, q in raw.items()}
            kospi = await rt.market.kospi()
        except Exception as exc:
            log.exception("시세 조회 실패")
            reasons.append(f"시세 조회 실패: {type(exc).__name__}")
    decided_at = clock.now()

    decisions = select(firm_days, quotes, kospi, decided_at, s.selection) if kospi is not None else []
    plans = []
    for d in picks(decisions):
        q = quotes[d.code]
        plan = plan_order(d.code, q.last, q.upper_limit, s.sizing)
        if plan is not None:   # 한 주가 한 칸보다 비싸면 그 칸은 현금으로 둔다
            plans.append({"code": plan.code, "name": rt.name(plan.code), "last": q.last, "limit_price": plan.limit_price, "qty": plan.qty})
    if not late and decided_at.timetz().replace(tzinfo=None) > s.limits.buy_until:
        reasons.append("선정이 매수 시간 창 안에 끝나지 않았다")

    payload = {
        "mode": s.mode,
        "decided_at": decided_at,
        "clock_skew_s": None if skew is None else round(skew, 3),
        "model_sha256": signal.model_sha256 if signal else "",
        "params": {"selection": s.selection, "sizing": s.sizing},
        "collection": {"articles": signal.funnel.get("articles", 0) if signal else 0, "outlets": signal.collection if signal else {}},
        "funnel": signal.funnel if signal else {},
        "firms_scored": sum(1 for f in firm_days if f.score is not None),
        "quotes_missing": missing,
        "kospi": None if kospi is None else {"last": kospi.kospi_last, "prev_close": kospi.kospi_prev_close,
                                              "down_day": kospi.kospi_last < kospi.kospi_prev_close},
        # 종목별 판정. 왜 뽑혔고 왜 빠졌는지를 그대로 남긴다(기사 제목과 본문은 싣지 않는다)
        "candidates": [{"code": d.code, "name": rt.name(d.code), "score": d.score, "n_articles": d.n_articles, "ret": d.ret,
                        "reason": d.reason, "rank": d.rank} for d in decisions],
        "plans": plans,
        "no_trade_reasons": list(dict.fromkeys(reasons)),
    }
    decision = rt.journal.write_decision(day, payload)
    rt.refresh()
    # 주문 전에 커밋까지 해 둔다. 원격 전송은 오래 걸릴 수 있어 주문이 끝난 뒤의 커밋에 맡긴다
    await rt.publish(day, ["decision.json"], f"journal: {day.isoformat()} decision", push=False)
    return decision


async def _auction_quotes(rt: Runtime, codes: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for code in codes:
        try:
            q = await rt.market.auction(code)
        except Exception as exc:
            log.warning("예상 체결 조회 실패 %s: %s", code, exc)
            continue
        if q is not None:
            out[code] = {"ts": q.ts.isoformat(), "expected_price": q.expected_price, "expected_qty": q.expected_qty}
    return out


async def watch_auction(rt: Runtime, codes: list[str], until: datetime, every_s: int) -> tuple[list[dict], dict[str, dict]]:
    """`until`까지 일정 간격으로 예상 체결가·수량을 기록하고, `until` 시점의 값을 따로 돌려준다."""
    series: list[dict] = []
    tick = rt.clock.now()
    while codes and tick < until:
        await rt.clock.sleep_until(tick)
        series.append(await _auction_quotes(rt, codes))
        tick += timedelta(seconds=every_s)
    await rt.clock.sleep_until(until)
    last = await _auction_quotes(rt, codes) if codes else {}
    series.append(last)
    return series, last


async def safe_closes(rt: Runtime, codes: list[str]) -> dict[str, tuple[float, int]]:
    try:
        return await rt.market.closes(codes) if codes else {}
    except Exception as exc:
        log.warning("현재가·거래량 조회 실패: %s", exc)
        return {}


def save_private(rt: Runtime, name: str, payload: object) -> None:
    if rt.work_dir is None:
        return
    write_atomic(rt.work_dir / name, json.dumps(payload, ensure_ascii=False, default=str))


def load_private(rt: Runtime, name: str):
    if rt.work_dir is None or not (rt.work_dir / name).exists():
        return None
    try:
        return json.loads((rt.work_dir / name).read_text(encoding="utf-8"))
    except ValueError:
        return None


async def _record_late_sells(rt: Runtime, day: date) -> None:
    """오늘 낸 매도 주문의 체결을 산 날의 기록에 다시 반영한다. 달라진 것이 없으면 아무 일도 하지 않는다."""
    buy_days = set()
    for o in rt.ledger.orders(day):
        if o.side is Side.SELL and (buy := rt.ledger.last_buy(o.code, day)) is not None:
            buy_days.add(buy.day)
    if not buy_days:
        return
    before = {d: rt.journal.read(d, "result") for d in buy_days}
    _, touched = record_sells(rt, day)
    changed = sorted(d for d in touched if rt.journal.read(d, "result") != before.get(d))
    if changed:
        rt.refresh()
    for d in changed:
        await rt.publish(d, ["result.json"], f"journal: {d.isoformat()} sells ({day.isoformat()})", push=False)


async def run_close(rt: Runtime, day: date, times: CloseTimes = CloseTimes()) -> dict:
    s, clock, service = rt.settings, rt.clock, rt.service
    await service.recover(day)
    tradable = await rt.trading_day(day)
    if tradable is False:
        log.info("%s: 휴장일", day)
        return {"skipped": "휴장일"}
    # 아침 매도가 장중에 뒤늦게 체결됐을 수 있고, 계좌에 원장이 모르는 보유분이 있을 수도 있다. 사기 전에 맞춰 본다.
    # 어긋나면 차단 스위치가 켜져 아래 판정에서 사지 않게 된다
    try:
        await service.reconcile(day, final=False)
    except Exception as exc:
        if rt.ledger.orders(day):
            raise
        log.warning("시작할 때 계좌를 대조하지 못했다: %s", exc)
    await _record_late_sells(rt, day)

    decision = rt.journal.read(day, "decision") or await _decide(rt, day, times, tradable)
    plans = [] if decision["no_trade_reasons"] else [OrderPlan(p["code"], p["limit_price"], p["qty"]) for p in decision["plans"]]
    ref_price = {p["code"]: p["last"] for p in decision["plans"]}
    codes = [p["code"] for p in decision["plans"]]   # 주문을 내지 않는 날에도 종가는 기록한다(가상 성과 계산용)

    await clock.sleep_until(rt.when(day, times.order))
    ids = {p.code: service.client_order_id(day, Side.BUY, p.code) for p in plans}
    for p in plans:
        rec = await service.submit(day, p.code, Side.BUY, p.qty, OrderType.LIMIT, p.limit_price)
        if rec.state is OrderState.INTENT:
            # 요청이 나가지 않았다(인증 실패 등). 브로커에 없는 것이 확실하므로 잠깐 뒤에 한 번만 다시 보낸다
            await clock.sleep_until(clock.now() + timedelta(seconds=5))
            rec = await service.submit(day, p.code, Side.BUY, p.qty, OrderType.LIMIT, p.limit_price)
        log.info("매수 %s %d주 @%d → %s", p.code, p.qty, p.limit_price, rec.state.value)

    # 단일가 동안 예상 체결을 지켜보다가 한 번 참여율을 점검한다
    series, expected = await watch_auction(rt, [p.code for p in plans], rt.when(day, times.cap_check), times.auction_poll_s)
    try:
        # 응답을 받지 못한 주문이 접수돼 있었다면 여기서 이어 붙인다. 그래야 아래 점검에서 빠지지 않는다.
        # 조회에 없다고 나온 주문은 다시 보내지 않는다. 두 번 사는 것보다 못 사는 쪽이 싸다
        await service.resolve_unknown(day)
    except Exception as exc:
        log.warning("주문 조회 실패: %s", exc)
    # 줄인 내역은 파일에 남긴다. 줄인 뒤에 다시 실행돼도 기록에서 빠지지 않는다
    cut_file = f"cuts_{day.isoformat()}.json"
    cuts: dict[str, int] = load_private(rt, cut_file) or {}
    for p in plans:
        rec = rt.ledger.get(ids[p.code])
        if rec is None or rec.state not in _WORKING:
            continue
        expected_qty = expected.get(p.code, {}).get("expected_qty")
        target = cap_quantity(rec.leaves, expected_qty, s.sizing.participation_cap)
        if target < rec.leaves and await service.reduce(rec.client_order_id, target):
            cuts[p.code] = target
            save_private(rt, cut_file, cuts)
            log.info("참여율 상한: %s 남은 수량 %d → %d (예상 체결 %s주)", p.code, rec.leaves, target, expected_qty)

    await clock.sleep_until(rt.when(day, times.pre_close))
    # 단일가 직전의 누적 거래량. 파일에 남겨 두어, 15:30 뒤에 다시 실행돼도 단일가 전의 값을 쓴다
    pre_file = f"pre_close_{day.isoformat()}.json"
    before = load_private(rt, pre_file)
    if before is None:
        before = await safe_closes(rt, codes) if clock.now() < rt.when(day, _AUCTION_END) else {}
        if before:
            save_private(rt, pre_file, before)
    await clock.sleep_until(rt.when(day, times.post_close))
    after = await safe_closes(rt, codes)
    # 15:20~15:30에는 접속매매가 없으므로 누적 거래량의 증가분이 종가 단일가 거래량이다.
    # 직전 값을 모르는 종목은 그날 전체 거래량을 쓰되, 단일가 거래량을 모른다고 표시한다
    known = {c for c in after if c in before}
    auction = {c: (price, max(volume - before[c][1], 0) if c in known else volume) for c, (price, volume) in after.items()}

    settle = getattr(rt.driver, "settle_auction", None)
    if settle is not None:
        await settle(auction, clock.now(), side=Side.BUY, auction_at=rt.when(day, _AUCTION_END))
    problems = await service.reconcile(day, final=True)
    await _record_late_sells(rt, day)   # 아침에 낸 매도가 이 실행 도중에 체결됐을 수 있다
    try:
        # 백테스트는 '내린 날'을 종가 기준으로 판정했고 운용은 15:19에 판정한다. 둘이 얼마나 다른지 보려고 종가 지수도 남긴다
        k = await rt.market.kospi()
        kospi_close = {"last": k.kospi_last, "prev_close": k.kospi_prev_close, "down_day": k.kospi_last < k.kospi_prev_close}
    except Exception:
        kospi_close = None

    buys = []
    for p in plans:
        rec = rt.ledger.get(ids[p.code])
        close_price, volume = auction.get(p.code, (None, None))
        avg = rec.avg_price if rec else None
        buys.append({
            "code": p.code, "name": rt.name(p.code), "ref_price": ref_price[p.code], "limit_price": p.limit_price, "qty": p.qty,
            "state": rec.state.value if rec else "MISSING", "filled_qty": rec.filled_qty if rec else 0, "avg_price": avg,
            "close": close_price, "auction_volume": volume if p.code in known else None, "expected_qty_at_check": expected.get(p.code, {}).get("expected_qty"),
            "cut_to": cuts.get(p.code),
            # 한도 가격이 종가보다 낮아 못 산 경우. 백테스트는 종가에 샀다고 가정하므로 이 차이를 따로 센다
            "missed_by_limit": bool(close_price and close_price > p.limit_price),
            "slippage_bp": None if not (avg and close_price) else round((avg / close_price - 1) * 1e4, 2),
            "participation": None if not (rec and rec.filled_qty and volume and p.code in known) else round(rec.filled_qty / volume, 4),
        })
    result = {
        "mode": s.mode,
        "closes": {c: {"close": price, "auction_volume": volume if c in known else None, "ref_price": ref_price.get(c)}
                   for c, (price, volume) in auction.items()},
        "auction_volume_known": all(c in known for c in codes),
        "kospi_close": kospi_close,
        "buys": buys,
        "buy_value": round(sum((b["avg_price"] or 0) * b["filled_qty"] for b in buys)),
        "reconcile_problems": problems,
    }
    save_private(rt, f"auction_close_{day.isoformat()}.json", series)
    rt.journal.write_result(day, result)
    rt.refresh()
    await rt.publish(day, ["decision.json", "result.json"], f"journal: {day.isoformat()} close")
    return result
