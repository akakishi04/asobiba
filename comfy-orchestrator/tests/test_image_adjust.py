"""Independent refinement state, exact prepared generation, and input safety."""
import base64
import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import threading

from comfy_orchestrator import core, image_prompts, camera_spec, adjustment_planner, lmstudio, native_image_edit, edit_scope
from comfy_orchestrator.adjustment_history import AdjustmentState
from comfy_orchestrator.history import HistoryStore
from comfy_orchestrator.image_adjust import ImageAdjustDraft, can_adjust, I2I, adjustment_model_choices
from comfy_orchestrator.model_profiles import ANIMA_ID, WAI_ID, QWEN_ID, QWEN_FAST_ID, QWEN21_ID, QWEN21_EDIT_ID, ImageModelChoice
from comfy_orchestrator.model_registry import registration, image_key

CONFIG = Path(__file__).resolve().parents[1] / "config.example.json"


class ImageAdjustmentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store = HistoryStore(self.root)
        self.config = core.load_config(CONFIG)
        self.controller = Mock(config=self.config, cancel_event=threading.Event(), journal=None,
                               history_store=self.store)
        self.image = self.store.outputs / "first.png"
        self.image.write_bytes(b"first")
        self.other = self.store.outputs / "other.png"
        self.other.write_bytes(b"other")

    def entry(self, workflow="wai_t2i_basic", params=None, **kwargs):
        return self.store.record(prompt_id=workflow + str(len(self.store.list_entries())),
            workflow_id=workflow, kind=self.config["workflows"][workflow]["kind"],
            request_text="tree", parameters={"positive_prompt": "tree", "seed": 19, **(params or {})},
            images=[self.image], **kwargs)

    def draft(self, entry=None, selected=None):
        draft = ImageAdjustDraft.from_history(self.controller, entry or self.entry(), selected)
        self.addCleanup(draft.close)
        return draft

    def values(self, draft, **changes):
        return {**{k: str(draft.parameters[k]) for k in draft.numeric_fields}, **changes}

    def completed(self, draft, image=None, **changes):
        return {"status": "completed", "workflow_id": draft.workflow_id,
                "parameters": {**draft.parameters, **changes}}, [image or self.other], "result-id"

    def diagnostics(self, draft):
        folder = self.store.data / "image_adjustments" / draft.group_id
        return [json.loads(path.read_text(encoding="utf-8")) for path in folder.glob("*.json")]

    def test_instruction_draft_survives_reopen_and_is_scoped_to_exact_image(self):
        entry = self.entry()
        first = self.draft(entry)
        baseline = first.instruction_baseline()
        first.instruction_store.save(baseline, "  修正指示\nもう一行  ")
        first.close()
        reopened = self.draft(entry)
        self.assertEqual(reopened.instruction_store.load(reopened.instruction_baseline()),
                         "  修正指示\nもう一行  ")
        other = dict(baseline, name=self.other.name)
        self.assertEqual(reopened.instruction_store.load(other), "")
        other = dict(baseline, sha256="0" * 64)
        self.assertEqual(reopened.instruction_store.load(other), "")
        reopened.instruction_store.save(baseline, "")
        self.assertEqual(reopened.instruction_store.load(baseline), "")

    def test_instruction_draft_recovers_previous_failed_diagnostic_only_for_same_baseline(self):
        entry = self.entry()
        first = self.draft(entry)
        with patch.object(image_prompts, "rewrite_adjustment",
                          side_effect=core.OrchestratorError("bad rewrite")):
            with self.assertRaises(core.OrchestratorError):
                first.apply_adjustment("復元する指示")
        first.close()
        reopened = self.draft(entry)
        baseline = reopened.instruction_baseline()
        self.assertEqual(reopened.instruction_store.load(baseline), "復元する指示")
        self.assertEqual(reopened.instruction_store.load(dict(baseline, sha256="0" * 64)), "")
        reopened.instruction_store.save(baseline, "")
        self.assertEqual(reopened.instruction_store.load(baseline), "")

    def test_diagnostic_plan_and_generation_survive_window_close(self):
        draft = self.draft()
        observation = {key: "観察" for key in adjustment_planner.OBSERVATION_FIELDS}
        reply = {"tags": {"positive_prompt": "green tree", "negative_prompt": "bad"},
                 "natural": {"positive_prompt": "A green tree.", "negative_prompt": "Avoid blur."},
                 "report": {"preserve": [], "change": ["木を緑に"], "remove": []}}

        def rewrite(client, instance, system, payload, schema, name, validate, *args, **kwargs):
            return validate(reply)

        with patch.object(draft, "_session", side_effect=lambda action, **kw: action(None, None)), \
                patch.object(adjustment_planner, "observe_source", return_value=observation), \
                patch.object(image_prompts, "request_validated", side_effect=rewrite):
            draft.apply_adjustment("木を緑に", visual=True)
        self.controller.generate_prepared.side_effect = lambda request, workflow, params, **kw: (
            {"status": "completed", "workflow_id": workflow, "parameters": params,
             "job_id": "test-job", "prompt_id": "test-prompt"}, [self.other], "result-id")
        with patch("comfy_orchestrator.image_adjust.secrets.randbits", return_value=4321):
            draft.generate_variant(fixed_seed=False)
        self.assertEqual(draft.parameters["seed"], 19)
        draft.close()
        records = {row["operation"]: row for row in self.diagnostics(draft)}
        plan, generation = records["plan"], records["generate"]
        self.assertEqual(plan["status"], "completed")
        self.assertEqual(plan["instruction"], "木を緑に")
        self.assertEqual(plan["observation"], observation)
        self.assertEqual(plan["parameters_before"]["positive_prompt"], "tree")
        self.assertEqual(plan["parameters_after"]["positive_prompt"], "green tree")
        self.assertEqual(plan["source_history_id"], draft.source_history_id)
        self.assertEqual(len(plan["baseline"]["sha256"]), 64)
        self.assertEqual(generation["plan_id"], plan["operation_id"])
        self.assertEqual(generation["parameters_before"]["seed"], 4321)
        self.assertEqual(generation["history_id"], "result-id")
        self.assertEqual(generation["job_id"], "test-job")
        self.assertEqual(generation["outputs"], [self.other.name])

    def test_malformed_explanation_does_not_discard_valid_prompt_pairs(self):
        draft = self.draft()
        reply = {"tags": {"positive_prompt": "green tree", "negative_prompt": "bad"},
                 "natural": {"positive_prompt": "A green tree.", "negative_prompt": "Avoid blur."},
                 "report": {"preserve": "庭を維持", "change": ["木を緑に", "", 42],
                            "remove": None}}

        def rewrite(client, instance, system, payload, schema, name, validate, *args, **kwargs):
            self.assertIn("JSON arrays of nonempty strings", system)
            return validate(reply)

        with patch.object(draft, "_session", side_effect=lambda action, **kw: action(None, None)), \
                patch.object(image_prompts, "request_validated", side_effect=rewrite):
            draft.apply_adjustment("木を緑に")
        self.assertEqual(draft.parameters["positive_prompt"], "green tree")
        self.assertEqual(draft.report["preserve"], ["庭を維持"])
        self.assertEqual(draft.report["change"], ["木を緑に"])
        self.assertEqual(draft.report["report_unavailable"], ["remove"])
        self.assertTrue(draft.report["report_warnings"])
        text = adjustment_planner.report_text(draft.report)
        self.assertIn("取得不可", text)
        self.assertIn("形式の問題", text)
        row, = self.diagnostics(draft)
        self.assertEqual(row["report"]["report_warnings"], draft.report["report_warnings"])

    def test_report_item_count_and_length_no_longer_abort_plan(self):
        values = [f"維持項目{i}" for i in range(12)] + ["長" * 300]
        report = adjustment_planner.normalize_report(
            {"preserve": values, "change": [], "remove": []})
        self.assertEqual(report["preserve"], values)
        self.assertEqual(report["report_unavailable"], [])
        self.assertEqual(report["report_warnings"], [])
        missing = adjustment_planner.normalize_report(None)
        self.assertEqual(set(missing["report_unavailable"]), {"preserve", "change", "remove"})

    def test_bad_execution_prompt_still_rejected_with_invalid_explanation(self):
        draft = self.draft()
        before = AdjustmentState.capture(draft)
        reply = {"tags": {"positive_prompt": "", "negative_prompt": "bad"},
                 "natural": {"positive_prompt": "A green tree.", "negative_prompt": "Avoid blur."},
                 "report": {"preserve": None, "change": [], "remove": []}}
        def rewrite(client, instance, system, payload, schema, name, validate, *args, **kwargs):
            return validate(reply)
        with patch.object(draft, "_session", side_effect=lambda action, **kw: action(None, None)), \
                patch.object(image_prompts, "request_validated", side_effect=rewrite):
            with self.assertRaises(core.OrchestratorError):
                draft.apply_adjustment("木を緑に")
        self.assertEqual(AdjustmentState.capture(draft), before)
        self.controller.generate_prepared.assert_not_called()

    def test_toon_adjustment_keeps_json_output_contract(self):
        from comfy_orchestrator import structured_format
        import importlib.util
        if importlib.util.find_spec("toon_format") is None:
            self.skipTest("optional TOON dependency is not installed")
        import toon_format
        draft = self.draft()
        draft.controller.config["llm"]["structured_input_format"] = "toon"
        reply = {"tags": {"positive_prompt": "green tree", "negative_prompt": "bad"},
                 "natural": {"positive_prompt": "A green tree.", "negative_prompt": "Avoid blur."},
                 "report": {"preserve": [], "change": ["木を緑に"], "remove": []}}

        def rewrite(client, instance, system, payload, schema, name, validate, *args, **kwargs):
            self.assertIsInstance(payload, structured_format.StructuredText)
            self.assertEqual(payload.input_format, "toon")
            data = toon_format.loads(str(payload).split("\n", 2)[2].rsplit("\nEND TOON DATA", 1)[0])
            self.assertEqual(data["latest_instruction"], "木を緑に")
            self.assertEqual(data["current_prompts"]["tags"]["positive_prompt"], "tree")
            self.assertIn("report", schema["required"])
            return validate(reply)

        with patch.object(draft, "_session", side_effect=lambda action, **kw: action(None, None)), \
                patch.object(image_prompts, "request_validated", side_effect=rewrite):
            draft.apply_adjustment("木を緑に")
        self.assertEqual(draft.parameters["positive_prompt"], "green tree")
        row, = self.diagnostics(draft)
        self.assertEqual(row["structured_input_format"], "toon")

    def test_diagnostic_retains_observation_when_rewrite_fails(self):
        draft = self.draft()
        before = AdjustmentState.capture(draft)
        observation = {key: "観察" for key in adjustment_planner.OBSERVATION_FIELDS}
        with patch.object(draft, "_session", side_effect=lambda action, **kw: action(None, None)), \
                patch.object(adjustment_planner, "observe_source", return_value=observation), \
                patch.object(image_prompts, "request_validated", side_effect=core.OrchestratorError("bad rewrite")):
            with self.assertRaisesRegex(core.OrchestratorError, "bad rewrite"):
                draft.apply_adjustment("木を緑に", visual=True)
        self.assertEqual(AdjustmentState.capture(draft), before)
        row, = self.diagnostics(draft)
        self.assertEqual(row["phase"], "rewrite")
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["observation"], observation)
        self.assertIn("bad rewrite", row["error"]["message"])

    def test_diagnostic_generation_failure_and_cancellation(self):
        from comfy_orchestrator.jobs import JobCancellationRequested
        draft = self.draft()
        for error in (core.OrchestratorError("generation failed"), JobCancellationRequested("cancel")):
            self.controller.generate_prepared.side_effect = error
            with self.assertRaises(type(error)):
                draft.generate_variant()
        self.assertEqual({row["status"] for row in self.diagnostics(draft)}, {"failed", "cancelled"})

    def test_diagnostic_io_failure_does_not_block_generation(self):
        draft = self.draft()
        self.controller.generate_prepared.return_value = self.completed(draft)
        with patch.object(draft.diagnostics, "write", side_effect=OSError("disk full")):
            completed = draft.generate_variant()
        self.assertEqual(completed[2], "result-id")
        self.assertTrue(any("診断ログの保存に失敗" in str(call)
                            for call in self.controller.note.call_args_list))

    def test_lora_settings_follow_undo_and_compatible_routes(self):
        draft = self.draft()
        stack = [{"family": "sdxl", "filename": "style.safetensors",
                  "strength_model": 0.8, "strength_clip": 0.2}]
        draft.set_loras(stack)
        self.assertEqual(draft.parameters["loras"], stack)
        draft.move_revision(0)
        self.assertNotIn("loras", draft.parameters)
        draft.move_revision(1)
        self.assertEqual(draft.parameters["loras"], stack)
        draft.use_base_as_input()
        self.assertEqual(draft.parameters["loras"], stack)
        self.controller.generate_prepared.return_value = self.completed(draft)
        draft.generate_variant()
        self.assertEqual(self.controller.generate_prepared.call_args.args[2]["loras"], stack)

    def test_initial_inputs_are_frozen_and_workflow_is_not_changed(self):
        source = self.root / "source.png"
        source.write_bytes(b"source")
        entry = self.entry(I2I, reference_image=source)
        draft = self.draft(entry)
        self.assertEqual(draft.workflow_id, I2I)
        self.assertEqual(draft.base_image.read_bytes(), b"first")
        self.assertEqual(draft.assets["image"].read_bytes(), b"source")
        self.assertNotEqual(draft.assets["image"], entry.reference_image)
        self.image.write_bytes(b"changed")
        entry.reference_image.write_bytes(b"changed input")
        self.assertEqual(draft.base_image.read_bytes(), b"first")
        self.assertEqual(draft.assets["image"].read_bytes(), b"source")

    def test_direct_edit_uses_prepared_generation_without_interpretation(self):
        draft = self.draft()
        draft.apply_edits({"positive_prompt": "green tree", "negative_prompt": "bad"},
                          self.values(draft, steps="12", cfg="4.25"))
        self.controller.generate_prepared.return_value = self.completed(draft)
        result = draft.generate_variant()
        self.controller.generate.assert_not_called()
        self.controller.generate_prepared.assert_called_once()
        _, workflow, params = self.controller.generate_prepared.call_args.args
        self.assertEqual(workflow, "wai_t2i_basic")
        self.assertEqual((params["positive_prompt"], params["steps"], params["cfg"], params["seed"]),
                         ("green tree", 12, 4.25, 19))
        self.assertIsNone(self.controller.generate_prepared.call_args.kwargs["image"])
        draft.accept_completed(result)
        self.assertEqual(draft.results, [self.other])
        self.assertEqual(draft.result_parameters[0]["seed"], 19)

    def test_random_seed_published_only_on_success(self):
        draft = self.draft()
        self.controller.generate_prepared.side_effect = lambda request, workflow, params, **kw: (
            {"status": "completed", "workflow_id": workflow, "parameters": params}, [self.other], "id")
        with patch("comfy_orchestrator.image_adjust.secrets.randbits", return_value=4321):
            result = draft.generate_variant(fixed_seed=False)
        self.assertEqual(draft.parameters["seed"], 19)
        draft.accept_completed(result)
        self.assertEqual(draft.parameters["seed"], 4321)
        self.controller.generate_prepared.side_effect = core.OrchestratorError("failure")
        with patch("comfy_orchestrator.image_adjust.secrets.randbits", return_value=1234):
            with self.assertRaises(core.OrchestratorError):
                draft.generate_variant(fixed_seed=False)
        self.assertEqual(draft.parameters["seed"], 4321)

    def test_baseline_adoption_does_not_change_input_until_explicit_i2i(self):
        draft = self.draft()
        draft.accept_completed(self.completed(draft))
        before = dict(draft.parameters)
        draft.adopt_result(self.other)
        self.assertEqual(draft.base_image.read_bytes(), b"other")
        self.assertEqual(draft.parameters, before)
        self.assertIsNone(draft.assets["image"])
        draft.use_base_as_input()
        self.assertEqual(draft.workflow_id, I2I)
        self.assertEqual(draft.assets["image"], draft.base_image)
        self.assertNotIn("width", draft.parameters)
        self.assertIn("denoise", draft.parameters)
        self.assertEqual(draft.parameters["positive_prompt"], before["positive_prompt"])
        new = self.store.outputs / "new.png"
        new.write_bytes(b"new")
        draft.accept_completed(self.completed(draft, new))
        old_source = draft.assets["image"]
        draft.adopt_result(new)
        self.assertEqual(old_source.read_bytes(), b"other")
        self.assertEqual(draft.assets["image"], old_source)
        draft.use_base_as_input()
        # Result restoration still needs the exact frozen source.
        self.assertTrue(old_source.exists())
        self.assertEqual(draft.assets["image"].read_bytes(), b"new")
        self.assertTrue(self.other.is_file())

    def test_inpaint_inputs_preserved_and_then_cleared_only_on_i2i_switch(self):
        source = self.root / "source.png"
        mask = self.root / "mask.png"
        source.write_bytes(b"source")
        mask.write_bytes(b"mask")
        draft = self.draft(self.entry("wai_inpaint_basic", reference_image=source, mask_image=mask))
        self.assertEqual(draft.assets["mask_image"].read_bytes(), b"mask")
        draft.use_base_as_input()
        self.assertIsNone(draft.assets["mask_image"])
        self.assertEqual(draft.assets["image"], draft.base_image)
        self.assertTrue(mask.is_file())

    def test_invalid_edit_is_atomic_and_fixed_model_constraints_are_real(self):
        draft = self.draft()
        old = dict(draft.parameters)
        for edits in ({"steps": "1.5"}, {"width": "123"}, {"cfg": "nan"}):
            with self.assertRaises(core.OrchestratorError):
                draft.apply_edits(draft.english(), self.values(draft, **edits))
            self.assertEqual(draft.parameters, old)
        turbo = "sd_xl_turbo_1.0_fp16.safetensors"
        with self.assertRaises(core.OrchestratorError):
            draft.apply_edits(draft.english(), self.values(draft), turbo)
        draft.apply_edits(draft.english(), self.values(draft, steps="4", cfg="1"), turbo)
        self.assertFalse(draft.can_use_base_as_input())
        with self.assertRaises(core.OrchestratorError):
            draft.use_base_as_input()
        self.assertEqual(draft.workflow_id, "wai_t2i_basic")

    def test_qwen_lightning_keeps_fixed_sampler_and_cannot_convert_to_sdxl(self):
        draft = self.draft(self.entry(core.QWEN_LIGHTNING_ID))
        self.assertTrue(draft.fixed_sampler())
        self.assertFalse(draft.checkpoint_selectable)
        self.assertFalse(draft.can_use_base_as_input())
        with self.assertRaises(core.OrchestratorError):
            draft.apply_edits(draft.english(), self.values(draft, width="1032"))
        with self.assertRaises(core.OrchestratorError):
            draft.apply_edits(draft.english(), self.values(draft, steps="8"))

    def test_t2i_switch_uses_other_prompt_and_target_defaults_without_llm(self):
        tags = {"positive_prompt": "tree", "negative_prompt": "bad"}
        natural = {"positive_prompt": "A tree.", "negative_prompt": "Avoid blur."}
        bundle = image_prompts.make_bundle("wai_t2i_basic", tags, natural)
        draft = self.draft(self.entry(params={**tags, image_prompts.KEY: bundle}))
        draft.switch_t2i(core.QWEN_LIGHTNING_ID)
        self.assertEqual(draft.english(), natural)
        self.assertEqual((draft.parameters["steps"], draft.parameters["cfg"], draft.parameters["seed"]),
                         (4, 1, 19))
        self.assertEqual(draft.parameters[image_prompts.KEY]["active_format"], "natural")
        draft.switch_t2i("wai_t2i_basic")
        self.assertEqual(draft.english(), tags)
        self.assertEqual(draft.parameters["steps"], 28)
        self.controller.generate.assert_not_called()
        self.controller.generate_prepared.assert_not_called()

    def test_switch_without_other_format_or_from_i2i_refused(self):
        draft = self.draft()
        original = dict(draft.parameters)
        with self.assertRaises(core.OrchestratorError):
            draft.switch_t2i(core.QWEN_T2I_ID)
        self.assertEqual(draft.parameters, original)
        self.assertEqual(draft.workflow_id, "wai_t2i_basic")
        draft.use_base_as_input()
        self.assertEqual(draft.t2i_choices(), ())
        with self.assertRaises(core.OrchestratorError):
            draft.switch_t2i(core.QWEN_T2I_ID)

    def test_adjustment_picker_shares_all_concrete_t2i_choices_and_filters_i2i(self):
        draft = self.draft()
        default = ImageModelChoice("WAI", WAI_ID, core.DEFAULT_SDXL_CHECKPOINT)
        other = ImageModelChoice("Illustrious", WAI_ID, "otherIllustrious.safetensors")
        turbo = ImageModelChoice("Turbo", WAI_ID, "sd_xl_turbo_1.0_fp16.safetensors")
        anima = ImageModelChoice("AnimaIka", ANIMA_ID, "AnimaIka.safetensors")
        qwen = ImageModelChoice("Qwen", QWEN_ID)
        registered = ImageModelChoice("Custom Qwen", QWEN_ID, image_key("qwen", "custom.safetensors"))
        fast = ImageModelChoice("Lightning", QWEN_FAST_ID)
        available = (default, other, turbo, anima, qwen, registered, fast)
        choices, current = adjustment_model_choices(draft, available)
        self.assertEqual(choices, available)
        self.assertEqual(current, default)
        missing, current = adjustment_model_choices(draft, (anima, qwen))
        self.assertEqual(current.filename, core.DEFAULT_SDXL_CHECKPOINT)
        self.assertIn(current, missing)
        draft.use_base_as_input()
        choices, current = adjustment_model_choices(draft, available)
        self.assertEqual([(c.workflow_id, c.filename) for c in choices],
                         [(I2I, default.filename), (I2I, other.filename)])
        self.assertEqual(current.workflow_id, I2I)

    def test_model_switch_converts_only_missing_format_and_is_atomic(self):
        draft = self.draft()
        old_pair = draft.english()
        before = copy.deepcopy(draft.parameters)
        target = ImageModelChoice("Qwen", QWEN_ID)
        natural = {"positive_prompt": "A tree.", "negative_prompt": "Avoid blur."}
        def convert(client, instance, system, payload, schema, name, validate, *args, **kwargs):
            self.assertEqual(name, "image_prompt_convert")
            self.assertEqual(json.loads(payload)["source"], old_pair)
            self.assertEqual(json.loads(payload)["target_format"], "natural")
            return validate(natural)
        with patch.object(draft, "_session", side_effect=core.OrchestratorError("offline")):
            with self.assertRaises(core.OrchestratorError):
                draft.switch_model(target)
        self.assertEqual(draft.parameters, before)
        self.assertEqual(draft.workflow_id, WAI_ID)
        with patch.object(draft, "_session", side_effect=lambda action: action(None, None)), \
                patch.object(image_prompts, "request_validated", side_effect=convert) as send:
            draft.switch_model(target)
        send.assert_called_once()
        self.assertEqual(draft.workflow_id, QWEN_ID)
        self.assertEqual(draft.english(), natural)
        self.assertEqual(draft.parameters[image_prompts.KEY]["prompts"]["tags"], old_pair)
        self.assertEqual(draft.parameters["seed"], before["seed"])
        self.assertEqual(draft.parameters["width"], before["width"])
        self.assertEqual(draft.parameters["height"], before["height"])
        self.assertEqual((draft.parameters["steps"], draft.parameters["cfg"]), (50, 4))
        with patch.object(draft, "_session") as session:
            draft.switch_model(ImageModelChoice("Lightning", QWEN_FAST_ID))
            draft.switch_model(ImageModelChoice("WAI", WAI_ID, core.DEFAULT_SDXL_CHECKPOINT))
            session.assert_not_called()
        self.assertEqual(draft.english(), old_pair)
        self.controller.generate.assert_not_called()
        self.controller.generate_prepared.assert_not_called()

    def test_concrete_checkpoint_switch_uses_recommended_and_fixed_defaults(self):
        draft = self.draft()
        old_pair = draft.english()
        turbo = ImageModelChoice("Turbo", WAI_ID, "sd_xl_turbo_1.0_fp16.safetensors")
        custom = registration("sdxl", "custom.safetensors", 26, 4.5)
        registered = ImageModelChoice("Custom", WAI_ID, image_key("sdxl", custom.filename))
        with patch.object(draft, "_session") as session:
            draft.switch_model(turbo)
            self.assertEqual((draft.parameters["steps"], draft.parameters["cfg"]), (4, 1))
            draft.switch_model(registered, registrations=(custom,))
            self.assertEqual((draft.parameters["steps"], draft.parameters["cfg"]), (26, 4.5))
            self.assertEqual(draft.parameters["checkpoint_model"], registered.filename)
            self.assertEqual(draft.english(), old_pair)
            session.assert_not_called()
        draft.use_base_as_input()
        assets = dict(draft.assets)
        denoise = draft.parameters["denoise"]
        with self.assertRaises(core.OrchestratorError):
            draft.switch_model(turbo)
        draft.switch_model(ImageModelChoice("WAI", I2I, core.DEFAULT_SDXL_CHECKPOINT))
        self.assertEqual(draft.assets, assets)
        self.assertEqual(draft.parameters["denoise"], denoise)

    def test_latest_revision_rebuilds_both_formats_and_releases_conflicting_camera_only(self):
        tags = {"positive_prompt": "standing, red coat, black hair, from below", "negative_prompt": "sitting, blurry"}
        natural = {"positive_prompt": "A black-haired woman stands in a red coat. Look up at the subject from a low angle.",
                   "negative_prompt": "Avoid sitting and blur."}
        params = image_prompts.bind_bundle(WAI_ID,
            {**tags, camera_spec.KEY: {"elevation": "low", "shot_size": "full"}}, natural)
        draft = self.draft(self.entry(params=params))
        before = copy.deepcopy(draft.parameters)
        reply = {
            "tags": {"positive_prompt": "sitting, blue coat, black hair, from above, from below", "negative_prompt": "blurry"},
            "natural": {"positive_prompt": "A seated black-haired woman wears a blue coat, viewed from above. Look up at the subject from a low angle.",
                        "negative_prompt": "Avoid blur."},
            "release_camera_fields": ["elevation"],
        }
        def rewrite(client, instance, system, payload, schema, name, validate, *args, **kwargs):
            self.assertEqual(name, "image_adjust_rewrite")
            self.assertIn("LATEST REVISION IS AUTHORITATIVE", system)
            self.assertIn("superseded attributes", system)
            self.assertNotIn("original_request", json.loads(payload))
            self.assertEqual(json.loads(payload)["latest_instruction"], "青いコートで座る、俯瞰")
            return validate(reply)
        with patch.object(draft, "_session", side_effect=lambda action: action(None, None)), \
                patch.object(image_prompts, "request_validated", side_effect=rewrite) as send:
            draft.revise("regenerate", None, instruction="青いコートで座る、俯瞰")
        send.assert_called_once()
        _, bundle = image_prompts.split_saved(draft.parameters, WAI_ID)
        self.assertEqual(bundle["instructions"], ["青いコートで座る、俯瞰"])
        self.assertEqual(draft.parameters[camera_spec.KEY], {"shot_size": "full"})
        self.assertNotIn("from below", bundle["prompts"]["tags"]["positive_prompt"])
        self.assertNotIn("low angle", bundle["prompts"]["natural"]["positive_prompt"])
        self.assertIn("full body", bundle["prompts"]["tags"]["positive_prompt"])
        self.assertIn("blue coat", bundle["prompts"]["tags"]["positive_prompt"])
        self.assertIn("blue coat", bundle["prompts"]["natural"]["positive_prompt"])
        self.assertNotIn("sitting", bundle["prompts"]["tags"]["negative_prompt"])
        self.assertEqual(draft.parameters["seed"], before["seed"])

    def test_unchanged_active_or_stale_alternate_is_not_published(self):
        tags = {"positive_prompt": "red coat", "negative_prompt": "bad"}
        natural = {"positive_prompt": "A red coat.", "negative_prompt": "Avoid blur."}
        params = image_prompts.bind_bundle(WAI_ID, tags, natural)
        draft = self.draft(self.entry(params=params))
        before = copy.deepcopy(draft.parameters)
        for reply in (
                {"tags": tags, "natural": {**natural, "positive_prompt": "A blue coat."}},
                {"tags": {**tags, "positive_prompt": "blue coat"}, "natural": natural}):
            with self.subTest(reply=reply):
                with patch.object(draft, "_session", side_effect=lambda action: action(None, None)), \
                        patch.object(image_prompts, "request_validated",
                                     side_effect=lambda client, instance, system, payload, schema, name, validate, *args, **kwargs: validate(reply)):
                    with self.assertRaises(core.OrchestratorError):
                        draft.revise("regenerate", None, instruction="青いコート")
                self.assertEqual(draft.parameters, before)

    def test_visual_i2i_uses_same_frozen_baseline_for_observation_and_generation(self):
        source = self.root / "previous_input.png"
        source.write_bytes(b"old source")
        draft = self.draft(self.entry(I2I, reference_image=source))
        old_source = draft.assets["image"]
        before = copy.deepcopy(draft.parameters)
        observation = {key: "確認した外見" for key in adjustment_planner.OBSERVATION_FIELDS}
        reply = {"tags": {"positive_prompt": "green tree, garden", "negative_prompt": "blurry"},
                 "natural": {"positive_prompt": "A green tree in a garden.", "negative_prompt": "Avoid blur."},
                 "report": {"preserve": ["庭"], "change": ["緑色の木"], "remove": []}}
        client = SimpleNamespace(settings={"model": "test", "image_reasoning": "auto"},
                                 loaded_context_length=32768, _vision_supported=True)
        calls = []

        def response(settings, route, payload):
            calls.append(payload)
            self.assertEqual(route, "/v1/chat/completions")
            self.assertNotIn("max_tokens", payload)
            self.assertEqual(payload["model"], "loaded")
            name = payload["response_format"]["json_schema"]["name"]
            content = payload["messages"][1]["content"]
            if name == "image_adjust_observation":
                self.assertEqual(content[1]["type"], "image_url")
                self.assertEqual(base64.b64decode(content[1]["image_url"]["url"].split(",", 1)[1]), b"first")
                self.assertEqual(draft.assets["image"], draft.base_image)
                return {"choices": [{"message": {"content": json.dumps(observation)}}]}
            self.assertEqual(name, "image_adjust_rewrite")
            data = json.loads(content)
            self.assertEqual(data["visual_observation"], observation)
            self.assertEqual(data["generation_mode"], I2I)
            self.assertEqual(data["denoise"], before["denoise"])
            self.assertEqual(data["latest_instruction"], "木を緑色に")
            return {"choices": [{"message": {"content": json.dumps(reply)}}]}

        with patch.object(draft, "_session", side_effect=lambda action, **kw: action(client, "loaded")) as session, \
                patch.object(lmstudio, "_request", side_effect=response):
            draft.apply_adjustment("木を緑色に", visual=True)
        self.assertEqual(session.call_count, 1)
        self.assertTrue(session.call_args.kwargs["visual"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(draft.report["change"], ["緑色の木"])
        self.assertEqual(draft.report["observation"], observation)
        self.assertEqual(draft.parameters["seed"], before["seed"])
        self.assertEqual(draft.parameters["denoise"], before["denoise"])
        self.assertEqual(draft.assets["image"], draft.base_image)
        self.assertNotEqual(draft.assets["image"], old_source)
        self.controller.generate_prepared.return_value = self.completed(draft)
        draft.generate_variant()
        self.controller.generate_prepared.assert_called_once()
        self.assertEqual(self.controller.generate_prepared.call_args.kwargs["image"], draft.base_image)
        draft.move_revision(0)
        self.assertEqual(draft.parameters, before)
        self.assertEqual(draft.assets["image"], old_source)
        self.assertIsNone(draft.report)
        draft.move_revision(1)
        self.assertEqual(draft.assets["image"], draft.base_image)
        self.assertEqual(draft.report["change"], ["緑色の木"])

    def test_failed_or_unsupported_vision_does_not_change_draft(self):
        source = self.root / "source.png"
        source.write_bytes(b"old")
        draft = self.draft(self.entry(I2I, reference_image=source))
        before = AdjustmentState.capture(draft)
        client = SimpleNamespace(_vision_supported=False, settings={})
        with patch.object(draft, "_session", side_effect=lambda action, **kw: action(client, "loaded")), \
                patch.object(lmstudio, "_request") as send:
            with self.assertRaisesRegex(core.OrchestratorError, "画像認識に対応"):
                draft.apply_adjustment("木を緑色に", visual=True)
            send.assert_not_called()
        self.assertEqual(AdjustmentState.capture(draft), before)
        self.assertEqual(len(draft.revisions.entries), 1)
        self.controller.generate_prepared.assert_not_called()

    def test_text_only_adjustment_has_no_image_request_and_no_i2i_rebind_for_t2i(self):
        draft = self.draft()
        reply = {"tags": {"positive_prompt": "green tree", "negative_prompt": "bad"},
                 "natural": {"positive_prompt": "A green tree.", "negative_prompt": "Avoid blur."},
                 "report": {"preserve": [], "change": ["緑色に変更"], "remove": []}}
        def rewrite(client, instance, system, payload, schema, name, validate, *args, **kwargs):
            self.assertIsNone(json.loads(payload)["visual_observation"])
            self.assertIn("report", schema["required"])
            return validate(reply)
        with patch.object(draft, "_session", side_effect=lambda action: action(None, None)) as session, \
                patch.object(adjustment_planner, "observe_source") as observe, \
                patch.object(image_prompts, "request_validated", side_effect=rewrite):
            draft.apply_adjustment("緑色に変更", visual=False)
        session.assert_called_once()
        observe.assert_not_called()
        self.assertIsNone(draft.assets["image"])
        self.assertIsNone(draft.report["observation"])
        self.assertIn("green tree", draft.parameters["positive_prompt"])

    def test_switch_routes_and_restore_exact_previous_settings(self):
        tags = {"positive_prompt": "tree", "negative_prompt": "bad"}
        natural = {"positive_prompt": "A tree.", "negative_prompt": "Avoid blur."}
        draft = self.draft(self.entry(params=image_prompts.bind_bundle(WAI_ID, tags, natural)))
        initial = AdjustmentState.capture(draft)
        draft.switch_adjustment_route("i2i", checkpoint=core.DEFAULT_SDXL_CHECKPOINT)
        self.assertEqual(draft.adjustment_route, "i2i")
        self.assertEqual(draft.assets["image"], draft.base_image)
        self.assertEqual(draft.parameters["seed"], 19)
        self.assertEqual(draft.parameters["denoise"], 0.53)
        draft.apply_edits(draft.english(), self.values(draft, denoise="0.75"), core.DEFAULT_SDXL_CHECKPOINT)
        draft.record_state("強度変更")
        strong = AdjustmentState.capture(draft)
        with patch.object(draft, "_base_dimensions", return_value={"width": 1024, "height": 768}):
            draft.switch_adjustment_route("t2i", checkpoint=core.DEFAULT_SDXL_CHECKPOINT)
        self.assertEqual(draft.adjustment_route, "t2i")
        self.assertEqual((draft.parameters["width"], draft.parameters["height"]), (1024, 768))
        self.assertIsNone(draft.assets["image"])
        draft.move_revision(2)
        self.assertEqual(AdjustmentState.capture(draft), strong)
        draft.move_revision(0)
        self.assertEqual(AdjustmentState.capture(draft), initial)
        draft.apply_edits(draft.english(), self.values(draft, steps="15"))
        draft.record_state("別の編集")
        self.assertEqual(len(draft.revisions.entries), 2)
        draft.reset_original()
        self.assertEqual(AdjustmentState.capture(draft), initial)

    def test_non_sdxl_i2i_transition_requires_explicit_checkpoint_and_preserves_undo(self):
        draft = self.draft(self.entry(QWEN_ID, params=image_prompts.bind_bundle(
            QWEN_ID, {"positive_prompt": "A tree.", "negative_prompt": "Avoid blur."},
            {"positive_prompt": "tree", "negative_prompt": "blurry"})))
        before = AdjustmentState.capture(draft)
        with self.assertRaises(core.OrchestratorError):
            draft.switch_adjustment_route("i2i")
        self.assertEqual(AdjustmentState.capture(draft), before)
        with patch.object(draft, "_session") as session:
            draft.switch_adjustment_route("i2i", checkpoint=core.DEFAULT_SDXL_CHECKPOINT)
            session.assert_not_called()
        self.assertEqual(draft.english()["positive_prompt"], "tree")
        draft.move_revision(0)
        self.assertEqual(AdjustmentState.capture(draft), before)

    def test_adopt_earlier_result_restores_its_settings_and_rebases_i2i(self):
        draft = self.draft()
        draft.switch_adjustment_route("i2i", checkpoint=core.DEFAULT_SDXL_CHECKPOINT)
        before = copy.deepcopy(draft.parameters)
        draft.accept_completed(self.completed(draft, seed=456))
        first_source = draft.assets["image"]
        draft.apply_edits(draft.english(), self.values(draft, seed="987", steps="10"),
                          core.DEFAULT_SDXL_CHECKPOINT)
        draft.record_state("別の設定")
        edited = AdjustmentState.capture(draft)
        draft.continue_from_result(0)
        self.assertEqual(draft.parameters["seed"], 456)
        self.assertEqual(draft.parameters["steps"], before["steps"])
        self.assertEqual(draft.base_image.read_bytes(), b"other")
        self.assertEqual(draft.assets["image"], draft.base_image)
        self.assertTrue(first_source.is_file())
        draft.move_revision(draft.revisions.position - 1)
        self.assertEqual(AdjustmentState.capture(draft), edited)

    def test_native_route_uses_frozen_output_and_restores_exact_t2i_state(self):
        pair = {"positive_prompt": "A blue tree near a lake.", "negative_prompt": "blurry"}
        variant = image_key("qwen21", "custom-qwen21.safetensors")
        params = image_prompts.bind_bundle(QWEN21_ID, {**pair, "checkpoint_model": variant,
            "seed": 19, "width": 1280, "height": 720, "steps": 31, "cfg": 1.5,
            camera_spec.KEY: {"shot_size": "full"}}, {"positive_prompt": "blue tree, lake", "negative_prompt": ""})
        draft = self.draft(self.entry(QWEN21_ID, params=params))
        before = AdjustmentState.capture(draft)
        self.assertIn("native", draft.available_routes())
        with patch.object(draft, "_session") as session:
            draft.switch_adjustment_route("native")
            session.assert_not_called()
        self.assertEqual(draft.workflow_id, QWEN21_EDIT_ID)
        self.assertEqual(draft.adjustment_route, "native")
        self.assertEqual(draft.available_routes(), ("native", "t2i"))
        self.assertEqual(draft.assets["image"], draft.base_image)
        self.assertEqual(draft.assets["image"].read_bytes(), b"first")
        self.assertEqual(set(draft.numeric_fields), {"steps", "cfg", "seed"})
        self.assertEqual(draft.parameters["checkpoint_model"], variant)
        self.assertEqual((draft.parameters["steps"], draft.parameters["cfg"], draft.parameters["seed"]), (31, 1.5, 19))
        self.assertNotIn(image_prompts.KEY, draft.parameters)
        self.assertNotIn(camera_spec.KEY, draft.parameters)
        self.assertTrue(native_image_edit.pending(draft.parameters))
        with self.assertRaisesRegex(core.OrchestratorError, "修正指示"):
            draft.generate_variant()
        self.controller.generate_prepared.assert_not_called()
        draft.switch_adjustment_route("t2i")
        self.assertEqual(AdjustmentState.capture(draft), before)
        draft.move_revision(draft.revisions.position - 1)
        self.assertEqual(draft.workflow_id, QWEN21_EDIT_ID)
        self.assertTrue(native_image_edit.pending(draft.parameters))

    def test_native_edit_uses_only_latest_instruction_and_optional_observation(self):
        draft = self.draft(self.entry(QWEN21_ID))
        draft.switch_adjustment_route("native")
        source = draft.base_image
        request = "背景を夜に変えて"
        reply = {"direct_changes": [{"id": "d1", "operation": "modify",
                                     "target_id": "", "anchor_id": "",
                                     "new_entity": "", "impact": "local",
                                     "description": "背景を夜に",
                                     "instruction": "Change the background to nighttime."}],
                 "linked_changes": [], "relation_changes": [],
                 "preserve": [{"target_id": "", "aspect": "identity", "description": "対象を維持"}],
                 "uncertainties": [], "negative_prompt": ""}
        positive = ("Edit <image1> as follows. Change the background to nighttime. "
                    "Retain the original identity where unaffected by the requested changes. Keep all other content unchanged.")
        observation = {**{key: "観察" for key in adjustment_planner.OBSERVATION_FIELDS},
                       "entities": [{"id": "e1", "kind": "subject", "description": "木",
                                     "locator": "the tree", "region": "center"}],
                       "relations": []}
        client = SimpleNamespace(settings=self.config["llm"])
        seen = []
        def compile_edit(client, instance, system, payload, schema, name, validate, *args, **kwargs):
            self.assertEqual(name, "image_adjust_native_edit")
            self.assertIn("structured scope and direct English commands", system)
            self.assertIn("No model, file path", system)
            data = json.loads(payload)
            self.assertEqual(set(data), {"latest_instruction", "source", "visual_observation"})
            self.assertEqual(data["latest_instruction"], request)
            self.assertEqual(data["source"], "<image1>")
            self.assertEqual(set(schema["required"]), set(edit_scope.scope_schema()["required"]))
            self.assertEqual(kwargs["temperature"], 0)
            seen.append(data)
            return validate(reply)
        with patch.object(draft, "_session", side_effect=lambda action, **kw: action(client, "instance")) as session, \
                patch.object(native_image_edit, "request_validated", side_effect=compile_edit), \
                patch.object(edit_scope, "observe", return_value=observation) as observe:
            draft.apply_adjustment(request, visual=False)
            observe.assert_not_called()
            self.assertIsNone(seen[0]["visual_observation"])
            draft.apply_adjustment(request, visual=True)
            self.assertEqual(observe.call_args.args[3], source.read_bytes())
            self.assertEqual(seen[1]["visual_observation"], observation)
            self.assertFalse(draft.report["observation_cache_hit"])
            draft.apply_adjustment(request, visual=True)
            observe.assert_called_once()
            self.assertEqual(seen[2]["visual_observation"], observation)
            self.assertTrue(draft.report["observation_cache_hit"])
            self.assertEqual(session.call_count, 3)
        self.assertEqual(draft.parameters["positive_prompt"], positive)
        self.assertNotIn(image_prompts.KEY, draft.parameters)
        self.assertEqual(draft.report["instruction"], request)
        self.assertEqual(draft.report["observation"], observation)
        self.assertEqual(draft.report["edit_scope"], reply)
        self.assertEqual(draft.report["mode"], QWEN21_EDIT_ID)
        self.assertIn("認識キャッシュを再利用", adjustment_planner.report_text(draft.report))
        self.assertTrue(any(r.get("report", {}).get("edit_scope") == reply
                            for r in self.diagnostics(draft)))
        self.assertEqual(draft.assets["image"], source)
        self.controller.generate_prepared.side_effect = lambda req, workflow, params, **kw: (
            {"status":"completed", "workflow_id":workflow, "parameters":params}, [self.other], "native-result")
        completed = draft.generate_variant()
        self.controller.generate_prepared.assert_called_once()
        args = self.controller.generate_prepared.call_args
        self.assertEqual(args.args[0], request)
        self.assertEqual(args.args[1], QWEN21_EDIT_ID)
        self.assertEqual(args.kwargs["image"], source)
        self.assertEqual(draft.request, "tree")
        draft.accept_completed(completed)
        first_state = AdjustmentState.capture(draft)
        draft.continue_from_result(0)
        self.assertEqual(draft.base_image.read_bytes(), b"other")
        self.assertEqual(draft.assets["image"], draft.base_image)
        self.assertTrue(native_image_edit.pending(draft.parameters))
        self.assertIsNone(draft.report)
        with self.assertRaises(core.OrchestratorError):
            draft.generate_variant()
        draft.move_revision(draft.revisions.position - 1)
        self.assertEqual(AdjustmentState.capture(draft), first_state)

    def test_native_history_replay_keeps_old_input_until_new_edit_and_failure_is_atomic(self):
        original = self.root / "old-source.png"
        original.write_bytes(b"old source")
        saved = self.entry(QWEN21_EDIT_ID, params={"positive_prompt": "Make <image1> blue."},
                           reference_image=original)
        self.assertTrue(can_adjust(saved, self.config["workflows"]))
        draft = self.draft(saved)
        before = AdjustmentState.capture(draft)
        self.assertEqual(draft.available_routes(), ("native",))
        self.assertEqual(draft.assets["image"].read_bytes(), b"old source")
        self.assertEqual(draft.base_image.read_bytes(), b"first")
        self.controller.generate_prepared.return_value = self.completed(draft)
        draft.generate_variant()
        self.assertEqual(self.controller.generate_prepared.call_args.kwargs["image"], before.assets["image"])
        self.assertEqual(self.controller.generate_prepared.call_args.args[0], saved.request_text)
        with patch.object(native_image_edit, "plan", side_effect=core.OrchestratorError("invalid edit")):
            with self.assertRaisesRegex(core.OrchestratorError, "invalid edit"):
                draft.apply_adjustment("別の修正")
        self.assertEqual(AdjustmentState.capture(draft), before)
        with self.assertRaises(core.OrchestratorError):
            draft.switch_adjustment_route("t2i")
        self.assertEqual(AdjustmentState.capture(draft), before)

    def test_native_model_picker_only_uses_compatible_models(self):
        draft = self.draft()
        variant = image_key("qwen21", "custom.safetensors")
        draft.switch_adjustment_route("native")
        options = (ImageModelChoice("SDXL", WAI_ID, core.DEFAULT_SDXL_CHECKPOINT),
                   ImageModelChoice("Qwen 2512", QWEN_ID),
                   ImageModelChoice("Qwen 2.1", QWEN21_ID),
                   ImageModelChoice("Custom", QWEN21_ID, variant))
        choices, current = adjustment_model_choices(draft, options)
        self.assertEqual([(c.workflow_id,c.filename) for c in choices],
                         [(QWEN21_EDIT_ID,None),(QWEN21_EDIT_ID,variant)])
        self.assertEqual(current.filename, None)
        base = draft.assets["image"]
        custom = registration("qwen21", "custom.safetensors", 20, 1.0)
        draft.switch_model(choices[1], registrations=(custom,))
        self.assertEqual(draft.parameters["checkpoint_model"], variant)
        self.assertEqual(draft.parameters["steps"], 20)
        self.assertEqual(draft.assets["image"], base)
        draft.switch_model(choices[0])
        self.assertNotIn("checkpoint_model", draft.parameters)
        self.assertEqual(draft.parameters["steps"], 25)
        self.assertTrue(native_image_edit.pending(draft.parameters))
        with self.assertRaises(core.OrchestratorError):
            draft.switch_model(options[0])

    def test_native_edit_recovers_malformed_uncertainties_and_records_warning(self):
        draft = self.draft()
        draft.switch_adjustment_route("native")
        valid = {"direct_changes": [{"id": "d1", "operation": "modify", "target_id": "",
                  "anchor_id": "", "new_entity": "", "impact": "local",
                  "description": "木を青く", "instruction": "Make the tree blue."}],
                 "linked_changes": [], "relation_changes": [], "preserve": [],
                 "uncertainties": [{"description": "色合いは不明"}, None], "negative_prompt": ""}
        def reply(client, instance, system, payload, schema, name, validate, *args, **kwargs):
            self.assertIs(kwargs["schema_view"], edit_scope.scope_schema_view)
            return validate(valid)
        with patch.object(draft, "_session", side_effect=lambda action: action(None, None)), \
                patch.object(native_image_edit, "request_validated", side_effect=reply):
            draft.apply_adjustment("木を青く")
        self.assertIn("Make the tree blue.", draft.parameters["positive_prompt"])
        self.assertNotIn("色合いは不明", draft.parameters["positive_prompt"])
        self.assertEqual(draft.report["edit_scope"]["uncertainties"], ["色合いは不明"])
        self.assertTrue(draft.report["report_warnings"])
        self.assertEqual(draft.report["report_unavailable"], [])
        row, = self.diagnostics(draft)
        self.assertEqual(row["report"]["report_warnings"], draft.report["report_warnings"])

    def test_native_edit_rejects_wrong_source_and_positive_negative_instructions(self):
        draft = self.draft()
        draft.switch_adjustment_route("native")
        before = AdjustmentState.capture(draft)
        valid = {"direct_changes": [{"id":"d1", "operation":"modify", "target_id":"",
                  "anchor_id":"", "new_entity":"", "impact":"local",
                  "description":"木を青く", "instruction":"Make the tree blue."}],
                  "linked_changes":[], "relation_changes":[], "preserve":[],
                  "uncertainties":[], "negative_prompt":""}
        wrong_source = copy.deepcopy(valid)
        wrong_source["direct_changes"][0]["instruction"] = "Change <image1> to match <image2>."
        unknown_target = copy.deepcopy(valid)
        unknown_target["direct_changes"][0]["target_id"] = "e1"
        for reply in (dict(valid, direct_changes=[]), wrong_source, unknown_target,
                      dict(valid, negative_prompt="Ensure the original composition remains distinct.")):
            with self.subTest(reply=reply), \
                    patch.object(draft, "_session", side_effect=lambda action, **kw: action(None, None)), \
                    patch.object(native_image_edit, "request_validated", side_effect=lambda c,i,s,p,sc,n,v,*a,**kw: v(reply)):
                with self.assertRaises(core.OrchestratorError):
                    draft.apply_adjustment("木を青く")
            self.assertEqual(AdjustmentState.capture(draft), before)

    def test_missing_saved_input_or_wrong_selected_output_refused(self):
        entry = self.entry()
        self.assertTrue(can_adjust(entry, self.config["workflows"]))
        with self.assertRaisesRegex(core.OrchestratorError, "出力"):
            self.draft(entry, self.other)
        source = self.root / "source.png"
        source.write_bytes(b"source")
        entry = self.entry(I2I, reference_image=source)
        entry.reference_image.unlink()
        with self.assertRaises(core.OrchestratorError):
            self.draft(entry)


if __name__ == "__main__":
    unittest.main()
