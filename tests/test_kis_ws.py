"""KIS WebSocket 순수 파서(`parse_orderbook`, `parse_execution_notice`)와 `KisWebSocket` 오프라인 테스트."""
from __future__ import annotations

import asyncio
import base64
import json
from datetime import datetime

import httpx
import pytest
from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from newslive.market.kis_auth import KST, Credentials, TokenProvider
from newslive.market.kis_ws import (
    TR_EXECUTION_NOTICE_DEMO,
    TR_ORDERBOOK_KRX,
    KisWebSocket,
    decrypt_aes256_cbc,
    parse_execution_notice,
    parse_orderbook,
)
from newslive.oms.types import AuctionQuote, ExecutionReport, ReportKind, Side


def _encrypt_aes256_cbc(key: str, iv: str, plaintext: str) -> str:
    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(plaintext.encode("utf-8")) + padder.finalize()
    cipher = Cipher(algorithms.AES(key.encode("utf-8")), modes.CBC(iv.encode("utf-8")))
    encryptor = cipher.encryptor()
    ct = encryptor.update(padded) + encryptor.finalize()
    return base64.b64encode(ct).decode("ascii")


def _make_orderbook_payload(
    *,
    code: str = "005930",
    total_ask: str = "120000",
    total_bid: str = "180000",
    antc_cnpr: str = "71500",
    antc_cnqn: str = "35000",
    antc_vol: str = "40000",
) -> str:
    fields = ["0"] * 63
    fields[0] = code
    fields[1] = "152500"
    fields[43] = total_ask
    fields[44] = total_bid
    fields[47] = antc_cnpr
    fields[48] = antc_cnqn
    fields[49] = antc_vol
    return "^".join(fields)


def _make_notice_plain(
    *,
    oder_no: str = "0000012345",
    ooder_no: str = "0000000000",
    side: str = "02",
    rctf_cls: str = "0",
    code: str = "005930",
    cntg_qty: str = "10",
    cntg_unpr: str = "71500",
    cntg_hour: str = "153000",
    rfus_yn: str = "0",
    cntg_yn: str = "2",
    acpt_yn: str = "1",
    oder_qty: str = "10",
) -> str:
    fields = [""] * 26
    fields[0] = "TESTHTS1"
    fields[1] = "1234567801"
    fields[2] = oder_no
    fields[3] = ooder_no
    fields[4] = side
    fields[5] = rctf_cls
    fields[6] = "00"
    fields[7] = "0"
    fields[8] = code
    fields[9] = cntg_qty
    fields[10] = cntg_unpr
    fields[11] = cntg_hour
    fields[12] = rfus_yn
    fields[13] = cntg_yn
    fields[14] = acpt_yn
    fields[15] = "06010"
    fields[16] = oder_qty
    return "^".join(fields)


class FakeWebSocket:
    """오프라인 테스트용 가짜 비동기 WebSocket 연결."""

    def __init__(self, incoming: list[str | Exception]) -> None:
        self._queue: asyncio.Queue[str | Exception | None] = asyncio.Queue()
        for item in incoming:
            self._queue.put_nowait(item)
        self.sent: list[str] = []
        self.closed = False

    def push(self, msg: str | Exception | None) -> None:
        self._queue.put_nowait(msg)

    async def send(self, msg: str) -> None:
        self.sent.append(msg)

    async def close(self) -> None:
        self.closed = True
        self._queue.put_nowait(None)

    def __aiter__(self) -> FakeWebSocket:
        return self

    async def __anext__(self) -> str:
        item = await self._queue.get()
        if item is None:
            raise StopAsyncIteration
        if isinstance(item, Exception):
            raise item
        return item


def test_parse_orderbook_h0stasp0() -> None:
    now = datetime(2026, 5, 1, 15, 25, 0, tzinfo=KST)
    payload = _make_orderbook_payload()
    q = parse_orderbook(payload, now)
    assert q == AuctionQuote(
        code="005930",
        expected_price=71500.0,
        expected_qty=35000,
        total_ask_qty=120000,
        total_bid_qty=180000,
        ts=now,
    )

    # ANTC_CNQN이 0이면 ANTC_VOL로 대체
    q2 = parse_orderbook(_make_orderbook_payload(antc_cnqn="0", antc_vol="42000"), now)
    assert q2.expected_qty == 42000

    with pytest.raises(ValueError):
        parse_orderbook("005930^too^short", now)


def test_parse_execution_notice_variants_and_exec_id_stability() -> None:
    base_now = datetime(2026, 5, 1, 15, 30, 5, tzinfo=KST)

    # 1) 체결(FILL)
    fill_plain = _make_notice_plain(
        oder_no="0000010001",
        side="02",
        cntg_qty="7",
        cntg_unpr="71500",
        cntg_hour="153001",
        cntg_yn="2",
    )
    r_fill = parse_execution_notice(fill_plain, base_now)
    assert r_fill is not None
    assert r_fill.kind is ReportKind.FILL
    assert r_fill.broker_order_id == "0000010001"
    assert r_fill.code == "005930"
    assert r_fill.side is Side.BUY
    assert r_fill.qty == 7
    assert r_fill.price == 71500.0
    assert r_fill.ts == datetime(2026, 5, 1, 15, 30, 1, tzinfo=KST)

    # 동일 통보 중복 수신 시 exec_id가 결정적으로 같아야 한다
    r_fill_dup = parse_execution_notice(fill_plain, datetime(2026, 5, 1, 15, 31, 0, tzinfo=KST))
    assert r_fill_dup is not None
    assert r_fill_dup.exec_id == r_fill.exec_id
    assert r_fill.exec_id != ""

    # 수량이나 시각이 다르면 exec_id도 달라야 한다
    r_fill_diff = parse_execution_notice(
        _make_notice_plain(
            oder_no="0000010001",
            side="02",
            cntg_qty="3",
            cntg_unpr="71500",
            cntg_hour="153002",
            cntg_yn="2",
        ),
        base_now,
    )
    assert r_fill_diff is not None
    assert r_fill_diff.exec_id != r_fill.exec_id

    # 2) 접수(ACCEPTED)
    acc_plain = _make_notice_plain(
        oder_no="0000010002",
        side="01",
        rctf_cls="0",
        cntg_qty="10",
        cntg_unpr="72000",
        cntg_hour="090001",
        rfus_yn="0",
        cntg_yn="1",
        oder_qty="10",
    )
    r_acc = parse_execution_notice(acc_plain, base_now)
    assert r_acc is not None
    assert r_acc.kind is ReportKind.ACCEPTED
    assert r_acc.side is Side.SELL
    assert r_acc.qty == 10
    assert r_acc.price == 0.0

    # 3) 거부(REJECTED) — RFUS_YN="1" 및 "Y" 모두 지원
    for rfus in ("1", "Y"):
        rej_plain = _make_notice_plain(
            oder_no="0000010003",
            side="02",
            cntg_qty="5",
            cntg_hour="152100",
            rfus_yn=rfus,
            cntg_yn="1",
            oder_qty="5",
        )
        r_rej = parse_execution_notice(rej_plain, base_now)
        assert r_rej is not None
        assert r_rej.kind is ReportKind.REJECTED
        assert r_rej.qty == 5
        assert r_rej.price == 0.0

    # 4) 취소(CANCELED) — 원주문번호(OODER_NO)로 매칭
    cncl_plain = _make_notice_plain(
        oder_no="0000010099",
        ooder_no="0000010002",
        side="01",
        rctf_cls="2",
        cntg_qty="4",
        cntg_hour="152800",
        rfus_yn="0",
        cntg_yn="1",
        oder_qty="4",
    )
    r_cncl = parse_execution_notice(cncl_plain, base_now)
    assert r_cncl is not None
    assert r_cncl.kind is ReportKind.CANCELED
    assert r_cncl.broker_order_id == "0000010002"
    assert r_cncl.qty == 4
    assert r_cncl.price == 0.0

    # 5) 필드 부족 -> None
    assert parse_execution_notice("bad^payload", base_now) is None


def test_websocket_pingpong_decrypt_dispatch_and_reconnect() -> None:
    async def run() -> None:
        aes_key = "0123456789abcdef0123456789abcdef"  # 32바이트(AES-256)
        aes_iv = "abcdef0123456789"                   # 16바이트(CBC IV)

        pingpong_raw = json.dumps(
            {"header": {"tr_id": "PINGPONG", "datetime": "20260501152500"}},
            separators=(",", ":"),
        )
        ack_msg = json.dumps(
            {
                "header": {"tr_id": TR_EXECUTION_NOTICE_DEMO, "tr_key": "FAKEHTS1", "encrypt": "Y"},
                "body": {
                    "rt_cd": "0",
                    "msg1": "SUBSCRIBE SUCCESS",
                    "output": {"key": aes_key, "iv": aes_iv},
                },
            }
        )
        notice_plain = _make_notice_plain(
            oder_no="0000055555",
            side="02",
            cntg_qty="12",
            cntg_unpr="71000",
            cntg_hour="153000",
            cntg_yn="2",
        )
        encrypted_b64 = _encrypt_aes256_cbc(aes_key, aes_iv, notice_plain)
        assert decrypt_aes256_cbc(aes_key, aes_iv, encrypted_b64) == notice_plain

        encrypted_frame = f"1|{TR_EXECUTION_NOTICE_DEMO}|001|{encrypted_b64}"
        orderbook_frame = f"0|{TR_ORDERBOOK_KRX}|001|{_make_orderbook_payload(code='005930', antc_cnpr='71200')}"

        ws1 = FakeWebSocket([pingpong_raw, ack_msg, encrypted_frame, RuntimeError("drop")])
        ws2 = FakeWebSocket([orderbook_frame])
        sockets = [ws1, ws2]
        connect_urls: list[str] = []
        sleeps: list[float] = []

        async def fake_connect(url: str, **kwargs: object) -> FakeWebSocket:
            connect_urls.append(url)
            return sockets.pop(0)

        async def fake_sleep(sec: float) -> None:
            sleeps.append(sec)

        def http_handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/oauth2/Approval"
            return httpx.Response(200, json={"approval_key": "TEST_APPROVAL_KEY"})

        fixed_now = datetime(2026, 5, 1, 15, 25, 0, tzinfo=KST)
        creds = Credentials("WS_KEY", "WS_SEC", "demo")

        got_reports: list[ExecutionReport] = []
        got_quotes: list[AuctionQuote] = []
        got_quote_event = asyncio.Event()

        async def on_report(rep: ExecutionReport) -> None:
            got_reports.append(rep)

        async def on_quote(q: AuctionQuote) -> None:
            got_quotes.append(q)
            got_quote_event.set()

        async with httpx.AsyncClient(transport=httpx.MockTransport(http_handler)) as client:
            tokens = TokenProvider(creds, client, clock=lambda: fixed_now)
            kws = KisWebSocket(
                creds,
                tokens,
                connect_fn=fake_connect,
                clock=lambda: fixed_now,
                backoff_sec=(0.5, 1.0),
                sleep_fn=fake_sleep,
            )

            await kws.subscribe(TR_EXECUTION_NOTICE_DEMO, "FAKEHTS1", on_report)
            await kws.subscribe(TR_ORDERBOOK_KRX, "005930", on_quote)

            # 재연결 후 두 번째 소켓의 호가 프레임이 도착할 때까지 대기
            await asyncio.wait_for(got_quote_event.wait(), timeout=2.0)

            # 구독 해제 검증
            await kws.unsubscribe(TR_ORDERBOOK_KRX, "005930")
            await kws.close()

        assert connect_urls == [
            "ws://ops.koreainvestment.com:31000",
            "ws://ops.koreainvestment.com:31000",
        ]
        # PINGPONG 에코 확인
        assert pingpong_raw in ws1.sent
        # 재연결 백오프 및 재구독 확인
        assert sleeps == [0.5]
        resub_trs = [json.loads(m)["body"]["input"] for m in ws2.sent if json.loads(m)["header"]["tr_type"] == "1"]
        assert {"tr_id": TR_EXECUTION_NOTICE_DEMO, "tr_key": "FAKEHTS1"} in resub_trs
        assert {"tr_id": TR_ORDERBOOK_KRX, "tr_key": "005930"} in resub_trs
        unsub_trs = [json.loads(m)["body"]["input"] for m in ws2.sent if json.loads(m)["header"]["tr_type"] == "2"]
        assert {"tr_id": TR_ORDERBOOK_KRX, "tr_key": "005930"} in unsub_trs

        # 복호화 체결통보 및 호가 콜백 확인
        assert len(got_reports) == 1
        assert got_reports[0].kind is ReportKind.FILL
        assert got_reports[0].broker_order_id == "0000055555"
        assert got_reports[0].qty == 12
        assert got_reports[0].price == 71000.0

        assert len(got_quotes) == 1
        assert got_quotes[0].code == "005930"
        assert got_quotes[0].expected_price == 71200.0

    asyncio.run(run())
