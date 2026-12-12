"""운용 코드가 연구 단계와 같은 결과를 내는지 2026년 자료로 재생해 확인한다(비공개 자료가 있는 PC에서만 실행).

    python scripts/replay_check.py <Final 폴더> <extend_2026/data 폴더> <모델 폴더>

1. 기사 단위: 2026년 원자료를 운용 경로(매핑 → 중복 제거 → 형태소 → 가격반응 → 점수)에 넣어 기존 점수 파일과 비교
2. 종목-일 단위: 장중 기사를 모은 종목 점수와 기사 수를 기존 종목-일 파일과 비교
3. 선정 단위: 종목-일 자료와 시장 상태를 운용 선정 함수에 넣어 백테스트 선정 종목과 비교
"""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from newslive.model.nb import FrozenNB  # noqa: E402
from newslive.signal import firm_day as fdm  # noqa: E402
from newslive.signal.select import select  # noqa: E402
from newslive.signal.types import FirmDay, MarketSnapshot, QuoteSnapshot, Reason  # noqa: E402
from newslive.text.pipeline import Tagger, preprocess  # noqa: E402

KST = timezone(timedelta(hours=9))


def load_original(final_root: Path):
    path = final_root / "News_Preprocessing_Pipeline" / "code" / "run_news_preprocessing.py"
    spec = importlib.util.spec_from_file_location("original_pipeline", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["original_pipeline"] = module
    spec.loader.exec_module(module)
    return module


def main(final_root: Path, data: Path, model_dir: Path) -> dict:
    out: dict = {}
    res = final_root / "News_Preprocessing_Pipeline" / "resources"
    original = load_original(final_root)
    dates, listed, code_to_idx, _ = original.load_listing_universe(res / "listing_return_matrix.xlsx")
    codes = np.array(list(code_to_idx))

    def listed_on(day: str) -> set[str]:
        i = int(np.searchsorted(dates, np.datetime64(pd.Timestamp(day).date()), side="right")) - 1
        return set(codes[listed[i]]) if i >= 0 else set()

    # ---- 1. 기사 단위 ----
    raw = pd.read_parquet(data / "bigkinds_2026_raw.parquet")
    ref = pd.read_parquet(data / "news_2026_scored.parquet")
    tagger = Tagger(res / "company_alias_history.csv", res / "news_tagging_alias_filter_overrides.csv", valid_gicodes=set(code_to_idx))
    frame = preprocess(tagger.tag(raw, listed_on))
    frame["nb_all"] = FrozenNB.load(model_dir).score(frame["body_200_tokens"].tolist())
    m = frame.merge(ref, on="news_id", how="outer", suffixes=("", "_ref"), indicator=True)
    both = m[m["_merge"] == "both"]
    out["articles"] = {
        "raw": int(len(raw)), "live_path": int(len(frame)), "reference": int(len(ref)),
        "only_live": int((m["_merge"] == "left_only").sum()), "only_reference": int((m["_merge"] == "right_only").sum()),
        "company_mismatch": int((both["gicode"] != both["gicode_ref"]).sum()),
        "token_mismatch": int(sum(list(a) != list(b) for a, b in zip(both["body_200_tokens"], both["body_200_tokens_ref"]))),
        "price_flag_mismatch": int((both["price_reaction_max_broad"] != both["price_reaction_max_broad_ref"]).sum()),
        "score_max_abs_diff": float(np.nanmax(np.abs(both["nb_all"] - both["nb_all_ref"]))),
        "score_nan_mismatch": int((both["nb_all"].isna() != both["nb_all_ref"].isna()).sum()),
    }

    # ---- 2. 종목-일 단위 ----
    fd_ref = pd.read_parquet(data / "firm_day_2026.parquet")
    fd_ref["date"] = pd.to_datetime(fd_ref["date"])
    rows = []
    for day in sorted(fd_ref["date"].unique()):
        d = pd.Timestamp(day).date()
        day_frame = fdm.intraday(frame[frame["timestamp"].str[:10] == d.isoformat()], d)
        rows += [{"date": pd.Timestamp(d), "gicode": "A" + f.code, "score": f.score, "n": f.n_articles} for f in fdm.aggregate(day_frame)]
    mine = pd.DataFrame(rows)
    j = fd_ref.merge(mine, on=["date", "gicode"], how="left")
    score_diff = (j["score"].astype(float) - j["nb_no_pr"].astype(float)).abs()
    out["firm_days"] = {
        "reference_rows": int(len(fd_ref)), "matched": int(j["n"].notna().sum()),
        "n_articles_mismatch": int((j["n"] != j["n_articles"]).sum()),
        "score_nan_mismatch": int((j["score"].isna() != j["nb_no_pr"].isna()).sum()),
        "score_max_abs_diff": float(score_diff.max()),
    }

    # ---- 3. 선정 단위 ----
    ind = pd.read_parquet(data / "market_indicators_daily.parquet")
    t0 = datetime(2026, 1, 1, 15, 19, 40, tzinfo=KST)
    same = total = 0
    diffs = []
    for day, g in fd_ref.groupby("date"):
        if day not in ind.index or pd.isna(ind.loc[day, "mkt_ret"]):
            continue
        up_market = bool(ind.loc[day, "mkt_ret"] > 0)
        eligible = g[g["tradable"] & g["nb_no_pr"].notna() & g["r_signal"].between(0.03, 0.10)]
        if not up_market:
            eligible = eligible[~(eligible["mcap_dm1"] >= 1e12)]
        expected = eligible.sort_values(["nb_no_pr", "n_articles", "gicode"], ascending=[False, False, True]).head(3)["gicode"].tolist()

        firm_days = [FirmDay(r.gicode[1:], None if pd.isna(r.nb_no_pr) else float(r.nb_no_pr), int(r.n_articles)) for r in g.itertuples()]
        quotes = {r.gicode[1:]: QuoteSnapshot(r.gicode[1:], 1.0 + r.r_signal, 1.0, 10.0, None if pd.isna(r.mcap_dm1) else float(r.mcap_dm1), False, False, t0)
                  for r in g.itertuples() if pd.notna(r.r_signal)}
        market = MarketSnapshot(kospi_last=101.0 if up_market else 99.0, kospi_prev_close=100.0, ts=t0)
        got = ["A" + d.code for d in select(firm_days, quotes, market, t0) if d.reason is Reason.SELECTED]
        total += 1
        same += got == expected
        if got != expected:
            diffs.append({"date": str(pd.Timestamp(day).date()), "live": got, "backtest": expected})
    out["selection"] = {"days": total, "identical_days": int(same), "different": diffs[:10]}
    return out


if __name__ == "__main__":
    result = main(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]))
    print(json.dumps(result, ensure_ascii=False, indent=2))
