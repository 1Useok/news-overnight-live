"""수집한 기사를 연구 단계와 같은 전처리에 태우는 어댑터.

전처리 규칙 자체는 `canonical.py`(연구 파이프라인에서 그대로 옮긴 코드)에 있다.
여기서는 입력 형식을 맞추고, 연구 코드에서 파일 입출력과 묶여 있던 기업 매핑 반복문만 같은 순서로 다시 적었다.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from newslive.collect.types import Article
from newslive.text import canonical as cn

SOURCE_FILE = "live"


def to_frame(articles: Sequence[Article]) -> pd.DataFrame:
    """기사 목록을 연구 파이프라인의 원자료 형식으로 바꾼다. 행 순서는 (게재 시각, 주소)로 고정한다."""
    rows = sorted(articles, key=lambda a: (a.published_at, a.url))
    return pd.DataFrame({
        "source_file": SOURCE_FILE,
        "row_id": np.arange(len(rows), dtype="int64"),
        "news_id": [a.url for a in rows],
        "source_date": [a.published_at.strftime("%Y%m%d") for a in rows],
        "provider": [a.outlet for a in rows],
        "title": [a.title for a in rows],
        "body_200": [a.body_200 for a in rows],
        "timestamp": [a.published_at.strftime("%Y-%m-%d %H:%M:%S") for a in rows],
        "first_seen_at": [a.first_seen_at.isoformat() for a in rows],
    })


@dataclass
class Tagger:
    """제목 + 본문 앞 200자에서 그날 상장된 기업이 정확히 하나일 때만 그 기업으로 매핑한다."""

    alias_history: Path
    alias_overrides: Path
    valid_gicodes: Collection[str] | None = None   # None이면 별칭 사전의 모든 종목

    def __post_init__(self) -> None:
        valid = set(self.valid_gicodes) if self.valid_gicodes is not None else set(
            pd.read_csv(self.alias_history, usecols=["gicode"], dtype="string", encoding="utf-8-sig")["gicode"].dropna()
        )
        # 매칭기는 상장폐지 종목의 별칭까지 넣어 만든다. '가장 긴 별칭 우선' 규칙에서
        # 폐지 종목의 긴 이름이 상장 종목의 짧은 이름으로 잘못 잡히는 것을 막기 위해서다(연구 코드와 같은 동작).
        (self._alias_norms, self._alias_to_codes, self._display, self._matcher, self._context_blocks,
         self.removed) = cn.build_alias_matcher(self.alias_history, valid, self.alias_overrides)

    def _hits(self, text: str) -> list[str]:
        hits: list[str] = []
        seen: set[str] = set()
        for pattern_idx, start, end in self._matcher.find_matches_as_indexes(text):
            alias_norm = self._alias_norms[pattern_idx]
            if alias_norm in seen or cn.context_blocked(alias_norm, start, end, text, self._context_blocks):
                continue
            seen.add(alias_norm)
            hits.append(alias_norm)
        return hits

    def tag_one(self, title: str, body: str, listed: Collection[str]) -> tuple[str, str]:
        """(상태, 종목코드). 상태는 none / single / no_listed_match / ambiguous."""
        hits = self._hits(cn.normalize_name(title + " " + body))
        candidates = {code for alias in hits for code in self._alias_to_codes[alias] if code in listed}
        if not hits:
            return "none", ""
        if len(candidates) == 1:
            return "single", next(iter(candidates))
        return ("no_listed_match", "") if not candidates else ("ambiguous", "")

    def tag(self, frame: pd.DataFrame, listed_on: Callable[[str], Collection[str]]) -> pd.DataFrame:
        """`listed_on(YYYYMMDD)`은 그날 상장 종목 집합. 단일 기업으로 매핑된 행만 돌려준다."""
        cache: dict[str, Collection[str]] = {}
        statuses, codes = [], []
        for title, body, day in zip(frame["title"].fillna("").astype(str), frame["body_200"].fillna("").astype(str),
                                    frame["source_date"].astype(str)):
            if day not in cache:
                cache[day] = listed_on(day)
            status, code = self.tag_one(title, body, cache[day])
            statuses.append(status)
            codes.append(code)
        out = frame.copy()
        out["company_tag_status"] = statuses
        out["gicode"] = codes
        self.last_status_counts = dict(pd.Series(statuses).value_counts())
        return out[out["company_tag_status"].eq("single")].reset_index(drop=True)


def _tokenize_once(texts: list[str]) -> list[list[str] | None]:
    """한 번 분석한다. 묶음 전체가 실패하면 한 건씩 다시 하고, 끝내 실패한 글은 None으로 둔다."""
    try:
        return list(cn.tokenize_chunk(texts))
    except Exception:
        out: list[list[str] | None] = []
        for text in texts:
            try:
                out.append(cn.tokenize_chunk([text])[0])
            except Exception:
                out.append(None)
        return out


def stable_tokenize(texts: list[str]) -> tuple[list[list[str]], dict[str, int]]:
    """형태소 분석을 두 번 해서 결과가 같은 것만 그대로 쓴다.

    분석기는 드물게 깨진 문자열을 돌려주거나 예외를 낸다(연구 단계에서도 확인된 경계 사례).
    15:05에 한 번 죽으면 그날 신호가 없으므로, 두 번의 결과가 다르거나 실패한 글만 세 번째로 분석해 다수결로 정한다.
    """
    first, second = _tokenize_once(texts), _tokenize_once(texts)
    out: list[list[str]] = []
    stats = {"retried": 0, "unresolved": 0}
    for text, a, b in zip(texts, first, second):
        if a is not None and a == b:
            out.append(a)
            continue
        stats["retried"] += 1
        c = _tokenize_once([text])[0]
        agreed = next((x for x, y in ((a, b), (a, c), (b, c)) if x is not None and x == y), None)
        if agreed is None:
            stats["unresolved"] += 1   # 점수를 낼 수 없는 기사로 둔다(빈 토큰은 점수 NaN)
        out.append(agreed if agreed is not None else [])
    return out, stats


def preprocess(tagged: pd.DataFrame) -> pd.DataFrame:
    """완전 중복 제거 → 형태소 분석 → 가격반응 판정. 규칙은 모두 연구 코드 그대로다."""
    if tagged.empty:
        return tagged.assign(body_200_tokens=[], price_reaction_max_broad=[])
    frame, _ = cn.add_article_ids_and_remove_exact_duplicates(tagged)
    tokens, stats = stable_tokenize(frame["body_200"].fillna("").astype(str).tolist())
    frame["body_200_tokens"] = tokens
    frame.attrs["tokenize_stats"] = stats
    frame, _ = cn.add_price_reaction_flags(frame)
    return frame


def augment_aliases(alias_history: Path, current_names: dict[str, str], out_path: Path) -> int:
    """별칭 사전에 없는 신규 상장 종목을 현재 이름으로 덧붙인 사본을 만든다. 덧붙인 수를 돌려준다."""
    aliases = pd.read_csv(alias_history, dtype="string", encoding="utf-8-sig")
    known = set(aliases["gicode"].dropna())
    extra = pd.DataFrame(
        [{"gicode": code, "stock_code": code[1:], "alias": name, "alias_norm": cn.normalize_name(name), "source_lang": "ko"}
         for code, name in current_names.items() if code not in known and name]
    )
    pd.concat([aliases, extra], ignore_index=True).to_csv(out_path, index=False, encoding="utf-8-sig")
    return len(extra)


def status_summary(frame: pd.DataFrame) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for provider, n in frame.groupby("provider").size().items():
        counts[str(provider)] = int(n)
    return dict(counts)
