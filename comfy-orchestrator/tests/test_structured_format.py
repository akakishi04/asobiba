"""Real TOON round trips, request boundary and format-isolated telemetry."""
import csv
import importlib.util
import json
import sqlite3
from contextlib import closing
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from comfy_orchestrator import core, lmstudio, structured_format as sf
from comfy_orchestrator.llm_usage import UsageStore
from comfy_orchestrator.prompt_cache import make_cache_key
from comfy_orchestrator.prompt_inference import request_validated

CONFIG = Path(__file__).resolve().parents[1] / "config.example.json"
HAS_TOON = importlib.util.find_spec("toon_format") is not None
DATA = {"items": [{"id": i, "name": "木, \"緑\"", "enabled": True} for i in range(12)],
        "prompt": "白い髪, blue sky\n次の行: [test]", "empty": [], "null": None}


class StructuredFormatTests(unittest.TestCase):
    def test_legacy_and_compact_preserve_json_value(self):
        legacy = sf.serialize(DATA, {})
        compact = sf.serialize(DATA, {sf.KEY: "compact_json"})
        self.assertEqual(legacy, json.dumps(DATA, ensure_ascii=False))
        self.assertEqual(json.loads(legacy), DATA)
        self.assertEqual(json.loads(compact), DATA)
        self.assertLess(len(compact), len(legacy))
        self.assertEqual(sf.request_metadata({"input": compact}),
                         ("compact_json", len(compact), 1))
        self.assertEqual(sf.request_metadata({"input": str(compact)}), (None, None, None))
        # The metadata is never serialized into the HTTP body.
        self.assertEqual(json.loads(json.dumps({"input": compact}))["input"], str(compact))

    @unittest.skipUnless(HAS_TOON, "optional TOON dependency is not installed")
    def test_real_toon_round_trip_and_mixed_text(self):
        import toon_format
        encoded = sf.encode(DATA, "toon")
        self.assertEqual(toon_format.loads(encoded), DATA)
        self.assertLess(len(encoded), len(sf.encode(DATA, "json")))
        first = sf.serialize(DATA, {sf.KEY: "toon"})
        second = sf.serialize({"n": 1}, {sf.KEY: "toon"})
        mixed = sf.compose("Catalog: " + first + "\nObservations: " + second, first, second)
        self.assertEqual(sf.request_metadata({"messages": [{"role": "user", "content": [
            {"type": "text", "text": mixed}, {"type": "image_url", "image_url": {"url": "secret"}}]}]}),
            ("toon", first.structured_chars + second.structured_chars,
             first.structured_lines + second.structured_lines))

    def test_unavailable_dependency_and_bad_setting(self):
        with patch.object(sf, "import_module", side_effect=ImportError("missing")):
            self.assertEqual(sf.serialize({"a": 1}, {}), '{"a": 1}')
            with self.assertRaisesRegex(core.OrchestratorError, "toon-format"):
                sf.serialize(DATA, {sf.KEY: "toon"})
        with self.assertRaises(core.OrchestratorError):
            sf.selected({sf.KEY: "yaml"})
        self.assertNotEqual(make_cache_key("x", {sf.KEY: "json"}, {}, {}, {}, None),
                            make_cache_key("x", {sf.KEY: "toon"}, {}, {}, {}, None))

    @unittest.skipUnless(HAS_TOON, "optional TOON dependency is not installed")
    def test_comfy_plan_only_changes_structured_input(self):
        config = core.load_config(CONFIG)
        workflows = {"wai_t2i_basic": config["workflows"]["wai_t2i_basic"]}
        answer = {"workflow_id": "wai_t2i_basic",
                  "parameters": {"positive_prompt": "green tree", "negative_prompt": "bad"},
                  "alternate_prompt": {"positive_prompt": "A green tree.", "negative_prompt": "Avoid blur."}}
        payloads = {}
        for mode in sf.LABELS:
            settings = dict(config["llm"], model="test", structured_input_format=mode)
            def fake(_settings, route, payload=None):
                self.assertEqual(route, "/v1/chat/completions")
                payloads[mode] = payload
                return {"choices": [{"message": {"content": json.dumps(answer)}}]}
            with patch.object(lmstudio.LMStudio, "_ensure_loaded", return_value="test"), \
                    patch.object(lmstudio.LMStudio, "unload_selected"), \
                    patch.object(lmstudio, "_request", side_effect=fake):
                self.assertEqual(lmstudio.LMStudio(settings).interpret("木を描く", workflows, None), answer)
        for mode, payload in payloads.items():
            self.assertEqual(sf.request_metadata(payload)[0], mode)
            self.assertIn("User request: 木を描く", payload["messages"][1]["content"])
            self.assertEqual(payload["response_format"], payloads["json"]["response_format"])
            self.assertEqual(payload["temperature"], payloads["json"]["temperature"])
            self.assertEqual(payload["messages"][0]["content"], payloads["json"]["messages"][0]["content"])
        self.assertIn("BEGIN TOON DATA", payloads["toon"]["messages"][1]["content"])

    def test_usage_tracks_format_retries_validation_and_actual_tokens(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "usage.sqlite3"
            store = UsageStore(db)
            # Exercise an old request table created before the new columns.
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("""CREATE TABLE llm_requests (
                    request_id TEXT PRIMARY KEY, operation_id TEXT NOT NULL,
                    requested_at TEXT NOT NULL, provider TEXT NOT NULL, route TEXT NOT NULL,
                    purpose TEXT NOT NULL, model TEXT NOT NULL, vision INTEGER NOT NULL,
                    request_status TEXT NOT NULL, seconds REAL, input_tokens INTEGER,
                    output_tokens INTEGER, reasoning_tokens INTEGER, cached_input_tokens INTEGER)""")
            settings = {"base_url": "http://127.0.0.1:1234", "model": "test"}
            client = SimpleNamespace(settings=settings)
            def response(value, count):
                return {"choices": [{"message": {"content": json.dumps(value)}}],
                        "usage": {"prompt_tokens": count, "completion_tokens": 12}}
            def validate(value):
                if not value.get("ok"):
                    raise core.OrchestratorError("invalid")
                return value
            def run(mode):
                body = sf.serialize({"text": "private prompt"}, {sf.KEY: mode})
                return store.run(lambda: request_validated(client, "test", "system", body,
                    {"type": "object"}, "test_format", validate, direct_answer=True), action="review")
            with patch.object(lmstudio, "_open_json", side_effect=[
                    response({"ok": False}, 100), response({"ok": True}, 140), response({"ok": True}, 90)]):
                self.assertEqual(run("json"), {"ok": True})
                self.assertEqual(run("compact_json"), {"ok": True})
            report = store.report()
            rows = {row["structured_input_format"]: row for row in report["purposes"]}
            self.assertEqual(rows["json"]["input_tokens"], 240)
            self.assertEqual(rows["json"]["retries"], 1)
            self.assertEqual(rows["json"]["invalid_outputs"], 1)
            self.assertEqual(rows["compact_json"]["input_tokens"], 90)
            self.assertEqual(rows["compact_json"]["validated_outputs"], 1)
            path = store.export_csv(Path(directory) / "usage.csv")
            with path.open(encoding="utf-8-sig", newline="") as stream:
                exported = list(csv.DictReader(stream))
            self.assertEqual({(r["structured_input_format"], r["validation_attempt"], r["validation_status"])
                              for r in exported}, {("json", "1", "invalid"), ("json", "2", "valid"),
                                                    ("compact_json", "1", "valid")})
            self.assertNotIn("private prompt", str(exported))
