"""운용 기록 요약(`journal/README.md`).

날짜별 기록 파일을 읽어 한 장으로 모은다. 종가 실행과 시가 실행이 끝날 때마다 다시 쓴다.
숫자는 모두 기록 파일에서 다시 계산한 것이라, 이 파일을 지워도 잃는 것이 없다.
"""
from __future__ import annotations

from datetime import date

from newslive.report.journal import Journal, write_atomic

MODE_LABEL = {"sim": "내부 모의 체결", "kis-mock": "모의투자 계좌", "kis-live": "실계좌"}


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _num(value: float | None, fmt: str, empty: str = "-") -> str:
    return empty if value is None else format(value, fmt)


def render(journal: Journal, capital: float) -> str:
    rows, real_bp, paper_bp, both = [], [], [], []
    missed = cut = orders = filled_orders = 0
    pnl_total = 0
    for path in sorted(journal.dir.glob("*/decision.json")):
        day = date.fromisoformat(path.parent.name)
        d, r = journal.read(day, "decision"), journal.read(day, "result") or {}
        buys, sells = r.get("buys", []), r.get("sells", [])
        orders += len(buys)
        filled_orders += sum(1 for b in buys if b.get("filled_qty"))
        missed += sum(1 for b in buys if b.get("missed_by_limit"))
        cut += sum(1 for b in buys if b.get("cut_to") is not None)
        pnl = r.get("pnl_net")
        if pnl is not None:
            pnl_total += pnl
        # 사지 않은 날의 실제 수익률은 0이다. 산 날은 매도까지 끝나야 값이 정해진다
        actual = pnl / capital * 1e4 if pnl is not None else (0.0 if "buys" in r and not r.get("buy_value") else None)
        paper = r.get("paper_ret_bp")
        if actual is not None:
            real_bp.append(actual)
        if paper is not None:
            paper_bp.append(paper)
        if actual is not None and paper is not None:
            both.append((actual, paper))
        picks = ", ".join(f"{p.get('name') or p['code']}({p['code']})" for p in d.get("plans", [])) or "-"
        fills = " / ".join(f"{b['filled_qty']}/{b['qty']}" for b in buys) or "-"
        buy_slip = _mean([b["slippage_bp"] for b in buys if b.get("slippage_bp") is not None])
        sell_slip = _mean([x["slippage_bp"] for x in sells if x.get("slippage_bp") is not None])
        note = "; ".join(d.get("no_trade_reasons", []))
        if any(b.get("missed_by_limit") for b in buys):
            note = "; ".join(filter(None, [note, "한도 가격보다 종가가 높아 못 산 주문 있음"]))
        if r.get("reconcile_problems") or r.get("sell_reconcile_problems"):
            note = "; ".join(filter(None, [note, "대조 불일치"]))
        rows.append(f"| {d['date']} | {d.get('collection', {}).get('articles', '-')} | {d.get('firms_scored', '-')} | {picks} | {fills} | "
                    f"{_num(buy_slip, '+.1f')} | {_num(sell_slip, '+.1f')} | {_num(pnl, '+,')} | {_num(actual, '+.1f')} | "
                    f"{_num(paper, '+.1f')} | {note or '-'} |")

    modes = sorted({(journal.read(date.fromisoformat(p.parent.name), "decision") or {}).get("mode", "") for p in journal.dir.glob("*/decision.json")})
    broken = journal.verify_chain()
    lines = [
        "# 운용 기록", "",
        "종가 실행과 시가 실행이 끝날 때마다 자동으로 다시 쓰는 요약입니다. 원본은 날짜별 폴더의 `decision.json`(15:19의 판정, 주문 전에 기록)과 "
        "`result.json`(체결·대조·손익)입니다.", "",
    ]
    if not rows:
        return "\n".join(lines + ["아직 기록이 없습니다.", ""])
    days = len(rows)
    gap = _mean([a - p for a, p in both])
    lines += [
        f"- 기록 {days}일 (실행 방식: {', '.join(MODE_LABEL.get(m, m) for m in modes)}), 매수 주문 {orders}건 중 {filled_orders}건 체결",
        f"- 누적 손익 {pnl_total:+,}원 (매일 투입하는 {capital:,.0f}원 기준, 수수료·세금 차감 뒤)",
        f"- 하루 평균: 실제 {_num(_mean(real_bp), '+.1f')}bp, 규칙대로 모두 종가에 사서 시가에 팔았다면 {_num(_mean(paper_bp), '+.1f')}bp"
        + (f" (같은 날끼리 비교한 차이 {gap:+.1f}bp)" if gap is not None else ""),
        f"- 한도 가격 때문에 못 산 주문 {missed}건, 참여율 상한으로 줄인 주문 {cut}건",
        f"- 결정 기록 해시 사슬: {'이상 없음' if not broken else '불일치 ' + ', '.join(broken)}", "",
        "기간이 짧을 때의 손익은 전략의 성과를 말해 주지 않습니다. 이 표에서 볼 것은 실제 체결이 백테스트의 가정(종가·시가 체결, 참여율, 한 호가)과 "
        "얼마나 다른가입니다.", "",
        "| 날짜 | 기사 | 점수 종목 | 선정 | 매수 체결(주) | 매수 슬리피지(bp) | 매도 슬리피지(bp) | 손익(원) | 실제(bp) | 규칙대로(bp) | 비고 |",
        "|---|---:|---:|---|---|---:|---:|---:|---:|---:|---|",
        *rows, "",
        "- 매수 슬리피지: 체결가 ÷ 종가 − 1. 매도 슬리피지: 체결가 ÷ 시가 − 1. 내부 모의 체결에서는 '한 호가 불리' 가정이 적용된 주문에서만 0이 아닙니다.",
        "- 실제(bp): 손익 ÷ 투입 자본. 규칙대로(bp): 선정 종목을 모두 종가에 사서 다음 거래일 시가에 판 경우(비용 포함, 빈 칸은 0).", "",
    ]
    return "\n".join(lines)


def write(journal: Journal, capital: float) -> None:
    write_atomic(journal.dir / "README.md", render(journal, capital))
