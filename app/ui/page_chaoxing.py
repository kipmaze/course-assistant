"""学习通页：一键全自动答题（自动翻题、自动作答、答完自动交卷）。"""

from __future__ import annotations

import threading
import tkinter as tk
from datetime import datetime
from tkinter import ttk

from ..core.chaoxing import ChaoxingRunner
from .export_ui import export_task_ids
from .tooltip import HelpButton

USAGE_HELP = (
    "# 准备\n"
    "- 手机用数据线连电脑，手机上点「允许 USB 调试」。\n"
    "- 打开学习通，进入要做的作业，停在第一题。\n"
    "# 开始\n"
    "- 点「开始全自动答题」，之后不用管。\n"
    "- 勾选自动交卷时，答完会自己交卷。"
)


class ChaoxingPage(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, padding=(24, 8, 24, 16))
        self.app = app
        self.ctx = app.ctx
        self.runner = ChaoxingRunner(self.ctx)
        self._last_task_id = 0
        self._build()

    def _build(self) -> None:
        bar = ttk.Frame(self)
        bar.pack(fill="x", pady=(0, 6))
        self.start_btn = ttk.Button(bar, text="开始全自动答题", command=self.start,
                                    style="Accent.TButton")
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(bar, text="停止", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=8)

        self.auto_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar, text="答完自动交卷（推荐）", variable=self.auto_var).pack(
            side="left", padx=(4, 0)
        )

        ttk.Label(bar, text="本次最多答").pack(side="left", padx=(16, 2))
        self.limit_var = tk.StringVar(value="0")
        ttk.Spinbox(bar, from_=0, to=60, width=4, textvariable=self.limit_var).pack(side="left")
        ttk.Label(bar, text="题（0=全部）").pack(side="left", padx=2)
        HelpButton(bar, USAGE_HELP, self.app, title="学习通怎么用").pack(
            side="right", padx=(8, 0)
        )
        ttk.Button(bar, text="去投屏", command=lambda: self.app.open_tab(1)).pack(side="right")

        self.status_var = tk.StringVar(value="就绪：手机打开作业后，点「开始全自动答题」。")
        ttk.Label(self, textvariable=self.status_var, style="Info.TLabel").pack(
            fill="x", pady=(0, 4)
        )
        self.progress = ttk.Progressbar(self, mode="determinate", maximum=100)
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

        extra = ttk.Frame(self)
        extra.pack(fill="x", pady=(6, 0))
        self.resume_btn = ttk.Button(extra, text="继续（我已在手机上处理完）",
                                     command=self.resume, state="disabled")
        self.resume_btn.pack(side="left")
        ttk.Button(extra, text="把最后答案填到手机输入框", command=self.fill_phone).pack(
            side="left", padx=8
        )
        ttk.Label(extra, text="连线/主观题会暂停，处理完点「继续」。",
                  style="Hint.TLabel").pack(side="left", padx=8)
        ttk.Label(extra, textvariable=self.app.balance_var,
                  style="Hint.TLabel").pack(side="right")
        self.export_btn = ttk.Button(extra, text="导出本次题目与答案",
                                     command=self.export_last, state="disabled")
        self.export_btn.pack(side="right", padx=8)

    # --- 操作 ---
    def start(self) -> None:
        if self.runner.busy:
            return
        try:
            limit = int(self.limit_var.get())
        except ValueError:
            limit = 0
        auto = bool(self.auto_var.get())
        self._append(
            "开始全自动答题：" + ("答完自动交卷" if auto else "答完停在提交页等你手动交卷")
        )
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.resume_btn.configure(state="disabled")
        self.progress.configure(value=0)
        self.runner.start(limit, auto_submit=auto)

    def stop(self) -> None:
        self.runner.stop()
        self._append("已请求停止")

    def resume(self) -> None:
        self.runner.resume()
        self.resume_btn.configure(state="disabled")
        self._append("已继续")

    def fill_phone(self) -> None:
        threading.Thread(target=self._fill_worker, daemon=True).start()

    def _fill_worker(self) -> None:
        ok = self.runner.fill_last_answer()
        if not ok:
            self.app.ui_call(lambda: self._append("填入失败：请确认当前页面有输入框"))

    def shutdown(self) -> None:
        self.runner.stop()

    # --- 事件 ---
    def on_event(self, event: dict) -> None:
        topic = event.get("topic")
        if topic == "chaoxing.state":
            state = event.get("state", "")
            message = event.get("message", "")
            self.status_var.set(f"[{state}] {message}")
            if state in ("needs_manual", "waiting_page"):
                self.resume_btn.configure(state="normal")
            elif state in ("running", "answering", "submitting", "awaiting_submit"):
                self.resume_btn.configure(state="disabled")
            if state == "answering":
                self._set_progress(int(event.get("index") or 0),
                                   int(event.get("total") or 0))
            elif state in ("submitting", "awaiting_submit", "done"):
                self.progress.configure(value=self.progress.cget("maximum"))
        elif topic == "chaoxing.question":
            self._render_question(event)
        elif topic == "chaoxing.finished":
            self.start_btn.configure(state="normal")
            self.stop_btn.configure(state="disabled")
            self.resume_btn.configure(state="disabled")
            self.progress.configure(value=0)
            task_id = int(event.get("task_id") or 0)
            if task_id:
                self._last_task_id = task_id
                self.export_btn.configure(state="normal")
        elif topic == "log":
            self._append(str(event.get("text", "")))

    def export_last(self) -> None:
        if self._last_task_id:
            export_task_ids(self.app, [self._last_task_id], self)

    def append_system(self, text: str) -> None:
        """供主窗口把任务花费等汇总信息写进运行日志。"""
        self._append(text)

    def _set_progress(self, index: int, total: int) -> None:
        if total <= 0:
            return
        self.progress.configure(maximum=total, value=max(0, min(total, index - 1)))

    def _render_question(self, event: dict) -> None:
        notes = event
        options = notes.get("options") or []
        lines = [
            f"第 {notes.get('index')}/{notes.get('total')} 题    "
            f"题型：{notes.get('qtype')}    置信度：{notes.get('confidence')}",
            "",
            str(notes.get("stem", "")),
            "",
        ]
        for option in options:
            lines.append(str(option))
        if options:
            lines.append("")
        lines.append(f"答案：{notes.get('answer', '')}")
        lines.append(f"解析：{notes.get('explanation', '')}")
        self.qtext.configure(state="normal")
        self.qtext.delete("1.0", "end")
        self.qtext.insert("1.0", "\n".join(lines))
        self.qtext.configure(state="disabled")

    def _append(self, text: str) -> None:
        self.log.insert("end", f"{datetime.now():%H:%M:%S}  {text}\n")
        self.log.see("end")
