"""Neta Lumina 1.0: dedicated graph, prompt compilation and shared image UI."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from comfy_orchestrator import camera_spec, core, image_prompts as prompts, lmstudio
from comfy_orchestrator.generation_form import resolve_generation_workflow, parameter_visibility
from comfy_orchestrator.history import HistoryStore
from comfy_orchestrator.image_adjust import ImageAdjustDraft, adjustment_model_choices
from comfy_orchestrator.model_comparison import prepare_targets, project_prompt_pair
from comfy_orchestrator.model_profiles import (
    ANIMA_ID, NETA_BASE, NETA_ID, NETA_LABEL, WAI_ID, QWEN_ID,
    ImageModelChoice, image_model_choices, selected_label,
)

CONFIG = Path(__file__).resolve().parents[1] / "config.example.json"
TAGS = {"positive_prompt": "1girl, blue jacket, garden", "negative_prompt": "blurry"}
NATURAL = {"positive_prompt": "A woman wears a blue jacket in a garden.", "negative_prompt": "Avoid blur."}
SPEC = {"elevation": "low", "shot_size": "full"}


class NetaLuminaTests(unittest.TestCase):
    def setUp(self):
        self.config = core.load_config(CONFIG)
        self.workflows = self.config["workflows"]
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.choice = ImageModelChoice(NETA_LABEL, NETA_ID)

    def test_model_picker_uses_dedicated_adapter_and_fixed_filename(self):
        inv = {"CheckpointLoaderSimple": [NETA_BASE, core.DEFAULT_SDXL_CHECKPOINT]}
        installed = core.installed_model_choices(inv)
        self.assertEqual(installed["neta"], (NETA_BASE,))
        self.assertNotIn(NETA_BASE, installed["sdxl"])
        choices = image_model_choices(self.workflows, inv, installed["sdxl"],
                                      core.DEFAULT_SDXL_CHECKPOINT, "")
        self.assertIn(self.choice, choices)
        self.assertEqual(selected_label(choices, NETA_ID, "", ""), NETA_LABEL)
        self.assertEqual(resolve_generation_workflow(self.config, NETA_ID, False), NETA_ID)
        self.assertEqual(resolve_generation_workflow(self.config, NETA_ID, True), NETA_ID)
        visible = parameter_visibility(self.config, NETA_ID)
        self.assertTrue(visible["resolution"] and visible["steps"] and visible["cfg"])
        self.assertFalse(visible["checkpoint"] or visible["t2i_profile"] or visible["h3"])
        self.assertIn(NETA_ID, camera_spec.IDS)
        with self.assertRaises(core.OrchestratorError):
            core.split_checkpoint_option({"checkpoint_model": NETA_BASE}, {WAI_ID})
        with self.assertRaises(core.OrchestratorError):
            core.split_checkpoint_option({"checkpoint_model": core.DEFAULT_SDXL_CHECKPOINT}, {NETA_ID})

    def test_graph_matches_lumina2_conditioning_and_recommended_defaults(self):
        entry = self.workflows[NETA_ID]
        graph = core.load_workflow(CONFIG.parent / entry["file"], entry["bindings"])
        self.assertEqual(graph["1"]["inputs"]["ckpt_name"], NETA_BASE)
        self.assertEqual(graph["1"]["class_type"], "CheckpointLoaderSimple")
        self.assertEqual(graph["2"]["inputs"], {"model": ["1", 0], "shift": 6})
        self.assertEqual(graph["8"]["class_type"], "EmptySD3LatentImage")
        self.assertEqual(graph["11"]["inputs"]["sampler_name"], "res_multistep")
        self.assertEqual(graph["11"]["inputs"]["scheduler"], "linear_quadratic")
        self.assertEqual(graph["11"]["inputs"]["steps"], 30)
        self.assertEqual(graph["11"]["inputs"]["cfg"], 5)
        self.assertEqual(graph["12"]["inputs"]["vae"], ["1", 2])
        self.assertEqual(graph["13"]["class_type"], "SaveImage")
        self.assertEqual(entry["defaults"]["width"], 1024)

    def test_bundle_has_exact_host_headers_and_unchanged_standalone_formats(self):
        params = prompts.bind_bundle(NETA_ID, {**TAGS, "seed": 12}, NATURAL)
        _, bundle = prompts.split_saved(params, NETA_ID)
        self.assertEqual(bundle["version"], prompts.NETA_VERSION)
        self.assertEqual(bundle["prompts"], {"tags": TAGS, "natural": NATURAL})
        self.assertEqual(params["positive_prompt"], prompts.NETA_PREFIXES["positive_prompt"] +
                         "\n" + TAGS["positive_prompt"] + "\n\n" + NATURAL["positive_prompt"])
        self.assertEqual(params["negative_prompt"], prompts.NETA_PREFIXES["negative_prompt"] +
                         "\n" + TAGS["negative_prompt"])
        self.assertTrue(prompts.is_host_composed(params))
        self.assertEqual(prompts.editor_pair(params, NETA_ID), TAGS)
        self.assertNotIn(NATURAL["negative_prompt"], params["negative_prompt"])
        for key in (WAI_ID, ANIMA_ID):
            with self.assertRaises(core.OrchestratorError):
                prompts.split_saved(params, key)
        with self.assertRaises(core.OrchestratorError):
            prompts.split_saved({**params, "positive_prompt": "wrong"}, NETA_ID)
        with self.assertRaises(core.OrchestratorError):
            prompts.split_saved(TAGS, NETA_ID)

    def test_direct_edit_invalidates_natural_but_never_the_required_prefix(self):
        params = prompts.bind_bundle(NETA_ID, {**TAGS, "seed": 12}, NATURAL)
        unchanged = prompts.synchronize({**params, **TAGS, "seed": 13}, NETA_ID, params)
        self.assertEqual(unchanged[prompts.KEY], params[prompts.KEY])
        updated = prompts.synchronize({**params, **TAGS, "positive_prompt": "green jacket"},
                                      NETA_ID, params)
        self.assertEqual(prompts.editor_pair(updated, NETA_ID)["positive_prompt"], "green jacket")
        self.assertTrue(updated["positive_prompt"].startswith(prompts.NETA_PREFIXES["positive_prompt"]))
        self.assertNotIn("natural", updated[prompts.KEY]["prompts"])
        self.assertTrue(prompts.is_host_composed(updated))
        self.assertFalse(prompts.is_mixed(updated))
        prompts.split_saved(updated, NETA_ID)

    def test_core_generation_preflights_and_replays_exact_compiled_text(self):
        plan = {"workflow_id": NETA_ID, "parameters": TAGS, prompts.ALT: NATURAL}
        with patch.object(lmstudio.LMStudio, "interpret", return_value=plan) as infer, \
                patch.object(core, "ComfyUI") as factory:
            comfy = factory.return_value
            comfy.submit.return_value = "id"
            comfy.wait.return_value = {"outputs": {}}
            result = core.execute(self.config, CONFIG, "青い上着の人物", selected_workflow=NETA_ID,
                                  overrides={"seed": 12, camera_spec.KEY: SPEC})
            params = result["parameters"]
            graph = comfy.submit.call_args.args[0]
            self.assertEqual(graph["6"]["inputs"]["text"], params["positive_prompt"])
            self.assertEqual(graph["7"]["inputs"]["text"], params["negative_prompt"])
            self.assertIn("from below", params["positive_prompt"])
            self.assertEqual(params[camera_spec.KEY], SPEC)
            self.assertEqual(params[prompts.KEY]["version"], prompts.NETA_VERSION)
            self.assertEqual(graph["1"]["inputs"]["ckpt_name"], NETA_BASE)
            self.assertEqual(graph["11"]["inputs"]["seed"], 12)
            comfy.ensure_video_dependencies.assert_called_once()
            replay = core.execute_saved(self.config, CONFIG, NETA_ID, params)
            self.assertEqual(comfy.submit.call_args.args[0], graph)
            self.assertEqual(replay["parameters"], params)
            infer.assert_called_once()
            with self.assertRaisesRegex(core.OrchestratorError, "16の倍数"):
                core.execute_saved(self.config, CONFIG, NETA_ID, {**params, "width": 1032})

    def test_missing_file_fails_before_prompt_inference(self):
        with patch.object(core, "ComfyUI") as factory, \
                patch.object(lmstudio.LMStudio, "interpret") as infer:
            factory.return_value.ensure_video_dependencies.side_effect = core.OrchestratorError("missing checkpoint")
            with self.assertRaisesRegex(core.OrchestratorError, "missing checkpoint"):
                core.execute(self.config, CONFIG, "tree", selected_workflow=NETA_ID)
            infer.assert_not_called()
            factory.return_value.submit.assert_not_called()

    def test_alternate_missing_keeps_neta_prefix_and_auto_routing_stays_wai(self):
        with patch.object(lmstudio.LMStudio, "interpret", return_value={
                "workflow_id": NETA_ID, "parameters": TAGS}), patch.object(core, "ComfyUI"):
            params = core.execute(self.config, CONFIG, "tree", selected_workflow=NETA_ID,
                                  dry_run=True)["parameters"]
        self.assertTrue(params["positive_prompt"].startswith(prompts.NETA_PREFIXES["positive_prompt"]))
        self.assertEqual(params[prompts.KEY]["prompts"], {"tags": TAGS})
        def default_plan(client, request, workflows, image, **kwargs):
            self.assertNotIn(NETA_ID, workflows)
            return {"workflow_id": WAI_ID, "parameters": TAGS, prompts.ALT: NATURAL}
        with patch.object(lmstudio.LMStudio, "interpret", autospec=True, side_effect=default_plan), \
                patch.object(core, "ComfyUI"):
            self.assertEqual(core.execute(self.config, CONFIG, "tree", dry_run=True)["workflow_id"], WAI_ID)

    def test_comparison_uses_same_semantics_without_leaking_neta_headers(self):
        choices = (ImageModelChoice("WAI", WAI_ID, core.DEFAULT_SDXL_CHECKPOINT),
                   self.choice, ImageModelChoice("Qwen", QWEN_ID))
        targets = prepare_targets(self.workflows, choices, (), width=1024, height=1024, seed=12)
        source = {"workflow_id": NETA_ID, "parameters": prompts.bind_bundle(NETA_ID, TAGS, NATURAL)}
        wai, neta, qwen = project_prompt_pair(source, targets, self.workflows)
        self.assertEqual(wai["positive_prompt"], TAGS["positive_prompt"])
        self.assertEqual(qwen["positive_prompt"], NATURAL["positive_prompt"])
        self.assertEqual(neta[prompts.KEY]["version"], prompts.NETA_VERSION)
        self.assertEqual(neta["seed"], 12)
        self.assertEqual((neta["steps"], neta["cfg"]), (30, 5))
        for params in (wai, neta, qwen):
            self.assertEqual(params[prompts.KEY]["prompts"], {"tags": TAGS, "natural": NATURAL})

    def test_adjustment_switch_and_manual_edit_preserve_seed_and_host_conditioning(self):
        store = HistoryStore(self.root)
        image = store.outputs / "neta.png"
        image.write_bytes(b"test image")
        params = prompts.bind_bundle(NETA_ID, {**self.workflows[NETA_ID]["defaults"], **TAGS, "seed": 12}, NATURAL)
        entry = store.record(prompt_id="neta", workflow_id=NETA_ID, kind="t2i",
                             request_text="庭", parameters=params, images=[image])
        controller = Mock(config=self.config, cancel_event=None)
        draft = ImageAdjustDraft.from_history(controller, entry)
        self.addCleanup(draft.close)
        choices, current = adjustment_model_choices(draft, (self.choice, ImageModelChoice("Qwen", QWEN_ID)))
        self.assertEqual(current, self.choice)
        self.assertIn(self.choice, choices)
        self.assertEqual(draft.english(), TAGS)
        self.assertFalse(draft.can_use_base_as_input())
        draft.switch_model(ImageModelChoice("Qwen", QWEN_ID))
        self.assertEqual(draft.english(), NATURAL)
        draft.switch_model(self.choice)
        self.assertEqual(draft.english(), TAGS)
        self.assertEqual(draft.parameters, params)
        numeric = {key: str(draft.parameters[key]) for key in draft.numeric_fields}
        draft.apply_edits({**TAGS, "positive_prompt": "1girl, green jacket, garden"}, numeric)
        self.assertEqual(draft.parameters["seed"], 12)
        self.assertTrue(draft.parameters["positive_prompt"].startswith(prompts.NETA_PREFIXES["positive_prompt"]))
        self.assertNotIn("natural", draft.parameters[prompts.KEY]["prompts"])
        controller.generate.assert_not_called()
        controller.generate_prepared.assert_not_called()


if __name__ == "__main__":
    unittest.main()
