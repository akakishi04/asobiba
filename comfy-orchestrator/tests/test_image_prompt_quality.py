"""Offline scene-aware fidelity review: model scope, contracts and load lifecycle."""
import json
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from comfy_orchestrator import core, image_prompt_quality as quality, lmstudio, image_prompts, scene_constraints
from comfy_orchestrator.jobs import JobCancellationRequested
from comfy_orchestrator.prompt_cache import make_cache_key
from comfy_orchestrator.model_profiles import QWEN21_ID

CONFIG = Path(__file__).resolve().parents[1] / "config.example.json"
TAGS = {"positive_prompt": "blue cup, wooden table, beside window", "negative_prompt": "blurry"}
NATURAL = {"positive_prompt": "A blue cup rests on a wooden table beside a window.",
           "negative_prompt": "Avoid blur."}


class ImagePromptQualityTests(unittest.TestCase):
    def setUp(self):
        self.config = core.load_config(CONFIG)
        self.settings = dict(self.config["llm"], model="test", image_prompt_quality="review",
                             structured_input_format="compact_json")
        self.workflows = self.config["workflows"]

    def test_review_mode_is_limited_to_t2i(self):
        for workflow in ("wai_t2i_basic", "anima_t2i_basic", "neta_lumina_t2i", QWEN21_ID):
            self.assertTrue(quality.enabled(self.settings, {workflow: self.workflows[workflow]}))
        for workflow in ("wai_i2i_basic", core.H3_I2V_ID):
            self.assertFalse(quality.enabled(self.settings, {workflow: self.workflows[workflow]}))
        self.assertFalse(quality.enabled({}, {"wai_t2i_basic": self.workflows["wai_t2i_basic"]}))
        with self.assertRaises(core.OrchestratorError):
            quality.normalize("unknown")
        self.assertNotEqual(make_cache_key("x", self.settings, {}, {}, {}, None),
                            make_cache_key("x", dict(self.settings, image_prompt_quality="standard"), {}, {}, {}, None))

    def test_review_uses_original_request_and_preserves_host_parameters(self):
        for workflow in ("wai_t2i_basic", QWEN21_ID):
            with self.subTest(workflow=workflow):
                workflows = {workflow: self.workflows[workflow]}
                fmt = image_prompts.prompt_format(workflow)
                first = {"workflow_id": workflow, "parameters": {
                    "positive_prompt": "cup", "negative_prompt": "blur", "seed": 17}}
                seen = []
                def fake(client, instance, system, data, schema, name, validator, *args, **kw):
                    seen.append((name, json.loads(data)))
                    self.assertEqual(instance, "instance")
                    self.assertEqual(set(schema["required"]), {"tags", "natural"})
                    self.assertNotIn("seed", schema["properties"])
                    self.assertEqual(json.loads(data)["user_request"], "窓辺の木の机に青いカップ")
                    self.assertEqual(json.loads(data)["approved_character_traits"], None)
                    self.assertEqual(json.loads(data)["active_format"], fmt)
                    return validator({"tags": TAGS, "natural": NATURAL})
                client = SimpleNamespace(settings=dict(self.settings, _camera_spec={"elevation":"level"}))
                with patch.object(quality, "request_validated", side_effect=fake):
                    result = quality.review(client, "instance", first, workflows,
                        request="窓辺の木の机に青いカップ", character_traits=None, observation=None,
                        reference_role="none")
                self.assertEqual(result["workflow_id"], workflow)
                self.assertEqual(result["parameters"]["seed"], 17)
                self.assertEqual(result["parameters"]["positive_prompt"],
                                 (TAGS if fmt == "tags" else NATURAL)["positive_prompt"])
                self.assertEqual(result[image_prompts.ALT], NATURAL if fmt == "tags" else TAGS)
                self.assertEqual(seen[0][1]["host_camera"], {"elevation":"level"})
                self.assertEqual(first["parameters"]["positive_prompt"], "cup")

    def test_real_request_path_three_calls_one_load_and_json_schema(self):
        workflow = "wai_t2i_basic"
        workflows = {workflow: self.workflows[workflow]}
        first = {"workflow_id": workflow, "parameters": {"positive_prompt": "cup", "negative_prompt": "blur"},
                 image_prompts.ALT: {"positive_prompt": "A cup.", "negative_prompt": "Avoid blur."}}
        scene = {"entities": [{"id":"cup1","kind":"object","description":"blue cup"}],
                 "relations": [], "requirements": ["blue cup"], "assumptions": [],
                 "exclusions": [], "uncertainties": []}
        sent = []
        def fake(settings, route, payload=None):
            self.assertEqual(route, "/v1/chat/completions")
            name = payload["response_format"]["json_schema"]["name"]
            sent.append(name)
            if name == "image_scene_constraints":
                self.assertIn("scene graph", payload["messages"][0]["content"])
                answer = scene
            elif name == "comfy_plan":
                self.assertIn("T2I INTENT FIDELITY", payload["messages"][0]["content"])
                self.assertIn("cup1", payload["messages"][1]["content"])
                answer = first
            elif name == "image_prompt_fidelity_review":
                self.assertIn("second-pass", payload["messages"][0]["content"])
                self.assertEqual(json.loads(payload["messages"][1]["content"])["scene_constraints"], scene)
                answer = {"tags": TAGS, "natural": NATURAL}
            else:
                self.fail(name)
            return {"choices": [{"message": {"content": json.dumps(answer)}}]}
        client = lmstudio.LMStudio(self.settings)
        with patch.object(client, "_ensure_loaded", return_value="instance") as load, \
                patch.object(client, "unload_selected") as unload, \
                patch.object(lmstudio, "_request", side_effect=fake):
            result = client.interpret("窓辺の木の机に青いカップ", workflows, None)
        self.assertEqual(sent, ["image_scene_constraints", "comfy_plan", "image_prompt_fidelity_review"])
        load.assert_called_once()
        unload.assert_called_once()
        self.assertEqual(result["parameters"]["positive_prompt"], TAGS["positive_prompt"])

    def test_native_three_stage_default_reasoning_with_one_load(self):
        workflow = "wai_t2i_basic"
        workflows = {workflow: self.workflows[workflow]}
        first = {"workflow_id": workflow, "parameters": TAGS, image_prompts.ALT: NATURAL}
        scene = {"entities": [{"id":"cup1","kind":"object","description":"blue cup"}],
                 "relations": [], "requirements": ["blue cup"], "assumptions": [],
                 "exclusions": [], "uncertainties": []}
        replies = iter([scene, first, {"tags": TAGS, "natural": NATURAL}])
        seen = []
        client = lmstudio.LMStudio(dict(self.settings, image_reasoning="on"))
        client._reasoning_options = ("on", "off")

        def send(settings, route, payload):
            self.assertEqual(route, "/api/v1/chat")
            self.assertEqual(payload["model"], "instance")
            seen.append(payload["reasoning"])
            return {"output": [{"type": "message", "content": json.dumps(next(replies))}]}

        with patch.object(client, "_ensure_loaded", return_value="instance") as load, \
                patch.object(client, "unload_selected") as unload, \
                patch.object(lmstudio, "_request", side_effect=send):
            result = client.interpret("青いカップ", workflows, None)
        self.assertEqual(result["parameters"]["positive_prompt"], TAGS["positive_prompt"])
        self.assertEqual(seen, ["on", "off", "off"])
        load.assert_called_once()
        unload.assert_called_once()

    def test_review_rejects_settings_and_invalid_prompt_pairs(self):
        workflow = "wai_t2i_basic"
        first = {"workflow_id": workflow, "parameters": TAGS}
        client = SimpleNamespace(settings=self.settings)
        for response in ({"tags": TAGS, "natural": NATURAL, "seed": 1},
                         {"tags": dict(TAGS, positive_prompt=""), "natural": NATURAL}):
            with patch.object(quality, "request_validated",
                              side_effect=lambda c,i,s,d,sc,n,v,*a,**kw: v(response)):
                with self.assertRaises(core.OrchestratorError):
                    quality.review(client, "instance", first, {workflow: self.workflows[workflow]},
                        request="青いカップ", character_traits=None, observation=None, reference_role="none")

    def test_cancel_before_review_does_not_make_request(self):
        cancel = threading.Event()
        cancel.set()
        with patch.object(quality, "request_validated") as send:
            with self.assertRaises(JobCancellationRequested):
                quality.review(None, None, {}, {}, request="x", character_traits=None,
                               observation=None, reference_role="none", cancel_event=cancel)
        send.assert_not_called()

    def test_tag_prose_is_advisory(self):
        values = {"positive_prompt": "blue cup, A woman is standing beside a wooden table in a sunny room with a vase and several books on the shelf.",
                  "negative_prompt": "blurry"}
        self.assertTrue(quality.tag_warnings(values))
        self.assertFalse(quality.tag_warnings(TAGS))
