"""고정된 나이브 베이즈 점수 모델.

운용 중에는 학습하지 않는다. 2021~2025년 기사로 한 번 학습한 결과(어휘와 로그 확률)를 파일에서 읽어 점수만 낸다.
학습 라이브러리 없이 numpy만으로 계산하므로, 라이브러리 판이 바뀌어도 점수가 달라지지 않는다.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np

WEIGHTS = "nb_weights.npz"
VOCAB = "nb_vocab.json"
CARD = "model_card.json"


@dataclass(frozen=True)
class FrozenNB:
    vocab: dict[str, int]
    feature_log_prob: np.ndarray   # (2, 어휘 수). 행 0은 음(-), 행 1은 양(+)
    class_log_prior: np.ndarray    # (2,)
    sha256: str

    @classmethod
    def load(cls, directory: Path) -> "FrozenNB":
        raw_w = (directory / WEIGHTS).read_bytes()
        raw_v = (directory / VOCAB).read_bytes()
        digest = hashlib.sha256(raw_w + raw_v).hexdigest()
        card = json.loads((directory / CARD).read_text(encoding="utf-8"))
        if card["sha256"] != digest:
            raise ValueError("모델 파일이 설명서의 해시와 다르다. 고정한 모델이 바뀌었다.")
        with np.load(directory / WEIGHTS) as z:
            flp, prior = z["feature_log_prob"], z["class_log_prior"]
        tokens = json.loads(raw_v.decode("utf-8"))
        return cls({t: i for i, t in enumerate(tokens)}, flp, prior, digest)

    def score(self, docs: Sequence[Sequence[str]]) -> np.ndarray:
        """문서별 양(+) 확률. 어휘에 있는 토큰이 하나도 없어도 사전 확률로 값이 나온다. 빈 문서는 NaN."""
        out = np.full(len(docs), np.nan)
        for i, tokens in enumerate(docs):
            if tokens is None or len(tokens) == 0:
                continue
            jll = self.class_log_prior.astype(np.float64).copy()
            for t in tokens:
                j = self.vocab.get(t)
                if j is not None:
                    jll += self.feature_log_prob[:, j]
            m = jll.max()
            out[i] = np.exp(jll[1] - (m + np.log(np.exp(jll - m).sum())))
        # 연구 단계 점수는 단정밀도로 저장됐다. 동점 처리까지 같게 하려고 같은 정밀도로 맞춘다.
        return out.astype(np.float32).astype(np.float64)


def save(directory: Path, tokens: list[str], feature_log_prob: np.ndarray, class_log_prior: np.ndarray, card: dict) -> str:
    directory.mkdir(parents=True, exist_ok=True)
    np.savez(directory / WEIGHTS, feature_log_prob=feature_log_prob.astype(np.float64), class_log_prior=class_log_prior.astype(np.float64))
    (directory / VOCAB).write_text(json.dumps(tokens, ensure_ascii=False), encoding="utf-8")
    digest = hashlib.sha256((directory / WEIGHTS).read_bytes() + (directory / VOCAB).read_bytes()).hexdigest()
    (directory / CARD).write_text(json.dumps({**card, "sha256": digest}, ensure_ascii=False, indent=2), encoding="utf-8")
    return digest
