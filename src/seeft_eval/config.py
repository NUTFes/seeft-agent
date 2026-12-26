"""scoring_config.yaml の読み込みと検証。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

DEFAULT_CONFIG = Path(__file__).with_name("scoring_config.yaml")


class _Strict(BaseModel):
    # 項目名の書き間違いが、黙って既定値に落ちるのを防ぐ
    model_config = ConfigDict(extra="forbid", frozen=True)


class WishParams(_Strict):
    max_load_ratio: float = Field(ge=0, lt=1)


class BreakParams(_Strict):
    block_len_slots: int = Field(gt=0)
    min_blocks: int = Field(gt=0)


class BreakFairnessParams(_Strict):
    target_slots: int = Field(gt=0)
    low_pct: float = Field(ge=0, le=100)
    gini_weight: float = Field(ge=0)
    floor_weight: float = Field(ge=0)

    @model_validator(mode="after")
    def _sum_to_one(self):
        if abs(self.gini_weight + self.floor_weight - 1) > 1e-9:
            raise ValueError("gini_weight + floor_weight は 1 にする")
        return self


class WarpParams(_Strict):
    move_slots: int = Field(gt=0)
    unspecific_places: list[str]
    near_places: dict[str, list[str]]
    exempt_same_bureau_event: bool
    event_keywords: list[str]


class FatigueParams(_Strict):
    max_consecutive_slots: int = Field(gt=0)
    over_limit_score: float = Field(ge=0, le=1)
    zero_at_slots: int = Field(gt=0)

    @model_validator(mode="after")
    def _zero_after_limit(self):
        if self.zero_at_slots <= self.max_consecutive_slots:
            raise ValueError("zero_at_slots は max_consecutive_slots より大きくする")
        return self


class StintParams(_Strict):
    min_slots: int = Field(gt=0)
    exempt_keywords: list[str]


class ScoringConfig(_Strict):
    wish: WishParams
    break_: BreakParams = Field(alias="break")
    break_fairness: BreakFairnessParams
    warp: WarpParams
    fatigue: FatigueParams
    stint: StintParams
    weights: dict[str, float]

    @model_validator(mode="after")
    def _check_weights(self):
        from .soft_scores import SCORERS
        if set(self.weights) != set(SCORERS):
            raise ValueError(f"weights の項目は {sorted(SCORERS)} にする")
        if min(self.weights.values()) < 0:
            raise ValueError("weights に負の値がある")
        if abs(sum(self.weights.values()) - 100) > 1e-6:
            raise ValueError(f"weights の合計は 100 にする(現在 {sum(self.weights.values())})")
        return self

    @property
    def hash(self) -> str:
        """どの設定で採点したかを結果に残すための短いハッシュ。"""
        dumped = json.dumps(self.model_dump(by_alias=True), ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(dumped.encode()).hexdigest()[:12]


def load_config(path: str | Path = DEFAULT_CONFIG) -> ScoringConfig:
    with open(path, encoding="utf-8") as f:
        return ScoringConfig.model_validate(yaml.safe_load(f))
