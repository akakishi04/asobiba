"""Persistent image adjustment session backed by the existing reviewed-plan service."""
from __future__ import annotations

import copy
import secrets
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory

from .input_snapshot import copy_frozen_asset
from .adjustment_history import AdjustmentHistory, AdjustmentState
from .adjustment_diagnostics import AdjustmentDiagnostics, InstructionDraftStore, image_identity
from .jobs import JobCancellationRequested
from . import image_prompts, camera_spec, image_loras, native_image_edit, edit_scope
from .model_profiles import (ANIMA_ID, ANIMA_BASE, QWEN_ID, WAI_ID, QWEN_FAST_ID, NETA_ID, NETA_LABEL, QWEN21_ID, QWEN21_EDIT_ID, QWEN21_IDS,
                             ImageModelChoice, defaults_for)
from .model_registry import model_display
from .output_collection import IMAGE_EXTENSIONS
from .parameters import PARAMS, OrchestratorError, check_param
from .prompt_inference import check_cancel
from .single_prompt import SinglePromptDraft
from .workflow_registry import (
    IMAGE_INPUTS, QWEN_IDS, QWEN_LIGHTNING_ID, SDXL_WORKFLOW_IDS, DEFAULT_SDXL_CHECKPOINT,
    sdxl_checkpoint_kind, split_checkpoint_option, supplied_inputs, validate_plan,
)

SUPPORTED = SDXL_WORKFLOW_IDS | QWEN_IDS | {ANIMA_ID, NETA_ID} | QWEN21_IDS
I2I = "wai_i2i_basic"
NUMERICAL = ("width", "height", "steps", "cfg", "denoise", "control_strength", "seed")


def supported_workflow(workflow_id, workflows):
    return (workflow_id in SUPPORTED and workflow_id in workflows
            and workflows[workflow_id].get("kind") in ("t2i", "i2i", "inpaint", "pose"))


def image_file(path):
    return bool(path and Path(path).suffix.lower() in IMAGE_EXTENSIONS and Path(path).is_file())


def can_adjust(entry, workflows):
    return bool(entry is not None and not entry.legacy
                and supported_workflow(entry.workflow_id, workflows)
                and any(image_file(path) for path in entry.images)
                and isinstance(entry.parameters.get("positive_prompt"), str)
                and entry.parameters["positive_prompt"].strip()
                and type(entry.parameters.get("seed")) is int)


def _validated(workflows, workflow_id, parameters, assets):
    if not supported_workflow(workflow_id, workflows):
        raise OrchestratorError("画像調整に対応していないワークフローです")
    workflow = workflows[workflow_id]
    binds = workflow["bindings"]
    if IMAGE_INPUTS.intersection(binds) != supplied_inputs(
            assets.get("image"), assets.get("mask_image"), assets.get("pose_image")):
        raise OrchestratorError("元の参照画像・マスク・ポーズ画像が揃っていません")
    parameters, camera = camera_spec.split(parameters, {workflow_id})
    parameters, bundle = image_prompts.split_saved(parameters, workflow_id)
    params, model = split_checkpoint_option(parameters, {workflow_id})
    if "seed" in binds and "seed" not in params:
        raise OrchestratorError("保存されたSeedがありません")
    _, params = validate_plan({"workflow_id": workflow_id, "parameters": params},
                              {workflow_id: workflow}, assets.get("image") is not None)
    if workflow_id in QWEN_IDS | {NETA_ID, QWEN21_ID} and any(params[k] % 16 for k in ("width", "height")):
        raise OrchestratorError("Qwen-Image・Neta Luminaの幅・高さは16の倍数にしてください")
    if (workflow_id == QWEN_LIGHTNING_ID or
            sdxl_checkpoint_kind(model.get("checkpoint_model")) == "turbo"):
        if params.get("steps") != 4 or params.get("cfg") != 1:
            raise OrchestratorError("高速蒸留モデルは4 Steps / CFG 1固定です")
    for key in binds:
        if key not in IMAGE_INPUTS and key not in params:
            raise OrchestratorError(f"保存された生成設定がありません: {key}")
    return {**params, **model, **({image_prompts.KEY: bundle} if bundle is not None else {}),
            **({camera_spec.KEY: camera} if camera else {})}


def model_selection_filename(workflow_id, parameters):
    """Identify the actual historical model even if its graph used defaults."""
    default = DEFAULT_SDXL_CHECKPOINT if workflow_id in SDXL_WORKFLOW_IDS else ANIMA_BASE if workflow_id == ANIMA_ID else None
    return parameters.get("checkpoint_model") or default


def adjustment_model_choices(draft, available):
    """Reuse the main image picker, limiting non-T2I jobs to compatible SDXL."""
    current = draft.workflow_id
    current_name = model_selection_filename(current, draft.parameters)
    t2i = set(draft.t2i_choices())
    choices = {}
    for item in available:
        if not isinstance(item, ImageModelChoice):
            continue
        if t2i:
            if item.workflow_id not in t2i:
                continue
            choice = item
        elif current == QWEN21_EDIT_ID:
            if item.workflow_id != QWEN21_ID:
                continue
            choice = ImageModelChoice(item.label, current, item.filename)
        else:
            if (current not in SDXL_WORKFLOW_IDS or item.workflow_id != WAI_ID
                    or sdxl_checkpoint_kind(item.filename) != "illustrious"):
                continue
            choice = ImageModelChoice(item.label, current, item.filename)
        choices.setdefault((choice.workflow_id, choice.filename), choice)
    key = (current, current_name)
    if key not in choices:
        label = ("保存済み · " + model_display(current_name) if current_name
                 else "Qwen-Image 2512 · Lightning 4 Steps" if current == QWEN_FAST_ID
                 else "Qwen-Image 2512" if current == QWEN_ID
                 else NETA_LABEL if current == NETA_ID
                 else "Qwen-Image 2.1 · INT8" if current in QWEN21_IDS else "保存済みモデル")
        choices[key] = ImageModelChoice(label, current, current_name)
    return tuple(choices.values()), choices[key]


class ImageAdjustDraft(SinglePromptDraft):
    """Independent comparison baseline, exact graph inputs, and repeated runs.

    English, Japanese review and optional rewriting share SinglePromptDraft.
    A comparison change alone never alters generation inputs or parameters.
    """
    @classmethod
    def from_history(cls, controller, entry, selected=None):
        if not can_adjust(entry, controller.config["workflows"]):
            raise OrchestratorError("生成設定のある対応画像履歴を選択してください")
        selected = Path(selected or next(p for p in entry.images if image_file(p))).resolve()
        if selected not in tuple(p.resolve() for p in entry.images) or not image_file(selected):
            raise OrchestratorError("選択した画像はこの履歴の出力ではありません")
        temporary = TemporaryDirectory(prefix="asobiba-adjust-")
        try:
            folder = Path(temporary.name)
            assets = {name: copy_frozen_asset(path, folder, name) for name, path in (
                ("image", entry.reference_image), ("mask_image", entry.mask_image),
                ("pose_image", entry.pose_image), ("composition_image", entry.composition_image),
            )}
            context = {
                "prompt_profile": entry.prompt_profile,
                "character_references": tuple(copy_frozen_asset(p, folder, f"character_{i}")
                                              for i, p in enumerate(entry.character_references)),
                "character_traits": entry.character_traits,
                "character_analysis": copy.deepcopy(entry.character_analysis),
            }
            params = _validated(controller.config["workflows"], entry.workflow_id,
                                entry.parameters, assets)
            baseline = copy_frozen_asset(selected, folder, "baseline")
            check_cancel(controller.cancel_event)
            draft = cls(controller, {"workflow_id": entry.workflow_id, "parameters": params},
                        entry.request_text, assets, context, temporary)
            draft.base_image = baseline
            draft.base_name = selected.name
            draft.results = []
            draft.result_parameters = []
            draft.result_states = []
            draft.report = None
            draft.edit_observation_cache = edit_scope.ObservationCache()
            draft.revisions = AdjustmentHistory(AdjustmentState.capture(draft))
            draft.group_id = uuid.uuid4().hex
            draft.source_history_id = entry.id
            data = getattr(getattr(controller, "history_store", None), "data", None)
            draft.diagnostics = (AdjustmentDiagnostics(data, draft.group_id, entry.id)
                                 if isinstance(data, Path) else None)
            draft.instruction_store = InstructionDraftStore(data) if isinstance(data, Path) else None
            return draft
        except BaseException:
            temporary.cleanup()
            raise

    def instruction_baseline(self):
        baseline = image_identity(self.base_image)
        baseline["name"] = self.base_name
        return baseline

    def _diagnostic_start(self, operation, **fields):
        if self.diagnostics is None:
            return None
        baseline = image_identity(self.base_image)
        baseline["name"] = self.base_name
        llm = self.controller.config.get("llm", {})
        record = self.diagnostics.start(
            operation, workflow_id=self.workflow_id, baseline=baseline,
            inputs={key: image_identity(path) for key, path in self.assets.items()},
            parameters_before=copy.deepcopy(self.parameters),
            llm_model=llm.get("model"), image_reasoning=llm.get("image_reasoning"),
            structured_input_format=llm.get("structured_input_format", "json"),
            structured_output_format=llm.get("structured_output_format", "json"),
            **fields,
        )
        self._diagnostic_update(record)
        return record

    def _diagnostic_update(self, record, **fields):
        if record is None:
            return
        record.update(copy.deepcopy(fields))
        try:
            self.diagnostics.write(record)
        except (OSError, ValueError, TypeError) as exc:
            # Diagnostic I/O must not alter the generation result or Undo state.
            self.controller.note("画像調整: 診断ログの保存に失敗: " + str(exc))

    def _diagnostic_error(self, record, exc):
        self._diagnostic_update(
            record, status="cancelled" if isinstance(exc, JobCancellationRequested) else "failed",
            error={"type": type(exc).__name__, "message": str(exc)[:4000]},
        )

    def record_state(self, label):
        """Record committed changes only; UI text not yet applied is not history."""
        self.revisions.record(label, AdjustmentState.capture(self))

    def _restore_state(self, state):
        if self._closed:
            raise OrchestratorError("画像調整を閉じています")
        if not image_file(state.base_image):
            raise OrchestratorError("調整履歴の基準画像が見つかりません")
        if any(path is not None and not image_file(path) for path in state.assets.values()):
            raise OrchestratorError("調整履歴の参照素材が見つかりません")
        workflows = self.controller.config["workflows"]
        params = _validated(workflows, state.workflow_id, state.parameters, state.assets)
        fields = tuple(key for key in image_prompts.FIELDS
                       if key in workflows[state.workflow_id]["bindings"])
        self.workflow_id, self.parameters = state.workflow_id, copy.deepcopy(params)
        self.assets, self.context = dict(state.assets), copy.deepcopy(state.context)
        self.base_image, self.base_name = state.base_image, state.base_name
        self.report = copy.deepcopy(state.report)
        self.fields = fields

    def move_revision(self, index):
        self.revisions.move(index, self._restore_state)

    def reset_original(self):
        self._restore_state(self.revisions.original)
        self.record_state("元画像・元設定に戻す")

    def continue_from_result(self, index):
        """Restore the selected result's conditions, then make it the next base."""
        if self._closed or type(index) is not int or not 0 <= index < len(self.results):
            raise OrchestratorError("調整結果を選択してください")
        state = self.result_states[index]
        path = self.results[index]
        base = copy_frozen_asset(path, Path(self._temporary.name), "base_" + uuid.uuid4().hex)
        assets = dict(state.assets)
        params, report = state.parameters, state.report
        if state.workflow_id in (I2I, QWEN21_EDIT_ID):
            assets["image"] = base
        if state.workflow_id == QWEN21_EDIT_ID:
            # The previous edit already produced this image. Re-applying its
            # instruction to the new source would be a second edit, not replay.
            params = {**params, "positive_prompt": native_image_edit.PENDING_PROMPT, "negative_prompt": ""}
            report = None
        next_state = AdjustmentState(state.workflow_id, params, assets,
                                     state.context, base, path.name, report)
        try:
            self._restore_state(next_state)
        except BaseException:
            base.unlink(missing_ok=True)
            raise
        self.record_state(f"結果 {index + 1} から続ける")

    @property
    def adjustment_route(self):
        if self.workflow_id == QWEN21_EDIT_ID:
            return "native"
        kind = self.controller.config["workflows"][self.workflow_id]["kind"]
        return kind if kind in ("t2i", "i2i") else "original"

    def _prior_route_state(self, route):
        workflows = self.controller.config["workflows"]
        states = [state for _, state in self.revisions.entries[:self.revisions.position + 1]]
        states.insert(0, self.revisions.original)
        return next((state for state in reversed(states)
                     if state.workflow_id != QWEN21_EDIT_ID
                     and workflows.get(state.workflow_id, {}).get("kind") == route), None)

    def available_routes(self):
        workflows = self.controller.config["workflows"]
        if self.adjustment_route == "native":
            return ("native", *(route for route in ("t2i", "i2i") if self._prior_route_state(route) is not None))
        routes = [route for route, workflow in (("t2i", WAI_ID), ("i2i", I2I), ("native", QWEN21_EDIT_ID))
                  if supported_workflow(workflow, workflows)]
        if self.adjustment_route not in routes:
            routes.insert(0, self.adjustment_route)
        return tuple(routes)

    def _switch_native(self, checkpoint, registrations):
        workflows = self.controller.config["workflows"]
        if not supported_workflow(QWEN21_EDIT_ID, workflows):
            raise OrchestratorError("Qwen-Image 2.1の編集ワークフローがありません")
        if checkpoint:
            split_checkpoint_option({"checkpoint_model": checkpoint}, {QWEN21_EDIT_ID})
        choice = ImageModelChoice("", QWEN21_EDIT_ID, checkpoint)
        params = {**defaults_for(workflows, choice, registrations=registrations),
                  "positive_prompt": native_image_edit.PENDING_PROMPT, "negative_prompt": "",
                  "seed": self.parameters["seed"],
                  **image_loras.retain_compatible(self.parameters, QWEN21_EDIT_ID, progress=self.controller.note)}
        if checkpoint:
            params["checkpoint_model"] = checkpoint
        if self.workflow_id in QWEN21_IDS and checkpoint == self.parameters.get("checkpoint_model"):
            for key in ("steps", "cfg"):
                params[key] = self.parameters[key]
        assets = {"image": self.base_image, "mask_image": None,
                  "pose_image": None, "composition_image": None}
        validated = _validated(workflows, QWEN21_EDIT_ID, params, assets)
        check_cancel(self.controller.cancel_event)
        self._restore_state(AdjustmentState(QWEN21_EDIT_ID, validated, assets,
                            {**self.context, "prompt_profile": None}, self.base_image, self.base_name, None))
        self.record_state("Qwenネイティブ編集へ変更")
        self.controller.note("画像調整: 基準画像をネイティブ編集の入力に設定しました。新しい修正指示を入力してください")

    def _base_dimensions(self):
        try:
            from PIL import Image, ImageOps
            with Image.open(self.base_image) as source:
                width, height = ImageOps.exif_transpose(source).size
        except (ImportError, OSError, ValueError) as exc:
            raise OrchestratorError("基準画像の解像度を取得できません。Pillowと画像形式を確認してください") from exc
        # Align down to the SDXL latent grid. Never silently reduce a large
        # image to an unrelated resolution.
        values = {"width": width // 8 * 8, "height": height // 8 * 8}
        for key, value in values.items():
            check_param(key, value)
        if (values["width"], values["height"]) != (width, height):
            self.controller.note(f"T2I解像度を8の倍数に調整: {width}×{height} → {values['width']}×{values['height']}")
        return values

    def switch_adjustment_route(self, route, *, checkpoint=None, registrations=()):
        """Explicitly change source routing, never auto-switch an architecture."""
        if self._closed or route not in ("t2i", "i2i", "native"):
            raise OrchestratorError("調整方式が不正です")
        if route == self.adjustment_route:
            return
        if route == "native":
            if checkpoint is None and self.workflow_id == QWEN21_ID:
                checkpoint = self.parameters.get("checkpoint_model")
            return self._switch_native(checkpoint, registrations)
        if self.workflow_id == QWEN21_EDIT_ID:
            state = self._prior_route_state(route)
            if state is None:
                raise OrchestratorError("復元できる元の生成方式がありません。ネイティブ編集の命令をT2Iプロンプトに流用しません")
            check_cancel(self.controller.cancel_event)
            self._restore_state(state)
            self.record_state("ネイティブ編集前の条件を復元")
            return
        target = WAI_ID if route == "t2i" else I2I
        workflows = self.controller.config["workflows"]
        if not supported_workflow(target, workflows):
            raise OrchestratorError("切り替え先のSDXLワークフローがありません")
        checkpoint = checkpoint or model_selection_filename(self.workflow_id, self.parameters)
        if sdxl_checkpoint_kind(checkpoint) != "illustrious":
            raise OrchestratorError("I2I対応の非Turbo SDXLモデルを明示的に選択してください")
        split_checkpoint_option({"checkpoint_model": checkpoint}, {target})
        clean, bundle = image_prompts.split_saved(self.parameters, self.workflow_id)
        bundle = bundle or image_prompts.make_bundle(self.workflow_id, clean, None)
        # Validate geometry before any optional conversion.
        dimensions = (self._base_dimensions() if route == "t2i" else {})
        if "tags" not in bundle["prompts"]:
            bundle = image_prompts.complete_formats(self)
        choice = ImageModelChoice("", target, checkpoint)
        params = {**defaults_for(workflows, choice, registrations=registrations),
                  **bundle["prompts"]["tags"], **dimensions,
                  "seed": clean["seed"], "checkpoint_model": checkpoint,
                  **image_loras.retain_compatible(clean, target, progress=self.controller.note)}
        if self.workflow_id in SDXL_WORKFLOW_IDS and checkpoint == model_selection_filename(self.workflow_id, clean):
            for key in ("steps", "cfg"):
                params[key] = clean[key]
        params = image_prompts.bind_bundle(target, params, bundle["prompts"].get("natural"),
                                           bundle["instructions"])
        assets = {"image": self.base_image if route == "i2i" else None,
                  "mask_image": None, "pose_image": None, "composition_image": None}
        validated = _validated(workflows, target, params, assets)
        check_cancel(self.controller.cancel_event)
        state = AdjustmentState(target, validated, assets, {**self.context, "prompt_profile": None},
                                self.base_image, self.base_name, self.report)
        self._restore_state(state)
        self.record_state("I2Iへ変更" if route == "i2i" else "T2Iへ変更")

    def apply_adjustment(self, instruction, *, visual=False):
        """Plan an edit and publish only after both observation and rewrite succeed."""
        if self._closed or type(visual) is not bool:
            raise OrchestratorError("画像調整の設定が不正です")
        before = AdjustmentState.capture(self)
        diagnostic = self._diagnostic_start(
            "plan", instruction=instruction, visual=visual,
            phase="observation" if visual else "rewrite", observation=None,
        )
        try:
            if self.workflow_id in (I2I, QWEN21_EDIT_ID):
                # The actual frozen output, not the original I2I input, is
                # both the VLM's subject and the next diffusion source.
                self.assets = {"image": self.base_image, "mask_image": None,
                               "pose_image": None, "composition_image": None}
                self.parameters = _validated(self.controller.config["workflows"],
                                             self.workflow_id, self.parameters, self.assets)
            observe = lambda value: self._diagnostic_update(diagnostic, phase="rewrite", observation=value)
            if self.workflow_id == QWEN21_EDIT_ID:
                updated, report = native_image_edit.plan(
                    self, instruction, visual=visual, on_observation=observe)
            else:
                updated, report = image_prompts.rewrite_adjustment(
                    self, instruction, with_report=True, visual=visual, on_observation=observe)
            check_cancel(self.controller.cancel_event)
            self.parameters = _validated(self.controller.config["workflows"],
                                         self.workflow_id, updated, self.assets)
            if diagnostic is not None:
                report["diagnostic_id"] = diagnostic["operation_id"]
            self.report = report
        except BaseException as exc:
            self._diagnostic_error(diagnostic, exc)
            # Preserve the model-release safety flag set by _session.
            self._restore_state(before)
            raise
        self._diagnostic_update(diagnostic, status="completed", phase="planned",
                                parameters_after=self.parameters, report=self.report)
        self.record_state("修正: " + instruction.strip())
        self.controller.note("画像調整: 修正計画を反映しました（生成結果への反映は未確認）")

    @property
    def numeric_fields(self):
        bindings = self.controller.config["workflows"][self.workflow_id]["bindings"]
        return tuple(key for key in NUMERICAL if key in bindings)

    @property
    def checkpoint_selectable(self):
        return self.workflow_id in SDXL_WORKFLOW_IDS | QWEN21_IDS | {ANIMA_ID, QWEN_ID}

    def fixed_sampler(self, checkpoint=None):
        if checkpoint is None:
            checkpoint = self.parameters.get("checkpoint_model")
        return (self.workflow_id == QWEN_LIGHTNING_ID or
                sdxl_checkpoint_kind(checkpoint) == "turbo")

    def can_use_base_as_input(self):
        return (self.workflow_id in SDXL_WORKFLOW_IDS
                and sdxl_checkpoint_kind(self.parameters.get("checkpoint_model")) != "turbo"
                and supported_workflow(I2I, self.controller.config["workflows"]))

    def t2i_choices(self):
        workflows = self.controller.config["workflows"]
        if workflows[self.workflow_id]["kind"] != "t2i":
            return ()
        return tuple(key for key in workflows if supported_workflow(key, workflows)
                     and workflows[key]["kind"] == "t2i")

    def switch_t2i(self, target, checkpoint=None, *, registrations=(), complete_missing=False):
        """Reuse approved text and convert only a missing target representation."""
        if self._closed or target not in self.t2i_choices():
            raise OrchestratorError("モデル方式の切り替えは対応するT2I同士に限ります")
        if target == ANIMA_ID and checkpoint is None:
            checkpoint = ANIMA_BASE
        if (target == self.workflow_id and
                model_selection_filename(target, {"checkpoint_model": checkpoint}) ==
                model_selection_filename(self.workflow_id, self.parameters)):
            return
        workflows = self.controller.config["workflows"]
        clean, bundle = image_prompts.split_saved(self.parameters, self.workflow_id)
        target_format = image_prompts.prompt_format(target)
        bundle = bundle or image_prompts.make_bundle(self.workflow_id, clean, None)
        # Validate the adapter and geometry before doing any optional LLM work.
        if checkpoint:
            split_checkpoint_option({"checkpoint_model": checkpoint}, {target})
        if target in QWEN_IDS | {ANIMA_ID, NETA_ID, QWEN21_ID} and any(clean[k] % 16 for k in ("width", "height")):
            raise OrchestratorError("Anima・Qwen・Neta Luminaの幅と高さは16の倍数にしてください")
        missing = target_format not in bundle["prompts"] or (
            complete_missing and target in (ANIMA_ID, NETA_ID) and set(bundle["prompts"]) != set(image_prompts.FORMATS))
        if missing:
            if not complete_missing:
                raise OrchestratorError("切り替え先のプロンプトが未取得です")
            bundle = image_prompts.complete_formats(self)
        choice = ImageModelChoice("", target, checkpoint)
        defaults = defaults_for(workflows, choice, turbo=sdxl_checkpoint_kind(checkpoint) == "turbo",
                                registrations=registrations)
        params = {**defaults, **bundle["prompts"][target_format],
                  **image_loras.retain_compatible(clean, target, progress=self.controller.note)}
        if checkpoint:
            params["checkpoint_model"] = checkpoint
        for key in ("width", "height", "seed"):
            if key in clean and key in workflows[target]["bindings"]:
                params[key] = clean[key]
        if camera_spec.KEY in clean:
            params[camera_spec.KEY] = camera_spec.normalize(clean[camera_spec.KEY])
        params = image_prompts.bind_bundle(
            target, params, bundle["prompts"].get(image_prompts.other_format(target_format)),
            bundle["instructions"])
        validated = _validated(workflows, target, params, self.assets)
        check_cancel(self.controller.cancel_event)
        self.workflow_id = target
        self.parameters = validated
        self.fields = tuple(key for key in ("positive_prompt", "negative_prompt")
                            if key in workflows[target]["bindings"])
        self.context = {**self.context, "prompt_profile": None}

    def switch_model(self, choice, *, registrations=()):
        """One concrete choice for T2I, or a compatible checkpoint for editing."""
        if self._closed or not isinstance(choice, ImageModelChoice):
            raise OrchestratorError("画像調整のモデル選択が不正です")
        if self.t2i_choices():
            return self.switch_t2i(choice.workflow_id, choice.filename,
                                   registrations=registrations, complete_missing=True)
        if choice.workflow_id != self.workflow_id or (
                self.workflow_id != QWEN21_EDIT_ID and
                (self.workflow_id not in SDXL_WORKFLOW_IDS or sdxl_checkpoint_kind(choice.filename) != "illustrious")):
            raise OrchestratorError("現在の編集方式に対応するモデルを選択してください")
        if choice.filename == model_selection_filename(self.workflow_id, self.parameters):
            return
        params = dict(self.parameters)
        if choice.filename:
            params["checkpoint_model"] = choice.filename
        else:
            params.pop("checkpoint_model", None)
        defaults = defaults_for(self.controller.config["workflows"], choice, registrations=registrations)
        for key in ("steps", "cfg"):
            if key in defaults:
                params[key] = defaults[key]
        validated = _validated(self.controller.config["workflows"], self.workflow_id, params, self.assets)
        check_cancel(self.controller.cancel_event)
        self.parameters = validated

    def set_loras(self, stack):
        if self._closed:
            raise OrchestratorError("画像調整を閉じています")
        family = image_loras.family_for(self.workflow_id)
        checked = image_loras.normalize_stack(stack, family)
        params = dict(self.parameters)
        if checked:
            params[image_loras.KEY] = checked
        else:
            params.pop(image_loras.KEY, None)
        self.parameters = _validated(self.controller.config["workflows"], self.workflow_id,
                                     params, self.assets)
        self.record_state("LoRA設定")

    def apply_edits(self, prompts, numeric, checkpoint=None):
        """Validate the entire form before publishing anything."""
        if self._closed:
            raise OrchestratorError("画像調整を閉じています")
        if set(numeric) != set(self.numeric_fields):
            raise OrchestratorError("生成設定の項目が一致しません")
        params = self.canonical_parameters(prompts)
        for key, raw in numeric.items():
            if not isinstance(raw, str):
                raise OrchestratorError(f"{key} の入力は数値文字列で指定してください")
            try:
                value = int(raw) if PARAMS[key][0] == "integer" else float(raw)
            except (TypeError, ValueError, OverflowError) as exc:
                raise OrchestratorError(f"{key} の数値が不正です") from exc
            check_param(key, value)
            params[key] = value
        if self.checkpoint_selectable:
            if checkpoint:
                params["checkpoint_model"] = checkpoint
            else:
                params.pop("checkpoint_model", None)
        params = _validated(self.controller.config["workflows"], self.workflow_id, params, self.assets)
        if self.workflow_id == QWEN21_EDIT_ID and any(
                params.get(key) != self.parameters.get(key) for key in image_prompts.FIELDS):
            self.report = None  # manual instruction no longer matches the displayed plan
        self.parameters = params

    def revise(self, operation, cache, *, japanese=None, instruction=""):
        if operation != "regenerate":
            before = self.english()
            result = super().revise(operation, cache, japanese=japanese, instruction=instruction)
            if self.workflow_id == QWEN21_EDIT_ID and self.english() != before:
                self.report = None
            return result
        if self.workflow_id == QWEN21_EDIT_ID:
            return self.apply_adjustment(instruction)
        result = image_prompts.rewrite_adjustment(self, instruction)
        self.parameters = _validated(self.controller.config["workflows"], self.workflow_id,
                                     result, self.assets)

    def revise_camera(self, value):
        if self._closed or self.workflow_id not in camera_spec.IDS:
            raise OrchestratorError("カメラ変更は対応するT2I専用です")
        spec = camera_spec.normalize(value)
        old = camera_spec.normalize(self.parameters.get(camera_spec.KEY))
        if spec == old:
            return
        if not spec:
            # Unset constraints without changing the already reviewed image text.
            self.parameters = {k: v for k, v in self.parameters.items() if k != camera_spec.KEY}
            return
        result = image_prompts.revise_bundle(self, "指定したカメラ設定だけを反映し、他の内容は維持する。",
                                            camera_update=spec)
        self.parameters = _validated(self.controller.config["workflows"], self.workflow_id,
                                     result, self.assets)

    def generate(self):
        if self.workflow_id != QWEN21_EDIT_ID:
            return super().generate()
        if native_image_edit.pending(self.parameters):
            raise OrchestratorError("新しい修正指示を反映してからネイティブ編集を生成してください")
        # Keep the source entry's request for non-native modes. A native-edit
        # history must describe THIS edit, rather than the original T2I request.
        previous = self.request
        if self.report and self.report.get("mode") == QWEN21_EDIT_ID:
            self.request = self.report["instruction"]
        elif (self.revisions.original.workflow_id != QWEN21_EDIT_ID
              or self.parameters["positive_prompt"] != self.revisions.original.parameters["positive_prompt"]
              or self.assets.get("image") != self.revisions.original.assets.get("image")):
            self.request = self.parameters["positive_prompt"]
        try:
            return super().generate()
        finally:
            self.request = previous

    def generate_variant(self, *, fixed_seed=True):
        """A random seed is chosen once, and becomes visible only on success."""
        old = self.parameters
        diagnostic = None
        try:
            if not fixed_seed:
                self.parameters = {**old, "seed": secrets.randbits(32)}
            diagnostic = self._diagnostic_start(
                "generate", phase="generation", fixed_seed=fixed_seed,
                plan_id=(self.report or {}).get("diagnostic_id"),
                report=self.report,
            )
            completed = self.generate()
            if diagnostic is not None:
                result, images, history_id = completed
                self._diagnostic_update(
                    diagnostic, status="completed" if result.get("status") == "completed" else "not_completed",
                    phase="returned", result_status=result.get("status"),
                    parameters_after=result.get("parameters"), history_id=history_id,
                    job_id=result.get("job_id"), prompt_id=result.get("prompt_id"),
                    outputs=[Path(path).name for path in images],
                )
            return completed
        except BaseException as exc:
            self._diagnostic_error(diagnostic, exc)
            raise
        finally:
            self.parameters = old

    def accept_completed(self, completed):
        result, images, history_id = completed
        if result.get("status") != "completed" or result.get("workflow_id") != self.workflow_id:
            raise OrchestratorError("調整結果のワークフローが一致しません")
        paths = tuple(Path(p) for p in images if image_file(p))
        if not paths:
            raise OrchestratorError("調整結果の画像が取得できません")
        params = _validated(self.controller.config["workflows"], self.workflow_id,
                            result["parameters"], self.assets)
        self.parameters = copy.deepcopy(params)
        self.results.extend(paths)
        self.result_parameters.extend(copy.deepcopy(params) for _ in paths)
        self.result_states.extend(AdjustmentState.capture(self) for _ in paths)
        self.record_state("生成結果")
        return paths[-1], history_id

    def adopt_result(self, path):
        """Change only the comparison baseline. Keep the real source untouched."""
        path = Path(path)
        if path not in self.results or not image_file(path):
            raise OrchestratorError("調整結果から基準画像を選択してください")
        base = copy_frozen_asset(path, Path(self._temporary.name), "base_" + uuid.uuid4().hex)
        self.base_image, self.base_name = base, path.name
        # Older revisions/results may still refer to the previous base.

    def use_base_as_input(self):
        """Explicitly switch to the registered I2I graph with the selected baseline.

        Old masks/pose/composition no longer describe the new source. Drop them
        rather than silently applying them to a different image.
        """
        if not self.can_use_base_as_input():
            raise OrchestratorError("現在のモデルはこのI2I編集に対応していません")
        workflows = self.controller.config["workflows"]
        binds = workflows[I2I]["bindings"]
        params = {key: value for key, value in self.parameters.items()
                  if (key in binds and key not in IMAGE_INPUTS) or key in ("checkpoint_model", image_prompts.KEY, image_loras.KEY)}
        assets = {"image": self.base_image, "mask_image": None,
                  "pose_image": None, "composition_image": None}
        validated = _validated(workflows, I2I, params, assets)
        self.workflow_id = I2I
        self.parameters = validated
        self.assets = assets
        # Keep frozen inputs until the session closes so old results can be restored.
        self.fields = tuple(key for key in ("positive_prompt", "negative_prompt") if key in binds)
        self.context = {**self.context, "prompt_profile": None}
