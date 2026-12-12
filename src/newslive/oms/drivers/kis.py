"""한국투자증권(KIS) 국내주식 주문 실행 드라이버(`Driver` 구현).

실전 계좌(`env == "real"`)는 실수로 주문이 나가는 것을 막기 위해 `allow_live=True`를
명시하지 않으면 생성 단계에서 거부한다. 주문 POST(`order-cash`, `order-rvsecncl`)는
이중 주문을 막기 위해 어떤 오류에서도 자동 재시도하지 않는다.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import replace
from datetime import date
from typing import Any

import httpx

from newslive.market.kis_auth import Credentials, KisAuthError
from newslive.market.kis_rest import KisApiError, KisRest, KisTimeout
from newslive.market.kis_ws import (
    TR_EXECUTION_NOTICE_DEMO,
    TR_EXECUTION_NOTICE_REAL,
    KisWebSocket,
)
from newslive.oms.drivers.base import ReportHandler
from newslive.oms.types import (
    BrokerOrder,
    OrderRequest,
    OrderType,
    PlaceResult,
    PlaceStatus,
    Side,
)

logger = logging.getLogger(__name__)

# 공식 예제 저장소(koreainvestment/open-trading-api) 기준 경로와 환경별 TR ID
ORDER_CASH_PATH = "/uapi/domestic-stock/v1/trading/order-cash"
ORDER_RVSECNCL_PATH = "/uapi/domestic-stock/v1/trading/order-rvsecncl"
INQUIRE_DAILY_CCLD_PATH = "/uapi/domestic-stock/v1/trading/inquire-daily-ccld"
INQUIRE_BALANCE_PATH = "/uapi/domestic-stock/v1/trading/inquire-balance"

_ORDER_CASH_TR_IDS: dict[tuple[str, Side], str] = {
    ("real", Side.BUY): "TTTC0012U",
    ("real", Side.SELL): "TTTC0011U",
    ("demo", Side.BUY): "VTTC0012U",
    ("demo", Side.SELL): "VTTC0011U",
}
_CANCEL_TR_IDS: dict[str, str] = {
    "real": "TTTC0013U",
    "demo": "VTTC0013U",
}
_DAILY_CCLD_TR_IDS: dict[str, str] = {
    "real": "TTTC0081R",
    "demo": "VTTC0081R",
}
_BALANCE_TR_IDS: dict[str, str] = {
    "real": "TTTC8434R",
    "demo": "VTTC8434R",
}
_NOTICE_TR_IDS: dict[str, str] = {
    "real": TR_EXECUTION_NOTICE_REAL,
    "demo": TR_EXECUTION_NOTICE_DEMO,
}

_MAX_PAGES = 20


def _parse_account(account: str) -> tuple[str, str]:
    """'12345678-01' 형식 계좌번호를 (CANO, ACNT_PRDT_CD)로 분리한다."""
    parts = account.strip().split("-")
    if len(parts) != 2 or len(parts[0]) != 8 or len(parts[1]) != 2:
        raise ValueError(f"계좌번호 형식이 올바르지 않습니다('XXXXXXXX-XX' 필요): {account!r}")
    if not (parts[0].isdigit() and parts[1].isdigit()):
        raise ValueError(f"계좌번호는 숫자여야 합니다: {account!r}")
    return parts[0], parts[1]


def _to_int(value: Any) -> int:
    text = str(value or "").strip().replace(",", "")
    if not text:
        return 0
    return int(float(text))


def _to_float(value: Any) -> float:
    text = str(value or "").strip().replace(",", "")
    if not text:
        return 0.0
    return float(text)


def _order_key(value: Any) -> str:
    return str(value or "").strip().lstrip("0")


# 접속 단계의 오류: 유효하지 않은 토큰, 만료된 토큰, 초당 호출 수 초과
_NOT_PROCESSED = frozenset({"EGW00121", "EGW00123", "EGW00201"})


def _parse_broker_order(row: Mapping[str, Any]) -> BrokerOrder | None:
    """inquire-daily-ccld output1 행 1건을 BrokerOrder로 바꾼다."""
    odno = str(row.get("odno") or "").strip()
    code = str(row.get("pdno") or "").strip()
    side_raw = str(row.get("sll_buy_dvsn_cd") or "").strip()
    if not odno or not code:
        return None
    if side_raw == "02":
        side = Side.BUY
    elif side_raw == "01":
        side = Side.SELL
    else:
        return None

    qty = _to_int(row.get("ord_qty"))
    filled_qty = _to_int(row.get("tot_ccld_qty"))
    avg_price = _to_float(row.get("avg_prvs"))
    # 취소 확인 수량과 거부 수량은 더는 체결될 수 없는 수량이다.
    # 취소 여부만 'Y'이고 수량이 비어 있으면 남은 수량이 모두 취소된 것으로 본다
    canceled_qty = _to_int(row.get("cnc_cfrm_qty")) + _to_int(row.get("rjct_qty"))
    if canceled_qty == 0 and str(row.get("cncl_yn") or "").strip().upper() == "Y":
        canceled_qty = max(qty - filled_qty, 0)

    return BrokerOrder(
        broker_order_id=odno,
        code=code,
        side=side,
        qty=qty,
        filled_qty=filled_qty,
        avg_price=avg_price,
        canceled_qty=min(canceled_qty, max(qty - filled_qty, 0)),
        org_no=str(row.get("ord_gno_brno") or "").strip(),
    )


def _fold_cancel_orders(rows: list[Mapping[str, Any]]) -> list[BrokerOrder]:
    """취소 주문은 새 주문번호를 받고 원주문번호(orgn_odno)를 달고 조회된다. 이런 행은 독립된 주문이 아니다.

    목록에서 빼고, 그 취소 확인 수량을 원주문의 취소 수량에 반영한다(원주문 행에 이미 적혀 있으면 큰 쪽을 쓴다).
    확인 수량이 비어 있는 취소 행은 반영하지 않는다. 취소를 덜 세면 장이 끝난 뒤의 소멸 처리에서 정리되지만,
    확인되지 않은 취소를 세면 살아 있는 주문을 죽은 것으로 적게 된다.
    """
    parents: dict[str, BrokerOrder] = {}
    child_cancels: dict[str, int] = {}
    for row in rows:
        origin = _order_key(row.get("orgn_odno"))
        # 체결이 붙은 행은 취소 주문이 아니다(정정 주문 등). 독립된 주문으로 남겨 대조에서 드러나게 한다
        if origin and origin != _order_key(row.get("odno")) and _to_int(row.get("tot_ccld_qty")) == 0:
            child_cancels[origin] = child_cancels.get(origin, 0) + _to_int(row.get("cnc_cfrm_qty"))
            continue
        parsed = _parse_broker_order(row)
        if parsed is not None:
            parents[_order_key(parsed.broker_order_id)] = parsed
    out = []
    for key, order in parents.items():
        extra = min(child_cancels.get(key, 0), max(order.qty - order.filled_qty, 0))
        out.append(replace(order, canceled_qty=max(order.canceled_qty, extra)))
    return out


class KisDriver:
    """KIS 국내주식 주문·조회·체결통보 `Driver` 구현."""

    def __init__(
        self,
        creds: Credentials,
        account: str,
        rest: KisRest,
        *,
        hts_id: str = "",
        ws: KisWebSocket | None = None,
        allow_live: bool = False,
    ) -> None:
        if creds.env == "real" and not allow_live:
            raise PermissionError("실전 주문 드라이버는 allow_live=True를 명시해야 생성할 수 있습니다.")
        if rest.creds.env != creds.env:
            raise ValueError(f"주문 자격({creds.env})과 REST 클라이언트 환경({rest.creds.env})이 다릅니다.")

        self._cano, self._acnt_prdt_cd = _parse_account(account)
        self._creds = creds
        self._rest = rest
        self._hts_id = hts_id.strip()
        self._ws = ws
        self.name = f"kis-{creds.env}"

    async def place(self, req: OrderRequest) -> PlaceResult:
        """현금 매수/매도 주문을 1회 전송한다. 타임아웃·연결 오류 시 재시도하지 않고 TIMEOUT을 돌려준다."""
        if req.qty <= 0:
            raise ValueError(f"주문 수량은 양수여야 합니다: {req.qty}")

        if req.order_type is OrderType.LIMIT:
            if req.limit_price is None or req.limit_price <= 0:
                raise ValueError("지정가 주문은 양의 limit_price가 필요합니다.")
            ord_dvsn = "00"
            ord_unpr = str(req.limit_price)
        elif req.order_type is OrderType.MARKET:
            ord_dvsn = "01"
            ord_unpr = "0"
        else:
            raise ValueError(f"지원하지 않는 주문 유형입니다: {req.order_type}")

        # KIS POST 본문 키는 대문자, 수량·가격은 문자열이어야 한다
        body: dict[str, str] = {
            "CANO": self._cano,
            "ACNT_PRDT_CD": self._acnt_prdt_cd,
            "PDNO": req.code,
            "ORD_DVSN": ord_dvsn,
            "ORD_QTY": str(req.qty),
            "ORD_UNPR": ord_unpr,
            "EXCG_ID_DVSN_CD": req.exchange,
        }
        if req.side is Side.SELL:
            body["SLL_TYPE"] = "01"

        tr_id = _ORDER_CASH_TR_IDS[(self._creds.env, req.side)]
        try:
            resp = await self._rest.post(ORDER_CASH_PATH, tr_id=tr_id, json_body=body)
        except KisAuthError as exc:
            # 토큰을 못 받아 요청 자체가 나가지 않았다. 브로커의 판정이 아니므로 거부로 굳히지 않는다(다시 보낼 수 있다)
            return PlaceResult(status=PlaceStatus.NOT_SENT, code="AUTH", message=str(exc))
        except KisApiError as exc:
            if exc.msg_cd in _NOT_PROCESSED:
                # 접속 단계에서 돌려보낸 요청(토큰 만료, 호출 제한). 주문 시스템에 닿지 않았으므로 다시 보낼 수 있다
                return PlaceResult(status=PlaceStatus.NOT_SENT, code=exc.msg_cd, message=exc.msg1)
            if not exc.rt_cd:
                # 브로커의 판정(rt_cd) 없이 HTTP 오류만 온 경우. 게이트웨이 오류일 수 있어 접수 여부를 모른다
                return PlaceResult(status=PlaceStatus.TIMEOUT, code=exc.msg_cd, message=exc.msg1)
            return PlaceResult(
                status=PlaceStatus.REJECTED,
                code=exc.msg_cd,
                message=exc.msg1,
            )
        except (KisTimeout, httpx.TransportError) as exc:
            return PlaceResult(
                status=PlaceStatus.TIMEOUT,
                message=str(exc),
            )

        output = resp.body.get("output") or {}
        if not isinstance(output, Mapping):
            output = {}
        odno = str(output.get("ODNO") or output.get("odno") or "").strip()
        org_no = str(output.get("KRX_FWDG_ORD_ORGNO") or output.get("krx_fwdg_ord_orgno") or "").strip()

        if not odno:
            # 성공 응답인데 주문번호가 없으면 대조할 방법이 없다. 조회로 확인하게 한다
            return PlaceResult(status=PlaceStatus.TIMEOUT, code=resp.msg_cd, message="주문번호 없는 응답")
        return PlaceResult(
            status=PlaceStatus.ACCEPTED,
            broker_order_id=odno,
            broker_org_no=org_no,
            code=resp.msg_cd,
            message=resp.msg1,
        )

    async def cancel(self, broker_order_id: str, broker_org_no: str, code: str, qty: int | None) -> bool:
        """원주문을 취소한다. qty가 None이면 잔량 전부 취소한다. 자동 재시도하지 않는다."""
        del code  # KIS order-rvsecncl은 종목코드 대신 주문조직번호와 원주문번호를 사용한다
        if qty is not None and qty <= 0:
            raise ValueError(f"취소 수량은 양수 또는 None이어야 합니다: {qty}")

        qty_all = qty is None
        body: dict[str, str] = {
            "CANO": self._cano,
            "ACNT_PRDT_CD": self._acnt_prdt_cd,
            "KRX_FWDG_ORD_ORGNO": broker_org_no,
            "ORGN_ODNO": broker_order_id,
            "ORD_DVSN": "00",
            "RVSE_CNCL_DVSN_CD": "02",
            "ORD_QTY": "0" if qty_all else str(qty),
            "ORD_UNPR": "0",
            "QTY_ALL_ORD_YN": "Y" if qty_all else "N",
            "EXCG_ID_DVSN_CD": "KRX",
        }
        tr_id = _CANCEL_TR_IDS[self._creds.env]
        try:
            await self._rest.post(ORDER_RVSECNCL_PATH, tr_id=tr_id, json_body=body)
            return True
        except (KisAuthError, KisApiError, KisTimeout, httpx.TransportError) as exc:
            logger.warning("주문 취소 실패 (order_id=%s): %s", broker_order_id, exc)
            return False

    async def orders(self, day: date) -> list[BrokerOrder]:
        """지정 일자의 전체 주문·체결 내역을 연속조회(페이지네이션)로 모두 가져온다."""
        ymd = day.strftime("%Y%m%d")
        tr_id = _DAILY_CCLD_TR_IDS[self._creds.env]

        fk100 = ""
        nk100 = ""
        tr_cont = ""
        collected: list[Mapping[str, Any]] = []

        for _ in range(_MAX_PAGES):
            params = {
                "CANO": self._cano,
                "ACNT_PRDT_CD": self._acnt_prdt_cd,
                "INQR_STRT_DT": ymd,
                "INQR_END_DT": ymd,
                "SLL_BUY_DVSN_CD": "00",
                "PDNO": "",
                "CCLD_DVSN": "00",
                "INQR_DVSN": "01",
                "INQR_DVSN_3": "00",
                "ORD_GNO_BRNO": "",
                "ODNO": "",
                "INQR_DVSN_1": "",
                "CTX_AREA_FK100": fk100,
                "CTX_AREA_NK100": nk100,
                "EXCG_ID_DVSN_CD": "KRX",
            }
            resp = await self._rest.get(
                INQUIRE_DAILY_CCLD_PATH,
                tr_id=tr_id,
                params=params,
                tr_cont=tr_cont,
            )
            rows = resp.body.get("output1") or []
            if isinstance(rows, Mapping):
                rows = [rows]
            collected.extend(row for row in rows if isinstance(row, Mapping))

            if resp.tr_cont not in ("M", "F"):
                break
            fk100 = str(resp.body.get("ctx_area_fk100") or "")
            nk100 = str(resp.body.get("ctx_area_nk100") or "")
            tr_cont = "N"

        return _fold_cancel_orders(collected)

    async def positions(self) -> dict[str, int]:
        """보유 수량이 0보다 큰 종목만 {종목코드: 수량}으로 돌려준다."""
        tr_id = _BALANCE_TR_IDS[self._creds.env]

        fk100 = ""
        nk100 = ""
        tr_cont = ""
        totals: dict[str, int] = {}

        for _ in range(_MAX_PAGES):
            params = {
                "CANO": self._cano,
                "ACNT_PRDT_CD": self._acnt_prdt_cd,
                "AFHR_FLPR_YN": "N",
                "OFL_YN": "",
                "INQR_DVSN": "02",
                "UNPR_DVSN": "01",
                "FUND_STTL_ICLD_YN": "N",
                "FNCG_AMT_AUTO_RDPT_YN": "N",
                "PRCS_DVSN": "00",
                "CTX_AREA_FK100": fk100,
                "CTX_AREA_NK100": nk100,
            }
            resp = await self._rest.get(
                INQUIRE_BALANCE_PATH,
                tr_id=tr_id,
                params=params,
                tr_cont=tr_cont,
            )
            rows = resp.body.get("output1") or []
            if isinstance(rows, Mapping):
                rows = [rows]
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                code = str(row.get("pdno") or "").strip()
                qty = _to_int(row.get("hldg_qty"))
                if code and qty > 0:
                    totals[code] = totals.get(code, 0) + qty

            if resp.tr_cont not in ("M", "F"):
                break
            fk100 = str(resp.body.get("ctx_area_fk100") or "")
            nk100 = str(resp.body.get("ctx_area_nk100") or "")
            tr_cont = "N"

        return {code: qty for code, qty in totals.items() if qty > 0}

    async def subscribe_reports(self, handler: ReportHandler) -> None:
        """HTS ID 기준으로 실시간 체결통보(H0STCNI0/H0STCNI9)를 구독해 handler로 전달한다."""
        if not self._hts_id:
            raise ValueError("실시간 체결통보를 구독하려면 hts_id가 필요합니다.")
        if self._ws is None:
            self._ws = KisWebSocket(self._creds, self._rest.tokens)
        tr_id = _NOTICE_TR_IDS[self._creds.env]
        await self._ws.subscribe(tr_id, self._hts_id, handler)

    async def close(self) -> None:
        if self._ws is not None:
            await self._ws.close()
        await self._rest.close()
