"""Scene graph schema and no hard-coded pose or reflection invention."""
import copy
import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from comfy_orchestrator import scene_constraints as scene
from comfy_orchestrator.parameters import OrchestratorError
from comfy_orchestrator.jobs import JobCancellationRequested


GRAPH = {
    "entities": [{"id":"p1","kind":"subject","description":"girl"},
                 {"id":"m1","kind":"surface","description":"mirror surface"},
                 {"id":"r1","kind":"reflection","description":"reflected girl"},
                 {"id":"c1","kind":"camera","description":"camera"}],
    "relations": [{"from":"p1","to":"m1","kind":"touch","detail":"one palm touches glass","basis":"explicit"},
                  {"from":"r1","to":"p1","kind":"reflection_of","detail":"matching pose and appearance","basis":"inferred"},
                  {"from":"r1","to":"m1","kind":"inside","detail":"reflection within mirror boundary","basis":"inferred"},
                  {"from":"p1","to":"c1","kind":"gaze","detail":"head turned toward camera","basis":"explicit"}],
    "requirements": ["hand on mirror", "looking at viewer"],
    "assumptions": ["stable standing pose if consistent with requested framing"],
    "exclusions": [],
    "uncertainties": ["exact distance from mirror"],
}


class SceneConstraintsTests(unittest.TestCase):
    def test_graph_keeps_reflection_separate(self):
        self.assertEqual(scene.validate(GRAPH), GRAPH)
        self.assertEqual(sum(e["kind"] == "subject" for e in GRAPH["entities"]), 1)
        self.assertEqual(len(GRAPH["relations"]), 4)
        self.assertEqual(set(scene.schema()["required"]), set(GRAPH))

    def test_rejects_invalid_references_basis_and_types(self):
        cases = []
        wrong = copy.deepcopy(GRAPH)
        wrong["relations"][0]["to"] = "unknown"
        cases.append(wrong)
        wrong = copy.deepcopy(GRAPH)
        wrong["entities"][1]["id"] = "p1"
        cases.append(wrong)
        wrong = copy.deepcopy(GRAPH)
        wrong["relations"][1]["from"] = "m1"
        cases.append(wrong)
        wrong = copy.deepcopy(GRAPH)
        wrong["relations"][0]["basis"] = "observed"
        cases.append(wrong)
        wrong = copy.deepcopy(GRAPH)
        wrong["requirements"] = "stand"
        cases.append(wrong)
        wrong = copy.deepcopy(GRAPH)
        wrong["seed"] = 12
        cases.append(wrong)
        for value in cases:
            with self.subTest(value=value), self.assertRaises(OrchestratorError):
                scene.validate(value, has_observation=False)

    def test_no_hard_pose_or_reflection_rules(self):
        for request in ("鏡に手をつき膝をついている", "鏡は描かない",
                        "a mirror with no visible reflection", "ガラス越しに座っている"):
            hints = scene.advisory_hints(request, {"azimuth":"right","shot_size":"full"})
            self.assertTrue(hints)
            self.assertNotIn("must stand", " ".join(hints))
        self.assertIn("Never replace explicit sitting", scene.SCENE_POLICY)
        self.assertIn("never automatically ban kneeling", scene.COMPILATION_POLICY)
        self.assertEqual(scene.advisory_hints("青い花", {}), [])
        self.assertEqual(scene.validate({"entities":[], "relations":[], "requirements":[],
                                         "assumptions":[], "exclusions":[], "uncertainties":[]})["entities"], [])

    def test_same_loaded_client_and_input_context(self):
        client = SimpleNamespace(settings={"structured_input_format":"compact_json",
                                           "_camera_spec":{"azimuth":"right","shot_size":"full"}})
        logs = []
        def response(c, instance, system, body, schema, name, validator, *args, **kwargs):
            self.assertIs(c, client)
            self.assertEqual(instance, "loaded")
            self.assertEqual(name, "image_scene_constraints")
            data = json.loads(body)
            self.assertEqual(data["user_request"], "鏡に手をつきこっちを見ている")
            self.assertEqual(data["approved_character_traits"], "白髪")
            self.assertEqual(data["host_camera"], {"azimuth":"right","shot_size":"full"})
            self.assertIsNone(data["observed_composition"])
            return validator(GRAPH)
        with patch.object(scene, "request_validated", side_effect=response):
            result = scene.plan(client, "loaded", request="鏡に手をつきこっちを見ている",
                                character_traits="白髪", observation=None, reference_role="none",
                                progress=logs.append)
        self.assertEqual(result, GRAPH)
        self.assertTrue(any("reflection_of" in row for row in logs))
        self.assertTrue(any("推定" in row for row in logs))

    def test_normalization_repairs_reversed_reflection_and_unavailable_evidence(self):
        wrong = copy.deepcopy(GRAPH)
        wrong["relations"][0]["basis"] = "observed"
        wrong["relations"][1].update({"from":"p1", "to":"r1", "basis":"explicit"})
        before = copy.deepcopy(wrong)
        normalized, warnings = scene.normalize_graph(wrong, has_observation=False, has_approved=False)
        self.assertEqual(wrong, before)
        self.assertEqual(normalized["entities"], GRAPH["entities"])
        self.assertEqual(normalized["relations"][0]["basis"], "inferred")
        self.assertEqual(normalized["relations"][1], GRAPH["relations"][1])
        self.assertEqual(normalized["requirements"], GRAPH["requirements"])
        self.assertEqual(len(warnings), 2)
        self.assertEqual(scene.validate(normalized, has_observation=False, has_approved=False), normalized)

    def test_unresolved_reflection_edge_is_omitted_without_inventing_source(self):
        wrong = copy.deepcopy(GRAPH)
        wrong["relations"][1].update({"from":"m1", "to":"r1"})
        normalized, warnings = scene.normalize_graph(wrong, has_observation=False, has_approved=False)
        self.assertEqual(normalized["entities"], GRAPH["entities"])
        self.assertEqual(normalized["relations"], [GRAPH["relations"][i] for i in (0,2,3)])
        self.assertTrue(any("unresolved" in item for item in normalized["uncertainties"]))
        self.assertTrue(warnings)
        # An unknown endpoint is structural corruption, not a semantic repair.
        wrong["relations"][0]["to"] = "nonexistent"
        with self.assertRaises(OrchestratorError):
            scene.normalize_graph(wrong, has_observation=False, has_approved=False)

    def test_available_evidence_is_unchanged_and_policy_is_contextual(self):
        graph = copy.deepcopy(GRAPH)
        graph["relations"][0]["basis"] = "observed"
        graph["relations"][3]["basis"] = "approved"
        normalized, warnings = scene.normalize_graph(graph, has_observation=True, has_approved=True)
        self.assertEqual(normalized, graph)
        self.assertEqual(warnings, [])
        absent = scene.basis_policy(has_observation=False, has_approved=False)
        self.assertIn("No composition observation is supplied; do not use observed", absent)
        self.assertIn("No approved character traits are supplied; do not use approved", absent)
        present = scene.basis_policy(has_observation=True, has_approved=True)
        self.assertIn("Allowed relation/framing basis values: explicit, inferred, approved, observed", present)

    def test_cancel_before_scene_request(self):
        event = threading.Event()
        event.set()
        with patch.object(scene, "request_validated") as send:
            with self.assertRaises(JobCancellationRequested):
                scene.plan(SimpleNamespace(settings={}), "loaded", request="鏡", character_traits=None,
                           observation=None, reference_role="none", cancel_event=event)
            send.assert_not_called()
