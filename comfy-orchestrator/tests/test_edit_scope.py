"""Observed spatial grounding, cache and the compiled native-edit contract."""
import copy
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from comfy_orchestrator import edit_scope as es, adjustment_planner, lmstudio
from comfy_orchestrator.parameters import OrchestratorError
from comfy_orchestrator.jobs import JobCancellationRequested

GRAPH = {
    **{key:"観察" for key in adjustment_planner.OBSERVATION_FIELDS},
    "entities": [
        {"id":"e1","kind":"subject","description":"右側の人物","locator":"the person outside the mirror","region":"right"},
        {"id":"e2","kind":"surface","description":"鏡","locator":"the mirror","region":"left"},
        {"id":"e3","kind":"reflection","description":"左側の鏡像","locator":"the same person's reflected face inside the mirror","region":"left"},
        {"id":"e4","kind":"object","description":"棚","locator":"the shelf","region":"upper_left"},
    ],
    "relations":[
        {"from":"e3","to":"e1","kind":"reflection_of","basis":"observed","detail":"同じ人物の反射"},
        {"from":"e3","to":"e2","kind":"inside","basis":"observed","detail":"鏡面の内側"},
    ],
}
SCOPE = {
    "direct_changes":[{"id":"d1","operation":"modify","target_id":"e1","anchor_id":"",
                       "description":"表情を笑顔に","instruction":"Make the physical person smile"}],
    "linked_changes":[{"direct_id":"d1","target_id":"e3","description":"鏡像も笑顔に",
                       "reason":"同じ人物の反射","instruction":"Make the reflected face smile consistently"}],
    "preserve":["衣装","髪型","背景"],
    "preserve_instruction":"Preserve the clothes, hairstyle and background.",
    "uncertainties":[], "negative_prompt":"",
}


class EditScopeTests(unittest.TestCase):
    def test_direct_and_linked_targets_are_compiled_from_the_same_scope(self):
        graph = es.validate_observation(GRAPH)
        scope = es.validate_scope(SCOPE, graph)
        text = es.compile_positive(scope, graph)
        self.assertIn("<image1>", text)
        self.assertIn("the person outside the mirror", text)
        self.assertIn("right side", text)
        self.assertIn("the same person's reflected face inside the mirror", text)
        self.assertIn("left side", text)
        self.assertIn("Make the reflected face smile consistently.", text)
        self.assertIn("Preserve the clothes, hairstyle and background.", text)
        self.assertNotIn("the shelf", text)
        self.assertNotIn("e3", text)
        self.assertEqual(es.report_fields(scope)["change"], ["表情を笑顔に","鏡像も笑顔に"])
        self.assertEqual(scope,SCOPE)
        self.assertEqual(graph,GRAPH)

    def test_explicit_reflection_only_scope_is_not_auto_propagated(self):
        scope = copy.deepcopy(SCOPE)
        scope["direct_changes"][0].update(target_id="e3", description="鏡像だけ笑顔に",
                                          instruction="Make only the reflected face smile.")
        scope["linked_changes"]=[]
        scope["preserve_instruction"]="Keep the physical person's expression unchanged."
        text=es.compile_positive(es.validate_scope(scope,GRAPH),GRAPH)
        self.assertIn("the same person's reflected face",text)
        self.assertIn("only the reflected face",text)
        self.assertNotIn("Target: the person outside the mirror",text)
        self.assertIn("Keep the physical person's expression unchanged.",text)

    def test_addition_anchors_to_observed_physical_subject_without_inventing_reflection(self):
        scope=copy.deepcopy(SCOPE)
        scope["direct_changes"][0].update(operation="add", target_id="",anchor_id="e1",
                                          description="人物の背後に男性を追加",
                                          instruction="Add a man behind the physical person in the room, with his face hidden. Show a corresponding reflection only if visible from this viewpoint.")
        scope["linked_changes"]=[]
        text=es.compile_positive(es.validate_scope(scope,GRAPH),GRAPH)
        self.assertIn("Spatial reference: the person outside the mirror",text)
        self.assertIn("only if visible",text)
        self.assertNotIn("Related target:",text)

    def test_invalid_graph_and_scope_are_rejected_without_creating_targets(self):
        for alter in (
            lambda g:g["entities"].append(dict(g["entities"][0])),
            lambda g:g["relations"][0].update(to="e99"),
            lambda g:g["relations"][0].update(**{"from":"e2"}),
            lambda g:g["entities"][0].update(region="imagined"),
        ):
            graph=copy.deepcopy(GRAPH)
            alter(graph)
            with self.assertRaises(OrchestratorError):
                es.validate_observation(graph)
        for alter in (
            lambda s:s["direct_changes"][0].update(target_id="e99"),
            lambda s:s["direct_changes"][0].update(operation="add"),
            lambda s:s["linked_changes"][0].update(direct_id="d99"),
            lambda s:s["linked_changes"][0].update(target_id="e99"),
            lambda s:s["direct_changes"].clear(),
            lambda s:s["direct_changes"][0].update(instruction=42),
        ):
            scope=copy.deepcopy(SCOPE)
            alter(scope)
            with self.assertRaises(OrchestratorError):
                es.validate_scope(scope,GRAPH)
        with self.assertRaises(OrchestratorError):
            es.validate_scope(SCOPE,None)
        scope=copy.deepcopy(SCOPE)
        scope["direct_changes"][0].update(target_id="",instruction="Make the intended subject smile.")
        scope["linked_changes"]=[]
        self.assertEqual(es.validate_scope(scope,None),scope)

    def test_observation_cache_uses_content_model_and_endpoint_not_path(self):
        cache=es.ObservationCache()
        client=SimpleNamespace(settings={"model":"test","base_url":"http://local"})
        with tempfile.TemporaryDirectory() as d, patch.object(es,"observe",return_value=GRAPH) as observe:
            first=Path(d)/"first.png"
            other=Path(d)/"other.png"
            first.write_bytes(b"image bytes")
            other.write_bytes(first.read_bytes())
            value,hit=cache.get_or_observe(client,"i1",first)
            self.assertFalse(hit)
            value["entities"][0]["description"]="modified by caller"
            again,hit=cache.get_or_observe(client,"i2",other)
            self.assertTrue(hit)
            self.assertEqual(again,GRAPH)
            observe.assert_called_once()
            other.write_bytes(b"new image")
            self.assertFalse(cache.get_or_observe(client,"i2",other)[1])
            client.settings["model"]="different"
            self.assertFalse(cache.get_or_observe(client,"i3",first)[1])
            client.settings["base_url"]="http://other"
            self.assertFalse(cache.get_or_observe(client,"i3",first)[1])
            self.assertEqual(observe.call_count,4)

    def test_failed_or_cancelled_observation_is_not_cached(self):
        cache=es.ObservationCache()
        client=SimpleNamespace(settings={"model":"test"})
        event=threading.Event()
        with tempfile.TemporaryDirectory() as d, patch.object(es,"observe",side_effect=[{"bad":1},GRAPH]) as observe:
            path=Path(d)/"a.png"
            path.write_bytes(b"image")
            with self.assertRaises(OrchestratorError):
                cache.get_or_observe(client,"i",path)
            self.assertFalse(cache.get_or_observe(client,"i",path)[1])
            event.set()
            with self.assertRaises(JobCancellationRequested):
                cache.get_or_observe(client,"i",path,cancel_event=event)
            self.assertEqual(observe.call_count,2)

    def test_multimodal_observation_uses_single_compatible_request(self):
        client=SimpleNamespace(settings={"model":"test","structured_output_format":"json"},
                               _vision_supported=True)
        with patch.object(lmstudio,"_request",return_value={
                "choices":[{"message":{"content":json.dumps(GRAPH)}}]}) as send:
            value=es.observe(client,"instance","image/png",b"abc")
        self.assertEqual(value,GRAPH)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[1],"/v1/chat/completions")
        payload=send.call_args.args[2]
        self.assertEqual(payload["response_format"]["json_schema"]["name"],"image_adjust_scene_observation")
        self.assertEqual(payload["messages"][1]["content"][1]["image_url"]["url"],"data:image/png;base64,YWJj")
        self.assertEqual(payload["temperature"],0)

    def test_toon_schema_contract_for_graph_and_scope(self):
        from comfy_orchestrator import structured_output, structured_format
        encoder=structured_format._toon()
        for value,schema in ((GRAPH,es.observation_schema()),(SCOPE,es.scope_schema())):
            decoded=structured_output.decode(encoder.dumps(value),structured_output.prepare(schema))
            self.assertEqual(decoded,value)


if __name__ == "__main__":
    unittest.main()
