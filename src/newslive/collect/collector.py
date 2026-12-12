"""장중 기사 수집(`sync`)과 수집 건전성 점검(`health`)."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
import hashlib
import statistics
import time as time_mod

from newslive.collect.extract import ExtractionError, body_200, extract_article_meta, extract_body
from newslive.collect.fetch import FetchError, HostBlockedError, PoliteClient
from newslive.collect.outlets import DEFAULT_OUTLETS, OutletConfig, get_outlet
from newslive.collect.sitemap import KST, SitemapParseError, parse_news_sitemap, parse_url_sitemap
from newslive.collect.store import ArticleStore
from newslive.collect.types import Article, ArticleRef

_HISTORY_LOOKBACK_DAYS = 20


@dataclass(frozen=True)
class OutletSyncReport:
    """단일 언론사에 대한 한 차례 동기화 결과."""

    outlet: str
    refs_seen: int
    new_refs: int
    fetched: int
    failed: int
    blocked: bool
    latest_published_at: datetime | None
    elapsed_s: float
    error: str | None = None


@dataclass(frozen=True)
class SyncReport:
    """전체 언론사 동기화 결과."""

    day: date
    outlets: dict[str, OutletSyncReport]
    elapsed_s: float


@dataclass(frozen=True)
class OutletHealth:
    """단일 언론사의 수집 건전성 판정."""

    outlet: str
    ok: bool
    refs: int
    fetched: int
    failed: int
    blocked: bool
    history_days: int
    history_median: float | None
    reasons: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    @property
    def reason(self) -> str:
        """실패 사유를 한 줄 문자열로 합쳐 돌려준다."""
        return "; ".join(self.reasons)


@dataclass(frozen=True)
class HealthReport:
    """전체 언론사의 수집 건전성 판정."""

    day: date
    ok: bool
    outlets: dict[str, OutletHealth]


def _sha256_utf8(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sync_one_outlet(
    cfg: OutletConfig,
    store: ArticleStore,
    client: PoliteClient,
    now_kst: datetime,
    day: date,
    start: time,
    end: time,
    deadline: float | None = None,
) -> OutletSyncReport:
    t0 = time_mod.monotonic()

    def out_of_time() -> bool:
        return deadline is not None and time_mod.monotonic() >= deadline

    def off_site(resp) -> str | None:
        """기사 주소가 다른 사이트로 넘어갔으면 그 사이트 이름. 자매 매체 기사는 수집 대상이 아니다."""
        host = resp.url.host
        return None if host == cfg.host else host
    window_start = datetime.combine(day, start, tzinfo=KST)
    window_end = datetime.combine(day, end, tzinfo=KST)

    refs_seen = 0
    new_refs = 0
    fetched = 0
    failed = 0
    blocked = False
    block_reason: str | None = None
    error_msg: str | None = None
    all_refs: list[ArticleRef] = []

    # 1) 최신 기사 사이트맵 수집
    for sm_url in cfg.sitemap_urls:
        try:
            resp = client.get(sm_url)
            refs = [r for r in parse_news_sitemap(resp.content, cfg.name) if cfg.in_scope(r.url)]
        except HostBlockedError as exc:
            blocked = True
            block_reason = exc.reason
            error_msg = str(exc)
            break
        except (FetchError, SitemapParseError) as exc:
            error_msg = str(exc)
            continue

        if refs:
            all_refs.extend(refs)
            refs_seen += len(refs)
            new_refs += store.upsert_refs(refs, now_kst)

    # 2) 최신 사이트맵이 당일 시작 시각(start)까지 닿지 못하면 일별 사이트맵으로 보완한다
    daily_url = cfg.daily_sitemap_url(day)
    earliest = min((r.published_at for r in all_refs), default=None)
    if not blocked and daily_url is not None and (earliest is None or earliest > window_start):
        try:
            resp = client.get(daily_url)
            daily_refs = [r for r in parse_news_sitemap(resp.content, cfg.name) if cfg.in_scope(r.url)]
        except HostBlockedError as exc:
            blocked = True
            block_reason = exc.reason
            error_msg = str(exc)
            daily_refs = []
            resp = None
        except (FetchError, SitemapParseError) as exc:
            if error_msg is None:
                error_msg = str(exc)
            daily_refs = []
            resp = None

        if daily_refs:
            all_refs.extend(daily_refs)
            refs_seen += len(daily_refs)
            new_refs += store.upsert_refs(daily_refs, now_kst)
        elif resp is not None and not blocked:
            # 매일경제·헤럴드경제의 일별 사이트맵처럼 <loc>만 있을 때는 미등록 기사만 확인한다
            try:
                plain_urls = parse_url_sitemap(resp.content)
            except SitemapParseError as exc:
                if error_msg is None:
                    error_msg = str(exc)
                plain_urls = []

            if plain_urls:
                already_known = store.known_urls(plain_urls) | {r.url for r in all_refs}
                for url in plain_urls:
                    if url in already_known or not cfg.in_scope(url):
                        continue
                    if out_of_time():
                        error_msg = error_msg or "시간 제한으로 일별 목록 확인을 중단"
                        break
                    try:
                        art_resp = client.get(url)
                    except HostBlockedError as exc:
                        blocked = True
                        block_reason = exc.reason
                        error_msg = str(exc)
                        break
                    except FetchError:
                        continue

                    if off_site(art_resp) is not None:
                        continue
                    meta_title, meta_pub = extract_article_meta(art_resp.text, cfg.name)
                    if meta_pub is None:
                        continue
                    ref = ArticleRef(
                        outlet=cfg.name,
                        url=url,
                        title=meta_title or "",
                        published_at=meta_pub,
                    )
                    all_refs.append(ref)
                    refs_seen += 1
                    new_refs += store.upsert_refs([ref], now_kst)

                    if window_start <= meta_pub <= window_end:
                        try:
                            clean_body = extract_body(art_resp.text, cfg.name)
                        except ExtractionError as exc:
                            store.mark_failed(url, str(exc), now_kst)
                            failed += 1
                            continue
                        first_seen = store.first_seen_at(url) or now_kst
                        store.save_article(
                            Article(
                                outlet=cfg.name,
                                url=url,
                                title=ref.title,
                                published_at=ref.published_at,
                                first_seen_at=first_seen,
                                body_200=body_200(clean_body),
                                content_sha256=_sha256_utf8(clean_body),
                                fetched_at=now_kst,
                            )
                        )
                        fetched += 1

    # 3) 당일 [start, end] 구간의 미수집 기사 본문 수집
    if not blocked:
        for ref in store.pending(day, start, end, outlet=cfg.name):
            if out_of_time():
                # 남은 기사는 미수집으로 남는다. 그 비율이 크면 그날은 신호를 쓰지 않는다(건전성 점검)
                error_msg = error_msg or "시간 제한으로 본문 수집을 중단"
                break
            try:
                art_resp = client.get(ref.url)
                if (other := off_site(art_resp)) is not None:
                    store.mark_skipped(ref.url, f"다른 사이트로 넘어감: {other}", now_kst)
                    continue
                clean_body = extract_body(art_resp.text, cfg.name)
            except HostBlockedError as exc:
                blocked = True
                block_reason = exc.reason
                error_msg = str(exc)
                break
            except (FetchError, ExtractionError) as exc:
                store.mark_failed(ref.url, str(exc), now_kst)
                failed += 1
                continue

            first_seen = store.first_seen_at(ref.url) or now_kst
            store.save_article(
                Article(
                    outlet=ref.outlet,
                    url=ref.url,
                    title=ref.title,
                    published_at=ref.published_at,
                    first_seen_at=first_seen,
                    body_200=body_200(clean_body),
                    content_sha256=_sha256_utf8(clean_body),
                    fetched_at=now_kst,
                )
            )
            fetched += 1

    store.record_outlet_status(day, cfg.name, blocked=blocked, reason=block_reason, at=now_kst)
    latest_pub = max((r.published_at for r in all_refs), default=None)
    return OutletSyncReport(
        outlet=cfg.name,
        refs_seen=refs_seen,
        new_refs=new_refs,
        fetched=fetched,
        failed=failed,
        blocked=blocked,
        latest_published_at=latest_pub,
        elapsed_s=time_mod.monotonic() - t0,
        error=error_msg,
    )


def sync(
    store: ArticleStore,
    client: PoliteClient,
    now: datetime,
    *,
    day: date | None = None,
    start: time = time(9, 0),
    end: time = time(15, 0),
    outlets: Sequence[str] | None = None,
    budget_s: float | None = None,
) -> SyncReport:
    """언론사별 사이트맵을 읽어 목록을 등록하고 당일 장중 기사 본문을 수집한다.

    한 언론사가 실패하거나 차단돼도 나머지 언론사 수집은 계속 진행한다.
    `budget_s`를 주면 그 시간(초) 안에 끝낸다. 결정 시각 전에 반드시 돌아와야 하는 마지막 수집에 쓴다.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError(f"시간대 없는 now는 사용할 수 없음: {now!r}")
    now_kst = now.astimezone(KST)
    target_day = day if day is not None else now_kst.date()
    target_outlets = list(outlets) if outlets is not None else list(DEFAULT_OUTLETS)

    t0_total = time_mod.monotonic()
    reports: dict[str, OutletSyncReport] = {}
    for outlet_name in target_outlets:
        cfg = get_outlet(outlet_name)
        reports[cfg.name] = _sync_one_outlet(
            cfg, store, client, now_kst, target_day, start, end,
            deadline=None if budget_s is None else t0_total + budget_s,
        )

    return SyncReport(
        day=target_day,
        outlets=reports,
        elapsed_s=time_mod.monotonic() - t0_total,
    )


def health(
    store: ArticleStore,
    day: date,
    *,
    start: time = time(9, 0),
    end: time = time(15, 0),
    min_ratio: float = 0.30,
    max_fail_rate: float = 0.05,
    min_history_days: int = 5,
    outlets: Sequence[str] | None = None,
) -> HealthReport:
    """당일 수집량·실패율·차단 여부를 점검해 언론사별·전체 건전성을 판정한다."""
    target_outlets = list(outlets) if outlets is not None else list(DEFAULT_OUTLETS)
    stats = store.fetch_stats(day, start, end)

    results: dict[str, OutletHealth] = {}
    for outlet_name in target_outlets:
        s = stats.get(outlet_name, {"refs": 0, "fetched": 0, "failed": 0})
        refs = s["refs"]
        fetched = s["fetched"]
        failed = s["failed"]
        blocked, block_reason = store.is_outlet_blocked(day, outlet_name)
        history = store.daily_counts(outlet_name, day, _HISTORY_LOOKBACK_DAYS)

        reasons: list[str] = []
        notes: list[str] = []

        if blocked:
            detail = f" ({block_reason})" if block_reason else ""
            reasons.append(f"매체 차단됨{detail}")

        if refs == 0:
            reasons.append("수집된 기사 목록이 없음 (refs=0)")

        attempted = fetched + failed
        if attempted > 0 and (failed / attempted) > max_fail_rate:
            fail_rate = failed / attempted
            reasons.append(
                f"본문 수집 실패율 초과 ({failed}/{attempted} = {fail_rate:.1%} > {max_fail_rate:.1%})"
            )

        history_median: float | None
        if len(history) < min_history_days:
            history_median = None
            notes.append(
                f"비교 이력 부족으로 건수 비율 점검 생략 ({len(history)}/{min_history_days}일)"
            )
        else:
            history_median = float(statistics.median(history))
            if fetched < min_ratio * history_median:
                reasons.append(
                    f"수집 건수 급감 (당일 {fetched}건 < {min_ratio:.0%} × 중앙값 {history_median:.1f}건)"
                )

        results[outlet_name] = OutletHealth(
            outlet=outlet_name,
            ok=len(reasons) == 0,
            refs=refs,
            fetched=fetched,
            failed=failed,
            blocked=blocked,
            history_days=len(history),
            history_median=history_median,
            reasons=tuple(reasons),
            notes=tuple(notes),
        )

    overall_ok = bool(results) and all(item.ok for item in results.values())
    return HealthReport(day=day, ok=overall_ok, outlets=results)
