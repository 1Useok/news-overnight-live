"""주문·체결 원장.

주문의 현재 상태와 그 상태에 이르기까지의 모든 전이를 SQLite 한 파일에 남긴다.
프로세스는 상태를 메모리에 들고 있지 않는다. 중간에 죽어도 같은 명령을 다시 실행하면 원장을 읽어 이어서 진행한다.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from newslive.oms import state_machine
from newslive.oms.types import EventType, OrderEvent, OrderRequest, OrderState, OrderStatus, OrderType, Side

_SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    client_order_id TEXT PRIMARY KEY, day TEXT NOT NULL, code TEXT NOT NULL, side TEXT NOT NULL,
    qty INTEGER NOT NULL, order_type TEXT NOT NULL, limit_price INTEGER, exchange TEXT NOT NULL,
    state TEXT NOT NULL, filled_qty INTEGER NOT NULL DEFAULT 0, canceled_qty INTEGER NOT NULL DEFAULT 0,
    fill_value REAL NOT NULL DEFAULT 0, broker_order_id TEXT NOT NULL DEFAULT '', broker_org_no TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS transitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, client_order_id TEXT NOT NULL, ts TEXT NOT NULL, event TEXT NOT NULL,
    qty INTEGER NOT NULL, price REAL NOT NULL, from_state TEXT NOT NULL, to_state TEXT NOT NULL, note TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS fills (
    exec_id TEXT PRIMARY KEY, client_order_id TEXT NOT NULL, ts TEXT NOT NULL, qty INTEGER NOT NULL, price REAL NOT NULL);
CREATE TABLE IF NOT EXISTS stream (
    id INTEGER PRIMARY KEY AUTOINCREMENT, exec_id TEXT NOT NULL, client_order_id TEXT NOT NULL, ts TEXT NOT NULL,
    event TEXT NOT NULL, qty INTEGER NOT NULL, applied INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS stream_exec ON stream(exec_id);
CREATE INDEX IF NOT EXISTS orders_day ON orders(day);
CREATE INDEX IF NOT EXISTS orders_broker ON orders(broker_order_id);
"""


@dataclass(frozen=True)
class OrderRecord:
    client_order_id: str
    day: date
    code: str
    side: Side
    qty: int
    order_type: OrderType
    limit_price: int | None
    exchange: str
    state: OrderState
    filled_qty: int
    canceled_qty: int
    fill_value: float
    broker_order_id: str
    broker_org_no: str

    @property
    def status(self) -> OrderStatus:
        return OrderStatus(self.state, self.qty, self.filled_qty, self.canceled_qty)

    @property
    def leaves(self) -> int:
        return self.status.leaves

    @property
    def avg_price(self) -> float | None:
        return self.fill_value / self.filled_qty if self.filled_qty else None

    @property
    def request(self) -> OrderRequest:
        return OrderRequest(self.client_order_id, self.code, self.side, self.qty, self.order_type, self.limit_price, self.exchange)


class Ledger:
    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), isolation_level=None)   # 문장마다 바로 디스크에 쓴다
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        self._db.close()

    # ---- 읽기 ----
    @staticmethod
    def _record(row: sqlite3.Row) -> OrderRecord:
        return OrderRecord(
            row["client_order_id"], date.fromisoformat(row["day"]), row["code"], Side(row["side"]), row["qty"],
            OrderType(row["order_type"]), row["limit_price"], row["exchange"], OrderState(row["state"]),
            row["filled_qty"], row["canceled_qty"], row["fill_value"], row["broker_order_id"], row["broker_org_no"])

    def get(self, client_order_id: str) -> OrderRecord | None:
        row = self._db.execute("SELECT * FROM orders WHERE client_order_id = ?", (client_order_id,)).fetchone()
        return self._record(row) if row else None

    def by_broker_id(self, broker_order_id: str, day: date) -> OrderRecord | None:
        """브로커 주문번호는 거래일마다 새로 매겨지므로 날짜와 함께 찾는다. 앞자리 0의 유무는 무시한다."""
        key = broker_order_id.strip().lstrip("0")
        if not key:
            return None
        for row in self._db.execute("SELECT * FROM orders WHERE day = ? AND broker_order_id != ''", (day.isoformat(),)):
            if row["broker_order_id"].strip().lstrip("0") == key:
                return self._record(row)
        return None

    def orders(self, day: date) -> list[OrderRecord]:
        rows = self._db.execute("SELECT * FROM orders WHERE day = ? ORDER BY created_at, client_order_id", (day.isoformat(),))
        return [self._record(r) for r in rows]

    def last_buy(self, code: str, before: date) -> OrderRecord | None:
        """`before` 이전에 체결된 가장 최근 매수 주문. 매도 결과를 어느 날의 매수와 짝지을지 찾는 데 쓴다."""
        row = self._db.execute(
            "SELECT * FROM orders WHERE code = ? AND side = 'BUY' AND filled_qty > 0 AND day < ? ORDER BY day DESC LIMIT 1",
            (code, before.isoformat())).fetchone()
        return self._record(row) if row else None

    def transitions(self, client_order_id: str) -> list[dict]:
        rows = self._db.execute("SELECT * FROM transitions WHERE client_order_id = ? ORDER BY id", (client_order_id,))
        return [dict(r) for r in rows]

    def codes_since(self, since: date) -> set[str]:
        """`since` 이후에 주문을 낸 종목. 계좌에서 이 전략의 것으로 볼 보유분의 범위를 정하는 데 쓴다."""
        rows = self._db.execute("SELECT DISTINCT code FROM orders WHERE day >= ?", (since.isoformat(),))
        return {r["code"] for r in rows}

    def on_offer(self, code: str, day: date) -> int:
        """그날 이미 내놓은 매도 주문의 남은 수량. 보냈는지조차 모르는 주문도 내놓은 것으로 친다."""
        row = self._db.execute(
            "SELECT COALESCE(SUM(qty - filled_qty - canceled_qty), 0) AS n FROM orders WHERE code = ? AND day = ? AND side = 'SELL'"
            " AND state IN ('SENT', 'UNKNOWN', 'ACCEPTED', 'PARTIAL')", (code, day.isoformat())).fetchone()
        return row["n"]

    def positions(self) -> dict[str, int]:
        """이 전략이 체결시킨 수량의 누적(매수 - 매도). 계좌의 다른 보유분은 포함하지 않는다."""
        rows = self._db.execute(
            "SELECT code, SUM(CASE side WHEN 'BUY' THEN filled_qty ELSE -filled_qty END) AS net FROM orders GROUP BY code")
        return {r["code"]: r["net"] for r in rows if r["net"]}

    def cumulative_pnl(self, buy_fee: float, sell_fee: float) -> float:
        """수수료·세금을 뺀 누적 손익(원). 아직 팔지 않은 보유분은 산 값으로 친다."""
        pnl = 0.0
        rows = self._db.execute("SELECT code, side, filled_qty, fill_value FROM orders WHERE filled_qty > 0 ORDER BY created_at")
        held: dict[str, tuple[int, float]] = {}
        for r in rows:
            qty, value = r["filled_qty"], r["fill_value"]
            if r["side"] == "BUY":
                pnl -= value * (1 + buy_fee)
                q, v = held.get(r["code"], (0, 0.0))
                held[r["code"]] = (q + qty, v + value * (1 + buy_fee))
            else:
                pnl += value * (1 - sell_fee)
                q, v = held.get(r["code"], (0, 0.0))
                left = max(q - qty, 0)
                held[r["code"]] = (left, v * left / q if q else 0.0)
        return pnl + sum(v for _, v in held.values())

    # ---- 쓰기 ----
    def _write(self):
        """쓰기 트랜잭션. 읽고 판단하고 쓰는 과정을 한 덩어리로 묶어, 두 프로세스가 같은 주문을 동시에 바꾸지 못하게 한다."""
        return _Tx(self._db)

    def intent(self, req: OrderRequest, day: date, now: datetime) -> OrderRecord:
        """주문 의도를 기록한다. 같은 식별자가 이미 있으면 새로 만들지 않고 있는 것을 돌려준다."""
        ts = now.isoformat()
        with self._write():
            if self.get(req.client_order_id) is None:
                self._db.execute(
                    "INSERT INTO orders (client_order_id, day, code, side, qty, order_type, limit_price, exchange, state, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (req.client_order_id, day.isoformat(), req.code, req.side.value, req.qty, req.order_type.value, req.limit_price,
                     req.exchange, OrderState.INTENT.value, ts, ts))
                self._log(req.client_order_id, ts, "INTENT", req.qty, float(req.limit_price or 0), "", OrderState.INTENT.value, "")
        return self.get(req.client_order_id)

    def transition(self, client_order_id: str, event: OrderEvent, now: datetime, *, price: float = 0.0, exec_id: str = "",
                   broker_order_id: str = "", broker_org_no: str = "", note: str = "") -> OrderRecord:
        """상태 기계에 이벤트를 넣고 결과를 기록한다. 허용되지 않는 전이면 예외가 나고 원장은 바뀌지 않는다."""
        ts = now.isoformat()
        with self._write():
            rec = self.get(client_order_id)
            if rec is None:
                raise KeyError(client_order_id)
            if exec_id and self._seen(exec_id):
                return rec   # 같은 기록을 두 번 넣지 않는다
            self._apply(rec, event, ts, price, exec_id, broker_order_id, broker_org_no, note)
        return self.get(client_order_id)

    def report(self, client_order_id: str, event: OrderEvent, now: datetime, *, price: float = 0.0, exec_id: str = "") -> OrderRecord:
        """실시간 통보로 온 체결·취소를 반영한다.

        같은 체결을 통보와 조회가 따로 알려 준다. 어느 쪽이 먼저 올지는 정해져 있지 않다.
        그래서 통보로 받은 누적 수량이 원장의 누적 수량(조회로 채운 것 포함)을 넘는 만큼만 새로 반영한다.
        조회가 먼저 채운 체결의 통보가 뒤늦게 와도 두 번 세지 않는다.
        """
        ts, kind = now.isoformat(), event.type
        if kind not in (EventType.FILL, EventType.CANCEL_CONFIRMED):
            raise ValueError(kind)
        with self._write():
            rec = self.get(client_order_id)
            if rec is None:
                raise KeyError(client_order_id)
            if exec_id and self._seen(exec_id):
                return rec   # 같은 통보가 두 번 온 경우
            streamed = self._db.execute("SELECT COALESCE(SUM(qty), 0) AS n FROM stream WHERE client_order_id = ? AND event = ?",
                                        (client_order_id, kind.value)).fetchone()["n"]
            known = rec.filled_qty if kind is EventType.FILL else rec.canceled_qty
            fresh = max(streamed + event.qty - known, 0)
            if fresh:
                self._apply(rec, OrderEvent(kind, fresh), ts, price, exec_id, "", "",
                            "" if fresh == event.qty else f"통보 {event.qty}주 중 {event.qty - fresh}주는 이미 반영돼 있었다")
            else:
                self._log(client_order_id, ts, kind.value, 0, price, rec.state.value, rec.state.value, f"통보 {event.qty}주는 이미 반영돼 있었다")
            self._db.execute("INSERT INTO stream (exec_id, client_order_id, ts, event, qty, applied) VALUES (?, ?, ?, ?, ?, ?)",
                             (exec_id, client_order_id, ts, kind.value, event.qty, fresh))
        return self.get(client_order_id)

    def _apply(self, rec: OrderRecord, event: OrderEvent, ts: str, price: float, exec_id: str, broker_order_id: str,
               broker_org_no: str, note: str) -> None:
        new = state_machine.apply(rec.status, event)
        fill_value = rec.fill_value + (price * event.qty if event.type is EventType.FILL else 0.0)
        self._db.execute(
            "UPDATE orders SET state = ?, filled_qty = ?, canceled_qty = ?, fill_value = ?, updated_at = ?,"
            " broker_order_id = CASE WHEN ? != '' THEN ? ELSE broker_order_id END,"
            " broker_org_no = CASE WHEN ? != '' THEN ? ELSE broker_org_no END WHERE client_order_id = ?",
            (new.state.value, new.filled_qty, new.canceled_qty, fill_value, ts, broker_order_id, broker_order_id,
             broker_org_no, broker_org_no, rec.client_order_id))
        if event.type is EventType.FILL:
            key = exec_id or f"{rec.client_order_id}:{new.filled_qty}"
            self._db.execute("INSERT INTO fills VALUES (?, ?, ?, ?, ?)", (key, rec.client_order_id, ts, event.qty, price))
        self._log(rec.client_order_id, ts, event.type.value, event.qty, price, rec.state.value, new.state.value, note)

    def _seen(self, exec_id: str) -> bool:
        return any(self._db.execute(f"SELECT 1 FROM {table} WHERE exec_id = ?", (exec_id,)).fetchone() for table in ("fills", "stream"))

    def _log(self, cid: str, ts: str, event: str, qty: int, price: float, from_state: str, to_state: str, note: str) -> None:
        self._db.execute(
            "INSERT INTO transitions (client_order_id, ts, event, qty, price, from_state, to_state, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (cid, ts, event, qty, price, from_state, to_state, note))


class _Tx:
    """`BEGIN IMMEDIATE` ~ `COMMIT`. 시작할 때 쓰기 잠금을 잡으므로 다른 프로세스는 이 묶음이 끝난 뒤의 상태를 읽는다."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db

    def __enter__(self) -> None:
        self._db.execute("BEGIN IMMEDIATE")

    def __exit__(self, exc_type, exc, tb) -> None:
        self._db.execute("ROLLBACK" if exc_type else "COMMIT")
