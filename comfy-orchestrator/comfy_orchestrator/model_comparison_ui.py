"""Independent model-comparison workspace; all generation uses the shared worker."""
from __future__ import annotations

import copy
import tkinter as tk
from tkinter import ttk, messagebox

from .image_viewport import ImageViewport
from .model_comparison import POLICIES, MAX_MODELS, STRATEGIES
from .parameters import OrchestratorError
from .prompt_viewer import show_image_prompt_formats
from . import camera_spec, comparison_restore
from .camera_ui import choose_camera

STATUS = {"pending": "未生成", "running": "生成中", "completed": "完了",
          "interrupted": "中断", "error": "停止・未確認", "preparing": "準備中",
          "generating": "生成中"}


class ModelComparisonView(ttk.Frame):
    def __init__(self, parent, store, choices, *, width, height, seed, steps, cfg,
                 on_start, on_cancel, on_adjust, on_open, on_close, camera=None,
                 on_restore=None, on_replay=None):
        super().__init__(parent)
        self.store = store
        self.camera = camera_spec.normalize(camera)
        self.on_start, self.on_cancel = on_start, on_cancel
        self.on_adjust, self.on_open, self.on_close = on_adjust, on_open, on_close
        self.on_restore, self.on_replay = on_restore, on_replay
        self.restored_targets = None
        self.restored_policy = None
        self.choices = ()
        self.busy = False
        self.own_task = False
        self.manifest = None
        self._render_key = None
        self._result_widgets = []
        self._viewports = []
        self._syncing_zoom = False
        self._image_mode = False
        self._comparison_paths = ()
        self.sync_zoom = tk.BooleanVar(master=self, value=True)
        self.width_var = tk.StringVar(master=self, value=str(width))
        self.height_var = tk.StringVar(master=self, value=str(height))
        self.seed_var = tk.StringVar(master=self, value=str(seed))
        self.steps_var = tk.StringVar(master=self, value=str(steps))
        self.cfg_var = tk.StringVar(master=self, value=str(cfg))
        self.policy = tk.StringVar(master=self, value=POLICIES["recommended"])
        self.prompt_strategy = tk.StringVar(master=self, value=STRATEGIES["shared"])
        self.group_label = tk.StringVar(master=self)
        self.status = tk.StringVar(master=self, value="比較対象を2～4件選択")
        self.summary = tk.StringVar(master=self)
        self.groups = {}
        outer = ttk.Frame(self, padding=6)
        self.outer = outer
        outer.pack(fill="both", expand=True)
        bar = ttk.Frame(outer)
        bar.pack(fill="x", pady=(0, 6))
        ttk.Label(bar, text="比較履歴").pack(side="left")
        self.group_box = ttk.Combobox(bar, textvariable=self.group_label,
                                      state="readonly", width=50)
        self.group_box.pack(side="left", fill="x", expand=True, padx=6)
        self.group_box.bind("<<ComboboxSelected>>", self._load_selected)
        self.reload_button = ttk.Button(bar, text="履歴更新", command=self._refresh_current)
        self.reload_button.pack(side="left")
        self.restore_button = ttk.Button(bar, text="全条件復元", command=self._restore)
        self.restore_button.pack(side="left", padx=(6, 0))
        self.replay_button = ttk.Button(bar, text="保存プロンプトで再生成", command=self._replay)
        self.replay_button.pack(side="left", padx=(6, 0))
        self.close_button = ttk.Button(bar, text="戻る", command=self._close)
        self.close_button.pack(side="right", padx=(6, 0))

        split = ttk.Panedwindow(outer, orient="horizontal")
        split.pack(fill="both", expand=True)
        controls = ttk.Frame(split, padding=(0, 0, 6, 0))
        results = ttk.Frame(split)
        self.split, self.controls, self.results = split, controls, results
        split.add(controls, weight=1)
        split.add(results, weight=4)
        self.controls_visible = True
        self.controls_button = ttk.Button(bar, text="条件を隠す", command=self.toggle_controls)
        self.controls_button.pack(side="right", padx=(6, 0))
        self.mode_button = ttk.Button(bar, text="モデル比較", command=self.show_model_mode)
        self.mode_button.pack(side="right", padx=(6, 0))

        ttk.Label(controls, text="比較モデル (2～4件)").pack(anchor="w")
        holder = ttk.Frame(controls)
        holder.pack(fill="both", expand=True, pady=(4, 6))
        scroll = ttk.Scrollbar(holder, orient="vertical")
        self.models = tk.Listbox(holder, selectmode="multiple", exportselection=False,
                                 yscrollcommand=scroll.set, height=9, width=27)
        scroll.configure(command=self.models.yview)
        scroll.pack(side="right", fill="y")
        self.models.pack(side="left", fill="both", expand=True)
        form = ttk.LabelFrame(controls, text="比較条件", padding=7)
        form.pack(fill="x")
        self.entries = {}
        for row, (key, label, variable) in enumerate((
            ("width", "幅", self.width_var), ("height", "高さ", self.height_var),
            ("seed", "Seed", self.seed_var), ("steps", "Steps", self.steps_var),
            ("cfg", "CFG", self.cfg_var),
        )):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", pady=3)
            widget = ttk.Entry(form, textvariable=variable, width=12)
            widget.grid(row=row, column=1, sticky="ew", padx=(6, 0), pady=3)
            self.entries[key] = widget
        form.columnconfigure(1, weight=1)
        self.policy_box = ttk.Combobox(form, textvariable=self.policy, state="readonly",
                                       values=tuple(POLICIES.values()))
        self.policy_box.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(5, 0))
        self.policy_box.bind("<<ComboboxSelected>>", self._sync_state)
        self.strategy_box = ttk.Combobox(form, textvariable=self.prompt_strategy, state="readonly",
                                         values=tuple(STRATEGIES.values()))
        self.strategy_box.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(5, 0))
        self.camera_button = ttk.Button(form, text="画角…", command=self._edit_camera)
        self.camera_button.grid(row=7, column=0, columnspan=2, sticky="ew", pady=(5,0))
        ttk.Label(controls, text="メイン画面の自然文・キャラ特徴・構図参考を使用。\nSeed空欄は共通乱数。", wraplength=250,
                  justify="left").pack(anchor="w", pady=7)
        self.start_button = ttk.Button(controls, text="比較生成", command=self._start)
        self.start_button.pack(fill="x")
        self.cancel_button = ttk.Button(controls, text="中止", command=on_cancel, state="disabled")
        self.cancel_button.pack(fill="x", pady=(5, 0))
        ttk.Label(results, textvariable=self.summary, wraplength=780, justify="left").pack(fill="x", pady=(0, 6))
        toolbar = ttk.Frame(results)
        toolbar.pack(fill="x", pady=(0, 4))
        ttk.Button(toolbar, text="−", width=3, command=lambda: self._zoom_all(-1)).pack(side="left")
        ttk.Button(toolbar, text="+", width=3, command=lambda: self._zoom_all(1)).pack(side="left", padx=3)
        ttk.Button(toolbar, text="全体", command=self._fit_all).pack(side="left", padx=3)
        ttk.Button(toolbar, text="等倍", command=lambda: self._set_all_zoom(1)).pack(side="left", padx=3)
        self.zoom_label = ttk.Label(toolbar, text="全体")
        self.zoom_label.pack(side="left", padx=5)
        ttk.Checkbutton(toolbar, text="倍率連動", variable=self.sync_zoom).pack(side="right")
        self.result_frame = ttk.Frame(results)
        self.result_frame.pack(fill="both", expand=True)
        ttk.Label(outer, textvariable=self.status, wraplength=1060, justify="left").pack(fill="x", pady=(8, 0))

        self.set_choices(choices)
        self.refresh_groups()
        self.set_busy(False)

    def set_choices(self, choices):
        selected = {(self.choices[i].workflow_id, self.choices[i].filename)
                    for i in self.models.curselection() if i < len(self.choices)}
        choices = tuple(choices)
        if choices == self.choices:
            return
        self.choices = choices
        self.models.configure(state="normal")
        self.models.delete(0, "end")
        for i, choice in enumerate(self.choices):
            self.models.insert("end", choice.label)
            if (choice.workflow_id, choice.filename) in selected:
                self.models.selection_set(i)
        self._sync_state()

    def _sync_state(self, _event=None):
        state = "disabled" if self.busy else "normal"
        self.models.configure(state=state)
        self.start_button.configure(state=state if len(self.choices) >= 2 else "disabled")
        self.close_button.configure(state="normal")
        self.cancel_button.configure(state="normal" if self.busy and self.own_task else "disabled")
        self.group_box.configure(state="disabled" if self.busy or self._image_mode else "readonly")
        self.reload_button.configure(state=state if not self._image_mode else "disabled")
        self.mode_button.configure(state="normal" if self._image_mode else "disabled")
        self.controls_button.configure(state="normal" if not self._image_mode else "disabled")
        self.restore_button.configure(state="normal" if not self.busy and not self._image_mode and self.manifest is not None
                                      and self.on_restore is not None else "disabled")
        self.replay_button.configure(state="normal" if not self.busy and not self._image_mode and self.manifest is not None
                                     and self.on_replay is not None and all(
                                         isinstance(t.get("parameters"), dict) for t in self.manifest["targets"])
                                     else "disabled")
        self.policy_box.configure(state="disabled" if self.busy else "readonly")
        self.strategy_box.configure(state="disabled" if self.busy else "readonly")
        self.camera_button.configure(state=state, text="画角設定済…" if self.camera else "画角…")
        for key, widget in self.entries.items():
            enabled = not self.busy and (key not in ("steps", "cfg") or self.policy.get() == POLICIES["common"])
            widget.configure(state="normal" if enabled else "disabled")
        for button, available in self._result_widgets:
            button.configure(state="normal" if available and not self.busy else "disabled")

    def toggle_controls(self):
        if not self._image_mode:
            self._show_controls(not self.controls_visible)

    def _show_controls(self, visible):
        present = str(self.controls) in self.split.panes()
        if visible and not present:
            self.split.insert(0, self.controls, weight=1)
        elif not visible and present:
            self.split.forget(self.controls)
        self.controls_visible = visible
        self.controls_button.configure(text="条件を隠す" if visible else "条件を表示")

    def _fit_all(self):
        for view in self._viewports:
            view.fit(notify=False)
        self.zoom_label.configure(text="全体")

    def _set_all_zoom(self, scale):
        for view in self._viewports:
            view.set_zoom(scale, notify=False)
        first = next((v for v in self._viewports if v.path is not None), None)
        if first is not None:
            self.zoom_label.configure(text=f"{first.scale:.0%}")

    def _zoom_all(self, direction):
        first = next((view for view in self._viewports if view.path is not None), None)
        if first is not None:
            first.step(direction)
            self._set_all_zoom(first.scale)

    def _viewport_zoom(self, source, mode, scale):
        self.zoom_label.configure(text="全体" if mode == "fit" else f"{scale:.0%}")
        if not self.sync_zoom.get():
            return
        for view in self._viewports:
            if view is not source:
                if mode == "fit":
                    view.fit(notify=False)
                else:
                    view.set_zoom(scale, notify=False)

    def _clear_results(self):
        for widget in self.result_frame.winfo_children():
            widget.destroy()
        self._result_widgets = []
        self._viewports = []
        self.zoom_label.configure(text="全体")

    def show_images(self, left, right, a="画像 A", b="画像 B"):
        # This mode reuses the same tab; returning restores the current
        # model-comparison group and form rather than opening a new window.
        if not self._image_mode:
            self._previous_controls = self.controls_visible
        self._image_mode = True
        self._render_key = None
        self._show_controls(False)
        self._comparison_paths = ((left, a), (right, b))
        self._clear_results()
        self.summary.set("画像比較")
        self.status.set("")
        self.result_frame.rowconfigure(0, weight=1)
        self.result_frame.rowconfigure(1, weight=0)
        for index, (path, title) in enumerate(self._comparison_paths):
            self.result_frame.columnconfigure(index, weight=1, uniform="models")
            card = ttk.LabelFrame(self.result_frame, text=title, padding=3)
            card.grid(row=0, column=index, sticky="nsew", padx=3, pady=3)
            view = ImageViewport(card, height=140, controls=False, on_zoom=self._viewport_zoom)
            view.pack(fill="both", expand=True)
            view.set_source(path)
            self._viewports.append(view)
        self._sync_state()

    def show_model_mode(self):
        if not self._image_mode:
            return
        self._image_mode = False
        self._comparison_paths = ()
        self._clear_results()
        self._show_controls(getattr(self, "_previous_controls", True))
        self._render_key = None
        if self.manifest:
            self.show_manifest(self.manifest, active=self.own_task)
        else:
            self.summary.set("")
            self.status.set("比較対象を2～4件選択")
        self._sync_state()

    def set_busy(self, busy, *, own_task=False):
        self.busy, self.own_task = busy, own_task
        self._sync_state()

    def _edit_camera(self):
        if not self.busy:
            result = choose_camera(self, self.camera, self.width_var.get(), self.height_var.get())
            if result is not None:
                self.camera = result
                self._sync_state()

    def _start(self):
        if self.busy:
            return
        try:
            chosen = tuple(self.choices[i] for i in self.models.curselection())
            if not 2 <= len(chosen) <= MAX_MODELS:
                raise OrchestratorError("比較モデルは2～4件選択してください")
            policy = next(k for k, label in POLICIES.items() if label == self.policy.get())
            common = policy == "common"
            strategy = next(k for k, label in STRATEGIES.items() if label == self.prompt_strategy.get())
            saved = self.restored_targets
            if saved is not None:
                by_key = {(c.workflow_id, c.filename or None): c for c in chosen}
                ordered = [comparison_restore.target_key(t) for t in saved]
                if set(ordered) == set(by_key):
                    chosen = tuple(by_key[key] for key in ordered)
                else:
                    saved = None
            self.on_start(chosen, width=int(self.width_var.get()), height=int(self.height_var.get()),
                          seed=int(self.seed_var.get()) if self.seed_var.get().strip() else None,
                          policy=policy, steps=int(self.steps_var.get()) if common else None,
                          cfg=float(self.cfg_var.get()) if common else None, camera=dict(self.camera),
                          prompt_strategy=strategy,
                          restored_targets=copy.deepcopy(saved) if policy == self.restored_policy == "recommended" else None)
        except (ValueError, OSError, OrchestratorError) as exc:
            messagebox.showwarning("比較生成", str(exc), parent=self)

    def _restore(self, index=None):
        if self.busy or self.manifest is None or self.on_restore is None:
            return
        try:
            manifest = self.store.resolved(self.store.read(self.manifest["id"]))
            common, keys = comparison_restore.controls(manifest)
            by_key = {(c.workflow_id, c.filename or None): i for i, c in enumerate(self.choices)}
            wanted = keys if index is None else [keys[index]]
            if any(key not in by_key for key in wanted):
                raise OrchestratorError("履歴の比較モデルが現在のモデル一覧にありません。モデル一覧を更新してください")
            if not self.on_restore(manifest, index):
                return
            if index is not None:
                return
            by_key = {(c.workflow_id, c.filename or None): i for i, c in enumerate(self.choices)}
            self.models.selection_clear(0, "end")
            for key in keys:
                self.models.selection_set(by_key[key])
            for key in ("width", "height", "seed", "steps", "cfg"):
                getattr(self, key + "_var").set(str(common[key]))
            self.camera = common["camera"]
            self.policy.set(POLICIES[manifest["policy"]])
            self.prompt_strategy.set(STRATEGIES[manifest.get("prompt_strategy", "shared")])
            self.restored_targets = copy.deepcopy(manifest["targets"])
            self.restored_policy = manifest["policy"]
            self.status.set("比較条件を復元しました。比較生成で現在のプロンプト生成方式を実行します。")
            self._sync_state()
        except (OSError, ValueError, OrchestratorError, KeyError, IndexError, TypeError) as exc:
            messagebox.showwarning("比較履歴の復元", str(exc), parent=self)

    def _replay(self):
        if self.busy or self.manifest is None or self.on_replay is None:
            return
        try:
            manifest = self.store.resolved(self.store.read(self.manifest["id"]))
            self.on_replay(manifest)
        except (OSError, ValueError, OrchestratorError, KeyError, TypeError) as exc:
            messagebox.showwarning("比較再生成", str(exc), parent=self)

    def refresh_groups(self):
        manifests = self.store.recent()
        self.groups = {}
        current = self.manifest["id"] if self.manifest else None
        selected = ""
        for manifest in manifests:
            strategy = STRATEGIES.get(manifest.get("prompt_strategy", "shared"), "")
            label = f"{manifest.get('created_at', '')[:16].replace('T', ' ')} · {strategy} · {str(manifest.get('request', '')).replace(chr(10), ' ')[:42]} [{manifest['id'][:8]}]"
            self.groups[label] = manifest["id"]
            if current == manifest["id"]:
                selected = label
        self.group_box.configure(values=tuple(self.groups))
        self.group_label.set(selected)

    def _load_selected(self, _event=None):
        group_id = self.groups.get(self.group_label.get())
        if group_id and not self.busy:
            self.open_group(group_id)

    def _refresh_current(self):
        self.refresh_groups()
        if self.manifest is not None and not self.busy:
            self.open_group(self.manifest["id"])

    def open_group(self, group_id):
        try:
            self.show_model_mode()
            self.show_manifest(self.store.resolved(self.store.read(group_id)), active=False)
            self.refresh_groups()
        except (OSError, ValueError, OrchestratorError) as exc:
            messagebox.showwarning("比較履歴", str(exc), parent=self)

    def show_manifest(self, manifest, *, active):
        self.manifest = manifest
        if self._image_mode and not active:
            return
        if self._image_mode:
            self._image_mode = False
            self._show_controls(getattr(self, "_previous_controls", True))
            self._render_key = None
        targets = manifest["targets"]
        count = sum(t.get("status") == "completed" for t in targets)
        status = manifest.get("status", "pending")
        if not active and status in ("preparing", "generating"):
            status_text = "前回中断・状態未確認"
        else:
            status_text = STATUS.get(status, status)
        self.status.set(f"{status_text}  {count}/{len(targets)}件  {manifest.get('message', '')}")
        self._sync_state()
        params = targets[0]["overrides"]
        request = str(manifest.get("request", "")).replace("\n", " ")
        self.summary.set(f"{params.get('width')}×{params.get('height')} · Seed {params.get('seed')} · "
                         f"{POLICIES.get(manifest.get('policy'), '')} · {STRATEGIES.get(manifest.get('prompt_strategy', 'shared'), '')}"
                         + (" · 保存プロンプト再生成" if manifest.get("replay_of") else "") + "\n"
                         + ("画角: " + camera_spec.summary(params[camera_spec.KEY]) + "\n" if params.get(camera_spec.KEY) else "")
                         + request[:160])
        paths = [self.store.images_for(t) for t in targets]
        key = (manifest["id"], tuple((t.get("status"), tuple(p), t.get("history_id"),
               bool(t.get("parameters")), t.get("elapsed_seconds")) for t, p in zip(targets, paths)))
        if key == self._render_key:
            return
        self._render_key = key
        self._clear_results()
        for col in (0, 1):
            self.result_frame.columnconfigure(col, weight=1, uniform="models")
        for row in range(2):
            self.result_frame.rowconfigure(row, weight=int(row == 0 or len(targets) > 2), uniform="models")
        complete = [(i, p[0]) for i, p in enumerate(paths) if p]
        for i, (target, outputs) in enumerate(zip(targets, paths)):
            card = ttk.LabelFrame(self.result_frame, text=target["label"], padding=5)
            card.grid(row=i//2, column=i%2, padx=3, pady=3, sticky="nsew")
            params = target.get("parameters") or target["overrides"]
            footer = ttk.Frame(card)
            footer.pack(side="bottom", fill="x")
            state = STATUS.get(target.get("status"), target.get("status", ""))
            elapsed = target.get("elapsed_seconds")
            duration = f" · {elapsed:.1f}s" if isinstance(elapsed, (int, float)) else ""
            ttk.Label(footer, text=f"{state} · {params.get('steps', '?')} Steps / CFG {params.get('cfg', '?')}{duration}").pack(anchor="w")
            buttons = ttk.Frame(footer)
            buttons.pack(fill="x")
            path = outputs[0] if outputs else None
            view = ImageViewport(card, height=120, controls=False, on_zoom=self._viewport_zoom,
                                 placeholder=state)
            view.pack(fill="both", expand=True)
            if path:
                view.set_source(path)
            self._viewports.append(view)
            prompt = ttk.Button(buttons, text="プロンプト", command=lambda t=target: show_image_prompt_formats(
                self, t["parameters"], t["workflow_id"]))
            prompt.pack(side="left", padx=(0, 4))
            self._result_widgets.append((prompt, bool(target.get("parameters"))))
            if self.on_restore is not None:
                restore = ttk.Button(buttons, text="単体復元", command=lambda n=i: self._restore(n))
                restore.pack(side="left", padx=(0, 4))
                self._result_widgets.append((restore, bool(target.get("parameters"))))
            if path:
                button = ttk.Button(buttons, text="開く", command=lambda p=path: self.on_open(p))
                button.pack(side="left", padx=(0, 4))
                self._result_widgets.append((button, True))
                others = [(targets[j]["label"], p) for j, p in complete if j != i]
                if others:
                    button = ttk.Menubutton(buttons, text="2枚比較")
                    menu = tk.Menu(button, tearoff=False)
                    for other_title, other_path in others:
                        menu.add_command(label=other_title, command=lambda p=path, q=other_path,
                            a=target["label"], b=other_title: self.show_images(p, q, a, b))
                    button.configure(menu=menu)
                    button.pack(side="left", padx=(0, 4))
                    self._result_widgets.append((button, True))
                if target.get("history_id"):
                    button = ttk.Button(buttons, text="調整", command=lambda h=target["history_id"], p=path: self.on_adjust(h, p))
                    button.pack(side="right")
                    self._result_widgets.append((button, True))
        self._sync_state()

    def _close(self):
        self.on_close()
