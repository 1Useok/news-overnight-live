"""점수 모델을 한 번 학습해 파일로 고정한다(비공개 자료가 있는 PC에서만 실행).

    python scripts/freeze_model.py <Final 폴더> <출력 폴더>

학습 조건은 연구 단계와 같다: 2021~2025년, 라벨이 2026-01-01 전에 끝난 기사, 임베딩 중복 제외,
본문 앞 200자의 형태소 토큰, 최소 문서 빈도 50, 라플라스 평활 1.0.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.feature_extraction.text import CountVectorizer
from sklearn.naive_bayes import MultinomialNB

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from newslive.model import nb as frozen  # noqa: E402

EXPECTED = {"train_docs": 201_150, "vocab": 6_434, "positive_share": 0.4887}


def identity(x):
    return x


def main(final_root: Path, out_dir: Path) -> None:
    base = pd.read_parquet(final_root / "Scoring" / "intermediate" / "article_scoring_base.parquet",
                           columns=["article_uid", "model_year", "label_end_date", "ret_label_d2c_to_d1c", "is_embedding_duplicate_main"])
    toks = pd.read_parquet(final_root / "News_Preprocessing_Pipeline" / "output" / "news_preprocessed.parquet",
                           columns=["article_uid", "body_200_tokens"])
    base = base.merge(toks, on="article_uid", how="left", validate="one_to_one")
    has_tok = base["body_200_tokens"].map(lambda t: t is not None and len(t) > 0).to_numpy()
    year = pd.to_numeric(base["model_year"], errors="coerce")
    label = pd.to_numeric(base["ret_label_d2c_to_d1c"], errors="coerce")
    label_end = pd.to_datetime(base["label_end_date"], errors="coerce")
    train = (year.between(2021, 2025).fillna(False) & label.notna() & label_end.lt(pd.Timestamp("2026-01-01"))
             & ~base["is_embedding_duplicate_main"].fillna(False).astype(bool)).to_numpy() & has_tok

    vec = CountVectorizer(analyzer=identity, lowercase=False, min_df=50, dtype=np.int32)
    x = vec.fit_transform(base.loc[train, "body_200_tokens"])
    y = (label[train].to_numpy() > 0).astype(np.int8)
    model = MultinomialNB(alpha=1.0).fit(x, y)
    assert list(model.classes_) == [0, 1]

    got = {"train_docs": int(train.sum()), "vocab": len(vec.get_feature_names_out()), "positive_share": round(float(y.mean()), 4)}
    print("학습 결과:", got, "| 기록:", EXPECTED)
    if got != EXPECTED:
        raise SystemExit("연구 단계 기록과 다르다. 고정하지 않는다.")

    card = {"model": "MultinomialNB(alpha=1.0), CountVectorizer(min_df=50)", "train_years": "2021-2025",
            "label": "D-2 종가 → D+1 종가 수익률의 부호", "text": "본문 앞 200자 형태소(kiwipiepy 0.22.1)", **got}
    digest = frozen.save(out_dir, list(vec.get_feature_names_out()), model.feature_log_prob_, model.class_log_prior_, card)

    # 고정한 모델이 원래 모델과 같은 점수를 내는지 확인
    sample = base.loc[train, "body_200_tokens"].sample(5000, random_state=7)
    ref = model.predict_proba(vec.transform(sample))[:, 1]
    mine = frozen.FrozenNB.load(out_dir).score(sample.tolist())
    print(f"고정 모델 sha256 {digest[:16]}… | 표본 5,000건 최대 점수 차이 {np.abs(mine - ref.astype(np.float32)).max():.2e}")


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
