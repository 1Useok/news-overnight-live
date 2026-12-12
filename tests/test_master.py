"""공개 국내주식 마스터 로더(`newslive.market.master`) 오프라인 단위 테스트."""
from __future__ import annotations

import io
import zipfile
from datetime import date
from pathlib import Path

import httpx
import pytest

from newslive.market.master import (
    Listing,
    MasterDownloadError,
    Universe,
    download_master,
    gicodes,
    load_universe,
    parse_master,
)

# 공식 예제 저장소(koreainvestment/open-trading-api)의 field_specs와 동일한 폭
_KOSPI_SPECS = [
    2, 1, 4, 4, 4,
    1, 1, 1, 1, 1,
    1, 1, 1, 1, 1,
    1, 1, 1, 1, 1,
    1, 1, 1, 1, 1,
    1, 1, 1, 1, 1,
    1, 9, 5, 5, 1,
    1, 1, 2, 1, 1,
    1, 2, 2, 2, 3,
    1, 3, 12, 12, 8,
    15, 21, 2, 7, 1,
    1, 1, 1, 1, 9,
    9, 9, 5, 9, 8,
    9, 3, 1, 1, 1,
]
_KOSDAQ_SPECS = [
    2, 1,
    4, 4, 4, 1, 1,
    1, 1, 1, 1, 1,
    1, 1, 1, 1, 1,
    1, 1, 1, 1, 1,
    1, 1, 1, 1, 9,
    5, 5, 1, 1, 1,
    2, 1, 1, 1, 2,
    2, 2, 3, 1, 3,
    12, 12, 8, 15, 21,
    2, 7, 1, 1, 1,
    1, 9, 9, 9, 5,
    9, 8, 9, 3, 1,
    1, 1,
]


def _make_mst_line(
    market: str,
    *,
    code: str,
    name: str,
    isin: str = "KR7000000001",
    group: str = "ST",
    base_price: str = "000050000",
    halted: str = "N",
    liquidation: str = "N",
    administrative: str = "N",
    warning_code: str = "00",
    listed_shares_k: str = "000000000010000",
    mcap_eok: str = "000005000",
) -> bytes:
    """실제 `.mst` 레코드와 동일한 CP949 바이트 폭으로 합성 행을 만든다."""
    specs = _KOSPI_SPECS if market == "KOSPI" else _KOSDAQ_SPECS
    fields = [" " * w for w in specs]

    if market == "KOSPI":
        idx_map = {
            "group": 0,
            "base_price": 31,
            "halted": 34,
            "liquidation": 35,
            "administrative": 36,
            "warning_code": 37,
            "listed_shares": 50,
            "mcap_prev": 65,
        }
    else:
        idx_map = {
            "group": 0,
            "base_price": 26,
            "halted": 29,
            "liquidation": 30,
            "administrative": 31,
            "warning_code": 32,
            "listed_shares": 45,
            "mcap_prev": 59,
        }

    values = {
        "group": group,
        "base_price": base_price,
        "halted": halted,
        "liquidation": liquidation,
        "administrative": administrative,
        "warning_code": warning_code,
        "listed_shares": listed_shares_k,
        "mcap_prev": mcap_eok,
    }
    for key, idx in idx_map.items():
        w = specs[idx]
        raw_val = values[key]
        assert len(raw_val) <= w, f"{key} 폭 초과: {raw_val!r} > {w}"
        fields[idx] = raw_val.rjust(w) if key in ("base_price", "listed_shares", "mcap_prev") else raw_val.ljust(w)

    tail = "".join(fields).encode("cp949")
    assert len(tail) == (227 if market == "KOSPI" else 221)

    name_bytes = name.encode("cp949")
    assert len(name_bytes) <= 40
    prefix = code.ljust(9).encode("cp949") + isin.ljust(12).encode("cp949") + name_bytes.ljust(40, b" ")
    assert len(prefix) == 61
    return prefix + tail


def _make_zip(member_name: str, content: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(member_name, content)
    return buf.getvalue()


def test_parse_master_kospi_and_kosdaq_flags_and_units() -> None:
    kospi_raw = b"\n".join(
        [
            _make_mst_line(
                "KOSPI",
                code="100010",
                name="가상전자",
                group="ST",
                base_price="000072500",
                halted="N",
                liquidation="N",
                administrative="N",
                warning_code="00",
                listed_shares_k="000000000120000",  # 120,000 천주 = 120,000,000주
                mcap_eok="000087000",              # 87,000 억원 = 8.7e12 원
            ),
            _make_mst_line(
                "KOSPI",
                code="100020",
                name="가상중공업",
                group="ST",
                base_price="000000000",            # 0 -> None
                halted="Y",
                liquidation="Y",
                administrative="Y",
                warning_code="03",
                listed_shares_k="               ",  # 공백 -> None
                mcap_eok="000000000",              # 0 -> None
            ),
        ]
    ) + b"\n"

    kospi_rows = parse_master(kospi_raw, "KOSPI")
    assert len(kospi_rows) == 2

    a, b = kospi_rows
    assert a == Listing(
        code="100010",
        name="가상전자",
        market="KOSPI",
        group="ST",
        halted=False,
        administrative=False,
        warning_code="00",
        liquidation=False,
        base_price=72_500,
        listed_shares=120_000_000,
        mcap_prev=8_700_000_000_000.0,
    )
    assert b.code == "100020"
    assert b.halted is True
    assert b.administrative is True
    assert b.liquidation is True
    assert b.warning_code == "03"
    assert b.base_price is None
    assert b.listed_shares is None
    assert b.mcap_prev is None

    kosdaq_raw = b"\r\n".join(
        [
            _make_mst_line(
                "KOSDAQ",
                code="200010",
                name="가상바이오",
                group="ST",
                base_price="000034200",
                halted="N",
                liquidation="N",
                administrative="Y",
                warning_code="02",
                listed_shares_k="000000000025500",  # 25,500 천주 = 25,500,000주
                mcap_eok="000008721",              # 8,721 억원 = 8.721e11 원
            ),
        ]
    ) + b"\r\n"

    kosdaq_rows = parse_master(kosdaq_raw, "KOSDAQ")
    assert len(kosdaq_rows) == 1
    q = kosdaq_rows[0]
    assert q == Listing(
        code="200010",
        name="가상바이오",
        market="KOSDAQ",
        group="ST",
        halted=False,
        administrative=True,
        warning_code="02",
        liquidation=False,
        base_price=34_200,
        listed_shares=25_500_000,
        mcap_prev=872_100_000_000.0,
    )


def test_parse_master_skips_malformed_lines() -> None:
    valid = _make_mst_line("KOSPI", code="100030", name="정상종목")
    too_short = b"100099   KR7000000001SHORT"
    bad_cp949 = b"100098   KR7000000001" + b"\xff\xfe" * 20 + b" " * 227
    blank_group = _make_mst_line("KOSPI", code="100097", name="그룹없음", group="  ")

    raw = b"\n".join([too_short, valid, bad_cp949, b"", blank_group]) + b"\n"
    rows = parse_master(raw, "KOSPI")
    assert [r.code for r in rows] == ["100030"]
    assert rows[0].name == "정상종목"


def test_download_master_unzips_and_raises_on_failure() -> None:
    payload = _make_mst_line("KOSPI", code="100010", name="가상전자") + b"\n"
    zipped = _make_zip("kospi_code.mst", payload)

    def handler(request: httpx.Request) -> httpx.Response:
        if "kospi" in str(request.url):
            return httpx.Response(200, content=zipped)
        return httpx.Response(503, text="service unavailable")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert download_master(client, "KOSPI") == payload
        with pytest.raises(MasterDownloadError, match="503"):
            download_master(client, "KOSDAQ")


def test_load_universe_filters_caches_and_returns_gicodes(tmp_path: Path) -> None:
    kospi_mst = b"\n".join(
        [
            _make_mst_line("KOSPI", code="100010", name="가상전자", group="ST"),
            _make_mst_line("KOSPI", code="00088K", name="가상우선", group="ST"),
            _make_mst_line("KOSPI", code="300010", name="가상ETF", group="EF"),
            _make_mst_line("KOSPI", code="F70100034", name="가상비정상코드", group="ST"),
            _make_mst_line("KOSPI", code="12345", name="다섯자리코드", group="ST"),
        ]
    ) + b"\n"
    kosdaq_mst = b"\n".join(
        [
            _make_mst_line("KOSDAQ", code="200010", name="가상바이오", group="ST"),
            _make_mst_line("KOSDAQ", code="900110", name="가상외국주", group="FS"),
        ]
    ) + b"\n"

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if "kospi" in url:
            return httpx.Response(200, content=_make_zip("kospi_code.mst", kospi_mst))
        return httpx.Response(200, content=_make_zip("kosdaq_code.mst", kosdaq_mst))

    day = date(2026, 5, 1)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        u1 = load_universe(client, tmp_path, day)
        assert isinstance(u1, Universe)
        assert isinstance(u1, dict)
        assert u1.stale is False
        assert u1.as_of == {"KOSPI": day, "KOSDAQ": day}
        assert set(u1.keys()) == {"100010", "00088K", "200010"}
        assert len(calls) == 2

        # 캐시 파일 경로 검증
        assert (tmp_path / "master_20260501_kospi.mst").is_file()
        assert (tmp_path / "master_20260501_kosdaq.mst").is_file()

        # 같은 날 재호출 시 네트워크 요청 없이 캐시 재사용
        u2 = load_universe(client, tmp_path, day)
        assert len(calls) == 2
        assert u2.stale is False
        assert u2 == u1

        assert gicodes(u2) == {"A100010", "A00088K", "A200010"}
        assert gicodes(list(u2.values())) == {"A100010", "A00088K", "A200010"}


def test_load_universe_stale_fallback_picks_most_recent_previous_cache(tmp_path: Path) -> None:
    # 4월 28일(구버전), 4월 30일(가장 최근 이전 캐시), 5월 5일(미래 파일은 무시)
    old_kospi = _make_mst_line("KOSPI", code="100001", name="옛종목") + b"\n"
    recent_kospi = _make_mst_line("KOSPI", code="100010", name="최근코스피") + b"\n"
    recent_kosdaq = _make_mst_line("KOSDAQ", code="200010", name="최근코스닥") + b"\n"
    future_kospi = _make_mst_line("KOSPI", code="100099", name="미래종목") + b"\n"

    (tmp_path / "master_20260428_kospi.mst").write_bytes(old_kospi)
    (tmp_path / "master_20260430_kospi.mst").write_bytes(recent_kospi)
    (tmp_path / "master_20260430_kosdaq.mst").write_bytes(recent_kosdaq)
    (tmp_path / "master_20260505_kospi.mst").write_bytes(future_kospi)

    def failing_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="server error")

    with httpx.Client(transport=httpx.MockTransport(failing_handler)) as client:
        u = load_universe(client, tmp_path, date(2026, 5, 1))
        assert u.stale is True
        assert u.as_of == {"KOSPI": date(2026, 4, 30), "KOSDAQ": date(2026, 4, 30)}
        assert set(u.keys()) == {"100010", "200010"}
        assert u["100010"].name == "최근코스피"
        assert u["200010"].name == "최근코스닥"


def test_load_universe_raises_when_download_fails_without_previous_cache(tmp_path: Path) -> None:
    def failing_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("network down")

    with httpx.Client(transport=httpx.MockTransport(failing_handler)) as client:
        with pytest.raises(MasterDownloadError):
            load_universe(client, tmp_path, date(2026, 5, 1))
