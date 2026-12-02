"""Qwen-Image 2.1 instruction editing against a frozen image.

A native edit is not a T2I prompt pair: the image model receives the source
pixels and a single instruction. The LLM cannot choose any generation setting.
"""
from __future__ import annotations

import re

from . import edit_scope, image_prompts, structured_format, prompt_lexicon
from .model_profiles import QWEN21_EDIT_ID
from .parameters import OrchestratorError
from .prompt_inference import check_cancel, request_validated

# Nonempty draft sentinel for the existing validated-plan contract. Never submit.
PENDING_PROMPT = "Keep <image1> unchanged."


def pending(parameters):
    return parameters.get("positive_prompt", "").strip() == PENDING_PROMPT


POLICY = edit_scope.SCOPE_POLICY


def plan(draft, instruction, *, visual=False, on_observation=None):
    if draft.workflow_id != QWEN21_EDIT_ID:
        raise OrchestratorError("ネイティブ画像編集の方式が不正です")
    if not isinstance(instruction, str) or not instruction.strip() or len(instruction) > 2000:
        raise OrchestratorError("修正指示を1～2000文字で入力してください")
    instruction = instruction.strip()
    check_cancel(draft.controller.cancel_event)
    observation = None
    cache_hit = False
    schema = edit_scope.scope_schema()
    payload = {"latest_instruction": instruction, "source": "<image1>",
               "visual_observation": None}

    def validate(reply):
        canonical, warnings, unavailable = edit_scope.normalize_scope_diagnostics(reply)
        scope = edit_scope.validate_scope(canonical, observation)
        pair = image_prompts.pair({"positive_prompt": edit_scope.compile_positive(scope, observation),
                                   "negative_prompt": scope["negative_prompt"]})
        if pending(pair):
            raise OrchestratorError("修正指示が実行プロンプトに反映されていません")
        if "<image1>" not in pair["positive_prompt"]:
            raise OrchestratorError("ネイティブ編集では入力画像 <image1> を明示してください")
        if any(label != "<image1>" for label in re.findall(r"<image\d+>", pair["positive_prompt"])):
            raise OrchestratorError("ネイティブ編集の入力画像は1枚です")
        if prompt_lexicon.positive_command_in_negative(pair["negative_prompt"]):
            raise OrchestratorError("ネイティブ編集: 必要な描画条件をNegativeではなくPositiveに記述してください")
        # Derive the report from the same executable scope, rather than
        # accepting a separate possibly inconsistent prompt/plan pair.
        report = edit_scope.report_fields(scope)
        report["report_warnings"].extend(warnings)
        report["report_unavailable"].extend(unavailable)
        for warning in warnings:
            draft.controller.note("画像調整: " + warning)
        report.update(instruction=instruction, mode=QWEN21_EDIT_ID,
                      source_name=draft.base_name, observation=observation, denoise=None,
                      prompt_changed=any(pair[key] != draft.parameters.get(key) for key in image_prompts.FIELDS),
                      format_changes={}, edit_scope=scope,
                      observation_cache_hit=cache_hit, spatial_plan_version=edit_scope.VERSION)
        return {**draft.parameters, **pair}, report

    def run(client, instance):
        nonlocal observation, cache_hit
        if visual:
            observation, cache_hit = draft.edit_observation_cache.get_or_observe(
                client, instance, draft.base_image, progress=draft.controller.note,
                cancel_event=draft.controller.cancel_event)
            payload["visual_observation"] = observation
            if on_observation is not None:
                on_observation(observation)
        draft.controller.note("画像調整: 直接変更・連動変更・編集前後の空間関係・維持範囲を整理し、編集命令を作成")
        return request_validated(
            client, instance, POLICY,
            structured_format.serialize(payload, draft.controller.config.get("llm", {})),
            schema, "image_adjust_native_edit", validate,
            draft.controller.note, draft.controller.cancel_event, direct_answer=True, temperature=0,
            schema_view=edit_scope.scope_schema_view)

    result = draft._session(run, visual=True) if visual else draft._session(run)
    check_cancel(draft.controller.cancel_event)
    return result
