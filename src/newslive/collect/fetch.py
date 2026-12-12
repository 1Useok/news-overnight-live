"""호스트별 속도 제한·재시도·robots.txt·차단 규칙을 지키는 HTTP 클라이언트."""
from __future__ import annotations

from collections.abc import Callable
import time
import urllib.robotparser

import httpx

USER_AGENT = "newslive-collector/0.1"
DEFAULT_MIN_INTERVAL_S = 1.0
DEFAULT_TIMEOUT_S = 10.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_BACKOFF_BASE_S = 1.0


class FetchError(Exception):
    """네트워크 수집 중 발생하는 일반 오류."""


class HostBlockedError(FetchError):
    """403/429 응답이나 robots.txt 금지로 해당 호스트 요청을 중단해야 할 때 발생한다."""

    def __init__(self, host: str, url: str, reason: str) -> None:
        super().__init__(f"호스트 차단({host}): {reason} ({url})")
        self.host = host
        self.url = url
        self.reason = reason


class HttpStatusError(FetchError):
    """차단 대상이 아닌 비정상 HTTP 상태 코드 응답."""

    def __init__(self, status_code: int, url: str) -> None:
        super().__init__(f"HTTP {status_code}: {url}")
        self.status_code = status_code
        self.url = url


class PoliteClient:
    """주입된 `httpx.Client` 위에서 예의 바른 수집 규칙을 강제한다."""

    def __init__(
        self,
        client: httpx.Client,
        *,
        user_agent: str = USER_AGENT,
        min_interval_s: float = DEFAULT_MIN_INTERVAL_S,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff_base_s: float = DEFAULT_BACKOFF_BASE_S,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = client
        self._user_agent = user_agent
        self._min_interval_s = min_interval_s
        self._timeout_s = timeout_s
        self._max_retries = max_retries
        self._backoff_base_s = backoff_base_s
        self._clock = clock
        self._sleep = sleep

        self._last_request_at: dict[str, float] = {}
        self._robots: dict[str, urllib.robotparser.RobotFileParser] = {}
        self._blocked: dict[str, str] = {}

    @property
    def user_agent(self) -> str:
        return self._user_agent

    def is_blocked(self, host: str) -> bool:
        """해당 호스트가 이번 세션에서 차단 상태인지 알려 준다."""
        return host.lower() in self._blocked

    def block_reason(self, host: str) -> str | None:
        """차단된 호스트의 차단 사유를 돌려준다."""
        return self._blocked.get(host.lower())

    def blocked_hosts(self) -> dict[str, str]:
        """차단된 호스트와 사유 사본을 돌려준다."""
        return dict(self._blocked)

    def _mark_blocked(self, host: str, url: str, reason: str) -> HostBlockedError:
        self._blocked[host] = reason
        return HostBlockedError(host, url, reason)

    def _wait_rate_limit(self, host: str) -> None:
        last = self._last_request_at.get(host)
        if last is not None:
            elapsed = self._clock() - last
            remaining = self._min_interval_s - elapsed
            if remaining > 0:
                self._sleep(remaining)
        self._last_request_at[host] = self._clock()

    def _send_with_retry(self, url: str, host: str) -> httpx.Response:
        headers = {"User-Agent": self._user_agent}
        for attempt in range(self._max_retries + 1):
            self._wait_rate_limit(host)
            try:
                resp = self._client.get(
                    url,
                    headers=headers,
                    timeout=self._timeout_s,
                    follow_redirects=True,
                )
            except httpx.TimeoutException as exc:
                if attempt < self._max_retries:
                    self._sleep(self._backoff_base_s * (2**attempt))
                    continue
                raise FetchError(f"요청 시간 초과: {url}") from exc
            except httpx.RequestError as exc:
                raise FetchError(f"네트워크 오류({url}): {exc}") from exc

            if resp.status_code in (403, 429):
                raise self._mark_blocked(host, url, f"HTTP {resp.status_code}")

            if 500 <= resp.status_code < 600:
                if attempt < self._max_retries:
                    self._sleep(self._backoff_base_s * (2**attempt))
                    continue
                raise HttpStatusError(resp.status_code, url)

            return resp

        raise FetchError(f"요청 실패: {url}")  # pragma: no cover

    def _ensure_robots_allowed(self, parsed: httpx.URL, host: str, url: str) -> None:
        rp = self._robots.get(host)
        if rp is None:
            netloc = parsed.netloc.decode("ascii")
            robots_url = f"{parsed.scheme}://{netloc}/robots.txt"
            resp = self._send_with_retry(robots_url, host)
            rp = urllib.robotparser.RobotFileParser()
            if resp.status_code == 200:
                rp.parse(resp.text.splitlines())
            elif 400 <= resp.status_code < 500:
                # 404 등 robots.txt 부재는 허용으로 본다(403/429는 위에서 이미 차단 처리됨)
                rp.parse([])
            else:
                raise HttpStatusError(resp.status_code, robots_url)
            self._robots[host] = rp

        if not rp.can_fetch(self._user_agent, url):
            raise self._mark_blocked(host, url, "robots.txt disallow")

    def get(self, url: str) -> httpx.Response:
        """robots.txt와 속도 제한·차단 규칙을 확인한 뒤 GET 응답을 돌려준다."""
        parsed = httpx.URL(url)
        host = parsed.host.lower()
        if not host:
            raise FetchError(f"호스트가 없는 URL: {url}")

        if host in self._blocked:
            raise HostBlockedError(host, url, self._blocked[host])

        self._ensure_robots_allowed(parsed, host, url)
        resp = self._send_with_retry(url, host)
        if resp.status_code >= 400:
            raise HttpStatusError(resp.status_code, url)
        return resp
