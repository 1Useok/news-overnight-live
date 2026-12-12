"""한국투자증권(KIS) 국내주식 실시간 WebSocket 클라이언트와 순수 프레임 파서.

실시간 호가(H0STASP0)와 체결통보(H0STCNI0/H0STCNI9)를 수신한다.
파싱 함수(`parse_orderbook`, `parse_execution_notice`)와 AES-256-CBC 복호화는 소켓과
분리된 순수 함수로 두어 오프라인 단위 테스트가 가능하도록 했다.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, time
from typing import Any

import websockets
from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from newslive.market.kis_auth import KST, Credentials, TokenProvider
from newslive.oms.types import AuctionQuote, ExecutionReport, ReportKind, Side

logger = logging.getLogger(__name__)

TR_ORDERBOOK_KRX = "H0STASP0"
TR_EXECUTION_NOTICE_REAL = "H0STCNI0"
TR_EXECUTION_NOTICE_DEMO = "H0STCNI9"
EXECUTION_NOTICE_TR_IDS = frozenset({TR_EXECUTION_NOTICE_REAL, TR_EXECUTION_NOTICE_DEMO})

# H0STASP0(^ 구분) 필드 인덱스 — 공식 예제 domestic_stock/asking_price_krx/asking_price_krx.py 기준
_ASP_IDX_CODE = 0
_ASP_IDX_TOTAL_ASKP_RSQN = 43
_ASP_IDX_TOTAL_BIDP_RSQN = 44
_ASP_IDX_ANTC_CNPR = 47
_ASP_IDX_ANTC_CNQN = 48
_ASP_IDX_ANTC_VOL = 49
_ASP_MIN_FIELDS = 50

# H0STCNI0/H0STCNI9(^ 구분) 필드 인덱스 — 공식 예제 domestic_stock/ccnl_notice/ccnl_notice.py 기준
# 0:CUST_ID 1:ACNT_NO 2:ODER_NO 3:OODER_NO 4:SELN_BYOV_CLS 5:RCTF_CLS 6:ODER_KIND 7:ODER_COND
# 8:STCK_SHRN_ISCD 9:CNTG_QTY 10:CNTG_UNPR 11:STCK_CNTG_HOUR 12:RFUS_YN 13:CNTG_YN 14:ACPT_YN
# 15:BRNC_NO 16:ODER_QTY ...
_CNI_IDX_ODER_NO = 2
_CNI_IDX_OODER_NO = 3
_CNI_IDX_SIDE = 4
_CNI_IDX_RCTF_CLS = 5
_CNI_IDX_CODE = 8
_CNI_IDX_CNTG_QTY = 9
_CNI_IDX_CNTG_UNPR = 10
_CNI_IDX_CNTG_HOUR = 11
_CNI_IDX_RFUS_YN = 12
_CNI_IDX_CNTG_YN = 13
_CNI_IDX_ACPT_YN = 14
_CNI_IDX_ODER_QTY = 16
_CNI_MIN_FIELDS = 15

WsCallback = Callable[[Any], Awaitable[None]]


def _now_kst() -> datetime:
    return datetime.now(KST)


def _to_int(raw: str) -> int:
    text = raw.strip()
    if not text:
        return 0
    return int(float(text))


def _to_float(raw: str) -> float:
    text = raw.strip()
    if not text:
        return 0.0
    return float(text)


def _format_price_key(price: float) -> str:
    """exec_id 문자열이 부동소수점 표기에 흔들리지 않도록 정규화한다."""
    if price == int(price):
        return str(int(price))
    return f"{price:.4f}".rstrip("0").rstrip(".")


def decrypt_aes256_cbc(key: str, iv: str, cipher_b64: str) -> str:
    """KIS 체결통보 암호문(base64 AES-256-CBC, PKCS7 패딩)을 UTF-8 평문으로 복호화한다."""
    if not key or not iv:
        raise ValueError("AES key와 iv가 모두 필요합니다.")
    raw = base64.b64decode(cipher_b64)
    cipher = Cipher(algorithms.AES(key.encode("utf-8")), modes.CBC(iv.encode("utf-8")))
    decryptor = cipher.decryptor()
    padded = decryptor.update(raw) + decryptor.finalize()
    unpadder = sym_padding.PKCS7(128).unpadder()
    plain = unpadder.update(padded) + unpadder.finalize()
    return plain.decode("utf-8")


def parse_orderbook(payload: str, now: datetime) -> AuctionQuote:
    """H0STASP0 평문 payload(^ 구분)를 AuctionQuote로 파싱한다."""
    fields = payload.split("^")
    if len(fields) < _ASP_MIN_FIELDS:
        raise ValueError(f"H0STASP0 필드 개수 부족: {len(fields)} < {_ASP_MIN_FIELDS}")

    code = fields[_ASP_IDX_CODE].strip()
    if not code:
        raise ValueError("H0STASP0 종목코드가 비어 있습니다.")

    expected_price = _to_float(fields[_ASP_IDX_ANTC_CNPR])
    # 단일가 예상 체결량(ANTC_CNQN)을 우선 사용하고, 비어 있거나 0이면 예상 거래량(ANTC_VOL)을 본다
    antc_cnqn = _to_int(fields[_ASP_IDX_ANTC_CNQN])
    antc_vol = _to_int(fields[_ASP_IDX_ANTC_VOL])
    expected_qty = antc_cnqn if antc_cnqn > 0 else antc_vol

    total_ask_qty = _to_int(fields[_ASP_IDX_TOTAL_ASKP_RSQN])
    total_bid_qty = _to_int(fields[_ASP_IDX_TOTAL_BIDP_RSQN])

    return AuctionQuote(
        code=code,
        expected_price=expected_price,
        expected_qty=expected_qty,
        total_ask_qty=total_ask_qty,
        total_bid_qty=total_bid_qty,
        ts=now,
    )


def _parse_notice_time(hhmmss: str, base_now: datetime) -> datetime:
    """HHMMSS 체결시각을 기준 일자의 KST datetime으로 조합한다."""
    aware = base_now.astimezone(KST) if base_now.tzinfo is not None else base_now.replace(tzinfo=KST)
    digits = hhmmss.strip()
    if len(digits) == 6 and digits.isdigit():
        try:
            t = time(int(digits[0:2]), int(digits[2:4]), int(digits[4:6]))
            return datetime.combine(aware.date(), t, tzinfo=KST)
        except ValueError:
            return aware
    return aware


def parse_execution_notice(plain: str, now: datetime | None = None) -> ExecutionReport | None:
    """복호화된 H0STCNI0/H0STCNI9 평문(^ 구분)을 ExecutionReport로 변환한다.

    CNTG_YN(14번째 필드, 인덱스 13):
      - "2": 체결 통보 -> FILL (CNTG_QTY, CNTG_UNPR)
      - "1": 접수·정정·취소·거부 통보
          - RFUS_YN이 거부("1" 또는 "Y") -> REJECTED
          - RCTF_CLS == "2"(취소) 또는 ACPT_YN == "3"(FOK/IOC 취소) -> CANCELED
          - 그 외 -> ACCEPTED
    """
    fields = plain.split("^")
    if len(fields) < _CNI_MIN_FIELDS:
        return None

    oder_no = fields[_CNI_IDX_ODER_NO].strip()
    ooder_no = fields[_CNI_IDX_OODER_NO].strip()
    code = fields[_CNI_IDX_CODE].strip()
    side_raw = fields[_CNI_IDX_SIDE].strip()

    if not oder_no or not code:
        return None
    if side_raw == "02":
        side = Side.BUY
    elif side_raw == "01":
        side = Side.SELL
    else:
        return None

    rctf_cls = fields[_CNI_IDX_RCTF_CLS].strip()
    cntg_qty = _to_int(fields[_CNI_IDX_CNTG_QTY])
    cntg_unpr = _to_float(fields[_CNI_IDX_CNTG_UNPR])
    cntg_hour = fields[_CNI_IDX_CNTG_HOUR].strip()
    rfus_yn = fields[_CNI_IDX_RFUS_YN].strip().upper()
    cntg_yn = fields[_CNI_IDX_CNTG_YN].strip()
    acpt_yn = fields[_CNI_IDX_ACPT_YN].strip()
    oder_qty = _to_int(fields[_CNI_IDX_ODER_QTY]) if len(fields) > _CNI_IDX_ODER_QTY else 0

    if cntg_yn == "2":
        kind = ReportKind.FILL
        qty = cntg_qty
        price = cntg_unpr
    elif cntg_yn == "1":
        if rfus_yn in ("1", "Y"):
            kind = ReportKind.REJECTED
            qty = cntg_qty or oder_qty
            price = 0.0
        elif rctf_cls == "2" or acpt_yn == "3":
            kind = ReportKind.CANCELED
            qty = cntg_qty or oder_qty
            price = 0.0
        else:
            kind = ReportKind.ACCEPTED
            qty = oder_qty or cntg_qty
            price = 0.0
    else:
        return None

    # 취소 주문은 브로커가 새 주문번호(ODER_NO)를 부여하고 취소 대상 주문을 OODER_NO에 실어 보낸다.
    # OMS는 원주문번호로 주문을 추적하므로 유효한 OODER_NO가 있으면 그쪽으로 매칭한다.
    if kind is ReportKind.CANCELED and ooder_no and ooder_no.strip("0"):
        broker_order_id = ooder_no
    else:
        broker_order_id = oder_no

    ts = _parse_notice_time(cntg_hour, now or _now_kst())
    exec_id = f"{broker_order_id}:{kind.value}:{cntg_hour}:{qty}:{_format_price_key(price)}"

    return ExecutionReport(
        kind=kind,
        broker_order_id=broker_order_id,
        code=code,
        side=side,
        qty=qty,
        price=price,
        ts=ts,
        exec_id=exec_id,
    )


class KisWebSocket:
    """KIS 실시간 WebSocket 클라이언트. 자동 재연결·재구독·PINGPONG·AES 복호화를 처리한다."""

    def __init__(
        self,
        creds: Credentials,
        tokens: TokenProvider,
        *,
        connect_fn: Callable[..., Any] | None = None,
        clock: Callable[[], datetime] | None = None,
        backoff_sec: Sequence[float] = (1.0, 2.0, 5.0, 10.0, 30.0),
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        ws_path: str = "",
    ) -> None:
        self._creds = creds
        self._tokens = tokens
        self._connect_fn = connect_fn or websockets.connect
        self._clock = clock or _now_kst
        self._backoff_sec = tuple(backoff_sec) or (1.0,)
        self._sleep_fn = sleep_fn
        self._ws_path = ws_path

        self._ws: Any = None
        self._approval_key: str = ""
        self._closing = False
        self._reader_task: asyncio.Task[None] | None = None

        # (tr_id, tr_key) -> 등록된 비동기 콜백 목록
        self._subs: dict[tuple[str, str], list[WsCallback]] = {}
        # tr_id -> (aes_key, aes_iv)
        self._aes_keys: dict[str, tuple[str, str]] = {}
        self._reconnect_listeners: list[Callable[[], Awaitable[None]]] = []

    @property
    def connected(self) -> bool:
        return self._ws is not None and not self._closing

    def add_reconnect_listener(self, callback: Callable[[], Awaitable[None]]) -> None:
        """재연결 및 재구독 완료 뒤 호출할 비동기 콜백을 등록한다."""
        self._reconnect_listeners.append(callback)

    def _sub_message(self, tr_id: str, tr_key: str, tr_type: str) -> str:
        payload = {
            "header": {
                "approval_key": self._approval_key,
                "custtype": "P",
                "tr_type": tr_type,
                "content-type": "utf-8",
            },
            "body": {
                "input": {
                    "tr_id": tr_id,
                    "tr_key": tr_key,
                }
            },
        }
        return json.dumps(payload, ensure_ascii=True)

    async def _open_socket(self) -> None:
        self._approval_key = await self._tokens.get_approval_key()
        url = f"{self._creds.ws_url}{self._ws_path}"
        # KIS는 애플리케이션 수준 PINGPONG으로 연결을 유지하므로 프로토콜 ping은 끈다
        self._ws = await self._connect_fn(url, ping_interval=None)

    async def connect(self) -> None:
        """WebSocket 연결을 열고 백그라운드 수신 루프를 시작한다."""
        if self._ws is not None and self._reader_task is not None and not self._reader_task.done():
            return
        self._closing = False
        await self._open_socket()
        self._reader_task = asyncio.create_task(self._run_loop())

    async def subscribe(self, tr_id: str, tr_key: str, callback: WsCallback) -> None:
        """TR ID와 키(종목코드 또는 HTS ID)를 구독하고 파싱된 메시지를 callback으로 넘긴다."""
        key = (tr_id, tr_key)
        is_new = key not in self._subs
        self._subs.setdefault(key, []).append(callback)

        if self._ws is None:
            await self.connect()
        if is_new and self._ws is not None:
            await self._ws.send(self._sub_message(tr_id, tr_key, tr_type="1"))

    async def unsubscribe(self, tr_id: str, tr_key: str) -> None:
        """구독을 해제한다."""
        key = (tr_id, tr_key)
        removed = self._subs.pop(key, None)
        if removed is not None and self._ws is not None:
            await self._ws.send(self._sub_message(tr_id, tr_key, tr_type="2"))

    async def handle_frame(self, raw: str) -> None:
        """수신 프레임 1건을 처리한다(시스템 JSON, PINGPONG, 평문/암호화 데이터)."""
        if not raw:
            return
        if raw[0] == "{":
            await self._handle_system_message(raw)
            return
        if raw[0] in ("0", "1"):
            await self._handle_data_frame(raw)

    async def _handle_system_message(self, raw: str) -> None:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("KIS WS 시스템 메시지 JSON 파싱 실패")
            return

        header = data.get("header") or {}
        tr_id = str(header.get("tr_id") or "")

        if tr_id == "PINGPONG":
            # 서버 하트비트 메시지를 그대로 에코해 유휴 단절을 방지한다
            if self._ws is not None:
                await self._ws.send(raw)
            return

        body = data.get("body") or {}
        output = body.get("output") or {}
        if isinstance(output, dict):
            key = output.get("key")
            iv = output.get("iv")
            if tr_id and key and iv:
                self._aes_keys[tr_id] = (str(key), str(iv))
                logger.info("KIS WS 암호화 키 수신 완료 (tr_id=%s)", tr_id)

    async def _handle_data_frame(self, raw: str) -> None:
        parts = raw.split("|", 3)
        if len(parts) < 4:
            logger.warning("KIS WS 프레임 형식 오류")
            return

        enc_flag, tr_id, _count, payload = parts

        if enc_flag == "1":
            creds = self._aes_keys.get(tr_id)
            if creds is None:
                logger.error("KIS WS 복호화 키 없음 (tr_id=%s)", tr_id)
                return
            try:
                payload = decrypt_aes256_cbc(creds[0], creds[1], payload)
            except Exception as exc:
                logger.error("KIS WS 복호화 실패 (tr_id=%s): %s", tr_id, exc)
                return

        if tr_id == TR_ORDERBOOK_KRX:
            try:
                quote = parse_orderbook(payload, self._clock())
            except ValueError as exc:
                logger.warning("H0STASP0 파싱 실패: %s", exc)
                return
            for cb in list(self._subs.get((tr_id, quote.code), ())):
                await cb(quote)
            return

        if tr_id in EXECUTION_NOTICE_TR_IDS:
            report = parse_execution_notice(payload, self._clock())
            if report is None:
                logger.warning("체결통보 파싱 실패 또는 무시 (tr_id=%s)", tr_id)
                return
            for (sub_tr, _sub_key), callbacks in list(self._subs.items()):
                if sub_tr == tr_id:
                    for cb in list(callbacks):
                        await cb(report)
            return

        # 그 외 TR은 등록된 콜백에 원문 payload를 넘긴다
        for (sub_tr, _sub_key), callbacks in list(self._subs.items()):
            if sub_tr == tr_id:
                for cb in list(callbacks):
                    await cb(payload)

    async def _run_loop(self) -> None:
        while not self._closing:
            ws = self._ws
            if ws is None:
                break
            try:
                async for raw in ws:
                    if self._closing:
                        return
                    if isinstance(raw, bytes):
                        raw = raw.decode("utf-8", errors="replace")
                    await self.handle_frame(raw)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                if self._closing:
                    return
                logger.warning("KIS WS 수신 오류, 재연결 시도: %s", exc)

            if self._closing:
                return
            await self._reconnect()

    async def _reconnect(self) -> None:
        self._ws = None
        attempt = 0
        while not self._closing:
            delay = self._backoff_sec[min(attempt, len(self._backoff_sec) - 1)]
            try:
                await self._sleep_fn(delay)
            except asyncio.CancelledError:
                return
            if self._closing:
                return
            try:
                await self._open_socket()
                for tr_id, tr_key in list(self._subs.keys()):
                    await self._ws.send(self._sub_message(tr_id, tr_key, tr_type="1"))
                for listener in list(self._reconnect_listeners):
                    try:
                        await listener()
                    except Exception as exc:
                        logger.error("KIS WS 재연결 리스너 오류: %s", exc)
                logger.info("KIS WS 재연결 및 재구독 완료 (구독 %d건)", len(self._subs))
                return
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.warning("KIS WS 재연결 실패 (시도 %d): %s", attempt + 1, exc)
                attempt += 1

    async def close(self) -> None:
        """수신 루프를 중단하고 WebSocket 연결을 닫는다."""
        self._closing = True
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        task = self._reader_task
        self._reader_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
