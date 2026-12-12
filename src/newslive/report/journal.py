"""날짜별 공개 기록.

하루에 파일 두 개를 남긴다.
- `decision.json`: 15:19의 후보·판정·주문 계획. 주문을 내기 전에 쓰고 커밋한다.
- `result.json`: 주문·체결·대조 결과와 그날의 지표. 종가 실행이 쓰고 다음 날 시가 실행이 매도 결과를 덧붙인다.

결정 기록에는 직전 거래일 결정 기록의 해시가 들어간다. 지난 기록을 나중에 고치면 그 뒤의 해시가 모두 맞지 않게 된다.
기사 제목·본문은 싣지 않는다.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import os
import subprocess
from dataclasses import asdict, is_dataclass
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)
INDEX_FIELDS = ["date", "mode", "articles", "firms_scored", "picks", "no_trade_reason", "buy_orders", "buy_filled",
                "buy_value", "sell_value", "pnl_net", "paper_ret_bp", "decision_hash"]


def _plain(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return _plain(asdict(value))
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain(v) for v in value]
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, float) and value != value:
        return None
    if isinstance(value, Path):
        return value.name
    return value


def write_atomic(path: Path, text: str) -> None:
    """임시 파일에 다 쓴 뒤 이름을 바꾼다. 쓰다가 죽어도 반쯤 쓰인 파일이 남지 않는다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="")
    os.replace(tmp, path)


def _digest(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


class Journal:
    def __init__(self, directory: Path) -> None:
        self.dir = directory

    def _day_dir(self, day: date) -> Path:
        return self.dir / day.isoformat()

    def previous_hash(self, day: date) -> str:
        prev = self.latest_before(day)
        return "" if prev is None else self.read(prev, "decision")["hash"]

    def latest_before(self, day: date) -> date | None:
        earlier = sorted(p.parent.name for p in self.dir.glob("*/decision.json") if p.parent.name < day.isoformat())
        return date.fromisoformat(earlier[-1]) if earlier else None

    def write_decision(self, day: date, payload: dict) -> dict:
        """이미 있으면 덮어쓰지 않는다. 그날의 결정은 한 번만 내려진다."""
        path = self._day_dir(day) / "decision.json"
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        body = {"date": day.isoformat(), **_plain(payload), "prev_hash": self.previous_hash(day)}
        body["hash"] = _digest(body)
        write_atomic(path, json.dumps(body, ensure_ascii=False, indent=2))
        return body

    def read(self, day: date, name: str) -> dict | None:
        path = self._day_dir(day) / f"{name}.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def write_result(self, day: date, payload: dict) -> dict:
        """같은 날의 기존 결과에 덧붙인다(시가 실행이 전일 결과에 매도 내용을 더할 때 쓴다)."""
        merged = {**(self.read(day, "result") or {"date": day.isoformat()}), **_plain(payload)}
        write_atomic(self._day_dir(day) / "result.json", json.dumps(merged, ensure_ascii=False, indent=2))
        return merged

    def verify_chain(self) -> list[str]:
        """해시가 맞지 않는 날짜 목록. 비어 있으면 결정 기록이 고쳐지지 않았다.

        사슬이 지키는 것은 결정 기록(`decision.json`)이다. 폴더 이름과 기록 안의 날짜가 다르거나 파일을 읽을 수 없어도 불일치로 본다.
        결과 기록(`result.json`)은 다음 날 매도 내용이 덧붙는 파일이라 사슬에 넣지 않았고, 커밋 이력으로 변경을 추적한다.
        맨 마지막 날의 기록을 통째로 지우는 것은 사슬만으로는 알 수 없다(이것도 커밋 이력에 남는다).
        """
        broken, prev = [], ""
        for path in sorted(self.dir.glob("*/decision.json")):
            try:
                body = json.loads(path.read_text(encoding="utf-8"))
                claimed = body.pop("hash")
            except (ValueError, KeyError, AttributeError, TypeError, OSError):
                broken.append(path.parent.name)
                continue
            if body.get("prev_hash", "") != prev or _digest(body) != claimed or body.get("date") != path.parent.name:
                broken.append(path.parent.name)
            prev = claimed
        return broken

    def rebuild_index(self) -> Path:
        """날짜별 기록을 한 줄씩 모은 표. 누적 지표와 그래프는 이 표에서 만든다."""
        rows = []
        for path in sorted(self.dir.glob("*/decision.json")):
            d = json.loads(path.read_text(encoding="utf-8"))
            r = self.read(date.fromisoformat(path.parent.name), "result") or {}
            buys = r.get("buys", [])
            rows.append({
                "date": d["date"], "mode": d.get("mode", ""), "articles": d.get("collection", {}).get("articles", ""),
                "firms_scored": d.get("firms_scored", ""), "picks": " ".join(p["code"] for p in d.get("plans", [])),
                "no_trade_reason": "; ".join(d.get("no_trade_reasons", [])), "buy_orders": len(buys),
                "buy_filled": sum(1 for b in buys if b.get("filled_qty")), "buy_value": r.get("buy_value", ""),
                "sell_value": r.get("sell_value", ""), "pnl_net": r.get("pnl_net", ""), "paper_ret_bp": r.get("paper_ret_bp", ""),
                "decision_hash": d["hash"][:12],
            })
        out = self.dir / "index.csv"
        buffer = io.StringIO(newline="")
        writer = csv.DictWriter(buffer, fieldnames=INDEX_FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
        write_atomic(out, buffer.getvalue())
        return out


def git_commit(root: Path, paths: list[Path], message: str, *, push: bool) -> bool:
    """기록을 커밋한다. 실패해도 매매 순서를 멈추지 않는다(기록은 파일로 이미 남아 있다)."""
    if not paths:
        return True   # 경로 없이 커밋하면 이 기록과 무관한 변경까지 들어간다
    try:
        rel = [str(p.relative_to(root)) for p in paths]
        subprocess.run(["git", "add", "--", *rel], cwd=root, check=True, capture_output=True, timeout=10)
        staged = subprocess.run(["git", "diff", "--cached", "--quiet", "--", *rel], cwd=root, timeout=10)
        if staged.returncode != 0:
            subprocess.run(["git", "commit", "-m", message, "--", *rel], cwd=root, check=True, capture_output=True, timeout=10)
        if push:
            subprocess.run(["git", "push"], cwd=root, check=True, capture_output=True, timeout=30)
        return True
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        detail = getattr(exc, "stderr", b"") or b""
        log.warning("기록 커밋 실패: %s %s", exc, detail.decode("utf-8", "replace").strip()[:300])
        return False
