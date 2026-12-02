"""Reusable, bounded-memory image viewport for history and comparison.

Only the visible source rectangle is resampled into the canvas. A 400% zoom
does not allocate a 16x enlarged full image. No global wheel bindings.
"""
from __future__ import annotations

import math
from pathlib import Path
import tkinter as tk
from tkinter import ttk

from .comparison import Image, ImageOps, ImageTk

MAX_PIXELS = 80_000_000
MAX_VIEW_PIXELS = 12_000_000
ZOOM_MIN = 0.01
ZOOM_MAX = 4.0


def fit_scale(size, view):
    w, h = size
    vw, vh = view
    return min(1.0, max(1, vw) / max(1, w), max(1, vh) / max(1, h))


def clamp_origin(origin, size, view, scale):
    """Center a smaller image, otherwise keep the viewport within its bounds."""
    return tuple((v - s * scale) / 2 if s * scale <= v
                 else min(0.0, max(v - s * scale, x))
                 for x, s, v in zip(origin, size, view))


def anchored_origin(origin, point, old_scale, new_scale):
    return tuple(p - (p - x) * new_scale / old_scale for x, p in zip(origin, point))


class ImageViewport(ttk.Frame):
    """Fit, pixel-size zoom, wheel zoom at pointer, and left/middle drag."""
    def __init__(self, parent, *, height=200, placeholder="画像なし", controls=True,
                 on_zoom=None):
        super().__init__(parent)
        self.path = None
        self._source = self._tk_source = self._photo = None
        self._size = (1, 1)
        self.scale = 1.0
        self.origin = (0.0, 0.0)
        self.fit_mode = True
        self._scheduled = None
        self._drag_start = None
        self._placeholder = placeholder
        self.on_zoom = on_zoom
        if controls:
            bar = ttk.Frame(self)
            bar.pack(side="top", fill="x", pady=(0, 3))
            self.zoom_text = tk.StringVar(master=self, value="—")
            ttk.Button(bar, text="−", width=3, command=lambda: self.step(-1)).pack(side="left")
            ttk.Button(bar, text="+", width=3, command=lambda: self.step(1)).pack(side="left", padx=(3, 0))
            ttk.Button(bar, text="全体", width=5, command=self.fit).pack(side="left", padx=(3, 0))
            ttk.Button(bar, text="等倍", width=5, command=lambda: self.set_zoom(1)).pack(side="left", padx=(3, 0))
            ttk.Label(bar, textvariable=self.zoom_text).pack(side="right", padx=3)
        else:
            self.zoom_text = None
        self.canvas = tk.Canvas(self, width=120, height=height, highlightthickness=0,
                                background="#252D3A")
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", self._schedule)
        self.canvas.bind("<MouseWheel>", self._wheel)
        self.canvas.bind("<Button-4>", lambda e: self._wheel(e, 1))
        self.canvas.bind("<Button-5>", lambda e: self._wheel(e, -1))
        for button in (1, 2):
            self.canvas.bind(f"<ButtonPress-{button}>", self._mark)
            self.canvas.bind(f"<B{button}-Motion>", self._drag)
            self.canvas.bind(f"<ButtonRelease-{button}>", self._release)
        self._schedule()

    def _view(self):
        return max(1, self.canvas.winfo_width()), max(1, self.canvas.winfo_height())

    def _loaded(self):
        return self._source is not None or self._tk_source is not None

    def clear(self, placeholder=None):
        self.path = None
        self._source = self._tk_source = self._photo = None
        self._size = (1, 1)
        self.fit_mode = True
        self._drag_start = None
        self._placeholder = placeholder if placeholder is not None else "画像なし"
        self.canvas.delete("all")
        self._schedule()

    def set_source(self, path, *, placeholder="画像なし"):
        if path is None:
            self.clear(placeholder)
            return False
        path = Path(path)
        if path == self.path and self._loaded():
            return True
        self.clear(placeholder)
        try:
            if not path.is_file():
                raise FileNotFoundError(path)
            if Image is not None:
                with Image.open(path) as source:
                    if source.width * source.height > MAX_PIXELS:
                        raise ValueError("画像が大きすぎます")
                    self._source = ImageOps.exif_transpose(source).convert("RGB")
                self._size = self._source.size
            else:
                self._tk_source = tk.PhotoImage(master=self, file=str(path))
                self._size = self._tk_source.width(), self._tk_source.height()
            self.path = path
            self.fit(notify=False)
            return True
        except (OSError, ValueError, tk.TclError) as exc:
            self.clear("画像ファイルが見つかりません" if isinstance(exc, FileNotFoundError)
                       else "プレビュー非対応")
            return False

    def _notify(self, mode, scale):
        if self.on_zoom is not None:
            self.on_zoom(self, mode, scale)

    def fit(self, *, notify=True):
        if not self._loaded():
            return
        self.fit_mode = True
        self.scale = fit_scale(self._size, self._view())
        self.origin = clamp_origin((0, 0), self._size, self._view(), self.scale)
        self._schedule()
        if notify:
            self._notify("fit", self.scale)

    def set_zoom(self, scale, *, point=None, notify=True):
        if not self._loaded():
            return
        value = float(scale)
        if not math.isfinite(value):
            raise ValueError("表示倍率が不正です")
        scale = min(ZOOM_MAX, max(min(ZOOM_MIN, fit_scale(self._size, self._view())), value))
        view = self._view()
        point = point or (view[0] / 2, view[1] / 2)
        self.origin = clamp_origin(anchored_origin(self.origin, point, self.scale, scale),
                                   self._size, view, scale)
        self.scale, self.fit_mode = scale, False
        self._schedule()
        if notify:
            self._notify("zoom", scale)

    def step(self, direction, point=None):
        if self._tk_source is not None:
            # The Tk-only fallback has discrete 1/n and integer scales.
            if self.scale < 1:
                divisor = max(1, round(1 / self.scale) + (-1 if direction > 0 else 1))
                value = 1 / divisor
            elif self.scale == 1 and direction < 0:
                value = 0.5
            else:
                value = self.scale + (1 if direction > 0 else -1)
        else:
            value = self.scale * (1.25 if direction > 0 else 0.8)
        self.set_zoom(value, point=point)

    def _wheel(self, event, direction=None):
        direction = direction if direction is not None else (1 if event.delta > 0 else -1)
        if self._loaded():
            self.step(direction, (event.x, event.y))
        return "break"

    def _mark(self, event):
        self._drag_start = (event.x, event.y, self.origin)
        self.canvas.configure(cursor="fleur")

    def _drag(self, event):
        if self._loaded() and self._drag_start is not None:
            x, y, origin = self._drag_start
            self.origin = clamp_origin((origin[0] + event.x - x, origin[1] + event.y - y),
                                       self._size, self._view(), self.scale)
            self._schedule()

    def _release(self, _event):
        self._drag_start = None
        self.canvas.configure(cursor="")

    def _schedule(self, _event=None):
        if self._scheduled is None:
            self._scheduled = self.after_idle(self._render)

    def _render(self):
        self._scheduled = None
        if not self.winfo_exists():
            return
        vw, vh = self._view()
        self.canvas.delete("all")
        self._photo = None
        if not self._loaded():
            if self._placeholder:
                self.canvas.create_text(vw / 2, vh / 2, text=self._placeholder, fill="#d0d5dd")
            if self.zoom_text is not None:
                self.zoom_text.set("—")
            return
        if self.fit_mode:
            self.scale = fit_scale(self._size, (vw, vh))
        self.origin = clamp_origin(self.origin, self._size, (vw, vh), self.scale)
        w, h = self._size
        ox, oy = self.origin
        scale = self.scale
        try:
            if self._source is not None:
                # Destination rectangle intersected with the viewport; source
                # box maps that rectangle back to the original pixels.
                x0, y0 = max(0, math.ceil(ox)), max(0, math.ceil(oy))
                x1, y1 = min(vw, math.floor(ox + w * scale)), min(vh, math.floor(oy + h * scale))
                if x1 <= x0 or y1 <= y0:
                    return
                dw, dh = x1 - x0, y1 - y0
                if dw * dh > MAX_VIEW_PIXELS:
                    raise ValueError("表示領域が大きすぎます")
                box = (max(0, (x0 - ox) / scale), max(0, (y0 - oy) / scale),
                       min(w, (x1 - ox) / scale), min(h, (y1 - oy) / scale))
                rendered = self._source.resize((dw, dh), Image.Resampling.LANCZOS, box=box)
                self._photo = ImageTk.PhotoImage(rendered, master=self)
                self.canvas.create_image(x0, y0, anchor="nw", image=self._photo)
            else:
                # Dependency fallback: integer Tk scaling. Avoid oversized
                # allocations; the normal launcher installs Pillow.
                if scale < 1:
                    divisor = max(1, math.ceil(1 / scale))
                    self._photo = self._tk_source.subsample(divisor, divisor)
                    actual = 1 / divisor
                else:
                    factor = max(1, round(scale))
                    if w * h * factor * factor > MAX_PIXELS:
                        raise ValueError("表示倍率が大きすぎます")
                    self._photo = self._tk_source.zoom(factor)
                    actual = factor
                self.scale = actual
                self.origin = clamp_origin(self.origin, self._size, (vw, vh), actual)
                self.canvas.create_image(*self.origin, anchor="nw", image=self._photo)
            if self.zoom_text is not None:
                self.zoom_text.set(f"{self.scale:.0%}")
        except (OSError, ValueError, tk.TclError):
            self.canvas.create_text(vw / 2, vh / 2, text="画像を表示できません", fill="#d0d5dd")

    def destroy(self):
        if self._scheduled is not None:
            self.after_cancel(self._scheduled)
            self._scheduled = None
        self._source = self._tk_source = self._photo = None
        super().destroy()
