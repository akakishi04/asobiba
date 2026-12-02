"""Independent result and history views. All operations are injected commands."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable
from pathlib import Path
import tkinter as tk
import base64
from tkinter import ttk

from .video_preview import VideoPreview
from .image_viewport import ImageViewport
from .output_collection import IMAGE_EXTENSIONS, is_video_output
from .history import HistoryEntry, HistoryQuery, HistoryPage, history_display_key
from .history_thumbnails import ThumbnailLoader
from .image_adjust import can_adjust, image_file
from .history_presentation import history_row, history_summary, history_can_replay, history_action_state


@dataclass(frozen=True)
class ResultActions:
    open_image: Callable
    open_outputs: Callable
    show_prompt: Callable
    use_material: Callable
    adjust: Callable


class ResultView(ttk.Frame):
    def __init__(self, master, actions: ResultActions):
        super().__init__(master, padding=8)
        self.image_paths: list[Path] = []
        self.adjustment_available = False
        self._busy = False
        self.preview_photo = None
        self.result_info = tk.StringVar(master=self, value="")
        preview_actions = ttk.Frame(self)
        preview_actions.pack(side="bottom", fill="x", pady=(5, 0))
        preview_meta = ttk.Frame(self)
        preview_meta.pack(side="bottom", fill="x")
        self.image_label = ImageViewport(self, height=240, placeholder="生成結果なし")
        self.image_label.pack(fill="both", expand=True)
        self.result_video = VideoPreview(self, height=240)
        ttk.Label(preview_meta, textvariable=self.result_info, wraplength=350).pack(anchor="w", pady=(3, 4))
        self.images_list = tk.Listbox(
            preview_meta, height=2, exportselection=False, font=("Meiryo UI", 9),
        )
        # Show a file chooser only when multiple outputs exist.
        self.images_list.bind("<<ListboxSelect>>", self.show_selected_image)
        row = ttk.Frame(preview_actions)
        row.pack(fill="x")
        for col in range(3):
            row.columnconfigure(col, weight=1)
        self.open_button = ttk.Button(row, text="開く", command=actions.open_image, state="disabled")
        self.open_button.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        ttk.Button(row, text="保存先", command=actions.open_outputs).grid(row=0, column=1, sticky="ew", padx=(0, 4))
        self.result_prompt_button = ttk.Button(row, text="プロンプト", command=actions.show_prompt, state="disabled")
        self.result_prompt_button.grid(row=0, column=2, sticky="ew")
        self.result_tools = ttk.Frame(preview_actions)
        self.material_button = ttk.Button(self.result_tools, text="素材として使用…", command=actions.use_material)
        self.material_button.pack(side="left", fill="x", expand=True)
        self.adjust_button = ttk.Button(self.result_tools, text="調整する", command=actions.adjust)

    def set_adjustment_available(self, enabled):
        self.adjustment_available = bool(enabled)
        self._sync_adjust_button()

    def _sync_adjust_button(self):
        if self.adjustment_available and image_file(self.selected_path()):
            if not self.adjust_button.winfo_manager():
                self.adjust_button.pack(side="left", fill="x", expand=True, padx=(4, 0))
            self.adjust_button.configure(state="disabled" if self._busy else "normal")
        else:
            self.adjust_button.pack_forget()

    def set_video(self, path: Path | None) -> None:
        self.result_video.set_source(path)
        if path is not None:
            self.image_label.pack_forget()
            self.result_video.pack(fill="both", expand=True)
        else:
            self.result_video.pack_forget()
            if not self.image_label.winfo_manager():
                self.image_label.pack(fill="both", expand=True)

    def show_selected_image(self, _event=None) -> None:
        selected = self.images_list.curselection()
        if selected and selected[0] < len(self.image_paths):
            self.display_image(self.image_paths[selected[0]])

    def display_image(self, path: Path) -> None:
        self._sync_adjust_button()
        self.set_video(path if is_video_output(path) else None)
        if path.is_file() and (path.suffix.lower() in IMAGE_EXTENSIONS or is_video_output(path)):
            self.result_tools.pack(fill="x", pady=(5, 0))
        else:
            self.result_tools.pack_forget()
        if is_video_output(path):
            self.preview_photo = None
            self.image_label.clear("動画")
            self.result_info.set(path.name if len(self.image_paths) == 1 else "")
            return
        self.image_label.set_source(path)
        self.result_info.set(path.name if len(self.image_paths) == 1 else "")

    def selected_path(self):
        selected = self.images_list.curselection()
        index = selected[0] if selected else 0
        return self.image_paths[index] if index < len(self.image_paths) else None

    def mark_prompt_available(self):
        self.result_prompt_button.configure(state="normal")

    def show_outputs(self, images):
        self.adjustment_available = False
        self.adjust_button.pack_forget()
        self.image_paths = list(images)
        self.images_list.delete(0, "end")
        for file in self.image_paths:
            self.images_list.insert("end", file.name)
        if len(self.image_paths) > 1:
            self.images_list.pack(fill="x", pady=(0, 5))
        else:
            self.images_list.pack_forget()
        if self.image_paths:
            self.images_list.selection_set(0)
            self.display_image(self.image_paths[0])
            self.open_button.configure(state="normal")
        else:
            self.set_video(None)
            self.preview_photo = None
            self.image_label.clear("出力なし")
            self.result_info.set("")
            self.result_tools.pack_forget()
            self.open_button.configure(state="disabled")

    def set_busy(self, busy):
        self._busy = busy
        self.result_video.set_enabled(not busy)
        self.material_button.configure(state="disabled" if busy else "normal")
        self._sync_adjust_button()


@dataclass(frozen=True)
class HistoryActions:
    select: Callable
    restore: Callable
    open_output: Callable
    restore_request: Callable
    compare: Callable
    replay: Callable
    show_prompt: Callable
    refresh: Callable
    restore_character: Callable
    use_material: Callable
    change_flags: Callable
    adjust: Callable


def history_sash_position(height, chrome, preferred=None):
    """Reserve useful preview height before allocating extra history rows.

    chrome is the measured non-image height (summary and zoom/transport bars).
    At very small window sizes share the remaining space, rather than requiring
    a minimum size that pushes actions below the screen.
    """
    space = max(0, int(height) - max(0, int(chrome)) - 8)
    minimum_list = min(72, space // 3)
    minimum_preview = min(220, max(0, space - minimum_list))
    maximum_list = max(minimum_list, space - minimum_preview)
    desired = min(160, int(height * 0.28)) if preferred is None else int(preferred)
    return min(maximum_list, max(minimum_list, desired))


class HistoryView(ttk.Frame):
    def __init__(self, master, actions: HistoryActions):
        super().__init__(master, padding=8)
        self.history_entries: dict[str, HistoryEntry] = {}
        self._group_members = {}
        self._history_selection_key = None
        self._history_preview_key = None
        self.history_preview_photo = None
        self.on_selection = actions.select
        self.on_refresh = actions.refresh
        self._history_offset = 0
        self._history_total = 0
        self._history_page_size = 50
        self._query_pending = None
        self._history_read_pending = False
        self._busy = False
        self._thumb_loader = ThumbnailLoader()
        self._thumb_timer = None
        self._thumb_key = None
        self._thumb_photos = {}
        self._thumb_visible = False
        self._history_layout_job = None
        self._preferred_history_list_height = None
        self._history_list_visible = True
        history_actions = ttk.Frame(self)
        history_actions.pack(side="bottom", fill="x", pady=(5, 0))
        self.history_filters = ttk.Frame(self)
        self.history_filters.pack(fill="x")
        filter_bar = ttk.Frame(self.history_filters)
        filter_bar.pack(fill="x", pady=(0, 3))
        self.search_text = tk.StringVar(master=self, value="")
        ttk.Entry(filter_bar, textvariable=self.search_text, width=16).pack(side="left", fill="x", expand=True)
        self.kind_filter = tk.StringVar(master=self, value="すべて")
        kinds = ("すべて", "画像", "単発動画", "連続動画", "動画フレーム", "旧履歴")
        box = ttk.Combobox(filter_bar, textvariable=self.kind_filter, values=kinds, width=9, state="readonly")
        box.pack(side="left", padx=(4, 0))
        self.favorite_filter = tk.BooleanVar(master=self, value=False)
        ttk.Checkbutton(filter_bar, text="★", variable=self.favorite_filter).pack(side="left", padx=4)
        self.thumbnail_mode = tk.BooleanVar(master=self, value=False)
        ttk.Checkbutton(filter_bar, text="サムネイル", variable=self.thumbnail_mode,
                        command=self._toggle_thumbnails).pack(side="left")
        pages = ttk.Frame(self.history_filters)
        pages.pack(fill="x", pady=(0, 3))
        self.group_comparisons = tk.BooleanVar(master=self, value=True)
        ttk.Checkbutton(pages, text="比較をまとめる", variable=self.group_comparisons).pack(side="left", padx=(0, 4))
        self.archive_filter = tk.BooleanVar(master=self, value=False)
        ttk.Checkbutton(pages, text="非表示", variable=self.archive_filter).pack(side="left")
        self.favorite_button = ttk.Button(pages, text="★追加", state="disabled",
                                          command=lambda: actions.change_flags("favorite"))
        self.favorite_button.pack(side="left", padx=(4, 0))
        self.archive_button = ttk.Button(pages, text="非表示にする", state="disabled",
                                         command=lambda: actions.change_flags("archived"))
        self.archive_button.pack(side="left", padx=(4, 0))
        self.next_page = ttk.Button(pages, text="›", width=3, state="disabled", command=lambda: self._page(1))
        self.next_page.pack(side="right")
        self.page_text = tk.StringVar(master=self, value="0件")
        ttk.Label(pages, textvariable=self.page_text).pack(side="right", padx=4)
        self.prev_page = ttk.Button(pages, text="‹", width=3, state="disabled", command=lambda: self._page(-1))
        self.prev_page.pack(side="right")
        self._oldest_first = False
        for variable in (self.search_text, self.kind_filter, self.favorite_filter, self.archive_filter,
                         self.group_comparisons):
            variable.trace_add("write", self._filter_changed)

        history_columns = ("date", "workflow", "seed")
        content = ttk.Panedwindow(self, orient="vertical")
        content.pack(fill="both", expand=True)
        table_holder = ttk.Frame(content)
        history_meta = ttk.Frame(content)
        self.history_split, self.history_table_holder = content, table_holder
        self.history_meta = history_meta
        # Only the preview pane grows by default. Reserve vertical space
        # explicitly after Tk has measured the available area.
        content.add(table_holder, weight=0)
        content.add(history_meta, weight=1)
        content.bind("<Configure>", self._schedule_history_layout, add="+")
        content.bind("<Map>", self._schedule_history_layout, add="+")
        content.bind("<ButtonRelease-1>", self._remember_history_sash, add="+")
        self.history_table = ttk.Treeview(
            table_holder, columns=history_columns, show="tree headings",
            selectmode="extended", height=3,
        )
        ttk.Style(self).configure("HistoryThumb.Treeview", rowheight=54)
        self.history_table.heading("#0", text="プロンプト")
        self.history_table.column("#0", width=160, minwidth=90, stretch=True)
        self.history_table.heading("date", text="日時 ↓", command=self._sort_date)
        self.history_table.column("date", width=94, minwidth=80, stretch=False)
        self.history_table.heading("workflow", text="種別")
        self.history_table.column("workflow", width=62, minwidth=54, stretch=False)
        self.history_table.heading("seed", text="Seed")
        self.history_table.column("seed", width=82, minwidth=65, stretch=False)
        history_y = ttk.Scrollbar(table_holder, orient="vertical", command=self.history_table.yview)
        history_x = ttk.Scrollbar(table_holder, orient="horizontal", command=self.history_table.xview)
        self.history_table.configure(yscrollcommand=history_y.set, xscrollcommand=history_x.set)
        self.history_table.grid(row=0, column=0, sticky="nsew")
        history_y.grid(row=0, column=1, sticky="ns")
        history_x.grid(row=1, column=0, sticky="ew")
        table_holder.columnconfigure(0, weight=1)
        table_holder.rowconfigure(0, weight=1)
        self.history_table.bind("<<TreeviewSelect>>", actions.select)
        self.history_table.bind("<Double-1>", lambda e: self._double_click(e, actions))

        self.history_details = tk.StringVar(value="")
        self.history_header = ttk.Frame(history_meta)
        self.history_header.pack(fill="x", pady=(2, 3))
        # A long model/checkpoint name must not consume extra preview rows.
        self.history_summary_label = ttk.Label(
            self.history_header, textvariable=self.history_details, width=1,
            anchor="w", style="Muted.TLabel")
        self.history_summary_label.pack(side="left", fill="x", expand=True)
        self.history_list_toggle = ttk.Button(
            self.history_header, text="一覧を隠す", command=self._toggle_history_list,
            style="Compact.TButton")
        self.history_list_toggle.pack(side="right", padx=(4, 0))
        self.history_image = ImageViewport(history_meta, height=240, placeholder="履歴画像")
        self.history_image.pack(fill="both", expand=True, pady=(0, 2))
        self.history_video = VideoPreview(history_meta, height=240)
        # Keep the same one-row toolbar even when generation is busy or
        # selection changes. Infrequent operations remain in the menu.
        self.history_open_button = ttk.Button(history_actions, text="開く", command=actions.open_output,
                                              state="disabled", style="Compact.TButton")
        self.adjust_button = ttk.Button(history_actions, text="調整する", command=actions.adjust,
                                        state="disabled", style="Compact.TButton")
        self.history_compare_button = ttk.Button(history_actions, text="比較", command=actions.compare,
                                                 state="disabled", style="Compact.TButton")
        self.history_restore_button = ttk.Button(history_actions, text="設定復元", command=actions.restore,
                                                 state="disabled", style="Compact.TButton")
        self.history_more = ttk.Menubutton(history_actions, text="その他…", width=7)
        self.history_menu = tk.Menu(self.history_more, tearoff=False)
        self.history_more.configure(menu=self.history_menu)
        self._history_menu_indices = {}
        for key, label, command in (
            ("request", "プロンプト復元", actions.restore_request),
            ("character", "キャラ特徴復元", actions.restore_character),
            ("prompt", "詳細・実行プロンプト", actions.show_prompt),
            ("use_as_source", "素材として使用…", actions.use_material),
            ("same_seed", "同Seed再生成", lambda: actions.replay(new_seed=False)),
            ("new_seed", "別Seed再生成", lambda: actions.replay(new_seed=True)),
            ("refresh", "履歴を更新", actions.refresh),
        ):
            self.history_menu.add_command(label=label, command=command,
                                          state="normal" if key == "refresh" else "disabled")
            self._history_menu_indices[key] = self.history_menu.index("end")
        self._history_primary_actions = {
            "open": self.history_open_button, "adjust": self.adjust_button,
            "compare": self.history_compare_button, "restore": self.history_restore_button,
        }
        for col, button in enumerate((*self._history_primary_actions.values(), self.history_more)):
            history_actions.columnconfigure(col, weight=1)
            button.grid(row=0, column=col, sticky="ew", padx=(0, 3) if col < 4 else 0)
        self._schedule_history_layout()

    def _history_chrome_height(self):
        player = self.history_video if self.history_video.winfo_manager() else self.history_image
        surface = self.history_video.surface if player is self.history_video else self.history_image.canvas
        return (self.history_header.winfo_reqheight() + 7
                + max(0, player.winfo_reqheight() - surface.winfo_reqheight()))

    def _schedule_history_layout(self, _event=None):
        if self._history_layout_job is None:
            self._history_layout_job = self.after_idle(self._layout_history_panes)

    def _layout_history_panes(self):
        self._history_layout_job = None
        split = self.history_split
        if not self._history_list_visible or not split.winfo_ismapped() or split.winfo_height() <= 1:
            return
        desired = history_sash_position(split.winfo_height(), self._history_chrome_height(),
                                        self._preferred_history_list_height)
        if abs(split.sashpos(0) - desired) > 2:
            split.sashpos(0, desired)

    def _remember_history_sash(self, _event=None):
        if self._history_list_visible and self.history_split.winfo_ismapped():
            self._preferred_history_list_height = self.history_split.sashpos(0)
            self._schedule_history_layout()

    def set_history_list_visible(self, visible):
        """Collapse only presentation, never selection or stored history."""
        visible = bool(visible)
        if visible == self._history_list_visible:
            return
        self._history_list_visible = visible
        if visible:
            self.history_filters.pack(before=self.history_split, fill="x")
            self.history_split.insert(0, self.history_table_holder, weight=0)
            self.history_list_toggle.configure(text="一覧を隠す")
        else:
            if self.history_split.winfo_ismapped():
                self._preferred_history_list_height = self.history_split.sashpos(0)
            self.history_split.forget(self.history_table_holder)
            self.history_filters.pack_forget()
            self.history_list_toggle.configure(text="一覧を表示")
            self._stop_thumbnails()
        self._schedule_history_layout()
        if visible:
            self._refresh_thumbnails()

    def _toggle_history_list(self):
        self.set_history_list_visible(not self._history_list_visible)

    def _set_history_action_states(self, actions):
        for key, button in self._history_primary_actions.items():
            state = "normal" if actions.get(key, False) else "disabled"
            if str(button.cget("state")) != state:
                button.configure(state=state)
        for key, index in self._history_menu_indices.items():
            state = "normal" if key == "refresh" or actions.get(key, False) else "disabled"
            if str(self.history_menu.entrycget(index, "state")) != state:
                self.history_menu.entryconfigure(index, state=state)

    def _double_click(self, event, actions):
        if self.history_table.identify_region(event.x, event.y) not in ("tree", "cell"):
            return
        row = self.history_table.identify_row(event.y)
        if row in self._group_members:
            self.history_table.selection_set(row)
            actions.compare()
            return "break"
        if row in self.history_entries:
            actions.restore()

    def selected_comparison_group(self):
        if self._history_read_pending:
            return None
        selected = self.history_table.selection()
        if len(selected) == 1 and selected[0] in self._group_members:
            return selected[0][2:]
        return None

    def _toggle_thumbnails(self):
        enabled = self.thumbnail_mode.get()
        self.history_table.configure(style="HistoryThumb.Treeview" if enabled else "Treeview")
        self._stop_thumbnails(clear=True)
        self._refresh_thumbnails()

    def _stop_thumbnails(self, *, clear=False):
        self._thumb_loader.cancel()
        if self._thumb_timer is not None:
            self.after_cancel(self._thumb_timer)
            self._thumb_timer = None
        self._thumb_key = None
        if clear:
            for row_id in (*self.history_entries, *self._group_members):
                if self.history_table.exists(row_id):
                    self.history_table.item(row_id, image="")
            self._thumb_photos.clear()

    def _refresh_thumbnails(self):
        if (not self.thumbnail_mode.get() or not self._thumb_visible
                or not self._history_list_visible or self._busy or self._history_read_pending):
            if self._thumb_timer is not None:
                self._stop_thumbnails()
            return
        items = tuple((entry.id, entry.first_image) for entry in self.history_entries.values()
                      if entry.first_image is not None)
        items += tuple((key, rows[0].first_image) for key, rows in self._group_members.items()
                       if rows[0].first_image is not None)
        if items == self._thumb_key:
            return
        self._stop_thumbnails(clear=True)
        self._thumb_key = items
        if items:
            self._thumb_loader.request(items)
            self._thumb_timer = self.after(50, self._poll_thumbnails)

    def _poll_thumbnails(self):
        self._thumb_timer = None
        finished = False
        for row_id, raw in self._thumb_loader.drain():
            if row_id is None:
                finished = True
                continue
            if (raw is None or (row_id not in self.history_entries and row_id not in self._group_members)
                    or not self.history_table.exists(row_id)):
                continue
            try:
                photo = tk.PhotoImage(master=self, data=base64.b64encode(raw), format="png")
                self._thumb_photos[row_id] = photo
                self.history_table.item(row_id, image=photo)
            except tk.TclError:
                pass
        if not finished:
            self._thumb_timer = self.after(80, self._poll_thumbnails)

    def destroy(self):
        if self._history_layout_job is not None:
            self.after_cancel(self._history_layout_job)
            self._history_layout_job = None
        if self._query_pending is not None:
            self.after_cancel(self._query_pending)
            self._query_pending = None
        self._stop_thumbnails(clear=True)
        super().destroy()

    def query(self):
        kinds = {"すべて": "all", "画像": "image", "単発動画": "video",
                 "連続動画": "continuous", "動画フレーム": "frame", "旧履歴": "legacy"}
        return HistoryQuery(self.search_text.get().strip()[:1000], kinds[self.kind_filter.get()],
                            self.favorite_filter.get(), self.archive_filter.get(),
                            self._oldest_first, self._history_offset, self._history_page_size,
                            self.group_comparisons.get())

    def _filter_changed(self, *_args):
        self._history_offset = 0
        self._history_read_pending = True
        self._stop_thumbnails()
        # Old rows remain visible while reading, but cannot be acted on after
        # the search changed. Deselect immediately; latest result wins.
        self.history_table.selection_remove(*self.history_table.selection())
        self.on_selection()
        self.favorite_button.configure(state="disabled")
        self.archive_button.configure(state="disabled")
        self.prev_page.configure(state="disabled")
        self.next_page.configure(state="disabled")
        if self._query_pending is not None:
            self.after_cancel(self._query_pending)
        self._query_pending = self.after(250, self._refresh_query)

    def _refresh_query(self):
        self._query_pending = None
        self.on_refresh(scan_legacy=False)

    def _sort_date(self):
        self._oldest_first = not self._oldest_first
        self.history_table.heading("date", text="日時 ↑" if self._oldest_first else "日時 ↓")
        self._filter_changed()

    def _page(self, direction):
        offset = self._history_offset + direction * self._history_page_size
        if 0 <= offset < self._history_total:
            self._history_offset = offset
            self._history_read_pending = True
            self._stop_thumbnails()
            self.history_table.selection_remove(*self.history_table.selection())
            self.on_selection()
            self.prev_page.configure(state="disabled")
            self.next_page.configure(state="disabled")
            self.on_refresh(scan_legacy=False)

    def apply_page(self, page, select_id=None):
        if not isinstance(page, HistoryPage):
            self.apply_entries(page, select_id)
            return
        if page.query != self.query():
            return
        self._history_read_pending = False
        self._history_offset, self._history_total = page.offset, page.total
        start = page.offset + 1 if page.total else 0
        self.page_text.set(f"{start}–{page.offset + page.display_count} / {page.total}件")
        self.prev_page.configure(state="normal" if page.offset else "disabled")
        self.next_page.configure(state="normal" if page.offset + page.display_count < page.total else "disabled")
        self.apply_entries(page.entries, select_id)
        if not page.entries:
            self.history_details.set("該当する素材がありません")

    def apply_entries(self, entries, select_id: str | None = None) -> None:
        """Preserve leaf identity, selection, and user-expanded comparison groups."""
        table = self.history_table
        old_selected = tuple(table.selection())
        old_entries, old_groups = self.history_entries, self._group_members
        new_entries = {entry.id: entry for entry in entries}
        grouped = self.group_comparisons.get()
        groups, order = {}, []
        for entry in entries:
            key = history_display_key(entry) if grouped and entry.comparison_group_id else entry.id
            if key not in order:
                order.append(key)
            if key != entry.id:
                groups.setdefault(key, []).append(entry)
        self.history_entries, self._group_members = new_entries, groups
        for key, members in groups.items():
            first = members[0]
            _, values = history_row(first)
            request = first.request_text.replace("\n", " ").strip()[:60] or "(プロンプトなし)"
            title = f"比較 ({len(members)}件) · {request}"
            values = (values[0], "比較", values[2])
            if not table.exists(key):
                table.insert("", "end", iid=key, text=title, values=values, open=False)
            else:
                table.item(key, text=title, values=values)
        # Reparent surviving leaves before deleting outdated parent groups.
        for entry in entries:
            parent = history_display_key(entry) if grouped and entry.comparison_group_id else ""
            title, values = history_row(entry)
            if parent:
                model = history_summary(entry).split("  ·  ")
                title = ("★ " if entry.favorite else "") + " / ".join(model[:1] + [
                    Path(entry.parameters["checkpoint_model"]).name
                    if isinstance(entry.parameters.get("checkpoint_model"), str) else entry.workflow_id
                ])
            if not table.exists(entry.id):
                table.insert(parent, "end", iid=entry.id, text=title, values=values)
            else:
                if table.parent(entry.id) != parent:
                    table.move(entry.id, parent, "end")
                if old_entries.get(entry.id) != entry or bool(old_groups) != bool(groups):
                    table.item(entry.id, text=title, values=values)
                elif parent:
                    table.item(entry.id, text=title, values=values)
        for key in old_entries.keys() - new_entries.keys():
            if table.exists(key):
                table.delete(key)
        for key in old_groups.keys() - groups.keys():
            if table.exists(key):
                table.delete(key)
        for key, members in groups.items():
            table.set_children(key, *(entry.id for entry in members))
        if tuple(table.get_children()) != tuple(order):
            table.set_children("", *order)
        requested = (select_id,) if select_id else old_selected
        available = tuple(key for key in requested if key in new_entries or key in groups)
        if select_id and select_id in new_entries:
            parent = table.parent(select_id)
            if parent:
                table.item(parent, open=True)
        if available != tuple(table.selection()):
            table.selection_set(*available)
        if select_id and available:
            table.see(available[0])
        if old_selected != available or old_groups != groups or any(
                old_entries.get(key) != new_entries.get(key) for key in available):
            self._history_selection_key = None
            self._history_preview_key = None
        self.on_selection()
        if not entries:
            self.history_details.set("まだ保存された生成結果がありません")

    def selected_entries(self) -> list[HistoryEntry]:
        if getattr(self, "_history_read_pending", False):
            return []
        selection = self.history_table.selection()
        # Group rows are navigation, not individual generation records.
        # Never apply a destructive/restore action to a subset of a mixed selection.
        if any(key in self._group_members for key in selection):
            return []
        return [self.history_entries[key] for key in selection if key in self.history_entries]

    def set_video(self, path: Path | None) -> None:
        self.history_video.set_source(path)
        if path is not None:
            self.history_image.pack_forget()
            self.history_video.pack(fill="both", expand=True, pady=(0, 2))
        else:
            self.history_video.pack_forget()
            if not self.history_image.winfo_manager():
                self.history_image.pack(fill="both", expand=True, pady=(0, 2))
        self._schedule_history_layout()

    def refresh_selection(self, workflows, *, working, visible) -> None:
        # Only decode thumbnails when their tab is visible and generation idle.
        if hasattr(self, "_thumb_loader"):
            self._thumb_visible = visible
            self._refresh_thumbnails()
        if not visible:
            return
        selected = self.selected_entries()
        group = self.selected_comparison_group()
        if hasattr(self, "favorite_button"):
            all_favorite = bool(selected) and all(entry.favorite for entry in selected)
            self.favorite_button.configure(text="★解除" if all_favorite else "★追加",
                                           state="normal" if selected and not working else "disabled")
            all_archived = bool(selected) and all(entry.archived for entry in selected)
            self.archive_button.configure(text="履歴に戻す" if all_archived else "非表示にする",
                                          state="normal" if selected and not working else "disabled")
        selection_key = (tuple(entry.id for entry in selected), group, working)
        if getattr(self, "_history_selection_key", None) == selection_key:
            return
        self._history_selection_key = selection_key
        actions = history_action_state(selected, workflows, working=working)
        replay = history_can_replay(selected, workflows, working=working)
        actions.update(same_seed=replay, new_seed=replay,
                       adjust=bool(len(selected) == 1 and not working and can_adjust(selected[0], workflows)),
                       compare=bool(not working and (actions["compare"] or group)))
        self._set_history_action_states(actions)
        if group:
            members = self._group_members["g:" + group]
            self.set_video(None)
            self._history_preview_key = None
            self.history_details.set(f"比較グループ · {len(members)}件（展開で個別画像、比較で全結果）")
            self.history_image.set_source(members[0].first_image)
            return
        if not selected:
            self.set_video(None)
            self._history_preview_key = None
            self.history_details.set("")
            self.history_image.clear("")
            self.history_preview_photo = None
            return
        if len(selected) > 1:
            self.set_video(None)
            self._history_preview_key = None
            self.history_details.set(f"{len(selected)}件選択中")
            self.history_image.clear("")
            self.history_preview_photo = None
            return

        entry = selected[0]
        self.history_details.set(history_summary(entry))
        image = entry.first_image
        exists = image is not None and image.is_file()
        preview_key = (entry.id, image, exists)
        if getattr(self, "_history_preview_key", None) == preview_key:
            return
        self._history_preview_key = preview_key
        self.set_video(image if exists and is_video_output(image) else None)
        if not exists:
            self.history_preview_photo = None
            self.history_image.clear("画像ファイルが見つかりません")
            return
        if is_video_output(image):
            self.history_preview_photo = None
            self.history_image.clear("動画")
            return
        self.history_image.set_source(image)

    def set_busy(self, busy):
        self.history_video.set_enabled(not busy)
        self._busy = busy
        if busy:
            self._stop_thumbnails()
            self.favorite_button.configure(state="disabled")
            self.archive_button.configure(state="disabled")
            for key in ("adjust", "restore", "compare"):
                self._history_primary_actions[key].configure(state="disabled")
            for key in ("same_seed", "new_seed", "request", "character", "use_as_source"):
                self.history_menu.entryconfigure(self._history_menu_indices[key], state="disabled")
        # A visible selection must re-evaluate action availability when the
        # task ends, even if no selection event arrived while it was busy.
        self._history_selection_key = None
