"""Current request must supersede stored defaults before downstream authoring."""
import json
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from comfy_orchestrator import core, lmstudio, character_defaults as cd
from comfy_orchestrator.parameters import OrchestratorError
from comfy_orchestrator.jobs import JobCancellationRequested

CONFIG = Path(__file__).resolve().parents[1] / "config.example.json"
SHEET = "white hair, blue eyes, navy police uniform, gold badge"
REQUEST = "白いドレスを着ている"
FILTERED = {"keep_all": False, "retained_defaults": "blue eyes\nwhite hair",
            "omitted_summary": "旧制服と徽章を除外"}
KEEP = {"keep_all": True, "retained_defaults": "", "omitted_summary": ""}
TAGS = {"positive_prompt": "white hair, blue eyes, white dress", "negative_prompt": ""}
NATURAL = {"positive_prompt": "A person with white hair and blue eyes wears a white dress.",
           "negative_prompt": ""}


class CharacterDefaultsTests(unittest.TestCase):
    def test_only_verbatim_unaffected_defaults_survive(self):
        effective, summary = cd.validate(FILTERED, SHEET)
        self.assertEqual(effective, "white hair\nblue eyes")
        self.assertEqual(summary, "旧制服と徽章を除外")
        self.assertEqual(cd.validate(KEEP, SHEET), (SHEET, ""))
        self.assertEqual(cd.validate(dict(FILTERED, retained_defaults=""), SHEET)[0], None)
        partial = dict(FILTERED, retained_defaults="white hair\nblue eyes\npolice uniform\ngold badge")
        self.assertEqual(cd.validate(partial, SHEET)[0],
                         "white hair\nblue eyes\npolice uniform\ngold badge")
        for value in (dict(FILTERED, retained_defaults="white dress"),
                      dict(FILTERED, keep_all=True), dict(FILTERED, keep_all=1),
                      dict(FILTERED, retained_defaults=SHEET), {"keep_all":False}):
            with self.subTest(value=value), self.assertRaises(OrchestratorError):
                cd.validate(value, SHEET)

    def test_scope_and_cancel(self):
        self.assertTrue(cd.applies({"w":{"kind":"t2i"}}, SHEET))
        self.assertTrue(cd.applies({"w":{"kind":"i2i"}}, SHEET))
        self.assertFalse(cd.applies({"w":{"kind":"i2v"}}, SHEET))
        self.assertFalse(cd.applies({"w":{"kind":"t2i"}}, None))
        event=threading.Event()
        event.set()
        with patch.object(cd, "request_validated") as send:
            with self.assertRaises(JobCancellationRequested):
                cd.resolve(None, None, request=REQUEST, traits=SHEET, cancel_event=event)
            send.assert_not_called()

    def test_filtered_defaults_are_not_resurrected_in_any_t2i_stage(self):
        cfg=core.load_config(CONFIG)
        workflows={"wai_t2i_basic":cfg["workflows"]["wai_t2i_basic"]}
        for review in ("standard","review"):
            for selection in (FILTERED, KEEP, dict(FILTERED,retained_defaults="")):
                with self.subTest(review=review,selection=selection):
                    settings=dict(cfg["llm"],model="test",image_prompt_quality=review,
                                  structured_input_format="compact_json",structured_output_format="json")
                    client=lmstudio.LMStudio(settings)
                    purposes=[]
                    expected=cd.validate(selection,SHEET)[0]
                    def send(_settings,route,payload):
                        self.assertEqual(route,"/v1/chat/completions")
                        purpose=payload["response_format"]["json_schema"]["name"]
                        purposes.append(purpose)
                        user=payload["messages"][1]["content"]
                        if purpose==cd.PURPOSE:
                            body=json.loads(user)
                            self.assertEqual(body["stored_character_defaults"],SHEET)
                            self.assertEqual(body["current_user_request"],REQUEST)
                            answer=selection
                        else:
                            if selection is not KEEP:
                                self.assertNotIn("navy police uniform",user)
                                self.assertNotIn("gold badge",user)
                            self.assertIn(REQUEST,user)
                            if purpose=="image_scene_constraints":
                                self.assertEqual(json.loads(user)["approved_character_traits"],expected)
                                answer={"entities":[],"relations":[],"requirements":["white dress"],
                                        "assumptions":[],"exclusions":[],"uncertainties":[]}
                            elif purpose=="comfy_plan":
                                if expected:
                                    self.assertIn(expected,user)
                                answer={"workflow_id":"wai_t2i_basic","parameters":TAGS,
                                        "alternate_prompt":NATURAL}
                            elif purpose=="image_prompt_fidelity_review":
                                self.assertEqual(json.loads(user)["approved_character_traits"],expected)
                                answer={"tags":TAGS,"natural":NATURAL}
                            else:
                                self.fail(purpose)
                        return {"choices":[{"message":{"content":json.dumps(answer)}}]}
                    with patch.object(client,"_ensure_loaded",return_value="instance") as load, \
                            patch.object(client,"unload_selected") as unload, \
                            patch.object(lmstudio,"_request",side_effect=send):
                        result=client.interpret(REQUEST,workflows,None,character_traits=SHEET)
                    load.assert_called_once()
                    unload.assert_called_once()
                    self.assertEqual(purposes.count(cd.PURPOSE),1)
                    self.assertEqual(len(purposes),2 if review=="standard" else 4)
                    self.assertEqual(result["parameters"]["positive_prompt"],TAGS["positive_prompt"])

    def test_no_character_sheet_does_not_add_a_request(self):
        cfg=core.load_config(CONFIG)
        settings=dict(cfg["llm"],model="test",image_prompt_quality="standard",
                      structured_output_format="json")
        workflow="wai_t2i_basic"
        client=lmstudio.LMStudio(settings)
        payload={"workflow_id":workflow,"parameters":TAGS,"alternate_prompt":NATURAL}
        with patch.object(client,"_ensure_loaded",return_value="instance"), \
                patch.object(client,"unload_selected"), \
                patch.object(lmstudio,"_request",return_value={
                    "choices":[{"message":{"content":json.dumps(payload)}}]}) as send:
            client.interpret(REQUEST,{workflow:cfg["workflows"][workflow]},None)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[2]["response_format"]["json_schema"]["name"],"comfy_plan")


if __name__=="__main__":
    unittest.main()
