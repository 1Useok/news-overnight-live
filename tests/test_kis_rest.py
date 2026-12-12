"""KIS REST 저수준 클라이언트(`KisRest`)와 시세 어댑터(`KisMarketData`) 오프라인 단위 테스트."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone

import httpx
import pytest

from newslive.market.kis_auth import KST, Credentials, TokenProvider
from newslive.market.kis_rest import (
    KisApiError,
    KisMarketData,
    KisRest,
    KisTimeout,
    TokenBucketRateLimiter,
)


def _token_response() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "access_token": "TEST_BEARER_TOKEN",
            "access_token_token_expired": "2026-05-02 09:00:00",
        },
    )


def test_rate_limiter_enforces_calls_per_sec() -> None:
    async def run() -> None:
        now = [0.0]
        sleeps: list[float] = []

        def fake_monotonic() -> float:
            return now[0]

        async def fake_sleep(dt: float) -> None:
            sleeps.append(dt)
            now[0] += dt

        limiter = TokenBucketRateLimiter(
            calls_per_sec=5.0,
            capacity=1.0,
            monotonic=fake_monotonic,
            sleep=fake_sleep,
        )
        for _ in range(4):
            await limiter.acquire()

        assert len(sleeps) == 3
        assert all(pytest.approx(0.2, abs=1e-9) == s for s in sleeps)
        assert pytest.approx(0.6, abs=1e-9) == now[0]

    asyncio.run(run())


def test_kis_rest_headers_and_errors_per_env() -> None:
    async def run() -> None:
        seen_headers: list[dict[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/oauth2/tokenP":
                return _token_response()
            seen_headers.append(dict(request.headers))
            if request.url.params.get("case") == "api_err":
                return httpx.Response(
                    200,
                    json={"rt_cd": "1", "msg_cd": "EGW00201", "msg1": "초당 거래건수 초과"},
                )
            if request.url.params.get("case") == "timeout":
                raise httpx.ReadTimeout("timed out")
            return httpx.Response(200, json={"rt_cd": "0", "msg_cd": "MCA00000", "msg1": "OK", "output": {}})

        for env in ("real", "demo"):
            creds = Credentials(f"KEY_{env}", f"SEC_{env}", env)  # type: ignore[arg-type]
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                clock = lambda: datetime(2026, 5, 1, 9, 0, 0, tzinfo=KST)
                tokens = TokenProvider(creds, client, clock=clock)
                rest = KisRest(creds, tokens, client, calls_per_sec=1000.0)

                resp = await rest.get("/uapi/test", tr_id="FHKST01010100", params={"case": "ok"})
                assert resp.rt_cd == "0"
                hdr = seen_headers[-1]
                assert hdr["authorization"] == "Bearer TEST_BEARER_TOKEN"
                assert hdr["appkey"] == f"KEY_{env}"
                assert hdr["appsecret"] == f"SEC_{env}"
                assert hdr["tr_id"] == "FHKST01010100"
                assert hdr["custtype"] == "P"

                with pytest.raises(KisApiError) as err_info:
                    await rest.get("/uapi/test", tr_id="FHKST01010100", params={"case": "api_err"})
                assert err_info.value.rt_cd == "1"
                assert err_info.value.msg_cd == "EGW00201"
                assert "초과" in err_info.value.msg1

                with pytest.raises(KisTimeout):
                    await rest.get("/uapi/test", tr_id="FHKST01010100", params={"case": "timeout"})

    asyncio.run(run())


def test_market_data_has_no_order_methods() -> None:
    forbidden = ("place", "cancel", "modify", "order", "order_cash", "order_rvsecncl")
    for name in forbidden:
        assert not hasattr(KisMarketData, name)


def test_snapshots_mapping_flags_and_omits_failed_code() -> None:
    async def run() -> None:
        fixed_now = datetime(2026, 5, 1, 15, 19, 0, tzinfo=KST)

        payloads: dict[str, dict[str, str]] = {
            # 정상 종목
            "005930": {
                "stck_prpr": "75000",
                "stck_sdpr": "70000",
                "stck_mxpr": "91000",
                "lstn_stcn": "50000000",
                "temp_stop_yn": "N",
                "iscd_stat_cls_code": "55",
                "mrkt_warn_cls_code": "00",
                "mang_issu_cls_code": "N",
                "sltr_yn": "N",
                "invt_caful_yn": "N",
            },
            # 단순 투자주의(01) + 투자유의(Y) -> flagged=False 이어야 한다
            "000660": {
                "stck_prpr": "150000",
                "stck_sdpr": "140000",
                "stck_mxpr": "182000",
                "lstn_stcn": "",  # 상장주수 누락 -> mcap_prev=None
                "temp_stop_yn": "N",
                "iscd_stat_cls_code": "54",
                "mrkt_warn_cls_code": "01",
                "mang_issu_cls_code": "N",
                "sltr_yn": "N",
                "invt_caful_yn": "Y",
            },
            # 임시 정지 -> halted=True
            "111111": {
                "stck_prpr": "10000",
                "stck_sdpr": "10000",
                "stck_mxpr": "13000",
                "lstn_stcn": "1000000",
                "temp_stop_yn": "Y",
                "iscd_stat_cls_code": "55",
                "mrkt_warn_cls_code": "00",
                "mang_issu_cls_code": "N",
                "sltr_yn": "N",
            },
            # 상태코드 58(거래정지) -> halted=True
            "222222": {
                "stck_prpr": "10000",
                "stck_sdpr": "10000",
                "stck_mxpr": "13000",
                "lstn_stcn": "1000000",
                "temp_stop_yn": "N",
                "iscd_stat_cls_code": "58",
                "mrkt_warn_cls_code": "00",
                "mang_issu_cls_code": "N",
                "sltr_yn": "N",
            },
            # 관리종목 -> flagged=True
            "333333": {
                "stck_prpr": "5000",
                "stck_sdpr": "5000",
                "stck_mxpr": "6500",
                "lstn_stcn": "1000000",
                "temp_stop_yn": "N",
                "iscd_stat_cls_code": "55",
                "mrkt_warn_cls_code": "00",
                "mang_issu_cls_code": "Y",
                "sltr_yn": "N",
            },
            # 투자경고(02) -> flagged=True
            "444444": {
                "stck_prpr": "5000",
                "stck_sdpr": "5000",
                "stck_mxpr": "6500",
                "lstn_stcn": "1000000",
                "temp_stop_yn": "N",
                "iscd_stat_cls_code": "55",
                "mrkt_warn_cls_code": "02",
                "mang_issu_cls_code": "N",
                "sltr_yn": "N",
            },
            # 투자위험(03) -> flagged=True
            "555555": {
                "stck_prpr": "5000",
                "stck_sdpr": "5000",
                "stck_mxpr": "6500",
                "lstn_stcn": "1000000",
                "temp_stop_yn": "N",
                "iscd_stat_cls_code": "55",
                "mrkt_warn_cls_code": "03",
                "mang_issu_cls_code": "N",
                "sltr_yn": "N",
            },
            # 정리매매 -> flagged=True
            "666666": {
                "stck_prpr": "5000",
                "stck_sdpr": "5000",
                "stck_mxpr": "6500",
                "lstn_stcn": "1000000",
                "temp_stop_yn": "N",
                "iscd_stat_cls_code": "55",
                "mrkt_warn_cls_code": "00",
                "mang_issu_cls_code": "N",
                "sltr_yn": "Y",
            },
        }

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/oauth2/tokenP":
                return _token_response()
            assert request.headers["tr_id"] == "FHKST01010100"
            assert request.url.params["FID_COND_MRKT_DIV_CODE"] == "J"
            code = request.url.params["FID_INPUT_ISCD"]
            if code == "999999":
                return httpx.Response(200, json={"rt_cd": "1", "msg_cd": "ERR", "msg1": "종목 없음"})
            if code == "888888":
                raise httpx.ReadTimeout("timeout")
            return httpx.Response(200, json={"rt_cd": "0", "msg_cd": "0", "msg1": "OK", "output": payloads[code]})

        creds = Credentials("Q_KEY", "Q_SEC", "real")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            tokens = TokenProvider(creds, client, clock=lambda: fixed_now)
            rest = KisRest(creds, tokens, client, calls_per_sec=1000.0)
            md = KisMarketData(rest, clock=lambda: fixed_now)

            codes = list(payloads.keys()) + ["999999", "888888"]
            snaps = await md.snapshots(codes)

            assert "999999" not in snaps
            assert "888888" not in snaps
            assert set(snaps.keys()) == set(payloads.keys())

            s = snaps["005930"]
            assert s.last == 75000.0
            assert s.base == 70000.0
            assert s.upper_limit == 91000.0
            assert s.mcap_prev == 70000.0 * 50_000_000
            assert s.halted is False
            assert s.flagged is False
            assert s.ts == fixed_now

            # 투자주의/투자유의는 flagged=False, 상장주수 없으면 mcap_prev=None
            assert snaps["000660"].mcap_prev is None
            assert snaps["000660"].halted is False
            assert snaps["000660"].flagged is False

            assert snaps["111111"].halted is True
            assert snaps["222222"].halted is True
            assert snaps["333333"].flagged is True
            assert snaps["444444"].flagged is True
            assert snaps["555555"].flagged is True
            assert snaps["666666"].flagged is True

    asyncio.run(run())


@pytest.mark.parametrize(
    ("last", "vrss", "sign", "expected_prev"),
    [
        ("2625.50", "25.50", "2", 2600.0),   # 상승
        ("2625.50", "25.50", "1", 2600.0),   # 상한
        ("2574.50", "25.50", "5", 2600.0),   # 하락(양수 문자열)
        ("2574.50", "-25.50", "5", 2600.0),  # 하락(음수 문자열 — 이중 반전 방지)
        ("2574.50", "-25.50", "4", 2600.0),  # 하한
        ("2600.00", "0.00", "3", 2600.0),    # 보합
    ],
)
def test_kospi_prev_close_derivation(last: str, vrss: str, sign: str, expected_prev: float) -> None:
    async def run() -> None:
        fixed_now = datetime(2026, 5, 1, 15, 19, 0, tzinfo=KST)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/oauth2/tokenP":
                return _token_response()
            assert request.headers["tr_id"] == "FHPUP02100000"
            assert request.url.params["FID_COND_MRKT_DIV_CODE"] == "U"
            assert request.url.params["FID_INPUT_ISCD"] == "0001"
            return httpx.Response(
                200,
                json={
                    "rt_cd": "0",
                    "msg_cd": "0",
                    "msg1": "OK",
                    "output": {
                        "bstp_nmix_prpr": last,
                        "bstp_nmix_prdy_vrss": vrss,
                        "prdy_vrss_sign": sign,
                    },
                },
            )

        creds = Credentials("Q_KEY", "Q_SEC", "real")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            tokens = TokenProvider(creds, client, clock=lambda: fixed_now)
            rest = KisRest(creds, tokens, client, calls_per_sec=1000.0)
            md = KisMarketData(rest, clock=lambda: fixed_now)

            snap = await md.kospi()
            assert snap.kospi_last == pytest.approx(float(last))
            assert snap.kospi_prev_close == pytest.approx(expected_prev)
            assert snap.ts == fixed_now

    asyncio.run(run())


def test_auction_quote_and_none_when_zero_or_missing() -> None:
    async def run() -> None:
        fixed_now = datetime(2026, 5, 1, 15, 25, 0, tzinfo=KST)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/oauth2/tokenP":
                return _token_response()
            assert request.headers["tr_id"] == "FHKST01010200"
            code = request.url.params["FID_INPUT_ISCD"]
            if code == "005930":
                return httpx.Response(
                    200,
                    json={
                        "rt_cd": "0",
                        "msg_cd": "0",
                        "msg1": "OK",
                        "output1": {"total_askp_rsqn": "120000", "total_bidp_rsqn": "150000"},
                        "output2": {"antc_cnpr": "71500", "antc_vol": "42000"},
                    },
                )
            if code == "000660":
                return httpx.Response(
                    200,
                    json={
                        "rt_cd": "0",
                        "msg_cd": "0",
                        "msg1": "OK",
                        "output1": {"total_askp_rsqn": "100", "total_bidp_rsqn": "200"},
                        "output2": {"antc_cnpr": "0", "antc_vol": "0"},
                    },
                )
            return httpx.Response(
                200,
                json={
                    "rt_cd": "0",
                    "msg_cd": "0",
                    "msg1": "OK",
                    "output1": {"total_askp_rsqn": "100", "total_bidp_rsqn": "200"},
                    "output2": {},
                },
            )

        creds = Credentials("Q_KEY", "Q_SEC", "real")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            tokens = TokenProvider(creds, client, clock=lambda: fixed_now)
            rest = KisRest(creds, tokens, client, calls_per_sec=1000.0)
            md = KisMarketData(rest, clock=lambda: fixed_now)

            q = await md.auction("005930")
            assert q is not None
            assert q.code == "005930"
            assert q.expected_price == 71500.0
            assert q.expected_qty == 42000
            assert q.total_ask_qty == 120000
            assert q.total_bid_qty == 150000
            assert q.ts == fixed_now

            assert await md.auction("000660") is None
            assert await md.auction("035420") is None

    asyncio.run(run())


def test_server_time_and_is_trading_day() -> None:
    async def run() -> None:
        fixed_now = datetime(2026, 5, 1, 9, 0, 0, tzinfo=KST)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/oauth2/tokenP":
                return _token_response()
            if request.url.path == "/uapi/domestic-stock/v1/quotations/inquire-price":
                return httpx.Response(
                    200,
                    headers={"Date": "Fri, 01 May 2026 06:19:05 GMT"},
                    json={"rt_cd": "0", "msg_cd": "0", "msg1": "OK", "output": {}},
                )
            if request.url.path == "/uapi/domestic-stock/v1/quotations/chk-holiday":
                assert request.headers["tr_id"] == "CTCA0903R"
                bass_dt = request.url.params["BASS_DT"]
                return httpx.Response(
                    200,
                    json={
                        "rt_cd": "0",
                        "msg_cd": "0",
                        "msg1": "OK",
                        "output": [
                            {"bass_dt": "20260501", "opnd_yn": "N"},
                            {"bass_dt": "20260504", "opnd_yn": "Y"},
                        ],
                    },
                )
            raise AssertionError(f"unexpected path: {request.url.path}")

        creds = Credentials("Q_KEY", "Q_SEC", "real")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            tokens = TokenProvider(creds, client, clock=lambda: fixed_now)
            rest = KisRest(creds, tokens, client, calls_per_sec=1000.0)
            md = KisMarketData(rest, clock=lambda: fixed_now)

            st = await md.server_time()
            assert st.tzinfo is not None
            assert st == datetime(2026, 5, 1, 15, 19, 5, tzinfo=KST)
            assert st.astimezone(timezone.utc) == datetime(2026, 5, 1, 6, 19, 5, tzinfo=timezone.utc)

            assert await md.is_trading_day(date(2026, 5, 1)) is False
            assert await md.is_trading_day(date(2026, 5, 4)) is True

    asyncio.run(run())


def test_opens_reads_stck_oprc_and_omits_zero_missing_and_failures() -> None:
    async def run() -> None:
        fixed_now = datetime(2026, 5, 1, 9, 5, 0, tzinfo=KST)
        requested: list[str] = []

        payloads: dict[str, dict[str, str]] = {
            "005930": {"stck_oprc": "71200"},
            "000660": {"stck_oprc": "148500"},
            "111111": {"stck_oprc": "0"},      # 시가 미형성 -> 제외
            "222222": {"stck_oprc": ""},       # 공백 -> 제외
            "333333": {},                      # 필드 누락 -> 제외
            "444444": {"stck_oprc": "9900"},   # 전일 시가(오늘 행 없음) -> 제외
        }

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/oauth2/tokenP":
                return _token_response()
            assert request.url.path == "/uapi/domestic-stock/v1/quotations/inquire-daily-price"
            assert request.headers["tr_id"] == "FHKST01010400"
            assert request.url.params["FID_COND_MRKT_DIV_CODE"] == "J"
            assert request.url.params["FID_PERIOD_DIV_CODE"] == "D"
            code = request.url.params["FID_INPUT_ISCD"]
            requested.append(code)
            if code == "999999":
                return httpx.Response(200, json={"rt_cd": "1", "msg_cd": "ERR", "msg1": "종목 없음"})
            if code == "888888":
                raise httpx.ReadTimeout("timeout")
            # 일자별 시세: 첫 행이 가장 최근 거래일. 444444는 아직 오늘 행이 없어 전일 행이 맨 앞에 온다
            day = "20260430" if code == "444444" else "20260501"
            rows = [{"stck_bsop_date": day, **payloads[code]}, {"stck_bsop_date": "20260429", "stck_oprc": "1"}]
            return httpx.Response(200, json={"rt_cd": "0", "msg_cd": "0", "msg1": "OK", "output": rows})

        creds = Credentials("Q_KEY", "Q_SEC", "real")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            tokens = TokenProvider(creds, client, clock=lambda: fixed_now)
            rest = KisRest(creds, tokens, client, calls_per_sec=1000.0)
            md = KisMarketData(rest, clock=lambda: fixed_now)

            assert await md.opens([]) == {}
            assert requested == []

            codes = ["005930", "005930", "000660", "111111", "222222", "333333", "444444", "999999", "888888"]
            result = await md.opens(codes)
            assert result == {"005930": 71200.0, "000660": 148500.0}
            # 중복 코드는 한 번만 조회한다
            assert requested.count("005930") == 1

    asyncio.run(run())


def test_closes_reads_last_price_and_acml_vol_and_omits_invalid_and_failures() -> None:
    async def run() -> None:
        fixed_now = datetime(2026, 5, 1, 15, 35, 0, tzinfo=KST)
        requested: list[str] = []

        payloads: dict[str, dict[str, str]] = {
            "005930": {"stck_prpr": "75100", "acml_vol": "12345678"},
            "000660": {"stck_prpr": "151000", "acml_vol": "0"},      # 종가 유효, 거래량 0
            "111111": {"stck_prpr": "0", "acml_vol": "1000"},        # 가격 0 -> 제외
            "222222": {"stck_prpr": "12000", "acml_vol": ""},        # 거래량 누락 -> 제외
            "333333": {"acml_vol": "5000"},                          # 가격 누락 -> 제외
        }

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/oauth2/tokenP":
                return _token_response()
            assert request.url.path == "/uapi/domestic-stock/v1/quotations/inquire-price"
            assert request.headers["tr_id"] == "FHKST01010100"
            code = request.url.params["FID_INPUT_ISCD"]
            requested.append(code)
            if code == "999999":
                return httpx.Response(200, json={"rt_cd": "1", "msg_cd": "ERR", "msg1": "종목 없음"})
            if code == "888888":
                raise httpx.ReadTimeout("timeout")
            return httpx.Response(200, json={"rt_cd": "0", "msg_cd": "0", "msg1": "OK", "output": payloads[code]})

        creds = Credentials("Q_KEY", "Q_SEC", "real")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            tokens = TokenProvider(creds, client, clock=lambda: fixed_now)
            rest = KisRest(creds, tokens, client, calls_per_sec=1000.0)
            md = KisMarketData(rest, clock=lambda: fixed_now)

            assert await md.closes([]) == {}
            assert requested == []

            codes = ["005930", "000660", "111111", "222222", "333333", "999999", "888888"]
            result = await md.closes(codes)
            assert result == {
                "005930": (75100.0, 12_345_678),
                "000660": (151000.0, 0),
            }
            assert isinstance(result["005930"][0], float)
            assert isinstance(result["005930"][1], int)

    asyncio.run(run())
