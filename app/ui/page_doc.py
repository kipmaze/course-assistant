"""文档答题页：读取 Word / PDF 作业，批量给出全部题目的答案。"""

from __future__ import annotations

import os
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, ttk

from ..core.doc_quiz import DocQuizRunner
from .export_ui import export_task_ids
from .tooltip import HelpButton

USAGE_HELP = (
    "# 适用场景\n"
    "- 作业以 Word（.docx）或 PDF 文件发布，题目不在网页里。\n"
    "- 扫描版 PDF 需要先转成可复制文字的 PDF，或另存为 Word。\n"
    "# 步骤\n"
    "- 点「选择文档」，选中下载到电脑上的作业文件。\n"
    "- 点「开始作答」，程序会提取文字、自动拆题并逐题给出答案。\n"
    "- 右侧显示题干、选项、答案和解析；可导出 Word / PDF。\n"
    "# 说明\n"
    "- 文档答题只给答案，不会修改原文件，也不会填回手机。\n"
    "- 连线、拖拽、作图等题型会给出文字参考。"
)


class DocPage(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, padding=(24, 8, 24, 16))
        self.app = app
        self.ctx = app.ctx
        self.runner = DocQuizRunner(self.ctx)
        self._last_task_id = 0
        self._running_ui = False
        self._build()

    # --- 界面 ---
    def _build(self) -> None:
        bar = ttk.Frame(self)
        bar.pack(fill="x", pady=(0, 6))
        ttk.Button(bar, text="选择文档", command=self.pick_file).pack(side="left")
        self.start_btn = ttk.Button(bar, text="开始作答", command=self.start,
                                    style="Accent.TButton", state="disabled")
        self.start_btn.pack(side="left", padx=8)
        self.stop_btn = ttk.Button(bar, text="停止", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left")

        ttk.Label(bar, text="最多作答").pack(side="left", padx=(16, 2))
        self.limit_var = tk.StringVar(value="0")
        ttk.Spinbox(bar, from_=0, to=500, width=5,
                    textvariable=self.limit_var).pack(side="left")
        ttk.Label(bar, text="题（0=全部）").pack(side="left", padx=(2, 10))

        self.open_btn = ttk.Button(bar, text="打开原文档", command=self.open_file,
                                   state="disabled")
        self.open_btn.pack(side="right")

        note_row = ttk.Frame(self)
        note_row.pack(fill="x", pady=(0, 4))
        ttk.Label(
            note_row,
            text="支持 .docx / .pdf / .txt / .md；扫描版 PDF 需先转成可复制文字的版本。",
            style="Hint.TLabel",
        ).pack(side="left")
        HelpButton(note_row, USAGE_HELP, self.app, title="文档答题怎么用").pack(
            side="right"
        )
        self.export_btn = ttk.Button(note_row, text="导出本次题目与答案",
                                     command=self.export_last, state="disabled")
        self.export_btn.pack(side="right", padx=(0, 8))

        self.file_var = tk.StringVar(value="尚未选择文档")
        ttk.Label(self, textvariable=self.file_var, style="Info.TLabel").pack(
            fill="x", pady=(0, 4)
        )

        self.status_var = tk.StringVar(
            value="就绪：选择 Word / PDF 作业后，点「开始作答」。"
        )
        status_row = ttk.Frame(self)
        status_row.pack(fill="x", pady=(0, 4))
        ttk.Label(status_row, textvariable=self.status_var,
                  style="Info.TLabel").pack(side="left", fill="x", expand=True)
        ttk.Label(status_row, textvariable=self.app.balance_var,
                  style="Hint.TLabel").pack(side="right")

        self.progress = ttk.Progressbar(self, mode="indeterminate")
        self.progress.pack(fill="x", pady=(0, 6))

        panes = ttk.Panedwindow(self, orient="vertical")
        panes.pack(fill="both", expand=True)

        top = ttk.LabelFrame(panes, text="当前题目")
        self.qtext = tk.Text(top, height=12, wrap="word")
        self.qtext.pack(fill="both", expand=True, padx=8, pady=6)
        self.qtext.configure(state="disabled")
        panes.add(top, weight=3)

        bottom = ttk.LabelFrame(panes, text="运行日志")
        self.log = tk.Text(bottom, height=8, wrap="word")
        self.log.pack(fill="both", expand=True, padx=8, pady=6)
        panes.add(bottom, weight=2)

    # --- 操作 ---
    def pick_file(self) -> None:
        path = filedialog.askopenfilename(
            parent=self,
            title="选择作业文档",
            filetypes=[
                ("作业文档", "*.docx *.pdf *.txt *.md"),
                ("Word", "*.docx"),
                ("PDF", "*.pdf"),
                ("文本", "*.txt *.md"),
                ("所有文件", "*.*"),
            ],
        )
        if not path:
            return
        self._path = Path(path)
        self.file_var.set(f"已选择：{path}")
        self.start_btn.configure(state="normal")
        self.open_btn.configure(state="normal")
        self._append(f"已选择文档：{Path(path).name}")

    def start(self) -> None:
        if self.runner.busy:
            return
        path = getattr(self, "_path", None)
        if path is None or not Path(path).exists():
            self._append("请先选择文档")
            return
        try:
            limit = int(self.limit_var.get() or 0)
        except ValueError:
            limit = 0
        self._set_running(True)
        self._append(f"开始文档答题：最多 {limit or '全部'} 题")
        self.runner.start(str(path), max(0, limit))

    def stop(self) -> None:
        self.runner.stop()
        self._append("已请求停止")

    def open_file(self) -> None:
        path = getattr(self, "_path", None)
        if path and Path(path).exists():
            try:
                os.startfile(str(path))
            except OSError as exc:
                self._append(f"打开失败：{exc}")

    def export_last(self) -> None:
        if self._last_task_id:
            export_task_ids(self.app, [self._last_task_id], self)

    def shutdown(self) -> None:
        self.runner.stop()

    def append_system(self, text: str) -> None:
        """供主窗口把任务花费等汇总信息写进运行日志。"""
        self._append(text)

    def _set_running(self, running: bool) -> None:
        self._running_ui = running
        self.start_btn.configure(state="disabled" if running else "normal")
        self.stop_btn.configure(state="normal" if running else "disabled")
        if running:
            try:
                self.progress.start(12)
            except tk.TclError:
                pass
        else:
            try:
                self.progress.stop()
            except tk.TclError:
                pass
            self.progress.configure(value=0)

    # --- 事件 ---
    def on_event(self, event: dict) -> None:
        topic = event.get("topic")
        if topic == "doc.state":
            state = event.get("state", "")
            self.status_var.set(f"[{state}] {event.get('message', '')}")
            if state in ("done", "error", "stopped", "paused"):
                self._set_running(False)
        elif topic == "doc.question":
            self._render_question(event)
        elif topic == "doc.progress":
            answered = int(event.get("answered") or event.get("index") or 0)
            self.status_var.set(f"已给出 {answered} 题答案")
        elif topic == "doc.finished":
            self._set_running(False)
            task_id = int(event.get("task_id") or 0)
            if task_id:
                self._last_task_id = task_id
                self.export_btn.configure(state="normal")
        elif topic == "doc.log":
            self._append(str(event.get("text", "")))

    def _render_question(self, event: dict) -> None:
        options = event.get("options") or []
        lines = [
            f"第 {event.get('index')} 题"
            f"    题型：{event.get('qtype')}"
            f"    置信度：{event.get('confidence')}",
            "",
            str(event.get("stem", "")),
            "",
        ]
        for option in options:
            lines.append(str(option))
        if options:
            lines.append("")
        lines.append(f"答案：{event.get('answer', '')}")
        lines.append(f"解析：{event.get('explanation', '')}")
        self.qtext.configure(state="normal")
        self.qtext.delete("1.0", "end")
        self.qtext.insert("1.0", "\n".join(lines))
        self.qtext.configure(state="disabled")

    def _append(self, text: str) -> None:
        self.log.insert("end", f"{datetime.now():%H:%M:%S}  {text}\n")
        self.log.see("end")
