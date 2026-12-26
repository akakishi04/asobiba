"""Modal Qwen Image scene editor. Only the Tk thread touches widgets."""
from functools import partial
from queue import Empty, Queue
from threading import Thread
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from . import scene
from .torii_setup import HOME


class SceneWindow(tk.Toplevel):
    def __init__(self, parent, instruction, image, apply):
        super().__init__(parent)
        self.title("Qwen Image ｜ 要素別プロンプト")
        self.transient(parent)
        self.grab_set()
        self.busy = False
        self.protocol("WM_DELETE_WINDOW", lambda: None if self.busy else self.destroy())
        self.mode = "edit" if image else "generate"
        self.rows = {}
        self.buttons = []
        self.columnconfigure(2, weight=1)
        self.rowconfigure(15, weight=1)
        self.geometry(f"{min(940,self.winfo_screenwidth()-50)}x{min(730,self.winfo_screenheight()-100)}")
        top = ttk.Frame(self)
        top.grid(row=0, columnspan=5, sticky="ew", pady=5)
        ttk.Label(top, text="編集" if image else "新規生成").pack(side="left", padx=8)

        def button(parent, label, command):
            item = ttk.Button(parent, text=label, command=command)
            self.buttons.append(item)
            return item

        if image:
            button(top, "元画像を解析", lambda: self.load(image)).pack(side="left")
        button(top, "別画像から全項目", lambda: self.load()).pack(side="left")
        self.status = ttk.Label(top, text="解析は任意です。変更内容は指示欄に入力してください")
        self.status.pack(side="left", padx=8)
        self.instruction = ScrolledText(self, height=3, wrap="word", undo=True)
        self.instruction.grid(row=1, columnspan=5, sticky="ew", padx=6)
        self.instruction.insert("1.0", instruction)
        ttk.Label(self, text="人物番号は左から順に対応します。別画像の人物順が異なる場合は番号を修正してください。").grid(
            row=2, columnspan=5, sticky="w", padx=6)
        for i, (key, title) in enumerate(scene.FIELDS.items(), 3):
            ttk.Label(self, text=title).grid(row=i, column=0, sticky="w", padx=6)
            action = ttk.Combobox(self, values=scene.ACTIONS, width=6, state="readonly")
            action.current(0)
            action.grid(row=i, column=1)
            value = ttk.Entry(self)
            value.grid(row=i, column=2, sticky="ew", padx=5)
            self.rows[key] = (action, value)
            button(self, "画像参照", partial(self.load, None, key)).grid(row=i, column=3)
            button(self, "再解析", partial(self.retry, key)).grid(row=i, column=4)
        self.sources = {}
        bar = ttk.Frame(self)
        bar.grid(row=14, columnspan=5, sticky="ew", pady=4)
        button(bar, "英文に統合", self.merge).pack(side="left", padx=6)
        button(bar, "プロンプト欄へ反映（直接使用）", lambda: self.commit(apply)).pack(side="right")
        self.output = ScrolledText(self, height=5, wrap="word", undo=True)
        self.output.grid(row=15, columnspan=5, sticky="nsew", padx=6, pady=4)
        self.image = image
        saved = getattr(parent, "_scene_draft", None)
        if saved and saved[:2] == (image, instruction):
            _, _, self.last, sources = saved
            self.sources = sources.copy()
            self.instruction.delete("1.0", "end")
            self.instruction.insert("1.0", self.last[0])
            for key, (action, value) in self.last[1].items():
                self.rows[key][0].set(action)
                self.rows[key][1].insert(0, value)
            self.output.insert("1.0", instruction)

    def run(self, task, finish, label):
        self.busy = True
        self.status.configure(text=label)
        for b in self.buttons:
            b.configure(state="disabled")
        for a, v in self.rows.values():
            a.configure(state="disabled")
            v.configure(state="disabled")
        self.instruction.configure(state="disabled")
        results = Queue()

        def work():
            try:
                results.put((task(), None))
            except Exception as error:
                results.put((None, str(error)))

        def poll():
            try:
                result, error = results.get_nowait()
            except Empty:
                self.after(100, poll)
                return
            self.busy = False
            for b in self.buttons:
                b.configure(state="normal")
            for a, v in self.rows.values():
                a.configure(state="readonly")
                v.configure(state="normal")
            self.instruction.configure(state="normal")
            self.status.configure(text="失敗" if error is not None else "完了")
            if error is not None:
                messagebox.showerror("要素別プロンプト", error, parent=self)
            else:
                finish(result)

        Thread(target=work, daemon=True).start()
        self.after(100, poll)

    def retry(self, key):
        if key in self.sources:
            self.load(self.sources[key], key, True)
        else:
            self.load(None, key, True)

    def load(self, path=None, key=None, refresh=False):
        path = path or filedialog.askopenfilename(parent=self, filetypes=[("Images", "*.png *.jpg *.jpeg *.webp")])
        if not path:
            return
        if not key and any(v.get() for _, v in self.rows.values()) and not messagebox.askyesno(
                "再読み込み", "現在の全要素を置き換えますか？", parent=self):
            return

        def fill(data):
            for name, text in scene.columns(data).items():
                if key and key != name:
                    continue
                self.sources[name] = path
                action, value = self.rows[name]
                value.delete(0, "end")
                value.insert(0, text)
                if not refresh:
                    action.set("参照" if key else "自動")

        self.run(partial(scene.observe, HOME, path, refresh, key), fill, "ToriiGate 解析中…")

    def inputs(self):
        return self.instruction.get("1.0", "end-1c"), {
            k: (a.get(), v.get()) for k, (a, v) in self.rows.items()}

    def merge(self):
        instruction, rows = self.inputs()
        try:
            fields = scene.plan(rows)
        except ValueError as error:
            return messagebox.showerror("要素別プロンプト", str(error), parent=self)

        def show(prompt):
            self.last = (instruction, rows)
            self.output.delete("1.0", "end")
            self.output.insert("1.0", prompt)

        self.run(partial(scene.compose, HOME, self.mode, instruction, fields), show, "Qwen 統合中…")

    def commit(self, apply):
        text = self.output.get("1.0", "end-1c").strip()
        if not text or self.inputs() != getattr(self, "last", None):
            return messagebox.showinfo("要素別プロンプト", "先に英文に統合してください", parent=self)
        self.master._scene_draft = (self.image, text, self.last, self.sources.copy())
        apply(text)
        self.destroy()
