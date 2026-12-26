from contextlib import contextmanager
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from comfy_orchestrator import qwen_prompt as q


class PromptTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        (self.home / "bin").mkdir()
        (self.home / "bin/llama-server.exe").touch()
        (self.home / q.MODEL).touch()
        self.args = ["--home", tmp.name, "--instruction", "背景を夜に"]
        self.obs = {"General": "one person", "characters": ["red eyes", "leaning"],
                    "image_effects": ""}

    def test_saved(self):
        src = self.home / "caption.json"
        src.write_text(json.dumps({"caption": self.obs}))
        choice = {"finish_reason": "stop", "message": {"content": '{"prompt":"A night scene."}'}}
        with patch.object(q, "server") as start, patch.object(q, "request") as post:
            start.return_value.__enter__.return_value = (1, "key")
            post.return_value = {"choices": [choice]}
            q.main(self.args + ["--caption", str(src), "--mode", "edit"])
            self.assertIsNone(start.call_args.kwargs["projector"])
            data = json.loads(post.call_args.args[3]["messages"][1]["content"])
            self.assertEqual(data, dict(mode="edit", instruction="背景を夜に", caption=self.obs))
        report = json.loads(next(self.home.glob("prompt-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(report["prompt"], "A night scene.")

    def test_sequential(self):
        events = []

        @contextmanager
        def launch(*args, **kwargs):
            name = kwargs.get("model", "vision")
            events.append(name)
            yield 1, "key"
            events.append("stop")

        with patch.object(q, "server", launch), patch.object(q, "image_url"), \
                patch.object(q, "caption", return_value=(self.obs, {}, {})), \
                patch.object(q, "generate", return_value=("Night.", {})) as gen:
            q.main(self.args + ["--image", "test.webp"])
            self.assertEqual(gen.call_args.args[3], self.obs)
        self.assertEqual(events, ["vision", "stop", q.MODEL, "stop"])

    def test_truncated(self):
        with patch.object(q, "request", return_value={"choices": [{"finish_reason": "length"}]}):
            with self.assertRaises(ValueError):
                q.generate((1, "key"), "generate", "夜", None, 10)

    def test_download(self):
        entry = {"rfilename": "gguf/" + q.MODEL, "lfs": {"sha256": "a"*64}}
        info = {"sha": "b"*40, "siblings": [entry]}
        with patch.object(q, "metadata", return_value=info), patch.object(q, "download") as fetch:
            q.setup(self.home)
            fetch.assert_called_once_with("https://huggingface.co/" + q.REPO + "/resolve/"
                                          + info["sha"] + "/" + entry["rfilename"],
                                          self.home / q.MODEL, "a"*64)
