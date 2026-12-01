"""Offline visual intent and model-specific prompt compilation integration."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

from comfy_orchestrator import core, lmstudio, visual_intent, model_prompt_profiles as profiles
from comfy_orchestrator.model_profiles import WAI_ID, QWEN21_ID, ANIMA_ID, NETA_ID, ImageModelChoice
from comfy_orchestrator.model_comparison import prepare_targets, project_optimized_pairs

CONFIG = Path(__file__).resolve().parents[1] / "config.example.json"
REQUEST = "鏡に手をついてこちらを見る"
CAMERA = {"azimuth":"right","elevation":"low","shot_size":"full"}
GRAPH = {
    "entities":[{"id":"p1","kind":"subject","description":"one person"},
                {"id":"m1","kind":"surface","description":"mirror"}],
    "relations":[{"from":"p1","to":"m1","kind":"touch","detail":"hand on mirror","basis":"explicit"}],
    "requirements":["look at viewer"],"assumptions":[],"exclusions":[],"uncertainties":[],
    "appearance":[{"detail":"white hair","basis":"approved"}],
    "style":[],
    "framing":[{"detail":"whole real subject visible","basis":"explicit"}],
}


class ModelPromptProfilesTests(unittest.TestCase):
    def setUp(self):
        self.config = core.load_config(CONFIG)
        self.workflows = self.config["workflows"]
        self.targets = prepare_targets(self.workflows,[
            ImageModelChoice("WAI",WAI_ID,core.DEFAULT_SDXL_CHECKPOINT),
            ImageModelChoice("Qwen 2.1",QWEN21_ID),
            ImageModelChoice("Anima",ANIMA_ID,"AnimaIka_v52.safetensors"),
            ImageModelChoice("Neta",NETA_ID)],(),width=1280,height=720,seed=17,camera=CAMERA)
        self.selected = {t["workflow_id"]:self.workflows[t["workflow_id"]] for t in self.targets}

    def test_appearance_and_style_require_authorized_basis(self):
        self.assertEqual(visual_intent.validate(GRAPH,has_approved=True),GRAPH)
        for facet,basis in (("appearance","observed"),("style","inferred"),("framing","observed")):
            value={**GRAPH,facet:[{"detail":"example","basis":basis}]}
            with self.assertRaises(core.OrchestratorError):
                visual_intent.validate(value,has_approved=True)
        with self.assertRaises(core.OrchestratorError):
            visual_intent.validate(GRAPH,has_approved=False)
        self.assertEqual(set(visual_intent.schema()["required"]),set(GRAPH))

    def test_normalization_does_not_invent_appearance_or_style(self):
        raw = copy.deepcopy(GRAPH)
        raw["relations"][0]["basis"] = "observed"
        raw["appearance"].append({"detail":"unapproved red dress","basis":"observed"})
        raw["style"].append({"detail":"unrequested chibi","basis":"inferred"})
        raw["framing"][0]["basis"] = "observed"
        result, warnings = visual_intent.normalize_intent(raw, has_observation=False, has_approved=True)
        self.assertEqual(result["appearance"], GRAPH["appearance"])
        self.assertEqual(result["style"], [])
        self.assertEqual(result["framing"][0]["basis"], "inferred")
        self.assertEqual(result["relations"][0]["basis"], "inferred")
        self.assertEqual(len(warnings), 4)
        self.assertTrue(any("unsupported" in text for text in result["uncertainties"]))
        self.assertEqual(raw["appearance"][-1]["detail"], "unapproved red dress")
        self.assertEqual(raw["relations"][0]["basis"], "observed")

    def test_reported_scene_errors_are_recovered_without_an_extra_llm_request(self):
        from types import SimpleNamespace
        from comfy_orchestrator import scene_constraints
        raw = copy.deepcopy(GRAPH)
        raw["entities"].append({"id":"r1","kind":"reflection","description":"mirror image"})
        raw["relations"][0]["basis"] = "observed"
        raw["relations"].append({"from":"p1","to":"r1","kind":"reflection_of",
                                  "detail":"matching appearance","basis":"explicit"})
        client = SimpleNamespace(settings={"model":"test","structured_input_format":"compact_json",
                                           "_camera_spec":CAMERA,"image_reasoning":"on"},
                                 _reasoning_options=("on","off"))
        response = {"output":[{"type":"message","content":json.dumps(raw)}]}
        logs = []
        with patch.object(lmstudio,"_request",return_value=response) as send:
            result = visual_intent.plan(client,"instance",request=REQUEST,
                                       character_traits="white hair",observation=None,reference_role="none",
                                       frame={"width":1280,"height":720},progress=logs.append)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[1],"/api/v1/chat")
        self.assertEqual(send.call_args.args[2]["reasoning"],"on")
        self.assertIn("No composition observation is supplied",send.call_args.args[2]["system_prompt"])
        self.assertEqual(result["scene"]["relations"][0]["basis"],"inferred")
        self.assertEqual((result["scene"]["relations"][1]["from"],result["scene"]["relations"][1]["to"]),
                         ("r1","p1"))
        self.assertEqual(len(result["normalization_warnings"]),2)
        self.assertTrue(any("正規化" in line for line in logs))
        scene_constraints.validate(result["scene"],has_observation=False,has_approved=True)
        self.assertEqual(result["context"]["user_request"],REQUEST)

    def test_wai_profile_rejects_prose_but_preserves_requested_features(self):
        self.assertEqual(profiles.profile_for(WAI_ID), "sdxl_tags_v2")
        policy = profiles.compile_policy("sdxl_tags_v2")
        self.assertIn("looking at viewer", policy)
        self.assertIn("not looking at own reflection", policy)
        self.assertIn("Do not suppress requested", policy)
        natural = {"positive_prompt": "A person wears a blue uniform. She touches a mirror.",
                   "negative_prompt": "No heavy shadows."}
        tags = {"positive_prompt": "1person, petite, white hair, pink hair tips, police uniform, hand touching mirror, looking at viewer, full body, soft linework",
                "negative_prompt": "heavy shadows, extra limbs"}
        pairs = {"tags": tags, "natural": natural}
        self.assertIs(profiles.validate_profile_pairs("sdxl_tags_v2", pairs), pairs)
        wrong = {"tags": dict(tags, positive_prompt=(
            "full-body shot of a person with a round face and long twin tails in pale pink colors, "
            "blue uniform. She is standing in front of a mirror. The character looks toward her own reflection.")),
                 "natural": natural}
        with self.assertRaises(core.OrchestratorError):
            profiles.validate_profile_pairs("sdxl_tags_v2", wrong)
        self.assertIs(profiles.validate_profile_pairs("qwen21_natural_v1", wrong), wrong)

    def test_model_compiler_retries_affirmative_negative_and_normalizes_before_return(self):
        from types import SimpleNamespace
        scene = {k: copy.deepcopy(v) for k, v in GRAPH.items()
                 if k not in visual_intent.FACETS}
        intent = {"context":{"host_camera": CAMERA, "user_request": REQUEST,
                              "approved_character_traits":"white hair",
                              "observed_composition":None,"reference_role":"none"},
                  "scene":scene}
        target = next(t for t in self.targets if t["workflow_id"] == WAI_ID)
        tags = {"positive_prompt":"1girl, long twin tails, white hair, mirror, right azimuth, low elevation, full body",
                "negative_prompt":"extra limbs"}
        natural = {"positive_prompt":"A person with white hair and long twin tails stands at a mirror. The scene is captured from a low elevation at a right azimuth angle.",
                   "negative_prompt":"mismatched reflection"}
        good = {"tags":tags, "natural":natural}
        bad = {"tags":tags, "natural":dict(natural, negative_prompt="Ensure the reflection matches the person's pose without being fused.")}
        def response(value):
            return {"choices":[{"message":{"content":json.dumps(value)}}]}
        client = SimpleNamespace(settings={"structured_output_format":"json","image_reasoning":"off"},
                                 _reasoning_options=())
        logs=[]
        with patch.object(lmstudio, "_request", side_effect=[response(bad),response(good)]) as send:
            result=profiles.compile_pairs(client,"instance",intent,target,self.workflows,progress=logs.append)
        self.assertEqual(send.call_count,2)
        self.assertIn("Negative:",send.call_args_list[1].args[2]["messages"][0]["content"])
        self.assertIn("twintails",result["prompts"]["tags"]["positive_prompt"])
        self.assertNotIn("azimuth",result["prompts"]["tags"]["positive_prompt"])
        self.assertNotIn("elevation",result["prompts"]["natural"]["positive_prompt"])
        self.assertEqual(result["prompts"]["natural"]["negative_prompt"],"mismatched reflection")

    def test_profiles_are_distinct_and_preserve_host_authority(self):
        names = [profiles.profile_for(t["workflow_id"],t["overrides"].get("checkpoint_model"))
                 for t in self.targets]
        self.assertEqual(len(set(names)),4)
        self.assertEqual(profiles.profile_for(WAI_ID,"sd_xl_turbo_1.0_fp16.safetensors"),
                         "sdxl_turbo_tags_v1")
        self.assertIn("Do not rely on Negative at CFG 1",profiles.compile_policy("qwen21_natural_v1"))
        self.assertIn("super-deformed",profiles.compile_policy("anima_hybrid_v1"))
        self.assertIn("complex",profiles.COMMON_POLICY)
        with self.assertRaises(core.OrchestratorError):
            profiles.profile_for("unsupported")
        with self.assertRaises(core.OrchestratorError):
            profiles.normalize_strategy("unknown")

    def test_one_load_one_intent_and_four_compilers_with_optional_review(self):
        for review in (False,True):
            with self.subTest(review=review):
                settings=dict(self.config["llm"],model="test",image_prompt_quality="review" if review else "standard",
                              structured_input_format="compact_json",structured_output_format="json",
                              _camera_spec=CAMERA)
                client=lmstudio.LMStudio(settings)
                sent=[]; compiled=[]
                shared=[]
                request = REQUEST + "。白いドレスを着る"
                sheet = "white hair, navy police uniform, gold badge"
                effective = "white hair"
                def send(settings,route,payload):
                    self.assertEqual(route,"/v1/chat/completions")
                    self.assertEqual(payload["model"],"instance")
                    name=payload["response_format"]["json_schema"]["name"]
                    sent.append(name)
                    data=json.loads(payload["messages"][1]["content"])
                    if name != "image_character_defaults":
                        self.assertNotIn("navy police uniform", payload["messages"][1]["content"])
                        self.assertNotIn("gold badge", payload["messages"][1]["content"])
                    if name=="image_character_defaults":
                        self.assertEqual(data["current_user_request"],request)
                        self.assertEqual(data["stored_character_defaults"],sheet)
                        answer={"keep_all":False,"retained_defaults":effective,
                                "omitted_summary":"衣装を今回のドレスに変更"}
                    elif name=="image_visual_intent":
                        self.assertEqual(data["user_request"],request)
                        self.assertEqual(data["host_camera"],CAMERA)
                        self.assertEqual(data["frame"],{"width":1280,"height":720})
                        self.assertEqual(data["approved_character_traits"],"white hair")
                        answer=GRAPH
                    elif name=="image_model_prompt_compile":
                        shared.append(data["visual_intent"])
                        i=len(compiled)
                        self.assertEqual(data["conditioning_profile"],
                                         profiles.profile_for(self.targets[i]["workflow_id"],
                                         self.targets[i]["overrides"].get("checkpoint_model")))
                        answer={"tags":{"positive_prompt":f"white hair, mirror, tag {i}","negative_prompt":"blur"},
                                "natural":{"positive_prompt":f"A person with white hair stands by a mirror. Example {i}.",
                                           "negative_prompt":"blur"}}
                        compiled.append(answer)
                    elif name=="image_prompt_fidelity_review":
                        self.assertEqual(data["visual_intent"],shared[-1])
                        self.assertIn("MODEL-SPECIFIC COMPILATION RULES",payload["messages"][0]["content"])
                        answer=data["candidate_prompts"]
                    else:
                        self.fail(name)
                    return {"choices":[{"message":{"content":json.dumps(answer)}}]}
                with patch.object(client,"_ensure_loaded",return_value="instance") as load, \
                        patch.object(client,"unload_selected") as unload, \
                        patch.object(lmstudio,"_request",side_effect=send):
                    result=client.interpret(request,self.selected,None,character_traits=sheet,
                                            comparison_targets=self.targets)
                load.assert_called_once()
                unload.assert_called_once()
                self.assertEqual(sent.count("image_character_defaults"),1)
                self.assertEqual(sent.count("image_visual_intent"),1)
                self.assertEqual(sent.count("image_model_prompt_compile"),4)
                self.assertEqual(sent.count("image_prompt_fidelity_review"),4 if review else 0)
                self.assertTrue(all(x==result["visual_intent"] for x in shared))
                parameters=project_optimized_pairs(result,self.targets,self.workflows)
                for i,p in enumerate(parameters):
                    self.assertEqual(p["seed"],17)
                    self.assertEqual(p["width"],1280)
                    self.assertEqual(p["cfg"],self.targets[i]["overrides"]["cfg"])
                    self.assertIn(f"{i}",p["positive_prompt"])


if __name__=="__main__":
    unittest.main()
