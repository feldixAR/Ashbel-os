"""
AI model registry — capabilities, cost, routing weights.
All routing decisions reference this file.
"""
from dataclasses import dataclass, field
from typing import List


@dataclass(frozen=True)
class ModelConfig:
    key:                str
    provider:           str          # disabled metadata; live OpenAI uses provider receipt
    model_id:           str
    cost_per_1k_input:  float        # USD
    cost_per_1k_output: float        # USD
    quality_score:      int          # 1–10
    speed_score:        int          # 1–10
    context_window:     int          # tokens
    best_for:           List[str]    = field(default_factory=list)


# Generic routing is intentionally unavailable. The approved OpenAI specialist
# adapter is separate and requires its configured model and pilot guard.
# Do not advertise legacy provider metadata as an executable model catalogue.
DEFAULT_MODEL_KEY = "review_required"
FALLBACK_MODEL_KEY = DEFAULT_MODEL_KEY
MODEL_REGISTRY: dict[str, ModelConfig] = {
    DEFAULT_MODEL_KEY: ModelConfig(
        key=DEFAULT_MODEL_KEY, provider="disabled", model_id="review_required",
        cost_per_1k_input=0, cost_per_1k_output=0,
        quality_score=0, speed_score=0, context_window=0,
    ),
}
TASK_MODEL_MAP: dict[str, str] = {}
FALLBACK_CHAIN: dict[str, list[str]] = {}
