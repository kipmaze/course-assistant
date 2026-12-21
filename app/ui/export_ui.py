"""题目与答案导出的界面入口：选择格式、写入导出目录、打开结果。"""

from __future__ import annotations

import os
import tkinter as tk
from tkinter import messagebox, ttk

from ..core.export import export_tasks, resolve_dir
from . import theme


class FormatDialog(tk.Toplevel):
    def __init__(self, parent, title: str = "导出为"):
        super().__init__(parent)
        self.result: str | None = None
        self.title(title)
        self.transient(parent.winfo_toplevel())
        app = getattr(parent, "app", parent)
        theme_name = getattr(app, "theme_name", "dark")
        palette = theme.palette(theme_name)
        self.configure(bg=palette["bg"])
        theme.set_titlebar(self, theme_name == "dark")
        self.resizable(False, False)

        body = ttk.Frame(self, padding=(20, 16))
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="选择导出格式", style="Title.TLabel").pack(anchor="w")
        ttk.Label(body, text="导出目录可在「设置 → 导出目录」里修改，默认桌面。",
                  style="Hint.TLabel").pack(anchor="w", pady=(4, 12))
        ttk.Button(body, text="Word（.docx）",
                   command=lambda: self._choose("docx")).pack(fill="x", pady=4)
        ttk.Button(body, text="PDF", command=lambda: self._choose("pdf")).pack(
            fill="x", pady=4
        )
        ttk.Button(body, text="取消", command=self.destroy).pack(fill="x", pady=(10, 0))

        self.update_idletasks()
        width = max(320, self.winfo_reqwidth())
        height = self.winfo_reqheight()
        x = parent.winfo_rootx() + (parent.winfo_width() - width) // 2
        y = parent.winfo_rooty() + (parent.winfo_height() - height) // 2
        self.geometry(f"{width}x{height}+{max(0, x)}+{max(0, y)}")
        self.grab_set()
        self.wait_window()

    def _choose(self, fmt: str) -> None:
        self.result = fmt
        self.destroy()


def export_task_ids(app, task_ids, parent=None, fmt: str | None = None) -> None:
    ids = [int(i) for i in task_ids]
    owner = parent.winfo_toplevel() if parent is not None else app
    if not ids:
        messagebox.showinfo("导出", "请先在列表里选择要导出的任务。", parent=owner)
        return

    if fmt is None:
        dialog = FormatDialog(parent or app)
        fmt = dialog.result
        if fmt is None:
            return

    directory = resolve_dir(str(app.ctx.cfg.get("export.dir", "") or ""))
    try:
        directory.mkdir(parents=True, exist_ok=True)
        app.set_status("正在导出题目与答案…")
        path = export_tasks(app.ctx.store, ids, fmt, directory)
    except Exception as exc:  # noqa: BLE001 - 导出失败要明确告诉用户原因
        app.set_status("导出失败")
        messagebox.showerror("导出失败", str(exc), parent=owner)
        return

    app.set_status(f"已导出：{path}")
    if messagebox.askyesno("导出完成", f"已导出到：\n{path}\n\n现在打开文件吗？",
                           parent=owner):
        try:
            os.startfile(str(path))
        except OSError as exc:
            messagebox.showwarning("无法打开文件", str(exc), parent=owner)
