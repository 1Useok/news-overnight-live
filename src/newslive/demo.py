"""대본으로 돌리는 하루.

키와 비공개 자료 없이 종가 실행과 다음 날 시가 실행을 처음부터 끝까지 돌려 본다.
시세는 대본(`data_sample/demo_day.json`)이 정한 대로 나오고 시계는 가짜라서 몇 초 안에 끝난다.
실행 순서, 주문 서비스, 원장, 내부 모의 체결, 기록은 실제 운용에서 쓰는 코드 그대로다.
종목과 숫자는 모두 지어낸 것이다.
"""
from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import replace
from datetime import date, datetime, time
from pathlib import Path

from newslive.clock import Clock, FakeClock, at
from newslive.config import ROOT, Settings
from newslive.market.master import Listing
from newslive.oms.drivers.sim import SimDriver
from newslive.oms.ledger import Ledger
from newslive.oms.risk import KillSwitch, PreTrade
from newslive.oms.service import OrderService
from newslive.oms.types import AuctionQuote
from newslive.report.journal import Journal
from newslive.session.close import run_close
from newslive.session.open import run_open
from newslive.session.runtime import Runtime
from newslive.session.signal import SignalResult
from newslive.signal.types import FirmDay, MarketSnapshot, QuoteSnapshot

SCRIPT = ROOT / "data_sample" / "demo_day.json"
CLOSE_AT, OPEN_AT = time(15, 30), time(9, 0)


class ScriptedMarket:
    """대본에 적힌 값을 시각에 맞춰 돌려주는 시세. `MarketData` 인터페이스를 그대로 구현한다."""

    def __init__(self, script: dict, clock: Clock) -> None:
        self._s, self._clock = script, clock
        self.day, self.next_day = date.fromisoformat(script["day"]), date.fromisoformat(script["next_day"])
        self.fail: set[str] = set()   # 시험에서 특정 조회를 실패시키는 데 쓴다

    def _q(self, code: str) -> dict:
        return self._s["quotes"][code]

    def _check(self, name: str) -> None:
        if name in self.fail:
            raise TimeoutError(name)

    async def snapshots(self, codes: Iterable[str]) -> dict[str, QuoteSnapshot]:
        self._check("snapshots")
        now = self._clock.now()
        return {c: QuoteSnapshot(c, q["last"], q["base"], q["upper_limit"], q.get("mcap_prev"), q.get("halted", False),
                                 q.get("flagged", False), now)
                for c in codes if (q := self._s["quotes"].get(c)) is not None}

    async def kospi(self) -> MarketSnapshot:
        self._check("kospi")
        k = self._s["kospi"]
        return MarketSnapshot(k["last"], k["prev_close"], self._clock.now())

    async def auction(self, code: str) -> AuctionQuote | None:
        now, q = self._clock.now(), self._q(code)
        price, qty = (q["close"], q["expected_qty"]) if now.date() == self.day else (q.get("open"), q.get("open_expected_qty"))
        return AuctionQuote(code, price, qty, 0, 0, now) if price and qty else None

    async def opens(self, codes: Iterable[str]) -> dict[str, float]:
        self._check("opens")
        now = self._clock.now()
        if now.date() != self.next_day or now.timetz().replace(tzinfo=None) < OPEN_AT:
            return {}
        return {c: self._q(c)["open"] for c in codes if self._q(c).get("open")
                and now.timetz().replace(tzinfo=None) >= time.fromisoformat(self._q(c).get("open_at", "09:00"))}

    async def closes(self, codes: Iterable[str]) -> dict[str, tuple[float, int]]:
        self._check("closes")
        now = self._clock.now()
        t = now.timetz().replace(tzinfo=None)
        out = {}
        for c in codes:
            q = self._q(c)
            if now.date() == self.day:
                out[c] = (q["close"], q["volume"] + q["close_volume"]) if t >= CLOSE_AT else (q["last"], q["volume"])
            else:
                out[c] = (q["open"], q["open_volume"]) if t >= OPEN_AT and q.get("open") else (q["close"], 0)
        return out

    async def is_trading_day(self, day: date) -> bool:
        self._check("is_trading_day")
        return day in (self.day, self.next_day)

    async def server_time(self) -> datetime:
        self._check("server_time")
        return self._clock.now()

    async def close(self) -> None: ...


def build(script: dict, root: Path, clock: FakeClock, settings: Settings | None = None) -> Runtime:
    settings = replace(settings or Settings(), root=root, mode="sim")
    market = ScriptedMarket(script, clock)
    work = settings.state_dir / "sim"
    ledger = Ledger(work / "ledger.db")
    kill = KillSwitch(root / "KILL", work / "kill.json")
    driver = SimDriver(work / "sim_broker.json", clock)
    limits = replace(settings.limits, capital=settings.sizing.capital, slots=settings.sizing.slots)
    service = OrderService(ledger, driver, PreTrade(ledger, kill, limits), kill, clock)
    firm_days = [FirmDay(f["code"], f.get("score"), f["n_articles"]) for f in script["firm_days"]]
    funnel = {**script.get("funnel", {}), "firms": len(firm_days), "firms_scored": sum(f.score is not None for f in firm_days)}

    async def signal(day: date, now: datetime) -> SignalResult:
        return SignalResult(firm_days, funnel, script.get("collection", {}), [], "demo")

    listings = {f["code"]: Listing(f["code"], f.get("name", ""), "KOSPI", "ST", False, False, "00", False, None, None, None)
                for f in script["firm_days"]}
    return Runtime(settings, clock, market, driver, service, ledger, kill, Journal(settings.journal_dir), signal, listings, work)


async def run(root: Path, script_path: Path = SCRIPT) -> dict:
    """종가 실행 한 번, 다음 날 시가 실행 한 번. 두 실행 사이에 프로세스가 끝났다가 다시 뜨는 것까지 흉내 낸다."""
    script = json.loads(script_path.read_text(encoding="utf-8"))
    day, next_day = date.fromisoformat(script["day"]), date.fromisoformat(script["next_day"])

    rt = build(script, root, FakeClock(at(day, 14, 55)))
    await rt.driver.subscribe_reports(rt.service.on_report)
    await run_close(rt, day)
    rt.ledger.close()

    rt = build(script, root, FakeClock(at(next_day, 8, 20)))   # 새 프로세스: 메모리에 남은 것은 없고 원장만 이어받는다
    await rt.driver.subscribe_reports(rt.service.on_report)
    await run_open(rt, next_day)
    rt.ledger.close()
    return {"decision": rt.journal.read(day, "decision"), "result": rt.journal.read(day, "result"), "chain": rt.journal.verify_chain()}


def render(out: dict) -> str:
    """시연 결과를 사람이 읽는 표로."""
    d, r = out["decision"], out["result"]
    lines = [f"[{d['date']}] 15:19 판정  (기사 {d['collection']['articles']}건 → 점수 있는 종목 {d['firms_scored']}개, "
             f"KOSPI {'하락' if d['kospi']['down_day'] else '상승·보합'})", ""]
    lines.append(f"{'종목':<8}{'점수':>7}{'기사':>5}{'등락률':>8}  판정")
    for c in d["candidates"]:
        score = "-" if c["score"] is None else f"{c['score']:.3f}"
        ret = "-" if c["ret"] is None else f"{c['ret']:+.1%}"
        rank = f" (순위 {c['rank']})" if c["rank"] else ""
        lines.append(f"{c['code']:<8}{score:>9}{c['n_articles']:>7}{ret:>11}  {c['reason']}{rank}")
    lines += ["", "종가 단일가 매수"]
    for b in r.get("buys", []):
        cut = f", 참여율 상한으로 {b['cut_to']}주까지 축소" if b["cut_to"] is not None else ""
        miss = ", 종가가 한도 가격보다 높아 미체결" if b["missed_by_limit"] else ""
        avg = "-" if b["avg_price"] is None else f"{b['avg_price']:,.0f}"
        lines.append(f"  {b['code']}  한도 {b['limit_price']:,} × {b['qty']}주 → 체결 {b['filled_qty']}주 @ {avg} "
                     f"(종가 {b['close']:,.0f}){cut}{miss}")
    lines += ["", f"다음 날({r.get('sell_date', '-')}) 시가 단일가 매도"]
    for x in r.get("sells", []):
        if x["pnl_net"] is None:
            lines.append(f"  {x['code']}  체결되지 않음({x['state']})")
            continue
        lines.append(f"  {x['code']}  {x['qty']}주 @ {x['sell_avg']:,.0f} (시가 {x['open']:,.0f})  "
                     f"수익률 {x['ret_gross_bp']:+.0f}bp, 비용 뒤 손익 {x['pnl_net']:+,}원")
    lines += ["", f"실제 손익 {r.get('pnl_net') or 0:+,}원 / 규칙대로 모두 체결됐다면 {r.get('paper_ret_bp')}bp(자본 대비, 비용 포함)",
              f"기록 해시 사슬: {'이상 없음' if not out['chain'] else '불일치 ' + ', '.join(out['chain'])}"]
    return "\n".join(lines)
