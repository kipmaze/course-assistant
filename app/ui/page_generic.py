"""通用答题页：任意 App / 平台，只要屏幕上有题就能自动作答。"""

from __future__ import annotations

import threading
import tkinter as tk
from datetime import datetime
from tkinter import ttk

from ..core.generic_quiz import GenericQuizRunner
from .export_ui import export_task_ids
from .tooltip import HelpButton

USAGE_HELP = (
    "# 准备\n"
    "- 手机用数据线连电脑，手机上点「允许 USB 调试」。\n"
    "- 不管是什么 App，把要做的题停在屏幕上，能看清题干和选项即可。\n"
    "# 开始\n"
    "- 点「开始通用答题」，程序会识屏作答，并自动找「下一题 / 下一页」翻页。\n"
    "- 任何 App 都可以用：学习通、知到、问卷、考试系统或其他题库。\n"
    "# 暂停与提交\n"
    "- 连线、拖拽、低置信度等题会暂停，处理完点「继续」。\n"
    "- 勾选「答完自动提交」时会尝试点提交；不勾选则停在最后一题等你手动提交。"
)


class GenericPage(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, padding=(24, 8, 24, 16))
        self.app = app
        self.ctx = app.ctx
        self.runner = GenericQuizRunner(self.ctx)
        self._last_task_id = 0
        self._running_ui = False
        self._build()

    # --- 界面 ---
    def _build(self) -> None:
        bar = ttk.Frame(self)
        bar.pack(fill="x", pady=(0, 6))
        self.start_btn = ttk.Button(bar, text="开始通用答题", command=self.start,
                                    style="Accent.TButton")
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(bar, text="停止", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=8)
        self.resume_btn = ttk.Button(bar, text="继续（我已处理）",
                                     command=self.resume, state="disabled")
        self.resume_btn.pack(side="left")

        ttk.Label(bar, text="最多作答").pack(side="left", padx=(16, 2))
        self.limit_var = tk.StringVar(
            value=str(self.ctx.cfg.get("generic.max_questions", 0) or 0)
        )
        ttk.Spinbox(bar, from_=0, to=200, width=5,
                    textvariable=self.limit_var).pack(side="left")
        ttk.Label(bar, text="题（0=全部）").pack(side="left", padx=(2, 10))

        ttk.Label(bar, text="最低置信度").pack(side="left")
        self.conf_var = tk.StringVar(
            value=str(self.ctx.cfg.get("generic.min_confidence", 0.5) or 0.5)
        )
        ttk.Spinbox(bar, from_=0, to=1, increment=0.05, width=5,
                    textvariable=self.conf_var).pack(side="left", padx=(2, 10))

        self.auto_var = tk.BooleanVar(
            value=bool(self.ctx.cfg.get("generic.auto_submit", True))
        )
        ttk.Checkbutton(bar, text="答完自动提交", variable=self.auto_var).pack(
            side="left"
        )

        note_row = ttk.Frame(self)
        note_row.pack(fill="x", pady=(0, 4))
        ttk.Label(
            note_row,
            text="任何 App 的题目页都可以；特殊题型或置信度不足会暂停，处理完点「继续」。",
            style="Hint.TLabel",
        ).pack(side="left")
        HelpButton(note_row, USAGE_HELP, self.app, title="通用答题怎么用").pack(
            side="right"
        )
        ttk.Button(note_row, text="去投屏", command=lambda: self.app.open_tab(1)).pack(
            side="right", padx=(0, 8)
        )
        self.export_btn = ttk.Button(note_row, text="导出本次题目与答案",
                                     command=self.export_last, state="disabled")
        self.export_btn.pack(side="right", padx=(0, 8))

        self.status_var = tk.StringVar(
            value="就绪：把题目停在手机屏幕上，点「开始通用答题」。"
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

        extra = ttk.Frame(self)
        extra.pack(fill="x", pady=(6, 0))
        ttk.Button(extra, text="把最后答案填到手机输入框",
                   command=self.fill_phone).pack(side="left")
        ttk.Label(extra, text="适合问答题/填空题手动补填。",
                  style="Hint.TLabel").pack(side="left", padx=8)

    # --- 操作 ---
    def start(self) -> None:
        if self.runner.busy:
            return
        try:
            limit = int(self.limit_var.get() or 0)
        except ValueError:
            limit = 0
        try:
            confidence = float(self.conf_var.get() or 0.5)
        except ValueError:
            confidence = 0.5
        confidence = max(0.0, min(1.0, confidence))
        auto = bool(self.auto_var.get())
        self.ctx.cfg.set("generic.max_questions", max(0, limit))
        self.ctx.cfg.set("generic.min_confidence", confidence)
        self.ctx.cfg.set("generic.auto_submit", auto)
        self.ctx.cfg.save()
        self._set_running(True)
        self._append(
            f"开始通用答题：最多 {limit or '全部'} 题，置信度阈值 {confidence:.2f}，"
            f"自动提交{'开' if auto else '关'}"
        )
        self.runner.start(limit, auto, confidence)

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

    def export_last(self) -> None:
        if self._last_task_id:
            export_task_ids(self.app, [self._last_task_id], self)

    def shutdown(self) -> None:
        self.runner.stop()

    def append_system(self, text: str) -> None:
        """供主窗口把任务花费等汇总信息写进运行日志。"""
        self._append(text)

    def reload_settings(self) -> None:
        """设置页保存后同步到本页，避免下次开始又覆盖设置页的值。"""
        self.limit_var.set(str(self.ctx.cfg.get("generic.max_questions", 0) or 0))
        self.conf_var.set(str(self.ctx.cfg.get("generic.min_confidence", 0.5) or 0.5))
        self.auto_var.set(bool(self.ctx.cfg.get("generic.auto_submit", True)))

    def _set_running(self, running: bool) -> None:
        self._running_ui = running
        self.start_btn.configure(state="disabled" if running else "normal")
        self.stop_btn.configure(state="normal" if running else "disabled")
        if running:
            self.resume_btn.configure(state="disabled")
            try:
                self.progress.start(12)
            except tk.TclError:
                pass
        else:
            self.resume_btn.configure(state="disabled")
            try:
                self.progress.stop()
            except tk.TclError:
                pass
            self.progress.configure(value=0)

    # --- 事件 ---
    def on_event(self, event: dict) -> None:
        topic = event.get("topic")
        if topic == "generic.state":
            state = event.get("state", "")
            self.status_var.set(f"[{state}] {event.get('message', '')}")
            if state == "needs_manual":
                self.resume_btn.configure(state="normal")
            elif state in ("running", "answering", "submitting", "awaiting_submit",
                           "waiting_page"):
                self.resume_btn.configure(state="disabled")
            if state in ("done", "error", "stopped", "paused"):
                self._set_running(False)
        elif topic == "generic.question":
            self._render_question(event)
        elif topic == "generic.progress":
            answered = int(event.get("answered") or 0)
            index = event.get("index") or 0
            self.status_var.set(f"已答 {answered} 题；当前第 {index} 题")
        elif topic == "generic.finished":
            self._set_running(False)
            task_id = int(event.get("task_id") or 0)
            if task_id:
                self._last_task_id = task_id
                self.export_btn.configure(state="normal")
        elif topic == "generic.log":
            self._append(str(event.get("text", "")))
        elif topic == "log":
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
