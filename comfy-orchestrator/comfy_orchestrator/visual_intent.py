"""Model-independent visual intent for optimized T2I comparisons.

The original request and approved traits remain authoritative. All extracted
facts are fallible semantic guidance, not executable generation settings.
"""
from __future__ import annotations

import copy

from . import camera_spec, scene_constraints, structured_format
from .parameters import OrchestratorError
from .prompt_inference import check_cancel, request_validated

FACETS = ("appearance", "style", "framing")
POLICY = (
    "\nMODEL-INDEPENDENT VISUAL INTENT: In addition to the scene graph, extract separate "
    "appearance, style, and framing arrays of short facts, each with detail and basis. "
    "Appearance contains visible character features, body proportions and clothing details "
    "without implying that the camera, pose, or outfit emphasizes those features. "
    "Style contains only requested/approved rendering style, head-to-body proportions and "
    "material/texture treatment, not the aesthetic of a composition-only reference. "
    "Keep unrequested style and body proportions unspecified; do not introduce chibi, age changes, "
    "photo realism, or stylization to solve a difficult composition. Explicitly requested stylization "
    "must be retained. Framing describes which physical subject(s) should be visible, "
    "their relative placement within the image, visible body extent and meaningful boundaries. "
    "Full-body framing of a real person means head through feet of that real person, "
    "not only their reflection. When a reflection and its source should both be shown, "
    "reserve distinct readable areas within the frame, keeping the reflection confined to its surface; "
    "do not invent the need for a reflection or prescribe left/right placement without evidence. "
    "Mark plausible layout choices as inferred. Appearance/style facts must come from explicit "
    "instructions or approved traits, not inferred details or composition-only observations. "
    "The current request overrides conflicting retained defaults; never reconstruct discarded "
    "outfits or their dependent attributes. If remaining conflicting defaults cannot be resolved "
    "by the request, record uncertainty rather than combining contradictions. "
    "Exclusions are only requested exclusions or concrete "
    "scene-specific rendering failures (merged reflections, wrong limb ownership, unwanted crop); "
    "do not add unrelated style, color, background, or body-type restrictions. "
    "Keep each facet concise, omit unknowns, and return empty arrays when unspecified. "
    "Do not use model-specific tags, score tokens, or numeric generation parameters."
)


def schema():
    graph = scene_constraints.schema()
    fact = {"type": "object", "properties": {
        "detail": {"type": "string", "minLength": 1, "maxLength": 320},
        "basis": {"type": "string", "enum": list(scene_constraints.BASES)},
    }, "required": ["detail", "basis"], "additionalProperties": False}
    for field in FACETS:
        graph["properties"][field] = {"type": "array", "items": fact, "maxItems": 16}
        graph["required"].append(field)
    return graph


def validate(value, *, has_observation=False, has_approved=False):
    if not isinstance(value, dict) or not set(FACETS) <= set(value):
        raise OrchestratorError("視覚的意図の項目が不足しています")
    graph = {k: v for k, v in value.items() if k not in FACETS}
    scene_constraints.validate(graph, has_observation=has_observation, has_approved=has_approved)
    for field in FACETS:
        rows = value[field]
        if not isinstance(rows, list) or len(rows) > 16:
            raise OrchestratorError("視覚的意図の配列が不正です: " + field)
        allowed = ("explicit", "approved") if field != "framing" else scene_constraints.BASES
        for row in rows:
            if (not isinstance(row, dict) or set(row) != {"detail", "basis"}
                    or not isinstance(row["detail"], str) or not row["detail"].strip()
                    or len(row["detail"]) > 320 or row["basis"] not in allowed
                    or (row["basis"] == "approved" and not has_approved)
                    or (row["basis"] == "observed" and not has_observation)):
                raise OrchestratorError("視覚的意図の根拠・形式が不正です: " + field)
    return value


def normalize_intent(value, *, has_observation, has_approved):
    """Preserve source authority when advisory facet evidence is mislabelled."""
    if not isinstance(value, dict) or not set(FACETS) <= set(value):
        raise OrchestratorError("視覚的意図の項目が不足しています")
    graph, warnings = scene_constraints.normalize_graph(
        {k: v for k, v in value.items() if k not in FACETS},
        has_observation=has_observation, has_approved=has_approved)
    result = {**graph}
    for field in FACETS:
        rows = value[field]
        if not isinstance(rows, list) or len(rows) > 16:
            raise OrchestratorError("視覚的意図の配列が不正です: " + field)
        result[field] = []
        for index, original in enumerate(rows):
            if (not isinstance(original, dict) or set(original) != {"detail", "basis"}
                    or not isinstance(original["detail"], str) or not original["detail"].strip()
                    or len(original["detail"]) > 320 or original["basis"] not in scene_constraints.BASES):
                raise OrchestratorError("視覚的意図の形式が不正です: " + field)
            row = copy.deepcopy(original)
            basis = row["basis"]
            unavailable = ((basis == "observed" and not has_observation)
                           or (basis == "approved" and not has_approved))
            if field in ("appearance", "style") and (unavailable or basis not in ("explicit", "approved")):
                # An unsupported appearance/style claim must not be promoted
                # to a requirement or silently imported from a reference.
                warnings.append(f"{field}[{index}]: 確認できない根拠 {basis} の特徴を除外")
                scene_constraints.append_uncertainty(graph,
                    f"An unsupported {field} annotation was omitted; use only explicit request or approved traits.")
                continue
            if field == "framing" and unavailable:
                row["basis"] = "inferred"
                warnings.append(f"{field}[{index}]: 利用できない根拠 {basis} を inferred に変更")
            result[field].append(row)
    return validate(result, has_observation=has_observation, has_approved=has_approved), warnings


def plan(client, instance, *, request, character_traits, observation, reference_role,
         frame, progress=None, cancel_event=None):
    camera = camera_spec.normalize(client.settings.get("_camera_spec"))
    # This host-owned context is identical for every compiler. The LLM may
    # summarize it but never replace it.
    context = {"user_request": request, "approved_character_traits": character_traits,
               "observed_composition": observation, "reference_role": reference_role,
               "host_camera": camera, "frame": dict(frame),
               "advisory_hints": scene_constraints.advisory_hints(request, camera)}
    check_cancel(cancel_event)
    if progress:
        progress("モデル別最適化: 共通の視覚的意図を整理")
    has_observation = observation is not None
    has_approved = bool(character_traits)

    def canonicalize(value):
        data, warnings = normalize_intent(value, has_observation=has_observation, has_approved=has_approved)
        if progress:
            for warning in warnings:
                progress("視覚的意図 正規化: " + warning)
        return data, warnings

    data, warnings = request_validated(
        client, instance, scene_constraints.SCENE_POLICY + POLICY
        + scene_constraints.basis_policy(has_observation=has_observation, has_approved=has_approved),
        structured_format.serialize(context, client.settings), schema(), "image_visual_intent",
        canonicalize, progress, cancel_event, direct_answer=True, reasoning_stage="scene")
    check_cancel(cancel_event)
    if progress:
        progress(f"視覚的意図: 対象 {len(data['entities'])} / 関係 {len(data['relations'])} / "
                 f"外見 {len(data['appearance'])} / 画風 {len(data['style'])} / 構図 {len(data['framing'])}")
        for text in data["uncertainties"]:
            progress("  不明・矛盾: " + text)
    return {"version": 1, "context": context,
            "scene": {k: v for k, v in data.items() if k not in FACETS},
            "normalization_warnings": warnings,
            **{key: data[key] for key in FACETS}}
