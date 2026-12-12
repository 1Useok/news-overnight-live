# 명세: 선정, 수량, 주문 상태

돈이 직접 걸리는 세 가지 계산의 규칙이다. 구현(`src/newslive/signal`, `src/newslive/oms/state_machine.py`)과
대조용 독립 구현(`tests/oracle/reference.py`)은 이 문서만 보고 따로 작성했고, 무작위 입력에서 두 구현의 출력이 같은지 시험한다.

타입은 `newslive.signal.types`와 `newslive.oms.types`에 있다.

## 1. 선정

```python
select(firm_days: Sequence[FirmDay], quotes: Mapping[str, QuoteSnapshot], market: MarketSnapshot,
       decided_at: datetime, params: SelectionParams = SelectionParams()) -> list[Decision]
```

전제: `firm_days`의 종목코드는 서로 다르다. 시각은 모두 시간대가 있다.

종목마다 아래 순서로 검사해 처음 걸린 사유를 붙인다. 걸리면 그 종목은 탈락이다.

| 순서 | 조건 | 사유 | `ret` |
|---|---|---|---|
| 1 | `score`가 None이거나 NaN | `NO_SCORE` | 2~3번을 통과할 때만 값, 아니면 None |
| 2 | `quotes`에 종목이 없음 | `NO_QUOTE` | None |
| 3 | `last <= 0` 또는 `base <= 0` | `BAD_QUOTE` | None |
| 4 | `(decided_at - quote.ts).total_seconds() > quote_max_age_s` | `STALE_QUOTE` | 값 |
| 5 | `halted` | `HALTED` | 값 |
| 6 | `flagged` | `FLAGGED` | 값 |
| 7 | `ret >= limit_up_r` 또는 `last >= upper_limit` | `LIMIT_UP` | 값 |
| 8 | `not (r_min <= ret <= r_max)` | `RET_OUT_OF_BAND` | 값 |
| 9 | 내린 날이고 `mcap_prev`가 None이 아니며 `mcap_prev >= big_cap` | `BIG_CAP_DOWN_DAY` | 값 |

- `ret = last / base - 1.0` (배정밀도 실수 그대로, 반올림하지 않는다).
- 1번 사유인 종목의 `ret`: 시세가 있고 `last > 0`이고 `base > 0`이면 값을 넣고, 아니면 None.
- 내린 날: `market.kospi_last < market.kospi_prev_close`. 같으면 내린 날이 아니다.
- `mcap_prev`가 None이면 9번에 걸리지 않는다(백테스트에서 시가총액 결측을 큰 종목으로 보지 않은 것과 같다).

탈락하지 않은 종목을 `score` 내림차순, `n_articles` 내림차순, `code` 오름차순으로 정렬해 1부터 순위를 매긴다.
순위가 `top_n` 이하면 `SELECTED`, 넘으면 `RANK_CUTOFF`이고 둘 다 `rank`를 가진다. 탈락 종목의 `rank`는 None이다.

반환 순서: 순위가 있는 종목을 순위 순으로, 이어서 탈락 종목을 `code` 오름차순으로. 입력 종목마다 정확히 하나의 `Decision`이 나온다.

## 2. 수량

호가 단위(2023-01-25 이후 유가증권·코스닥 공통):

| 가격 | 호가 단위 |
|---|---|
| 2,000 미만 | 1 |
| 2,000 이상 5,000 미만 | 5 |
| 5,000 이상 20,000 미만 | 10 |
| 20,000 이상 50,000 미만 | 50 |
| 50,000 이상 200,000 미만 | 100 |
| 200,000 이상 500,000 미만 | 500 |
| 500,000 이상 | 1,000 |

```python
tick_size(price: float) -> int
ceil_to_tick(price: float) -> int        # t = tick_size(price); math.ceil(price / t - 1e-9) * t
limit_price(last: float, upper_limit: float, buffer: float) -> int
    # min(int(upper_limit), ceil_to_tick(last * (1.0 + buffer)))
plan_order(code: str, last: float, upper_limit: float, params: SizingParams = SizingParams()) -> OrderPlan | None
    # slot = params.capital / params.slots
    # lp = limit_price(last, upper_limit, params.limit_buffer)
    # qty = math.floor(slot / lp)
    # lp <= 0 이거나 qty < 1 이면 None
cap_quantity(qty: int, expected_auction_qty: int | None, cap: float) -> int
    # expected_auction_qty가 None이면 qty 그대로
    # 아니면 min(qty, math.floor(cap * expected_auction_qty + 1e-9))
```

- 칸 금액은 선정된 종목 수와 무관하게 `capital / slots`다. 종목이 3개보다 적어도 한 칸의 크기는 같다.
- 수량을 한도 가격으로 나눠 구하는 이유: 지정가 주문의 증거금은 한도 가격으로 잡히므로, 세 주문의 증거금 합이 자본을 넘지 않게 하기 위해서다.

## 3. 주문 상태

```python
apply(status: OrderStatus, event: OrderEvent) -> OrderStatus
```

`leaves = qty - filled_qty - canceled_qty`. 표에 없는 조합은 `InvalidTransition`을 던진다. 종료 상태(`BLOCKED`, `FILLED`, `REJECTED`, `CANCELED`)에서는 모든 이벤트가 `InvalidTransition`이다.

| 현재 | 이벤트 | 결과 |
|---|---|---|
| INTENT | SEND | SENT |
| INTENT | BLOCK | BLOCKED |
| SENT | ACK_ACCEPT | ACCEPTED |
| SENT | ACK_REJECT | REJECTED |
| SENT | TIMEOUT | UNKNOWN |
| SENT | FOUND | ACCEPTED |
| UNKNOWN | FOUND | ACCEPTED |
| UNKNOWN | ACK_ACCEPT | ACCEPTED |
| UNKNOWN | ACK_REJECT | REJECTED |
| UNKNOWN | NOT_FOUND | INTENT |
| ACCEPTED, PARTIAL | ACK_ACCEPT | 변화 없음(중복 접수 통보) |
| ACCEPTED, PARTIAL | FOUND | 변화 없음 |
| SENT, UNKNOWN, ACCEPTED, PARTIAL | FILL(q) | `filled_qty += q`. 남은 수량이 0이면 FILLED, 아니면 PARTIAL |
| ACCEPTED, PARTIAL | CANCEL_CONFIRMED(q) | `canceled_qty += q`. 남은 수량이 0이면 CANCELED, 아니면 상태 유지 |
| ACCEPTED, PARTIAL | EXPIRE | `canceled_qty += leaves`, CANCELED |

- FILL과 CANCEL_CONFIRMED는 `1 <= q <= leaves`여야 한다. 아니면 `InvalidTransition`.
- SENT나 UNKNOWN에서 FILL을 받는 이유: 체결 통보가 주문 응답보다 먼저 올 수 있다.
- 일부 체결 뒤 남은 수량이 취소되면 `filled_qty > 0`인 CANCELED가 된다.
- `qty`는 바뀌지 않는다. 참여 상한으로 수량을 줄이는 것은 부분 취소(CANCEL_CONFIRMED)로 표현한다.
- 같은 체결 보고나 취소 보고가 두 번 오는 경우는 상태 기계 밖(원장의 `exec_id` 중복 검사)에서 걸러 낸다.
- 같은 체결을 통보와 조회가 따로 알려 주는 경우도 상태 기계 밖에서 다룬다. 원장은 통보로 받은 누적 수량이 이미 반영된 누적 수량을 넘는 만큼만 FILL·CANCEL_CONFIRMED 이벤트로 만들어 넣는다.
