"""Build real Tk widgets where a display is available; no GPU or API access."""
from pathlib import Path
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch

from comfy_orchestrator import gui, core


class ApplicationSmokeTests(unittest.TestCase):
    def test_window_modes_result_publication_and_idle_recovery(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        root.withdraw()
        callback_errors = []
        root.report_callback_exception = lambda *args: callback_errors.append(args)
        try:
            config = core.load_config(gui.EXAMPLE)
            with tempfile.TemporaryDirectory() as folder:
                local = Path(folder)
                with patch.multiple(gui, ROOT=local, CONFIG=local / "config.json",
                                    OUTPUTS=local / "outputs"), \
                        patch.object(gui, "bootstrap_config", return_value=config), \
                        patch.object(gui.Application, "_refresh_generation_models"), \
                        patch.object(gui.Application, "_refresh_history"), \
                        patch.object(gui.Application, "_refresh_projects"):
                    app = gui.Application(root)
                    root.update_idletasks()
                    self.assertEqual(app.image_reasoning.get(), "OFF")
                    self.assertEqual(tuple(app.image_reasoning_box.cget("values")), ("OFF", "ON", "自動"))
                    app.image_reasoning.set("ON")
                    self.assertEqual(app._collect_config()["llm"]["image_reasoning"], "on")
                    app.image_reasoning.set("OFF")
                    self.assertEqual(app.structured_input_format.get(), "JSON（従来）")
                    app.structured_input_format.set("TOON")
                    self.assertEqual(app._collect_config()["llm"]["structured_input_format"], "toon")
                    app.structured_input_format.set("JSON（従来）")
                    self.assertEqual(app.structured_output_format.get(), "JSON（従来）")
                    app.structured_output_format.set("TOON")
                    self.assertEqual(app._collect_config()["llm"]["structured_output_format"], "toon")
                    app.structured_output_format.set("TOON + JSON復旧")
                    self.assertEqual(app._collect_config()["llm"]["structured_output_format"], "toon_recover")
                    self.assertEqual(app._collect_config()["llm"]["structured_input_format"], "json")
                    app.structured_output_format.set("JSON（従来）")
                    self.assertFalse(app.prompt_fidelity_review.get())
                    app.prompt_fidelity_review.set(True)
                    self.assertEqual(app._collect_config()["llm"]["image_prompt_quality"], "review")
                    self.assertEqual(app._collect_config()["llm"]["image_stage_reasoning"],
                                     {"scene": "on", "draft": "off", "review": "off", "retry": "off"})
                    app.image_stage_reasoning["review"].set("ON")
                    self.assertEqual(app._collect_config()["llm"]["image_stage_reasoning"]["review"], "on")
                    app.image_stage_reasoning["review"].set("OFF")
                    app.prompt_fidelity_review.set(False)
                    app.camera_spec = {"elevation":"low"}
                    app._sync_camera_button()
                    self.assertEqual(app._collect_config()["ui"]["camera_spec"], {"elevation":"low"})
                    self.assertIn("設定済", app.camera_button.cget("text"))
                    self.assertIs(app.camera_button, app.generation_view.camera_button)
                    self.assertEqual(app.camera_button.winfo_parent(), app.prompt_title.winfo_parent())
                    app._open_model_comparison()
                    self.assertIsNotNone(app.comparison_window)
                    self.assertEqual(app.comparison_window.camera, {"elevation":"low"})
                    self.assertGreaterEqual(len(app.comparison_window.choices), 2)
                    self.assertEqual(app.comparison_window.prompt_strategy.get(), "共通プロンプト")
                    self.assertIn("モデル別最適化", app.comparison_window.strategy_box.cget("values"))
                    app.comparison_window.prompt_strategy.set("モデル別最適化")
                    app.comparison_window.set_busy(True)
                    self.assertEqual(str(app.comparison_window.strategy_box.cget("state")), "disabled")
                    app.comparison_window.set_busy(False)
                    self.assertEqual(str(app.comparison_window.strategy_box.cget("state")), "readonly")
                    self.assertEqual(str(app.comparison_window.restore_button.cget("state")), "disabled")
                    self.assertEqual(str(app.comparison_window.replay_button.cget("state")), "disabled")
                    # Restore the entire comparison form, not just the preview.
                    from comfy_orchestrator.model_comparison import prepare_targets
                    window = app.comparison_window
                    targets = prepare_targets(config["workflows"], window.choices[:2], (),
                                              width=1280, height=720, seed=987, camera={"azimuth":"right"})
                    group = app.comparison_store.create("restore test", targets, "recommended",
                                                        prompt_strategy="optimized")
                    window.show_manifest(group, active=False)
                    self.assertEqual(str(window.restore_button.cget("state")), "normal")
                    with patch.object(window, "on_restore", return_value=True) as restore:
                        window._restore()
                        restore.assert_called_once()
                    self.assertEqual(window.seed_var.get(), "987")
                    self.assertEqual(window.width_var.get(), "1280")
                    self.assertEqual(window.height_var.get(), "720")
                    self.assertEqual(window.camera, {"azimuth":"right"})
                    self.assertEqual(window.prompt_strategy.get(), "モデル別最適化")
                    self.assertEqual(window.restored_targets, targets)
                    self.assertEqual(len(window.models.curselection()), 2)
                    self.assertIs(window.master, app.tabs)
                    self.assertEqual(app.tabs.select(), str(window))
                    self.assertTrue(app._output_expanded)
                    window.toggle_controls()
                    self.assertFalse(window.controls_visible)
                    window.toggle_controls()
                    self.assertTrue(window.controls_visible)
                    app._close_model_comparison()
                    self.assertIs(app.comparison_window, window)
                    self.assertEqual(app.tabs.select(), str(app.history_panel))
                    self.assertFalse(app._output_expanded)
                    app._open_model_comparison()
                    self.assertIs(app.comparison_window, window)
                    app._close_model_comparison()
                    for mode in ("video", "continuous", "image"):
                        app.generation_mode.set(mode)
                        app._on_generation_mode_choice()
                        root.update_idletasks()
                        self.assertEqual(app.generation_mode.get(), mode)
                    # Real Tk manager: registration is explicit, persistent and routes
                    # an otherwise unknown filename to the selected image adapter.
                    from comfy_orchestrator.model_registry import load_registrations, image_key, PROFILES
                    from comfy_orchestrator.model_profiles import ANIMA_ID
                    custom_file = "custom-weight.safetensors"
                    app.generation_inventory = {"UNETLoader": [custom_file],
                                                "CheckpointLoaderSimple": [core.DEFAULT_SDXL_CHECKPOINT]}
                    app._apply_generation_model_choices()
                    app._open_model_manager()
                    manager = app.model_manager
                    manager.profile.set(PROFILES["anima"].label)
                    manager._change_profile()
                    self.assertEqual(str(manager.save_button.cget("state")), "disabled")
                    manager.filename.set(custom_file)
                    manager.steps.set("25")
                    manager.cfg.set("3.25")
                    manager._sync_file_choice()
                    manager.save_button.invoke()
                    self.assertEqual(load_registrations(app._registry_path)[0].filename, custom_file)
                    key = image_key("anima", custom_file)
                    label = next(label for label, choice in app._image_choices.items() if choice.filename == key)
                    app.workflow_choice.set(label)
                    app._on_workflow_choice()
                    self.assertEqual(app._active_workflow(), ANIMA_ID)
                    self.assertEqual(app.anima_model.get(), key)
                    self.assertEqual((app.steps.get(), app.cfg.get()), ("25", "3.25"))
                    manager.destroy()
                    app.workflow_choice.set("SDXL · " + core.DEFAULT_SDXL_CHECKPOINT)
                    app._on_workflow_choice()
                    self.assertEqual(app._active_workflow(), "wai_t2i_basic")
                    self.assertEqual(app.camera_button.winfo_manager(), "pack")
                    self.assertEqual(str(app.camera_button.cget("state")), "normal")

                    from comfy_orchestrator.h3_model_picker import OPENING, REFERENCE, TEXT_ONLY
                    filename = "10Eros_Max_8stepTurbo_v1.0_hybrid_activation_learned_HQ.safetensors"
                    base = core.h3_hybrid_model_key(filename, reference_only=False)
                    ref = core.h3_hybrid_model_key(filename, reference_only=True)
                    app.generation_inventory = {"UNETLoader": [filename, "s3_ref2va_w4a8.safetensors"]}
                    app.generation_mode.set("video")
                    app.workflow.set(core.H3_I2V_ID)
                    app._on_generation_mode_choice()
                    self.assertEqual(app.camera_button.winfo_manager(), "")
                    app.h3_model.set(core.h3_model_label(ref))
                    app._apply_generation_model_choices()
                    self.assertEqual(app.h3_model_display.get(), "10Eros Max · Learned HQ")
                    self.assertEqual(app.h3_input_mode.get(), TEXT_ONLY)
                    self.assertEqual(str(app.h3_input_mode_box.cget("state")), "disabled")
                    self.assertEqual(app._h3_choices()["h3_model"], ref)
                    self.assertEqual(tuple(app.h3_model_box.cget("values")).count("10Eros Max · Learned HQ"), 1)
                    app.reference_image.set(str(local / "reference.png"))
                    self.assertEqual(app.h3_input_mode.get(), REFERENCE)
                    self.assertEqual(str(app.h3_input_mode_box.cget("state")), "readonly")
                    app.h3_input_mode.set(OPENING)
                    app._on_h3_input_mode_choice()
                    self.assertEqual(app._h3_choices()["h3_model"], base)
                    app.reference_image.set("")
                    self.assertEqual(app.h3_input_mode.get(), TEXT_ONLY)
                    app.generation_mode.set("continuous")
                    app._on_generation_mode_choice()
                    app.generation_mode.set("video")
                    app._on_generation_mode_choice()
                    self.assertEqual(app._h3_choices()["h3_model"], base)
                    self.assertEqual(app.h3_model_display.get(), "10Eros Max · Learned HQ")
                    app.generation_mode.set("image")
                    app._on_generation_mode_choice()
                    app.review.begin(request_text="first", profile="test")
                    app._set_busy("test")
                    self.assertTrue(app.working)
                    self.assertEqual(str(app.run_button.cget("state")), "disabled")
                    output = app.history_store.outputs / "sample.png"
                    image = tk.PhotoImage(master=root, width=4, height=4)
                    image.put("#ffffff", to=(0, 0, 4, 4))
                    image.write(str(output), format="png")
                    result = {"status": "completed", "workflow_id": "wai_t2i_basic",
                              "parameters": {"positive_prompt": "first prompt", "seed": 8}}
                    self.assertTrue(app.event_router.dispatch("done", (result, [output], "history")))
                    self.assertTrue(app.event_router.dispatch("idle", None))
                    self.assertFalse(app.working)
                    self.assertEqual(str(app.run_button.cget("state")), "normal")
                    self.assertEqual(app.result_panel.selected_path(), output)
                    self.assertEqual(app.review.details()["request_text"], "first")
                    app.review.begin(request_text="failed")
                    app._set_busy("second")
                    with patch.object(gui.messagebox, "showerror"):
                        app.event_router.dispatch("error", "test error")
                    app.event_router.dispatch("idle", None)
                    self.assertFalse(app.working)
                    self.assertEqual(app.review.details()["request_text"], "first")
                    self.assertEqual(app.result_panel.selected_path(), output)
                    app.tabs.select(app.history_panel)
                    root.update_idletasks()
                    self.assertFalse(callback_errors, callback_errors)

                    # The library's DB-wide query and metadata changes also use
                    # the same real history widgets.
                    from comfy_orchestrator.history import HistoryQuery
                    entry = app.history_store.record(prompt_id="smoke-history", workflow_id="wai_t2i_basic",
                        kind="t2i", request_text="library test", parameters={"positive_prompt": "tree"},
                        images=[output])
                    app.history_panel.apply_page(app.history_store.query_entries(app.history_panel.query()),
                                                 entry.id)
                    self.assertEqual(app.history_panel.selected_entries()[0].id, entry.id)
                    self.assertEqual(app.history_panel.history_image.path, output)
                    app.history_panel.history_image.set_zoom(2)
                    root.update_idletasks()
                    self.assertEqual(app.history_panel.history_image.scale, 2)
                    app.history_panel.history_image.fit()
                    self.assertTrue(app.history_panel.history_image.fit_mode)
                    app.history_panel.set_history_list_visible(False)
                    self.assertEqual(len(app.history_panel.history_split.panes()), 1)
                    self.assertEqual(app.history_panel.selected_entries()[0].id, entry.id)
                    app.history_panel.set_history_list_visible(True)
                    self.assertEqual(len(app.history_panel.history_split.panes()), 2)
                    group_id = group["id"]
                    children = [app.history_store.record(prompt_id=f"smoke-group-{i}",
                                workflow_id="wai_t2i_basic", kind="t2i", request_text="grouped",
                                parameters={"seed":987}, images=[output],
                                comparison_group_id=group_id, comparison_index=i)
                                for i in range(2)]
                    panel = app.history_panel
                    panel.apply_page(app.history_store.query_entries(panel.query()), entry.id)
                    key = "g:" + group_id
                    self.assertEqual(tuple(panel.history_table.get_children(key)),
                                     tuple(row.id for row in children))
                    self.assertFalse(bool(panel.history_table.item(key, "open")))
                    panel.history_table.selection_set(key)
                    app._history_selection_changed()
                    self.assertEqual(panel.selected_comparison_group(), group_id)
                    self.assertEqual(panel.selected_entries(), [])
                    self.assertEqual(str(panel.history_compare_button.cget("state")), "normal")
                    app._compare_selected_history()
                    self.assertEqual(app.tabs.select(), str(window))
                    self.assertEqual(window.manifest["id"], group_id)
                    app._show_image_comparison(output, output, "A", "B")
                    self.assertEqual(len(window._viewports), 2)
                    self.assertTrue(window._image_mode)
                    window._set_all_zoom(2)
                    root.update_idletasks()
                    self.assertTrue(all(view.scale == 2 for view in window._viewports))
                    window.show_model_mode()
                    self.assertFalse(window._image_mode)
                    self.assertEqual(window.manifest["id"], group_id)
                    app._close_model_comparison()
                    panel.apply_page(app.history_store.query_entries(panel.query()), entry.id)
                    app.history_panel.thumbnail_mode.set(True)
                    app.history_panel._toggle_thumbnails()
                    self.assertEqual(str(app.history_panel.history_table.cget("style")), "HistoryThumb.Treeview")
                    app.history_panel.thumbnail_mode.set(False)
                    app.history_panel._toggle_thumbnails()
                    self.assertEqual(str(app.history_panel.history_table.cget("style")), "Treeview")
                    app.history_store.set_flags([entry.id], favorite=True)
                    app.history_panel.favorite_filter.set(True)
                    page = app.history_store.query_entries(app.history_panel.query())
                    app.history_panel.apply_page(page, entry.id)
                    self.assertEqual(app.history_panel.selected_entries()[0].favorite, True)
                    app.history_store.set_flags([entry.id], archived=True)
                    app.history_panel.apply_page(app.history_store.query_entries(app.history_panel.query()))
                    self.assertEqual(app.history_panel.selected_entries(), [])
                    app.history_panel.archive_filter.set(True)
                    app.history_panel.apply_page(app.history_store.query_entries(app.history_panel.query()), entry.id)
                    self.assertTrue(app.history_panel.selected_entries()[0].archived)
                    self.assertTrue(output.is_file())
                    app.history_panel.favorite_filter.set(False)
                    app.history_panel.archive_filter.set(False)

                    # Transfer changes only explicitly selected fields and never
                    # executes a generation or silently restores the old project.
                    from comfy_orchestrator.material_transfer import Material, Transfer
                    material = Material("test", output.resolve())
                    original_text = app.prompt.get("1.0", "end-1c")
                    app._apply_material_transfer(Transfer(material, "video", None, {}), output)
                    self.assertEqual(app.generation_mode.get(), "video")
                    self.assertEqual(app.reference_image.get(), str(output))
                    self.assertEqual(app.prompt.get("1.0", "end-1c"), original_text)
                    app._apply_material_transfer(Transfer(material, "continuous", "new scene",
                        {"h3_steps": "8", "seed": "77"}), output)
                    self.assertEqual(app.generation_mode.get(), "continuous")
                    self.assertIsNone(app.project_workspace.draft)
                    self.assertEqual(app.prompt.get("1.0", "end-1c"), "new scene")
                    self.assertEqual(app.seed.get(), "77")
                    self.assertEqual(app.tabs.select(), str(app.project_workspace))
                    app.generation_mode.set("image")
                    app._on_generation_mode_choice()
                    root.update_idletasks()
                    self.assertFalse(callback_errors, callback_errors)

                    # Open a real refinement window and run its prepared plan.
                    from comfy_orchestrator.generation_controller import GenerationController
                    from comfy_orchestrator.image_adjust import I2I
                    image_entry = app.history_store.record(
                        prompt_id="adjust-source", workflow_id="wai_t2i_basic", kind="t2i",
                        request_text="tree", parameters={"positive_prompt": "tree", "seed": 19},
                        images=[output])
                    app._open_adjust(image_entry.id)
                    while True:
                        kind, data = app.messages.get(timeout=5)
                        app.event_router.dispatch(kind, data)
                        if kind == "idle":
                            break
                    window = app.adjust_window
                    self.assertIsNotNone(window)
                    self.assertEqual(set(window.model_box.cget("values")), set(app._image_choices))
                    self.assertEqual(str(window.generate_button.cget("state")), "normal")
                    window.editors["positive_prompt"].delete("1.0", "end")
                    window.editors["positive_prompt"].insert("1.0", "green tree")
                    window.numeric["steps"].set("12")
                    derived = app.history_store.outputs / "adjusted.png"
                    image.write(str(derived), format="png")
                    def prepared(controller, request, workflow, params, **kwargs):
                        self.assertEqual(workflow, "wai_t2i_basic")
                        self.assertEqual(params["positive_prompt"], "green tree")
                        self.assertEqual(params["steps"], 12)
                        self.assertEqual(params["seed"], 19)
                        self.assertIsNone(kwargs["image"])
                        return {"status": "completed", "workflow_id": workflow,
                                "parameters": params}, [derived], "adjusted-history"
                    with patch.object(GenerationController, "generate_prepared", prepared):
                        window._act("generate")
                        self.assertTrue(app.working)
                        while True:
                            kind, data = app.messages.get(timeout=5)
                            app.event_router.dispatch(kind, data)
                            if kind == "idle":
                                break
                    self.assertIs(app.adjust_window, window)
                    self.assertEqual(window.selected_result(), derived)
                    self.assertEqual(str(window.generate_button.cget("state")), "normal")
                    self.assertIs(window.camera_button.master, window.workflow_header)
                    self.assertEqual(str(window.camera_button.cget("state")), "normal")

                    # Exercise the camera dialog's actual dispatch into the
                    # image-adjust worker without a live LLM or ComfyUI.
                    def camera_reply(client, instance, system, payload, schema, name, validate, *args, **kwargs):
                        self.assertIn("CAMERA-ONLY CHANGE", system)
                        return validate({"edits": [], "alternate_prompt": {
                            "positive_prompt": "A green tree.", "negative_prompt": "Avoid blur."}})
                    with patch("comfy_orchestrator.image_adjust_ui.choose_camera",
                               return_value={"elevation": "low"}), \
                            patch.object(app.adjust_draft, "_session", side_effect=lambda action: action(None, None)), \
                            patch("comfy_orchestrator.image_prompts.request_validated", side_effect=camera_reply):
                        window.camera_button.invoke()
                        self.assertTrue(app.working)
                        self.assertEqual(str(window.camera_button.cget("state")), "disabled")
                        while True:
                            kind, data = app.messages.get(timeout=5)
                            app.event_router.dispatch(kind, data)
                            if kind == "idle":
                                break
                    self.assertEqual(app.adjust_draft.parameters["camera_spec"], {"elevation": "low"})
                    self.assertIn("from below", app.adjust_draft.parameters["positive_prompt"])
                    self.assertIn("green tree", app.adjust_draft.parameters["positive_prompt"])
                    self.assertIn("設定済", window.camera_button.cget("text"))
                    self.assertEqual(str(window.camera_button.cget("state")), "normal")

                    # Model switching uses the already prepared pair and
                    # runs via the shared worker, never a new image generation.
                    from comfy_orchestrator.model_profiles import QWEN_FAST_ID, WAI_ID
                    lightning = next(c for c in window.model_choices.values() if c.workflow_id == QWEN_FAST_ID)
                    wai = next(c for c in window.model_choices.values()
                               if c.workflow_id == WAI_ID and c.filename == core.DEFAULT_SDXL_CHECKPOINT)
                    for choice in (lightning, wai):
                        window.checkpoint.set(choice.label)
                        window._switch_model()
                        self.assertTrue(app.working)
                        while True:
                            kind, data = app.messages.get(timeout=5)
                            app.event_router.dispatch(kind, data)
                            if kind == "idle":
                                break
                        self.assertEqual(app.adjust_draft.workflow_id, choice.workflow_id)
                        self.assertEqual(window.checkpoint.get(), choice.label)
                        self.assertEqual(app.adjust_draft.parameters["seed"], 19)
                    self.assertIn("from below", app.adjust_draft.parameters["positive_prompt"])
                    window._act("adopt")
                    self.assertEqual(app.adjust_draft.base_image.read_bytes(), derived.read_bytes())
                    self.assertIsNone(app.adjust_draft.assets["image"])
                    with patch.object(gui.messagebox, "askyesno", return_value=True):
                        window.route_var.set("I2I")
                        window._switch_route()
                        self.assertTrue(app.working)
                        while True:
                            kind, data = app.messages.get(timeout=5)
                            app.event_router.dispatch(kind, data)
                            if kind == "idle":
                                break
                    self.assertEqual(app.adjust_draft.workflow_id, I2I)
                    self.assertEqual(app.adjust_draft.assets["image"], app.adjust_draft.base_image)
                    self.assertNotIn("width", window.numeric)
                    self.assertIn("denoise", window.numeric)
                    self.assertEqual(window.camera_button.winfo_manager(), "")
                    self.assertNotIn("camera_spec", app.adjust_draft.parameters)
                    self.assertTrue(all(c.workflow_id == I2I for c in window.model_choices.values()))
                    self.assertTrue(window.strength_row.winfo_manager())
                    window._set_strength(0.75)
                    self.assertEqual(window.numeric["denoise"].get(), "0.75")
                    self.assertTrue(window.vision.get())
                    window.vision.set(False)
                    window.instruction.insert("1.0", "木を青く")
                    def edit_reply(client, instance, system, payload, schema, name, validate, *args, **kwargs):
                        return validate({"tags": {"positive_prompt": "blue tree", "negative_prompt": "blurry"},
                                         "natural": {"positive_prompt": "A blue tree.", "negative_prompt": "Avoid blur."},
                                         "report": {"preserve": [], "change": ["木を青く"], "remove": []}})
                    def edit_prepared(controller, request, workflow, params, **kwargs):
                        self.assertEqual(workflow, I2I)
                        self.assertEqual(kwargs["image"], app.adjust_draft.base_image)
                        self.assertEqual(params["denoise"], 0.75)
                        self.assertEqual(params["positive_prompt"], "blue tree")
                        return {"status": "completed", "workflow_id": workflow,
                                "parameters": params}, [derived], "edited-history"
                    with patch.object(app.adjust_draft, "_session", side_effect=lambda action: action(None, None)), \
                            patch("comfy_orchestrator.image_prompts.request_validated", side_effect=edit_reply), \
                            patch.object(GenerationController, "generate_prepared", edit_prepared):
                        window.run_edit_button.invoke()
                        self.assertTrue(app.working)
                        while True:
                            kind, data = app.messages.get(timeout=5)
                            app.event_router.dispatch(kind, data)
                            if kind == "idle":
                                break
                    self.assertIn("木を青く", window.report_view.get("1.0", "end-1c"))
                    self.assertEqual(window.instruction.get("1.0", "end-1c"), "")
                    self.assertEqual(app.adjust_draft.parameters["positive_prompt"], "blue tree")
                    window._act("undo")
                    self.assertNotEqual(app.adjust_draft.parameters["positive_prompt"], "blue tree")
                    window._act("redo")
                    self.assertEqual(app.adjust_draft.parameters["positive_prompt"], "blue tree")
                    with patch.object(gui.messagebox, "askyesno", return_value=True):
                        window._act("continue")
                    self.assertEqual(app.adjust_draft.assets["image"], app.adjust_draft.base_image)
                    # Native Qwen edit is a third route, with no denoise or
                    # paired T2I prompt. Execute via the same foreground worker.
                    from comfy_orchestrator.model_profiles import QWEN21_EDIT_ID
                    self.assertIn("Qwen編集", window.route_box.cget("values"))
                    with patch.object(gui.messagebox, "askyesno", return_value=True):
                        window.route_var.set("Qwen編集")
                        window._switch_route()
                        while True:
                            kind, data = app.messages.get(timeout=5)
                            app.event_router.dispatch(kind, data)
                            if kind == "idle":
                                break
                    self.assertEqual(app.adjust_draft.workflow_id, QWEN21_EDIT_ID)
                    self.assertEqual(set(window.numeric), {"steps", "cfg", "seed"})
                    self.assertFalse(window.vision.get())
                    self.assertEqual(window.strength_row.winfo_manager(), "")
                    self.assertEqual(str(window.formats_button.cget("state")), "disabled")
                    window.instruction.insert("1.0", "失敗しても保持")
                    window.save_instruction()
                    window.show_prompt_change("edit", consume_instruction=False)
                    self.assertEqual(window.instruction.get("1.0", "end-1c"), "失敗しても保持")
                    self.assertEqual(app.adjust_draft.instruction_store.load(
                        app.adjust_draft.instruction_baseline()), "失敗しても保持")
                    window.clear_instruction()
                    window.instruction.insert("1.0", "背景を夜に")
                    def native_reply(client, instance, system, payload, schema, name, validate, *args, **kwargs):
                        self.assertEqual(name, "image_adjust_native_edit")
                        return validate({"direct_changes": [{"id":"d1", "operation":"modify",
                                         "target_id":"", "anchor_id":"", "new_entity":"", "impact":"local", "description":"背景を夜に",
                                         "instruction":"Change the background to night."}],
                                         "linked_changes":[], "relation_changes":[], "preserve":[],
                                         "uncertainties":[], "negative_prompt":""})
                    def native_prepared(controller, request, workflow, params, **kwargs):
                        self.assertEqual(request, "背景を夜に")
                        self.assertEqual(workflow, QWEN21_EDIT_ID)
                        self.assertEqual(kwargs["image"], app.adjust_draft.base_image)
                        self.assertNotIn("denoise", params)
                        self.assertEqual(params["positive_prompt"], "Edit <image1> as follows. Change the background to night. Keep all other content unchanged.")
                        return {"status": "completed", "workflow_id": workflow, "parameters": params}, [derived], "native-history"
                    with patch.object(app.adjust_draft, "_session", side_effect=lambda action: action(None, None)), \
                            patch("comfy_orchestrator.native_image_edit.request_validated", side_effect=native_reply), \
                            patch.object(GenerationController, "generate_prepared", native_prepared):
                        window.run_edit_button.invoke()
                        self.assertTrue(app.working)
                        while True:
                            kind, data = app.messages.get(timeout=5)
                            app.event_router.dispatch(kind, data)
                            if kind == "idle":
                                break
                    self.assertEqual(window.selected_result(), derived)
                    self.assertIn("背景を夜に", window.report_view.get("1.0", "end-1c"))
                    self.assertIn("編集範囲（実行命令の構成）", window.report_view.get("1.0", "end-1c"))
                    self.assertEqual(window.instruction.get("1.0", "end-1c"), "")
                    window.instruction.insert("1.0", "生成失敗後も保持")
                    with patch.object(app.adjust_draft, "_session", side_effect=lambda action: action(None, None)), \
                            patch("comfy_orchestrator.native_image_edit.request_validated", side_effect=native_reply), \
                            patch.object(GenerationController, "generate_prepared",
                                         side_effect=core.OrchestratorError("生成失敗")), \
                            patch.object(gui.messagebox, "showerror"):
                        window.run_edit_button.invoke()
                        self.assertTrue(app.working)
                        while True:
                            kind, data = app.messages.get(timeout=5)
                            app.event_router.dispatch(kind, data)
                            if kind == "idle":
                                break
                    self.assertEqual(window.instruction.get("1.0", "end-1c"), "生成失敗後も保持")
                    instruction_store = app.adjust_draft.instruction_store
                    instruction_baseline = app.adjust_draft.instruction_baseline()
                    adjust_folder = Path(app.adjust_draft._temporary.name)
                    app._close_adjust()
                    self.assertEqual(instruction_store.load(instruction_baseline), "生成失敗後も保持")
                    self.assertFalse(adjust_folder.exists())
                    self.assertTrue(derived.is_file())
                    self.assertFalse(callback_errors, callback_errors)

                    # Usage is captured at the real transport boundary in a worker,
                    # and the operations panel renders persisted totals without an API.
                    from comfy_orchestrator import lmstudio
                    from comfy_orchestrator.operations_ui import OperationsWindow
                    with patch.object(lmstudio, "_open_json", return_value={
                            "usage": {"prompt_tokens": 123, "completion_tokens": 45}}):
                        app._set_busy("usage test")
                        def measured():
                            lmstudio._request(config["llm"], "/v1/chat/completions", {"model": "test"})
                            return "usage test finished"
                        app._launch_generation(measured, done_event="progress",
                                               usage={"action": "review", "workflow": "wai_t2i_basic"})
                        while True:
                            kind, data = app.messages.get(timeout=5)
                            app.event_router.dispatch(kind, data)
                            if kind == "idle":
                                break
                    usage = app.llm_usage.report()
                    self.assertEqual((usage["total"]["input_tokens"], usage["total"]["output_tokens"]), (123, 45))
                    self.assertIn("IN 123 / OUT 45", app.log.get("1.0", "end"))
                    panel = OperationsWindow(root, local, on_refresh=lambda: None,
                                             on_clear_cache=lambda: None, on_export_usage=lambda: None)
                    try:
                        panel.update_usage(usage)
                        self.assertIn("IN 123 / OUT 45", panel.usage_summary.get())
                        self.assertEqual(len(panel.usage_operations.get_children()), len(usage["operations"]))
                        self.assertTrue(any(row["action"] == "review" and row["calls"] == 1
                                            for row in usage["operations"]))
                        self.assertEqual(len(panel.usage_purposes.get_children()), 1)
                    finally:
                        panel.window.destroy()

                    # The new review modal uses real Tk controls but no service.
                    from comfy_orchestrator.single_prompt import SinglePromptDraft
                    from unittest.mock import Mock
                    temporary = tempfile.TemporaryDirectory()
                    controller = Mock(config=config, cancel_event=app.stop_event)
                    draft = SinglePromptDraft(controller, {
                        "workflow_id": "wai_t2i_basic",
                        "parameters": {"positive_prompt": "tree", "negative_prompt": "", "seed": 9},
                    }, "tree", {}, {"prompt_profile": None, "character_traits": None,
                                     "character_analysis": None, "character_references": ()}, temporary)
                    try:
                        root.deiconify()
                        root.update_idletasks()
                        app._set_busy("review")
                        app.event_router.dispatch("single_prompt_ready", draft)
                        app.event_router.dispatch("idle", None)
                        root.update_idletasks()
                        window = app.single_window
                        self.assertIsNotNone(window)
                        self.assertEqual(window.language.get(), "英語")
                        window.editors["positive_prompt"].delete("1.0", "end")
                        window.editors["positive_prompt"].insert("1.0", "edited tree")
                        window._read()
                        self.assertEqual(draft.parameters["positive_prompt"], "edited tree")
                        app._close_single_prompt()
                        self.assertIsNone(app.single_window)
                        self.assertFalse(Path(temporary.name).exists())
                        self.assertFalse(callback_errors, callback_errors)
                    finally:
                        draft.close()
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
