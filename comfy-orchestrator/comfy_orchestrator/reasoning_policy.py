"""Host-selected reasoning preferences for the three-stage T2I pipeline."""
from __future__ import annotations

from .parameters import OrchestratorError

KEY = "image_stage_reasoning"
DEFAULTS = {"scene": "on", "draft": "off", "review": "off", "retry": "off"}
LABELS = {"inherit": "共通設定", "off": "OFF", "on": "ON", "auto": "自動"}
BY_LABEL = {label: value for value, label in LABELS.items()}
STAGE_LABELS = {"scene": "場面解析", "draft": "初稿", "review": "照合", "retry": "再試行"}


def normalize(value=None):
    """Sparse config inherits the recommended defaults; never mutate caller data."""
    if value is None:
        return dict(DEFAULTS)
    if not isinstance(value, dict) or not set(value) <= set(DEFAULTS):
        raise OrchestratorError("llm.image_stage_reasoning の項目が不正です")
    for key, mode in value.items():
        if not isinstance(mode, str) or mode not in LABELS:
            raise OrchestratorError(f"llm.image_stage_reasoning.{key} は inherit/off/on/auto です")
    return {**DEFAULTS, **value}


def preference(settings, stage, attempt=0):
    """Return the desired mode, not an assertion about server-side thinking.

    A retry override only applies to the explicit three-stage pipeline.
    'inherit' refers to the existing common image reasoning preference.
    """
    common = settings.get("image_reasoning", "off")
    if stage not in ("scene", "draft", "review"):
        return common
    modes = normalize(settings.get(KEY))
    mode = modes["retry" if attempt else stage]
    return common if mode == "inherit" else mode
