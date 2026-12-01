"""Offline comparison routing, exact shared prompts, durable results and failure isolation."""
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from comfy_orchestrator import core, image_prompts, comparison_restore
from comfy_orchestrator.model_profiles import ANIMA_ID, WAI_ID, QWEN_ID, QWEN_FAST_ID, ImageModelChoice
from comfy_orchestrator.model_registry import registration, image_key
from comfy_orchestrator.model_comparison import (
    ComparisonStore, prepare_targets, project_prompt_pair, project_optimized_pairs,
    plan_optimized, representative, run_comparison,
)
from comfy_orchestrator.history import HistoryStore, HistoryError
from comfy_orchestrator.generation_controller import record_history
from comfy_orchestrator.jobs import JobJournal
from comfy_orchestrator.llm_usage import UsageStore
from comfy_orchestrator.model_prompt_profiles import profile_for

CONFIG = Path(__file__).resolve().parents[1] / "config.example.json"
TAGS = {"positive_prompt": "1girl, blue jacket, gold buttons", "negative_prompt": "blurry"}
NATURAL = {"positive_prompt": "A woman wearing a blue jacket with gold buttons.",
           "negative_prompt": "Avoid blur."}
WAI = ImageModelChoice("WAI", WAI_ID, core.DEFAULT_SDXL_CHECKPOINT)
ANIMA = ImageModelChoice("Anima", ANIMA_ID, "AnimaIka_v52.safetensors")
QWEN = ImageModelChoice("Qwen", QWEN_ID)
FAST = ImageModelChoice("Lightning", QWEN_FAST_ID)


class ModelComparisonTests(unittest.TestCase):
    def setUp(self):
        self.config = core.load_config(CONFIG)
        self.workflows = self.config["workflows"]
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.history = HistoryStore(Path(self.temp.name))
        self.store = ComparisonStore(self.history)

    def targets(self, choices=(WAI, ANIMA, QWEN), **kwargs):
        return prepare_targets(self.workflows, choices, (),
                               **{"width": 1024, "height": 768, "seed": 123, **kwargs})

    def plan(self):
        return {"workflow_id": ANIMA_ID,
                "parameters": image_prompts.bind_bundle(ANIMA_ID, TAGS, NATURAL)}

    def test_common_seed_and_model_specific_defaults(self):
        targets = self.targets(seed=None)
        self.assertEqual(len({t["overrides"]["seed"] for t in targets}), 1)
        self.assertEqual([(t["overrides"]["steps"], t["overrides"]["cfg"]) for t in targets],
                         [(28, 5.5), (28, 3.5), (50, 4)])
        self.assertEqual(representative(targets)["workflow_id"], ANIMA_ID)
        for t in targets:
            self.assertEqual((t["overrides"]["width"], t["overrides"]["height"]), (1024, 768))
        common = self.targets(policy="common", steps=20, cfg=4)
        self.assertEqual([(t["overrides"]["steps"], t["overrides"]["cfg"]) for t in common],
                         [(20, 4)] * 3)

    def test_fixed_models_and_invalid_selection(self):
        fast = self.targets((WAI, FAST))
        self.assertEqual((fast[1]["overrides"]["steps"], fast[1]["overrides"]["cfg"]), (4, 1))
        for choices, opts in (((WAI,), {}), ((WAI, WAI), {}),
                              ((WAI, FAST), {"policy": "common", "steps": 28, "cfg": 5}),
                              ((WAI, ANIMA), {"width": 1000})):
            with self.subTest(choices=choices, opts=opts), self.assertRaises(core.OrchestratorError):
                self.targets(choices, **opts)

    def test_registered_defaults_used(self):
        registered = registration("anima", "custom.safetensors", 25, 3.25)
        model = ImageModelChoice("Custom", ANIMA_ID, image_key("anima", registered.filename))
        targets = prepare_targets(self.workflows, (WAI, model), (registered,),
                                  width=1024, height=1024, seed=123)
        self.assertEqual(targets[1]["overrides"]["steps"], 25)
        self.assertEqual(targets[1]["overrides"]["cfg"], 3.25)

    def test_prompt_projection_preserves_both_formats_and_exact_seed(self):
        targets = self.targets()
        w, a, q = project_prompt_pair(self.plan(), targets, self.workflows)
        self.assertEqual(w["positive_prompt"], TAGS["positive_prompt"])
        self.assertEqual(a["positive_prompt"], TAGS["positive_prompt"] + "\n\n" + NATURAL["positive_prompt"])
        self.assertEqual(a["negative_prompt"], TAGS["negative_prompt"])
        self.assertEqual(q["positive_prompt"], NATURAL["positive_prompt"])
        self.assertEqual(q["negative_prompt"], NATURAL["negative_prompt"])
        for t, p in zip(targets, (w, a, q)):
            self.assertEqual(p["seed"], 123)
            _, bundle = image_prompts.split_saved(p, t["workflow_id"])
            self.assertEqual(bundle["prompts"], {"tags": TAGS, "natural": NATURAL})
        with self.assertRaises(core.OrchestratorError):
            project_prompt_pair({"workflow_id": WAI_ID, "parameters": TAGS}, targets, self.workflows)

    def fake_controller(self, group, *, fail_at=None, cancel_after=None):
        controller = Mock()
        controller.config = self.config
        controller.config_path = CONFIG
        controller.cancel_event = threading.Event()
        controller.generate.return_value = (self.plan(), [], None)
        calls = []

        def generate(request, workflow, parameters, **context):
            index = context["comparison_index"]
            calls.append(index)
            self.assertEqual(context["comparison_group_id"], group["id"])
            if index == fail_at:
                raise core.OrchestratorError("unresolved generation")
            image = self.history.outputs / f"model-{group['id']}-{index}.png"
            image.write_bytes(b"test")
            entry = self.history.record(prompt_id=f"prompt-{group['id']}-{index}", workflow_id=workflow,
                                        kind="t2i", request_text=request, parameters=parameters,
                                        images=[image], prompt_profile=context.get("prompt_profile"),
                                        comparison_group_id=group["id"],
                                        comparison_index=index)
            if index == cancel_after:
                controller.cancel_event.set()
            return {"parameters": parameters, "elapsed_seconds": 1.25}, [image], entry.id

        controller.generate_prepared.side_effect = generate
        return controller, calls

    def optimized_result(self, targets):
        overrides = targets[0]["overrides"]
        return {"visual_intent": {"version":1, "context":{
                    "host_camera": overrides.get("camera_spec", {}),
                    "frame": {k:overrides[k] for k in ("width","height")}}},
                "compiled":[{"profile":profile_for(t["workflow_id"],t["overrides"].get("checkpoint_model")),
                             "prompts":{"tags":dict(TAGS, positive_prompt= f"tag example {i}"),
                                        "natural":dict(NATURAL, positive_prompt=f"Natural example {i}.")}}
                            for i,t in enumerate(targets)]}

    def test_model_optimized_projection_preserves_host_controls_and_individual_pairs(self):
        targets = self.targets(camera={"elevation":"low","shot_size":"full"})
        result = self.optimized_result(targets)
        plans = project_optimized_pairs(result, targets, self.workflows)
        for i,(target,parameters) in enumerate(zip(targets, plans)):
            for name in ("seed","steps","cfg","width","height","camera_spec"):
                self.assertEqual(parameters[name], target["overrides"][name])
            _, bundle = image_prompts.split_saved(parameters,target["workflow_id"])
            self.assertIn(f"tag example {i}",bundle["prompts"]["tags"]["positive_prompt"])
            self.assertIn(f"Natural example {i}.",bundle["prompts"]["natural"]["positive_prompt"])
        result["compiled"][0]["profile"] = "wrong"
        with self.assertRaises(core.OrchestratorError):
            project_optimized_pairs(result, targets, self.workflows)

    def test_model_optimized_comparison_persists_intent_and_profiles(self):
        group = self.store.create("test", self.targets(), "recommended", prompt_strategy="optimized")
        controller, calls = self.fake_controller(group)
        plan = self.optimized_result(group["targets"])
        with patch("comfy_orchestrator.model_comparison.preflight"), \
                patch("comfy_orchestrator.model_comparison.plan_optimized", return_value=plan) as planner:
            done = run_comparison(controller,self.store,group)
        self.assertEqual(done["status"],"completed",done.get("message"))
        planner.assert_called_once()
        controller.generate.assert_not_called()
        self.assertEqual(calls,[0,1,2])
        restored = self.store.read(group["id"])
        self.assertEqual(restored["prompt_strategy"],"optimized")
        self.assertEqual(restored["visual_intent"],plan["visual_intent"])
        profiles = [r["profile"] for r in plan["compiled"]]
        self.assertEqual([t["prompt_profile"] for t in restored["targets"]],profiles)
        self.assertEqual([e.prompt_profile for e in self.history.comparison_entries(group["id"])],profiles)

    def test_model_optimized_planning_failure_submits_nothing(self):
        group = self.store.create("test",self.targets(),"recommended",prompt_strategy="optimized")
        controller,calls = self.fake_controller(group)
        with patch("comfy_orchestrator.model_comparison.preflight"), \
                patch("comfy_orchestrator.model_comparison.plan_optimized",
                      side_effect=core.OrchestratorError("compile failed")):
            done=run_comparison(controller,self.store,group)
        self.assertEqual(done["status"],"error")
        self.assertEqual(calls,[])
        controller.generate_prepared.assert_not_called()

    def test_restore_preserves_saved_recommended_values_and_editable_frame(self):
        saved = self.targets()
        saved[0]["overrides"].update(steps=37, cfg=6.25)
        group = self.store.create("scene", saved, "recommended", prompt_strategy="optimized")
        common, keys = comparison_restore.controls(group)
        self.assertEqual(common["seed"], 123)
        self.assertEqual(common["steps"], 37)
        self.assertEqual(keys, [(t["workflow_id"], t["overrides"].get("checkpoint_model")) for t in saved])
        new = self.targets(seed=456, width=1280)
        restored = comparison_restore.restore_recommended(new, saved)
        self.assertEqual(restored[0]["overrides"]["steps"], 37)
        self.assertEqual(restored[0]["overrides"]["cfg"], 6.25)
        self.assertEqual(restored[0]["overrides"]["seed"], 456)
        self.assertEqual(restored[0]["overrides"]["width"], 1280)
        self.assertEqual(new[0]["overrides"]["steps"], 28)
        self.assertEqual(comparison_restore.restore_recommended(self.targets((WAI, FAST)), saved),
                         self.targets((WAI, FAST)))

    def test_input_snapshot_is_restorable_even_without_completed_images(self):
        source = Path(self.temp.name) / "composition.png"
        source.write_bytes(b"original composition")
        targets = self.targets()
        group = self.store.create("scene", targets, "recommended")
        cfg = self.config
        cfg["llm"]["model"] = "test-model"
        cfg["llm"]["structured_output_format"] = "toon"
        cfg["llm"]["base_url"] = "http://private.invalid"
        cfg["llm"]["api_key"] = "not-to-be-saved"
        context = {"composition_image": source, "character_references": (),
                   "character_traits": "white hair", "character_analysis": None}
        comparison_restore.capture(self.store, group, context, cfg, False)
        source.write_bytes(b"changed later")
        source.unlink()
        loaded = self.store.read(group["id"])
        restored, llm, warnings = comparison_restore.restore_context(self.store, loaded)
        self.assertEqual(restored["composition_image"].read_bytes(), b"original composition")
        self.assertEqual(restored["character_traits"], "white hair")
        self.assertEqual(llm["model"], "test-model")
        self.assertEqual(llm["structured_output_format"], "toon")
        self.assertFalse(llm["use_prompt_cache"])
        self.assertNotIn("api_key", llm)
        self.assertNotIn("base_url", llm)
        self.assertEqual(warnings, [])
        loaded["input_snapshot"]["composition_image"] = "../escape.png"
        with self.assertRaises(core.OrchestratorError):
            comparison_restore.restore_context(self.store, loaded)

    def test_legacy_comparison_context_uses_linked_history_and_discloses_missing_settings(self):
        group = self.store.create("scene", self.targets(), "recommended")
        context, llm, warnings = comparison_restore.restore_context(self.store, group)
        self.assertIsNone(context)
        self.assertEqual(llm, {})
        self.assertEqual(len(warnings), 2)
        source = Path(self.temp.name) / "composition.png"
        source.write_bytes(b"legacy source")
        image = self.history.outputs / "legacy.png"
        image.write_bytes(b"result")
        self.history.record(prompt_id="legacy-compare", workflow_id=WAI_ID, kind="t2i",
                            request_text="scene", parameters=group["targets"][0]["overrides"],
                            images=[image], composition_image=source, character_traits="blue eyes",
                            comparison_group_id=group["id"], comparison_index=0)
        source.unlink()
        context, llm, warnings = comparison_restore.restore_context(self.store, group)
        self.assertEqual(context["character_traits"], "blue eyes")
        self.assertEqual(context["composition_image"].read_bytes(), b"legacy source")
        self.assertEqual(llm, {})
        self.assertEqual(len(warnings), 1)

    def test_exact_prompt_replay_uses_new_group_without_llm(self):
        original = self.store.create("scene", self.targets(), "recommended")
        controller, _ = self.fake_controller(original)
        with patch("comfy_orchestrator.model_comparison.preflight"):
            done = run_comparison(controller, self.store, original)
        self.assertEqual(done["status"], "completed", done.get("message"))
        replay = self.store.create(done["request"], comparison_restore.replay_targets(done),
                                   done["policy"], replay_of=done["id"])
        context, _, _ = comparison_restore.restore_context(self.store, done)
        controller, calls = self.fake_controller(replay)
        with patch("comfy_orchestrator.model_comparison.preflight"), \
                patch("comfy_orchestrator.model_comparison.plan_optimized") as plan:
            result = run_comparison(controller, self.store, replay, **context)
        self.assertEqual(result["status"], "completed", result.get("message"))
        self.assertNotEqual(result["id"], done["id"])
        self.assertEqual(result["replay_of"], done["id"])
        self.assertEqual(calls, [0, 1, 2])
        controller.generate.assert_not_called()
        plan.assert_not_called()
        self.assertEqual([t["parameters"] for t in result["targets"]],
                         [t["parameters"] for t in done["targets"]])
        self.assertEqual([t["status"] for t in self.store.read(done["id"])["targets"]],
                         ["completed"] * 3)
        broken = self.store.read(done["id"])
        broken["targets"][0]["parameters"]["seed"] = 999
        with self.assertRaises(core.OrchestratorError):
            comparison_restore.replay_targets(broken)

    def test_old_comparison_manifest_remains_readable(self):
        group = self.store.create("test",self.targets(),"recommended")
        group.pop("prompt_strategy")
        self.store.save(group)
        self.assertEqual(self.store.read(group["id"]).get("prompt_strategy","shared"),"shared")

    def test_sequential_generation_and_persisted_history(self):
        group = self.store.create("衣装を維持", self.targets(), "recommended")
        controller, calls = self.fake_controller(group)
        snapshots = []
        with patch("comfy_orchestrator.model_comparison.preflight") as check:
            done = run_comparison(controller, self.store, group, on_update=snapshots.append)
        self.assertEqual(done["status"], "completed")
        self.assertEqual(calls, [0, 1, 2])
        controller.generate.assert_called_once()
        self.assertTrue(controller.generate.call_args.kwargs["dry_run"])
        self.assertEqual(check.call_count, 3)
        restored = self.store.read(group["id"])
        self.assertEqual(restored, done)
        self.assertEqual([e.comparison_index for e in self.history.comparison_entries(group["id"])], [0, 1, 2])
        self.assertTrue(all(self.store.images_for(t) for t in restored["targets"]))
        self.assertTrue(any(s["targets"][0]["status"] == "completed" for s in snapshots))

    def test_error_stops_new_jobs_and_preserves_finished_image(self):
        group = self.store.create("test", self.targets(), "recommended")
        controller, calls = self.fake_controller(group, fail_at=1)
        with patch("comfy_orchestrator.model_comparison.preflight"):
            done = run_comparison(controller, self.store, group)
        self.assertEqual(done["status"], "error")
        self.assertEqual(calls, [0, 1])
        self.assertEqual([t["status"] for t in done["targets"]], ["completed", "error", "pending"])
        self.assertTrue(self.store.images_for(self.store.read(group["id"])["targets"][0]))

    def test_cancel_stops_before_next_job(self):
        group = self.store.create("test", self.targets(), "recommended")
        controller, calls = self.fake_controller(group, cancel_after=0)
        with patch("comfy_orchestrator.model_comparison.preflight"):
            done = run_comparison(controller, self.store, group)
        self.assertEqual(done["status"], "interrupted")
        self.assertEqual(calls, [0])
        self.assertEqual([t["status"] for t in done["targets"]], ["completed", "pending", "pending"])

    def test_usage_store_tracks_failed_comparison_with_partial_results(self):
        usage = UsageStore(self.history.data / "usage.sqlite3")
        for status, options in (("completed", {}), ("error", {"fail_at": 1}),
                                ("interrupted", {"cancel_after": 0})):
            group = self.store.create("test", self.targets(), "recommended")
            controller, calls = self.fake_controller(group, **options)
            with patch("comfy_orchestrator.model_comparison.preflight"):
                done = usage.run(lambda: run_comparison(controller, self.store, group),
                                 action="image_compare", group_id=group["id"])
            self.assertEqual(done["status"], status)
            row = next(row for row in usage.report()["operations"]
                       if row["group_id"] == group["id"])
            self.assertEqual(row["operation_status"], status)
            self.assertEqual(self.store.read(group["id"])["status"], status)

    def test_preflight_failure_never_invokes_llm(self):
        group = self.store.create("test", self.targets(), "recommended")
        controller, calls = self.fake_controller(group)
        with patch("comfy_orchestrator.model_comparison.preflight", side_effect=core.OrchestratorError("missing")):
            done = run_comparison(controller, self.store, group)
        self.assertEqual(done["status"], "error")
        controller.generate.assert_not_called()
        self.assertEqual(calls, [])

    def test_recovered_job_restores_comparison_slot(self):
        group = self.store.create("test", self.targets(), "recommended")
        p = project_prompt_pair(self.plan(), group["targets"], self.workflows)[1]
        journal = JobJournal(self.history.data / "jobs")
        record = journal.create("http://127.0.0.1:8188", ANIMA_ID, "t2i", p, {},
                                {"request_text": "test", "comparison_group_id": group["id"],
                                 "comparison_index": 1})
        output = self.history.outputs / "recovered.png"
        output.write_bytes(b"test")
        result = {"workflow_id": ANIMA_ID, "parameters": p, "prompt_id": record["prompt_id"],
                  "job_id": record["job_id"]}
        history_id = record_history(self.config, self.history, journal, result, [output], "test")
        self.assertIsNotNone(history_id)
        self.assertEqual(self.history.get(history_id).comparison_group_id, group["id"])
        resolved = self.store.resolved(self.store.read(group["id"]))
        self.assertEqual(resolved["targets"][1]["status"], "completed")
        self.assertEqual(resolved["targets"][1]["history_id"], history_id)
        self.assertEqual(self.store.images_for(resolved["targets"][1]), (output,))
        self.assertEqual(self.store.images_for({"images": ["../outside.png"]}), ())

    def test_history_rejects_invalid_slot(self):
        output = self.history.outputs / "bad.png"
        output.write_bytes(b"test")
        with self.assertRaises(HistoryError):
            self.history.record(prompt_id="bad", workflow_id=WAI_ID, kind="t2i",
                                request_text="test", parameters=TAGS, images=[output],
                                comparison_group_id="invalid", comparison_index=0)


if __name__ == "__main__":
    unittest.main()
