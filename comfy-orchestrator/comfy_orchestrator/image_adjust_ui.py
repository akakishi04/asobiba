"""Modeless image refinement workspace; generation shares the application's worker."""
from __future__ import annotations

from pathlib import Path
import tkinter as tk
from tkinter import ttk, scrolledtext, messagebox, simpledialog

from .comparison import ComparisonWindow, Image, ImageOps, ImageTk
from .generation_form import WORKFLOW_NAMES
from .ime_font import install_native_ime_font
from .parameters import OrchestratorError
from .single_prompt import LABELS
from . import image_prompts, camera_spec, image_loras, native_image_edit
from .camera_ui import choose_camera
from .prompt_viewer import show_image_prompt_formats
from .prompt_inference import IMAGE_REASONING_LABELS
from .image_adjust import adjustment_model_choices, model_selection_filename
from .adjustment_planner import STRENGTH_PRESETS, report_text
from .model_profiles import WAI_ID, QWEN21_ID
from .workflow_registry import DEFAULT_SDXL_CHECKPOINT, sdxl_checkpoint_kind

ROUTE_LABELS = {"t2i": "T2I", "i2i": "I2I", "native": "Qwen編集", "original": "元の方式"}
ROUTE_KEYS = {value: key for key, value in ROUTE_LABELS.items()}

FIELD_LABELS = {"width": "幅", "height": "高さ", "steps": "Steps", "cfg": "CFG",
                "denoise": "Denoise", "control_strength": "ポーズ強度", "seed": "Seed"}


class ImageAdjustWindow(tk.Toplevel):
    def __init__(self, parent, draft, cache, models, *, on_action, on_close, on_cancel, status,
                 registrations=(), reasoning_variable=None, choose_loras=None):
        super().__init__(parent)
        self.title("画像調整 | Asobiba")
        self.geometry("1260x760")
        self.minsize(880, 560)
        self.draft, self.cache = draft, cache
        self.status = status
        self.models = tuple(models)
        self.registrations = tuple(registrations)
        self.on_action, self.on_close = on_action, on_close
        self.choose_loras = choose_loras
        self.busy = False
        self.own_task = False
        self.editors, self.numeric, self.numeric_widgets = {}, {}, {}
        self.photos = {}
        self.prompt_labels = {}
        self.language = tk.StringVar(master=self, value="英語")
        self._display_language = "英語"
        self.baseline = {}
        self.fixed_seed = tk.BooleanVar(master=self, value=True)
        self.checkpoint = tk.StringVar(master=self)
        self.workflow_label = tk.StringVar(master=self)
        self.input_label = tk.StringVar(master=self)
        self.base_title = tk.StringVar(master=self)
        self.result_title = tk.StringVar(master=self, value="調整結果")
        self.result_index = tk.StringVar(master=self)
        self.result_settings = tk.StringVar(master=self, value="")
        self.route_var = tk.StringVar(master=self)
        self.vision = tk.BooleanVar(master=self, value=draft.adjustment_route != "native")
        self.strength = tk.DoubleVar(master=self, value=0.53)
        self.strength_label = tk.StringVar(master=self)
        self._syncing_strength = False

        outer = ttk.Frame(self, padding=10)
        outer.pack(fill="both", expand=True)
        footer = ttk.Frame(outer)
        footer.pack(side="bottom", fill="x", pady=(8, 0))
        ttk.Label(footer, textvariable=status, wraplength=520).pack(side="left", fill="x", expand=True)
        self.close_button = ttk.Button(footer, text="閉じる", command=self._close)
        self.close_button.pack(side="right")
        self.generate_button = ttk.Button(footer, text="現在の設定で生成", command=lambda: self._act("generate"))
        self.generate_button.pack(side="right", padx=6)
        self.cancel_button = ttk.Button(footer, text="中止", command=on_cancel)
        self.cancel_button.pack(side="right")
        self.seed_box = ttk.Checkbutton(footer, text="Seed固定", variable=self.fixed_seed)
        self.seed_box.pack(side="right", padx=6)

        panes = ttk.Panedwindow(outer, orient="horizontal")
        panes.pack(fill="both", expand=True)
        comparison, controls = ttk.Frame(panes), ttk.Frame(panes, padding=(8, 0, 0, 0))
        panes.add(comparison, weight=3)
        panes.add(controls, weight=2)
        images = ttk.Frame(comparison)
        images.pack(fill="both", expand=True)
        images.rowconfigure(1, weight=1)
        for col, (key, title) in enumerate((("base", self.base_title), ("latest", self.result_title))):
            images.columnconfigure(col, weight=1, uniform="images")
            ttk.Label(images, textvariable=title, anchor="center", wraplength=350).grid(
                row=0, column=col, sticky="ew", pady=(0, 4))
            label = ttk.Label(images, anchor="center", text="未生成" if key == "latest" else "")
            label.grid(row=1, column=col, sticky="nsew", padx=4)
            setattr(self, key + "_preview", label)
        bar = ttk.Frame(comparison)
        bar.pack(fill="x", pady=(6, 0))
        self.prev_button = ttk.Button(bar, text="‹", width=4, command=lambda: self._select(-1))
        self.prev_button.pack(side="left")
        ttk.Label(bar, textvariable=self.result_index, width=11, anchor="center").pack(side="left")
        self.next_button = ttk.Button(bar, text="›", width=4, command=lambda: self._select(1))
        self.next_button.pack(side="left")
        self.compare_button = ttk.Button(bar, text="拡大比較", command=self._compare)
        self.compare_button.pack(side="right")
        self.adopt_button = ttk.Button(bar, text="この結果から続ける", command=lambda: self._act("continue"))
        self.adopt_button.pack(side="right", padx=4)
        self.result_position = -1
        ttk.Label(comparison, textvariable=self.result_settings, wraplength=680).pack(fill="x", pady=(4, 0))

        self.workflow_header = ttk.Frame(controls)
        self.workflow_header.pack(fill="x", pady=(0, 6))
        self.workflow_title = ttk.Label(self.workflow_header, textvariable=self.workflow_label,
                                        style="FieldHeading.TLabel")
        self.workflow_title.pack(side="left", fill="x", expand=True)
        self.camera_button = ttk.Button(self.workflow_header, text="画角…", command=self._edit_camera,
                                        style="Compact.TButton")
        self.lora_button = ttk.Button(self.workflow_header, text="LoRA…", command=self._edit_loras,
                                      style="Compact.TButton")
        if self.choose_loras is not None:
            self.lora_button.pack(side="right", padx=(6, 0), before=self.workflow_title)
        # The same concrete model list as the main image picker. Keep it
        # visible when changing prompts, not behind a separate family selector.
        self.model_choices = {}
        self.model_box = ttk.Combobox(controls, textvariable=self.checkpoint, state="readonly", width=24)
        self.model_box.pack(fill="x", pady=(0, 6))
        self.model_box.bind("<<ComboboxSelected>>", self._switch_model)
        route_row = ttk.Frame(controls)
        route_row.pack(fill="x", pady=(0, 4))
        ttk.Label(route_row, text="調整方式").pack(side="left")
        self.route_box = ttk.Combobox(route_row, textvariable=self.route_var,
                                     state="readonly", width=12)
        self.route_box.pack(side="left", padx=(4, 8))
        self.route_box.bind("<<ComboboxSelected>>", self._switch_route)
        self.vision_box = ttk.Checkbutton(route_row, text="LLMで画像認識", variable=self.vision)
        self.vision_box.pack(side="left")
        self.strength_row = ttk.Frame(controls)
        self.strength_row.pack(fill="x", pady=(0, 4))
        strength_line = ttk.Frame(self.strength_row)
        strength_line.pack(fill="x")
        ttk.Label(strength_line, text="修正強度").pack(side="left")
        ttk.Label(strength_line, textvariable=self.strength_label, width=5).pack(side="right")
        self.strength_scale = ttk.Scale(strength_line, from_=0, to=1, variable=self.strength,
                                        command=self._strength_changed)
        self.strength_scale.pack(side="left", fill="x", expand=True, padx=6)
        preset_row = ttk.Frame(self.strength_row)
        preset_row.pack(fill="x", pady=(2, 0))
        self.strength_buttons = []
        for label, value in STRENGTH_PRESETS:
            button = ttk.Button(preset_row, text=label, style="Compact.TButton",
                                command=lambda v=value: self._set_strength(v))
            button.pack(side="left", fill="x", expand=True, padx=(0, 3))
            self.strength_buttons.append(button)
        ttk.Label(controls, text="修正指示（日本語）").pack(anchor="w", pady=(2, 0))
        self.instruction = scrolledtext.ScrolledText(controls, height=4, wrap="word",
                                                     undo=True, font=("Meiryo UI", 11))
        self.instruction.pack(fill="x", pady=(0, 4))
        install_native_ime_font(self.instruction)
        self._instruction_source = None
        self._instruction_identity = None
        self._instruction_saved = None
        self._instruction_save_job = None
        self.instruction.bind("<<Modified>>", self._instruction_modified, add="+")
        rewrite_row = ttk.Frame(controls)
        rewrite_row.pack(fill="x", pady=(0, 6))
        self.reasoning_box = None
        if reasoning_variable is not None:
            ttk.Label(rewrite_row, text="LLM思考").pack(side="left")
            self.reasoning_box = ttk.Combobox(rewrite_row, textvariable=reasoning_variable,
                values=tuple(IMAGE_REASONING_LABELS.values()), state="readonly", width=5)
            self.reasoning_box.pack(side="left", padx=4)
        self.run_edit_button = ttk.Button(rewrite_row, text="反映して生成",
                                          command=lambda: self._act("edit_generate"))
        self.run_edit_button.pack(side="right")
        self.rewrite_button = ttk.Button(rewrite_row, text="反映", command=lambda: self._act("edit"))
        self.rewrite_button.pack(side="right", padx=4)
        tabs = ttk.Notebook(controls)
        tabs.pack(fill="both", expand=True)
        review, prompt, settings, sources, history = (ttk.Frame(tabs, padding=8) for _ in range(5))
        tabs.add(review, text="修正内容")
        tabs.add(prompt, text="プロンプト")
        tabs.add(settings, text="生成設定")
        tabs.add(sources, text="参照素材")
        tabs.add(history, text="履歴")
        self.tabs, self.review_tab = tabs, review
        self.report_view = scrolledtext.ScrolledText(review, wrap="word", height=8,
                                                     font=("Meiryo UI", 10), state="disabled")
        self.report_view.pack(fill="both", expand=True)
        self.revision_list = tk.Listbox(history, height=7, exportselection=False)
        self.revision_list.pack(fill="both", expand=True)
        self.revision_list.bind("<Double-Button-1>", lambda _e: self._act("restore_revision"))
        history_bar = ttk.Frame(history)
        history_bar.pack(fill="x", pady=(4, 0))
        self.undo_button = ttk.Button(history_bar, text="元に戻す", command=lambda: self._act("undo"))
        self.undo_button.pack(side="left")
        self.redo_button = ttk.Button(history_bar, text="やり直す", command=lambda: self._act("redo"))
        self.redo_button.pack(side="left", padx=4)
        self.restore_button = ttk.Button(history_bar, text="選択を復元", command=lambda: self._act("restore_revision"))
        self.restore_button.pack(side="right")
        self.reset_button = ttk.Button(history, text="元画像・元設定に戻す", command=lambda: self._act("reset_original"))
        self.reset_button.pack(anchor="e", pady=(4, 0))
        self.settings_frame = settings
        toolbar = ttk.Frame(prompt)
        toolbar.pack(fill="x", pady=(0, 6))
        self.language_box = ttk.Combobox(toolbar, textvariable=self.language, state="readonly",
                                         values=("英語", "日本語"), width=7)
        self.language_box.pack(side="left")
        self.language_box.bind("<<ComboboxSelected>>", self._switch)
        self.translate_button = ttk.Button(toolbar, text="日本語訳", command=lambda: self._act("translate"))
        self.translate_button.pack(side="left", padx=4)
        self.apply_button = ttk.Button(toolbar, text="編集反映", command=lambda: self._act("apply"))
        self.apply_button.pack(side="left")
        self.formats_button = ttk.Button(toolbar, text="両形式・実行用", command=self._show_formats)
        self.formats_button.pack(side="right")
        for key in draft.fields:
            label = ttk.Label(prompt, text=LABELS[key])
            label.pack(anchor="w")
            self.prompt_labels[key] = label
            editor = scrolledtext.ScrolledText(prompt, height=6 if key == "negative_prompt" else 12,
                                               wrap="word", undo=True, font=("Meiryo UI", 11))
            editor.pack(fill="both", expand=True, pady=(0, 6))
            install_native_ime_font(editor)
            self.editors[key] = editor
        self.revert_button = ttk.Button(prompt, text="編集を戻す", command=self.reload)
        self.revert_button.pack(anchor="e")
        ttk.Label(sources, textvariable=self.input_label, justify="left", wraplength=360).pack(fill="x", pady=(0, 8))
        # Source changes are now explicit in the always-visible route selector.
        ttk.Label(sources, text="I2I・Qwen編集の修正指示では基準画像を実際の参照画像にします。",
                  wraplength=340).pack(anchor="w", pady=8)
        self.protocol("WM_DELETE_WINDOW", self._close)
        self._build_settings()
        self.reload()
        self._show_images()

    def _build_settings(self):
        for widget in self.settings_frame.winfo_children():
            widget.destroy()
        self.numeric, self.numeric_widgets = {}, {}
        parent = self.settings_frame
        parent.columnconfigure(1, weight=1)
        row = 0
        for key in self.draft.numeric_fields:
            variable = tk.StringVar(master=self, value=str(self.draft.parameters[key]))
            self.numeric[key] = variable
            if key == "denoise":
                continue
            ttk.Label(parent, text=FIELD_LABELS[key]).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=4)
            widget = ttk.Entry(parent, textvariable=variable)
            widget.grid(row=row, column=1, sticky="ew", pady=4)
            self.numeric_widgets[key] = widget
            row += 1
        if "width" not in self.numeric:
            ttk.Label(parent, text="解像度: 参照画像に準拠").grid(row=row, column=0, columnspan=2, sticky="w", pady=4)
        self._sync_model_picker()
        self._sync_route_strength()

    def _sync_route_strength(self):
        route = self.draft.adjustment_route
        routes = [ROUTE_LABELS[key] for key in self.draft.available_routes()]
        self.route_box.configure(values=routes)
        self.route_var.set(ROUTE_LABELS[route])
        if "denoise" in self.numeric:
            if not self.strength_row.winfo_manager():
                self.strength_row.pack(fill="x", pady=(0, 4), after=self.route_box.master)
            self._syncing_strength = True
            try:
                value = float(self.numeric["denoise"].get())
                self.strength.set(value)
                self.strength_label.set(f"{value:.2f}")
            finally:
                self._syncing_strength = False
        elif self.strength_row.winfo_manager():
            self.strength_row.pack_forget()

    def _strength_changed(self, raw):
        if not self._syncing_strength and "denoise" in self.numeric:
            value = float(raw)
            self.numeric["denoise"].set(f"{value:.2f}")
            self.strength_label.set(f"{value:.2f}")

    def _set_strength(self, value):
        if not self.busy:
            self.strength.set(value)
            self._strength_changed(value)

    def _switch_route(self, _event=None):
        if self.busy:
            return
        route = ROUTE_KEYS.get(self.route_var.get())
        current = self.draft.adjustment_route
        try:
            if route == current or route not in self.draft.available_routes():
                return
            self._read()
            checkpoint = model_selection_filename(self.draft.workflow_id, self.draft.parameters)
            if route == "native":
                if self.draft.workflow_id != QWEN21_ID:
                    options = [c for c in self.models if c.workflow_id == QWEN21_ID]
                    if not options:
                        raise OrchestratorError("Qwen-Image 2.1のモデルを導入・登録してください")
                    choice = next((c for c in options if c.filename is None), options[0])
                    if not messagebox.askyesno("Qwen編集",
                            f"{choice.label}で基準画像を直接編集しますか？\n元の生成条件は履歴から復元できます。",
                            parent=self):
                        return
                    checkpoint = choice.filename
            elif current == "native":
                if not messagebox.askyesno("編集前の条件を復元",
                        "保存されている編集前の生成条件・基準画像へ戻しますか？\n"
                        "Qwenの編集命令をT2Iプロンプトには流用しません。",
                        parent=self):
                    return
                checkpoint = None
            elif sdxl_checkpoint_kind(checkpoint) != "illustrious":
                options = [c for c in self.models if c.workflow_id == WAI_ID
                           and sdxl_checkpoint_kind(c.filename) == "illustrious"]
                if not options:
                    raise OrchestratorError("I2I対応のSDXLモデルを導入・登録してください")
                choice = next((c for c in options if c.filename == DEFAULT_SDXL_CHECKPOINT), options[0])
                if not messagebox.askyesno("モデル変更",
                        f"現在のモデルはI2I非対応です。{choice.label}に切り替えますか？",
                        parent=self):
                    return
                checkpoint = choice.filename
            if current == "original" or any(self.draft.assets.get(key) is not None
                                             for key in ("mask_image", "pose_image", "composition_image")):
                if not messagebox.askyesno("調整方式の変更",
                        "元のマスク・ポーズ・構図参照を解除して切り替えますか？（履歴から復元可能）",
                        parent=self):
                    return
            self.route_var.set(ROUTE_LABELS[current])
            self.on_action("route", route=route, checkpoint=checkpoint, registrations=self.registrations)
        except (OrchestratorError, ValueError, OSError) as exc:
            messagebox.showwarning("画像調整", str(exc), parent=self)
        finally:
            if not self.busy:
                self.route_var.set(ROUTE_LABELS[self.draft.adjustment_route])

    def set_models(self, models, registrations=()):
        self.models = tuple(models)
        self.registrations = tuple(registrations)
        if not self.busy:
            self._sync_model_picker()

    def _sync_model_picker(self):
        choices, current = adjustment_model_choices(self.draft, self.models)
        self.model_choices = {item.label: item for item in choices}
        self.model_box.configure(values=tuple(self.model_choices),
                                 state="disabled" if self.busy or len(choices) < 2 else "readonly")
        self.checkpoint.set(current.label)

    def _switch_model(self, _event=None):
        if self.busy:
            return
        choice = self.model_choices.get(self.checkpoint.get())
        try:
            if choice is None:
                return
            current = (self.draft.workflow_id,
                       model_selection_filename(self.draft.workflow_id, self.draft.parameters))
            if (choice.workflow_id, choice.filename) == current:
                return
            # Read the old form against the old graph; the selected new model
            # must never be injected into the source graph during validation.
            self._read()
            self._sync_model_picker()
            self.on_action("model", choice=choice, registrations=self.registrations)
        except (OrchestratorError, OSError, ValueError) as exc:
            messagebox.showwarning("画像調整", str(exc), parent=self)
        finally:
            # The worker publishes only on success. Show the committed model
            # after cancel/failure as well as while conversion is in progress.
            if not self.busy:
                self._sync_model_picker()

    def _values(self):
        return {key: widget.get("1.0", "end-1c") for key, widget in self.editors.items()}

    def _read(self, *, applying=False):
        values = self._values()
        if self._display_language == "日本語":
            if not applying and values != self.baseline:
                raise OrchestratorError("日本語の編集を反映してから操作してください")
            values = self.draft.english()
        mixed_before = image_prompts.is_mixed(self.draft.parameters)
        camera_before = bool(self.draft.parameters.get(camera_spec.KEY))
        self.draft.apply_edits(values, {k: v.get() for k, v in self.numeric.items()},
                               self.draft.parameters.get("checkpoint_model"))
        self.draft.record_state("手動編集")
        self._sync_history()
        if mixed_before and not image_prompts.is_mixed(self.draft.parameters):
            self._update_prompt_labels()
            messagebox.showinfo("画像調整", "タグの直接編集により自然文を失効させました。修正指示で両形式を再構成できます。", parent=self)
        if camera_before and not self.draft.parameters.get(camera_spec.KEY):
            self._update_prompt_labels()
            self.status.set("直接編集により旧画角設定を解除しました")

    def _instruction_modified(self, _event=None):
        if not self.instruction.edit_modified():
            return
        self.instruction.edit_modified(False)
        if self._instruction_save_job is not None:
            self.after_cancel(self._instruction_save_job)
        self._instruction_save_job = self.after(350, self.save_instruction)

    def save_instruction(self):
        """Flush the input against the identity it was loaded for, even on close."""
        if self._instruction_save_job is not None:
            self.after_cancel(self._instruction_save_job)
            self._instruction_save_job = None
        store = self.draft.instruction_store
        if store is None or self._instruction_identity is None:
            return
        text = self.instruction.get("1.0", "end-1c")
        if text == self._instruction_saved:
            return
        try:
            store.save(self._instruction_identity, text)
            self._instruction_saved = text
        except (OSError, ValueError, TypeError) as exc:
            self.draft.controller.note("画像調整: 修正指示の保存に失敗: " + str(exc))

    def _sync_instruction_source(self):
        source = (self.draft.base_image, self.draft.base_name)
        if source == self._instruction_source:
            return
        self.save_instruction()
        self._instruction_source = source
        self._instruction_identity = None
        self._instruction_saved = None
        text = ""
        store = self.draft.instruction_store
        if store is not None:
            try:
                self._instruction_identity = self.draft.instruction_baseline()
                text = store.load(self._instruction_identity)
                # A legacy recovery may not have a pending-draft file yet.
                # Flush once even if the user submits it without editing.
            except (OSError, ValueError, TypeError) as exc:
                self._instruction_saved = ""
                self.draft.controller.note("画像調整: 修正指示の復元に失敗: " + str(exc))
        state = str(self.instruction.cget("state"))
        self.instruction.configure(state="normal")
        self.instruction.delete("1.0", "end")
        self.instruction.insert("1.0", text)
        self.instruction.edit_reset()
        self.instruction.edit_modified(False)
        self.instruction.configure(state=state)

    def clear_instruction(self):
        """Consume a draft only on successful explicit apply or generation."""
        state = str(self.instruction.cget("state"))
        self.instruction.configure(state="normal")
        self.instruction.delete("1.0", "end")
        self.instruction.edit_reset()
        self.instruction.edit_modified(False)
        self.instruction.configure(state=state)
        self.save_instruction()

    def reload(self, *, rebuild=False):
        self._sync_instruction_source()
        if rebuild:
            self._build_settings()
        ja = self.draft.japanese(self.cache)
        if self._display_language == "日本語" and not all(v is not None for v in ja.values()):
            self._display_language = "英語"
        self.language.set(self._display_language)
        values = ja if self._display_language == "日本語" else self.draft.english()
        for key, widget in self.editors.items():
            widget.configure(state="normal")
            widget.delete("1.0", "end")
            widget.insert("1.0", values[key] or "")
            widget.edit_reset()
        for key, variable in self.numeric.items():
            variable.set(str(self.draft.parameters[key]))
        self._sync_model_picker()
        self._sync_route_strength()
        self._sync_history()
        self._show_report()
        self.baseline = self._values()
        self._update_prompt_labels()
        roles = (("実際の参照画像", "image"), ("マスク", "mask_image"), ("ポーズ", "pose_image"),
                 ("構図参考（プロンプト由来）", "composition_image"))
        lines = [f"{label}: {self.draft.assets[key].name if self.draft.assets.get(key) else 'なし'}"
                 for label, key in roles]
        if self.draft.adjustment_route in ("i2i", "native"):
            lines.append("修正指示の反映時は基準画像を入力にします。")
        if self.draft.adjustment_route == "native":
            lines.append("Qwen編集: 最新の修正指示をこの基準画像に適用します。")
            if native_image_edit.pending(self.draft.parameters):
                lines.append("新しい修正指示を入力し、反映して生成してください。")
        self.input_label.set("\n".join(lines))
        self.set_busy(self.busy, own_task=self.own_task)

    def _show_report(self):
        self.report_view.configure(state="normal")
        self.report_view.delete("1.0", "end")
        self.report_view.insert("1.0", report_text(self.draft.report))
        self.report_view.configure(state="disabled")

    def _sync_history(self):
        history = self.draft.revisions
        self.revision_list.configure(state="normal")
        self.revision_list.delete(0, "end")
        for i, (label, state) in enumerate(history.entries):
            short = label.replace("\n", " ")[:80]
            self.revision_list.insert("end", f"{i+1:02d}  {short} · {WORKFLOW_NAMES.get(state.workflow_id, state.workflow_id)}")
        self.revision_list.selection_set(history.position)
        self.revision_list.see(history.position)
        self._history_controls()

    def _history_controls(self):
        history = self.draft.revisions
        for widget, enabled in (
                (self.undo_button, history.position > 0),
                (self.redo_button, history.position < len(history.entries) - 1),
                (self.restore_button, len(history.entries) > 1),
                (self.reset_button, True)):
            widget.configure(state="normal" if enabled and not self.busy else "disabled")
        self.revision_list.configure(state="disabled" if self.busy else "normal")

    def _update_prompt_labels(self):
        mixed = image_prompts.is_mixed(self.draft.parameters)
        self.workflow_label.set("次の生成: " + WORKFLOW_NAMES.get(self.draft.workflow_id, self.draft.workflow_id)
                                + (" · 混合" if mixed else ""))
        self._sync_camera_button()
        composed = image_prompts.is_host_composed(self.draft.parameters)
        for key, label in self.prompt_labels.items():
            label.configure(text=("画像編集命令（英語）" if self.draft.adjustment_route == "native"
                                  and key == "positive_prompt" else LABELS[key])
                                 + ("（タグ編集）" if composed else ""))

    def _sync_camera_button(self):
        supported = self.draft.workflow_id in camera_spec.IDS
        if not supported:
            if self.camera_button.winfo_manager():
                self.camera_button.pack_forget()
            return
        if not self.camera_button.winfo_manager():
            # Reserve space for the control before the potentially long model title.
            self.camera_button.pack(side="right", padx=(6, 0), before=self.workflow_title)
        self.camera_button.configure(text="画角設定済…" if self.draft.parameters.get(camera_spec.KEY) else "画角…",
                                     state="disabled" if self.busy else "normal")

    def set_busy(self, busy, *, own_task=False):
        self.busy, self.own_task = busy, own_task
        count = len(self.draft.parameters.get(image_loras.KEY, []))
        self.lora_button.configure(text=f"LoRA ({count})…" if count else "LoRA…",
                                   state="disabled" if busy or image_loras.family_for(self.draft.workflow_id) is None else "normal")
        state = "disabled" if busy else "normal"
        for widget in (*self.editors.values(), self.generate_button, self.close_button, self.seed_box,
                       self.translate_button, self.rewrite_button, self.revert_button, self.instruction,
                       self.formats_button, self.run_edit_button, self.vision_box,
                       self.strength_scale, *self.strength_buttons):
            widget.configure(state=state)
        if self.draft.adjustment_route == "native":
            self.formats_button.configure(state="disabled")
            self.generate_button.configure(text="現在の編集命令で生成")
        else:
            self.generate_button.configure(text="現在の設定で生成")
        self.language_box.configure(state="disabled" if busy else "readonly")
        if self.reasoning_box is not None:
            self.reasoning_box.configure(state="disabled" if busy else "readonly")
        self.apply_button.configure(state="normal" if not busy and self._display_language == "日本語" else "disabled")
        self._sync_camera_button()
        self.cancel_button.configure(state="normal" if busy and own_task else "disabled")
        fixed = self.draft.fixed_sampler()
        for key, widget in self.numeric_widgets.items():
            widget.configure(state="disabled" if busy else "readonly" if fixed and key in ("steps", "cfg") else "normal")
        self.model_box.configure(state="disabled" if busy or len(self.model_choices) < 2 else "readonly")
        self.route_box.configure(state="disabled" if busy else "readonly")
        self._history_controls()
        self._result_controls()

    def _switch(self, _event=None):
        desired = self.language.get()
        try:
            self._read()
            if desired == "日本語" and not all(v is not None for v in self.draft.japanese(self.cache).values()):
                self.language.set(self._display_language)
                self.on_action("translate")
                return
            self._display_language = desired
            self.reload()
        except OrchestratorError as exc:
            self.language.set(self._display_language)
            messagebox.showwarning("画像調整", str(exc), parent=self)

    def _act(self, operation):
        if self.busy:
            return
        try:
            # Persist before validation/LLM submission, even if the next step fails.
            self.save_instruction()
            # Capture selection before reading the form, because _read updates
            # history selection. Restoring a revision is explicit.
            selected_revision = self.revision_list.curselection()
            if operation in ("undo", "redo", "restore_revision", "reset_original", "continue"):
                if operation == "continue":
                    if not messagebox.askyesno("調整結果の採用",
                            "選択した結果の生成条件を復元し、次の基準画像にしますか？",
                            parent=self):
                        return
                    self.draft.continue_from_result(self.result_position)
                elif operation == "reset_original":
                    self.draft.reset_original()
                elif operation == "restore_revision":
                    if not selected_revision:
                        return
                    self.draft.move_revision(selected_revision[0])
                else:
                    self.draft.move_revision(self.draft.revisions.position + (-1 if operation == "undo" else 1))
                self._display_language = "英語"
                self.reload(rebuild=True)
                self._show_images()
                return
            self._read(applying=operation == "apply")
            if operation == "apply":
                self.on_action(operation, japanese=self._values())
            elif operation in ("regenerate", "edit", "edit_generate"):
                text = self.instruction.get("1.0", "end-1c").strip()
                if not text:
                    raise OrchestratorError("修正指示を入力してください")
                if operation == "regenerate":
                    self.on_action(operation, instruction=text)
                else:
                    kwargs = {"instruction": text, "visual": self.vision.get()}
                    if operation == "edit_generate":
                        kwargs["fixed_seed"] = self.fixed_seed.get()
                    self.on_action(operation, **kwargs)
            elif operation == "adopt":
                self.draft.adopt_result(self.selected_result())
                self.draft.record_state("比較基準を変更")
                self._sync_instruction_source()
                self._sync_history()
                self._show_images()
            elif operation == "i2i":
                if messagebox.askyesno("I2I編集", "比較基準を実際の参照画像に変更しますか？", parent=self):
                    self.draft.use_base_as_input()
                    self.draft.record_state("I2Iへ変更")
                    self._display_language = "英語"
                    self.reload(rebuild=True)
            elif operation == "generate":
                if self.draft.adjustment_route == "native" and native_image_edit.pending(self.draft.parameters):
                    raise OrchestratorError("新しい修正指示を入力し、反映して生成してください")
                if self.instruction.get("1.0", "end-1c").strip():
                    if not messagebox.askyesno("未反映の修正指示",
                            "修正指示を反映せず、現在のプロンプトで生成しますか？", parent=self):
                        return
                self.on_action(operation, fixed_seed=self.fixed_seed.get())
            else:
                self.on_action(operation)
        except (OrchestratorError, OSError, ValueError) as exc:
            messagebox.showwarning("画像調整", str(exc), parent=self)

    def _edit_loras(self):
        if self.busy or self.choose_loras is None:
            return
        family = image_loras.family_for(self.draft.workflow_id)
        if family is None:
            return
        try:
            self._read()
            result = self.choose_loras(self, family, self.draft.parameters.get(image_loras.KEY, []))
            if result is not None:
                self.draft.set_loras(result)
                self.reload()
        except (ValueError, OSError, OrchestratorError) as exc:
            messagebox.showwarning("LoRA設定", str(exc), parent=self)

    def _edit_camera(self):
        if self.busy or self.draft.workflow_id not in camera_spec.IDS:
            return
        try:
            self._read()
            p = self.draft.parameters
            previous = camera_spec.normalize(p.get(camera_spec.KEY))
            result = choose_camera(self, previous, p["width"], p["height"], apply_label="プロンプトに反映")
            if result is not None and result != previous:
                self.on_action("camera", value=result)
        except (OrchestratorError,OSError,ValueError) as exc:
            messagebox.showwarning("カメラ設定", str(exc), parent=self)

    def _show_formats(self):
        try:
            self._read()
        except OrchestratorError as exc:
            messagebox.showwarning("画像調整", str(exc), parent=self)
            return
        show_image_prompt_formats(self, self.draft.parameters, self.draft.workflow_id)

    def selected_result(self):
        return self.draft.results[self.result_position] if 0 <= self.result_position < len(self.draft.results) else None

    def _select(self, step):
        target = self.result_position + step
        if not self.busy and 0 <= target < len(self.draft.results):
            self.result_position = target
            self._show_images()

    def _result_controls(self):
        selected = self.selected_result()
        self.result_index.set(f"{self.result_position + 1}/{len(self.draft.results)}" if selected else "0/0")
        for widget, enabled in ((self.adopt_button, selected is not None),
                                (self.compare_button, selected is not None),
                                (self.prev_button, self.result_position > 0),
                                (self.next_button, self.result_position < len(self.draft.results) - 1)):
            widget.configure(state="normal" if enabled and not self.busy else "disabled")

    def _preview(self, key, path):
        label = getattr(self, key + "_preview")
        self.photos.pop(key, None)
        if path is None:
            label.configure(image="", text="未生成")
            return
        try:
            if Image is not None:
                with Image.open(path) as source:
                    if source.width * source.height > 80_000_000:
                        raise ValueError("画像が大きすぎます")
                    image = ImageOps.exif_transpose(source).convert("RGBA")
                    image.thumbnail((340, 510), Image.Resampling.LANCZOS)
                    photo = ImageTk.PhotoImage(image, master=self)
            else:
                full = tk.PhotoImage(master=self, file=str(path))
                scale = max(1, (full.width() + 339) // 340, (full.height() + 509) // 510)
                photo = full.subsample(scale, scale)
            self.photos[key] = photo
            label.configure(image=photo, text="")
        except (OSError, ValueError, tk.TclError):
            label.configure(image="", text="プレビュー非対応")

    def _show_images(self):
        self.base_title.set("比較基準 · " + self.draft.base_name)
        path = self.selected_result()
        self.result_title.set("調整結果 · " + path.name if path else "調整結果")
        params = self.draft.result_parameters[self.result_position] if path else {}
        state = self.draft.result_states[self.result_position] if path else None
        model = (model_selection_filename(state.workflow_id, params) or WORKFLOW_NAMES.get(state.workflow_id, state.workflow_id)) if state else ""
        fields = [f"{FIELD_LABELS[k]} {params[k]}" for k in
                  ("seed", "steps", "cfg", "denoise", "control_strength") if k in params]
        self.result_settings.set("  ·  ".join(([model] if model else []) + fields))
        self._preview("base", self.draft.base_image)
        self._preview("latest", path)
        self._result_controls()

    def show_prompt_change(self, operation, *, consume_instruction=True):
        if operation in ("regenerate", "edit"):
            if consume_instruction:
                self.clear_instruction()
            self._display_language = "英語"
        if operation in ("camera", "model", "route"):
            self._display_language = "英語"
        if operation == "route" and self.draft.adjustment_route == "native":
            # Qwen itself always receives the source. Extra VLM observation is optional.
            self.vision.set(False)
        if operation == "translate" and all(v is not None for v in self.draft.japanese(self.cache).values()):
            self._display_language = "日本語"
        self.reload(rebuild=operation in ("model", "route"))
        if operation == "route":
            self._show_images()
        if operation == "edit":
            self.tabs.select(self.review_tab)

    def show_completed(self):
        self.result_position = len(self.draft.results) - 1
        self.reload()
        self._show_images()

    def _compare(self):
        if self.selected_result() is not None:
            try:
                ComparisonWindow(self, self.draft.base_image, self.selected_result(), "比較基準", "調整結果")
            except (ValueError, OSError, tk.TclError) as exc:
                messagebox.showwarning("画像比較", str(exc), parent=self)

    def _close(self):
        if not self.busy:
            self.on_close()
