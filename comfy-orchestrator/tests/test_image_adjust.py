"""Independent refinement state, exact prepared generation, and input safety."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import threading

from comfy_orchestrator import core, image_prompts, camera_spec
from comfy_orchestrator.history import HistoryStore
from comfy_orchestrator.image_adjust import ImageAdjustDraft, can_adjust, I2I, adjustment_model_choices
from comfy_orchestrator.model_profiles import ANIMA_ID, WAI_ID, QWEN_ID, QWEN_FAST_ID, ImageModelChoice
from comfy_orchestrator.model_registry import registration, image_key

CONFIG = Path(__file__).resolve().parents[1] / "config.example.json"


class ImageAdjustmentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store = HistoryStore(self.root)
        self.config = core.load_config(CONFIG)
        self.controller = Mock(config=self.config, cancel_event=threading.Event(), journal=None)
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
        self.assertFalse(old_source.exists())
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
