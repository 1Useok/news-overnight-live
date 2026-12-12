"""한국투자증권(KIS) 인증 자격과 토큰·웹소켓 접속키 발급/캐시.

KIS는 접근토큰 발급을 분당 약 1회로 제한하므로, 메모리와 JSON 파일에 만료 시각과 함께
보관하고 재사용한다. 시세용(실전)과 주문용(모의/실전) 자격이 섞이지 않도록 캐시 파일은
환경과 앱키 해시로 분리한다. 토큰·접속키·시크릿은 어떤 경로로도 로그에 남기지 않는다.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

import httpx

logger = logging.getLogger(__name__)

KST = timezone(timedelta(hours=9))

KisEnv = Literal["real", "demo"]

_REST_URLS: dict[str, str] = {
    "real": "https://openapi.koreainvestment.com:9443",
    "demo": "https://openapivts.koreainvestment.com:29443",
}
_WS_URLS: dict[str, str] = {
    "real": "ws://ops.koreainvestment.com:21000",
    "demo": "ws://ops.koreainvestment.com:31000",
}

TOKEN_PATH = "/oauth2/tokenP"
APPROVAL_PATH = "/oauth2/Approval"

_APPROVAL_TTL = timedelta(hours=24)


def _now_kst() -> datetime:
    return datetime.now(KST)


class KisAuthError(Exception):
    """토큰 또는 웹소켓 접속키 발급 실패."""


@dataclass(frozen=True)
class Credentials:
    """KIS 앱키·시크릿과 대상 환경(real/demo). 시크릿이 로그나 repr에 찍히지 않게 감춘다."""

    app_key: str = field(repr=False)
    app_secret: str = field(repr=False)
    env: KisEnv

    def __post_init__(self) -> None:
        if self.env not in _REST_URLS:
            raise ValueError(f"env는 'real' 또는 'demo'만 허용됩니다: {self.env!r}")
        if not self.app_key or not self.app_secret:
            raise ValueError("app_key와 app_secret은 비어 있을 수 없습니다.")

    @property
    def rest_url(self) -> str:
        """환경에 맞는 REST 기본 URL."""
        return _REST_URLS[self.env]

    @property
    def ws_url(self) -> str:
        """환경에 맞는 WebSocket 기본 URL."""
        return _WS_URLS[self.env]


def _parse_kis_expiry(raw: str) -> datetime:
    """KIS가 돌려주는 'YYYY-MM-DD HH:MM:SS' (KST 기준) 문자열을 시간대 포함 datetime으로 바꾼다."""
    dt = datetime.strptime(raw.strip(), "%Y-%m-%d %H:%M:%S")
    return dt.replace(tzinfo=KST)


def _ensure_aware(dt: datetime) -> datetime:
    """시계 주입값이 naive여도 비교가 깨지지 않도록 KST를 붙인다."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=KST)


class TokenProvider:
    """REST 접근토큰과 WebSocket 접속키를 발급·캐시한다."""

    def __init__(
        self,
        creds: Credentials,
        client: httpx.AsyncClient,
        cache_dir: Path | str | None = None,
        clock: Callable[[], datetime] | None = None,
        refresh_margin: timedelta = timedelta(minutes=10),
    ) -> None:
        self._creds = creds
        self._client = client
        self._cache_dir = Path(cache_dir) if cache_dir is not None else None
        self._clock = clock or _now_kst
        self._refresh_margin = refresh_margin

        self._token_lock = asyncio.Lock()
        self._approval_lock = asyncio.Lock()

        self._access_token: str | None = None
        self._access_expires_at: datetime | None = None

        self._approval_key: str | None = None
        self._approval_expires_at: datetime | None = None

    @property
    def creds(self) -> Credentials:
        return self._creds

    @property
    def cache_file(self) -> Path | None:
        """환경과 앱키 해시로 분리한 JSON 캐시 파일 경로."""
        if self._cache_dir is None:
            return None
        key_hash = hashlib.sha256(self._creds.app_key.encode("utf-8")).hexdigest()[:12]
        return self._cache_dir / f"kis_token_{self._creds.env}_{key_hash}.json"

    def _is_fresh(self, expires_at: datetime | None) -> bool:
        if expires_at is None:
            return False
        now = _ensure_aware(self._clock())
        return (_ensure_aware(expires_at) - now) >= self._refresh_margin

    def _load_cache(self) -> dict[str, str] | None:
        path = self.cache_file
        if path is None or not path.exists():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return raw if isinstance(raw, dict) else None

    def _save_cache(self) -> None:
        path = self.cache_file
        if path is None:
            return
        # 다른 프로세스가 기록한 토큰/접속키 항목을 덮어쓰지 않도록 기존 캐시와 병합한다
        payload: dict[str, str] = self._load_cache() or {}
        if self._access_token and self._access_expires_at:
            payload["access_token"] = self._access_token
            payload["access_expires_at"] = _ensure_aware(self._access_expires_at).isoformat()
        if self._approval_key and self._approval_expires_at:
            payload["approval_key"] = self._approval_key
            payload["approval_expires_at"] = _ensure_aware(self._approval_expires_at).isoformat()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=True), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            logger.warning("토큰 캐시 파일 저장 실패 (env=%s)", self._creds.env)

    def _hydrate_access_from_cache(self) -> bool:
        data = self._load_cache()
        if not data:
            return False
        token = data.get("access_token")
        exp_raw = data.get("access_expires_at")
        if not token or not exp_raw:
            return False
        try:
            exp = _ensure_aware(datetime.fromisoformat(exp_raw))
        except ValueError:
            return False
        if not self._is_fresh(exp):
            return False
        self._access_token = token
        self._access_expires_at = exp
        return True

    def _hydrate_approval_from_cache(self) -> bool:
        data = self._load_cache()
        if not data:
            return False
        key = data.get("approval_key")
        exp_raw = data.get("approval_expires_at")
        if not key or not exp_raw:
            return False
        try:
            exp = _ensure_aware(datetime.fromisoformat(exp_raw))
        except ValueError:
            return False
        if not self._is_fresh(exp):
            return False
        self._approval_key = key
        self._approval_expires_at = exp
        return True

    async def get_token(self) -> str:
        """유효한 접근토큰을 돌려준다. 잔여 시간이 10분 미만이면 새로 발급한다."""
        if self._access_token and self._is_fresh(self._access_expires_at):
            return self._access_token

        async with self._token_lock:
            if self._access_token and self._is_fresh(self._access_expires_at):
                return self._access_token
            if self._hydrate_access_from_cache():
                logger.info("캐시된 KIS 접근토큰 재사용 (env=%s)", self._creds.env)
                assert self._access_token is not None
                return self._access_token

            await self._issue_access_token()
            assert self._access_token is not None
            return self._access_token

    async def _issue_access_token(self) -> None:
        url = f"{self._creds.rest_url}{TOKEN_PATH}"
        body = {
            "grant_type": "client_credentials",
            "appkey": self._creds.app_key,
            "appsecret": self._creds.app_secret,
        }
        try:
            resp = await self._client.post(
                url,
                json=body,
                headers={"content-type": "application/json; charset=utf-8"},
            )
        except httpx.HTTPError as exc:
            raise KisAuthError(f"접근토큰 요청 전송 실패 (env={self._creds.env}): {exc}") from exc

        if resp.status_code != 200:
            raise KisAuthError(f"접근토큰 발급 실패 (env={self._creds.env}, status={resp.status_code})")

        try:
            data = resp.json()
        except ValueError as exc:
            raise KisAuthError(f"접근토큰 응답 JSON 파싱 실패 (env={self._creds.env})") from exc

        token = data.get("access_token")
        if not token or not isinstance(token, str):
            raise KisAuthError(f"접근토큰 응답에 access_token이 없습니다 (env={self._creds.env})")

        expired_str = data.get("access_token_token_expired")
        if expired_str:
            expires_at = _parse_kis_expiry(str(expired_str))
        elif data.get("expires_in") is not None:
            expires_at = _ensure_aware(self._clock()) + timedelta(seconds=int(data["expires_in"]))
        else:
            raise KisAuthError(f"접근토큰 응답에 만료 시각이 없습니다 (env={self._creds.env})")

        self._access_token = token
        self._access_expires_at = expires_at
        self._save_cache()
        logger.info(
            "KIS 접근토큰 발급 완료 (env=%s, expires_at=%s)",
            self._creds.env,
            expires_at.isoformat(),
        )

    async def get_approval_key(self) -> str:
        """WebSocket 실시간 접속키를 돌려준다. 만료 임박 시 재발급한다."""
        if self._approval_key and self._is_fresh(self._approval_expires_at):
            return self._approval_key

        async with self._approval_lock:
            if self._approval_key and self._is_fresh(self._approval_expires_at):
                return self._approval_key
            if self._hydrate_approval_from_cache():
                logger.info("캐시된 KIS 웹소켓 접속키 재사용 (env=%s)", self._creds.env)
                assert self._approval_key is not None
                return self._approval_key

            await self._issue_approval_key()
            assert self._approval_key is not None
            return self._approval_key

    async def _issue_approval_key(self) -> None:
        url = f"{self._creds.rest_url}{APPROVAL_PATH}"
        # /oauth2/Approval은 /oauth2/tokenP와 달리 appsecret이 아니라 secretkey를 요구한다
        body = {
            "grant_type": "client_credentials",
            "appkey": self._creds.app_key,
            "secretkey": self._creds.app_secret,
        }
        try:
            resp = await self._client.post(
                url,
                json=body,
                headers={"content-type": "application/json; charset=utf-8"},
            )
        except httpx.HTTPError as exc:
            raise KisAuthError(f"웹소켓 접속키 요청 전송 실패 (env={self._creds.env}): {exc}") from exc

        if resp.status_code != 200:
            raise KisAuthError(f"웹소켓 접속키 발급 실패 (env={self._creds.env}, status={resp.status_code})")

        try:
            data = resp.json()
        except ValueError as exc:
            raise KisAuthError(f"웹소켓 접속키 응답 JSON 파싱 실패 (env={self._creds.env})") from exc

        key = data.get("approval_key")
        if not key or not isinstance(key, str):
            raise KisAuthError(f"웹소켓 접속키 응답에 approval_key가 없습니다 (env={self._creds.env})")

        expires_at = _ensure_aware(self._clock()) + _APPROVAL_TTL
        self._approval_key = key
        self._approval_expires_at = expires_at
        self._save_cache()
        logger.info("KIS 웹소켓 접속키 발급 완료 (env=%s)", self._creds.env)
