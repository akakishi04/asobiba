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
                       "new_entity":"","impact":"local",
                       "description":"表情を笑顔に","instruction":"Make the physical person smile"}],
    "linked_changes":[{"direct_id":"d1","target_id":"e3","description":"鏡像も笑顔に",
                       "reason":"同じ人物の反射","instruction":"Make the reflected face smile consistently"}],
    "relation_changes":[],
    "preserve":[{"target_id":"e1","aspect":"clothing","description":"衣装"},
                {"target_id":"e1","aspect":"hair","description":"髪型"},
                {"target_id":"","aspect":"background","description":"背景"}],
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
        self.assertIn("Keep the clothing of the person outside the mirror", text)
        self.assertIn("Retain the original background setting and layout", text)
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
        scope["preserve"].append({"target_id":"e1","aspect":"expression","description":"実像の表情を維持"})
        text=es.compile_positive(es.validate_scope(scope,GRAPH),GRAPH)
        self.assertIn("the same person's reflected face",text)
        self.assertIn("only the reflected face",text)
        self.assertNotIn("Target: the person outside the mirror",text)
        self.assertIn("Keep the facial expression of the person outside the mirror",text)

    def addition(self):
        scope=copy.deepcopy(SCOPE)
        scope["direct_changes"][0].update(operation="add", target_id="",anchor_id="e1",
                                          new_entity="the newly added man",impact="spatial",
                                          description="人物の背後に男性を追加",
                                          instruction="Add a man behind the physical person in the room, with his face hidden.")
        scope["linked_changes"]=[]
        scope["relation_changes"]=[
            {"direct_id":"d1","from_id":"d1","to_id":"e1","kind":"behind",
             "frame":"subject","after":"present","reason":"実像の向きに対する背後"},
            {"direct_id":"d1","from_id":"d1","to_id":"e2","kind":"reflected_in",
             "frame":"surface","after":"conditional","reason":"視点と遮蔽に応じた反射"},
        ]
        scope["preserve"].append({"target_id":"e2","aspect":"surface_structure","description":"鏡の枠と形状"})
        return scope

    def test_addition_compiles_subject_relative_placement_and_conditional_reflection(self):
        scope=self.addition()
        text=es.compile_positive(es.validate_scope(scope,GRAPH),GRAPH)
        self.assertIn("Spatial reference: the person outside the mirror",text)
        self.assertIn("the newly added man is physically behind",text)
        self.assertIn("own facing direction",text)
        self.assertIn("not between that subject and what they face",text)
        self.assertIn("Update the reflected contents of the mirror",text)
        self.assertIn("only where visible from the existing viewpoint",text)
        self.assertIn("not its reflected contents",text)
        self.assertNotIn("Related target:",text)
        self.assertEqual(es.relation_before(scope["relation_changes"][1],scope,GRAPH),"new")

    def test_spatial_addition_requires_placement_and_reflection_assessment(self):
        for index in (0,1):
            scope=self.addition()
            del scope["relation_changes"][index]
            with self.assertRaises(OrchestratorError):
                es.validate_scope(scope,GRAPH)
        scope=self.addition()
        scope["relation_changes"][1]["after"]="unchanged"
        with self.assertRaisesRegex(OrchestratorError,"新規追加の反射"):
            es.validate_scope(scope,GRAPH)
        scope=self.addition()
        scope["relation_changes"].append(dict(scope["relation_changes"][0],kind="in_front_of"))
        with self.assertRaisesRegex(OrchestratorError,"相反する"):
            es.validate_scope(scope,GRAPH)

    def test_reflection_contents_cannot_be_frozen_during_required_change(self):
        for target in ("","e2","e3"):
            scope=self.addition()
            scope["preserve"].append({"target_id":target,"aspect":"reflection_contents","description":"鏡像維持"})
            with self.assertRaisesRegex(OrchestratorError,"反射/影"):
                es.validate_scope(scope,GRAPH)
        scope=copy.deepcopy(SCOPE)
        scope["preserve"].append({"target_id":"e2","aspect":"reflection_contents","description":"反射維持"})
        with self.assertRaisesRegex(OrchestratorError,"鏡像の内容"):
            es.validate_scope(scope,GRAPH)

    def test_explicit_depiction_only_addition_and_camera_relative_depth(self):
        scope=self.addition()
        scope["direct_changes"][0].update(impact="local",anchor_id="e2",
                                         instruction="Add a man only inside the mirror.")
        scope["relation_changes"]=[{"direct_id":"d1","from_id":"d1","to_id":"e2",
                                    "kind":"inside","frame":"surface","after":"present","reason":"鏡の中だけ"}]
        text=es.compile_positive(es.validate_scope(scope,GRAPH),GRAPH)
        self.assertIn("the newly added man is inside the mirror",text)
        self.assertNotIn("Update the reflected contents",text)
        scope=self.addition()
        scope["relation_changes"][0]["frame"]="camera"
        text=es.compile_positive(es.validate_scope(scope,GRAPH),GRAPH)
        self.assertIn("farther from the camera",text)
        self.assertNotIn("own facing direction",text)

    def test_before_after_uses_known_reflector_and_observed_source_link(self):
        graph=copy.deepcopy(GRAPH)
        graph["entities"][1]["kind"]="reflective_surface"
        self.assertEqual(es.reflective_surfaces(es.validate_observation(graph)),{"e2"})
        scope=copy.deepcopy(SCOPE)
        scope["direct_changes"][0].update(impact="spatial",instruction="Move the physical person.")
        scope["linked_changes"]=[]
        relation={"direct_id":"d1","from_id":"e1","to_id":"e2","kind":"reflected_in",
                  "frame":"surface","after":"conditional","reason":"移動後の反射"}
        scope["relation_changes"]=[relation]
        self.assertEqual(es.relation_before(relation,scope,graph),"observed")
        self.assertEqual(es.validate_scope(scope,graph),scope)
        graph["relations"]=[]
        self.assertEqual(es.reflective_surfaces(graph),{"e2"})
        self.assertEqual(es.relation_before(relation,scope,graph),"unknown")

    def test_removal_updates_existing_derived_content_without_preserving_removed_object(self):
        scope=copy.deepcopy(SCOPE)
        scope["direct_changes"][0].update(operation="remove",impact="spatial",instruction="Remove the physical person.")
        scope["linked_changes"]=[]
        scope["preserve"]=[]
        scope["relation_changes"]=[{"direct_id":"d1","from_id":"e1","to_id":"e2","kind":"reflected_in",
                                    "frame":"surface","after":"absent","reason":"実体の削除に合わせて反射も削除"}]
        text=es.compile_positive(es.validate_scope(scope,GRAPH),GRAPH)
        self.assertIn("Do not show a reflection of the person outside the mirror",text)
        scope["preserve"].append({"target_id":"e1","aspect":"clothing","description":"削除対象の衣装"})
        with self.assertRaises(OrchestratorError):
            es.validate_scope(scope,GRAPH)

    def test_uncertainty_recovery_does_not_modify_executable_scope(self):
        for raw, expected, unavailable in (
            ([], [], False),
            (["有効"], ["有効"], False),
            (" 単一の文 ", ["単一の文"], False),
            ({"description": "単一オブジェクト"}, ["単一オブジェクト"], False),
            ([{"description": "位置は不明"}, None, 42, True, "", "既存の文"],
             ["位置は不明", "既存の文"], False),
            ([{"description": "a", "reason": "b"}], [], True),
            ([{"unrelated": "推測しない"}], [], True),
            ([{"text": ["入れ子"]}, "長" * 241], [], True),
            (None, [], True),
            (False, [], True),
            (["有効"] * 9, ["有効"] * 8, False),
        ):
            with self.subTest(raw=raw):
                reply = dict(copy.deepcopy(SCOPE), uncertainties=raw)
                original = copy.deepcopy(reply)
                canonical, warnings, missing = es.normalize_scope_diagnostics(reply)
                self.assertEqual(canonical["uncertainties"], expected)
                self.assertEqual("uncertainties" in missing, unavailable)
                self.assertEqual(reply, original)
                if raw not in ([], ["有効"]):
                    self.assertTrue(warnings)
                self.assertEqual(es.compile_positive(es.validate_scope(canonical, GRAPH), GRAPH),
                                 es.compile_positive(SCOPE, GRAPH))
        reply = copy.deepcopy(SCOPE)
        del reply["uncertainties"]
        canonical, warnings, missing = es.normalize_scope_diagnostics(reply)
        self.assertEqual(canonical["uncertainties"], [])
        self.assertTrue(warnings)
        self.assertEqual(missing, ["uncertainties"])
        # A display-field repair cannot bypass strict checks elsewhere.
        reply["direct_changes"][0]["instruction"] = 42
        with self.assertRaises(OrchestratorError):
            es.validate_scope(es.scope_schema_view(reply), GRAPH)

    def test_uncertainty_schema_view_for_toon_and_json_recovery(self):
        from comfy_orchestrator import structured_output as so, structured_format as sf
        schema = so.prepare(es.scope_schema())
        raw = dict(copy.deepcopy(SCOPE), uncertainties=[{"description": "奥行きは不明"}])
        encoded = sf._toon().dumps(raw)
        with self.assertRaises(so.SchemaError):
            so.decode(encoded, schema)
        self.assertEqual(so.decode(encoded, schema, schema_view=es.scope_schema_view), raw)
        self.assertEqual(so.validate_value(raw, schema[1], "JSON", schema_view=es.scope_schema_view), raw)
        # Syntax errors remain errors; other fields are not recovered.
        with self.assertRaises(so.DecodeError):
            so.decode("uncertainties[2]:", schema, schema_view=es.scope_schema_view)
        raw["direct_changes"][0]["instruction"] = False
        with self.assertRaises(so.SchemaError):
            so.decode(sf._toon().dumps(raw), schema, schema_view=es.scope_schema_view)
        with self.assertRaises(so.SchemaError):
            so.validate_value(raw, schema[1], "JSON", schema_view=es.scope_schema_view)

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
        for row in scope["preserve"]:
            row["target_id"]=""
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
