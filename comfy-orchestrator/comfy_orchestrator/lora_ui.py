"""Compact, modal LoRA stack editor shared by generation and refinement."""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk, messagebox

from . import image_loras
from .parameters import OrchestratorError


def choose_loras(parent, family, current, inventory):
    """Return a validated stack, or None on cancel. No model loading or inference."""
    current = image_loras.normalize_stack(current, family)
    installed = tuple(dict.fromkeys(inventory or ()))
    # Existing selections remain visible when the server inventory has changed.
    names = ("", *dict.fromkeys((*installed, *(row["filename"] for row in current))))
    window = tk.Toplevel(parent)
    window.title("LoRA · " + image_loras.LABELS[family])
    window.transient(parent)
    window.resizable(True, False)
    form = ttk.Frame(window, padding=12)
    form.pack(fill="both", expand=True)
    form.columnconfigure(0, weight=1)
    ttk.Label(form, text="互換系列を確認して選択してください。上から順に適用。").grid(
        row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
    for col, text in enumerate(("LoRAファイル", "Model", "CLIP")):
        ttk.Label(form, text=text).grid(row=1, column=col, sticky="w", padx=(0, 6))
    rows = []
    for i in range(image_loras.MAX_LORAS):
        existing = current[i] if i < len(current) else {}
        filename = tk.StringVar(window, value=existing.get("filename", ""))
        model = tk.StringVar(window, value=str(existing.get("strength_model", 0.8)))
        clip = tk.StringVar(window, value=str(existing.get("strength_clip", 0)))
        ttk.Combobox(form, textvariable=filename, values=names, state="readonly", width=44).grid(
            row=i + 2, column=0, sticky="ew", padx=(0, 6), pady=3)
        ttk.Entry(form, textvariable=model, width=7).grid(row=i + 2, column=1, padx=(0, 6))
        ttk.Entry(form, textvariable=clip, width=7).grid(row=i + 2, column=2)
        rows.append((filename, model, clip))
    note = "CLIP 0 = モデルのみ。空欄 = 未使用。高速化LoRAのSteps/CFGは配布元指定に合わせてください。"
    if not installed:
        note = "LoRAが未検出です。モデル更新後に選択してください。既存設定の解除は可能です。"
    ttk.Label(form, text=note, wraplength=490, style="Muted.TLabel").grid(
        row=6, column=0, columnspan=3, sticky="w", pady=(8, 6))
    result = None

    def accept():
        nonlocal result
        try:
            stack = []
            for filename, model, clip in rows:
                name = filename.get()
                if not name:
                    continue
                stack.append({"family": family, "filename": name, "strength_model": float(model.get()),
                              "strength_clip": float(clip.get())})
            result = image_loras.normalize_stack(stack, family)
        except (ValueError, OrchestratorError) as exc:
            messagebox.showerror("LoRA設定", str(exc), parent=window)
            return
        window.destroy()

    buttons = ttk.Frame(form)
    buttons.grid(row=7, column=0, columnspan=3, sticky="ew")
    ttk.Button(buttons, text="全解除", command=lambda: [name.set("") for name, _, _ in rows]).pack(side="left")
    ttk.Button(buttons, text="適用", command=accept).pack(side="right")
    ttk.Button(buttons, text="キャンセル", command=window.destroy).pack(side="right", padx=6)
    window.protocol("WM_DELETE_WINDOW", window.destroy)
    window.grab_set()
    parent.wait_window(window)
    return result
