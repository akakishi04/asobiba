import json
import urllib.error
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

    def test_text_pipeline_and_cache(self):
        from comfy_orchestrator.prompt_cache import PromptCache
        from comfy_orchestrator.single_prompt import SinglePromptDraft
        from comfy_orchestrator.generation_controller import GenerationController
        path = Path(__file__).resolve().parents[1] / "config.example.json"
        cfg = dict(core.load_config(path), _local_qwen_scene=True)
        cfg["llm"]["model"] = "SELECT_IN_GUI"
        cache = PromptCache(self.home / "cache.db")
        def reply(value):
            return {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(value)}}]}
        with patch.object(scene.torii, "server", return_value=nullcontext((1, "key"))) as server, \
                patch.object(scene.qwen_prompt, "request", side_effect=[
                    reply(self.data), reply({"prompt": "Two people at night."})]) as post, \
                patch("urllib.request.urlopen", side_effect=urllib.error.URLError(
                    ConnectionRefusedError(10061, "refused"))) as offline, patch.object(core, "early_preflight"), \
                patch.object(core, "submit_prepared") as submit, \
                patch.object(SinglePromptDraft, "translate") as translate:
            controller = GenerationController(cfg, path, self.home, None, None, prompt_cache=cache)
            draft = SinglePromptDraft.prepare(controller, "夜の二人", QWEN21_ID, {}, cache=object())
            self.addCleanup(draft.close)
            offline.assert_called_once()
            self.assertTrue(offline.call_args.args[0].full_url.endswith("/queue"))
            with self.assertRaises(core.APIConnectionRefused):
                core.execute(cfg, path, "別の指示", selected_workflow=QWEN21_ID)
            self.assertEqual(draft.scene, self.data)
            self.assertEqual(draft.english()["positive_prompt"], "Two people at night.")
            translate.assert_not_called()
            submit.assert_not_called()
            self.assertIsNone(server.call_args.kwargs["projector"])
            body = post.call_args.args[3]
            self.assertEqual(json.loads(body["messages"][1]["content"])["caption"], self.data)
            cached = core.execute(cfg, path, "夜の二人", dry_run=True, selected_workflow=QWEN21_ID,
                                  prompt_cache=cache)
            self.assertEqual(cached["scene"], self.data)
            core.execute(cfg, path, "夜の二人", selected_workflow=QWEN21_ID, prompt_cache=cache)
            self.assertEqual(submit.call_args.args[4]["positive_prompt"], "Two people at night.")
            self.assertEqual(post.call_count, 2)
            server.assert_called_once()

    def test_reference_and_edit_routes_unchanged(self):
        for workflow in (QWEN21_ID, *core.QWEN_IDS):
            self.assertTrue(core.can_plan_qwen_scene(workflow, *([None]*6)))
            for i in range(6):
                args = [None]*6
                args[i] = "reference"
                self.assertFalse(core.can_plan_qwen_scene(workflow, *args))
        self.assertFalse(core.can_plan_qwen_scene(QWEN21_EDIT_ID, *([None]*6)))

    def test_malformed_scene_stops_before_composition(self):
        with patch.object(scene.torii, "server", return_value=nullcontext((1, "key"))), \
                patch.object(scene.qwen_prompt, "structured", return_value=({}, {})), \
                patch.object(scene.qwen_prompt, "generate") as compose:
            with self.assertRaises(core.OrchestratorError):
                scene.from_text("夜", "", lambda _: None, lambda: None)
            compose.assert_not_called()

    def test_gui_buttons_without_lm_studio(self):
        import tkinter as tk
        from comfy_orchestrator import gui
        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("Tk unavailable")
        root.withdraw()
        self.addCleanup(root.destroy)
        cfg = core.load_config(gui.EXAMPLE)
        import shutil
        shutil.copytree(gui.EXAMPLE.parent / "workflows", self.home / "workflows")
        with patch.multiple(gui, ROOT=self.home, CONFIG=self.home / "config.json",
                            OUTPUTS=self.home / "outputs"), \
                patch.object(gui, "bootstrap_config", return_value=cfg), \
                patch.object(gui.Application, "_refresh_generation_models"), \
                patch.object(gui.Application, "_refresh_history"), \
                patch.object(gui.Application, "_refresh_projects"), \
                patch.object(gui, "messagebox") as dialogs:
            app = gui.Application(root)
            app.model.set("")
            app.workflow.set(QWEN21_ID)
            app.prompt.insert("1.0", "雨の港")
            self.assertEqual(app._active_workflow(), QWEN21_ID)
            with patch.object(app, "_launch_generation") as launch, \
                    patch.object(app, "_set_busy"), patch.object(app, "_controller") as create:
                app.generation_view.preview_button.invoke()
                app.generation_view.run_button.invoke()
                dialogs.showerror.assert_not_called()
                dialogs.showwarning.assert_not_called()
                self.assertEqual(launch.call_count, 2)
                self.assertEqual(create.call_count, 2)
                for call in create.call_args_list:
                    self.assertTrue(call.args[0]["_local_qwen_scene"])
                self.assertNotIn("_local_qwen_scene", app.config)

    def test_preview_respects_busy_comfy(self):
        path = Path(__file__).resolve().parents[1] / "config.example.json"
        cfg = dict(core.load_config(path), _local_qwen_scene=True)
        with patch.object(core.ComfyUI, "queue_is_idle", return_value=False), \
                patch.object(scene, "from_text") as infer:
            with self.assertRaisesRegex(core.OrchestratorError, "待機ジョブ"):
                core.execute(cfg, path, "夜", selected_workflow=QWEN21_ID,
                             dry_run=True, release_before_dry_run=True)
            infer.assert_not_called()
