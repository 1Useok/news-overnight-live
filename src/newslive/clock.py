"""시각. 실행 순서 코드는 시스템 시계를 직접 읽지 않고 `Clock`을 받는다.

시험에서는 `FakeClock`을 넣어 15:00부터 15:31까지의 하루 순서를 즉시 돌려 볼 수 있다.
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta, timezone
from typing import Protocol

KST = timezone(timedelta(hours=9))


def at(day: date, hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime.combine(day, time(hh, mm, ss), tzinfo=KST)


class Clock(Protocol):
    def now(self) -> datetime: ...

    async def sleep_until(self, when: datetime) -> None: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(KST)

    async def sleep_until(self, when: datetime) -> None:
        # 한 번에 길게 자지 않는다. PC가 절전에서 깨어난 뒤에도 목표 시각을 다시 확인하게 된다
        while (remaining := (when - self.now()).total_seconds()) > 0:
            await asyncio.sleep(min(remaining, 5.0))


class FakeClock:
    def __init__(self, start: datetime) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def set(self, when: datetime) -> None:
        self._now = when

    async def sleep_until(self, when: datetime) -> None:
        if when > self._now:
            self._now = when
        await asyncio.sleep(0)
