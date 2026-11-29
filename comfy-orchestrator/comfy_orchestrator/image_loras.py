"""Host-owned, explicitly model-family-bound LoRA stacks for still images."""
from __future__ import annotations

import copy
import math

from .model_profiles import WAI_FAMILY, ANIMA_ID, NETA_ID, QWEN_ID, QWEN_FAST_ID, QWEN21_IDS
from .model_registry import safe_filename
from .parameters import OrchestratorError

KEY = "loras"
FAMILIES = {
    "sdxl": WAI_FAMILY,
    "anima": frozenset({ANIMA_ID}),
    "neta": frozenset({NETA_ID}),
    "qwen2512": frozenset({QWEN_ID, QWEN_FAST_ID}),
    "qwen21": QWEN21_IDS,
}
LABELS = {"sdxl": "SDXL / Illustrious", "anima": "Anima", "neta": "Neta Lumina",
          "qwen2512": "Qwen-Image 2512", "qwen21": "Qwen-Image 2.1"}
MAX_LORAS = 4


def family_for(workflow_id):
    return next((name for name, ids in FAMILIES.items() if workflow_id in ids), None)


def normalize_stack(value, family):
    if family not in FAMILIES or not isinstance(value, list) or len(value) > MAX_LORAS:
        raise OrchestratorError("LoRA設定は対応系列ごとに最大4件のリストで指定してください")
    result, seen = [], set()
    for item in value:
        if not isinstance(item, dict) or set(item) != {"family", "filename", "strength_model", "strength_clip"}:
            raise OrchestratorError("LoRAの設定項目が不正です")
        if item["family"] != family or not safe_filename(item["filename"]):
            raise OrchestratorError("LoRAのモデル系列またはファイル名が不正です")
        identity = item["filename"].replace(chr(92), "/").casefold()
        if identity in seen:
            raise OrchestratorError("同じLoRAを重複して選択できません")
        seen.add(identity)
        strengths = (item["strength_model"], item["strength_clip"])
        if any(type(v) not in (float, int) or not -2 <= v <= 2 or not math.isfinite(v)
               for v in strengths):
            raise OrchestratorError("LoRA強度は-2〜2の有限数で指定してください")
        if strengths == (0, 0):
            raise OrchestratorError("無効にするLoRAは一覧から解除してください")
        result.append(dict(item))
    return result


def normalize_stacks(value):
    if not isinstance(value, dict):
        raise OrchestratorError("モデル系列別LoRA設定が不正です")
    return {family: normalize_stack(stack, family) for family, stack in value.items()}


def split_options(parameters, workflow_ids):
    inputs = dict(parameters)
    if KEY not in inputs:
        return inputs, {}
    raw = inputs.pop(KEY)
    ids = set(workflow_ids)
    family = next((name for name, allowed in FAMILIES.items() if ids and ids <= allowed), None)
    stack = normalize_stack(raw, family)
    return inputs, {KEY: stack} if stack else {}


def retain_compatible(parameters, target, *, progress=None):
    stack = parameters.get(KEY, [])
    family = family_for(target)
    if not stack:
        return {}
    if family is not None and all(row["family"] == family for row in stack):
        return {KEY: copy.deepcopy(stack)}
    if progress:
        progress("LoRA: モデル系列を変更したため解除しました（元の履歴には保存されています）")
    return {}


def prepare_graph(template, stack):
    """Patch a single explicit model/CLIP source without touching VAE or fixed LoRAs."""
    if not stack:
        return template
    stack = normalize_stack(stack, stack[0]["family"])
    graph = copy.deepcopy(template)
    loaders = [(key, node) for key, node in graph.items()
               if node["class_type"] in ("CheckpointLoaderSimple", "UNETLoader")]
    if len(loaders) != 1:
        raise OrchestratorError("LoRA用の単一モデルローダーを特定できません")
    model_id, loader = loaders[0]
    model_source = [model_id, 0]
    clip_source = [model_id, 1] if loader["class_type"] == "CheckpointLoaderSimple" else None
    if clip_source is None:
        clips = [key for key, node in graph.items() if node["class_type"] == "CLIPLoader"]
        if len(clips) != 1:
            raise OrchestratorError("LoRA用の単一テキストエンコーダーを特定できません")
        clip_source = [clips[0], 0]
    existing = {node["inputs"].get("lora_name", "").replace(chr(92), "/").casefold()
                for node in graph.values() if node["class_type"] in ("LoraLoader", "LoraLoaderModelOnly")}
    if any(row["filename"].replace(chr(92), "/").casefold() in existing for row in stack):
        raise OrchestratorError("ワークフローに内蔵されたLoRAは重複指定できません")
    original = list(graph.values())
    model, clip = model_source, clip_source
    for i, row in enumerate(stack, 1):
        node_id = str(900000 + i)
        if node_id in graph:
            raise OrchestratorError("LoRA追加用のノードIDが衝突しています")
        args = {"model": model, "lora_name": row["filename"],
                "strength_model": row["strength_model"]}
        if row["strength_clip"] == 0:
            kind = "LoraLoaderModelOnly"
        else:
            kind = "LoraLoader"
            args.update(clip=clip, strength_clip=row["strength_clip"])
            clip = [node_id, 1]
        graph[node_id] = {"class_type": kind, "inputs": args}
        model = [node_id, 0]
    for node in original:
        for key, value in node["inputs"].items():
            if value == model_source:
                node["inputs"][key] = model
            elif value == clip_source:
                node["inputs"][key] = clip
    return graph
