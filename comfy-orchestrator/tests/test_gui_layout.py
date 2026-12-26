"""No-display layout regressions for low-height Windows desktop screens.

The actual user-visible Tk layout is verified separately on Windows; these
tests cover the geometry and the scrolling / pinned-controls structure.
"""

from __future__ import annotations

import inspect
import unittest
from types import SimpleNamespace

from comfy_orchestrator import gui
from comfy_orchestrator.output_views import ResultView, HistoryView, history_sash_position
from comfy_orchestrator.generation_view import GenerationView


class InitialGeometryTests(unittest.TestCase):
    def test_startup_fits_common_displays_including_768p_and_scaled_desktops(self):
        for width, height in (
            (1920, 1080),
            (1600, 900),
            (1366, 768),
            (1280, 720),
            (1024, 600),
            (800, 600),
        ):
            with self.subTest(screen=(width, height)):
                w, h, x, y, min_w, min_h = gui.initial_window_bounds(width, height)
                self.assertLessEqual(w + x, width)
                self.assertLessEqual(h + y + 40, height)
                self.assertGreaterEqual(x, 0)
                self.assertGreaterEqual(y, 0)
                self.assertLessEqual(min_w, w)
                self.assertLessEqual(min_h, h)

    def test_minimum_window_height_does_not_exceed_display(self):
        _, h, _, _, _, minimum = gui.initial_window_bounds(1366, 768)
        self.assertLessEqual(h, 650)
        self.assertLessEqual(minimum, h)

    def test_preview_subsampling_fits_available_space(self):
        samples = [
            (1024, 1024, 320, 210, 400),
            (768, 1024, 200, 90, 400),
            (512, 512, 1, 1, 220),
        ]
        for width, height, view_w, view_h, cap in samples:
            with self.subTest(source=(width, height), viewport=(view_w, view_h)):
                factor = gui.preview_subsample(width, height, view_w, view_h, cap)
                self.assertGreaterEqual(factor, 1)
                allowed_w = max(80, min(cap, view_w if view_w >= 40 else cap))
                allowed_h = max(80, min(cap, view_h if view_h >= 40 else cap))
                self.assertLessEqual((width + factor - 1) // factor, allowed_w)
                self.assertLessEqual((height + factor - 1) // factor, allowed_h)

    def test_gui_reserves_footer_and_action_controls_before_expanding_content(self):
        source = inspect.getsource(gui.Application._build)
        self.assertLess(
            source.index('footer.pack(side="bottom", fill="x")'),
            source.index('main = ttk.Panedwindow(layout, orient="horizontal")'),
        )
        form_source = inspect.getsource(GenerationView.__init__)
        self.assertLess(
            form_source.index('action_row.pack(side="bottom", fill="x"'),
            form_source.index('form_holder = ttk.Frame(prompt_panel)'),
        )
        history_source = inspect.getsource(HistoryView.__init__)
        result_source = inspect.getsource(ResultView.__init__)
        self.assertLess(
            history_source.index('history_actions.pack(side="bottom"'),
            history_source.index('self.history_table = ttk.Treeview('),
        )
        self.assertLess(
            result_source.index('preview_actions.pack(side="bottom"'),
            result_source.index('self.image_label = ImageViewport('),
        )
        self.assertIn('self.form_canvas.create_window(', form_source)
        self.assertIn('self.form_canvas.configure(yscrollcommand=', form_source)
        self.assertIn('for col in (1, 3):', form_source)
        self.assertIn('preview_meta.pack(side="bottom", fill="x")', result_source)
        self.assertIn('content.add(history_meta, weight=1)', history_source)
        self.assertIn('content.add(table_holder, weight=0)', history_source)
        self.assertIn('selectmode="extended", height=3', history_source)
        self.assertIn('history_actions.columnconfigure(col, weight=1)', history_source)
        self.assertNotIn('second_row.pack', history_source)
        self.assertIn('self.history_menu.add_command', history_source)
        self.assertIn('self.history_image = ImageViewport(', history_source)
        self.assertNotIn('self.root.geometry("1240x910")', source)
        self.assertNotIn('self.root.minsize(960, 760)', source)
        self.assertNotIn('self.logs_panel.pack(fill="x")', source)


class HistoryPreviewLayoutTests(unittest.TestCase):
    def test_sash_reserves_preview_space_at_normal_and_reduced_heights(self):
        for height, chrome in ((600,70),(450,65),(350,70),(270,90),(150,70)):
            with self.subTest(height=height,chrome=chrome):
                available = max(0, height - chrome - 8)
                minimum_list = min(72, available // 3)
                minimum_preview = min(220, available - minimum_list)
                for preferred in (None, 100, 800, 0):
                    position = history_sash_position(height, chrome, preferred)
                    self.assertGreaterEqual(position, minimum_list)
                    self.assertGreaterEqual(available-position, minimum_preview)
        self.assertEqual(history_sash_position(600,70,150),150)
        self.assertEqual(history_sash_position(0,70),0)

    def test_real_history_view_compacts_and_collapses_without_losing_selection(self):
        import tkinter as tk
        import tempfile
        from pathlib import Path
        from unittest.mock import Mock
        from comfy_orchestrator.output_views import HistoryActions
        from comfy_orchestrator.history import HistoryStore
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        try:
            root.geometry("900x560")
            actions = HistoryActions(**{key: Mock() for key in HistoryActions.__dataclass_fields__})
            view = HistoryView(root, actions)
            view.pack(fill="both", expand=True)
            root.update()
            with tempfile.TemporaryDirectory() as folder:
                store = HistoryStore(Path(folder))
                output = store.outputs / "preview.png"
                photo = tk.PhotoImage(master=root, width=128, height=72)
                photo.put("#ffffff", to=(0,0,128,72))
                photo.write(str(output),format="png")
                entry = store.record(prompt_id="preview",workflow_id="wai_t2i_basic",
                                     kind="t2i",request_text="test",parameters={"positive_prompt":"tree","seed":42},
                                     images=[output])
                view.apply_page(store.query_entries(view.query()),entry.id)
                cfg = gui.core.load_config(gui.EXAMPLE)
                view.refresh_selection(cfg["workflows"],working=False,visible=True)
                root.update()
                normal = view.history_image.canvas.winfo_height()
                self.assertGreaterEqual(normal, 180)
                self.assertEqual(view.history_image.path,output)
                self.assertEqual(str(view.history_menu.entrycget(view._history_menu_indices["prompt"],"state")),"normal")
                view.set_busy(True)
                root.update()
                self.assertEqual(view.history_image.canvas.winfo_height(),normal)
                self.assertEqual(str(view.adjust_button.cget("state")),"disabled")
                self.assertEqual(str(view.history_restore_button.cget("state")),"disabled")
                self.assertEqual(str(view.history_menu.entrycget(view._history_menu_indices["request"],"state")),"disabled")
                self.assertEqual(str(view.history_open_button.cget("state")),"normal")
                view.set_history_list_visible(False)
                root.update()
                self.assertGreater(view.history_image.canvas.winfo_height(),normal)
                self.assertEqual(len(view.history_split.panes()),1)
                self.assertEqual(view.selected_entries()[0].id,entry.id)
                self.assertEqual(view.history_image.path,output)
                view.set_history_list_visible(True)
                root.update()
                self.assertEqual(len(view.history_split.panes()),2)
                self.assertEqual(view.selected_entries()[0].id,entry.id)
                self.assertGreaterEqual(view.history_image.canvas.winfo_height(),180)
                view.set_busy(False)
                view.refresh_selection(cfg["workflows"],working=False,visible=True)
                self.assertEqual(str(view.adjust_button.cget("state")),"normal")
                self.assertEqual(str(view.history_menu.entrycget(view._history_menu_indices["request"],"state")),"normal")
        finally:
            root.destroy()


class ScrollingTests(unittest.TestCase):
    class Canvas:
        def __init__(self, first=0.2, last=0.7):
            self.first = first
            self.last = last
            self.scrolled = []
            self.items = []
            self.configured = []

        def yview(self):
            return self.first, self.last

        def yview_scroll(self, amount, unit):
            self.scrolled.append((amount, unit))

        def itemconfigure(self, window, **kwargs):
            self.items.append((window, kwargs))

        def bbox(self, item):
            return (0, 0, 350, 890)

        def configure(self, **kwargs):
            self.configured.append(kwargs)

    def test_scroll_only_when_pointer_is_over_the_form(self):
        form = object()
        child = SimpleNamespace(master=SimpleNamespace(master=form))
        canvas = self.Canvas()
        fake = SimpleNamespace(options_form=form, form_canvas=canvas)

        event = SimpleNamespace(widget=child, num=None, delta=-120)
        self.assertEqual(GenerationView._on_form_mousewheel(fake, event), "break")
        self.assertEqual(canvas.scrolled, [(3, "units")])

        event.widget = SimpleNamespace(master=None)
        self.assertIsNone(GenerationView._on_form_mousewheel(fake, event))
        self.assertEqual(len(canvas.scrolled), 1)

    def test_scroll_fallback_for_linux_mouse_wheel(self):
        form = object()
        child = SimpleNamespace(master=form)
        canvas = self.Canvas()
        fake = SimpleNamespace(options_form=form, form_canvas=canvas)
        event = SimpleNamespace(widget=child, num=4, delta=0)
        self.assertEqual(GenerationView._on_form_mousewheel(fake, event), "break")
        self.assertEqual(canvas.scrolled, [(-3, "units")])

    def test_no_scroll_when_all_settings_already_fit(self):
        form = object()
        child = SimpleNamespace(master=form)
        canvas = self.Canvas(0.0, 1.0)
        fake = SimpleNamespace(options_form=form, form_canvas=canvas)
        self.assertIsNone(
            GenerationView._on_form_mousewheel(
                fake, SimpleNamespace(widget=child, delta=-120, num=None),
            )
        )
        self.assertFalse(canvas.scrolled)

    def test_resize_sets_inner_frame_width_and_scroll_bounds(self):
        canvas = self.Canvas()
        fake = SimpleNamespace(
            form_canvas=canvas, form_window="inner", _sync_form_scrollregion=lambda: None,
        )
        GenerationView._size_form_to_canvas(fake, 450)
        self.assertEqual(canvas.items, [("inner", {"width": 450})])
        GenerationView._sync_form_scrollregion(fake)
        self.assertEqual(canvas.configured, [{"scrollregion": (0, 0, 350, 890)}])

    def test_log_panel_is_hidden_on_start_and_can_be_shown(self):
        class Panel:
            def __init__(self):
                self.last = None
            def pack(self, **kwargs):
                self.last = ("shown", kwargs)
            def pack_forget(self):
                self.last = ("hidden", {})
        class Toggle:
            def __init__(self):
                self.last = None
            def configure(self, **kwargs):
                self.last = kwargs
        fake = SimpleNamespace(
            logs_visible=False, logs_panel=Panel(), log_toggle=Toggle(),
        )
        gui.Application._toggle_logs(fake)
        self.assertTrue(fake.logs_visible)
        self.assertEqual(fake.log_toggle.last["text"], "ログを隠す")
        gui.Application._toggle_logs(fake)
        self.assertFalse(fake.logs_visible)
        self.assertEqual(fake.logs_panel.last[0], "hidden")


if __name__ == "__main__":
    unittest.main()
