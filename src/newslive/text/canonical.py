"""연구 단계 전처리 파이프라인(v1.0.0)에서 수정 없이 옮긴 함수.

이 파일은 `scripts/sync_canonical.py`가 만든다. 직접 고치지 않는다.
원본 sha256: e8b9254c50626849fbf7be7d99b6cb883a41649da71bdc54aa43ed8ed0014be0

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

PIPELINE_VERSION = "1.0.0"


EXPECTED_KIWIPIEPY_VERSION = "0.22.1"


EXCLUDE_NAMES = set(
    "대상 동서 선진 화신 대동 우진 서연 일승 신원 성우 신흥 선광 대창 서한 노을 서남 유신 대모 대원 "
    "서원 태양 전방 파수 우성 협진 남성 삼진 진영 국보 한창 진도 삼일 유성 중원 부흥 일진 청구 주일 "
    "일신 신화 신비 자강 대국 도움 야호 무학 보락 상보 승일 본느 원림 풍강 세중 세동 베셀 한탑 알톤 "
    "웹스 태화 대호 고제 성담 세신 고합 봉신 남신 경동 갑을 미우 흥양 기산 삼신 삼산 동신 건영 세원 "
    "교하 석천 논노 금경 호승 풍연 훈영 광일 우경 대륭 폴켐 쌈지 럭슬 소예 호성 보홍 한텔 포넷 예당 "
    "우전 업필 다휘 쿨투 한프 휘튼 모젬 세실 평산 신텍 연우 썬텍 화진 모다 켐온 쿠첸 대유 애닉 완리 "
    "동양 동방 서산 익산 남양 광무 방림 대덕 세방 핑거 레몬 레이 코디 나노 캐리 배럴 카스 포톤 테라 "
    "엔써 마인 옥션 타임 퓨전 리드 CS TP SG 데코 다다 JS 3R GV VK CL EG YW E8 대교 미원 기린 하스 "
    "러셀 한일 백산 벽산 비락 피죤 인켈 캡스 팬택".split()
)


KEEP_MAJOR_FIRMS = set(
    "기아 SK KT LG 두산 한화 LS CJ GS 효성 농심 씨젠 한샘 안랩 쏘카 한섬 한진 하림 DB 넥센 대우 "
    "풍산 휴젤 보령 다날 테스 웅진 바텍 오공 신풍 한독 오텍 신한 금양".split()
)


DROP_CHARS = re.compile(r"""[\s\u00a0`'\"“”‘’·ㆍ.,/\\|:;!\?\[\]\{\}_\-–—&]+""")


LEGAL_PREFIX_SUFFIX = ["주식회사", "유한회사", "합자회사", "(주)", "㈜", "(유)", "(합)"]


def normalize_name(value: object) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    text = unicodedata.normalize("NFKC", str(value)).strip()
    for token in LEGAL_PREFIX_SUFFIX:
        if text.startswith(token):
            text = text[len(token) :]
        if text.endswith(token):
            text = text[: -len(token)]
    return DROP_CHARS.sub("", text).upper()


EXCLUDE_NORM = {normalize_name(x) for x in EXCLUDE_NAMES}


KEEP_NORM = {normalize_name(x) for x in KEEP_MAJOR_FIRMS}


def parse_alias_overrides(path: Path) -> tuple[set[str], dict[str, dict[str, list[str]]]]:
    overrides = pd.read_csv(path, encoding="utf-8-sig")
    excluded: set[str] = set()
    blocks: dict[str, dict[str, list[str]]] = defaultdict(lambda: {"prefix": [], "suffix": []})
    for row in overrides.itertuples(index=False):
        alias_norm = normalize_name(row.alias_norm)
        if str(row.action) == "exclude":
            excluded.add(alias_norm)
            continue
        if str(row.action) != "context_block":
            continue
        rule = "" if pd.isna(row.rule) else str(row.rule)
        for part in rule.split(";"):
            if ":" not in part:
                continue
            side, values = part.split(":", 1)
            side = side.strip()
            if side not in {"prefix", "suffix"}:
                continue
            for value in values.split("|"):
                normalized = normalize_name(value)
                if normalized:
                    blocks[alias_norm][side].append(normalized)
    return excluded, dict(blocks)


def build_alias_matcher(
    alias_path: Path,
    valid_gicodes: set[str],
    override_path: Path,
) -> tuple[list[str], dict[str, set[str]], dict[str, list[str]], AhoCorasick, dict[str, dict[str, list[str]]], dict[str, int]]:
    excluded, context_blocks = parse_alias_overrides(override_path)
    aliases = pd.read_csv(
        alias_path,
        dtype={"gicode": "string", "stock_code": "string"},
        encoding="utf-8-sig",
    )
    aliases = aliases[aliases["gicode"].isin(valid_gicodes)]
    aliases = aliases[aliases["source_lang"].fillna("ko").ne("en")]
    alias_to_codes: dict[str, set[str]] = defaultdict(set)
    alias_to_display: dict[str, set[str]] = defaultdict(set)
    removed: Counter[str] = Counter()
    for row in aliases.itertuples(index=False):
        raw_alias = str(row.alias).strip() if pd.notna(row.alias) else ""
        alias_norm = normalize_name(raw_alias)
        if len(alias_norm) < 2:
            removed["short_or_empty"] += 1
            continue
        if alias_norm in excluded:
            removed["override_exclude"] += 1
            continue
        if (
            (raw_alias in EXCLUDE_NAMES or alias_norm in EXCLUDE_NORM)
            and raw_alias not in KEEP_MAJOR_FIRMS
            and alias_norm not in KEEP_NORM
        ):
            removed["blacklist"] += 1
            continue
        if len(alias_norm) == 2 and raw_alias not in KEEP_MAJOR_FIRMS and alias_norm not in KEEP_NORM:
            removed["two_char_not_whitelisted"] += 1
            continue
        alias_to_codes[alias_norm].add(str(row.gicode))
        alias_to_display[alias_norm].add(raw_alias)
    if "A055550" in valid_gicodes:
        alias_norm = normalize_name("신한금융지주")
        alias_to_codes[alias_norm].add("A055550")
        alias_to_display[alias_norm].add("신한금융지주")
    alias_norms = sorted(alias_to_codes, key=lambda x: (len(x), x), reverse=True)
    matcher = AhoCorasick(alias_norms, matchkind=MATCHKIND_LEFTMOST_LONGEST)
    display = {k: sorted(v, key=lambda x: (len(x), x)) for k, v in alias_to_display.items()}
    return alias_norms, alias_to_codes, display, matcher, context_blocks, dict(removed)


def context_blocked(
    alias_norm: str,
    start: int,
    end: int,
    text: str,
    rules: dict[str, dict[str, list[str]]],
) -> bool:
    rule = rules.get(alias_norm)
    if not rule:
        return False
    return any(text[max(0, start - len(x)) : start] == x for x in rule.get("prefix", [])) or any(
        text[end : end + len(x)] == x for x in rule.get("suffix", [])
    )


def normalize_exact_duplicate_text(series: pd.Series) -> pd.Series:
    return (
        series.fillna("")
        .astype(str)
        .map(lambda value: unicodedata.normalize("NFKC", value))
        .str.replace(r"\s+", " ", regex=True)
        .str.strip()
    )


def exact_duplicate_mask_and_group_size(frame: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    work = pd.DataFrame(index=frame.index)
    work["normalized_title"] = normalize_exact_duplicate_text(frame["title"])
    work["normalized_body_200"] = normalize_exact_duplicate_text(frame["body_200"])
    source_date = pd.to_datetime(
        frame["source_date"].astype("string").str.replace(r"\.0$", "", regex=True),
        format="%Y%m%d",
        errors="coerce",
    )
    published_at = pd.to_datetime(frame["timestamp"], errors="coerce", utc=True).dt.tz_localize(None)
    work["effective_published_at"] = published_at.fillna(source_date)
    work["input_order"] = np.arange(len(frame), dtype=np.int64)
    exact_keys = ["normalized_title", "normalized_body_200"]
    sorted_index = work.sort_values(
        ["effective_published_at", "input_order"],
        kind="mergesort",
        na_position="last",
    ).index
    duplicate_mask = pd.Series(False, index=frame.index)
    duplicate_mask.loc[sorted_index] = work.loc[sorted_index].duplicated(exact_keys, keep="first").to_numpy()
    group_sizes = work.groupby(exact_keys, dropna=False, sort=False)["input_order"].transform("size")
    return duplicate_mask, group_sizes


def add_article_ids_and_remove_exact_duplicates(frame: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, int]]:
    duplicate_mask, group_sizes = exact_duplicate_mask_and_group_size(frame)
    before = len(frame)
    frame = frame.loc[~duplicate_mask].copy().reset_index(drop=True)
    frame["exact_duplicate_group_size"] = group_sizes.loc[~duplicate_mask].to_numpy(dtype=np.int32)
    frame["exact_duplicates_removed"] = frame["exact_duplicate_group_size"] - 1
    frame["article_key"] = frame["source_file"].astype(str) + "::" + frame["row_id"].astype(str)
    frame["article_uid"] = frame["article_key"].map(
        lambda value: hashlib.sha256(value.encode("utf-8")).hexdigest()
    )
    if not frame["article_uid"].is_unique:
        raise AssertionError("article_uid is not unique after exact deduplication")
    return frame, {
        "rows_before_exact_dedup": int(before),
        "exact_duplicate_rows_removed": int(duplicate_mask.sum()),
        "rows_after_exact_dedup": int(len(frame)),
    }


TOKEN_CLEAN_RE = re.compile(r"[^가-힣a-zA-Z\s]")


KOREAN_FORM_RE = re.compile(r"^[가-힣]+$")


def tokenize_chunk(texts: list[str]) -> list[list[str]]:
    from kiwipiepy import Kiwi

    kiwi = Kiwi()
    output: list[list[str]] = []
    for value in texts:
        text = TOKEN_CLEAN_RE.sub(" ", value if isinstance(value, str) else "")
        text = re.sub(r"\s+", " ", text).strip()
        if not text:
            output.append([])
            continue
        result = None
        for attempt in range(2):
            try:
                result = kiwi.tokenize(text, normalize_coda=True)
                break
            except Exception:
                if attempt == 0:
                    kiwi = Kiwi()
        tokens: list[str] = []
        if result is not None:
            for token in result:
                if token.tag in {"NNP", "SN", "SL", "SH"}:
                    continue
                if token.tag in {"NNG", "XR"} and len(token.form) > 1 and KOREAN_FORM_RE.fullmatch(token.form):
                    tokens.append(token.form)
                elif token.tag in {"VV", "VA"} and KOREAN_FORM_RE.fullmatch(token.form):
                    tokens.append(token.form + "다")
        output.append(tokens)
    return output


PRICE_STRICT_MARKER_RE = re.compile(r"(?:\[|\(|【)?\s*(?:특징주|장중수급포착)\b", re.IGNORECASE)


PRICE_SECTION_MARKER_RE = re.compile(r"(?:\[|\(|【)?\s*(?:Hot\s*[- ]?\s*Line|핫스톡|급등주)\b", re.IGNORECASE)


PRICE_STRONG_TITLE_RE = re.compile(r"(?:상한가|하한가|신고가|신저가|급등|급락)", re.IGNORECASE)


PRICE_NONSTOCK_CONTEXT_RE = re.compile(
    r"(?:매출|영업이익|순이익|수주|수출|생산|판매|물가|환율|원화|엔화|달러|유가).{0,12}(?:급등|급락|상승|하락|반등|반락)",
    re.IGNORECASE,
)


PRICE_TITLE_RE = re.compile(
    r"(?:상한가|하한가|신고가|신저가|급등|급락|강세|약세|반등|반락|오름세|내림세|상승세|하락세|폭등|폭락|치솟|들썩|고공행진|(?:주가|주식|증시|코스피|코스닥).{0,16}(?:상승|하락|올라|내려|뛰어))",
    re.IGNORECASE,
)


PRICE_QUOTE_RE = re.compile(
    r"(?:오전|오후)\s*\d{1,2}시(?:\s*\d{1,2}분)?\s*(?:현재|기준)?.{0,320}?(?:전일|전날|전 거래일)\s*(?:대비|보다).{0,180}?(?:%|퍼센트).{0,180}?(?:거래|기록|오르|내리|상승|하락|마감)|(?:전일|전날|전 거래일)\s*(?:대비|보다).{0,140}?(?:%|퍼센트).{0,140}?(?:거래되고|거래 중|마감|기록|오른|내린)|(?:현재|장중).{0,180}?(?:원에|%대).{0,100}?(?:거래|기록)",
    re.IGNORECASE,
)


PRICE_BODY_EXPLICIT_TRADE_RE = re.compile(
    r"(?:(?:오전|오후)\s*)?\d{1,2}시(?:\s*\d{1,2}분)?\s*(?:현재|기준).{0,260}?(?:전일|전날|전\s*거래일|시초가)\s*(?:대비|보다).{0,180}?(?:%|퍼센트|원).{0,180}?(?:거래|기록|상한가|하한가)|(?:전일|전날|전\s*거래일|시초가)\s*(?:대비|보다).{0,180}?(?:%|퍼센트).{0,180}?(?:거래되고|거래\s*중|기록\s*중)",
    re.IGNORECASE,
)


PRICE_BODY_DYNAMIC_RE = re.compile(
    r"(?:주가|관련주|테마주|종목).{0,140}?(?:요동|출렁|롤러코스터|랠리|고공행진|훨훨|껑충|곤두박질|추락|치솟|날아오르|상승세|하락세|강세|약세|급등|급락|상한가|하한가|최고가|최저가)|(?:요동|출렁|롤러코스터|랠리|고공행진|훨훨|껑충|곤두박질|추락|치솟|날아오르|급등|급락|상한가|하한가).{0,80}?(?:주가|관련주|테마주|종목)",
    re.IGNORECASE,
)


PRICE_BODY_EQUITY_CLOSE_RE = re.compile(
    r"(?:유가증권시장|코스닥시장).{0,280}?(?:%|원).{0,180}?(?:거래를\s*마쳤|거래를\s*마감|장을\s*마쳤|마감했다)|주가.{0,180}?(?:%|원).{0,140}?(?:거래를\s*마쳤|마감했다|장을\s*마쳤)",
    re.IGNORECASE,
)


PRICE_BODY_LIMIT_RE = re.compile(
    r"(?:장중|개장(?:과\s*동시에|\s*직후)?|이날).{0,180}?(?:가격\s*제한폭|상한가|하한가|최고가|최저가)",
    re.IGNORECASE,
)


PRICE_TITLE_DYNAMIC_RE = re.compile(
    r"(?:주가|종목|관련주|테마주|증시).{0,35}?(?:추락|곤두박질|요동|출렁|롤러코스터|랠리|훨훨|껑충|최고가|최저가)|(?:추락|곤두박질|요동|출렁|롤러코스터|랠리|훨훨|껑충|최고가|최저가).{0,35}?(?:주가|종목|관련주|테마주|증시)|(?:한달\s*새|한\s*달\s*새|최근\s*\d+\s*거래일).{0,40}?\d+(?:\.\d+)?\s*%.{0,20}?(?:올라|내려|상승|하락|급등|급락)",
    re.IGNORECASE,
)


PRICE_FALSE_CONTEXT_RE = re.compile(r"(?:주가\s*안정|주가연계|ELS|ELB|DLS|목표\s*주가|목표가|투자\s*의견|주가\s*전망|주가조작)", re.IGNORECASE)


PRICE_FORECAST_CONTEXT_RE = re.compile(
    r"(?:목표\s*주가|목표가|투자\s*의견|리포트|보고서|애널리스트|연구원|전망(?:했다|한다|된다|이다|된다며|하면서|으로)?|예상(?:했다|한다|된다|이다|된다며|하면서|으로)?)",
    re.IGNORECASE,
)


EQUITY_MOVE_RE = re.compile(
    r"(?:주가|주식|종목|관련주|테마주|코스피|코스닥|증시|유가증권시장|주식시장).{0,300}?(?:올랐|올라|오르|오른|끌어올|상승|뛰|뛴|치솟|강세|반등|상한가|신고가|최고가|고공행진|훨훨|껑충|요동|출렁|롤러코스터|폭등|랠리|지지부진|회복세|꿋꿋|꼿꼿|선방|버티|견조|흔들|횡보|제자리|그\s*자리|답보|보합|변동성|등락|고점|저점|바닥|정점|달성|돌파|경신|내렸|내려|내리|내린|끌어내|하락|떨어|떨어진|밀리|밀린|밀렸|빠지|빠진|빠졌|떨어졌|약세|반락|하한가|신저가|최저가|곤두박질|추락|폭락)|(?:올랐|올라|오르|오른|끌어올|상승|뛰|뛴|치솟|강세|반등|상한가|신고가|최고가|고공행진|훨훨|껑충|요동|출렁|롤러코스터|폭등|랠리|지지부진|회복세|꿋꿋|꼿꼿|선방|버티|견조|흔들|횡보|제자리|그\s*자리|답보|보합|변동성|등락|고점|저점|바닥|정점|달성|돌파|경신|내렸|내려|내리|내린|끌어내|하락|떨어|떨어진|밀리|밀린|밀렸|빠지|빠진|빠졌|떨어졌|약세|반락|하한가|신저가|최저가|곤두박질|추락|폭락).{0,180}?(?:주가|주식|종목|관련주|테마주|코스피|코스닥|증시)",
    re.IGNORECASE,
)


NUMERIC_TRADE_RE = re.compile(
    r"(?:주가|주식|종목|관련주|테마주|코스피|코스닥|증시|유가증권시장).{0,240}?(?:전일|전날|전\s*거래일|시초가|종가|장중).{0,180}?(?:\d+(?:\.\d+)?\s*%|\d[\d,]*\s*원).{0,140}?(?:올랐|내렸|상승|하락|거래|기록|마감|장을\s*마쳤)|(?:전일|전날|전\s*거래일|시초가|종가|장중).{0,180}?(?:\d+(?:\.\d+)?\s*%|\d[\d,]*\s*원).{0,140}?(?:올랐|내렸|상승|하락|거래|기록|마감|장을\s*마쳤).{0,180}?(?:주가|주식|종목|관련주|테마주|코스피|코스닥|증시)",
    re.IGNORECASE,
)


SESSION_RE = re.compile(r"(?:주가|주식|종목|관련주|테마주|코스피|코스닥|증시|유가증권시장|주식시장).{0,260}?(?:거래되고|거래\s*중|거래를\s*마쳤|장을\s*마쳤|마감했|장중\s*(?:고가|저가)|오름폭|하락폭|낙폭)", re.IGNORECASE)


FLOW_MOVE_RE = re.compile(r"(?:매수세|매도세|차익\s*실현|매물|수급).{0,140}?(?:몰리|유입|출회|쏟아|주가|종목|강세|약세|급등|급락|상승|하락|오르|내리)|(?:주가|종목|관련주|테마주).{0,140}?(?:매수세|매도세|차익\s*실현|매물|수급)", re.IGNORECASE)


CAUSAL_REACTION_RE = re.compile(r"(?:소식|기대감|우려|호재|악재|발표|보도).{0,120}?(?:주가|관련주|종목|테마주).{0,100}?(?:반응|상승|하락|급등|급락|강세|약세|올랐|내렸)|(?:주가|관련주|종목|테마주).{0,100}?(?:반응|상승|하락|급등|급락|강세|약세|올랐|내렸).{0,120}?(?:소식|기대감|우려|호재|악재|발표|보도)", re.IGNORECASE)


RECORD_MOVE_RE = re.compile(r"(?:주가|주식|종목|관련주|테마주|코스피|코스닥|증시|유가증권시장|주식시장).{0,180}?(?:사상|연중|장중|52주).{0,45}?(?:최고치|최저치|최고가|최저가|고점|저점).{0,100}?(?:돌파|경신|기록|찍)|(?:사상|연중|장중|52주).{0,45}?(?:최고치|최저치|최고가|최저가|고점|저점).{0,100}?(?:돌파|경신|기록|찍).{0,180}?(?:주가|주식|종목|관련주|테마주|코스피|코스닥|증시)", re.IGNORECASE)


STOCK_GROUP_MOVE_RE = re.compile(r"(?:[가-힣A-Za-z0-9·]{1,16}(?:株|주)|관련주|테마주).{0,100}?(?:랠리|질주|고공행진|폭등|폭락|등락|상승폭|하락폭|낙폭|오름폭|지지부진|숨\s*고르|상승|하락|강세|약세|급등|급락)|(?:랠리|질주|고공행진|폭등|폭락|등락|상승폭|하락폭|낙폭|오름폭|지지부진|숨\s*고르|상승|하락|강세|약세|급등|급락).{0,100}?(?:[가-힣A-Za-z0-9·]{1,16}(?:株|주)|관련주|테마주)", re.IGNORECASE)


UNANCHORED_LIMIT_RE = re.compile(r"(?:가격\s*제한폭|줄상한가|상한가\s*직행|하한가\s*직행|52주\s*(?:최고가|최저가)|연중\s*(?:최고가|최저가)|사상\s*(?:최고가|최저가))", re.IGNORECASE)


UNANCHORED_EQUITY_QUOTE_RE = re.compile(r"(?:\d+(?:\.\d+)?\s*%).{0,70}?(?:급등|급락|상승|하락|올랐|내렸|오른|내린).{0,100}?\d[\d,]*\s*원.{0,150}?(?:거래를\s*마쳤|마감|거래\s*중|거래되고)|\d[\d,]*\s*원.{0,100}?(?:거래를\s*마쳤|마감|거래\s*중|거래되고).{0,100}?(?:\d+(?:\.\d+)?\s*%).{0,70}?(?:급등|급락|상승|하락|올랐|내렸|오른|내린)", re.IGNORECASE)


ENGLISH_PRICE_SECTION_RE = re.compile(r"(?:\[|\(|【)?\s*(?:Hot\s*Stock|HotStock|핫\s*종목)\b", re.IGNORECASE)


OHLC_RE = re.compile(r"(?:어제|전일|전날).{0,120}?시가.{0,80}?고가.{0,80}?저가.{0,80}?종가.{0,120}?(?:마감|캔들|양봉|음봉)", re.IGNORECASE)


RESIDUAL_PATTERNS = {
    "residual_equity_move_hit": EQUITY_MOVE_RE,
    "residual_numeric_trade_hit": NUMERIC_TRADE_RE,
    "residual_session_hit": SESSION_RE,
    "residual_flow_move_hit": FLOW_MOVE_RE,
    "residual_causal_reaction_hit": CAUSAL_REACTION_RE,
    "residual_record_move_hit": RECORD_MOVE_RE,
    "residual_stock_group_move_hit": STOCK_GROUP_MOVE_RE,
    "residual_unanchored_limit_hit": UNANCHORED_LIMIT_RE,
    "residual_unanchored_equity_quote_hit": UNANCHORED_EQUITY_QUOTE_RE,
    "residual_english_price_section_hit": ENGLISH_PRICE_SECTION_RE,
    "residual_ohlc_hit": OHLC_RE,
}


def clean_text_series(series: pd.Series, limit: int | None = None) -> pd.Series:
    output = series.fillna("").astype(str).str.replace(r"\s+", " ", regex=True).str.strip()
    return output.str.slice(0, limit) if limit else output


def add_price_reaction_flags(frame: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, int]]:
    title = clean_text_series(frame["title"])
    lead = clean_text_series(frame["body_200"], 1500)
    frame = frame.copy()
    frame["price_strict_marker_hit"] = title.str.contains(PRICE_STRICT_MARKER_RE, na=False)
    frame["price_section_marker_hit"] = title.str.contains(PRICE_SECTION_MARKER_RE, na=False)
    frame["price_strong_title_hit"] = title.str.contains(PRICE_STRONG_TITLE_RE, na=False) & ~title.str.contains(PRICE_NONSTOCK_CONTEXT_RE, na=False)
    frame["price_title_hit"] = title.str.contains(PRICE_TITLE_RE, na=False)
    frame["price_quote_hit"] = lead.str.contains(PRICE_QUOTE_RE, na=False)
    frame["price_body_explicit_trade_hit"] = lead.str.contains(PRICE_BODY_EXPLICIT_TRADE_RE, na=False)
    frame["price_body_dynamic_hit"] = lead.str.contains(PRICE_BODY_DYNAMIC_RE, na=False)
    frame["price_body_equity_close_hit"] = lead.str.contains(PRICE_BODY_EQUITY_CLOSE_RE, na=False)
    frame["price_body_limit_hit"] = lead.str.contains(PRICE_BODY_LIMIT_RE, na=False)
    frame["price_title_dynamic_hit"] = title.str.contains(PRICE_TITLE_DYNAMIC_RE, na=False)
    frame["price_false_context_hit"] = title.str.contains(PRICE_FALSE_CONTEXT_RE, na=False) | lead.str.contains(PRICE_FALSE_CONTEXT_RE, na=False)
    frame["price_forecast_context_hit"] = title.str.contains(PRICE_FORECAST_CONTEXT_RE, na=False) | lead.str.contains(PRICE_FORECAST_CONTEXT_RE, na=False)
    frame["price_reaction_strict"] = (
        frame["price_strict_marker_hit"]
        | frame["price_strong_title_hit"]
        | (frame["price_title_hit"] & frame["price_quote_hit"])
    )
    hard = frame["price_body_explicit_trade_hit"] | frame["price_body_equity_close_hit"]
    soft = frame["price_body_dynamic_hit"] | frame["price_body_limit_hit"]
    frame["price_reaction_body_enriched"] = (
        frame["price_reaction_strict"]
        | hard
        | ((frame["price_title_dynamic_hit"] | soft) & ~frame["price_false_context_hit"] & ~frame["price_forecast_context_hit"])
    )
    frame["price_reaction_broad"] = (
        frame["price_reaction_strict"]
        | frame["price_section_marker_hit"]
        | frame["price_title_hit"]
        | frame["price_quote_hit"]
        | frame["price_reaction_body_enriched"]
    )
    combined = title + " " + lead
    for column, pattern in RESIDUAL_PATTERNS.items():
        frame[column] = combined.str.contains(pattern, na=False)
    frame["price_reaction_residual_any"] = frame[list(RESIDUAL_PATTERNS)].any(axis=1)
    frame["price_reaction_max_broad"] = frame["price_reaction_broad"] | frame["price_reaction_residual_any"]
    counts = {
        column: int(frame[column].sum())
        for column in [
            "price_reaction_strict",
            "price_reaction_body_enriched",
            "price_reaction_broad",
            "price_reaction_max_broad",
        ]
    }
    return frame, counts
