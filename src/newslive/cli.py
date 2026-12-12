"""명령줄 진입점.

    newslive collect   장중 기사 수집(10분 간격, 09:00~14:55)
    newslive close     종가 실행(14:55 시작): 점수 → 선정 → 종가 단일가 매수 → 대조 → 기록
    newslive open      시가 실행(08:20 시작): 전일 매수분을 시가 단일가에 매도 → 대조 → 기록
    newslive status    보유분, 차단 스위치, 최근 기록, 기록 해시 사슬 점검
    newslive demo      키 없이 대본으로 하루를 돌려 본다

세 실행은 서로 다른 프로세스로 짧게 돌고 끝난다. 이어받을 상태는 모두 파일(기사 저장소, 원장, 기록)에 있다.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import tempfile
import time as time_mod
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from pathlib import Path

import httpx

from newslive import demo
from newslive.clock import KST, SystemClock
from newslive.config import Settings, load, order_credentials, quote_credentials
from newslive.lock import ProcessLock
from newslive.report.journal import Journal
from newslive.session.runtime import Runtime

log = logging.getLogger("newslive")
COLLECT_EVERY_MIN = 10
COLLECT_UNTIL = time(14, 56)      # 마지막 수집(15:00:05)은 종가 실행이 한다
MIN_RECORD_DAYS_FOR_LIVE = 20     # 실전 주문을 열기 전에 쌓여 있어야 하는 기록 일수(약 4주)
EXIT_UNSOLD, EXIT_BUSY = 2, 3     # 팔지 못한 보유분이 남았거나 계좌와 원장이 다름 / 같은 원장을 쓰는 다른 실행이 진행 중


def _logging(settings: Settings, name: str) -> None:
    log_dir = settings.state_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    handlers = [logging.StreamHandler(), logging.FileHandler(log_dir / f"{name}_{date.today():%Y%m%d}.log", encoding="utf-8")]
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", handlers=handlers)
    logging.getLogger("httpx").setLevel(logging.WARNING)


class SignalWorker:
    """기사 저장소와 형태소 분석기를 한 스레드에 묶어 둔다.

    점수 계산은 수십 초가 걸린다. 그동안 체결 통보 연결이 끊기지 않도록 별도 스레드에서 돌리되,
    SQLite 연결은 만든 스레드에서만 쓸 수 있으므로 준비와 실행을 같은 스레드에 맡긴다.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings, self._pool, self._signal = settings, ThreadPoolExecutor(max_workers=1), None

    def _prepare(self, day: date):
        from newslive.collect.fetch import PoliteClient
        from newslive.collect.store import ArticleStore
        from newslive.market.master import gicodes, load_universe
        from newslive.model.nb import FrozenNB
        from newslive.session.signal import NewsSignal
        from newslive.text.pipeline import Tagger

        s = self._settings
        universe = load_universe(httpx.Client(timeout=30.0), s.state_dir / "master", day)
        if universe.stale:
            log.warning("오늘 종목 마스터를 받지 못해 이전 파일을 쓴다: %s", universe.as_of)
        self._signal = NewsSignal(
            ArticleStore(s.state_dir / "articles.db"), PoliteClient(httpx.Client(follow_redirects=True)),
            Tagger(s.alias_history, s.alias_overrides), FrozenNB.load(s.model_dir), gicodes(universe),
            lookback_days=s.dedup_lookback_days, archive_dir=s.state_dir / "articles")
        return universe

    async def prepare(self, day: date):
        return await asyncio.get_running_loop().run_in_executor(self._pool, self._prepare, day)

    async def __call__(self, day: date, now: datetime):
        return await asyncio.get_running_loop().run_in_executor(self._pool, self._signal.run, day, now)


async def _runtime(settings: Settings, stack: AsyncExitStack, day: date, *, live: bool, with_signal: bool) -> Runtime:
    from newslive.market.kis_auth import TokenProvider
    from newslive.market.kis_rest import KisMarketData, KisRest
    from newslive.oms.drivers.sim import SimDriver
    from newslive.oms.ledger import Ledger
    from newslive.oms.risk import KillSwitch, PreTrade
    from newslive.oms.service import OrderService

    clock = SystemClock()
    work = settings.state_dir / settings.mode   # 실행 방식마다 원장을 따로 둔다
    http = await stack.enter_async_context(httpx.AsyncClient())
    quote = quote_credentials(settings.root)
    market = KisMarketData(KisRest(quote, TokenProvider(quote, http, cache_dir=settings.state_dir / "tokens"), http), clock=clock.now)

    journal = Journal(settings.journal_dir)
    if settings.mode == "sim":
        driver = SimDriver(work / "sim_broker.json", clock)
    else:
        if settings.mode == "kis-live":
            # 실전 주문은 세 가지가 모두 맞아야 열린다: 설정, 명령줄 옵션, 충분히 쌓인 기록
            days = len(list(journal.dir.glob("*/decision.json")))
            if not (settings.allow_live and live):
                raise PermissionError("실전 주문은 설정의 allow_live와 명령줄의 --live가 모두 있어야 한다.")
            if days < MIN_RECORD_DAYS_FOR_LIVE:
                raise PermissionError(f"기록이 {days}일뿐이다. 실전 주문은 {MIN_RECORD_DAYS_FOR_LIVE}일 이상 쌓인 뒤에 연다.")
        from newslive.oms.drivers.kis import KisDriver
        creds, account, hts_id = order_credentials(settings)
        rest = KisRest(creds, TokenProvider(creds, http, cache_dir=settings.state_dir / "tokens"), http)
        driver = KisDriver(creds, account, rest, hts_id=hts_id, allow_live=settings.allow_live and live)
    stack.push_async_callback(driver.close)

    ledger = Ledger(work / "ledger.db")
    stack.callback(ledger.close)
    kill = KillSwitch(settings.root / "KILL", work / "kill.json")
    limits = replace(settings.limits, capital=settings.sizing.capital, slots=settings.sizing.slots)
    service = OrderService(ledger, driver, PreTrade(ledger, kill, limits), kill, clock)
    if settings.mode == "sim":
        await driver.subscribe_reports(service.on_report)
    elif hts_id:
        try:
            await driver.subscribe_reports(service.on_report)
        except Exception as exc:   # 통보 연결이 안 돼도 주문과 조회는 된다. 특히 매도를 막아서는 안 된다
            log.warning("실시간 체결 통보에 연결하지 못했다. 체결은 조회로 대조한다: %s", exc)
    else:
        log.warning("HTS ID가 없어 실시간 체결 통보를 받지 않는다. 체결은 조회로 대조한다.")

    listings: dict = {}

    async def no_signal(day: date, now: datetime):
        raise RuntimeError("이 실행에서는 신호를 계산하지 않는다")

    signal = no_signal
    if with_signal:
        worker = SignalWorker(settings)
        listings = await worker.prepare(day)
        signal = worker
    return Runtime(settings, clock, market, driver, service, ledger, kill, journal, signal, listings, work)


async def _close(settings: Settings, live: bool) -> int:
    from newslive.session.close import run_close
    day = datetime.now(KST).date()
    lock = ProcessLock(settings.state_dir / settings.mode / "trade.lock")
    if not lock.acquire():
        log.error("같은 원장을 쓰는 다른 실행이 진행 중이라 시작하지 않는다.")
        return EXIT_BUSY
    try:
        async with AsyncExitStack() as stack:
            rt = await _runtime(settings, stack, day, live=live, with_signal=True)
            result = await run_close(rt, day)
    finally:
        lock.release()
    log.info("종가 실행 끝: %s", {k: v for k, v in result.items() if k in ("skipped", "buy_value", "reconcile_problems")})
    return 0


async def _open(settings: Settings, live: bool) -> int:
    from newslive.session.open import run_open
    day = datetime.now(KST).date()
    lock = ProcessLock(settings.state_dir / settings.mode / "trade.lock")
    if not lock.acquire():
        log.error("같은 원장을 쓰는 다른 실행이 진행 중이라 시작하지 않는다.")
        return EXIT_BUSY
    try:
        async with AsyncExitStack() as stack:
            rt = await _runtime(settings, stack, day, live=live, with_signal=False)
            if rt.journal.latest_before(day) is not None:
                from newslive.market.master import load_universe
                try:
                    rt.listings = await asyncio.to_thread(load_universe, httpx.Client(timeout=30.0), settings.state_dir / "master", day)
                except Exception as exc:   # 종목명은 기록을 읽기 좋게 할 뿐이다. 없어도 매도는 한다
                    log.warning("종목 마스터를 받지 못했다: %s", exc)
            result = await run_open(rt, day)
    finally:
        lock.release()
    log.info("시가 실행 끝: %s", {k: v for k, v in result.items() if k in ("skipped", "sell_notes", "sell_reconcile_problems", "unsold", "account_mismatch")})
    return EXIT_UNSOLD if result.get("unsold") or result.get("account_mismatch") else 0


def _collect(settings: Settings, once: bool) -> int:
    from newslive.collect.collector import sync
    from newslive.collect.fetch import PoliteClient
    from newslive.collect.store import ArticleStore

    store = ArticleStore(settings.state_dir / "articles.db")
    client = PoliteClient(httpx.Client(follow_redirects=True))
    while True:
        now = datetime.now(KST)
        report = sync(store, client, now, day=now.date())
        for name, o in report.outlets.items():
            log.info("%s: 목록 %d(신규 %d), 본문 %d, 실패 %d%s", name, o.refs_seen, o.new_refs, o.fetched, o.failed,
                     f", 오류 {o.error}" if o.error else "")
        now = datetime.now(KST)
        if once or now.timetz().replace(tzinfo=None) >= COLLECT_UNTIL:
            return 0
        minute = (now.minute // COLLECT_EVERY_MIN + 1) * COLLECT_EVERY_MIN
        nxt = now.replace(minute=0, second=0, microsecond=0) + timedelta(minutes=minute)
        time_mod.sleep(max((min(nxt, datetime.combine(now.date(), COLLECT_UNTIL, tzinfo=KST)) - now).total_seconds(), 1.0))


def _status(settings: Settings) -> int:
    from newslive.oms.ledger import Ledger
    from newslive.oms.risk import KillSwitch

    work = settings.state_dir / settings.mode
    journal = Journal(settings.journal_dir)
    print(f"실행 방식     {settings.mode}")
    print(f"차단 스위치   {KillSwitch(settings.root / 'KILL', work / 'kill.json').reason() or '꺼짐'}")
    if (work / "ledger.db").exists():
        ledger = Ledger(work / "ledger.db")
        print(f"원장 보유분   {ledger.positions() or '없음'}")
        print(f"누적 손익     {ledger.cumulative_pnl(settings.limits.buy_fee, settings.limits.sell_fee):+,.0f}원")
    broken = journal.verify_chain()
    days = sorted(p.parent.name for p in journal.dir.glob("*/decision.json"))
    print(f"기록          {len(days)}일, 해시 사슬 {'이상 없음' if not broken else '불일치: ' + ', '.join(broken)}")
    for name in days[-5:]:
        d = journal.read(date.fromisoformat(name), "decision")
        r = journal.read(date.fromisoformat(name), "result") or {}
        picks = " ".join(p["code"] for p in d["plans"]) or "-"
        reason = "; ".join(d["no_trade_reasons"])
        print(f"  {name}  선정 {picks:<22} 손익 {r.get('pnl_net', '-')}  {('매수 안 함: ' + reason) if reason else ''}")
    return 1 if broken else 0


def _demo(out: str | None) -> int:
    root = Path(out) if out else Path(tempfile.mkdtemp(prefix="newslive_demo_"))
    result = asyncio.run(demo.run(root))
    print(demo.render(result))
    print(f"\n기록 파일: {root / 'journal'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="newslive", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("collect").add_argument("--once", action="store_true", help="한 번만 수집하고 끝낸다")
    for name in ("close", "open"):
        sub.add_parser(name).add_argument("--live", action="store_true", help="실전 주문 허용(설정의 allow_live도 필요)")
    sub.add_parser("status")
    sub.add_parser("demo").add_argument("--out", help="기록을 남길 폴더(없으면 임시 폴더)")
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if args.command == "demo":
        return _demo(args.out)
    settings = load()
    if args.command == "status":
        return _status(settings)
    _logging(settings, args.command)
    try:
        if args.command == "collect":
            return _collect(settings, args.once)
        runner = _close if args.command == "close" else _open
        return asyncio.run(runner(settings, args.live))
    except Exception:
        log.exception("%s 실행 실패", args.command)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
