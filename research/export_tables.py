"""연구 단계 백테스트에서 공개용 집계표를 뽑는다(비공개 자료가 있는 PC에서만 실행).

    python research/export_tables.py <연구 폴더(…/news_intraday_close_to_open_top135_20261201)>

기사 원문, 분봉, 종목별 거래 내역은 내보내지 않는다. 나가는 것은 전략의 일별 수익률과 기간별 요약뿐이다.
규칙은 2026-12-01에 고정한 것 하나다: 장중 기사 점수(가격반응 기사 제외) 상위 3, 15:19 등락률 +3~+10%,
시장이 내린 날에는 전일 시가총액 1조 이상 제외, 종가 단일가 매수 → 익일 시가 단일가 매도, 매일 200만원을 세 칸으로.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

STRAT = Path(sys.argv[1]).resolve()
EXT = STRAT / "extend_2026"
OUT = Path(__file__).resolve().parent / "tables"
sys.path[:0] = [str(STRAT), str(EXT)]
import e13_fill_feasible_2m as e13  # noqa: E402
from filter_analysis import topn  # noqa: E402

SCORE, N = "nb_no_pr", 3
TWO = ["매일경제", "헤럴드경제"]
SCENARIOS = {  # 공개용 이름: 연구 코드의 체결 가정
    "ideal": "0 이상적(전량·영향 없음)",
    "integer": "1 정수 주식만",
    "cap10": "2 상한 10%",
    "design": "3 상한 10% + 5% 넘으면 한 틱",
    "cap5": "4 상한 5% + 넘긴 물량 한 틱",
    "all_tick": "5 상한 10% + 전 거래 한 틱",
    "nocap_tick": "6 상한 없음 + 5% 넘으면 한 틱",
}
PERIODS = {**{str(y): (f"{y}-01-01", f"{y}-12-31") for y in range(2017, 2026)},
           "2026 1~7월": ("2026-01-01", "2026-07-31"), "2026 8~11월": ("2026-08-01", "2026-11-30"),
           "2017~2021": ("2017-01-01", "2021-12-31"), "2022~2025": ("2022-01-01", "2025-12-31"),
           "2017~2025": ("2017-01-01", "2025-12-31"), "2026": ("2026-01-01", "2026-12-31"), "전체": ("2017-01-01", "2026-12-31")}


def two_outlet_scores() -> pd.DataFrame:
    """두 매체 기사만으로 다시 만든 종목-일 점수와 기사 수."""
    old = pd.read_parquet(STRAT / "panels" / "article_events.parquet", columns=["gicode", "provider", "price_reaction_max_broad", "date", "nb_all"])
    new = pd.read_parquet(EXT / "data" / "news_2026_scored.parquet")
    ts = pd.to_datetime(new["timestamp"])
    new = new[(ts.dt.time >= pd.Timestamp("09:00").time()) & (ts.dt.time <= pd.Timestamp("15:00").time())].assign(date=ts.dt.normalize())
    art = pd.concat([old, new[["gicode", "provider", "price_reaction_max_broad", "date", "nb_all"]]], ignore_index=True)
    art = art[art["provider"].isin(TWO)]
    art["clean"] = art["nb_all"].where(~art["price_reaction_max_broad"].astype(bool))
    return art.groupby(["date", "gicode"]).agg(nb_no_pr=("clean", "mean"), n_articles=("nb_all", "size")).reset_index()


def stats(r: pd.Series) -> dict:
    cum, sd = (1 + r).cumprod(), r.std(ddof=1)
    return {"days": len(r), "mean_bp": r.mean() * 1e4, "t": r.mean() / sd * np.sqrt(len(r)) if sd > 0 else np.nan,
            "sharpe": r.mean() / sd * np.sqrt(252) if sd > 0 else np.nan, "mdd_pct": (cum / cum.cummax() - 1).min() * 100,
            "pnl_10k_krw": r.sum() * e13.CAPITAL / 1e4, "win_rate": (r > 0).sum() / max((r != 0).sum(), 1), "idle_days": (r == 0).mean()}


def limit_buffer(picks: pd.DataFrame) -> None:
    """지정가 한도(15:19 가격 × (1 + 여유율))를 얼마로 잡느냐에 따라 놓치는 거래와 성과가 어떻게 달라지는가(2017~2025)."""
    f = pd.read_parquet(STRAT / "panels" / "filter_features.parquet", columns=["date", "gicode", "prev_raw", "r_1519", "c0_raw"])
    p = picks.merge(f, on=["date", "gicode"], how="inner")
    p = p[(p["prev_raw"] > 0) & p["r_1519"].notna()]
    drift = p["c0_raw"] / (p["prev_raw"] * (1 + p["r_1519"])) - 1      # 15:19 가격 대비 종가
    net = p["ret_cto"] - (e13.BUY_FEE + e13.SELL_FEE)
    days = p["date"].nunique()   # 선정이 있었던 날
    rows = [{"buffer": "없음(시장가)", "missed_share": 0.0, "mean_net_bp_filled": net.mean() * 1e4, "mean_net_bp_missed": np.nan,
             "sum_net_bp_per_day": net.sum() / N / days * 1e4}]
    for b in (0.005, 0.01, 0.02, 0.03, 0.05, 0.10):
        miss = drift > b
        rows.append({"buffer": f"{b:.1%}", "missed_share": miss.mean(), "mean_net_bp_filled": net[~miss].mean() * 1e4,
                     "mean_net_bp_missed": net[miss].mean() * 1e4, "sum_net_bp_per_day": net[~miss].sum() / N / days * 1e4})
    out = pd.DataFrame(rows).round(3)
    out.to_csv(OUT / "limit_buffer.csv", index=False, encoding="utf-8")
    q = drift.quantile([0.01, 0.05, 0.25, 0.5, 0.75, 0.95, 0.99]).mul(1e4).round(1)
    q.rename("drift_bp").rename_axis("quantile").to_csv(OUT / "close_drift_quantiles.csv", encoding="utf-8")
    print(out.to_string(index=False)); print(q.to_string())


def main() -> None:
    OUT.mkdir(exist_ok=True)
    al, cal = e13.build()
    ind = pd.read_parquet(EXT / "data" / "market_indicators_daily.parquet")

    two = al.drop(columns=[SCORE, "n_articles"]).merge(two_outlet_scores(), on=["date", "gicode"], how="inner")
    daily, trades, rows, fills = {}, {}, [], []
    for label, frame in {"3": al, "2": two}.items():
        rule = frame["r_signal"].between(0.03, 0.10) & (frame["good"] | ~frame["big"])
        picks = topn(frame, SCORE, N, rule)
        for name, scen in SCENARIOS.items():
            d, tr = e13.simulate(picks, N, e13.SCEN[scen], cal)
            daily[f"{name}_{label}"], trades[f"{name}_{label}"] = d, tr
            for period, (a, z) in PERIODS.items():
                x = d.loc[a:z]
                if not len(x):
                    continue
                t = tr[(tr["date"] >= a) & (tr["date"] <= z)]
                row = {"outlets": int(label), "fill": name, "period": period, **stats(x["ret"]), "invested": x["invested"].mean()}
                rows.append(row)
                if period in ("2017~2021", "2022~2025", "2017~2025", "2026", "전체"):
                    fills.append({**{k: row[k] for k in ("outlets", "fill", "period", "mean_bp", "t", "mdd_pct")},
                                  "filled_value_share": t["buy_val"].sum() / max(t["want_val"].sum(), 1), "capped_share": t["capped"].mean(),
                                  "tick_hit_share": t["tick_hit"].mean(), "unsold_at_open_share": t["over_share"].mean(),
                                  "trades": int((t["buy_val"] > 0).sum())})

    out = pd.DataFrame({k: v["ret"] for k, v in daily.items() if k.split("_")[0] in ("ideal", "design") or k.startswith("all_tick")})
    out["invested_design_3"] = daily["design_3"]["invested"]
    out["market"] = ind["mkt_ret"].reindex(out.index)          # 전 종목 시가총액 가중 수익률(종가→종가)
    out["market_overnight_ew"] = ind["mkt_cto_ew"].reindex(out.index)   # 전 종목 동일가중 종가→익일 시가
    out.index.name = "date"
    out.round(8).to_csv(OUT / "daily_returns.csv", encoding="utf-8")
    pd.DataFrame(rows).round(4).to_csv(OUT / "summary_by_period.csv", index=False, encoding="utf-8")
    pd.DataFrame(fills).round(4).to_csv(OUT / "fill_assumptions.csv", index=False, encoding="utf-8")

    # 선정 종목 수와 종가 단일가에서 내 주문이 차지하는 크기(종목은 내보내지 않는다)
    tr = trades[f"design_{len(TWO)}"]   # 운용과 같은 매체 구성
    part = (e13.CAPITAL / N) / tr["cav"]
    bins = pd.cut(part, [0, 0.01, 0.05, 0.10, 0.5, np.inf], labels=["<1%", "1~5%", "5~10%", "10~50%", ">50%"])
    g = tr.assign(bin=bins).groupby("bin", observed=False)
    pd.DataFrame({"trades": g.size(), "mean_overnight_bp": g["ret_cto"].mean() * 1e4}).round(2).to_csv(OUT / "participation_bins.csv", encoding="utf-8")
    per_day = trades[f"ideal_{len(TWO)}"].groupby("date").size().reindex(cal).fillna(0).astype(int)
    per_day.value_counts().sort_index().rename("days").rename_axis("names_per_day").to_csv(OUT / "names_per_day.csv", encoding="utf-8")

    limit_buffer(trades[f"ideal_{len(TWO)}"])

    s = pd.DataFrame(rows)
    print(s[s["period"].isin(["2017~2025", "2026 1~7월", "2026 8~11월", "2026", "전체"]) & s["fill"].isin(["ideal", "design", "all_tick"])]
          .round(2).to_string(index=False))


if __name__ == "__main__":
    main()
