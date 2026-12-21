"""历史页：回看每场作业的题目、答案与解析，可导出 Word / PDF。"""

from __future__ import annotations

import shutil
import tkinter as tk
from tkinter import messagebox, ttk

from ..core.export import KIND_LABEL
from . import theme
from .export_ui import export_task_ids


class HistoryPage(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, padding=(24, 8, 24, 16))
        self.app = app
        self.ctx = app.ctx
        self._current_task = 0
        self._build()
        self.refresh()

    def _build(self) -> None:
        bar = ttk.Frame(self)
        bar.pack(fill="x")
        ttk.Button(bar, text="刷新", command=self.refresh).pack(side="left")
        ttk.Button(bar, text="导出 Word", command=lambda: self.export_selected("docx")
                   ).pack(side="left", padx=6)
        ttk.Button(bar, text="导出 PDF", command=lambda: self.export_selected("pdf")
                   ).pack(side="left")
        ttk.Label(bar, text="可按住 Ctrl / Shift 多选任务后一起导出",
                  style="Hint.TLabel").pack(side="left", padx=12)
        ttk.Button(bar, text="清理本地数据", command=self.clear_local_data
                   ).pack(side="right")
        ttk.Button(bar, text="删除选中", command=self.delete_selected
                   ).pack(side="right", padx=6)

        panes = ttk.Panedwindow(self, orient="vertical")
        panes.pack(fill="both", expand=True, pady=(8, 0))

        top = ttk.Frame(panes)
        columns = ("id", "kind", "status", "started", "finished", "note")
        self.tree = ttk.Treeview(top, columns=columns, show="headings", height=8,
                                 selectmode="extended")
        width = {"id": 50, "kind": 80, "status": 80, "started": 150, "finished": 150, "note": 260}
        titles = {"id": "ID", "kind": "类型", "status": "状态", "started": "开始",
                  "finished": "结束", "note": "备注"}
        for col in columns:
            self.tree.heading(col, text=titles[col])
            self.tree.column(col, width=int(width[col] * theme.current_scale(self)),
                             anchor="w")
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Delete>", lambda _event: self.delete_selected())
        panes.add(top, weight=2)

        bottom = ttk.LabelFrame(panes, text="题目详情")
        self.detail = tk.Text(bottom, wrap="word")
        self.detail.pack(fill="both", expand=True, padx=8, pady=6)
        self.detail.configure(state="disabled")
        panes.add(bottom, weight=3)

    def refresh(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for row in self.ctx.store.list_tasks():
            self.tree.insert("", "end", iid=str(row["id"]), values=(
                row["id"], KIND_LABEL.get(row["kind"], row["kind"]), row["status"],
                row["started_at"] or "", row["finished_at"] or "", row["note"] or "",
            ))

    def _on_select(self, _event=None) -> None:
        selection = self.tree.selection()
        if not selection:
            return
        self._current_task = int(selection[0])
        rows = self.ctx.store.questions_of(self._current_task)
        lines: list[str] = []
        for row in rows:
            lines.append(f"第 {row['idx']}/{row['total']} 题   [{row['qtype']}]  {row['status']}")
            lines.append(row["stem"] or "")
            if row["options"]:
                lines.append(f"选项：{row['options']}")
            lines.append(f"答案：{row['answer'] or ''}")
            lines.append(f"解析：{row['explanation'] or ''}")
            lines.append("-" * 48)
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.insert("1.0", "\n".join(lines) or "该任务没有题目记录")
        self.detail.configure(state="disabled")

    def export_selected(self, fmt: str) -> None:
        ids = [int(iid) for iid in self.tree.selection()]
        if not ids and self._current_task:
            ids = [self._current_task]
        export_task_ids(self.app, ids, self, fmt=fmt)

    def delete_selected(self) -> None:
        ids = [int(iid) for iid in self.tree.selection()]
        if not ids:
            messagebox.showinfo("删除记录", "请先在上方列表选中要删除的任务。", parent=self)
            return
        if not messagebox.askyesno(
            "删除记录",
            f"确认删除选中的 {len(ids)} 条历史记录及其题目详情？\n删除后不可恢复。",
            parent=self,
        ):
            return
        removed = self.ctx.store.delete_tasks(ids)
        self._current_task = 0
        self._clear_detail()
        self.refresh()
        self._refresh_related()
        self.app.set_status(f"已删除 {removed} 条历史记录")

    def clear_local_data(self) -> None:
        if not messagebox.askyesno(
            "清理本地数据",
            "将删除全部任务历史、题目详情、发布记录、截图与日志。\n"
            "API 密钥、模型与界面设置会保留。\n\n确定继续吗？",
            parent=self,
        ):
            return
        self.ctx.store.clear_all()
        self._clear_data_files()
        self._current_task = 0
        self._clear_detail()
        self.refresh()
        self._refresh_related()
        messagebox.showinfo("清理完成", "本地运行数据已清理，API 与设置已保留。",
                            parent=self)

    def _clear_data_files(self) -> None:
        """删除截图、日志、调试等运行产物；保留 user.json 与数据库文件本身。"""
        data_dir = self.ctx.cfg.data_dir
        for sub in ("shots", "logs", "debug"):
            target = data_dir / sub
            if not target.exists():
                continue
            for child in target.iterdir():
                try:
                    if child.is_dir():
                        shutil.rmtree(child)
                    else:
                        child.unlink()
                except OSError:
                    continue

    def _clear_detail(self) -> None:
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.configure(state="disabled")

    def _refresh_related(self) -> None:
        try:
            self.app.billing_page.refresh()
        except Exception:  # noqa: BLE001 - 其它页面刷新失败不影响历史页
            pass

    def on_event(self, event: dict) -> None:
        if event.get("topic") in ("chaoxing.finished", "zhidao.finished",
                                  "zhidao.quiz.finished", "generic.finished",
                                  "doc.finished"):
            self.refresh()
