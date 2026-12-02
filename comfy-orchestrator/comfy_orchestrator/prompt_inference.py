"""Shared structured local-LLM request construction, parsing and validated inference.

Model-specific prompt policies and semantic validators live in their callers.
Token limits are delegated to LM Studio; context metadata is advisory for batching.
"""
from __future__ import annotations

import json
import re

from .parameters import OrchestratorError
from . import structured_output, reasoning_policy


IMAGE_REASONING_LABELS = {"off": "OFF", "on": "ON", "auto": "自動"}
IMAGE_REASONING_BY_LABEL = {label: key for key, label in IMAGE_REASONING_LABELS.items()}


def image_reasoning_option(client, preference=None):
    """Return only an actual capability advertised by the loaded model."""
    if preference is None:
        preference = client.settings.get("image_reasoning", "off")
    options = getattr(client, "_reasoning_options", ())
    if preference == "off":
        return "off" if "off" in options else None
    if preference == "on":
        default = getattr(client, "_reasoning_default", None)
        if "on" in options:
            return "on"
        if default in ("low", "medium", "high") and default in options:
            return default
        return next((effort for effort in ("medium", "low", "high") if effort in options), None)
    return None


def image_reasoning_description(client, preference=None):
    if preference is None:
        preference = client.settings.get("image_reasoning", "off")
    option = image_reasoning_option(client, preference)
    if option == "off":
        return "思考OFF（LM Studio native API）"
    if option is not None:
        return f"思考ON ({option} / LM Studio native API)"
    if preference == "auto":
        return "思考自動（モデル既定）"
    return f"思考{preference.upper()}指定非対応（モデル既定・従来の構造化出力）"


def token_policy_description(client):
    context = getattr(client, "loaded_context_length", None)
    actual = f"{context:,} tokens" if type(context) is int and context > 0 else "取得不可"
    return f"出力上限: LM Studio管理 / コンテキスト長: {actual}"


def planning_batch_size(client, *, maximum, context_per_cut):
    """A conservative cut-count heuristic, never an inference token limit.

    Without reported context metadata, retain the existing maximum batch size.
    The server determines the actual input/output budget in either case.
    """
    context = getattr(client, "loaded_context_length", None)
    if type(context) is not int or context <= 0:
        return maximum
    return max(1, min(maximum, context // context_per_cut))


def structured_payload(instance_id, messages, name, schema, *, temperature=0.2):
    """Construct JSON requests without overriding the server output budget."""
    return {
        "model": instance_id,
        "messages": messages,
        "stream": False,
        "temperature": temperature,
        "response_format": {"type": "json_schema", "json_schema": {"name": name, "schema": schema}},
    }


def check_final_reply(result, label, budget="出力上限: LM Studio管理"):
    """Fail once for missing or truncated final answers, not a schema retry."""
    choices = result.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    message = choice.get("message")
    if isinstance(message, dict) and not str(message.get("content") or "").strip():
        raise OrchestratorError(
            f"{label}: 最終回答が空です。LM StudioのReasoning、コンテキスト長、"
            f"出力上限を確認してください。（{budget}、同じ推論は再試行しません）"
        )
    if choice.get("finish_reason") == "length":
        raise OrchestratorError(
            f"{label}: LM Studioが長さ制限で回答を打ち切りました。"
            f"コンテキスト長と出力上限を確認してください。（{budget}、同じ推論は再試行しません）"
        )


def read_json_reply(result: dict, label: str) -> dict:
    """Validate an LM Studio structured response without trusting its content."""
    check_final_reply(result, label)
    choices = result.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise OrchestratorError(f"LM Studioの{label}応答形式が不正です")
    message = choices[0].get("message")
    raw = message.get("content") if isinstance(message, dict) else None
    if not isinstance(raw, str):
        raise OrchestratorError(f"LM Studioの{label}がJSON文字列を返しませんでした")
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise OrchestratorError(f"LM Studioの{label}のJSONを解析できません: {raw[:150]}") from exc
    if not isinstance(parsed, dict):
        raise OrchestratorError(f"LM Studioの{label}はJSONオブジェクトが必要です")
    return parsed


def check_cancel(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        from .jobs import JobCancellationRequested
        raise JobCancellationRequested("H3プロンプト計画を中止しました")


def _read_output_reply(result, label, mode, prepared, *, schema_view=None):
    if mode == "json":
        return read_json_reply(result, label)
    choices = result.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    message = choice.get("message")
    raw = message.get("content") if isinstance(message, dict) else None
    return structured_output.decode(raw, prepared, schema_view=schema_view)


def request_compatible(settings, payload, label, *, send, progress=None,
                       cancel_event=None, validator=None):
    """Keep legacy compatible JSON requests unchanged; enable TOON on opt-in."""
    from types import SimpleNamespace
    from .llm_usage import inference_attempt, mark_validation
    mode = structured_output.wire_format(settings)
    check = validator or (lambda value: value)
    if mode == "toon":
        meta = payload["response_format"]["json_schema"]
        messages = payload["messages"]
        if [item.get("role") for item in messages] != ["system", "user"]:
            raise OrchestratorError("TOON対応の構造化メッセージ形式が不正です")
        return request_validated(
            SimpleNamespace(settings=settings), payload["model"], messages[0]["content"],
            messages[1]["content"], meta["schema"], meta["name"], check,
            progress, cancel_event, sender=send, temperature=payload["temperature"], label=label)
    check_cancel(cancel_event)
    with inference_attempt(1, "json") as telemetry:
        reply = send(settings, "/v1/chat/completions", payload)
        check_cancel(cancel_event)
        try:
            check_final_reply(reply, label)
        except OrchestratorError:
            mark_validation(telemetry, "invalid", "incomplete")
            raise
        kind = "decode"
        try:
            value = read_json_reply(reply, label)
            kind = "domain"
            value = check(value)
        except OrchestratorError:
            mark_validation(telemetry, "invalid", kind)
            raise
        mark_validation(telemetry, "valid")
        return value


def request_validated(client, instance_id, system, user_content, response_schema, name, validator, progress=None,
           cancel_event=None, *, translation_chars=None, direct_answer=False,
           sender=None, temperature=None, label=None, reasoning_stage=None, schema_view=None):
    from .lmstudio import _request
    from .llm_usage import inference_attempt, inference_purpose, mark_validation
    send = _request if sender is None else sender
    output_policy = structured_output.selected(client.settings)
    initial_mode = structured_output.wire_format(client.settings)
    recovery = output_policy == "toon_recover"
    prepared = structured_output.prepare(response_schema) if initial_mode == "toon" else None
    # Translation always opts out of reasoning when supported. Still-image
    # planning and rewriting use the user preference; video stays unchanged.
    translating = translation_chars is not None
    budget = token_policy_description(client)
    # Resolve reasoning per attempt; a format repair need not repeat the
    # expensive deliberation used for the original scene graph.
    staged = reasoning_stage in ("scene", "draft", "review") and direct_answer and not translating
    label = label or (name if direct_answer else "H3 " + name)
    actual_temperature = (0.0 if translating else 0.2) if temperature is None else temperature
    if translating:
        # Keep direct translation and reasoning-off policy, but do not impose
        # an output limit derived from source character count.
        system += "\nTranslate directly. Return only the completed JSON object; no analysis, discussion or alternatives."
    # Format instructions are constructed independently of the reasoning
    # route, which may change between a first attempt and its repair.
    toon_policy = structured_output.policy(response_schema) if initial_mode == "toon" else None
    if initial_mode == "toon" and progress:
        progress(f"LLM出力: TOON（{name} / 厳格デコード・Schema検証"
                 + (" / JSON復旧可）" if recovery else "）"))
    feedback = ""
    for attempt in range(3 if recovery else 2):
        check_cancel(cancel_event)
        recovering = recovery and attempt == 2
        output_mode = "json" if recovering else initial_mode
        requested = ("off" if translating else
                     reasoning_policy.preference(client.settings, reasoning_stage if staged else None, attempt)
                     if direct_answer else None)
        reasoning = image_reasoning_option(client, requested) if requested is not None else None
        native = reasoning is not None
        attempt_system = system
        if direct_answer and not translating:
            # A prompt hint is not a guarantee of disabled reasoning.
            short = reasoning == "off" or (staged and requested == "off")
            attempt_system += ("\nAnswer directly. Return only the completed JSON; no analysis or alternatives."
                               if short else
                               "\nReturn only the completed JSON as the final answer; no commentary outside JSON.")
        if output_mode == "toon":
            attempt_system += toon_policy
        elif native:
            attempt_system += ("\nRequired JSON schema (return an object matching it):\n" +
                               json.dumps(response_schema, ensure_ascii=False))
        if progress and requested is not None and (attempt == 0 or staged):
            method = image_reasoning_description(client, requested)
            stage_label = (reasoning_policy.STAGE_LABELS["retry" if attempt else reasoning_stage]
                           if staged else name)
            progress(f"画像プロンプト [{stage_label}]: {method} / {budget}" if not translating
                     else f"H3 {name}: {method} / {budget}")
        # Store requested and actual transmitted control separately. NULL is
        # unknown/model default, not OFF.
        with inference_attempt(attempt + 1, output_mode,
                               reasoning_stage=("retry" if attempt else reasoning_stage) if staged else None,
                               reasoning_requested=requested, reasoning_control=reasoning) as telemetry, inference_purpose(name):
            try:
                if native:
                    reply = send(client.settings, "/api/v1/chat", {
                        "model": instance_id, "system_prompt": attempt_system + feedback,
                        "input": user_content, "stream": False, "store": False,
                        "reasoning": reasoning, "temperature": actual_temperature,
                    })
                    output = reply.get("output")
                    if not isinstance(output, list):
                        raise OrchestratorError("LM Studioのnative chat応答形式が不正です")
                    content = "\n".join(item["content"] for item in output
                                        if isinstance(item, dict) and item.get("type") == "message"
                                        and isinstance(item.get("content"), str))
                    stats = reply.get("stats", {})
                    reasoning_tokens = stats.get("reasoning_output_tokens", 0) if isinstance(stats, dict) else 0
                    if any(isinstance(item, dict) and item.get("type") == "reasoning"
                           and item.get("content") for item in output):
                        reasoning_tokens = reasoning_tokens or "あり"
                    # Do not use reasoning as the answer. Accept only a complete
                    # JSON object, optionally inside a single whole-output fence.
                    fenced = re.fullmatch(r"\s*\x60{3}(?:json)?\s*(.*?)\s*\x60{3}\s*", content, re.S | re.I)
                    if fenced and output_mode == "json":
                        content = fenced.group(1)
                    reply = {"choices": [{"message": {"content": content,
                                                       "reasoning_content": bool(reasoning_tokens)}}]}
                else:
                    payload = structured_payload(
                        instance_id, [{"role": "system", "content": attempt_system + feedback},
                                      {"role": "user", "content": user_content}], name, response_schema,
                        temperature=actual_temperature,
                    )
                    if output_mode == "toon":
                        payload.pop("response_format")
                    reply = send(client.settings, "/v1/chat/completions", payload)
            except OrchestratorError as exc:
                raise OrchestratorError(
                    f"{label}（試行{attempt+1} / {budget}）: {exc}"
                ) from exc
            check_cancel(cancel_event)
            try:
                check_final_reply(reply, label, budget)
            except OrchestratorError:
                mark_validation(telemetry, "invalid", "incomplete")
                raise
            kind = "decode"
            try:
                parsed = _read_output_reply(reply, label, output_mode, prepared, schema_view=schema_view)
                if recovering:
                    parsed = structured_output.validate_value(parsed, prepared[1], "JSON",
                                                              schema_view=schema_view)
                kind = "domain"
                value = validator(parsed)
            except OrchestratorError as exc:
                if isinstance(exc, structured_output.SchemaError):
                    kind = "schema"
                mark_validation(telemetry, "invalid", kind)
                if attempt == 1 and recovery and kind in ("decode", "schema"):
                    feedback = ("\nJSON RECOVERY: The previous TOON attempts were invalid. "
                                "Return the full answer as one valid JSON object matching the original schema. "
                                "Do not output TOON or commentary.")
                    if progress:
                        progress(f"LLM出力: {name} のTOONが2回失敗。JSONで1回復旧します: " + str(exc)[:220])
                    continue
                if attempt:
                    if initial_mode == "json":
                        raise
                    suffix = "（JSON復旧も失敗）" if recovering else (
                        "（TOON厳格モード: 出力形式をTOON + JSON復旧またはJSONに変更できます）"
                        if not recovery else "")
                    if type(exc) in (OrchestratorError, structured_output.DecodeError, structured_output.SchemaError):
                        raise type(exc)(f"{label}: {exc}{suffix}") from exc
                    raise
                feedback = ("\nCorrect the invalid structured output and return the complete "
                            + output_mode.upper() + " again. Validation error: " + str(exc)[:220])
                if output_mode == "toon":
                    feedback += structured_output.retry_hint(exc)
                if progress:
                    progress(("画像: " if direct_answer else "H3: ") + "プロンプト形式を1回修正します"
                             + f" [{name} / {output_mode.upper()}]: " + str(exc)[:220])
            else:
                mark_validation(telemetry, "valid")
                if recovering and progress:
                    progress(f"LLM出力: {name} をJSONで復旧しました（設定は変更しません）")
                return value
