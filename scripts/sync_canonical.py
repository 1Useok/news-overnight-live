"""연구 단계 전처리 파이프라인에서 운용에 필요한 함수만 그대로 옮긴다.

    python scripts/sync_canonical.py <run_news_preprocessing.py 경로>

옮긴 코드는 손으로 고치지 않는다. 고칠 일이 생기면 원 파이프라인을 고치고 이 스크립트를 다시 돌린다.
원본의 해시를 함께 적어 두어, 운용 코드가 어느 판의 전처리와 같은지 확인할 수 있게 한다.
"""
from __future__ import annotations

import ast
import hashlib
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "src" / "newslive" / "text" / "canonical.py"

FUNCTIONS = {
    "normalize_name", "parse_alias_overrides", "build_alias_matcher", "context_blocked",
    "normalize_exact_duplicate_text", "exact_duplicate_mask_and_group_size", "add_article_ids_and_remove_exact_duplicates",
    "tokenize_chunk", "clean_text_series", "add_price_reaction_flags",
}
CONSTANTS = {
    "PIPELINE_VERSION", "EXPECTED_KIWIPIEPY_VERSION", "EXCLUDE_NAMES", "KEEP_MAJOR_FIRMS", "DROP_CHARS",
    "LEGAL_PREFIX_SUFFIX", "EXCLUDE_NORM", "KEEP_NORM", "TOKEN_CLEAN_RE", "KOREAN_FORM_RE", "RESIDUAL_PATTERNS",
    "EQUITY_MOVE_RE", "NUMERIC_TRADE_RE", "SESSION_RE", "FLOW_MOVE_RE", "CAUSAL_REACTION_RE", "RECORD_MOVE_RE",
    "STOCK_GROUP_MOVE_RE", "UNANCHORED_LIMIT_RE", "UNANCHORED_EQUITY_QUOTE_RE", "ENGLISH_PRICE_SECTION_RE", "OHLC_RE",
}

HEADER = '''"""연구 단계 전처리 파이프라인(v{version})에서 수정 없이 옮긴 함수.

이 파일은 `scripts/sync_canonical.py`가 만든다. 직접 고치지 않는다.
원본 sha256: {sha}

옮긴 것: 기업 이름 정규화와 별칭 매칭, 완전 중복 제거, 형태소 분석, 가격반응 기사 판정.
백테스트와 실전이 같은 전처리를 쓰도록, 다시 구현하지 않고 같은 코드를 쓴다.
"""
# fmt: off
from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
import pandas as pd
from ahocorasick_rs import AhoCorasick, MATCHKIND_LEFTMOST_LONGEST

'''


def main(source: Path) -> None:
    raw = source.read_bytes()
    text = raw.decode("utf-8")
    lines = text.splitlines()
    tree = ast.parse(text)
    chunks: list[str] = []
    found: set[str] = set()
    version = "?"
    for node in tree.body:
        name = None
        if isinstance(node, ast.FunctionDef) and node.name in FUNCTIONS:
            name = node.name
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target = node.targets[0].id
            if target in CONSTANTS or target.startswith("PRICE_"):
                name = target
                if target == "PIPELINE_VERSION":
                    version = ast.literal_eval(node.value)
        if name is None:
            continue
        found.add(name)
        chunks.append("\n".join(lines[node.lineno - 1 : node.end_lineno]))
    missing = (FUNCTIONS | CONSTANTS) - found
    if missing:
        raise SystemExit(f"원본에서 찾지 못함: {sorted(missing)}")
    body = HEADER.format(version=version, sha=hashlib.sha256(raw).hexdigest()) + "\n\n\n".join(chunks) + "\n"
    OUT.write_text(body, encoding="utf-8", newline="\n")
    print(f"{OUT.name}: 함수 {len(FUNCTIONS)}개, 상수 {len(found) - len(FUNCTIONS)}개, {len(body.splitlines())}줄")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
