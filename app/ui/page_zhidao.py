"""知到页：识屏确认课程 → 生成预览 → 编辑/删除 → 批量发布 → 自动核对。"""

from __future__ import annotations

import tkinter as tk
from datetime import datetime
from tkinter import messagebox, ttk

from ..core.zhidao import MODES, ZhidaoRunner
from ..core.zhidao_quiz import ZhidaoQuizRunner
from . import theme as ui_theme
from .export_ui import export_task_ids
from .tooltip import HelpButton

QA_HELP = (
    "# 准备\n"
    "- 手机用数据线连电脑，手机上点「允许 USB 调试」。\n"
    "- 打开知到，进入课程的「问答」列表（能看到 热门/最新）。\n"
    "# 开始\n"
    "- 选好模式和数量，点「一键全自动」；课程名留空会自动识别。\n"
    "- 勾选「发布前先看预览」时，程序生成后会停下，等你确认再发布。\n"
    "# 回答顺序\n"
    "- 逐条处理「最新」：每次只取最新一题，答完再看最新；没有新题就取下面一题。\n"
    "- 只生成预览时，回答只生成最新 1 条。"
)

QUIZ_HELP = (
    "# 准备\n"
    "- 手机用数据线连电脑，手机上点「允许 USB 调试」。\n"
    "- 打开知到，进入「掌握度」或「作业/考试」的题目页，停在任意一题。\n"
    "# 开始\n"
    "- 点「开始作答」：自动识题、作答、翻下一页；问答题填完直接下一题。\n"
    "- 低置信度或特殊题型会暂停，处理完点「继续」。\n"
    "# 提交\n"
    "- 答完停在提交页，由你手动提交；作业/掌握度在开关打开时才自动提交。\n"
    "- 考试永不自动提交（即使开关开着也不生效）。"
)

STATUS_TEXT = {
    "pending": "待发布",
    "sensitive": "敏感词",
    "POSTED": "已发布",
    "BLOCKED": "被屏蔽",
    "EMPTY": "空发布",
    "NOBTN": "无回答入口",
    "failed": "失败",
    "skipped": "已跳过",
}
KIND_TEXT = {"question": "提问", "answer": "回答"}
MODE_BY_LABEL = {label: key for key, label in MODES.items()}


class ZhidaoPage(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, padding=(24, 8, 24, 16))
        self.app = app
        self.ctx = app.ctx
        self.runner = ZhidaoRunner(self.ctx)
        self.quiz = ZhidaoQuizRunner(self.ctx)
        self.items: dict[int, dict] = {}
        self._last_quiz_task_id = 0
        self._running_ui = False
        self._quiz_running_ui = False
        self._build()

    # --- 界面 ---
    def _build(self) -> None:
        tabs = ttk.Notebook(self)
        tabs.pack(fill="both", expand=True)
        qa_frame = ttk.Frame(tabs, padding=8)
        quiz_frame = ttk.Frame(tabs, padding=8)
        tabs.add(qa_frame, text="问答发布")
        tabs.add(quiz_frame, text="题目作答")
        self._build_qa(qa_frame)
        self._build_quiz(quiz_frame)

    def _build_qa(self, root) -> None:
        bar = ttk.Frame(root)
        bar.pack(fill="x", pady=(0, 6))

        ttk.Label(bar, text="模式").pack(side="left")
        self.mode_var = tk.StringVar(value=MODES["both"])
        mode = ttk.Combobox(bar, textvariable=self.mode_var, state="readonly", width=11,
                            values=list(MODES.values()))
        mode.pack(side="left", padx=(4, 12))
        mode.bind("<<ComboboxSelected>>", lambda _e: self._sync_mode())

        ttk.Label(bar, text="课程").pack(side="left")
        self.course_var = tk.StringVar(value="")
        ttk.Entry(bar, textvariable=self.course_var, width=18).pack(side="left", padx=4)
        self.identify_btn = ttk.Button(bar, text="重新识别", command=self.identify)
        self.identify_btn.pack(side="left")

        ttk.Label(bar, text="提问").pack(side="left", padx=(12, 2))
        self.qty_q = tk.StringVar(value="5")
        self.q_spin = ttk.Spinbox(bar, from_=0, to=30, width=4, textvariable=self.qty_q)
        self.q_spin.pack(side="left")
        ttk.Label(bar, text="回答").pack(side="left", padx=(10, 2))
        self.qty_a = tk.StringVar(value="5")
        self.a_spin = ttk.Spinbox(bar, from_=0, to=30, width=4, textvariable=self.qty_a)
        self.a_spin.pack(side="left")

        self.preview_first = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="发布前先给我看预览", variable=self.preview_first).pack(
            side="left", padx=(12, 0)
        )

        actions = ttk.Frame(root)
        actions.pack(fill="x", pady=(0, 6))
        self.auto_btn = ttk.Button(actions, text="一键全自动", command=self.auto_start,
                                   style="Accent.TButton")
        self.auto_btn.pack(side="left")
        self.generate_btn = ttk.Button(actions, text="只生成预览", command=self.generate)
        self.generate_btn.pack(side="left", padx=6)
        self.publish_btn = ttk.Button(actions, text="发布预览里的内容", command=self.publish,
                                      state="disabled")
        self.publish_btn.pack(side="left")
        self.stop_btn = ttk.Button(actions, text="停止", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=6)
        ttk.Button(actions, text="编辑选中", command=self.edit_selected).pack(
            side="left", padx=(16, 4)
        )
        ttk.Button(actions, text="删除选中", command=self.delete_selected).pack(side="left")
        ttk.Button(actions, text="清空预览", command=self.clear).pack(side="left", padx=4)
        HelpButton(actions, QA_HELP, self.app, title="知到问答怎么用").pack(
            side="right", padx=(8, 0)
        )
        ttk.Button(actions, text="去投屏", command=lambda: self.app.open_tab(1)).pack(
            side="right"
        )

        self.status_var = tk.StringVar(
            value="就绪：手机打开课程问答页，点「一键全自动」。"
        )
        status_row = ttk.Frame(root)
        status_row.pack(fill="x", pady=(0, 6))
        ttk.Label(status_row, textvariable=self.status_var,
                  style="Info.TLabel").pack(side="left", fill="x", expand=True)
        ttk.Label(status_row, textvariable=self.app.balance_var,
                  style="Hint.TLabel").pack(side="right")

        panes = ttk.Panedwindow(root, orient="vertical")
        panes.pack(fill="both", expand=True)

        table_box = ttk.LabelFrame(panes, text="生成内容（双击可编辑；敏感词条目不会发布）")
        columns = ("no", "kind", "title", "content", "status")
        titles = {"no": "序号", "kind": "类型", "title": "标题/定位", "content": "内容",
                  "status": "状态"}
        widths = {"no": 46, "kind": 60, "title": 230, "content": 480, "status": 120}
        self.tree = ttk.Treeview(table_box, columns=columns, show="headings", height=10)
        scale = ui_theme.current_scale(self)
        for col in columns:
            self.tree.heading(col, text=titles[col])
            self.tree.column(col, width=int(widths[col] * scale), anchor="w",
                             stretch=(col in ("title", "content")))
        scroll = ttk.Scrollbar(table_box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True, padx=(8, 0), pady=6)
        scroll.pack(side="right", fill="y", pady=6, padx=(0, 6))
        self.tree.bind("<Double-1>", lambda _e: self.edit_selected())
        panes.add(table_box, weight=3)

        log_box = ttk.LabelFrame(panes, text="运行日志")
        self.log = tk.Text(log_box, height=8, wrap="word")
        self.log.pack(fill="both", expand=True, padx=8, pady=6)
        panes.add(log_box, weight=2)

        self._sync_mode()
        self._refresh_buttons()

    def _build_quiz(self, root) -> None:
        bar = ttk.Frame(root)
        bar.pack(fill="x", pady=(0, 6))
        self.quiz_start_btn = ttk.Button(bar, text="开始作答", command=self.quiz_start,
                                         style="Accent.TButton")
        self.quiz_start_btn.pack(side="left")
        self.quiz_stop_btn = ttk.Button(bar, text="停止", command=self.quiz_stop,
                                        state="disabled")
        self.quiz_stop_btn.pack(side="left", padx=8)
        self.quiz_resume_btn = ttk.Button(bar, text="继续（我已处理）",
                                          command=self.quiz_resume, state="disabled")
        self.quiz_resume_btn.pack(side="left")

        ttk.Label(bar, text="最多作答").pack(side="left", padx=(16, 2))
        self.quiz_limit_var = tk.StringVar(
            value=str(self.ctx.cfg.get("quiz.max_questions", 0) or 0)
        )
        ttk.Spinbox(bar, from_=0, to=200, width=5,
                    textvariable=self.quiz_limit_var).pack(side="left")
        ttk.Label(bar, text="题（0=全部）").pack(side="left", padx=(2, 10))

        ttk.Label(bar, text="最低置信度").pack(side="left")
        self.quiz_conf_var = tk.StringVar(
            value=str(self.ctx.cfg.get("quiz.min_confidence", 0.5) or 0.5)
        )
        ttk.Spinbox(bar, from_=0, to=1, increment=0.05, width=5,
                    textvariable=self.quiz_conf_var).pack(side="left", padx=(2, 10))

        self.quiz_auto_var = tk.BooleanVar(
            value=bool(self.ctx.cfg.get("quiz.auto_submit", False))
        )
        ttk.Checkbutton(bar, text="答完自动提交（仅作业/掌握度）",
                        variable=self.quiz_auto_var).pack(side="left")

        note_row = ttk.Frame(root)
        note_row.pack(fill="x", pady=(0, 4))
        ttk.Label(
            note_row,
            text="考试永不自动提交（自动提交开关对考试无效）。",
            style="Hint.TLabel",
        ).pack(side="left")
        self.quiz_export_btn = ttk.Button(note_row, text="导出本次题目与答案",
                                          command=self.export_last_quiz,
                                          state="disabled")
        self.quiz_export_btn.pack(side="right")
        ttk.Button(note_row, text="去投屏",
                   command=lambda: self.app.open_tab(1)).pack(side="right", padx=(0, 8))
        HelpButton(note_row, QUIZ_HELP, self.app,
                   title="知到题目作答怎么用").pack(side="right", padx=(0, 8))

        self.quiz_status_var = tk.StringVar(
            value="就绪：手机打开题目页后，点「开始作答」。"
        )
        quiz_status_row = ttk.Frame(root)
        quiz_status_row.pack(fill="x", pady=(0, 4))
        ttk.Label(quiz_status_row, textvariable=self.quiz_status_var,
                  style="Info.TLabel").pack(side="left", fill="x", expand=True)
        ttk.Label(quiz_status_row, textvariable=self.app.balance_var,
                  style="Hint.TLabel").pack(side="right")
        self.quiz_progress = ttk.Progressbar(root, mode="indeterminate")
        self.quiz_progress.pack(fill="x", pady=(0, 6))

        panes = ttk.Panedwindow(root, orient="vertical")
        panes.pack(fill="both", expand=True)

        top = ttk.LabelFrame(panes, text="当前题目")
        self.quiz_text = tk.Text(top, height=10, wrap="word")
        self.quiz_text.pack(fill="both", expand=True, padx=8, pady=6)
        self.quiz_text.configure(state="disabled")
        panes.add(top, weight=3)

        log_box = ttk.LabelFrame(panes, text="运行日志")
        self.quiz_log = tk.Text(log_box, height=8, wrap="word")
        self.quiz_log.pack(fill="both", expand=True, padx=8, pady=6)
        panes.add(log_box, weight=2)

    def _sync_mode(self) -> None:
        mode = MODE_BY_LABEL.get(self.mode_var.get(), "question")
        self.q_spin.configure(state="normal" if mode in ("question", "both") else "disabled")
        self.a_spin.configure(state="normal" if mode in ("answer", "both") else "disabled")

    # --- 操作 ---
    def auto_start(self) -> None:
        if self.runner.busy:
            return
        if self.quiz.busy:
            messagebox.showinfo("题目作答运行中", "请先停止题目作答。")
            return
        mode = MODE_BY_LABEL.get(self.mode_var.get(), "question")
        course = self.course_var.get().strip()
        try:
            q_count = int(self.qty_q.get()) if mode in ("question", "both") else 0
            a_count = int(self.qty_a.get()) if mode in ("answer", "both") else 0
        except ValueError:
            messagebox.showinfo("数量不对", "提问数和回答数请填整数。")
            return
        if q_count + a_count <= 0:
            messagebox.showinfo("数量为 0", "请至少生成一条提问或回答。")
            return
        preview = bool(self.preview_first.get())
        self._set_running(True)
        if preview:
            self._append("已选择先看预览：生成后会停下，确认后再点「发布预览里的内容」")
            if a_count > 0:
                self._append("回答按逐条模式：本次预览只生成最新 1 条")
            self.runner.start_generate(mode, course, q_count, a_count)
            return
        if mode == "answer":
            self._append(f"逐条回答最新问题：目标 {a_count} 条")
            self._append("每次只取最新一题，答完再看最新；没有新题就取下面一题")
        elif mode == "both":
            self._append(f"先提问 {q_count} 条，再逐条回答最新问题 {a_count} 条")
        else:
            self._append(f"一键全自动开始：{MODES[mode]}，提问 {q_count} 条")
        self._append("接下来会自动识别课程、生成内容、发布并核对，不用再点其它按钮")
        self.runner.start_auto(mode, course, q_count, a_count, confirm_each=False)

    def identify(self) -> None:
        if self.runner.busy:
            return
        if self.quiz.busy:
            messagebox.showinfo("题目作答运行中", "请先停止题目作答。")
            return
        self._set_running(True)
        self._append("开始识屏识别课程…")
        self.runner.identify_course()

    def generate(self) -> None:
        if self.runner.busy:
            return
        if self.quiz.busy:
            messagebox.showinfo("题目作答运行中", "请先停止题目作答。")
            return
        mode = MODE_BY_LABEL.get(self.mode_var.get(), "question")
        course = self.course_var.get().strip()
        try:
            q_count = int(self.qty_q.get()) if mode in ("question", "both") else 0
            a_count = int(self.qty_a.get()) if mode in ("answer", "both") else 0
        except ValueError:
            messagebox.showinfo("数量不对", "提问数和回答数请填整数。")
            return
        if q_count + a_count <= 0:
            messagebox.showinfo("数量为 0", "请至少生成一条提问或回答。")
            return
        self._set_running(True)
        self._append(f"只生成预览：{MODES[mode]}，提问 {q_count} 条，回答 {a_count} 条")
        if a_count > 0:
            self._append("回答按逐条模式：本次预览只生成最新 1 条")
        self.runner.start_generate(mode, course, q_count, a_count)

    def publish(self) -> None:
        if self.runner.busy:
            return
        if self.quiz.busy:
            messagebox.showinfo("题目作答运行中", "请先停止题目作答。")
            return
        pending = [item for item in self.items.values() if item.get("status") == "pending"]
        if not pending:
            messagebox.showinfo("没有可发布内容", "预览里没有待发布条目。敏感词条目请先编辑改写。")
            return
        q_count = sum(1 for item in pending if item["kind"] == "question")
        a_count = len(pending) - q_count
        if not messagebox.askyesno(
            "确认发布",
            f"将把预览里的 {len(pending)} 条发布到知到"
            f"（提问 {q_count} 条，回答 {a_count} 条）。\n\n"
            "只发布问答，不包含交卷动作；发布过程中可以点「停止」。\n是否开始？",
        ):
            return
        self._set_running(True)
        self._append(f"开始发布 {len(pending)} 条")
        self.runner.start_publish([dict(item) for item in self.items.values()], False)
        self.publish_btn.configure(state="disabled")

    def stop(self) -> None:
        self.runner.stop()
        self._append("已请求停止，当前条目处理完后退出")

    def edit_selected(self) -> None:
        item = self._selected()
        if not item:
            return
        if item.get("status") not in ("pending", "sensitive"):
            messagebox.showinfo("不能编辑", "已发布或已跳过的条目不能再改，避免重复发布。")
            return
        EditDialog(self, item, self._save_item)

    def _save_item(self, uid: int, title: str, content: str) -> None:
        item = self.items.get(uid)
        if not item:
            return
        item["title"] = title.strip() or content.strip()[:20]
        item["content"] = content.strip()
        word = self.runner.sensitive_hit(item["content"])
        if word:
            item["status"] = "sensitive"
            item["note"] = f"含敏感词：{word}"
        elif item["status"] == "sensitive":
            item["status"] = "pending"
            item["note"] = ""
        self._render_row(item)
        self._refresh_buttons()

    def delete_selected(self) -> None:
        item = self._selected()
        if not item:
            return
        if item.get("status") not in ("pending", "sensitive"):
            messagebox.showinfo("不能删除", "已发布的条目不能删除。")
            return
        self.items.pop(int(item["uid"]), None)
        self.tree.delete(str(item["uid"]))
        self._refresh_buttons()

    def clear(self) -> None:
        if self.runner.busy:
            return
        if self.items and not messagebox.askyesno("清空预览", "确定清空当前预览？"):
            return
        self.items.clear()
        self.tree.delete(*self.tree.get_children())
        self._refresh_buttons()

    def shutdown(self) -> None:
        self.runner.stop()
        self.quiz.stop()

    # --- 题目作答 ---
    def quiz_start(self) -> None:
        if self.quiz.busy:
            return
        if self.runner.busy:
            messagebox.showinfo("问答任务运行中", "问答发布还没结束，请先停止再开始题目作答。")
            return
        try:
            limit = int(self.quiz_limit_var.get() or 0)
        except ValueError:
            messagebox.showinfo("数量不对", "最多作答数请填整数，0 表示全部。")
            return
        try:
            confidence = float(self.quiz_conf_var.get() or 0.5)
        except ValueError:
            confidence = 0.5
        confidence = max(0.0, min(1.0, confidence))
        auto = bool(self.quiz_auto_var.get())
        self.ctx.cfg.set("quiz.max_questions", max(0, limit))
        self.ctx.cfg.set("quiz.min_confidence", confidence)
        self.ctx.cfg.set("quiz.auto_submit", auto)
        self.ctx.cfg.save()
        self._set_quiz_running(True)
        self._quiz_append(
            f"开始作答：最多 {limit or '全部'} 题，置信度阈值 {confidence:.2f}，"
            f"自动提交{'开' if auto else '关'}"
        )
        if auto:
            self._quiz_append("提示：自动提交只对作业/掌握度生效；考试永不自动提交")
        self.quiz.start(limit, auto, confidence)

    def quiz_stop(self) -> None:
        self.quiz.stop()
        self._quiz_append("已请求停止")

    def quiz_resume(self) -> None:
        self.quiz.resume()
        self.quiz_resume_btn.configure(state="disabled")
        self._quiz_append("已继续")

    def export_last_quiz(self) -> None:
        if self._last_quiz_task_id:
            export_task_ids(self.app, [self._last_quiz_task_id], self)

    def _set_quiz_running(self, running: bool) -> None:
        self._quiz_running_ui = running
        self.quiz_start_btn.configure(state="disabled" if running else "normal")
        self.quiz_stop_btn.configure(state="normal" if running else "disabled")
        if running:
            self.quiz_resume_btn.configure(state="disabled")
            try:
                self.quiz_progress.start(12)
            except tk.TclError:
                pass
        else:
            self.quiz_resume_btn.configure(state="disabled")
            try:
                self.quiz_progress.stop()
            except tk.TclError:
                pass
            self.quiz_progress.configure(value=0)

    def _render_quiz_question(self, event: dict) -> None:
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
        self.quiz_text.configure(state="normal")
        self.quiz_text.delete("1.0", "end")
        self.quiz_text.insert("1.0", "\n".join(lines))
        self.quiz_text.configure(state="disabled")

    def _quiz_append(self, text: str) -> None:
        self.quiz_log.insert("end", f"{datetime.now():%H:%M:%S}  {text}\n")
        self.quiz_log.see("end")

    def append_system(self, text: str, channel: str = "qa") -> None:
        """供主窗口把任务花费等汇总信息写进对应标签页的运行日志。"""
        if channel == "quiz":
            self._quiz_append(text)
        else:
            self._append(text)

    # --- 事件 ---
    def on_event(self, event: dict) -> None:
        topic = event.get("topic")
        if topic == "zhidao.state":
            state = event.get("state", "")
            message = event.get("message", "")
            self.status_var.set(f"[{state}] {message}")
            if state in ("running", "generating", "publishing", "waiting_page"):
                self._set_running(True)
            elif state in ("done", "error", "stopped", "preview", "idle"):
                self._set_running(False)
        elif topic == "zhidao.course":
            course = str(event.get("course", ""))
            if course:
                self.course_var.set(course)
                self._append(f"识屏识别课程：{course}")
        elif topic == "zhidao.generated":
            self._load_items(event.get("items") or [])
        elif topic == "zhidao.item":
            item = event.get("item") or {}
            if item.get("uid") in self.items:
                self.items[item["uid"]].update(item)
                self._render_row(self.items[item["uid"]])
            label = STATUS_TEXT.get(item.get("status", ""), item.get("status", ""))
            self._append(f"[{event.get('index')}/{event.get('total')}] "
                         f"{KIND_TEXT.get(item.get('kind'), '')} {label}："
                         f"{str(item.get('title', ''))[:24]}")
        elif topic == "zhidao.confirm_item":
            self._confirm_item(event)
        elif topic == "zhidao.verify":
            label = event.get("label", "")
            matched = event.get("matched", 0)
            total = event.get("total", 0)
            missing = event.get("missing") or []
            text = f"{label}核对：列表中找到 {matched}/{total} 条"
            if missing:
                text += f"，缺失 {len(missing)} 条（{str(missing[0])[:20]}…）"
            self._append(text)
        elif topic == "zhidao.finished":
            self._set_running(False)
        elif topic == "zhidao.quiz.state":
            state = event.get("state", "")
            self.quiz_status_var.set(f"[{state}] {event.get('message', '')}")
            if state == "needs_manual":
                self.quiz_resume_btn.configure(state="normal")
            elif state in ("running", "answering", "submitting", "awaiting_submit"):
                self.quiz_resume_btn.configure(state="disabled")
            if state in ("done", "error", "stopped", "paused"):
                self._set_quiz_running(False)
        elif topic == "zhidao.quiz.question":
            self._render_quiz_question(event)
        elif topic == "zhidao.quiz.progress":
            answered = int(event.get("answered") or 0)
            index = event.get("index") or 0
            self.quiz_status_var.set(f"已答 {answered} 题；当前第 {index} 题")
        elif topic == "zhidao.quiz.finished":
            self._set_quiz_running(False)
            task_id = int(event.get("task_id") or 0)
            if task_id:
                self._last_quiz_task_id = task_id
                self.quiz_export_btn.configure(state="normal")
        elif topic == "zhidao.quiz.log":
            self._quiz_append(str(event.get("text", "")))
        elif topic == "log":
            self._append(str(event.get("text", "")))

    def _confirm_item(self, event: dict) -> None:
        item = event.get("item") or {}
        content = str(item.get("content", ""))
        answer = messagebox.askyesnocancel(
            "逐条确认",
            f"第 {event.get('index')}/{event.get('total')} 条"
            f"（{KIND_TEXT.get(item.get('kind'), '')}）\n\n"
            f"标题：{item.get('title', '')}\n\n"
            f"内容：{content[:300]}\n\n"
            "选「是」发布，选「否」跳过，选「取消」停止整个任务。",
        )
        if answer is None:
            self.runner.approve(False)
            self.runner.stop()
        else:
            self.runner.approve(bool(answer))

    # --- 渲染 ---
    def _set_running(self, running: bool) -> None:
        self._running_ui = running
        state = "disabled" if running else "normal"
        self.generate_btn.configure(state=state)
        self.identify_btn.configure(state=state)
        self.auto_btn.configure(state=state)
        self.stop_btn.configure(state="normal" if running else "disabled")
        self._refresh_buttons()

    def _refresh_buttons(self) -> None:
        if self._running_ui:
            self.publish_btn.configure(state="disabled")
            return
        has_pending = any(item.get("status") == "pending" for item in self.items.values())
        self.publish_btn.configure(state="normal" if has_pending else "disabled")

    def _load_items(self, rows: list[dict]) -> None:
        self.items.clear()
        self.tree.delete(*self.tree.get_children())
        for row in rows:
            item = {
                "uid": int(row.get("uid") or 0),
                "kind": str(row.get("kind") or "question"),
                "title": str(row.get("title") or ""),
                "content": str(row.get("content") or ""),
                "status": str(row.get("status") or "pending"),
                "note": str(row.get("note") or ""),
            }
            self.items[item["uid"]] = item
            self._render_row(item)
        self._refresh_buttons()

    def _render_row(self, item: dict) -> None:
        status = STATUS_TEXT.get(item.get("status", ""), item.get("status", ""))
        note = item.get("note", "")
        if note and item.get("status") == "sensitive":
            status = f"{status}：{note.replace('含敏感词：', '')}"
        values = (
            item.get("uid"),
            KIND_TEXT.get(item.get("kind"), item.get("kind", "")),
            item.get("title", ""),
            str(item.get("content", ""))[:120],
            status,
        )
        iid = str(item.get("uid"))
        if self.tree.exists(iid):
            self.tree.item(iid, values=values)
        else:
            self.tree.insert("", "end", iid=iid, values=values)

    def _selected(self) -> dict | None:
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo("先选中一条", "请在预览表里选中一条。")
            return None
        return self.items.get(int(selection[0]))

    def _append(self, text: str) -> None:
        self.log.insert("end", f"{datetime.now():%H:%M:%S}  {text}\n")
        self.log.see("end")


class EditDialog(tk.Toplevel):
    def __init__(self, parent: ZhidaoPage, item: dict, on_save):
        super().__init__(parent)
        self.title(f"编辑{KIND_TEXT.get(item.get('kind'), '')}")
        self.transient(parent.winfo_toplevel())
        self.grab_set()
        self.resizable(True, True)
        self.geometry("680x420")
        self.on_save = on_save
        self.uid = int(item["uid"])

        p = ui_theme.palette(getattr(parent.app, "theme_name", "dark"))
        self.configure(bg=p["bg"])

        ttk.Label(self, text="标题 / 列表定位文本（回答必须与列表完全一致）").pack(
            anchor="w", padx=12, pady=(10, 2)
        )
        self.title_var = tk.StringVar(value=item.get("title", ""))
        ttk.Entry(self, textvariable=self.title_var).pack(fill="x", padx=12)

        ttk.Label(self, text="发布内容").pack(anchor="w", padx=12, pady=(10, 2))
        self.text = tk.Text(self, wrap="word", height=12, relief="flat",
                            borderwidth=0, highlightthickness=1,
                            background=p["surface"], foreground=p["fg"],
                            insertbackground=p["fg"], selectbackground=p["accent"],
                            selectforeground=p["select_fg"],
                            highlightbackground=p["border"], highlightcolor=p["accent"])
        self.text.pack(fill="both", expand=True, padx=12)
        self.text.insert("1.0", item.get("content", ""))

        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=12, pady=10)
        ttk.Button(bar, text="保存", command=self._save).pack(side="right")
        ttk.Button(bar, text="取消", command=self.destroy).pack(side="right", padx=6)

    def _save(self) -> None:
        content = self.text.get("1.0", "end").strip()
        if not content:
            messagebox.showinfo("内容为空", "发布内容不能为空。")
            return
        self.on_save(self.uid, self.title_var.get(), content)
        self.destroy()
