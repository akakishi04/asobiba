"""Host-owned still-image camera intent, independent of pose and subject orientation."""
from __future__ import annotations

import re

from .parameters import OrchestratorError, check_param

KEY = "camera_spec"
IDS = frozenset({"wai_t2i_basic", "anima_t2i_basic", "qwen_image_2512_t2i",
                 "qwen_image_2512_lightning_t2i", "neta_lumina_t2i", "qwen_image_21_t2i"})

# code: (Japanese label, tag/short clause, natural clause, preview geometry).
# Left/right refer to the subject's own left/right, not the viewer's.
OPTIONS = {
    "azimuth": {
        "front": ("正面", "front view", "View the subject from the front.", 0),
        "front_left": ("斜め前・左", "front three-quarter view from subject's left",
                       "View the subject from their front-left side.", -45),
        "front_right": ("斜め前・右", "front three-quarter view from subject's right",
                        "View the subject from their front-right side.", 45),
        "left": ("左側面", "view from subject's left side", "View the subject from their left side.", -90),
        "right": ("右側面", "view from subject's right side", "View the subject from their right side.", 90),
        "back_left": ("斜め後ろ・左", "rear three-quarter view from subject's left",
                      "View the subject from their rear-left side.", -135),
        "back_right": ("斜め後ろ・右", "rear three-quarter view from subject's right",
                       "View the subject from their rear-right side.", 135),
        "back": ("背面", "from behind", "View the subject from behind.", 180),
    },
    "elevation": {
        "overhead": ("真上", "overhead view", "Use a nearly vertical overhead viewpoint.", 85),
        "high": ("俯瞰", "from above", "Look down at the subject from a high angle.", 30),
        "level": ("水平", "level viewing angle", "Use a level viewing angle.", 0),
        "low": ("煽り", "from below", "Look up at the subject from a low angle.", -25),
        "under": ("真下に近い", "extreme low-angle view", "Use an extreme upward viewing angle.", -75),
    },
    "shot_size": {
        "full": ("全身", "full body", "Frame the entire body, including feet.", (0.90, 2.05)),
        "knees": ("膝上", "cowboy shot", "Frame the subject from the knees upward.", (1.12, 1.48)),
        "waist": ("腰上", "waist-up shot", "Frame the subject from the waist upward.", (1.35, 1.05)),
        "bust": ("胸上", "bust shot", "Frame the subject from the chest upward.", (1.55, 0.75)),
        "face": ("顔アップ", "close-up of face", "Frame a close-up of the face.", (1.66, 0.39)),
    },
    "lens": {
        "wide": ("広角", "wide-angle perspective", "Use a wide-angle perspective with pronounced depth.", 68),
        "normal": ("標準", "natural perspective", "Use a natural, moderate perspective.", 42),
        "tele": ("望遠", "compressed perspective", "Use a long-lens, compressed perspective.", 20),
    },
    "roll": {
        "level": ("水平", "level camera roll", "Keep the image horizon level.", 0),
        "left": ("左傾き", "counterclockwise dutch angle", "Tilt the image counterclockwise.", -18),
        "right": ("右傾き", "clockwise dutch angle", "Tilt the image clockwise.", 18),
    },
}
LABELS = {"azimuth": "水平角度", "elevation": "垂直角度", "shot_size": "撮影範囲",
          "lens": "遠近感", "roll": "傾き"}
PREVIEW_DEFAULTS = {"azimuth": "front", "elevation": "level", "shot_size": "full",
                    "lens": "normal", "roll": "level"}


def normalize(value):
    """Sparse valid fields; absent fields impose no camera constraint."""
    if value is None:
        return {}
    if not isinstance(value, dict) or not set(value) <= set(OPTIONS):
        raise OrchestratorError("カメラ設定の形式が不正です")
    result = {}
    for field, choices in OPTIONS.items():
        if field in value:
            code = value[field]
            if not isinstance(code, str) or code not in choices:
                raise OrchestratorError(f"カメラ設定 {LABELS[field]} が不正です")
            result[field] = code
    return result


def split(parameters, workflow_ids):
    clean = dict(parameters)
    spec = normalize(clean.pop(KEY, None))
    if spec and (not workflow_ids or not set(workflow_ids) <= IDS):
        raise OrchestratorError("カメラ設定は対応するT2I専用です")
    return clean, spec


def summary(spec):
    spec = normalize(spec)
    return " / ".join(LABELS[k] + ": " + OPTIONS[k][v][0] for k, v in spec.items()) if spec else "未指定"


def clauses(spec, fmt):
    spec = normalize(spec)
    if fmt not in ("tags", "natural"):
        raise OrchestratorError("カメラ指定のプロンプト形式が不正です")
    index = 1 if fmt == "tags" else 2
    return tuple(OPTIONS[field][code][index] for field, code in spec.items())


def policy(spec):
    """The host inserts deterministic phrases; the LLM resolves conflicting context."""
    spec = normalize(spec)
    if not spec:
        return ""
    return (
        "\nHOST CAMERA CONSTRAINTS (higher priority than free text and reference framing): "
        + " ".join(clauses(spec, "natural")) +
        " Camera viewpoint, framing and lens are independent of the subject's pose, gaze and orientation. "
        "A side camera position does not require a strict facial profile; preserve head turns and gaze. "
        "Preserve the requested subject and costume. Do not add conflicting framing, angles, lens or roll "
        "to either positive or negative prompt. Unspecified camera fields remain free. "
        "The host appends the specified camera phrases to the positives; do not repeat them."
    )


# Only recognized standalone camera tags are host-replaceable. Never strip
# weighted/quoted groups or substrings of lighting, anatomy, or object tags.
_TAG_ALIASES = {
    ("azimuth", "front"): ("front azimuth", "front azimuth angle"),
    ("azimuth", "left"): ("left profile view", "left side view", "from the left side", "from subject's left side", "left azimuth", "left azimuth angle"),
    ("azimuth", "right"): ("right profile view", "right side view", "from the right side", "from subject's right side", "right azimuth", "right azimuth angle"),
    ("azimuth", "back"): ("rear azimuth", "back azimuth", "rear azimuth angle"),
    ("elevation", "low"): ("low angle", "low-angle view", "low angle view", "from a low angle", "low elevation", "low camera elevation"),
    ("elevation", "high"): ("high angle", "high-angle view", "high angle view", "from a high angle", "high elevation", "high camera elevation"),
    ("elevation", "level"): ("level elevation", "level camera elevation"),
    ("shot_size", "full"): ("full-body shot", "full body shot", "full-body view", "full body view", "full-body"),
    ("lens", "wide"): ("wide angle", "wide-angle lens", "wide angle lens"),
}


def _tag_terms(field, code):
    return (OPTIONS[field][code][1], *_TAG_ALIASES.get((field, code), ()))


def _split_tags(text):
    """Split top-level commas, preserving weights, quotes and escaped commas."""
    parts, stack, start, quoted, escaped = [], [], 0, False, False
    for index, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == '"':
            quoted = not quoted
        elif not quoted:
            if ch in "([{":
                stack.append(ch)
            elif ch in ")]}" and stack and "([{"[")]}".index(ch)] == stack[-1]:
                stack.pop()
            elif ch == "," and not stack:
                parts.append(text[start:index].strip())
                start = index + 1
    if quoted or stack:
        # Unbalanced user syntax is left intact, rather than destructively split.
        return [text.strip()]
    parts.append(text[start:].strip())
    return [part for part in parts if part]


def _tag_camera(positive, spec):
    parts = _split_tags(positive)
    for field, code in spec.items():
        known = {term.casefold() for key in OPTIONS[field] for term in _tag_terms(field, key)}
        canonical = OPTIONS[field][code][1]
        # Only the camera field explicitly set by the host is authoritative.
        # Keep the location of the first recognized tag and remove duplicates.
        result, inserted = [], False
        for part in parts:
            if part.casefold() in known:
                if not inserted:
                    result.append(canonical)
                    inserted = True
            else:
                result.append(part)
        if not inserted:
            result.append(canonical)
        parts = result
    return ", ".join(parts)


# Conservative, same-intent natural aliases. Require camera/framing language,
# rather than interpreting e.g. "light from below" or "her right hand".
_NATURAL_ALIASES = {
    ("azimuth", "left"): r"\b(?:view(?:ed|ing)?|seen|filmed|photographed|shot|captured)\s+(?:(?:the subject|her|him|them)\s+)?from\s+(?:the|her|his|their|the subject's)\s+left side\b|\b(?:full[- ]body|wide|medium|close[- ]up)\s+shot\b[^.!?\n]{0,90}\bon the left side of\b",
    ("azimuth", "right"): r"\b(?:view(?:ed|ing)?|seen|filmed|photographed|shot|captured)\s+(?:(?:the subject|her|him|them)\s+)?from\s+(?:the|her|his|their|the subject's)\s+right side\b|\b(?:full[- ]body|wide|medium|close[- ]up)\s+shot\b[^.!?\n]{0,90}\bon the right side of\b",
    ("elevation", "low"): r"\b(?:view(?:ed|ing)?|seen|filmed|photographed|shot|captur(?:ed|e|es|ing))\b[^.!?\n]{0,160}\bfrom\s+a\s+low angle\b|\b(?:low[- ]angle (?:view|shot|camera|perspective))\b",
    ("elevation", "high"): r"\b(?:view(?:ed|ing)?|seen|filmed|photographed|shot|captur(?:ed|e|es|ing))\b[^.!?\n]{0,160}\bfrom\s+a\s+high angle\b|\b(?:high[- ]angle (?:view|shot|camera|perspective))\b",
    ("shot_size", "full"): r"\b(?:show(?:s|ing)?|frame(?:s|d)?|captur(?:e|es|ed|ing))\b[^.!?\n]{0,70}\b(?:full body|entire body)\b[^.!?\n]{0,40}\bfeet\b|\bfull[- ]body (?:shot|framing|view)\b",
    ("azimuth", "front"): r"\b(?:viewed|captured|shot) from the front\b",
    ("azimuth", "back"): r"\b(?:viewed|captured|shot) from behind\b",
    ("azimuth", "front_left"): r"\b(?:viewed|captured|shot) from the subject's front-left side\b",
    ("azimuth", "front_right"): r"\b(?:viewed|captured|shot) from the subject's front-right side\b",
    ("azimuth", "back_left"): r"\b(?:viewed|captured|shot) from the subject's rear-left side\b",
    ("azimuth", "back_right"): r"\b(?:viewed|captured|shot) from the subject's rear-right side\b",
    ("elevation", "level"): r"\b(?:camera|viewed|captured|shot)\b[^.!?\n]{0,120}\bat eye level\b",
    ("elevation", "overhead"): r"\b(?:camera|viewed|captured|shot)\b[^.!?\n]{0,120}\bfrom directly above\b",
    ("elevation", "under"): r"\b(?:camera|viewed|captured|shot)\b[^.!?\n]{0,120}\bfrom an extreme low angle\b",
}


# Only convert explicit camera-language clauses, not terrain elevation, signs,
# or subject orientation. The selected host fields override the internal terms.
_CAMERA_CONTEXT = re.compile(r"\b(?:camera|view(?:ed|ing|point)?|shot|captur(?:ed|e|es|ing)|filmed|photographed)\b", re.I)
_INTERNAL_ANGLE = re.compile(r"\bfrom\s+(?:a\s+)?(low|high|level)\s+(?:camera\s+)?elevation\b", re.I)
_INTERNAL_SIDE = re.compile(r"\b(?:at|from)\s+(?:a\s+)?(right|left|front|rear|back)\s+azimuth(?:\s+angle)?\b", re.I)
_ELEVATION_PHRASES = {"low":"from a low angle", "high":"from a high angle",
                      "level":"at eye level", "overhead":"from directly above",
                      "under":"from an extreme low angle"}
_AZIMUTH_PHRASES = {
    "left":"from the subject's left side", "right":"from the subject's right side",
    "front":"from the front", "back":"from behind",
    "front_left":"from the subject's front-left side",
    "front_right":"from the subject's front-right side",
    "back_left":"from the subject's rear-left side",
    "back_right":"from the subject's rear-right side",
}


def normalize_internal_prose(positive, spec=None):
    spec = normalize(spec)
    def convert(sentence):
        if not _CAMERA_CONTEXT.search(sentence):
            return sentence
        result = _INTERNAL_ANGLE.sub(
            lambda m: _ELEVATION_PHRASES[spec.get("elevation", m.group(1).lower())], sentence)
        def side(match):
            old = match.group(1).lower()
            key = spec.get("azimuth", "back" if old == "rear" else old)
            phrase = _AZIMUTH_PHRASES[key]
            if re.search(r"(?:angle|eye level|directly above)\s+$", result[:match.start()], re.I):
                return ", viewed " + phrase
            return phrase
        if not _INTERNAL_SIDE.search(result):
            return result
        return re.sub(r"[ \t]+,", ",", _INTERNAL_SIDE.sub(side, result))
    # Do not interpret quoted text or geographic elevations as camera commands.
    parts = re.split(r'("[^"]*"|[.!?\n])', positive)
    return "".join(convert(part) if not part.startswith('"') else part for part in parts)


def _natural_camera(positive, spec):
    positive = normalize_internal_prose(positive, spec)
    for field, code in spec.items():
        canonical = OPTIONS[field][code][2]
        pattern = re.compile(r"(?<!\S)" + re.escape(canonical) + r"(?=\s|$)", re.I)
        matches = list(pattern.finditer(positive))
        # Remove exact duplicate host sentences, or a redundant host sentence
        # when the same camera is already unambiguously stated in scene prose.
        other = pattern.sub("", positive).strip()
        alias = _NATURAL_ALIASES.get((field, code))
        if alias and re.search(alias, other, re.I):
            positive = other
            continue
        if matches:
            first = matches[0]
            positive = positive[:first.end()] + pattern.sub("", positive[first.end():])
            positive = positive.strip()
            continue
        positive = positive.rstrip().rstrip(",")
        if positive[-1:] not in (".", "!", "?"):
            positive += "."
        positive += " " + canonical
    return positive.strip()


def apply_pair(values, spec, fmt):
    """Compile explicit host camera fields once per format; never change negative."""
    terms = clauses(spec, fmt)
    result = dict(values)
    if not terms:
        return result
    positive = result.get("positive_prompt")
    if not isinstance(positive, str) or not positive.strip():
        raise OrchestratorError("カメラ指定を適用するPositiveが空です")
    spec = normalize(spec)
    positive = _tag_camera(positive, spec) if fmt == "tags" else _natural_camera(positive, spec)
    check_param("positive_prompt", positive)
    result["positive_prompt"] = positive
    return result


def remove_superseded(values, old, new, fmt, *, remove_unset=False):
    """Remove only exact host phrases of replaced fields; do not rewrite other content."""
    old, new = normalize(old), normalize(new)
    if fmt not in ("tags", "natural"):
        raise OrchestratorError("カメラ指定のプロンプト形式が不正です")
    result = dict(values)
    positive = result["positive_prompt"]
    index = 1 if fmt == "tags" else 2
    for field, code in old.items():
        if (field not in new and not remove_unset) or new.get(field) == code:
            continue
        term = OPTIONS[field][code][index]
        if fmt == "tags":
            known = {item.casefold() for item in _tag_terms(field, code)}
            positive = ", ".join(part for part in _split_tags(positive) if part.casefold() not in known)
        else:
            positive = re.sub(r"(?:^|\s+)" + re.escape(term) + r"(?=\s|$)",
                              "", positive, flags=re.I).strip()
    result["positive_prompt"] = positive
    return result


def update_policy(old, new):
    """On a camera-only adjustment, resolve old camera wording before appending new terms."""
    old, new = normalize(old), normalize(new)
    return (
        "\nCAMERA-ONLY CHANGE: change only the explicitly selected camera fields and remove incompatible "
        "old camera terms from both prompts. Do not alter subject identity, pose, costume, background or lighting. "
        "Fields omitted in the new specification are not constrained; retain their existing visual meaning "
        "unless incompatible with a newly selected field. Prior host camera clauses: "
        + (" ".join(clauses(old, "natural")) or "none") + "."
        + policy(new)
    )
