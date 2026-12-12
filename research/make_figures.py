"""`research/tables`의 집계표로 문서에 쓰는 그림을 만든다.

    python research/make_figures.py

입력은 저장소에 있는 표뿐이라 누구나 다시 그릴 수 있다. 결과는 `docs/figures`에 저장된다.
"""
from __future__ import annotations

from pathlib import Path as FilePath

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd
from matplotlib.patches import PathPatch
from matplotlib.path import Path

HERE = FilePath(__file__).resolve().parent
TABLES, OUT = HERE / "tables", HERE.parent / "docs" / "figures"

BLUE, ORANGE, AQUA = "#257de0", "#f47230", "#00b894"
INK, INK2, GRID, AXIS, MUTED = "#191919", "#666666", "#e7e7e7", "#c2c2c2", "#b9b9b9"
OUTLETS = 2   # 운용 시스템이 직접 수집하는 매체 수(매일경제, 헤럴드경제)

plt.rcParams.update({
    "font.family": ["Malgun Gothic", "AppleGothic", "NanumGothic", "sans-serif"], "axes.unicode_minus": False,
    "font.size": 10, "text.color": INK, "axes.labelcolor": INK2, "xtick.color": INK2, "ytick.color": INK2,
    "axes.edgecolor": AXIS, "axes.linewidth": 0.8, "figure.facecolor": "white", "axes.facecolor": "white", "savefig.dpi": 200,
})


def frame(ax, *, zero: bool = True) -> None:
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    ax.tick_params(length=0)
    if zero:
        ax.axhline(0, color=AXIS, linewidth=0.8, zorder=1)
        ax.spines["bottom"].set_visible(False)


def title(ax, head: str, sub: str) -> None:
    ax.text(0, 1.13, head, transform=ax.transAxes, fontsize=12.5, fontweight="bold", va="bottom")
    ax.text(0, 1.04, sub, transform=ax.transAxes, fontsize=9.5, color=INK2, va="bottom")


def column(ax, x: float, value: float, color: str, width: float, round_px: float = 4) -> None:
    """데이터 쪽 끝만 둥글고 기준선 쪽은 각진 막대. 축 범위를 정한 뒤에 불러야 한다."""
    if value == 0:
        return
    to_data = ax.transData.inverted().transform
    px = round_px * ax.figure.dpi / 72
    dx = min(abs(to_data((px, 0))[0] - to_data((0, 0))[0]), width / 2)
    dy = min(abs(to_data((0, px))[1] - to_data((0, 0))[1]), abs(value)) * (1 if value > 0 else -1)
    left, right = x - width / 2, x + width / 2
    path = Path([(left, 0), (left, value - dy), (left, value), (left + dx, value), (right - dx, value), (right, value),
                 (right, value - dy), (right, 0), (left, 0)],
                [Path.MOVETO, Path.LINETO, Path.CURVE3, Path.CURVE3, Path.LINETO, Path.CURVE3, Path.CURVE3, Path.LINETO, Path.CLOSEPOLY])
    ax.add_patch(PathPatch(path, linewidth=0, facecolor=color, zorder=3))


def fig_cumulative(daily: pd.DataFrame) -> None:
    """체결 가정에 따라 같은 규칙의 누적 손익이 어떻게 달라지는가."""
    series = [(f"ideal_{OUTLETS}", "이상적 체결", ORANGE), (f"design_{OUTLETS}", "체결 제약 반영", BLUE),
              (f"all_tick_{OUTLETS}", "모든 거래가 한 호가 불리", AQUA)]
    fig, ax = plt.subplots(figsize=(10, 5.2))
    fig.subplots_adjust(left=0.07, right=0.80, top=0.82, bottom=0.10)
    for col, name, color in series:
        cum = daily[col].cumsum() * 100
        ax.plot(cum.index, cum.to_numpy(), color=color, linewidth=2, solid_capstyle="round", solid_joinstyle="round", zorder=3)
        ax.plot([cum.index[-1]], [cum.iloc[-1]], "o", color=color, markersize=8, markeredgecolor="white", markeredgewidth=2, zorder=4, clip_on=False)
        ax.annotate(f"{name}\n{cum.iloc[-1]:+,.0f}%", (cum.index[-1], cum.iloc[-1]), xytext=(10, 0), textcoords="offset points",
                    va="center", fontsize=9.5, color=INK, linespacing=1.4)
    start = pd.Timestamp("2026-01-01")
    ax.axvspan(start, daily.index[-1], color="#f4f4f4", zorder=0, linewidth=0)
    ax.text(start, ax.get_ylim()[1], " 2026", fontsize=9, color=INK2, va="top")
    frame(ax)
    ax.yaxis.set_major_formatter(lambda v, _: f"{v:+,.0f}%" if v else "0")
    ax.set_xlim(daily.index[0], daily.index[-1])
    title(ax, "수익은 체결 가정에 달려 있다",
          f"누적 손익(매일 투입하는 200만원 대비 %, 단리) · 2017-01 ~ 2026-11 · 비용 차감 뒤 · 수집 매체 {OUTLETS}곳 기준")
    fig.savefig(OUT / "cumulative_by_fill.png")
    plt.close(fig)


def fig_by_period(summary: pd.DataFrame, daily: pd.DataFrame) -> None:
    """연도별 하루 평균과 2026년 월별 흐름."""
    s = summary[(summary["outlets"] == OUTLETS) & (summary["fill"] == "design")].set_index("period")
    years = [str(y) for y in range(2017, 2026)] + ["2026 1~7월", "2026 8~11월"]
    labels = [y if len(y) == 4 else "'26\n" + y[5:-1] for y in years]
    fig, (ax, bx) = plt.subplots(1, 2, figsize=(10, 4.6), gridspec_kw={"width_ratios": [1.25, 1]})
    fig.subplots_adjust(left=0.07, right=0.98, top=0.80, bottom=0.14, wspace=0.22)

    values = [s.loc[y, "mean_bp"] for y in years]
    ax.set_xlim(-0.6, len(years) - 0.4)
    ax.set_ylim(min(values) - 9, max(values) + 9)
    for i, v in enumerate(values):
        column(ax, i, v, BLUE, 0.5)
        ax.text(i, v + (1.5 if v >= 0 else -1.5), f"{v:+.0f}", ha="center", va="bottom" if v >= 0 else "top", fontsize=9)
    ax.set_xticks(range(len(years)), labels)
    frame(ax)
    title(ax, "2022년과 2026년 하반기에 손실", "체결 제약을 반영한 하루 평균 수익률(bp) · '26은 1~7월과 8~11월")

    d26 = daily.loc["2026", f"design_{OUTLETS}"]
    monthly = d26.groupby(d26.index.month).mean() * 1e4
    bx.set_xlim(monthly.index.min() - 0.6, monthly.index.max() + 0.6)
    bx.set_ylim(monthly.min() - 14, monthly.max() + 14)
    for m, v in monthly.items():
        column(bx, m, v, BLUE, 0.5)
        bx.text(m, v + (2.5 if v >= 0 else -2.5), f"{v:+.0f}", ha="center", va="bottom" if v >= 0 else "top", fontsize=9)
    bx.set_xticks(list(monthly.index), [f"{m}월" for m in monthly.index])
    frame(bx)
    title(bx, "2026년 월별", "하루 평균(bp) · 모델 학습 기간(2021~2025) 밖의 기사")
    fig.savefig(OUT / "by_period.png")
    plt.close(fig)


def fig_fill(fills: pd.DataFrame) -> None:
    """체결 가정 일곱 가지. 운용 시스템의 모의 체결이 쓰는 가정 하나만 강조한다."""
    names = {"ideal": "이상적: 원하는 금액 전부, 가격 영향 없음", "integer": "정수 주식만", "cap10": "정수 주식 + 단일가 거래대금의 10%까지만",
             "cap5": "상한 5%, 넘긴 물량은 한 호가 불리", "nocap_tick": "상한 없음, 대금의 5%를 넘으면 한 호가 불리",
             "design": "상한 10%, 5%를 넘으면 한 호가 불리  (운용 가정)", "all_tick": "상한 10%, 모든 거래가 한 호가 불리"}
    f = fills[(fills["outlets"] == OUTLETS) & (fills["period"] == "전체")].set_index("fill").loc[list(names)].sort_values("mean_bp")
    fig, ax = plt.subplots(figsize=(10, 3.9))
    fig.subplots_adjust(left=0.42, right=0.96, top=0.80, bottom=0.06)
    for i, (key, row) in enumerate(f.iterrows()):
        v = row["mean_bp"]
        ax.barh(i, v, height=0.42, color=BLUE if key == "design" else MUTED, linewidth=0, zorder=3)
        ax.text(v + (0.5 if v >= 0 else -0.5), i, f"{v:+.1f}bp  (t {row['t']:.1f})", va="center", ha="left" if v >= 0 else "right", fontsize=9.5)
        ax.text(-0.70, i, names[key], transform=ax.get_yaxis_transform(), va="center", ha="left", fontsize=10,
                fontweight="bold" if key == "design" else "normal")
    for side in ("top", "right", "bottom", "left"):
        ax.spines[side].set_visible(False)
    ax.axvline(0, color=AXIS, linewidth=0.8, zorder=1)
    ax.set_xticks([])
    ax.set_yticks([])
    ax.set_xlim(f["mean_bp"].min() - 1, f["mean_bp"].max() + 9)
    ax.text(-0.70, 1.17, "한 호가의 차이가 전략을 뒤집는다", transform=ax.transAxes, fontsize=12.5, fontweight="bold", va="bottom")
    ax.text(-0.70, 1.06, "체결 가정별 하루 평균 수익률 · 2017-01 ~ 2026-11 · 비용 차감 뒤", transform=ax.transAxes, fontsize=9.5, color=INK2, va="bottom")
    fig.savefig(OUT / "fill_assumptions.png")
    plt.close(fig)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    daily = pd.read_csv(TABLES / "daily_returns.csv", index_col="date", parse_dates=True)
    summary = pd.read_csv(TABLES / "summary_by_period.csv")
    fills = pd.read_csv(TABLES / "fill_assumptions.csv")
    fig_cumulative(daily)
    fig_by_period(summary, daily)
    fig_fill(fills)
    print("저장:", ", ".join(sorted(p.name for p in OUT.glob("*.png"))))


if __name__ == "__main__":
    main()
