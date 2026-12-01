"""Restore comparison controls and immutable input evidence without guessing old data."""
from __future__ import annotations

import copy
from pathlib import Path

from . import camera_spec, image_prompts, reasoning_policy, structured_format, structured_output
from .asset_store import save_snapshot
from .character_refs import validate_character_selection
from .parameters import OrchestratorError, check_param
from .prompt_profiles import T2I_PROFILE_LABELS
from .workflow_registry import split_checkpoint_option, sdxl_checkpoint_kind

# Deliberately exclude connection URLs, credentials, runtime-only fields and
# arbitrary settings. Old manifests cannot establish these values retroactively.
LLM_FIELDS = ("model", "image_reasoning", "image_stage_reasoning", "image_prompt_quality",
              "structured_input_format", "structured_output_format", "t2i_prompt_profile",
              "send_reference_to_llm")
FRAME_FIELDS = ("width", "height", "seed")
SAMPLER_FIELDS = ("steps", "cfg")


def target_key(target):
    return target["workflow_id"], target["overrides"].get("checkpoint_model") or None


def controls(manifest):
    targets = manifest["targets"]
    if not 2 <= len(targets) <= 4:
        raise OrchestratorError("比較履歴の件数が不正です")
    first = targets[0]["overrides"]
    common = {}
    for name in (*FRAME_FIELDS, *SAMPLER_FIELDS):
        if name not in first:
            raise OrchestratorError("比較履歴に " + name + " がありません")
        check_param(name, first[name])
        common[name] = first[name]
    common["camera"] = camera_spec.normalize(first.get(camera_spec.KEY))
    keys = []
    for target in targets:
        overrides = target["overrides"]
        keys.append(target_key(target))
        for name in (*FRAME_FIELDS, *SAMPLER_FIELDS):
            if name not in overrides:
                raise OrchestratorError("比較履歴に " + name + " がありません")
            check_param(name, overrides[name])
            if (name in FRAME_FIELDS or manifest["policy"] == "common") and overrides[name] != common[name]:
                raise OrchestratorError("比較履歴の共通条件が一致しません")
        if camera_spec.normalize(overrides.get(camera_spec.KEY)) != common["camera"]:
            raise OrchestratorError("比較履歴の画角が一致しません")
        split_checkpoint_option(overrides, {target["workflow_id"]})
    if len(set(keys)) != len(keys):
        raise OrchestratorError("比較履歴のモデルが重複しています")
    return common, keys


def restore_recommended(targets, original):
    """Keep the old per-model sampler values when the restored model set is retained.

    Width, height, seed and camera remain editable; never silently change the
    saved recommended values to the current registration's recommended values.
    """
    before = {target_key(t): t["overrides"] for t in original}
    if len(before) != len(targets) or set(before) != {target_key(t) for t in targets}:
        return targets
    result = copy.deepcopy(targets)
    for target in result:
        overrides = target["overrides"]
        saved = before[target_key(target)]
        for name in SAMPLER_FIELDS:
            check_param(name, saved[name])
            overrides[name] = saved[name]
        if (target["workflow_id"] == "qwen_image_2512_lightning_t2i"
                or sdxl_checkpoint_kind(overrides.get("checkpoint_model", "")) == "turbo"):
            if overrides["steps"] != 4 or overrides["cfg"] != 1:
                raise OrchestratorError("高速蒸留モデルの復元には4 Steps / CFG 1が必要です")
    return result


def llm_snapshot(settings, use_cache):
    values = {k: copy.deepcopy(settings[k]) for k in LLM_FIELDS if k in settings}
    values["use_prompt_cache"] = bool(use_cache)
    return values


def validate_llm_snapshot(values):
    if not isinstance(values, dict) or set(values) - {*LLM_FIELDS, "use_prompt_cache"}:
        raise OrchestratorError("比較履歴のLLM設定が不正です")
    if "model" in values and (not isinstance(values["model"], str) or len(values["model"]) > 1024):
        raise OrchestratorError("比較履歴のLLMモデルが不正です")
    if values.get("image_reasoning", "off") not in ("off", "on", "auto"):
        raise OrchestratorError("比較履歴の思考設定が不正です")
    if "image_stage_reasoning" in values:
        reasoning_policy.normalize(values["image_stage_reasoning"])
    if values.get("image_prompt_quality", "standard") not in ("standard", "review"):
        raise OrchestratorError("比較履歴の照合設定が不正です")
    if "structured_input_format" in values:
        structured_format.selected(values)
    if "structured_output_format" in values:
        structured_output.selected(values)
    if values.get("t2i_prompt_profile", "illustrious_v2") not in T2I_PROFILE_LABELS:
        raise OrchestratorError("比較履歴のT2Iプロファイルが不正です")
    for field in ("send_reference_to_llm", "use_prompt_cache"):
        if field in values and type(values[field]) is not bool:
            raise OrchestratorError("比較履歴の設定が不正です: " + field)
    return copy.deepcopy(values)


def capture(store, manifest, context, config, use_cache):
    """Persist the already frozen inputs once, before LLM or ComfyUI execution."""
    folder = store.root / "assets" / manifest["id"]
    folder.mkdir(parents=True, exist_ok=True)
    created = []
    def asset(path, name):
        if path is None:
            return None
        source = Path(path)
        if source.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp"):
            raise OrchestratorError("比較素材の画像形式が不正です")
        target = folder / (name + source.suffix.lower())
        save_snapshot(source, target, store.history.data / "asset_pool")
        created.append(target)
        return target.name
    traits = context["character_traits"]
    analysis = context["character_analysis"]
    refs = context["character_references"]
    if refs or analysis is not None or traits is not None:
        validate_character_selection(refs, analysis, traits)
    try:
        snapshot = {
            "composition_image": asset(context["composition_image"], "composition"),
            "character_references": [asset(path, f"character_{i}") for i, path in enumerate(refs)],
            "character_traits": traits, "character_analysis": copy.deepcopy(analysis),
            "llm_settings": llm_snapshot(config.get("llm", {}), use_cache),
        }
        # Validate both before committing the context and on read.
        validate_llm_snapshot(snapshot["llm_settings"])
        manifest["input_snapshot"] = snapshot
        store.save(manifest)
    except Exception:
        manifest.pop("input_snapshot", None)
        for path in created:
            path.unlink(missing_ok=True)
        raise


def restore_context(store, manifest):
    """New groups have their own snapshots; completed old groups use linked entries.

    An old failed group without linked entries does not establish whether
    character/visual inputs were used. Return None rather than inventing them.
    """
    if "input_snapshot" in manifest:
        snapshot = manifest["input_snapshot"]
        if not isinstance(snapshot, dict) or set(snapshot) != {
            "composition_image", "character_references", "character_traits", "character_analysis", "llm_settings"
        }:
            raise OrchestratorError("比較履歴の入力スナップショットが不正です")
        folder = (store.root / "assets" / manifest["id"]).resolve()
        if not folder.is_relative_to((store.root / "assets").resolve()):
            raise OrchestratorError("比較素材の保存先が不正です")
        def path_for(name):
            if name is None:
                return None
            if (not isinstance(name, str) or Path(name).name != name or
                    "/" in name or "\\" in name or ":" in name):
                raise OrchestratorError("比較素材の保存名が不正です")
            path = (folder / name).resolve()
            if not path.is_relative_to(folder) or not path.is_file():
                raise OrchestratorError("比較履歴の保存素材が見つかりません: " + name)
            return path
        names = snapshot["character_references"]
        if not isinstance(names, list) or len(names) > 4 or any(n is None for n in names):
            raise OrchestratorError("比較履歴のキャラ素材が不正です")
        context = {"composition_image": path_for(snapshot["composition_image"]),
                   "character_references": tuple(path_for(name) for name in names),
                   "character_traits": snapshot["character_traits"],
                   "character_analysis": copy.deepcopy(snapshot["character_analysis"])}
        llm = validate_llm_snapshot(snapshot["llm_settings"])
        warnings = []
    else:
        entry = next((e for e in store.history.comparison_entries(manifest["id"])
                      if e.request_text == manifest["request"] and type(e.comparison_index) is int
                      and 0 <= e.comparison_index < len(manifest["targets"])
                      and e.workflow_id == manifest["targets"][e.comparison_index]["workflow_id"]), None)
        warnings = ["旧履歴のLLM・思考・入出力形式の設定は未記録のため現在値を維持します"]
        if entry is None:
            warnings.append("元のキャラ特徴・構図参考の有無は復元できません")
            return None, {}, warnings
        context = {"composition_image": entry.composition_image,
                   "character_references": entry.character_references,
                   "character_traits": entry.character_traits,
                   "character_analysis": copy.deepcopy(entry.character_analysis)}
        llm = {}
    paths = [context["composition_image"], *context["character_references"]]
    if any(path is not None and not path.is_file() for path in paths):
        raise OrchestratorError("比較履歴の参照素材が見つかりません")
    if context["character_traits"] is not None or context["character_references"] or context["character_analysis"] is not None:
        validate_character_selection(context["character_references"], context["character_analysis"], context["character_traits"])
    return context, llm, warnings


def replay_targets(manifest):
    """New run, exact saved prompts and numeric parameters; never re-use job IDs."""
    controls(manifest)
    targets = []
    for source in manifest["targets"]:
        params = source.get("parameters")
        if not isinstance(params, dict):
            raise OrchestratorError("全モデルの実行用プロンプトが保存された比較履歴を選択してください")
        workflow = source["workflow_id"]
        clean, camera = camera_spec.split(params, {workflow})
        clean, _ = image_prompts.split_saved(clean, workflow)
        image_prompts.active_pair(clean)
        for name in (*FRAME_FIELDS, *SAMPLER_FIELDS):
            if name not in params:
                raise OrchestratorError("比較履歴の実行設定が不足しています: " + name)
            check_param(name, params[name])
        if any(params[name] != source["overrides"][name] for name in (*FRAME_FIELDS, *SAMPLER_FIELDS)):
            raise OrchestratorError("比較履歴の実行設定と比較条件が一致しません")
        if camera != camera_spec.normalize(source["overrides"].get(camera_spec.KEY)):
            raise OrchestratorError("比較履歴の実行画角が一致しません")
        if params.get("checkpoint_model") != source["overrides"].get("checkpoint_model"):
            raise OrchestratorError("比較履歴の実行モデルが一致しません")
        targets.append({"label": source["label"], "workflow_id": workflow,
                        "overrides": copy.deepcopy(source["overrides"]), "status": "pending",
                        "parameters": copy.deepcopy(params), "prompt_profile": source.get("prompt_profile")})
    return targets
