"""한국투자증권(KIS) 공개 국내주식 종목 마스터(KOSPI/KOSDAQ) 로더.

공식 예제 저장소(koreainvestment/open-trading-api)의
`stocks_info/kis_kospi_code_mst.py`와 `stocks_info/kis_kosdaq_code_mst.py`에 정의된
CP949 고정폭 레코드 명세를 기준으로 파싱한다. 공개 마스터 ZIP은 인증 없이 내려받는다.
"""
from __future__ import annotations

import io
import logging
import os
import re
import zipfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)

MASTER_URLS: dict[str, str] = {
    "KOSPI": "https://new.real.download.dws.co.kr/common/master/kospi_code.mst.zip",
    "KOSDAQ": "https://new.real.download.dws.co.kr/common/master/kosdaq_code.mst.zip",
}

_MARKETS: tuple[str, str] = ("KOSPI", "KOSDAQ")
_PREFIX_MIN_BYTES = 21  # 단축코드(9) + 표준코드(12)
_CODE_RE = re.compile(r"^[0-9A-Za-z]{6}$")
_CACHE_FILE_RE = re.compile(r"^master_(\d{8})_(kospi|kosdaq)\.mst$", re.IGNORECASE)


class MasterDownloadError(RuntimeError):
    """공개 종목 마스터 ZIP 다운로드 또는 압축 해제 실패."""


@dataclass(frozen=True)
class _TailSpec:
    """시장별 마스터 고정폭 tail 오프셋 명세.

    공식 예제 저장소(koreainvestment/open-trading-api)의 파서는 줄 끝 개행(`\n`)을 포함해
    뒤에서 228바이트(KOSPI) / 222바이트(KOSDAQ)를 자르므로, 개행을 뺀 실제 고정폭 tail 길이는
    `sum(field_specs)`와 일치하는 227 / 221이다.
    """

    tail_len: int
    group: tuple[int, int]
    base_price: tuple[int, int]
    halted: tuple[int, int]
    liquidation: tuple[int, int]
    administrative: tuple[int, int]
    warning_code: tuple[int, int]
    listed_shares: tuple[int, int]
    mcap_prev: tuple[int, int]


# 공식 예제 저장소(koreainvestment/open-trading-api) field_specs 누적 합 기준 오프셋
_TAIL_SPECS: dict[str, _TailSpec] = {
    # stocks_info/kis_kospi_code_mst.py (70개 필드, 총 폭 227)
    "KOSPI": _TailSpec(
        tail_len=227,
        group=(0, 2),             # 그룹코드 (폭 2)
        base_price=(41, 50),      # 기준가 (폭 9)
        halted=(60, 61),          # 거래정지 (폭 1)
        liquidation=(61, 62),     # 정리매매 (폭 1)
        administrative=(62, 63),  # 관리종목 (폭 1)
        warning_code=(63, 65),    # 시장경고 (폭 2)
        listed_shares=(113, 128), # 상장주수 (폭 15, 천주 단위)
        mcap_prev=(212, 221),     # 시가총액 (폭 9, 억원 단위)
    ),
    # stocks_info/kis_kosdaq_code_mst.py (64개 필드, 총 폭 221)
    "KOSDAQ": _TailSpec(
        tail_len=221,
        group=(0, 2),             # 증권그룹구분코드 (폭 2)
        base_price=(36, 45),      # 주식 기준가 (폭 9)
        halted=(55, 56),          # 거래정지 여부 (폭 1)
        liquidation=(56, 57),     # 정리매매 여부 (폭 1)
        administrative=(57, 58),  # 관리 종목 여부 (폭 1)
        warning_code=(58, 60),    # 시장 경고 구분 코드 (폭 2)
        listed_shares=(108, 123), # 상장 주수(천) (폭 15, 천주 단위)
        mcap_prev=(206, 215),     # 전일기준 시가총액 (억) (폭 9, 억원 단위)
    ),
}


@dataclass(frozen=True)
class Listing:
    """국내 상장 종목 마스터의 단일 종목 정보."""

    code: str                  # 단축코드 (보통주·우선주는 6자리 영숫자)
    name: str                  # 한글 종목명
    market: str                # "KOSPI" | "KOSDAQ"
    group: str                 # 증권그룹구분코드 (예: "ST")
    halted: bool               # 거래정지 여부
    administrative: bool       # 관리종목 여부
    warning_code: str          # 시장경고코드 ("00", "01", "02", "03" 등)
    liquidation: bool          # 정리매매 여부
    base_price: int | None     # 기준가(원). 0이거나 누락이면 None
    listed_shares: int | None  # 상장주수(주). 마스터의 천주 단위를 ×1,000 변환
    # 전일 기준 시가총액(원). KOSPI `시가총액` / KOSDAQ `전일기준 시가총액 (억)` 필드의 억원 단위를 ×1e8 변환
    mcap_prev: float | None


class Universe(dict[str, Listing]):
    """당일 상장 주식 유니버스(`dict[str, Listing]` 하위 클래스).

    당일 마스터 다운로드에 실패해 이전 날짜 캐시로 대체한 경우 `stale=True`로 표시해
    호출자가 경고 로그를 남길 수 있게 한다.
    """

    def __init__(
        self,
        listings: Mapping[str, Listing] = (),
        *,
        stale: bool = False,
        as_of: Mapping[str, date] | None = None,
    ) -> None:
        super().__init__(listings)
        self.stale: bool = stale
        self.as_of: dict[str, date] = dict(as_of) if as_of is not None else {}


def _normalize_market(market: str) -> str:
    norm = market.strip().upper()
    if norm not in _TAIL_SPECS:
        raise ValueError(f"지원하지 않는 시장입니다: {market!r} ('KOSPI' 또는 'KOSDAQ'만 허용)")
    return norm


def _parse_positive_int(raw_field: str) -> int | None:
    text = raw_field.strip()
    if not text:
        return None
    try:
        val = int(text)
    except ValueError:
        return None
    return val if val > 0 else None


def _slice(text: str, bounds: tuple[int, int]) -> str:
    return text[bounds[0] : bounds[1]]


def parse_master(raw: bytes, market: str) -> list[Listing]:
    """압축이 풀린 `.mst` 바이트에서 종목 목록을 파싱한다. 깨진 행은 건너뛴다."""
    market_norm = _normalize_market(market)
    spec = _TAIL_SPECS[market_norm]
    listings: list[Listing] = []

    for raw_line in raw.splitlines():
        if not raw_line:
            continue
        if len(raw_line) < _PREFIX_MIN_BYTES + spec.tail_len:
            logger.debug("마스터 행 길이 부족(%d바이트), 건너뜀 (market=%s)", len(raw_line), market_norm)
            continue

        # 한글 종목명 길이가 가변적이므로 뒤에서 고정 바이트 수로 tail을 분리한다
        prefix_bytes = raw_line[: -spec.tail_len]
        tail_bytes = raw_line[-spec.tail_len :]
        try:
            prefix = prefix_bytes.decode("cp949")
            tail = tail_bytes.decode("cp949")
        except UnicodeDecodeError:
            logger.debug("마스터 행 CP949 디코딩 실패, 건너뜀 (market=%s)", market_norm)
            continue

        if len(tail) != spec.tail_len:
            logger.debug("마스터 tail 문자 길이 불일치(%d), 건너뜀 (market=%s)", len(tail), market_norm)
            continue

        code = prefix[0:9].rstrip()
        name = prefix[21:].strip()
        group = _slice(tail, spec.group).strip()
        if not code or not name or not group:
            logger.debug("마스터 필수 필드 누락, 건너뜀 (market=%s, code=%r)", market_norm, code)
            continue

        base_price = _parse_positive_int(_slice(tail, spec.base_price))
        shares_thousands = _parse_positive_int(_slice(tail, spec.listed_shares))
        listed_shares = shares_thousands * 1_000 if shares_thousands is not None else None
        # KOSPI `시가총액` / KOSDAQ `전일기준 시가총액 (억)` 필드(단위: 억원)를 원 단위로 환산
        mcap_eok = _parse_positive_int(_slice(tail, spec.mcap_prev))
        mcap_prev = float(mcap_eok) * 1e8 if mcap_eok is not None else None

        listings.append(
            Listing(
                code=code,
                name=name,
                market=market_norm,
                group=group,
                halted=_slice(tail, spec.halted).strip().upper() == "Y",
                administrative=_slice(tail, spec.administrative).strip().upper() == "Y",
                warning_code=_slice(tail, spec.warning_code).strip(),
                liquidation=_slice(tail, spec.liquidation).strip().upper() == "Y",
                base_price=base_price,
                listed_shares=listed_shares,
                mcap_prev=mcap_prev,
            )
        )

    return listings


def download_master(client: httpx.Client, market: str) -> bytes:
    """공개 마스터 ZIP을 내려받아 메모리에서 `.mst` 바이트를 꺼낸다."""
    market_norm = _normalize_market(market)
    url = MASTER_URLS[market_norm]

    try:
        resp = client.get(url)
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise MasterDownloadError(
            f"{market_norm} 마스터 다운로드 HTTP 오류 (status={exc.response.status_code}, url={url})"
        ) from exc
    except httpx.HTTPError as exc:
        raise MasterDownloadError(f"{market_norm} 마스터 다운로드 실패 (url={url}): {exc}") from exc

    try:
        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            names = [n for n in zf.namelist() if not n.endswith("/")]
            if not names:
                raise MasterDownloadError(f"{market_norm} 마스터 ZIP이 비어 있습니다 (url={url})")
            mst_names = [n for n in names if n.lower().endswith(".mst")]
            target = mst_names[0] if mst_names else names[0]
            return zf.read(target)
    except zipfile.BadZipFile as exc:
        raise MasterDownloadError(f"{market_norm} 마스터 ZIP 압축 해제 실패 (url={url}): {exc}") from exc


def _cache_path(cache_dir: Path, day: date, market: str) -> Path:
    return cache_dir / f"master_{day.strftime('%Y%m%d')}_{market.lower()}.mst"


def _find_latest_previous_cache(cache_dir: Path, market: str, day: date) -> tuple[date, Path] | None:
    """`day` 이전 날짜 중 가장 최근 캐시 파일을 찾는다."""
    target_market = market.lower()
    best: tuple[date, Path] | None = None
    if not cache_dir.is_dir():
        return None
    for entry in cache_dir.iterdir():
        if not entry.is_file():
            continue
        m = _CACHE_FILE_RE.match(entry.name)
        if not m or m.group(2).lower() != target_market:
            continue
        raw_ymd = m.group(1)
        try:
            cached_day = date(int(raw_ymd[0:4]), int(raw_ymd[4:6]), int(raw_ymd[6:8]))
        except ValueError:
            continue
        if cached_day < day and (best is None or cached_day > best[0]):
            best = (cached_day, entry)
    return best


def _write_atomic(path: Path, data: bytes) -> None:
    """중간에 중단돼도 깨진 캐시 파일이 남지 않도록 임시 파일 후 교체한다."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def load_universe(client: httpx.Client, cache_dir: Path, day: date) -> Universe:
    """KOSPI·KOSDAQ 마스터를 하루 1회 내려받아 캐시하고 `ST` 그룹 종목만 돌려준다.

    당일 다운로드에 실패하면 이전 날짜의 가장 최근 캐시로 대체하고 반환 객체의
    `stale` 속성을 `True`로 설정한다. 이전 캐시도 없으면 예외를 그대로 올린다.
    """
    cache_root = Path(cache_dir)
    cache_root.mkdir(parents=True, exist_ok=True)

    stale = False
    as_of: dict[str, date] = {}
    universe: dict[str, Listing] = {}

    for market in _MARKETS:
        today_file = _cache_path(cache_root, day, market)
        if today_file.is_file():
            raw = today_file.read_bytes()
            as_of[market] = day
        else:
            try:
                raw = download_master(client, market)
            except MasterDownloadError as exc:
                fallback = _find_latest_previous_cache(cache_root, market, day)
                if fallback is None:
                    raise
                prev_day, prev_file = fallback
                logger.warning(
                    "%s 마스터 다운로드 실패(%s) — 이전 캐시(%s)로 대체합니다.",
                    market,
                    exc,
                    prev_day.isoformat(),
                )
                raw = prev_file.read_bytes()
                stale = True
                as_of[market] = prev_day
            else:
                _write_atomic(today_file, raw)
                as_of[market] = day

        for listing in parse_master(raw, market):
            if listing.group != "ST":
                continue
            if not _CODE_RE.match(listing.code):
                continue
            universe[listing.code] = listing

    return Universe(universe, stale=stale, as_of=as_of)


def gicodes(universe: Mapping[str, Listing] | Iterable[Listing]) -> set[str]:
    """유니버스 종목코드를 기사 태깅용 코드(`A` + 6자리 코드) 집합으로 변환한다."""
    if isinstance(universe, Mapping):
        return {f"A{code}" for code in universe}
    return {f"A{item.code}" for item in universe}
