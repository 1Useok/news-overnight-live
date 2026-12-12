"""같은 원장을 쓰는 실행이 동시에 둘 뜨지 않게 하는 잠금.

운영체제가 파일에 거는 잠금을 쓴다. 프로세스가 어떻게 죽든 잠금은 저절로 풀리므로, 죽은 뒤 다시 실행하는 것을 막지 않는다.
(파일이 있는지로 판단하는 잠금은 비정상 종료 뒤에 파일이 남아 재실행을 막는다.)
"""
from __future__ import annotations

import os
from pathlib import Path


class ProcessLock:
    def __init__(self, path: Path) -> None:
        self._path, self._fh = path, None

    def acquire(self) -> bool:
        """잡았으면 True. 다른 프로세스가 잡고 있으면 기다리지 않고 False."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self._path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        self._fh.close()
        self._fh = None

    def __enter__(self) -> "ProcessLock":
        if not self.acquire():
            raise RuntimeError(f"다른 실행이 진행 중이다: {self._path.name}")
        return self

    def __exit__(self, *exc) -> None:
        self.release()
