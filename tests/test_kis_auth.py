"""KIS 인증 자격(`Credentials`)과 토큰·접속키 공급자(`TokenProvider`) 오프라인 단위 테스트."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest

from newslive.market.kis_auth import KST, Credentials, KisAuthError, TokenProvider


class FakeClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


def test_credentials_urls_and_secret_masking() -> None:
    real = Credentials("FAKE_REAL_KEY", "FAKE_REAL_SECRET", "real")
    assert real.rest_url == "https://openapi.koreainvestment.com:9443"
    assert real.ws_url == "ws://ops.koreainvestment.com:21000"
    assert "FAKE_REAL_KEY" not in repr(real)
    assert "FAKE_REAL_SECRET" not in repr(real)

    demo = Credentials("FAKE_DEMO_KEY", "FAKE_DEMO_SECRET", "demo")
    assert demo.rest_url == "https://openapivts.koreainvestment.com:29443"
    assert demo.ws_url == "ws://ops.koreainvestment.com:31000"

    with pytest.raises(ValueError):
        Credentials("k", "s", "staging")  # type: ignore[arg-type]


def test_token_cache_reuse_and_refresh_margin(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    async def run() -> None:
        clock = FakeClock(datetime(2026, 5, 1, 9, 0, 0, tzinfo=KST))
        calls: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            calls.append({"url": str(request.url), "body": body})
            n = len(calls)
            exp = (clock.now + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
            return httpx.Response(
                200,
                json={
                    "access_token": f"SECRET_TOK_{n}",
                    "access_token_token_expired": exp,
                    "token_type": "Bearer",
                },
            )

        creds = Credentials("APP_KEY_DEMO", "APP_SECRET_DEMO", "demo")
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            provider = TokenProvider(creds, client, cache_dir=tmp_path, clock=clock)

            with caplog.at_level(logging.DEBUG, logger="newslive.market.kis_auth"):
                t1 = await provider.get_token()
                assert t1 == "SECRET_TOK_1"
                assert len(calls) == 1
                assert calls[0]["url"] == "https://openapivts.koreainvestment.com:29443/oauth2/tokenP"
                assert calls[0]["body"] == {
                    "grant_type": "client_credentials",
                    "appkey": "APP_KEY_DEMO",
                    "appsecret": "APP_SECRET_DEMO",
                }

                # 49분 경과(잔여 11분 >= 10분) -> 메모리 캐시 재사용
                clock.advance(minutes=49)
                assert await provider.get_token() == "SECRET_TOK_1"
                assert len(calls) == 1

                # 새 인스턴스에서도 JSON 캐시 파일 재사용
                provider2 = TokenProvider(creds, client, cache_dir=tmp_path, clock=clock)
                assert await provider2.get_token() == "SECRET_TOK_1"
                assert len(calls) == 1

                # 잔여 9분 59초(< 10분) -> 재발급
                clock.advance(minutes=1, seconds=1)
                t2 = await provider2.get_token()
                assert t2 == "SECRET_TOK_2"
                assert len(calls) == 2

        # 로그에 토큰·시크릿이 절대 남지 않아야 한다
        full_log = "\n".join(r.getMessage() for r in caplog.records)
        assert "SECRET_TOK_1" not in full_log
        assert "SECRET_TOK_2" not in full_log
        assert "APP_KEY_DEMO" not in full_log
        assert "APP_SECRET_DEMO" not in full_log

    asyncio.run(run())


def test_approval_key_request_uses_secretkey_and_caches(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def run() -> None:
        clock = FakeClock(datetime(2026, 5, 1, 9, 0, 0, tzinfo=KST))
        calls: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            calls.append({"url": str(request.url), "body": body})
            return httpx.Response(200, json={"approval_key": f"APPROVAL_{len(calls)}"})

        creds = Credentials("KEY_R", "SEC_R", "real")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = TokenProvider(creds, client, cache_dir=tmp_path, clock=clock)
            with caplog.at_level(logging.DEBUG, logger="newslive.market.kis_auth"):
                k1 = await provider.get_approval_key()
                assert k1 == "APPROVAL_1"
                assert calls[0]["url"] == "https://openapi.koreainvestment.com:9443/oauth2/Approval"
                assert calls[0]["body"] == {
                    "grant_type": "client_credentials",
                    "appkey": "KEY_R",
                    "secretkey": "SEC_R",
                }

                # 23시간 뒤(잔여 1시간) 재사용
                clock.advance(hours=23)
                assert await provider.get_approval_key() == "APPROVAL_1"
                assert len(calls) == 1

                # 23시간 51분 뒤(잔여 9분 < 10분) 재발급
                clock.advance(minutes=51)
                assert await provider.get_approval_key() == "APPROVAL_2"
                assert len(calls) == 2

        full_log = "\n".join(r.getMessage() for r in caplog.records)
        assert "APPROVAL_1" not in full_log
        assert "APPROVAL_2" not in full_log
        assert "SEC_R" not in full_log

    asyncio.run(run())


def test_token_auth_error_on_http_failure() -> None:
    async def run() -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, json={"error_description": "forbidden"})

        creds = Credentials("K", "S", "demo")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = TokenProvider(creds, client)
            with pytest.raises(KisAuthError):
                await provider.get_token()

    asyncio.run(run())


def test_cache_file_preserves_access_token_when_saving_approval_key(tmp_path: Path) -> None:
    async def run() -> None:
        clock = FakeClock(datetime(2026, 5, 1, 9, 0, 0, tzinfo=KST))
        token_calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal token_calls
            if request.url.path == "/oauth2/tokenP":
                token_calls += 1
                return httpx.Response(
                    200,
                    json={
                        "access_token": "KEEP_ME_TOKEN",
                        "access_token_token_expired": "2026-05-01 18:00:00",
                    },
                )
            return httpx.Response(200, json={"approval_key": "KEEP_ME_APPROVAL"})

        creds = Credentials("K_SHARED", "S_SHARED", "demo")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            p1 = TokenProvider(creds, client, cache_dir=tmp_path, clock=clock)
            assert await p1.get_token() == "KEEP_ME_TOKEN"

            # 별도 인스턴스가 접속키만 발급해도 기존 접근토큰 캐시가 지워지지 않아야 한다
            p2 = TokenProvider(creds, client, cache_dir=tmp_path, clock=clock)
            assert await p2.get_approval_key() == "KEEP_ME_APPROVAL"

            p3 = TokenProvider(creds, client, cache_dir=tmp_path, clock=clock)
            assert await p3.get_token() == "KEEP_ME_TOKEN"
            assert token_calls == 1

    asyncio.run(run())
