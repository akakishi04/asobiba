"""LoRA option validation and deterministic graph construction."""
import copy
import unittest
from pathlib import Path
from comfy_orchestrator import core, image_loras
from comfy_orchestrator.generation_runtime import build_template
from comfy_orchestrator.model_profiles import QWEN21_ID, QWEN21_EDIT_ID

CONFIG = Path(__file__).resolve().parents[1] / "config.example.json"


def row(family="sdxl", filename="style.safetensors", model=0.8, clip=0):
    return {"family": family, "filename": filename, "strength_model": model, "strength_clip": clip}


class ImageLoraTests(unittest.TestCase):
    def setUp(self):
        self.config = core.load_config(CONFIG)

    def test_metadata_is_not_a_binding_or_llm_choice(self):
        stack = [row()]
        params, opts = core.split_checkpoint_option({"seed": 42, "loras": stack}, {"wai_t2i_basic"})
        self.assertEqual(params, {"seed": 42})
        self.assertEqual(opts, {"loras": stack})
        self.assertNotIn("loras", core.plan_schema({"wai_t2i_basic": self.config["workflows"]["wai_t2i_basic"]})["properties"]["parameters"]["properties"])
        with self.assertRaises(core.OrchestratorError):
            core.split_checkpoint_option({"loras": stack}, {QWEN21_ID})
        with self.assertRaises(core.OrchestratorError):
            core.split_checkpoint_option({"loras": stack}, {core.H3_I2V_ID})

    def test_reject_invalid_and_duplicate(self):
        for value in ([row(filename="../evil.safetensors")], [row(filename="unsafe.pt")],
                      [row(model=float("nan"))], [row(model=True)], [row(model=0, clip=0)],
                      [row(), row(filename="STYLE.safetensors")], [row(family="anima")]):
            with self.assertRaises(core.OrchestratorError):
                image_loras.normalize_stack(value, "sdxl")
        self.assertEqual(image_loras.retain_compatible({"loras": [row()]}, QWEN21_ID), {})
        self.assertEqual(image_loras.retain_compatible({"loras": [row()]}, "wai_i2i_basic"), {"loras": [row()]})

    def test_all_shipped_still_adapters_keep_sampler_and_vae(self):
        for family, workflows in image_loras.FAMILIES.items():
            for workflow in workflows:
                with self.subTest(workflow=workflow):
                    entry = self.config["workflows"][workflow]
                    original = build_template(CONFIG, entry, workflow, {}, {}, {})
                    stack = [row(family, "first.safetensors", 0.8, 0),
                             row(family, "second.safetensors", 0.6, 0.5)]
                    source = copy.deepcopy(original)
                    graph = image_loras.prepare_graph(original, stack)
                    self.assertEqual(original, source)
                    self.assertEqual(graph["900001"]["class_type"], "LoraLoaderModelOnly")
                    self.assertEqual(graph["900002"]["class_type"], "LoraLoader")
                    self.assertEqual(graph["900002"]["inputs"]["model"], ["900001", 0])
                    self.assertEqual(graph["900002"]["inputs"]["strength_clip"], 0.5)
                    self.assertTrue(any(node["inputs"].get("clip") == ["900002", 1]
                                        for key, node in graph.items() if key != "900002"))
                    for key, node in original.items():
                        if node["class_type"] == "VAEDecode":
                            self.assertEqual(graph[key], node)
                        if node["class_type"] == "KSampler":
                            self.assertEqual(graph[key]["inputs"]["steps"], node["inputs"]["steps"])
                            self.assertEqual(graph[key]["inputs"]["cfg"], node["inputs"]["cfg"])

    def test_embedded_lightning_lora_cannot_be_added_twice(self):
        workflow = core.QWEN_LIGHTNING_ID
        entry = self.config["workflows"][workflow]
        graph = build_template(CONFIG, entry, workflow, {}, {}, {})
        filename = next(n["inputs"]["lora_name"] for n in graph.values()
                        if n["class_type"] == "LoraLoaderModelOnly")
        with self.assertRaises(core.OrchestratorError):
            image_loras.prepare_graph(graph, [row("qwen2512", filename)])

    def test_replay_graph_retains_stack_with_native_edit(self):
        entry = self.config["workflows"][QWEN21_EDIT_ID]
        params = {"loras": [row("qwen21", "edit.safetensors")], "seed": 9,
                  "positive_prompt": "Change the cup to green."}
        clean, options = core.split_checkpoint_option(params, {QWEN21_EDIT_ID})
        _, validated = core.validate_plan({"workflow_id": QWEN21_EDIT_ID, "parameters": clean},
                                          {QWEN21_EDIT_ID: entry}, True)
        graph = build_template(CONFIG, entry, QWEN21_EDIT_ID, validated, {}, options, final=True)
        self.assertEqual(graph["6"]["inputs"]["model"], ["900001", 0])
        self.assertEqual(graph["6"]["inputs"]["latent_image"], ["4", 2])
