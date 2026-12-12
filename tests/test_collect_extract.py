"""본문 추출·정제 시험."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from newslive.collect.extract import BodyNotFoundError, body_200, extract_article_meta, extract_body
from newslive.collect.sitemap import KST

FIXTURES = Path(__file__).parent / "fixtures" / "collect"


def test_extract_mk_article_drops_noise_and_starts_at_first_sentence() -> None:
    html_text = (FIXTURES / "mk_article.html").read_text(encoding="utf-8")
    body = extract_body(html_text, "매일경제")

    # 인라인 <strong> 태그가 단어를 끊지 않고 첫 문장부터 시작해야 한다
    assert body.startswith("가상전자가 차세대 메모리 수요에 대응해 신규 생산라인 증설에 나선다.")
    # 문단 사이는 공백 한 칸으로 이어진다
    assert "목표로 한다. 회사 측은 이번 증설로" in body

    # 부제목·사진 확대·캡션·중간 소제목·광고·관련기사·기자 이메일·저작권·스크립트는 제외된다
    for unwanted in (
        "연간 생산능력 30% 확대",
        "사진 확대",
        "조감도",
        "해외 거점과 연계한",
        "광고 문구",
        "관련기사",
        "kim@mk.co.kr",
        "무단전재",
        "console.log",
    ):
        assert unwanted not in body

    snippet = body_200(body)
    assert len(snippet) == 200
    assert snippet == body[:200]


def test_extract_herald_article_keeps_leading_byline_and_drops_noise() -> None:
    html_text = (FIXTURES / "herald_article.html").read_text(encoding="utf-8")
    body = extract_body(html_text, "헤럴드경제")

    # 기준 데이터셋과 맞추기 위해 본문 첫머리의 [헤럴드경제=홍길동 기자] 표기는 유지한다
    assert body.startswith("[헤럴드경제=홍길동 기자] 한빛바이오가 자가면역질환 신약 후보물질의")
    assert body.endswith("해외 판권 계약을 추진하겠다고 덧붙였다.")

    for unwanted in (
        "유럽·미국 다기관 시험",
        "시료를 점검하고 있다",
        "글로벌 파트너십 확대 기대",
        "관련기사",
        "hong@heraldcorp.com",
        "Google News",
    ):
        assert unwanted not in body


def test_extract_raises_when_container_missing_or_empty() -> None:
    with pytest.raises(BodyNotFoundError):
        extract_body("<html><body><div class='other'>텍스트</div></body></html>", "매일경제")
    with pytest.raises(BodyNotFoundError):
        extract_body("   ", "헤럴드경제")


def test_extract_unknown_outlet_raises() -> None:
    with pytest.raises(ValueError):
        extract_body("<html><body><p>본문</p></body></html>", "알수없는언론사")


def test_body_200_truncates_and_preserves_short_text() -> None:
    short = "짧은 본문"
    assert body_200(short) == short
    long_text = "가" * 250
    assert len(body_200(long_text)) == 200


def test_extract_article_meta() -> None:
    mk_html = (FIXTURES / "mk_article.html").read_text(encoding="utf-8")
    title, pub = extract_article_meta(mk_html, "매일경제")
    assert title == "가상전자, 신규 반도체 공장 증설 발표"
    assert pub == datetime(2026, 12, 11, 9, 15, 0, tzinfo=KST)

    hr_html = (FIXTURES / "herald_article.html").read_text(encoding="utf-8")
    h_title, h_pub = extract_article_meta(hr_html, "헤럴드경제")
    assert h_title == "한빛바이오, 임상 3상 중간 결과 공개"
    assert h_pub == datetime(2026, 12, 11, 10, 30, 45, tzinfo=KST)
