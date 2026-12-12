"""KIS 국내주식 주문 드라이버(`KisDriver`) 오프라인 단위 테스트."""
from __future__ import annotations

import asyncio
import json
from datetime import date, datetime

import httpx
import pytest

from newslive.market.kis_auth import KST, Credentials, TokenProvider
from newslive.market.kis_rest import KisRest
from newslive.market.kis_ws import TR_EXECUTION_NOTICE_DEMO, TR_EXECUTION_NOTICE_REAL, KisWebSocket
from newslive.oms.drivers.kis import KisDriver
from newslive.oms.types import (
    ExecutionReport,
    OrderRequest,
    OrderType,
    PlaceStatus,
    ReportKind,
    Side,
)

FAKE_ACCOUNT = "12345678-01"


def _token_response() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "access_token": "ORDER_TEST_TOKEN",
            "access_token_token_expired": "2026-05-02 09:00:00",
        },
    )


def _make_driver(
    env: str,
    handler,
    *,
    allow_live: bool = False,
    account: str = FAKE_ACCOUNT,
    hts_id: str = "FAKEHTS1",
    ws: KisWebSocket | None = None,
) -> tuple[KisDriver, httpx.AsyncClient]:
    creds = Credentials("ORD_KEY", "ORD_SEC", env)  # type: ignore[arg-type]
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    clock = lambda: datetime(2026, 5, 1, 15, 20, 0, tzinfo=KST)
    tokens = TokenProvider(creds, client, clock=clock)
    rest = KisRest(creds, tokens, client, calls_per_sec=1000.0)
    driver = KisDriver(creds, account, rest, hts_id=hts_id, ws=ws, allow_live=allow_live)
    return driver, client


def test_real_env_refused_without_allow_live_and_bad_account() -> None:
    def noop(request: httpx.Request) -> httpx.Response:
        return _token_response()

    creds_real = Credentials("ORD_KEY", "ORD_SEC", "real")
    client = httpx.AsyncClient(transport=httpx.MockTransport(noop))
    rest_real = KisRest(creds_real, TokenProvider(creds_real, client), client, calls_per_sec=1000.0)

    with pytest.raises(PermissionError):
        KisDriver(creds_real, FAKE_ACCOUNT, rest_real)

    # allow_live=True면 생성 허용
    drv = KisDriver(creds_real, FAKE_ACCOUNT, rest_real, allow_live=True)
    assert drv.name == "kis-real"

    # 잘못된 계좌번호 형식 거부
    creds_demo = Credentials("ORD_KEY", "ORD_SEC", "demo")
    rest_demo = KisRest(creds_demo, TokenProvider(creds_demo, client), client, calls_per_sec=1000.0)
    with pytest.raises(ValueError):
        KisDriver(creds_demo, "1234567801", rest_demo)

    asyncio.run(client.aclose())


def test_place_limit_buy_and_market_sell_bodies_and_tr_ids() -> None:
    async def run() -> None:
        recorded: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/oauth2/tokenP":
                return _token_response()
            recorded.append(
                {
                    "path": request.url.path,
                    "tr_id": request.headers["tr_id"],
                    "body": json.loads(request.content.decode("utf-8")),
                }
            )
            return httpx.Response(
                200,
                json={
                    "rt_cd": "0",
                    "msg_cd": "APBK0013",
                    "msg1": "주문 전송 완료",
                    "output": {
                        "KRX_FWDG_ORD_ORGNO": "91252",
                        "ODNO": f"000010000{len(recorded)}",
                        "ORD_TMD": "152500",
                    },
                },
            )

        # 1) 모의투자 지정가 매수 + 시장가 매도
        demo_drv, _ = _make_driver("demo", handler)
        try:
            r_buy = await demo_drv.place(
                OrderRequest(
                    client_order_id="news-20260501-BUY-005930",
                    code="005930",
                    side=Side.BUY,
                    qty=10,
                    order_type=OrderType.LIMIT,
                    limit_price=71500,
                    exchange="KRX",
                )
            )
            assert r_buy.status is PlaceStatus.ACCEPTED
            assert r_buy.broker_order_id == "0000100001"
            assert r_buy.broker_org_no == "91252"

            assert recorded[0]["path"] == "/uapi/domestic-stock/v1/trading/order-cash"
            assert recorded[0]["tr_id"] == "VTTC0012U"
            assert recorded[0]["body"] == {
                "CANO": "12345678",
                "ACNT_PRDT_CD": "01",
                "PDNO": "005930",
                "ORD_DVSN": "00",
                "ORD_QTY": "10",
                "ORD_UNPR": "71500",
                "EXCG_ID_DVSN_CD": "KRX",
            }
            assert all(isinstance(v, str) for v in recorded[0]["body"].values())

            r_sell = await demo_drv.place(
                OrderRequest(
                    client_order_id="news-20260502-SELL-005930",
                    code="005930",
                    side=Side.SELL,
                    qty=10,
                    order_type=OrderType.MARKET,
                    limit_price=None,
                    exchange="KRX",
                )
            )
            assert r_sell.status is PlaceStatus.ACCEPTED
            assert r_sell.broker_order_id == "0000100002"
            assert recorded[1]["tr_id"] == "VTTC0011U"
            assert recorded[1]["body"] == {
                "CANO": "12345678",
                "ACNT_PRDT_CD": "01",
                "PDNO": "005930",
                "ORD_DVSN": "01",
                "ORD_QTY": "10",
                "ORD_UNPR": "0",
                "EXCG_ID_DVSN_CD": "KRX",
                "SLL_TYPE": "01",
            }
            assert all(isinstance(v, str) for v in recorded[1]["body"].values())
        finally:
            await demo_drv.close()

        # 2) 실전투자 TR ID 검증(오프라인 MockTransport, allow_live=True)
        real_drv, _ = _make_driver("real", handler, allow_live=True)
        try:
            await real_drv.place(
                OrderRequest("c1", "005930", Side.BUY, 1, OrderType.LIMIT, limit_price=70000)
            )
            await real_drv.place(
                OrderRequest("c2", "005930", Side.SELL, 1, OrderType.MARKET)
            )
            assert recorded[2]["tr_id"] == "TTTC0012U"
            assert recorded[3]["tr_id"] == "TTTC0011U"
        finally:
            await real_drv.close()

    asyncio.run(run())


def test_place_rejected_and_timeout_never_retried() -> None:
    async def run() -> None:
        order_post_count = 0
        mode = ["reject"]

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal order_post_count
            if request.url.path == "/oauth2/tokenP":
                return _token_response()
            order_post_count += 1
            if mode[0] == "reject":
                return httpx.Response(
                    200,
                    json={"rt_cd": "1", "msg_cd": "APBK0952", "msg1": "주문가능금액 초과"},
                )
            if mode[0] == "timeout":
                raise httpx.ReadTimeout("read timed out")
            raise httpx.ConnectError("connection reset")

        drv, _ = _make_driver("demo", handler)
        try:
            req = OrderRequest("c1", "005930", Side.BUY, 10, OrderType.LIMIT, limit_price=70000)

            res_rej = await drv.place(req)
            assert res_rej.status is PlaceStatus.REJECTED
            assert res_rej.code == "APBK0952"
            assert "초과" in res_rej.message
            assert order_post_count == 1

            mode[0] = "timeout"
            res_to = await drv.place(req)
            assert res_to.status is PlaceStatus.TIMEOUT
            assert order_post_count == 2  # 단 1회만 시도, 재시도 없음

            mode[0] = "conn"
            res_conn = await drv.place(req)
            assert res_conn.status is PlaceStatus.TIMEOUT
            assert order_post_count == 3  # 단 1회만 시도, 재시도 없음
        finally:
            await drv.close()

    asyncio.run(run())


def test_cancel_full_and_partial_body() -> None:
    async def run() -> None:
        recorded: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/oauth2/tokenP":
                return _token_response()
            recorded.append(
                {
                    "path": request.url.path,
                    "tr_id": request.headers["tr_id"],
                    "body": json.loads(request.content.decode("utf-8")),
                }
            )
            if len(recorded) == 3:
                return httpx.Response(200, json={"rt_cd": "1", "msg_cd": "ERR", "msg1": "이미 체결"})
            return httpx.Response(
                200,
                json={"rt_cd": "0", "msg_cd": "0", "msg1": "OK", "output": {"ODNO": "0000200001"}},
            )

        drv, _ = _make_driver("demo", handler)
        try:
            ok_full = await drv.cancel("0000100001", "91252", "005930", None)
            assert ok_full is True
            assert recorded[0]["path"] == "/uapi/domestic-stock/v1/trading/order-rvsecncl"
            assert recorded[0]["tr_id"] == "VTTC0013U"
            assert recorded[0]["body"] == {
                "CANO": "12345678",
                "ACNT_PRDT_CD": "01",
                "KRX_FWDG_ORD_ORGNO": "91252",
                "ORGN_ODNO": "0000100001",
                "ORD_DVSN": "00",
                "RVSE_CNCL_DVSN_CD": "02",
                "ORD_QTY": "0",
                "ORD_UNPR": "0",
                "QTY_ALL_ORD_YN": "Y",
                "EXCG_ID_DVSN_CD": "KRX",
            }

            ok_part = await drv.cancel("0000100001", "91252", "005930", 3)
            assert ok_part is True
            assert recorded[1]["body"]["QTY_ALL_ORD_YN"] == "N"
            assert recorded[1]["body"]["ORD_QTY"] == "3"

            ok_fail = await drv.cancel("0000100001", "91252", "005930", None)
            assert ok_fail is False
        finally:
            await drv.close()

    asyncio.run(run())


def test_orders_and_positions_pagination() -> None:
    async def run() -> None:
        ccld_calls: list[dict] = []
        bal_calls: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/oauth2/tokenP":
                return _token_response()
            if request.url.path == "/uapi/domestic-stock/v1/trading/inquire-daily-ccld":
                ccld_calls.append(
                    {
                        "tr_id": request.headers["tr_id"],
                        "tr_cont": request.headers.get("tr_cont", ""),
                        "fk": request.url.params["CTX_AREA_FK100"],
                        "nk": request.url.params["CTX_AREA_NK100"],
                    }
                )
                if len(ccld_calls) == 1:
                    return httpx.Response(
                        200,
                        headers={"tr_cont": "M"},
                        json={
                            "rt_cd": "0",
                            "msg_cd": "0",
                            "msg1": "OK",
                            "ctx_area_fk100": "FK_PAGE2",
                            "ctx_area_nk100": "NK_PAGE2",
                            "output1": [
                                {
                                    "odno": "0000100001",
                                    "pdno": "005930",
                                    "sll_buy_dvsn_cd": "02",
                                    "ord_qty": "10",
                                    "tot_ccld_qty": "10",
                                    "avg_prvs": "71000",
                                    "cncl_yn": "N",
                                    "cnc_cfrm_qty": "0",
                                }
                            ],
                        },
                    )
                return httpx.Response(
                    200,
                    headers={"tr_cont": "D"},
                    json={
                        "rt_cd": "0",
                        "msg_cd": "0",
                        "msg1": "OK",
                        "ctx_area_fk100": "",
                        "ctx_area_nk100": "",
                        "output1": [
                            {
                                "odno": "0000100002",
                                "pdno": "000660",
                                "sll_buy_dvsn_cd": "01",
                                "ord_qty": "5",
                                "tot_ccld_qty": "2",
                                "avg_prvs": "151000",
                                "cncl_yn": "N",
                                "cnc_cfrm_qty": "3",
                            }
                        ],
                    },
                )
            if request.url.path == "/uapi/domestic-stock/v1/trading/inquire-balance":
                bal_calls.append(
                    {
                        "tr_id": request.headers["tr_id"],
                        "tr_cont": request.headers.get("tr_cont", ""),
                        "fk": request.url.params["CTX_AREA_FK100"],
                        "nk": request.url.params["CTX_AREA_NK100"],
                    }
                )
                if len(bal_calls) == 1:
                    return httpx.Response(
                        200,
                        headers={"tr_cont": "F"},
                        json={
                            "rt_cd": "0",
                            "msg_cd": "0",
                            "msg1": "OK",
                            "ctx_area_fk100": "BAL_FK2",
                            "ctx_area_nk100": "BAL_NK2",
                            "output1": [
                                {"pdno": "005930", "hldg_qty": "10"},
                                {"pdno": "035420", "hldg_qty": "0"},  # 0주 제외
                            ],
                        },
                    )
                return httpx.Response(
                    200,
                    headers={"tr_cont": "D"},
                    json={
                        "rt_cd": "0",
                        "msg_cd": "0",
                        "msg1": "OK",
                        "ctx_area_fk100": "",
                        "ctx_area_nk100": "",
                        "output1": [
                            {"pdno": "000660", "hldg_qty": "4"},
                        ],
                    },
                )
            raise AssertionError(f"unexpected path: {request.url.path}")

        drv, _ = _make_driver("demo", handler)
        try:
            orders = await drv.orders(date(2026, 5, 1))
            assert len(ccld_calls) == 2
            assert ccld_calls[0] == {"tr_id": "VTTC0081R", "tr_cont": "", "fk": "", "nk": ""}
            assert ccld_calls[1] == {"tr_id": "VTTC0081R", "tr_cont": "N", "fk": "FK_PAGE2", "nk": "NK_PAGE2"}
            assert len(orders) == 2
            assert orders[0].broker_order_id == "0000100001"
            assert orders[0].side is Side.BUY
            assert orders[0].filled_qty == 10
            assert orders[0].avg_price == 71000.0
            assert orders[0].canceled is False
            assert orders[1].broker_order_id == "0000100002"
            assert orders[1].side is Side.SELL
            assert orders[1].canceled is True

            pos = await drv.positions()
            assert len(bal_calls) == 2
            assert bal_calls[0]["tr_id"] == "VTTC8434R"
            assert bal_calls[1]["tr_cont"] == "N"
            assert pos == {"005930": 10, "000660": 4}
        finally:
            await drv.close()

    asyncio.run(run())


def test_subscribe_reports_uses_env_tr_id_and_hts_id() -> None:
    async def run() -> None:
        recorded_subs: list[tuple[str, str]] = []

        class StubWS:
            async def subscribe(self, tr_id: str, tr_key: str, callback) -> None:
                recorded_subs.append((tr_id, tr_key))
                await callback(
                    ExecutionReport(
                        kind=ReportKind.FILL,
                        broker_order_id="0000999999",
                        code="005930",
                        side=Side.BUY,
                        qty=5,
                        price=71500.0,
                        ts=datetime(2026, 5, 1, 15, 30, 0, tzinfo=KST),
                        exec_id="0000999999:FILL:153000:5:71500",
                    )
                )

            async def close(self) -> None:
                pass

        received: list[ExecutionReport] = []

        async def handler(rep: ExecutionReport) -> None:
            received.append(rep)

        demo_drv, _ = _make_driver("demo", lambda r: _token_response(), hts_id="MYHTS_DEMO", ws=StubWS())  # type: ignore[arg-type]
        await demo_drv.subscribe_reports(handler)
        await demo_drv.close()

        real_drv, _ = _make_driver(
            "real", lambda r: _token_response(), allow_live=True, hts_id="MYHTS_REAL", ws=StubWS()  # type: ignore[arg-type]
        )
        await real_drv.subscribe_reports(handler)
        await real_drv.close()

        assert recorded_subs == [
            (TR_EXECUTION_NOTICE_DEMO, "MYHTS_DEMO"),
            (TR_EXECUTION_NOTICE_REAL, "MYHTS_REAL"),
        ]
        assert len(received) == 2

    asyncio.run(run())


def _ccld_handler(rows: list[dict]):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth2/tokenP":
            return _token_response()
        return httpx.Response(200, headers={"tr_cont": "D"}, json={"rt_cd": "0", "msg_cd": "0", "msg1": "OK", "output1": rows})
    return handler


def test_partial_cancel_is_a_quantity_not_a_flag() -> None:
    """일부만 취소된 주문은 나머지가 살아 있다. 취소 수량과 취소에 필요한 조직번호를 그대로 전한다."""
    rows = [{"odno": "0000100001", "pdno": "005930", "sll_buy_dvsn_cd": "02", "ord_qty": "155", "tot_ccld_qty": "0",
             "avg_prvs": "0", "cncl_yn": "N", "cnc_cfrm_qty": "35", "ord_gno_brno": "91252"}]

    async def run() -> None:
        drv, _ = _make_driver("demo", _ccld_handler(rows))
        try:
            (order,) = await drv.orders(date(2026, 5, 1))
            assert (order.qty, order.filled_qty, order.canceled_qty, order.org_no) == (155, 0, 35, "91252")
        finally:
            await drv.close()

    asyncio.run(run())


def test_cancel_order_rows_are_folded_into_the_original_order() -> None:
    """취소 주문은 새 주문번호로 따로 조회된다. 독립된 주문으로 세면 '원장에 없는 주문'으로 잘못 잡힌다."""
    rows = [
        {"odno": "0000100001", "orgn_odno": "", "pdno": "005930", "sll_buy_dvsn_cd": "02", "ord_qty": "155",
         "tot_ccld_qty": "120", "avg_prvs": "4175", "cncl_yn": "N", "cnc_cfrm_qty": "0", "ord_gno_brno": "91252"},
        {"odno": "0000100007", "orgn_odno": "0000100001", "pdno": "005930", "sll_buy_dvsn_cd": "02", "ord_qty": "35",
         "tot_ccld_qty": "0", "avg_prvs": "0", "cncl_yn": "Y", "cnc_cfrm_qty": "35", "ord_gno_brno": "91252"},
    ]

    async def run() -> None:
        drv, _ = _make_driver("demo", _ccld_handler(rows))
        try:
            (order,) = await drv.orders(date(2026, 5, 1))
            assert (order.broker_order_id, order.filled_qty, order.canceled_qty) == ("0000100001", 120, 35)
        finally:
            await drv.close()

    asyncio.run(run())


def test_token_failure_is_not_a_broker_rejection() -> None:
    """토큰을 받지 못하면 주문 요청은 나가지 않는다. 거부로 굳히지 않고, 취소 요청에서도 예외를 밖으로 내지 않는다."""
    posts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        if request.url.path == "/oauth2/tokenP":
            return httpx.Response(503, json={"error_description": "temporarily unavailable"})
        posts += 1
        return httpx.Response(200, json={"rt_cd": "0"})

    async def run() -> None:
        drv, _ = _make_driver("demo", handler)
        try:
            res = await drv.place(OrderRequest("c1", "005930", Side.SELL, 10, OrderType.MARKET))
            assert res.status is PlaceStatus.NOT_SENT and posts == 0
            assert await drv.cancel("0000100001", "91252", "005930", 3) is False
        finally:
            await drv.close()

    asyncio.run(run())


def test_answers_that_are_not_a_broker_decision_are_not_recorded_as_rejections() -> None:
    """거부로 굳히면 그 주문은 다시 낼 수 없다. 브로커가 주문을 보고 내린 판정일 때만 거부다."""
    answers = {
        # 접속 단계에서 돌려보낸 요청(만료된 토큰). 주문 시스템에 닿지 않았으므로 다시 보낼 수 있다
        "expired": (httpx.Response(500, json={"rt_cd": "1", "msg_cd": "EGW00123", "msg1": "기간이 만료된 token 입니다."}), PlaceStatus.NOT_SENT),
        # 판정 없이 HTTP 오류만 온 경우. 접수됐는지 알 수 없다
        "gateway": (httpx.Response(502, text="Bad Gateway"), PlaceStatus.TIMEOUT),
        # 성공이라는데 주문번호가 없다. 조회로 확인해야 한다
        "no_number": (httpx.Response(200, json={"rt_cd": "0", "msg_cd": "APBK0013", "msg1": "ok", "output": {}}), PlaceStatus.TIMEOUT),
    }
    mode = ["expired"]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth2/tokenP":
            return _token_response()
        return answers[mode[0]][0]

    async def run() -> None:
        drv, _ = _make_driver("demo", handler)
        try:
            for name, (_, expected) in answers.items():
                mode[0] = name
                res = await drv.place(OrderRequest("c1", "005930", Side.BUY, 10, OrderType.LIMIT, limit_price=70000))
                assert res.status is expected, name
        finally:
            await drv.close()

    asyncio.run(run())


def test_child_row_with_fills_is_not_folded_away() -> None:
    """원주문번호가 달렸어도 체결이 있는 행은 취소 주문이 아니다. 숨기지 않고 독립된 주문으로 남긴다."""
    rows = [
        {"odno": "0000100001", "orgn_odno": "", "pdno": "005930", "sll_buy_dvsn_cd": "02", "ord_qty": "155",
         "tot_ccld_qty": "0", "avg_prvs": "0", "cncl_yn": "N", "cnc_cfrm_qty": "0", "ord_gno_brno": "91252"},
        {"odno": "0000100009", "orgn_odno": "0000100001", "pdno": "005930", "sll_buy_dvsn_cd": "02", "ord_qty": "155",
         "tot_ccld_qty": "155", "avg_prvs": "4200", "cncl_yn": "N", "cnc_cfrm_qty": "0", "ord_gno_brno": "91252"},
    ]

    async def run() -> None:
        drv, _ = _make_driver("demo", _ccld_handler(rows))
        try:
            orders = await drv.orders(date(2026, 5, 1))
            assert sorted((o.broker_order_id, o.filled_qty) for o in orders) == [("0000100001", 0), ("0000100009", 155)]
        finally:
            await drv.close()

    asyncio.run(run())
