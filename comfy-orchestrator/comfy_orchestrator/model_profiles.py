"""Host-owned image model profiles and picker choices.

A model's loader filename is an identity, never an LLM-generated path.
Known Anima derivatives share a graph; other architectures require a profile.
"""
from __future__ import annotations

from dataclasses import dataclass
import re

from .model_registry import (parse_image_key, model_display, installed_registrations, recommended)

NETA_ID = "neta_lumina_t2i"
NETA_BASE = "neta-lumina-v1.0-all-in-one.safetensors"
NETA_LABEL = "Neta Lumina 1.0"
ANIMA_ID = "anima_t2i_basic"
ANIMA_BASE = "anima-base-v1.0.safetensors"
ANIMA_ENCODER = "qwen_3_06b_base.safetensors"
ANIMA_VAE = "qwen_image_vae.safetensors"
WAI_ID = "wai_t2i_basic"
QWEN_ID = "qwen_image_2512_t2i"
QWEN_FAST_ID = "qwen_image_2512_lightning_t2i"
QWEN21_ID = "qwen_image_21_t2i"
QWEN21_EDIT_ID = "qwen_image_21_edit"
QWEN21_IDS = frozenset({QWEN21_ID, QWEN21_EDIT_ID})
QWEN21_BASE = "qwen_image_2.1_int8_convrot.safetensors"
WAI_FAMILY = frozenset({WAI_ID, "wai_i2i_basic", "wai_inpaint_basic",
                        "wai_pose_skeleton", "wai_pose_detect"})
T2I_ONLY = frozenset({ANIMA_ID, QWEN_ID, QWEN_FAST_ID, NETA_ID, QWEN21_ID})


def anima_model_name(value):
    """Conservative basename recognition in the native diffusion loader."""
    manual = parse_image_key(value)
    if manual is not None:
        return manual[0] == "anima"
    if not isinstance(value, str) or not value or len(value) > 1024:
        return False
    parts = value.replace("\\", "/").split("/")
    if any(not part or part in (".", "..") or ":" in part or "\x00" in part for part in parts):
        return False
    name = parts[-1].lower()
    if not name.endswith(".safetensors"):
        return False
    stem = name.rsplit(".", 1)[0]
    return bool(re.search(r"(?:^|[^a-z0-9])anima(?!gine|tion|ted|tor|te(?:_|$))", stem))


def anima_models(inventory):
    return tuple(dict.fromkeys(name for name in (inventory or {}).get("UNETLoader", ())
                               if anima_model_name(name)))


@dataclass(frozen=True)
class ImageModelChoice:
    label: str
    workflow_id: str
    filename: str | None = None


def image_model_choices(workflows, inventory, sdxl_names, current_sdxl, current_anima,
                        registrations=(), current_qwen=None, current_qwen21=None):
    result = []
    local = installed_registrations(inventory, registrations)
    claimed = {item.identity for item in local}
    if WAI_ID in workflows:
        for name in dict.fromkeys((*sdxl_names, current_sdxl)):
            if name:
                result.append(ImageModelChoice("SDXL · " + model_display(name), WAI_ID, name))
    if QWEN_ID in workflows:
        result.append(ImageModelChoice("Qwen-Image 2512", QWEN_ID))
        qwen = [item.keys[0] for item in local if item.spec.image_family == "qwen"]
        parsed = parse_image_key(current_qwen)
        if parsed and parsed[0] == "qwen":
            qwen.append(current_qwen)
        for key in dict.fromkeys(qwen):
            result.append(ImageModelChoice("Qwen · " + model_display(key), QWEN_ID, key))
    if QWEN_FAST_ID in workflows:
        result.append(ImageModelChoice("Qwen-Image 2512 · Lightning 4 Steps", QWEN_FAST_ID))
    if QWEN21_ID in workflows:
        result.append(ImageModelChoice("Qwen-Image 2.1 · INT8", QWEN21_ID))
        variants = [item.keys[0] for item in local if item.spec.image_family == "qwen21"]
        parsed = parse_image_key(current_qwen21)
        if parsed and parsed[0] == "qwen21":
            variants.append(current_qwen21)
        for key in dict.fromkeys(variants):
            result.append(ImageModelChoice("Qwen 2.1 · " + model_display(key), QWEN21_ID, key))
    if NETA_ID in workflows:
        # The official all-in-one file is a fixed Lumina2 adapter, not SDXL.
        # As with fixed Qwen workflows, preflight verifies the actual file.
        result.append(ImageModelChoice(NETA_LABEL, NETA_ID))
    if ANIMA_ID in workflows:
        names = tuple(name for name in anima_models(inventory) if ("UNETLoader", name) not in claimed)
        names += tuple(item.keys[0] for item in local if item.spec.image_family == "anima")
        # A selected, removed file remains visible. On a fresh installation
        # expose the discovered derivatives instead of inventing filenames.
        saved = (current_anima,) if anima_model_name(current_anima) else ()
        for name in dict.fromkeys((*names, *saved)):
            result.append(ImageModelChoice("Anima · " + model_display(name), ANIMA_ID, name))
    return tuple(result)


def selected_label(choices, workflow, sdxl, anima, qwen=None, qwen21=None):
    family = WAI_ID if workflow == "自動" or workflow in WAI_FAMILY else QWEN21_ID if workflow in QWEN21_IDS else workflow
    filename = (sdxl if family == WAI_ID else anima if family == ANIMA_ID else
                (qwen or None) if family == QWEN_ID else (qwen21 or None) if family == QWEN21_ID else None)
    return next((choice.label for choice in choices
                 if choice.workflow_id == family and choice.filename == filename), None)


def defaults_for(workflows, choice, *, turbo=False, registrations=()):
    defaults = recommended(registrations, choice.filename, workflows[choice.workflow_id].get("defaults", {}))
    if turbo:
        defaults.update(steps=4, cfg=1)
    return defaults
