"""설정과 잠금: 실수로 실전 주문이 열리거나 두 실행이 같은 원장을 동시에 쓰는 일을 막는 장치."""
from __future__ import annotations

import pytest

from newslive import config
from newslive.lock import ProcessLock
from newslive.oms.risk import KillSwitch
from newslive.report.journal import git_commit


def write(tmp_path, text):
    path = tmp_path / "local.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_quoted_false_does_not_open_live_trading(tmp_path):
    # bool("false")는 True다. 따옴표가 붙은 값은 받지 않는다
    for line in ('allow_live: "false"', "git_push: 'no'", "allow_live: 0"):
        with pytest.raises(ValueError):
            config.load(write(tmp_path, f"mode: sim\n{line}\n"))
    assert config.load(write(tmp_path, "mode: sim\nallow_live: false\n")).allow_live is False


def test_unknown_or_inconsistent_settings_are_refused(tmp_path):
    with pytest.raises(ValueError):
        config.load(write(tmp_path, "mode: sim\nalow_live: true\n"))             # 오타
    with pytest.raises(ValueError):
        config.load(write(tmp_path, "mode: sim\nselection:\n  top_n: 5\n"))      # 하루 매수 한도(3)보다 많이 고를 수 없다
    assert config.load(write(tmp_path, "mode: sim\nselection:\n  big_cap: 1.0e12\n")).selection.big_cap == 1e12


def test_only_one_run_holds_the_lock(tmp_path):
    first, second = ProcessLock(tmp_path / "trade.lock"), ProcessLock(tmp_path / "trade.lock")
    assert first.acquire() and not second.acquire()
    first.release()
    assert second.acquire()
    second.release()


def test_unreadable_kill_record_counts_as_on(tmp_path):
    from datetime import datetime
    kill = KillSwitch(tmp_path / "KILL", tmp_path / "kill.json")
    assert kill.reason() is None
    kill.activate("대조 불일치", datetime(2026, 12, 14, 15, 31))
    assert kill.reason() == "대조 불일치"
    (tmp_path / "kill.json").write_text("{", encoding="utf-8")
    assert kill.reason() is not None


def test_commit_without_paths_does_nothing(tmp_path):
    assert git_commit(tmp_path, [], "journal", push=True) is True   # 경로가 없으면 git을 부르지 않는다(폴더가 저장소가 아니어도 성공)


def test_commit_takes_only_the_named_files(tmp_path):
    import subprocess

    def git(*args):
        return subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True).stdout

    git("init", "-q")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "test")
    git("config", "commit.gpgsign", "false")
    (tmp_path / "base.txt").write_text("0", encoding="utf-8")
    git("add", "base.txt")
    git("commit", "-q", "-m", "base")
    (tmp_path / "record.json").write_text("{}", encoding="utf-8")
    (tmp_path / "unrelated.py").write_text("x = 1", encoding="utf-8")
    git("add", "unrelated.py")   # 작업 중이던 다른 변경이 이미 올려져 있다
    assert git_commit(tmp_path, [tmp_path / "record.json"], "journal", push=False) is True
    assert git("show", "--name-only", "--format=", "HEAD").split() == ["record.json"]
    assert "unrelated.py" in git("status", "--short")


def test_a_second_run_exits_without_touching_the_ledger(tmp_path):
    import asyncio
    from dataclasses import replace

    from newslive import cli
    settings = replace(config.Settings(), root=tmp_path, mode="sim")
    lock = ProcessLock(settings.state_dir / "sim" / "trade.lock")
    assert lock.acquire()
    try:
        assert asyncio.run(cli._open(settings, False)) == cli.EXIT_BUSY
        assert asyncio.run(cli._close(settings, False)) == cli.EXIT_BUSY
        assert not (settings.state_dir / "sim" / "ledger.db").exists()
    finally:
        lock.release()
