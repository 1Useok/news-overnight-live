"""한국투자증권(KIS) 국내주식 REST 저수준 클라이언트와 시세 어댑터.

`KisRest`는 토큰 버킷 속도 제한과 공통 헤더 주입, 오류 분류(`KisApiError`/`KisTimeout`)만
담당한다. `KisMarketData`는 시세 전용 자격으로 `MarketData` 프로토콜을 구현하며, 주문을
내거나 수정·취소하는 메서드를 일절 갖지 않는다.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, TypeVar

import httpx

from newslive.market.kis_auth import KST, Credentials, TokenProvider
from newslive.oms.types import AuctionQuote
from newslive.signal.types import MarketSnapshot, QuoteSnapshot

logger = logging.getLogger(__name__)
_T = TypeVar("_T")

# 공식 예제 저장소(koreainvestment/open-trading-api) 기준 경로와 TR ID
INQUIRE_PRICE_PATH = "/uapi/domestic-stock/v1/quotations/inquire-price"
INQUIRE_PRICE_TR_ID = "FHKST01010100"

INQUIRE_ASKING_PRICE_PATH = "/uapi/domestic-stock/v1/quotations/inquire-asking-price-exp-ccn"
INQUIRE_ASKING_PRICE_TR_ID = "FHKST01010200"

INQUIRE_INDEX_PRICE_PATH = "/uapi/domestic-stock/v1/quotations/inquire-index-price"
INQUIRE_INDEX_PRICE_TR_ID = "FHPUP02100000"

INQUIRE_DAILY_PRICE_PATH = "/uapi/domestic-stock/v1/quotations/inquire-daily-price"
INQUIRE_DAILY_PRICE_TR_ID = "FHKST01010400"

CHK_HOLIDAY_PATH = "/uapi/domestic-stock/v1/quotations/chk-holiday"
CHK_HOLIDAY_TR_ID = "CTCA0903R"

_DEFAULT_RATE_LIMIT: dict[str, float] = {
    "real": 10.0,  # KIS 실전 초당 20건 제한의 절반. 15건으로는 실제 조회에서 초당 제한 오류가 났다
    "demo": 1.0,   # KIS 모의 초당 2건 제한에 여유를 둔 값
}

_RATE_LIMIT_MSG_CD = "EGW00201"   # 초당 거래건수 초과
_RATE_LIMIT_RETRIES = 3
_RATE_LIMIT_BACKOFF_S = 0.4

# ---------------------------------------------------------------------------
# inquire-price 응답 필드 → QuoteSnapshot.halted / flagged 매핑 표
# ---------------------------------------------------------------------------
# 필드명                | 의미(KIS 공식)         | 값 / 조건         | 매핑 대상
# ----------------------+------------------------+-------------------+----------
# temp_stop_yn          | 임시 정지 여부         | "Y"               | halted=True
# iscd_stat_cls_code    | 종목 상태 구분 코드    | "58" (거래정지)   | halted=True
# iscd_stat_cls_code    | 종목 상태 구분 코드    | "51" (관리종목)   | flagged=True
# iscd_stat_cls_code    | 종목 상태 구분 코드    | "52" (투자위험)   | flagged=True
# iscd_stat_cls_code    | 종목 상태 구분 코드    | "53" (투자경고)   | flagged=True
# iscd_stat_cls_code    | 종목 상태 구분 코드    | "54" (투자주의)   | 무시(단순 주의)
# iscd_stat_cls_code    | 종목 상태 구분 코드    | "00","55","57","59"| 무시
# mang_issu_cls_code    | 관리종목여부           | "Y"               | flagged=True
# mrkt_warn_cls_code    | 시장경고코드           | "02" (투자경고)   | flagged=True
# mrkt_warn_cls_code    | 시장경고코드           | "03" (투자위험)   | flagged=True
# mrkt_warn_cls_code    | 시장경고코드           | "00"(없음),"01"(주의)| 무시(단순 주의)
# sltr_yn               | 정리매매여부           | "Y"               | flagged=True
# invt_caful_yn         | 투자유의여부           | "Y"/"N"           | 무시(단순 주의 성격)
# ---------------------------------------------------------------------------
_HALTED_STAT_CODES = frozenset({"58"})
_FLAGGED_STAT_CODES = frozenset({"51", "52", "53"})
_FLAGGED_WARN_CODES = frozenset({"02", "03"})


class KisTimeout(Exception):
    """KIS REST 요청 시간 초과."""


class KisApiError(Exception):
    """KIS REST API 업무 오류(rt_cd != '0') 또는 HTTP 오류."""

    def __init__(
        self,
        rt_cd: str,
        msg_cd: str,
        msg1: str,
        *,
        http_status: int | None = None,
        tr_id: str = "",
        path: str = "",
    ) -> None:
        self.rt_cd = rt_cd
        self.msg_cd = msg_cd
        self.msg1 = msg1
        self.http_status = http_status
        self.tr_id = tr_id
        self.path = path
        super().__init__(
            f"KIS API 오류 (tr_id={tr_id}, path={path}, status={http_status}, "
            f"rt_cd={rt_cd}, msg_cd={msg_cd}): {msg1}"
        )


@dataclass(frozen=True)
class KisResponse:
    """KIS REST 성공 응답의 본문과 헤더."""

    body: dict[str, Any]
    headers: httpx.Headers
    status_code: int

    @property
    def tr_cont(self) -> str:
        return self.headers.get("tr_cont", "").strip()

    @property
    def rt_cd(self) -> str:
        return str(self.body.get("rt_cd", ""))

    @property
    def msg_cd(self) -> str:
        return str(self.body.get("msg_cd", ""))

    @property
    def msg1(self) -> str:
        return str(self.body.get("msg1", ""))


class TokenBucketRateLimiter:
    """초당 호출 횟수를 제한하는 비동기 토큰 버킷.

    기본 버스트 용량을 1로 두어 순간 몰림으로 인한 KIS 초당 제한(EGW00201)을 피한다.
    """

    def __init__(
        self,
        calls_per_sec: float,
        *,
        capacity: float = 1.0,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if calls_per_sec <= 0:
            raise ValueError("calls_per_sec는 양수여야 합니다.")
        if capacity < 1.0:
            raise ValueError("capacity는 1 이상이어야 합니다.")
        self._rate = float(calls_per_sec)
        self._capacity = float(capacity)
        self._monotonic = monotonic
        self._sleep = sleep
        self._tokens = float(capacity)
        self._last_refill = self._monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        """토큰 1개를 소비한다. 부족하면 보충될 때까지 대기한다."""
        while True:
            async with self._lock:
                now = self._monotonic()
                elapsed = max(0.0, now - self._last_refill)
                self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
                self._last_refill = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                wait_s = (1.0 - self._tokens) / self._rate
            await self._sleep(wait_s)


class KisRest:
    """KIS REST 저수준 비동기 클라이언트."""

    def __init__(
        self,
        creds: Credentials,
        tokens: TokenProvider,
        client: httpx.AsyncClient,
        *,
        calls_per_sec: float | None = None,
        burst: float = 1.0,
        timeout: float = 10.0,
        limiter: TokenBucketRateLimiter | None = None,
    ) -> None:
        self._creds = creds
        self._tokens = tokens
        self._client = client
        self._timeout = timeout
        if limiter is not None:
            self._limiter = limiter
        else:
            rate = calls_per_sec if calls_per_sec is not None else _DEFAULT_RATE_LIMIT[creds.env]
            self._limiter = TokenBucketRateLimiter(rate, capacity=burst)

    @property
    def creds(self) -> Credentials:
        return self._creds

    @property
    def tokens(self) -> TokenProvider:
        return self._tokens

    async def request(
        self,
        method: str,
        path: str,
        *,
        tr_id: str,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
        tr_cont: str = "",
        extra_headers: Mapping[str, str] | None = None,
    ) -> KisResponse:
        """공통 헤더와 속도 제한을 적용해 KIS REST 요청을 보낸다. 자동 재시도는 하지 않는다."""
        await self._limiter.acquire()
        token = await self._tokens.get_token()

        headers: dict[str, str] = {
            "content-type": "application/json; charset=utf-8",
            "authorization": f"Bearer {token}",
            "appkey": self._creds.app_key,
            "appsecret": self._creds.app_secret,
            "tr_id": tr_id,
            "custtype": "P",
            "tr_cont": tr_cont,
        }
        if extra_headers:
            headers.update(extra_headers)

        url = f"{self._creds.rest_url}{path}"
        try:
            resp = await self._client.request(
                method,
                url,
                params=params,
                json=json_body,
                headers=headers,
                timeout=self._timeout,
            )
        except httpx.TimeoutException as exc:
            raise KisTimeout(f"KIS 요청 시간 초과 ({method} {path}, tr_id={tr_id})") from exc

        data: dict[str, Any]
        try:
            parsed = resp.json()
            data = parsed if isinstance(parsed, dict) else {}
        except ValueError:
            data = {}

        if resp.status_code != 200:
            raise KisApiError(
                rt_cd=str(data.get("rt_cd", "")),
                msg_cd=str(data.get("msg_cd", str(resp.status_code))),
                msg1=str(data.get("msg1", resp.text)),
                http_status=resp.status_code,
                tr_id=tr_id,
                path=path,
            )

        rt_cd = str(data.get("rt_cd", ""))
        if rt_cd != "0":
            raise KisApiError(
                rt_cd=rt_cd,
                msg_cd=str(data.get("msg_cd", "")),
                msg1=str(data.get("msg1", "")),
                http_status=resp.status_code,
                tr_id=tr_id,
                path=path,
            )

        return KisResponse(body=data, headers=resp.headers, status_code=resp.status_code)

    async def get(
        self,
        path: str,
        *,
        tr_id: str,
        params: Mapping[str, Any] | None = None,
        tr_cont: str = "",
        extra_headers: Mapping[str, str] | None = None,
    ) -> KisResponse:
        """조회 요청. 초당 호출 제한에 걸리면 잠깐 쉬고 다시 보낸다(주문인 POST는 다시 보내지 않는다)."""
        for attempt in range(_RATE_LIMIT_RETRIES + 1):
            try:
                return await self.request(
                    "GET",
                    path,
                    tr_id=tr_id,
                    params=params,
                    tr_cont=tr_cont,
                    extra_headers=extra_headers,
                )
            except KisApiError as exc:
                if exc.msg_cd != _RATE_LIMIT_MSG_CD or attempt == _RATE_LIMIT_RETRIES:
                    raise
                await asyncio.sleep(_RATE_LIMIT_BACKOFF_S * (attempt + 1))
        raise AssertionError("도달하지 않는다")

    async def post(
        self,
        path: str,
        *,
        tr_id: str,
        json_body: Mapping[str, Any],
        tr_cont: str = "",
        extra_headers: Mapping[str, str] | None = None,
    ) -> KisResponse:
        return await self.request(
            "POST",
            path,
            tr_id=tr_id,
            json_body=json_body,
            tr_cont=tr_cont,
            extra_headers=extra_headers,
        )

    async def close(self) -> None:
        await self._client.aclose()


def _parse_float(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _parse_int(value: Any) -> int | None:
    f = _parse_float(value)
    if f is None:
        return None
    return int(f)


def _now_kst() -> datetime:
    return datetime.now(KST)


def _parse_quote_snapshot(code: str, output: Mapping[str, Any], ts: datetime) -> QuoteSnapshot:
    """inquire-price 응답의 output dict를 QuoteSnapshot으로 변환한다."""
    last = _parse_float(output.get("stck_prpr"))
    base = _parse_float(output.get("stck_sdpr"))
    upper_limit = _parse_float(output.get("stck_mxpr"))
    if last is None or base is None or upper_limit is None:
        raise ValueError(f"필수 가격 필드 누락 (code={code})")

    lstn_stcn = _parse_float(output.get("lstn_stcn"))
    mcap_prev = base * lstn_stcn if (base > 0 and lstn_stcn is not None and lstn_stcn > 0) else None

    temp_stop_yn = str(output.get("temp_stop_yn", "")).strip().upper()
    stat_code = str(output.get("iscd_stat_cls_code", "")).strip()
    warn_code = str(output.get("mrkt_warn_cls_code", "")).strip()
    mang_code = str(output.get("mang_issu_cls_code", "")).strip().upper()
    sltr_yn = str(output.get("sltr_yn", "")).strip().upper()

    halted = temp_stop_yn == "Y" or stat_code in _HALTED_STAT_CODES
    flagged = (
        mang_code == "Y"
        or stat_code in _FLAGGED_STAT_CODES
        or warn_code in _FLAGGED_WARN_CODES
        or sltr_yn == "Y"
    )

    return QuoteSnapshot(
        code=code,
        last=last,
        base=base,
        upper_limit=upper_limit,
        mcap_prev=mcap_prev,
        halted=halted,
        flagged=flagged,
        ts=ts,
    )


def _parse_open_price(_code: str, output: Mapping[str, Any]) -> float | None:
    """시세 응답 한 행에서 시가(stck_oprc)를 꺼낸다. 0 이하거나 없으면 None."""
    oprc = _parse_float(output.get("stck_oprc"))
    if oprc is None or oprc <= 0:
        return None
    return oprc


def _parse_close_and_volume(_code: str, output: Mapping[str, Any]) -> tuple[float, int] | None:
    """inquire-price 응답에서 현재가(stck_prpr)와 누적 거래량(acml_vol)을 꺼낸다.

    15:30 장 마감 이후에는 현재가가 종가다. 가격이 0 이하이거나 필드가 누락되면 None.
    """
    # 공식 예제 저장소(koreainvestment/open-trading-api) chk_inquire_price.py 기준: stck_prpr, acml_vol
    last = _parse_float(output.get("stck_prpr"))
    vol = _parse_int(output.get("acml_vol"))
    if last is None or last <= 0 or vol is None or vol < 0:
        return None
    return last, vol


def _derive_index_prev_close(last: float, vrss_raw: Any, sign_raw: Any) -> float:
    """현재 지수와 전일 대비(부호 포함)로부터 전일 종가를 역산한다.

    KIS의 prdy_vrss_sign은 1=상한, 2=상승, 3=보합, 4=하한, 5=하락이다.
    bstp_nmix_prdy_vrss가 음수 부호를 달고 오든 절댓값으로 오든 이중 반전되지 않도록
    절댓값에 sign을 적용한다.
    """
    vrss = _parse_float(vrss_raw)
    if vrss is None:
        raise ValueError("전일 대비(bstp_nmix_prdy_vrss) 값이 없습니다.")
    sign = str(sign_raw or "").strip()
    mag = abs(vrss)
    if sign in ("1", "2"):
        delta = mag
    elif sign in ("4", "5"):
        delta = -mag
    elif sign == "3":
        delta = 0.0
    else:
        delta = vrss
    return last - delta


class KisMarketData:
    """시세 전용 `MarketData` 구현. 주문 관련 메서드는 두지 않는다."""

    def __init__(
        self,
        rest: KisRest,
        *,
        clock: Callable[[], datetime] | None = None,
        max_concurrency: int = 8,
    ) -> None:
        self._rest = rest
        self._clock = clock or _now_kst
        self._max_concurrency = max(1, max_concurrency)

    async def _fetch_inquire_one(
        self,
        code: str,
        sem: asyncio.Semaphore,
        parser: Callable[[str, Mapping[str, Any]], _T | None],
    ) -> tuple[str, _T | None]:
        """단일 종목의 inquire-price 응답을 동시성 제한 아래 조회해 parser로 변환한다."""
        async with sem:
            try:
                resp = await self._rest.get(
                    INQUIRE_PRICE_PATH,
                    tr_id=INQUIRE_PRICE_TR_ID,
                    params={
                        "FID_COND_MRKT_DIV_CODE": "J",
                        "FID_INPUT_ISCD": code,
                    },
                )
                output = resp.body.get("output")
                if not isinstance(output, Mapping):
                    logger.warning("시세 응답 output 형식 오류 (code=%s)", code)
                    return code, None
                return code, parser(code, output)
            except (KisApiError, KisTimeout, httpx.HTTPError, ValueError) as exc:
                logger.warning("종목 시세 조회 실패, 결과에서 제외 (code=%s): %s", code, exc)
                return code, None

    async def _fetch_inquire_batch(
        self,
        codes: Iterable[str],
        parser: Callable[[str, Mapping[str, Any]], _T | None],
    ) -> dict[str, _T]:
        """여러 종목에 inquire-price를 속도 제한 아래 동시 조회하고 유효 결과만 모은다."""
        unique_codes = list(dict.fromkeys(codes))
        if not unique_codes:
            return {}
        sem = asyncio.Semaphore(self._max_concurrency)
        results = await asyncio.gather(*(self._fetch_inquire_one(c, sem, parser) for c in unique_codes))
        return {code: val for code, val in results if val is not None}

    async def snapshots(self, codes: Iterable[str]) -> dict[str, QuoteSnapshot]:
        """종목별 현재 시세를 속도 제한 아래 동시 조회한다. 실패한 종목은 결과에서 빠진다."""
        return await self._fetch_inquire_batch(
            codes,
            lambda code, output: _parse_quote_snapshot(code, output, self._clock()),
        )

    async def opens(self, codes: Iterable[str]) -> dict[str, float]:
        """당일 시가. 아직 시가가 없는 종목은 빠진다.

        현재가 조회의 시가 항목은 장이 열리기 전에는 직전 거래일의 값을 그대로 돌려준다(휴일 조회로 확인).
        그래서 날짜가 붙어 나오는 일자별 시세를 쓰고, 첫 행의 날짜가 오늘일 때만 시가로 인정한다.
        """
        today = self._clock().strftime("%Y%m%d")
        sem = asyncio.Semaphore(self._max_concurrency)

        async def one(code: str) -> tuple[str, float | None]:
            async with sem:
                try:
                    resp = await self._rest.get(
                        INQUIRE_DAILY_PRICE_PATH,
                        tr_id=INQUIRE_DAILY_PRICE_TR_ID,
                        params={
                            "FID_COND_MRKT_DIV_CODE": "J",
                            "FID_INPUT_ISCD": code,
                            "FID_PERIOD_DIV_CODE": "D",
                            "FID_ORG_ADJ_PRC": "1",   # 수정주가를 반영하지 않은 실제 체결 가격
                        },
                    )
                except (KisApiError, KisTimeout, httpx.HTTPError) as exc:
                    logger.warning("시가 조회 실패, 결과에서 제외 (code=%s): %s", code, exc)
                    return code, None
                rows = resp.body.get("output")
                first = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], Mapping) else None
                if first is None or str(first.get("stck_bsop_date", "")).strip() != today:
                    return code, None
                return code, _parse_open_price(code, first)

        results = await asyncio.gather(*(one(c) for c in dict.fromkeys(codes)))
        return {code: price for code, price in results if price is not None}

    async def closes(self, codes: Iterable[str]) -> dict[str, tuple[float, int]]:
        """종목별 (현재가/종가, 누적 거래량 acml_vol)을 동시 조회한다. 실패·누락 시 제외한다."""
        return await self._fetch_inquire_batch(codes, _parse_close_and_volume)

    async def kospi(self) -> MarketSnapshot:
        """KOSPI(0001) 현재 지수와 역산한 전일 종가를 돌려준다."""
        resp = await self._rest.get(
            INQUIRE_INDEX_PRICE_PATH,
            tr_id=INQUIRE_INDEX_PRICE_TR_ID,
            params={
                "FID_COND_MRKT_DIV_CODE": "U",
                "FID_INPUT_ISCD": "0001",
            },
        )
        output = resp.body.get("output")
        if isinstance(output, list):
            output = output[0] if output else {}
        if not isinstance(output, Mapping):
            raise ValueError("KOSPI 지수 응답에 output이 없습니다.")

        last = _parse_float(output.get("bstp_nmix_prpr"))
        if last is None:
            raise ValueError("KOSPI 현재가(bstp_nmix_prpr)가 없습니다.")
        prev_close = _derive_index_prev_close(
            last,
            output.get("bstp_nmix_prdy_vrss"),
            output.get("prdy_vrss_sign"),
        )
        return MarketSnapshot(kospi_last=last, kospi_prev_close=prev_close, ts=self._clock())

    async def auction(self, code: str) -> AuctionQuote | None:
        """호가·예상체결 REST 조회로 단일가 예상 체결 정보를 가져온다. 예상 체결가가 0이거나 없으면 None."""
        resp = await self._rest.get(
            INQUIRE_ASKING_PRICE_PATH,
            tr_id=INQUIRE_ASKING_PRICE_TR_ID,
            params={
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_INPUT_ISCD": code,
            },
        )
        output1 = resp.body.get("output1")
        output2 = resp.body.get("output2")
        if isinstance(output1, list):
            output1 = output1[0] if output1 else {}
        if isinstance(output2, list):
            output2 = output2[0] if output2 else {}
        if not isinstance(output1, Mapping) or not isinstance(output2, Mapping):
            return None

        exp_price = _parse_float(output2.get("antc_cnpr"))
        if exp_price is None or exp_price <= 0:
            return None

        # 공식 chk_inquire_asking_price_exp_ccn 기준 output2는 antc_vol(예상 거래량)을 제공한다
        exp_qty = _parse_int(output2.get("antc_vol")) or 0
        total_ask = _parse_int(output1.get("total_askp_rsqn")) or 0
        total_bid = _parse_int(output1.get("total_bidp_rsqn")) or 0

        return AuctionQuote(
            code=code,
            expected_price=exp_price,
            expected_qty=exp_qty,
            total_ask_qty=total_ask,
            total_bid_qty=total_bid,
            ts=self._clock(),
        )

    async def server_time(self) -> datetime:
        """가벼운 시세 조회의 HTTP Date 헤더에서 서버 시각(KST, 시간대 포함)을 읽는다."""
        resp = await self._rest.get(
            INQUIRE_PRICE_PATH,
            tr_id=INQUIRE_PRICE_TR_ID,
            params={
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_INPUT_ISCD": "005930",
            },
        )
        date_hdr = resp.headers.get("date")
        if not date_hdr:
            raise ValueError("응답에 HTTP Date 헤더가 없습니다.")
        dt = parsedate_to_datetime(date_hdr)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(KST)

    async def is_trading_day(self, day: date) -> bool:
        """국내휴장일조회(chk-holiday)의 개장일여부(opnd_yn)로 거래일 여부를 확인한다."""
        target = day.strftime("%Y%m%d")
        resp = await self._rest.get(
            CHK_HOLIDAY_PATH,
            tr_id=CHK_HOLIDAY_TR_ID,
            params={
                "BASS_DT": target,
                "CTX_AREA_FK": "",
                "CTX_AREA_NK": "",
            },
        )
        output = resp.body.get("output")
        rows: list[Mapping[str, Any]]
        if isinstance(output, list):
            rows = [r for r in output if isinstance(r, Mapping)]
        elif isinstance(output, Mapping):
            rows = [output]
        else:
            rows = []

        for row in rows:
            if str(row.get("bass_dt", "")).strip() == target:
                return str(row.get("opnd_yn", "")).strip().upper() == "Y"
        raise ValueError(f"휴장일 응답에 기준일자({target})가 없습니다.")

    async def close(self) -> None:
        await self._rest.close()
