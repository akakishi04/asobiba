"""Stage reasoning preferences, native capability negotiation and telemetry."""
import csv
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from comfy_orchestrator import lmstudio, reasoning_policy as rp
from comfy_orchestrator.parameters import OrchestratorError
from comfy_orchestrator.prompt_inference import request_validated
from comfy_orchestrator.llm_usage import UsageStore


SCHEMA = {"type": "object", "properties": {"text": {"type": "string"}},
          "required": ["text"], "additionalProperties": False}
SETTINGS = {"base_url": "http://127.0.0.1:1234", "model": "test",
            "image_reasoning": "on"}


def native(text, reasoning=0):
    return {"output": [{"type": "message", "content": text}],
            "stats": {"input_tokens": 100, "total_output_tokens": 20 + reasoning,
                      "reasoning_output_tokens": reasoning}}


def compatible(text):
    return {"choices": [{"message": {"content": text}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20}}


class ReasoningPolicyTests(unittest.TestCase):
    def test_defaults_inheritance_and_scope(self):
        self.assertEqual(rp.normalize(), {"scene":"on","draft":"off","review":"off","retry":"off"})
        for stage, expected in rp.DEFAULTS.items():
            self.assertEqual(rp.preference(SETTINGS, "scene" if stage == "retry" else stage,
                                          1 if stage == "retry" else 0), expected)
        settings = {**SETTINGS, rp.KEY: {"draft":"inherit", "review":"auto", "retry":"inherit"}}
        self.assertEqual(rp.preference(settings, "draft"), "on")
        self.assertEqual(rp.preference(settings, "review"), "auto")
        self.assertEqual(rp.preference(settings, "review", 1), "on")
        self.assertEqual(rp.preference(settings, None), "on")
        for value in ({"draft":"high"}, {"video":"off"}, [], {"scene":False}):
            with self.subTest(value=value), self.assertRaises(OrchestratorError):
                rp.normalize(value)

    def test_retry_switches_reasoning_and_records_actual_control(self):
        client = SimpleNamespace(settings=SETTINGS, _reasoning_options=("on","off"))
        with tempfile.TemporaryDirectory() as directory:
            store = UsageStore(Path(directory) / "usage.sqlite3")
            with patch.object(lmstudio, "_open_json", side_effect=[
                    native("bad-json", reasoning=400), native('{"text":"ok"}')]) as send:
                result = store.run(lambda: request_validated(
                    client, "i", "s", "u", SCHEMA, "image_scene_constraints",
                    lambda obj: obj, direct_answer=True, reasoning_stage="scene"),
                    action="image_compare")
            self.assertEqual(result, {"text":"ok"})
            # Inspect actual payload through the usage CSV, not estimated tokens.
            path = store.export_csv(Path(directory) / "export.csv")
            with path.open(encoding="utf-8-sig", newline="") as stream:
                rows = sorted(csv.DictReader(stream), key=lambda r:int(r["validation_attempt"]))
            self.assertEqual([r["reasoning_stage"] for r in rows], ["scene", "retry"])
            self.assertEqual([r["reasoning_requested"] for r in rows], ["on", "off"])
            self.assertEqual([r["reasoning_control"] for r in rows], ["on", "off"])
            self.assertEqual([r["reasoning_tokens"] for r in rows], ["400", "0"])
            self.assertEqual([r["validation_status"] for r in rows], ["invalid", "valid"])
            self.assertEqual(send.call_count, 2)
            self.assertEqual(len(store.report()["purposes"]), 2)

    def test_unsupported_off_switches_route_without_false_claim(self):
        client = SimpleNamespace(settings=SETTINGS, _reasoning_options=("on",))
        progress = []
        with patch.object(lmstudio, "_request", side_effect=[
                native("invalid"), compatible('{"text":"ok"}')]) as send:
            result = request_validated(client, "i", "s", "u", SCHEMA, "test",
                                       lambda v:v, progress.append, direct_answer=True,
                                       reasoning_stage="scene")
        self.assertEqual(result, {"text":"ok"})
        calls = send.call_args_list
        self.assertEqual([c.args[1] for c in calls], ["/api/v1/chat", "/v1/chat/completions"])
        self.assertEqual(calls[0].args[2]["reasoning"], "on")
        self.assertNotIn("reasoning", calls[1].args[2])
        self.assertIn("response_format", calls[1].args[2])
        self.assertTrue(any("OFF指定非対応" in line for line in progress))

    def test_nonstaged_image_and_translation_keep_existing_behavior(self):
        client = SimpleNamespace(settings={**SETTINGS, rp.KEY:{"scene":"off","draft":"off"}},
                                 _reasoning_options=("on","off"))
        with patch.object(lmstudio, "_request", return_value=native('{"text":"ok"}')) as send:
            request_validated(client, "i", "s", "u", SCHEMA, "adjust",
                              lambda v:v, direct_answer=True)
            self.assertEqual(send.call_args.args[2]["reasoning"], "on")
            request_validated(client, "i", "s", "u", SCHEMA, "translate",
                              lambda v:v, direct_answer=True, reasoning_stage="scene",
                              translation_chars=10)
            self.assertEqual(send.call_args.args[2]["reasoning"], "off")

    def test_on_uses_advertised_effort_and_auto_omits_control(self):
        client = SimpleNamespace(settings={**SETTINGS, rp.KEY:{"draft":"auto"}},
                                 _reasoning_options=("off","low","medium","high"),
                                 _reasoning_default="high")
        with patch.object(lmstudio, "_request", side_effect=[
                native('{"text":"ok"}'), compatible('{"text":"ok"}')]) as send:
            request_validated(client, "i", "s", "u", SCHEMA, "test",
                              lambda v:v, direct_answer=True, reasoning_stage="scene")
            self.assertEqual(send.call_args.args[2]["reasoning"], "high")
            request_validated(client, "i", "s", "u", SCHEMA, "test",
                              lambda v:v, direct_answer=True, reasoning_stage="draft")
            self.assertEqual(send.call_args.args[1], "/v1/chat/completions")
            self.assertNotIn("reasoning", send.call_args.args[2])


if __name__ == "__main__":
    unittest.main()
