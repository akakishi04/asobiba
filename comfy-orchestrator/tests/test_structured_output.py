"""Strict optional TOON output on both LM Studio routes and legacy callers."""
import csv
import importlib.util
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from comfy_orchestrator import core, lmstudio, structured_format as sf, structured_output as so
from comfy_orchestrator.jobs import JobCancellationRequested
from comfy_orchestrator.llm_usage import UsageStore
from comfy_orchestrator.prompt_cache import make_cache_key
from comfy_orchestrator.prompt_inference import request_validated, request_compatible, structured_payload

HAS_DEPS = all(importlib.util.find_spec(name) is not None for name in ("toon_format", "jsonschema"))
CONFIG = Path(__file__).resolve().parents[1] / "config.example.json"
SCHEMA = {"type": "object", "properties": {
    "text": {"type": "string", "minLength": 1},
    "items": {"type": "array", "minItems": 2, "maxItems": 2,
              "items": {"type": "object", "properties": {
                  "id": {"type": "integer"}, "label": {"type": "string"}},
                  "required": ["id", "label"], "additionalProperties": False}}},
    "required": ["text", "items"], "additionalProperties": False}
DATA = {"text": '白髪, "blue eyes"\nline 2: [a]', "items": [{"id": 1, "label": "true"},
                                                          {"id": 2, "label": "日本語"}]}
SETTINGS = {"base_url": "http://127.0.0.1:1234", "model": "test", so.KEY: "toon"}


def answer(text, **extra):
    return {"choices": [{"message": {"content": text}, **extra}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20}}


class StructuredOutputConfigTests(unittest.TestCase):
    def test_output_default_independent_of_input_and_cache(self):
        self.assertEqual(so.selected({sf.KEY: "toon"}), "json")
        self.assertEqual(so.selected({so.KEY: "toon"}), "toon")
        self.assertEqual(so.selected({so.KEY: "toon_recover"}), "toon_recover")
        self.assertEqual(so.wire_format({so.KEY: "toon_recover"}), "toon")
        self.assertEqual(sf.selected({so.KEY: "toon"}), "json")
        with self.assertRaises(core.OrchestratorError):
            so.selected({so.KEY: "compact_json"})
        self.assertNotEqual(make_cache_key("x", {so.KEY: "json"}, {}, {}, {}, None),
                            make_cache_key("x", {so.KEY: "toon"}, {}, {}, {}, None))


@unittest.skipUnless(HAS_DEPS, "optional TOON output dependencies not installed")
class StructuredOutputTests(unittest.TestCase):
    def test_strict_decoder_and_schema(self):
        prepared = so.prepare(SCHEMA)
        text = sf.encode(DATA, "toon")
        self.assertEqual(so.decode(text, prepared), DATA)
        self.assertEqual(so.decode(chr(96)*3+"toon\n"+text+"\n"+chr(96)*3, prepared), DATA)
        for invalid in (json.dumps(DATA), "items[2]: one", "x: one\nx: two",
                        "items[2]{id,label}:\n  1,a"):
            with self.subTest(invalid=invalid), self.assertRaises(so.DecodeError):
                so.decode(invalid, prepared)
        for invalid in ({"text":"ok"}, dict(DATA, extra=3),
                        dict(DATA, items=[{"id":"1","label":"x"},{"id":2,"label":"y"}]),
                        dict(DATA, text="")):
            with self.subTest(invalid=invalid), self.assertRaises(so.SchemaError):
                so.decode(sf.encode(invalid, "toon"), prepared)

    def test_compatible_native_and_independent_input(self):
        for native in (False, True):
            for mode in ("json", "compact_json", "toon"):
                with self.subTest(native=native, mode=mode):
                    client = SimpleNamespace(settings=dict(SETTINGS, structured_input_format=mode,
                                                            image_reasoning="off"),
                                             _reasoning_options=("off",) if native else ())
                    body = sf.serialize(DATA, client.settings)
                    raw = sf.encode(DATA, "toon")
                    reply = ({"output": [{"type":"reasoning","content":"not an answer"},
                                         {"type":"message","content":raw}],
                              "stats":{"input_tokens":100,"total_output_tokens":20}} if native else answer(raw))
                    with patch.object(lmstudio, "_request", return_value=reply) as send:
                        result = request_validated(client, "instance", "Return JSON.", body, SCHEMA,
                                                   "test_toon", lambda v: v, direct_answer=True)
                    self.assertEqual(result, DATA)
                    _, route, payload = send.call_args.args
                    self.assertNotIn("response_format", payload)
                    self.assertNotIn("max_tokens", payload)
                    self.assertEqual(route, "/api/v1/chat" if native else "/v1/chat/completions")
                    sys = payload["system_prompt"] if native else payload["messages"][0]["content"]
                    self.assertIn("FINAL OUTPUT FORMAT OVERRIDE", sys)
                    self.assertIn("NOT JSON", sys)
                    self.assertEqual(payload["input"] if native else payload["messages"][1]["content"], body)
                    self.assertEqual(sf.request_metadata(payload)[0], mode)

    def test_repair_once_and_no_json_fallback(self):
        client = SimpleNamespace(settings=SETTINGS)
        valid = sf.encode(DATA, "toon")
        with patch.object(lmstudio, "_request", side_effect=[answer(json.dumps(DATA)), answer(valid)]) as send:
            result = request_validated(client, "i", "system", "request", SCHEMA, "test", lambda v: v)
        self.assertEqual(result, DATA)
        self.assertEqual(send.call_count, 2)
        self.assertIn("complete TOON again", send.call_args.args[2]["messages"][0]["content"])
        for raw in ("items[3]: a,b", sf.encode({"text":"missing items"}, "toon")):
            with patch.object(lmstudio, "_request", return_value=answer(raw)) as send:
                with self.assertRaises(core.OrchestratorError):
                    request_validated(client, "i", "system", "request", SCHEMA, "test", lambda v:v)
                self.assertEqual(send.call_count, 2)
        for response in (answer(""), answer("text: a", finish_reason="length")):
            with patch.object(lmstudio, "_request", return_value=response) as send:
                with self.assertRaises(core.OrchestratorError):
                    request_validated(client, "i", "system", "request", SCHEMA, "test", lambda v:v)
                send.assert_called_once()

    def test_array_examples_and_header_only_retry(self):
        from comfy_orchestrator import scene_constraints
        policy = so.policy(scene_constraints.schema())
        self.assertIn("entities[2]{id,kind,description}:", policy)
        self.assertIn("relations[2]{from,to,kind,detail,basis}:", policy)
        self.assertIn("requirements[2]:", policy)
        self.assertIn("not a maximum", policy)
        client = SimpleNamespace(settings=SETTINGS)
        with patch.object(lmstudio, "_request", side_effect=[
                answer("items[4]:"), answer(sf.encode(DATA, "toon"))]) as send:
            result = request_validated(client, "i", "system", "request", SCHEMA, "array_test", lambda v: v)
        self.assertEqual(result, DATA)
        self.assertEqual(send.call_count, 2)
        retry = send.call_args.args[2]["messages"][0]["content"]
        self.assertIn("Declared length 4 but found 0", retry)
        self.assertIn("exactly N indented data rows", retry)
        self.assertIn("items[2]{id,label}:", retry)

    def test_recovery_mode_uses_json_only_after_two_toon_format_failures(self):
        settings = dict(SETTINGS, structured_output_format="toon_recover")
        client = SimpleNamespace(settings=settings)
        body = sf.serialize({"request":"blue cup"}, {sf.KEY:"compact_json"})
        messages = []
        with patch.object(lmstudio, "_request", side_effect=[
                answer("items[4]:"), answer("items[4]:"), answer(json.dumps(DATA))]) as send:
            result = request_validated(client, "i", "system", body, SCHEMA, "array_test",
                                       lambda v: v, progress=messages.append)
        self.assertEqual(result, DATA)
        self.assertEqual(send.call_count, 3)
        for call in send.call_args_list[:2]:
            self.assertNotIn("response_format", call.args[2])
            self.assertIn("FINAL OUTPUT FORMAT OVERRIDE", call.args[2]["messages"][0]["content"])
        recovered = send.call_args.args[2]
        self.assertEqual(recovered["response_format"]["json_schema"]["schema"], SCHEMA)
        self.assertIn("JSON RECOVERY", recovered["messages"][0]["content"])
        self.assertNotIn("FINAL OUTPUT FORMAT OVERRIDE", recovered["messages"][0]["content"])
        self.assertEqual(recovered["messages"][1]["content"], body)
        self.assertEqual(client.settings[so.KEY], "toon_recover")
        self.assertTrue(any("JSONで復旧しました" in line for line in messages))

    def test_recovery_does_not_bypass_schema_or_domain_or_transport_failures(self):
        settings = dict(SETTINGS, structured_output_format="toon_recover")
        client = SimpleNamespace(settings=settings)
        with patch.object(lmstudio, "_request", side_effect=[
                answer("items[4]:"), answer("items[4]:"), answer('{"text":"missing items"}')]) as send:
            with self.assertRaisesRegex(so.SchemaError, "JSON復旧も失敗"):
                request_validated(client, "i", "s", "u", SCHEMA, "test", lambda v:v)
            self.assertEqual(send.call_count, 3)

        def reject(value):
            raise core.OrchestratorError("invalid domain value")
        with patch.object(lmstudio, "_request", return_value=answer(sf.encode(DATA,"toon"))) as send:
            with self.assertRaisesRegex(core.OrchestratorError, "invalid domain value"):
                request_validated(client, "i", "s", "u", SCHEMA, "test", reject)
            self.assertEqual(send.call_count, 2)
        for response in (answer(""), answer("items[4]:", finish_reason="length"),
                         core.OrchestratorError("connection failed")):
            with patch.object(lmstudio, "_request", side_effect=[response]) as send:
                with self.assertRaises(core.OrchestratorError):
                    request_validated(client, "i", "s", "u", SCHEMA, "test", lambda v:v)
                send.assert_called_once()

    def test_native_recovery_keeps_reasoning_route_and_validates_json(self):
        client = SimpleNamespace(settings=dict(SETTINGS, structured_output_format="toon_recover",
                                                image_reasoning="off"), _reasoning_options=("off",))
        def native(text):
            return {"output":[{"type":"message","content":text}]}
        with patch.object(lmstudio, "_request", side_effect=[
                native("items[4]:"), native("items[4]:"), native(json.dumps(DATA))]) as send:
            result = request_validated(client, "i", "s", "u", SCHEMA, "test",
                                       lambda v:v, direct_answer=True)
        self.assertEqual(result, DATA)
        for call in send.call_args_list:
            self.assertEqual(call.args[1], "/api/v1/chat")
            self.assertEqual(call.args[2]["reasoning"], "off")
        self.assertIn("Required JSON schema", send.call_args.args[2]["system_prompt"])
        self.assertNotIn("FINAL OUTPUT FORMAT OVERRIDE", send.call_args.args[2]["system_prompt"])

    def test_recovery_records_actual_wire_format_and_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UsageStore(Path(directory)/"usage.sqlite3")
            settings = dict(SETTINGS, structured_output_format="toon_recover")
            body = sf.serialize({"text":"private"}, {sf.KEY:"compact_json"})
            payload = structured_payload("i", [{"role":"system","content":"s"},
                                              {"role":"user","content":body}],
                                         "recovery_test", SCHEMA)
            with patch.object(lmstudio, "_open_json", side_effect=[
                    answer("items[4]:"), answer("items[4]:"), answer(json.dumps(DATA))]):
                result = store.run(lambda: request_compatible(settings,payload,"test",send=lmstudio._request),
                                   action="review")
            self.assertEqual(result, DATA)
            path = store.export_csv(Path(directory)/"usage.csv")
            with path.open(encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.DictReader(stream))
            rows.sort(key=lambda row: int(row["validation_attempt"]))
            self.assertEqual([r["structured_output_format"] for r in rows], ["toon","toon","json"])
            self.assertEqual([r["validation_status"] for r in rows], ["invalid","invalid","valid"])
            self.assertEqual([r["validation_error_kind"] for r in rows], ["decode","decode",""])
            self.assertTrue(all(r["purpose"] == "recovery_test" for r in rows))
            self.assertNotIn("private", str(rows))

    def test_cancel_and_missing_dependency_do_not_send(self):
        event = threading.Event()
        event.set()
        client = SimpleNamespace(settings=SETTINGS)
        with patch.object(lmstudio, "_request") as send:
            with self.assertRaises(JobCancellationRequested):
                request_validated(client, "i", "s", "u", SCHEMA, "test", lambda v:v, cancel_event=event)
            with patch.object(so, "import_module", side_effect=ImportError("missing")):
                with self.assertRaisesRegex(core.OrchestratorError, "jsonschema"):
                    request_validated(client, "i", "s", "u", SCHEMA, "test", lambda v:v)
            send.assert_not_called()

    def test_compatible_visual_preserves_image_temperature_and_validates(self):
        image = {"type":"image_url","image_url":{"url":"data:image/png;base64,abc"}}
        content = [{"type":"text","text":"observe"},image]
        payload = structured_payload("i", [{"role":"system","content":"system"},
                                          {"role":"user","content":content}],
                                     "visual", SCHEMA, temperature=0)
        with patch.object(lmstudio, "_request", return_value=answer(sf.encode(DATA, "toon"))) as send:
            got = request_compatible(SETTINGS, payload, "visual", send=lmstudio._request,
                                     validator=lambda v: v["text"])
        self.assertEqual(got, DATA["text"])
        self.assertEqual(send.call_args.args[2]["messages"][1]["content"], content)
        self.assertEqual(send.call_args.args[2]["temperature"], 0)
        self.assertNotIn("response_format", send.call_args.args[2])
        self.assertIn("response_format", payload)

    def test_normal_image_plan_and_review_toon(self):
        cfg = core.load_config(CONFIG)
        workflow = "wai_t2i_basic"
        workflows = {workflow:cfg["workflows"][workflow]}
        tags = {"positive_prompt":"blue cup, table", "negative_prompt":"blurry"}
        natural = {"positive_prompt":"A blue cup on a table.", "negative_prompt":"blur"}
        first = {"workflow_id":workflow,"parameters":tags,"alternate_prompt":natural}
        review = {"tags":tags,"natural":natural}
        for quality in ("standard", "review"):
            with self.subTest(quality=quality):
                client = lmstudio.LMStudio(dict(cfg["llm"], **SETTINGS, image_prompt_quality=quality,
                                               structured_input_format="toon"))
                replies = [answer(sf.encode(first,"toon"))]
                if quality == "review":
                    scene = {"entities": [{"id":"cup1","kind":"object","description":"blue cup"}],
                             "relations": [], "requirements":["blue cup"], "assumptions":[],
                             "exclusions":[], "uncertainties":[]}
                    replies.insert(0, answer(sf.encode(scene,"toon")))
                    replies.append(answer(sf.encode(review,"toon")))
                with patch.object(client, "_ensure_loaded", return_value="i"), \
                        patch.object(client, "unload_selected"), \
                        patch.object(lmstudio, "_request", side_effect=replies) as send:
                    got = client.interpret("青いカップ", workflows, None)
                self.assertEqual(got["parameters"], tags)
                self.assertEqual(got["alternate_prompt"], natural)
                self.assertEqual(send.call_count, 1 if quality == "standard" else 3)
                self.assertTrue(all("response_format" not in call.args[2] for call in send.call_args_list))

    def test_usage_reports_output_and_decode_vs_schema(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UsageStore(Path(directory)/"usage.sqlite3")
            client = SimpleNamespace(settings=SETTINGS)
            valid = sf.encode(DATA,"toon")
            def run():
                return request_validated(client,"i","s",sf.serialize(DATA,{sf.KEY:"compact_json"}),
                                         SCHEMA,"toon_test",lambda v:v)
            with patch.object(lmstudio, "_open_json", side_effect=[
                    answer("items[2]: a"),answer(valid),
                    answer("text: ok"),answer(valid)]):
                store.run(run,action="review")
                store.run(run,action="review")
            row, = store.report()["purposes"]
            self.assertEqual(row["structured_output_format"],"toon")
            self.assertEqual(row["structured_input_format"],"compact_json")
            self.assertEqual(row["purpose"],"toon_test")
            self.assertEqual((row["calls"],row["retries"],row["decode_errors"],row["schema_errors"]),(4,2,1,1))
            path = store.export_csv(Path(directory)/"usage.csv")
            with path.open(encoding="utf-8-sig",newline="") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual({r["validation_error_kind"] for r in rows},{"","decode","schema"})
            self.assertTrue(all(r["structured_output_format"]=="toon" for r in rows))
