"""설정과 자격 증명.

설정은 `config/local.yaml`(없으면 기본값), 키는 환경 변수나 `.env`에서 읽는다. 둘 다 저장소에 올라가지 않는다.
시세용 키와 주문용 키는 따로 읽는다. 시세 조회 코드는 주문용 키를 볼 수 없고, 주문 Driver는 실전이 아닐 때 실전 키를 읽지 않는다.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields, replace
from datetime import date
from pathlib import Path

import yaml

from newslive.market.kis_auth import Credentials
from newslive.oms.risk import RiskLimits
from newslive.signal.types import SelectionParams, SizingParams

ROOT = Path(__file__).resolve().parents[2]
MODES = ("sim", "kis-mock", "kis-live")


@dataclass(frozen=True)
class Settings:
    root: Path = ROOT
    mode: str = "sim"
    allow_live: bool = False                   # kis-live는 이 값과 명령줄 옵션이 모두 있어야 열린다
    alias_history: Path = ROOT / "private" / "resources" / "company_alias_history.csv"
    alias_overrides: Path = ROOT / "private" / "resources" / "news_tagging_alias_filter_overrides.csv"
    model_dir: Path = ROOT / "private" / "model"
    dedup_lookback_days: int = 3               # 며칠 전 기사까지 완전 중복 대상으로 볼지
    max_clock_skew_s: float = 2.0
    # 후보 수십 종목의 시세를 초당 호출 제한 아래에서 받는 데 10초 안팎이 걸린다(80종목 10.8초 실측).
    # 15:19:30에 받기 시작하므로 30초 이내면 모두 접속매매 마지막 30초의 가격이다
    selection: SelectionParams = field(default_factory=lambda: SelectionParams(quote_max_age_s=30.0))
    sizing: SizingParams = field(default_factory=SizingParams)
    limits: RiskLimits = field(default_factory=RiskLimits)
    no_entry_days: frozenset[date] = frozenset()   # 거래 시간이 바뀌는 날과 그 전일
    git_commit: bool = False
    git_push: bool = False

    @property
    def state_dir(self) -> Path:
        return self.root / "state"

    @property
    def journal_dir(self) -> Path:
        return self.root / "journal"


def _typed(default, raw: dict):
    """설정 파일의 값을 기본값과 같은 타입으로 바꿔 넣는다(예: "1.0e12"처럼 문자열로 읽힌 숫자)."""
    known = {f.name: type(getattr(default, f.name)) for f in fields(default)}
    if unknown := set(raw) - set(known):
        raise ValueError(f"알 수 없는 설정 항목: {sorted(unknown)}")
    return replace(default, **{k: _cast(k, known[k], v) for k, v in raw.items()})


def _cast(name: str, kind: type, value):
    if kind is bool:
        # bool("false")는 True다. 켜고 끄는 값은 YAML의 true/false로만 받는다
        if not isinstance(value, bool):
            raise ValueError(f"{name}은 true 또는 false여야 한다: {value!r}")
        return value
    return kind(value)


def load(path: Path | None = None) -> Settings:
    path = path or ROOT / "config" / "local.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    raw = raw or {}
    top = {"mode": str, "allow_live": bool, "dedup_lookback_days": int, "max_clock_skew_s": float, "git_commit": bool, "git_push": bool}
    paths = ("alias_history", "alias_overrides", "model_dir")
    if unknown := set(raw) - set(top) - set(paths) - {"selection", "sizing"}:
        raise ValueError(f"알 수 없는 설정 항목: {sorted(unknown)}")
    special = ROOT / "config" / "special_sessions.yaml"
    days = (yaml.safe_load(special.read_text(encoding="utf-8")) or {}).get("no_entry_days", []) if special.exists() else []
    kwargs: dict = {k: _cast(k, kind, raw[k]) for k, kind in top.items() if k in raw}
    for key in paths:
        if key in raw:
            kwargs[key] = Path(raw[key])
    if "selection" in raw:
        kwargs["selection"] = _typed(SelectionParams(quote_max_age_s=30.0), raw["selection"])
    if "sizing" in raw:
        kwargs["sizing"] = _typed(SizingParams(), raw["sizing"])
    settings = Settings(no_entry_days=frozenset(date.fromisoformat(str(d)) for d in days), **kwargs)
    if settings.mode not in MODES:
        raise ValueError(f"mode는 {MODES} 중 하나여야 한다: {settings.mode}")
    if settings.selection.top_n > settings.limits.max_buys_per_day:
        raise ValueError(f"top_n({settings.selection.top_n})이 하루 매수 한도({settings.limits.max_buys_per_day})보다 크다")
    return settings


def _read_pairs(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip("\"'")
    return values


def _env(name: str, dotenv: dict[str, str]) -> str:
    return os.environ.get(name) or dotenv.get(name, "")


def quote_credentials(root: Path = ROOT) -> Credentials:
    """시세 조회용 키(실전 도메인). 조회 전용으로만 쓴다."""
    dotenv = _read_pairs(root / ".env")
    key, secret = _env("KIS_QUOTE_APP_KEY", dotenv), _env("KIS_QUOTE_APP_SECRET", dotenv)
    if not (key and secret) and (file := _env("KIS_QUOTE_CREDENTIALS_FILE", dotenv)):
        pairs = _read_pairs(Path(file))
        key, secret = pairs.get("PROD_KIS_APP_KEY", ""), pairs.get("PROD_KIS_APP_SECRET", "")
    if not (key and secret):
        raise RuntimeError("시세 조회용 키가 없다. .env.example을 참고해 .env를 채운다.")
    return Credentials(key, secret, "real")


def order_credentials(settings: Settings) -> tuple[Credentials, str, str]:
    """(주문용 키, 계좌번호, HTS ID). 설정의 실행 방식과 키의 환경이 어긋나면 거부한다."""
    dotenv = _read_pairs(settings.root / ".env")
    env = _env("KIS_ORDER_ENV", dotenv) or "demo"
    expected = "real" if settings.mode == "kis-live" else "demo"
    if env != expected:
        raise PermissionError(f"실행 방식 {settings.mode}에는 {expected} 주문 키가 필요한데 KIS_ORDER_ENV={env}다.")
    if env == "real" and not settings.allow_live:
        raise PermissionError("설정에서 실전 주문이 허용되지 않았다(allow_live).")
    creds = Credentials(_env("KIS_ORDER_APP_KEY", dotenv), _env("KIS_ORDER_APP_SECRET", dotenv), env)
    return creds, _env("KIS_ORDER_ACCOUNT_NO", dotenv), _env("KIS_HTS_ID", dotenv)
