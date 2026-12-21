"""计费页：本次任务与累计 token、费用估算、账户余额。"""

from __future__ import annotations

import threading
import tkinter as tk
from tkinter import ttk

from ..ai.pricing import current_period, display_cost
from . import theme
from .tooltip import HelpButton


STATUS_HELP = (
    "# 状态含义\n"
    "- done：任务正常跑完（不代表每条都成功，具体看历史页备注）。\n"
    "- aborted：提前中止，例如手动停止、达到题数上限、离开页面、等待提交超时；"
    "已产生的调用仍计费。\n"
    "- preview：只生成预览、未发布；生成部分已计费，发布后会变成 done。\n"
    "- failed：模型、设备或运行异常导致失败。\n"
    "- running：正在执行。\n"
    "# 费用说明\n"
    "- 费用按当前设置的模型单价估算。\n"
    "- aborted、preview 不是退款状态。"
)


class BillingPage(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, padding=(24, 8, 24, 16))
        self.app = app
        self.ctx = app.ctx
        self._build()
        self.refresh()
        self.after(600, self._auto_balance)

    def _auto_balance(self) -> None:
        """打开程序时自动从官方接口抓一次余额。"""
        try:
            if self.ctx.load_key():
                self.query_balance()
        except Exception:  # noqa: BLE001 - 没配置密钥时静默跳过
            pass

    def _build(self) -> None:
        cards = ttk.Frame(self)
        cards.pack(fill="x")

        self.last_var = tk.StringVar(value="暂无任务")
        self.total_var = tk.StringVar(value="暂无记录")
        self.balance_var = tk.StringVar(value="未查询")

        cards_spec = (
            ("本次任务", self.last_var),
            ("累计用量", self.total_var),
            ("账户余额", self.balance_var),
        )
        for index, (title, var) in enumerate(cards_spec):
            card = ttk.Frame(cards, style="Card.TFrame", padding=(16, 12))
            card.pack(side="left", fill="both", expand=True,
                      padx=(0 if index == 0 else 12, 0))
            ttk.Label(card, text=title, style="CardTitle.TLabel").pack(anchor="w")
            ttk.Label(card, textvariable=var, style="CardValue.TLabel",
                      justify="left").pack(anchor="w", pady=(4, 0))

        bar = ttk.Frame(self)
        bar.pack(fill="x", pady=8)
        ttk.Button(bar, text="刷新列表", command=self.refresh).pack(side="left")
        ttk.Button(bar, text="查询余额", command=self.query_balance).pack(side="left", padx=6)
        HelpButton(bar, STATUS_HELP, self.app, title="状态说明").pack(
            side="left", padx=(6, 0)
        )
        self.note_var = tk.StringVar(value="")
        ttk.Label(self, textvariable=self.note_var, style="Hint.TLabel",
                  wraplength=980, justify="left").pack(fill="x", pady=(0, 6))

        columns = ("id", "time", "model", "prompt", "completion", "total", "cost", "status")
        titles = {"id": "ID", "time": "开始时间", "model": "模型", "prompt": "输入",
                  "completion": "输出", "total": "合计", "cost": "费用", "status": "状态"}
        widths = {"id": 50, "time": 150, "model": 140, "prompt": 80, "completion": 80,
                  "total": 80, "cost": 80, "status": 80}
        self.tree = ttk.Treeview(self, columns=columns, show="headings")
        scale = theme.current_scale(self)
        for col in columns:
            self.tree.heading(col, text=titles[col])
            self.tree.column(col, width=int(widths[col] * scale), anchor="w")
        self.tree.pack(fill="both", expand=True)

    def refresh(self) -> None:
        price_in = float(self.ctx.cfg.get("model.pricing.input_per_m", 0) or 0)
        price_out = float(self.ctx.cfg.get("model.pricing.output_per_m", 0) or 0)
        model = str(self.ctx.cfg.get("model.model", "") or "-")
        if price_in or price_out:
            note = (f"费用按当前设置单价估算：输入 {price_in:g} / 输出 {price_out:g} "
                    f"元/百万；当前模型 {model}")
        elif model.lower().startswith("deepseek"):
            note = (f"未填自定义单价：按 DeepSeek 官方价估算（{current_period()}时段）；"
                    f"当前模型 {model}")
        else:
            note = (f"未填自定义单价：显示任务当时的估算；当前模型 {model}，"
                    "如使用 Kimi / 阿里云等，请在设置里填写输入/输出单价")
        self.note_var.set(note)
        self.tree.delete(*self.tree.get_children())
        tasks = self.ctx.store.list_tasks(100)
        currency = self.ctx.cfg.get("model.currency", "CNY")
        for row in tasks:
            total = row["total_tokens"] or 0
            cost = display_cost(row["prompt_tokens"], row["completion_tokens"],
                                row["cost"], price_in, price_out)
            self.tree.insert("", "end", iid=str(row["id"]), values=(
                row["id"], row["started_at"] or "", row["model"] or "-",
                row["prompt_tokens"] or 0, row["completion_tokens"] or 0,
                total, f"{cost:.4f}", row["status"],
            ))
        summary = self.ctx.store.usage_summary()
        latest = self.ctx.store.latest_usage_task()
        if latest:
            latest_cost = display_cost(
                latest["prompt_tokens"], latest["completion_tokens"],
                latest["cost"], price_in, price_out,
            )
            self.last_var.set(
                f"任务 #{latest['id']}\n"
                f"输入 {latest['prompt_tokens'] or 0} ｜ 输出 {latest['completion_tokens'] or 0}\n"
                f"合计 {latest['total_tokens'] or 0} tokens\n"
                f"费用 {latest_cost:.4f} {currency}"
            )
        if price_in or price_out:
            total_cost = display_cost(summary["prompt"], summary["completion"], 0,
                                      price_in, price_out)
        else:
            total_cost = float(summary["cost"])
        self.total_var.set(
            f"输入 {int(summary['prompt'])} ｜ 输出 {int(summary['completion'])}\n"
            f"合计 {int(summary['total'])} tokens\n"
            f"费用 {total_cost:.4f} {currency}"
        )

    def query_balance(self) -> None:
        self.balance_var.set("查询中…")
        threading.Thread(target=self._balance_worker, daemon=True).start()

    def _balance_worker(self) -> None:
        try:
            info = self.ctx.make_api_client().fetch_balance()
            text = (f"可用：{'是' if info.get('available') else '否'}\n"
                    f"总额 {info.get('total')} {info.get('currency')}\n"
                    f"充值 {info.get('topped_up')} ｜ 赠送 {info.get('granted')}")
            self.app.ui_call(lambda: self.balance_var.set(text))
        except Exception as exc:  # noqa: BLE001 - 直接把失败原因展示给用户
            self.app.ui_call(lambda: self.balance_var.set(f"{exc}"))

    def on_event(self, event: dict) -> None:
        if event.get("topic") in ("usage", "chaoxing.finished", "zhidao.finished",
                                  "zhidao.quiz.finished", "generic.finished",
                                  "doc.finished"):
            self.refresh()
