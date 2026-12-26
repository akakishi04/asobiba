import json
from contextlib import nullcontext
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from PIL import Image

from comfy_orchestrator import core, scene
from comfy_orchestrator.model_profiles import QWEN21_ID, QWEN21_EDIT_ID


class SceneTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.path = self.home / "a.png"
        Image.new("RGB", (32, 32)).save(self.path)
        self.data = {k: k for k in scene.GLOBAL}
        self.data["characters"] = [dict.fromkeys(scene.PERSON, s) for s in ("red", "blue")]

    def test_field_controls(self):
        values = scene.columns(scene.validate(self.data))
        self.assertEqual(values["pose"], "#1 red | #2 blue")
        rows = {k: ("維持", v) for k, v in values.items()}
        rows.update(outfit=("参照", "green"), background=("変更", "room"),
                    style=("自由", "pencil"), effects=("除外", "fog"))
        fields = scene.plan(rows)
        self.assertEqual(fields["outfit"]["value"], "green")
        for k in ("style", "effects", "background"):
            self.assertNotIn("value", fields[k])
        with self.assertRaises(ValueError):
            scene.plan(dict(rows, pose=("参照", "")))
        with self.assertRaises(ValueError):
            scene.validate(dict(self.data, characters=["bad"]))

    def test_cache(self):
        response = {"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps(self.data)}}]}
        with patch.object(scene.torii, "server", return_value=nullcontext((1, "k"))), \
                patch.object(scene.torii, "request", return_value=response) as post:
            for _ in range(2):
                self.assertEqual(scene.observe(self.home, self.path), self.data)
            self.assertEqual(post.call_count, 1)
            scene.observe(self.home, self.path, True, "pose")
            self.assertEqual(post.call_count, 2)
            Image.new("RGB", (32, 32), "red").save(self.path)
            scene.observe(self.home, self.path)
            self.assertEqual(post.call_count, 3)

    def test_direct(self):
        path = Path(__file__).resolve().parents[1] / "config.example.json"
        cfg = dict(core.load_config(path), _direct_qwen=True)
        for workflow in (QWEN21_ID, QWEN21_EDIT_ID, *core.QWEN_IDS):
            with self.subTest(workflow=workflow):
                report = core.execute(cfg, path, "Night.", dry_run=True, selected_workflow=workflow,
                                      image=self.path if workflow == QWEN21_EDIT_ID else None)
                self.assertEqual(report["parameters"]["positive_prompt"], "Night.")

    def test_editor(self):
        import tkinter as tk
        from comfy_orchestrator.scene_ui import SceneWindow
        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("Tk unavailable")
        self.addCleanup(root.destroy)
        result = []
        window = SceneWindow(root, "夜", "", result.append)
        window.rows["background"][0].set("変更")
        window.run = lambda task, finish, label: finish("Night.")
        window.merge()
        window.commit(result.append)
        self.assertEqual(result, ["Night."])
        again = SceneWindow(root, result[0], "", result.append)
        self.assertEqual(again.inputs()[0], "夜")
        self.assertEqual(again.rows["background"][0].get(), "変更")
        again.destroy()
