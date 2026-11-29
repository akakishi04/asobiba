"""Offline contract for the independent native Qwen-Image 2.1 adapters."""
import unittest
from pathlib import Path
from comfy_orchestrator import core, image_prompts, camera_spec
from comfy_orchestrator.generation_form import resolve_generation_workflow, parameter_visibility
from comfy_orchestrator.generation_runtime import build_template
from comfy_orchestrator.model_profiles import QWEN21_ID, QWEN21_EDIT_ID, QWEN21_BASE, image_model_choices, selected_label
from comfy_orchestrator.model_registry import image_key, registration
from comfy_orchestrator.workflow_registry import plan_schema

CONFIG = Path(__file__).resolve().parents[1] / "config.example.json"


class Qwen21Tests(unittest.TestCase):
    def setUp(self):
        self.config = core.load_config(CONFIG)
        self.workflows = self.config["workflows"]

    def test_base_generation_and_native_edit_are_distinct(self):
        for workflow in (QWEN21_ID, QWEN21_EDIT_ID):
            entry = self.workflows[workflow]
            params = {**entry["defaults"], "positive_prompt": "A blue cup.", "seed": 42}
            graph = build_template(CONFIG, entry, workflow, params, {}, {}, final=True)
            self.assertEqual(graph["1"]["inputs"]["unet_name"], QWEN21_BASE)
            self.assertEqual(graph["2"]["inputs"]["clip_name"], "qwen3vl_8b_int8_convrot.safetensors")
            self.assertEqual(graph["3"]["inputs"]["vae_name"], "qwen_image_2.1_vae_bf16.safetensors")
            self.assertEqual(graph["4"]["class_type"], "TextEncodeQwenImage21")
            self.assertEqual(graph["6"]["inputs"]["sampler_name"], "euler")
            self.assertEqual((params["steps"], params["cfg"]), (25, 1))
            rendered = core.render_workflow(graph, entry["bindings"], params,
                                           "reference.png" if workflow == QWEN21_EDIT_ID else None)
            self.assertEqual(rendered["4"]["inputs"]["prompt"], "A blue cup.")
            if workflow == QWEN21_EDIT_ID:
                self.assertEqual(rendered["4"]["inputs"]["images.image_1"], ["5", 0])
                self.assertEqual(rendered["5"]["inputs"]["image"], "reference.png")
                self.assertEqual(rendered["6"]["inputs"]["latent_image"], ["4", 2])
            else:
                self.assertEqual(rendered["6"]["inputs"]["latent_image"], ["5", 0])
                self.assertEqual(rendered["5"]["inputs"]["width"], 1024)
            self.assertNotIn("steps", plan_schema({workflow: entry})["properties"]["parameters"]["properties"])

    def test_routing_and_picker_do_not_cross_architectures(self):
        self.assertEqual(resolve_generation_workflow(self.config, QWEN21_ID, True), QWEN21_EDIT_ID)
        self.assertEqual(resolve_generation_workflow(self.config, QWEN21_EDIT_ID, False), QWEN21_ID)
        self.assertIsNone(resolve_generation_workflow(self.config, QWEN21_ID, True, True))
        self.assertEqual(resolve_generation_workflow(self.config, "自動", True), "wai_i2i_basic")
        self.assertTrue(parameter_visibility(self.config, QWEN21_ID)["steps"])
        self.assertFalse(parameter_visibility(self.config, QWEN21_EDIT_ID)["denoise"])
        self.assertEqual(image_prompts.prompt_format(QWEN21_ID), "natural")
        self.assertIsNone(image_prompts.prompt_format(QWEN21_EDIT_ID))
        self.assertIn(QWEN21_ID, camera_spec.IDS)
        model = registration("qwen21", "custom-21.safetensors")
        choices = image_model_choices(self.workflows, {"UNETLoader": [model.filename]}, (), "", "",
                                      (model,))
        key = image_key("qwen21", model.filename)
        self.assertTrue(any(c.workflow_id == QWEN21_ID and c.filename == key for c in choices))
        self.assertIsNotNone(selected_label(choices, QWEN21_EDIT_ID, "", "", qwen21=key))
        for workflow in (QWEN21_ID, QWEN21_EDIT_ID):
            _, options = core.split_checkpoint_option({"checkpoint_model": key}, {workflow})
            graph = build_template(CONFIG, self.workflows[workflow], workflow, {}, {}, options)
            self.assertEqual(graph["1"]["inputs"]["unet_name"], model.filename)
        with self.assertRaises(core.OrchestratorError):
            core.split_checkpoint_option({"checkpoint_model": key}, {core.QWEN_T2I_ID})
