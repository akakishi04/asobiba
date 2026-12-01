"""Conservative model-facing vocabulary and paired-prompt checks.

Rules cover recognizable, unambiguous wording; they are not a learned tag
dictionary or a general semantic parser. Never change stored or edited prompts.
"""
from __future__ import annotations

import re

from . import camera_spec
from .parameters import OrchestratorError, check_param

POLICY = (
    "\nMODEL-FACING VOCABULARY AND POLARITY: Internal analysis field names and coordinates "
    "(azimuth, elevation, relation IDs, evidence basis) are not visual tags. Use the "
    "actual observable camera view, or let the host add its selected camera wording. "
    "Describe a single continuous scene unless multiple panels were requested. A visible "
    "reflection is part of that scene, not a separate view or a character sheet. "
    "Preserve distinct appearance facts in both formats: hairstyle, base and tip colors, "
    "face, expression, visible proportions, clothing and accessories. Do not turn line "
    "style into body shape or turn an attribute into camera emphasis. "
    "Use compact recognizable tags (e.g. twintails) for tag-driven models and coherent "
    "visual prose for natural-language models. Do not invent a hair gradient, gaze, "
    "style, or other attribute merely to match a tag vocabulary. "
    "Negative conditioning describes unwanted visual content only. NEVER place desired "
    "visibility, matching reflections, pose, gaze, anatomy, or clothing there as "
    "affirmative instructions. For example 'Ensure the reflection matches the person' "
    "belongs in Positive; 'mismatched reflection' describes an unwanted artifact. "
    "Check both representations against the original request and each other. Preserve "
    "explicit exclusions, including requested omissions; do not ban generic lighting, "
    "background or style without support. Treat lexical warnings as possible mismatches, "
    "not instructions to invent missing features."
)

# Exact, standalone aliases. No substring removal or arbitrary rewriting of
# weights, names, quoted text, or user-defined LoRA trigger phrases.
_WAI_TAGS = {
    "twin tails": ("twintails",),
    "twin-tails": ("twintails",),
    "long twin tails": ("long hair", "twintails"),
    "long twin-tails": ("long hair", "twintails"),
    "twin tails hairstyle": ("twintails",),
}
_CAMERA_TAGS = {
    "left azimuth": ("azimuth", "left"),
    "left azimuth angle": ("azimuth", "left"),
    "right azimuth": ("azimuth", "right"),
    "right azimuth angle": ("azimuth", "right"),
    "front azimuth": ("azimuth", "front"),
    "front azimuth angle": ("azimuth", "front"),
    "rear azimuth": ("azimuth", "back"),
    "rear azimuth angle": ("azimuth", "back"),
    "back azimuth": ("azimuth", "back"),
    "low elevation": ("elevation", "low"),
    "low camera elevation": ("elevation", "low"),
    "high elevation": ("elevation", "high"),
    "high camera elevation": ("elevation", "high"),
    "level elevation": ("elevation", "level"),
    "level camera elevation": ("elevation", "level"),
}
_POSITIVE = "positive_prompt"
_NEGATIVE = "negative_prompt"


def _normalize_tags(text, profile, spec):
    parts = camera_spec._split_tags(text)
    out, introduced = [], set()
    changed = False
    # Only deduplicate terms created by our mapping, not intentional repeats
    # or weighted phrases already present in the authored prompt.
    originals = {part.casefold() for part in parts}
    for part in parts:
        key = part.casefold()
        if key in _CAMERA_TAGS:
            field, value = _CAMERA_TAGS[key]
            terms = (camera_spec.OPTIONS[field][spec.get(field, value)][1],)
        elif profile in ("sdxl_tags_v2", "sdxl_turbo_tags_v1") and key in _WAI_TAGS:
            terms = _WAI_TAGS[key]
        else:
            out.append(part)
            continue
        changed = True
        for term in terms:
            lower = term.casefold()
            if lower not in originals and lower not in introduced:
                out.append(term)
                introduced.add(lower)
    return ", ".join(out) if changed else text


def normalize_pairs(pairs, *, profile=None, camera=None):
    """Rewrite only exact aliases and clearly camera-related natural clauses."""
    spec = camera_spec.normalize(camera)
    tags = _normalize_tags(pairs["tags"][_POSITIVE], profile, spec)
    natural = camera_spec.normalize_internal_prose(pairs["natural"][_POSITIVE], spec)
    check_param(_POSITIVE, tags)
    check_param(_POSITIVE, natural)
    if not tags.strip() or not natural.strip():
        raise OrchestratorError("語彙変換後のPositiveが空です")
    if tags == pairs["tags"][_POSITIVE] and natural == pairs["natural"][_POSITIVE]:
        return pairs
    return {"tags": {**pairs["tags"], _POSITIVE: tags},
            "natural": {**pairs["natural"], _POSITIVE: natural}}


# Match affirmative commands at clause boundaries, not references to signs or
# quoted dialogue. Negative commands such as "Ensure no extra limbs" or
# "Make sure the reflection does not merge" must not be mistaken for positives.
_COMMAND = re.compile(r"^(?:please\s+)?(?:ensure(?:\s+that)?|make sure(?:\s+that)?|show|include|keep|frame)\s+(.+)$", re.I)
_NEGATED = re.compile(r"\b(?:no|not|never|avoid|prevent|without|absence|exclude|missing|mismatched|unwanted)\b", re.I)
_AFFIRMATIVE = re.compile(r"\b(?:matches?|matching|is clearly visible|are clearly visible|remains? distinct|stays? inside|is intact|are intact)\b", re.I)


def positive_command_in_negative(text):
    for clause in re.split(r"[.!?;\n]+", text):
        match = _COMMAND.match(clause.strip())
        if not match:
            continue
        rest = match.group(1)
        # "Ensure [reflection] matches ... without being fused" is still
        # affirmative. Negation before the desired predicate is different.
        affirmative = _AFFIRMATIVE.search(rest)
        if affirmative and not _NEGATED.search(rest[:affirmative.start()]):
            return True
        if not _NEGATED.search(rest):
            return True
    return False


_CONCEPTS = {
    "視線: カメラ": r"\b(?:look(?:s|ing)?|gaz(?:e|es|ing))\s+(?:(?:directly|straight)\s+)?(?:at|towards?|into)\s+(?:the\s+)?(?:viewer|camera)\b|\beye contact with (?:the )?(?:viewer|camera)\b",
    "視線: 自分の反射": r"\b(?:look(?:s|ing)?|gaz(?:e|es|ing))\s+(?:at|towards?|into)\s+(?:(?:her|his|their)\s+)?(?:own\s+)?reflection\b",
    "鏡": r"\bmirrors?\b",
    "鏡像": r"\b(?:reflection|reflected image|mirror image|reflected figure)\b",
    "全身": r"\b(?:full[- ]body|entire body|head to toe|head[- ]to[- ]foot)\b",
    "足先": r"\b(?:feet (?:are )?visible|including (?:both |her |his |their )?feet|head to toe)\b",
    "ツインテール": r"\b(?:twin[- ]?tails|twintails)\b",
    "髪のグラデーション": r"\b(?:gradient hair|hair gradient|hair transitions?|transitioning to|fading to|ombre hair)\b",
    "小さな顎": r"\b(?:small|petite|delicate)\s+(?:chin|jawline|jaw line)\b",
    "丸い顔": r"\bround(?:ed)?\s+(?:face|facial features)\b",
    "小さな胸": r"\b(?:small chest|small breasts|small bust)\b",
    "小柄": r"\b(?:petite(?: build| frame)?|small[- ]build|small frame|small stature)\b",
    "細身": r"\b(?:slender|slim)(?: build| frame| figure)?\b",
    "眠そうな表情": r"\b(?:sleepy|drowsy)(?: expression| eyes| look)?\b",
}
_COLORS = r"white|black|blond(?:e)?|brown|red|blue|green|purple|pink|silver|gray|grey|orange|yellow"
_COLOR_TERMS = {
    part: re.compile(r"\b(" + _COLORS + r")\s+" + part + r"\b|\b" + part
                     + r"\s+(?:is|are|of)\s+(" + _COLORS + r")\b", re.I)
    for part in ("hair", "eyes")
}
# Multiple colors/subjects, local highlights and negated attributes make a
# lexical color judgment unsafe. In such cases leave it to semantic review.
_COMPLEX_COLOR = re.compile(r"\b(?:gradient|ombre|multicolored|multicoloured|two[- ]tone|streaks?|highlights?|tips?|heterochromia|transitioning|fading|not|without|no)\b", re.I)
# Near-neighbor color vocabulary can be paraphrased legitimately.
_CLOSE_COLORS = ({"white","silver","gray"}, {"red","pink","orange"},
                 {"blue","purple"}, {"blond","yellow","orange","brown"})


def _colors(text, field):
    if _COMPLEX_COLOR.search(text):
        return set()
    values = set()
    for a, b in _COLOR_TERMS[field].findall(text):
        color = (a or b).casefold()
        values.add({"blonde":"blond", "grey":"gray"}.get(color, color))
    return values


def _single_subject(scene):
    if not isinstance(scene, dict):
        return False
    rows = scene.get("entities")
    return isinstance(rows, list) and sum(
        isinstance(row, dict) and row.get("kind") == "subject" for row in rows) == 1


def semantic_warnings(pairs, *, camera=None):
    """Possible omissions, not proof of contradiction (synonyms may differ)."""
    if not {"tags", "natural"} <= set(pairs):
        return []
    a, b = (pairs[k][_POSITIVE] for k in ("tags", "natural"))
    warnings = []
    for label, expression in _CONCEPTS.items():
        if label == "全身" and camera_spec.normalize(camera).get("shot_size") == "full":
            continue  # the host is authoritative and appends the framing
        first, second = bool(re.search(expression, a, re.I)), bool(re.search(expression, b, re.I))
        if first != second:
            warnings.append(f"{label}: {'タグ' if first else '自然文'}側だけで認識。元指示との一致を確認")
    for field in ("hair", "eyes"):
        first, second = _colors(a, field), _colors(b, field)
        if len(first) == len(second) == 1 and first != second:
            warnings.append(f"{field}色: タグと自然文で色の表現が異なる。元の外見指定を確認")
    for term in ("soft impression", "curvy lines"):
        if term in {part.casefold() for part in camera_spec._split_tags(a)}:
            warnings.append(f"タグ {term}: 画風・顔立ち・体型のどれかを元指示に沿って具体化")
    return warnings


def validate_pairs(pairs, *, scene=None):
    """Reject only clear polarity and single-subject color conflicts."""
    for fmt in ("tags", "natural"):
        negative = pairs[fmt][_NEGATIVE]
        if positive_command_in_negative(negative):
            raise OrchestratorError(
                f"{fmt} Negative: 肯定的な描画要求が混入しています。必要な条件はPositiveへ移し、"
                "Negativeには描画したくない内容だけを記述してください")
    # Exact standalone negative tags that also appear positively are
    # contradictions, not merely a shared word in two different phrases.
    tag_positive = {p.casefold() for p in camera_spec._split_tags(pairs["tags"][_POSITIVE])}
    tag_negative = {p.casefold() for p in camera_spec._split_tags(pairs["tags"][_NEGATIVE])}
    overlap = sorted(tag_positive & tag_negative)
    if overlap:
        raise OrchestratorError("タグのPositive/Negativeに同一条件があります: " + ", ".join(overlap)[:150])
    if _single_subject(scene):
        a, b = (pairs[k][_POSITIVE] for k in ("tags", "natural"))
        for field in ("hair", "eyes"):
            first, second = _colors(a, field), _colors(b, field)
            if (len(first) == len(second) == 1 and first != second
                    and not any(first | second <= group for group in _CLOSE_COLORS)):
                raise OrchestratorError(
                    f"タグ・自然文の{field}色が矛盾しています: "
                    + next(iter(first)) + " / " + next(iter(second))
                    + "。元の自然文と確定特徴を確認し、同じ外見を表現してください")
    return pairs
