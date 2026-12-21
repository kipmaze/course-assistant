"""设置页：模型、密钥、截图保留、数据目录、工具路径。"""

from __future__ import annotations

import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from ..ai.pricing import DEEPSEEK_FLASH, enforce_model
from . import theme


class SettingsPage(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent)
        self.app = app
        self.ctx = app.ctx
        self._vars: dict[str, tk.StringVar] = {}
        self._build()
        self._load()
        self._bind_wheel(self)

    def _build(self) -> None:
        palette = theme.palette(self.app.theme_name)
        holder = ttk.Frame(self)
        holder.pack(fill="both", expand=True)
        self._canvas = tk.Canvas(holder, highlightthickness=0, borderwidth=0,
                                  bg=palette["bg"])
        scroll = ttk.Scrollbar(holder, orient="vertical", command=self._canvas.yview)
        self._canvas.configure(yscrollcommand=scroll.set)
        self._canvas.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        inner = ttk.Frame(self._canvas, padding=(24, 12, 24, 16))
        self._inner_id = self._canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda _e: self._canvas.configure(
            scrollregion=self._canvas.bbox("all")))
        self._canvas.bind("<Configure>", lambda e: self._canvas.itemconfigure(
            self._inner_id, width=e.width))

        appearance = ttk.LabelFrame(inner, text="界面")
        appearance.pack(fill="x")
        row = ttk.Frame(appearance)
        row.pack(fill="x", padx=12, pady=6)
        ttk.Label(row, text="主题", width=22, anchor="w").pack(side="left")
        self.theme_var = tk.StringVar(value="深色")
        ttk.Combobox(row, textvariable=self.theme_var, state="readonly", width=12,
                     values=["深色", "浅色"]).pack(side="left")
        ttk.Label(row, text="保存后立即生效", style="Hint.TLabel").pack(side="left", padx=10)

        model_box = ttk.LabelFrame(inner, text="模型（OpenAI 兼容接口）")
        model_box.pack(fill="x", pady=(10, 0))
        self._row(model_box, "接口地址", "model.base_url", "例如 https://api.deepseek.com/v1")
        self._row(model_box, "模型名", "model.model",
                  "DeepSeek 系列固定为 deepseek-flash（V4.1 Flash）")
        self._row(model_box, "API Key", "api_key", "仅保存在本机，DPAPI 加密", secret=True)
        self._row(model_box, "自定义输入单价（元/百万）", "model.pricing.input_per_m",
                  "填 0 表示按官方价或任务当时估算")
        self._row(model_box, "自定义输出单价（元/百万）", "model.pricing.output_per_m",
                  "填 0 表示按官方价或任务当时估算")
        self._row(model_box, "余额查询地址（可选）", "model.balance_url",
                  "留空自动用 {base}/user/balance")

        test_row = ttk.Frame(model_box)
        test_row.pack(fill="x", padx=10, pady=6)
        self.test_btn = ttk.Button(test_row, text="测试连接", command=self.test)
        self.test_btn.pack(side="left")
        self.test_var = tk.StringVar(value="")
        ttk.Label(test_row, textvariable=self.test_var, style="Info.TLabel").pack(
            side="left", padx=10
        )

        shot_box = ttk.LabelFrame(inner, text="截图与数据")
        shot_box.pack(fill="x", pady=10)
        self.keep_var = tk.BooleanVar(value=bool(self.ctx.cfg.get("device.keep_screenshots")))
        ttk.Checkbutton(shot_box, text="保留截图（默认不保留）", variable=self.keep_var).pack(
            anchor="w", padx=10, pady=4
        )
        self.agent_keep_var = tk.BooleanVar(
            value=bool(self.ctx.cfg.get("agent.keep_temp_images", False))
        )
        ttk.Checkbutton(
            shot_box, text="保留 agent 截图（默认关闭，保存到下方目录）",
            variable=self.agent_keep_var,
        ).pack(anchor="w", padx=10, pady=4)
        self._path_row(shot_box, "截图保存目录", "device.screenshot_dir",
                       "开启保留后必须指定目录")

        data_row = ttk.Frame(shot_box)
        data_row.pack(fill="x", padx=10, pady=4)
        ttk.Label(data_row, text="数据目录（重启生效）", width=22, anchor="w").pack(side="left")
        self.data_var = tk.StringVar(value=str(self.ctx.cfg.data_dir))
        ttk.Entry(data_row, textvariable=self.data_var, width=56).pack(side="left")
        ttk.Button(data_row, text="浏览", command=lambda: self._browse(self.data_var)).pack(
            side="left", padx=6
        )

        export_box = ttk.LabelFrame(inner, text="导出")
        export_box.pack(fill="x", pady=10)
        self._path_row(export_box, "导出目录", "export.dir",
                       "留空导出到桌面；Word / PDF 都放这里")

        generic_box = ttk.LabelFrame(inner, text="答题速度与正确率（通用答题 / 知到）")
        generic_box.pack(fill="x", pady=(0, 10))
        conf_row = ttk.Frame(generic_box)
        conf_row.pack(fill="x", padx=10, pady=4)
        ttk.Label(conf_row, text="最低置信度（正确率阈值）",
                  width=22, anchor="w").pack(side="left")
        self.generic_conf_var = tk.StringVar(value="0.5")
        ttk.Spinbox(conf_row, from_=0, to=1, increment=0.05, width=8,
                    textvariable=self.generic_conf_var).pack(side="left")
        ttk.Label(conf_row, text="0–1，低于该值会暂停等你确认",
                  style="Hint.TLabel").pack(side="left", padx=8)
        acc_row = ttk.Frame(generic_box)
        acc_row.pack(fill="x", padx=10, pady=4)
        ttk.Label(acc_row, text="答案正确率",
                  width=22, anchor="w").pack(side="left")
        self.generic_accuracy_var = tk.StringVar(value="1.0")
        ttk.Spinbox(acc_row, from_=0.01, to=1.0, increment=0.01, width=8,
                    textvariable=self.generic_accuracy_var).pack(side="left")
        ttk.Label(acc_row, text="1=全对；0.9=每 10 题故意错 1 题；0.99=每 100 题错 1 题",
                  style="Hint.TLabel").pack(side="left", padx=8)
        poll_row = ttk.Frame(generic_box)
        poll_row.pack(fill="x", padx=10, pady=4)
        ttk.Label(poll_row, text="截图判断间隔（毫秒）",
                  width=22, anchor="w").pack(side="left")
        self.generic_poll_var = tk.StringVar(value="250")
        ttk.Spinbox(poll_row, from_=100, to=2000, increment=50, width=8,
                    textvariable=self.generic_poll_var).pack(side="left")
        ttk.Label(poll_row, text="仅控制读屏间隔；实际耗时主要在抓界面和模型识别",
                  style="Hint.TLabel").pack(side="left", padx=8)
        settle_row = ttk.Frame(generic_box)
        settle_row.pack(fill="x", padx=10, pady=4)
        ttk.Label(settle_row, text="点击后等待（毫秒）",
                  width=22, anchor="w").pack(side="left")
        self.generic_settle_var = tk.StringVar(value="150")
        ttk.Spinbox(settle_row, from_=50, to=2000, increment=50, width=8,
                    textvariable=self.generic_settle_var).pack(side="left")
        ttk.Label(settle_row, text="每个选项点完后的间隔，越小越快",
                  style="Hint.TLabel").pack(side="left", padx=8)
        delay_row = ttk.Frame(generic_box)
        delay_row.pack(fill="x", padx=10, pady=4)
        ttk.Label(delay_row, text="识别后作答延迟（毫秒）",
                  width=22, anchor="w").pack(side="left")
        self.generic_delay_var = tk.StringVar(value="0")
        ttk.Spinbox(delay_row, from_=0, to=2000, increment=50, width=8,
                    textvariable=self.generic_delay_var).pack(side="left")
        ttk.Label(delay_row, text="答案出来后、点选前的等待，0 表示立即作答",
                  style="Hint.TLabel").pack(side="left", padx=8)

        tool_box = ttk.LabelFrame(inner, text="工具路径")
        tool_box.pack(fill="x")
        self._path_row(tool_box, "adb.exe", "device.adb", "留空使用 vendor 内置")
        self._path_row(tool_box, "scrcpy.exe", "device.scrcpy", "留空使用 vendor 内置")

        note = (
            "提交策略：默认自动交卷，可在学习通页关闭；也可以由你在手机上手动交卷，"
            "程序通过页面状态自动识别。\n"
            "识别模式：多模态看图（默认）。纯文字 OCR 省费模式尚未接入。"
        )
        ttk.Label(inner, text=note, justify="left", style="Hint.TLabel").pack(
            anchor="w", pady=10
        )

        ttk.Button(inner, text="保存设置", command=self.save,
                   style="Accent.TButton").pack(anchor="w")

    def _bind_wheel(self, widget: tk.Misc) -> None:
        """给设置页内所有控件绑定滚轮，窗口较小时也能滚动查看全部设置。"""
        widget.bind("<MouseWheel>", self._on_wheel, add="+")
        for child in widget.winfo_children():
            self._bind_wheel(child)

    def _on_wheel(self, event):
        first, last = self._canvas.yview()
        if first <= 0.0 and last >= 1.0:
            return None
        self._canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")
        # 阻止滚轮继续传给 Spinbox / Combobox，避免滚动页面时改到数值
        return "break"

    def on_theme(self, name: str) -> None:
        self._canvas.configure(bg=theme.palette(name)["bg"])

    def sync_theme_label(self, name: str) -> None:
        self.theme_var.set("浅色" if name == "light" else "深色")

    def _row(self, parent, label: str, key: str, hint: str, secret: bool = False) -> None:
        row = ttk.Frame(parent)
        row.pack(fill="x", padx=10, pady=4)
        ttk.Label(row, text=label, width=22, anchor="w").pack(side="left")
        var = tk.StringVar()
        entry = ttk.Entry(row, textvariable=var, width=56, show="*" if secret else "")
        entry.pack(side="left")
        ttk.Label(row, text=hint, style="Hint.TLabel").pack(side="left", padx=8)
        self._vars[key] = var

    def _path_row(self, parent, label: str, key: str, hint: str) -> None:
        row = ttk.Frame(parent)
        row.pack(fill="x", padx=10, pady=4)
        ttk.Label(row, text=label, width=22, anchor="w").pack(side="left")
        var = tk.StringVar()
        ttk.Entry(row, textvariable=var, width=56).pack(side="left")
        ttk.Button(row, text="浏览", command=lambda: self._browse(var, folder=True)).pack(
            side="left", padx=6
        )
        ttk.Label(row, text=hint, style="Hint.TLabel").pack(side="left")
        self._vars[key] = var

    def _browse(self, var: tk.StringVar, folder: bool = True) -> None:
        path = filedialog.askdirectory() if folder else filedialog.askopenfilename()
        if path:
            var.set(path)

    def _load(self) -> None:
        cfg = self.ctx.cfg
        for key, var in self._vars.items():
            if key == "api_key":
                var.set(self.ctx.load_key())
            else:
                value = cfg.get(key, "")
                var.set(str(value) if value is not None else "")
        current = str(cfg.get("ui.theme", "dark") or "dark")
        self.theme_var.set("浅色" if current == "light" else "深色")
        self.generic_conf_var.set(str(cfg.get("generic.min_confidence", 0.5)))
        self.generic_accuracy_var.set(str(cfg.get("generic.accuracy", 1.0)))
        self.generic_poll_var.set(str(cfg.get("generic.poll_ms", 150)))
        self.generic_settle_var.set(str(cfg.get("generic.answer_settle_ms", 150)))
        self.generic_delay_var.set(str(cfg.get("generic.answer_delay_ms", 0)))

    def save(self) -> None:
        cfg = self.ctx.cfg
        base = self._vars["model.base_url"].get().strip()
        model = self._vars["model.model"].get().strip()
        key = self._vars["api_key"].get().strip()
        if not base.startswith("http"):
            messagebox.showwarning("接口地址有问题", "接口地址必须以 http:// 或 https:// 开头")
            return
        if not model:
            messagebox.showwarning("缺少模型名", "请填写接口里准确的模型 id，例如 deepseek-flash")
            return
        effective = enforce_model(model)
        if effective != model:
            messagebox.showwarning(
                "已固定为 DeepSeek V4.1 Flash",
                f"检测到 DeepSeek 模型「{model}」。\n"
                "本程序只允许调用 deepseek-flash（DeepSeek-V4.1-Flash-1017），"
                "已自动改为 deepseek-flash。",
            )
            model = effective
            self._vars["model.model"].set(model)
        if not key:
            messagebox.showwarning("缺少 API Key", "请填写 API Key")
            return
        if len(key) > 200 or any(ch.isspace() for ch in key):
            messagebox.showwarning(
                "API Key 看起来不对",
                "Key 过长或含空格/换行，像是粘错了内容。\n请重新复制以 sk- 开头的那串密钥。",
            )
            return
        if (self.keep_var.get() or self.agent_keep_var.get()) and not self._vars[
            "device.screenshot_dir"
        ].get().strip():
            messagebox.showwarning(
                "缺少目录",
                "开启「保留截图」或「保留 agent 截图」必须先选择保存目录",
            )
            return
        for key_name, var in self._vars.items():
            if key_name == "api_key":
                continue
            cfg.set(key_name, var.get().strip())
        for price_key in ("model.pricing.input_per_m", "model.pricing.output_per_m"):
            try:
                cfg.set(price_key, float(cfg.get(price_key, 0) or 0))
            except (TypeError, ValueError):
                cfg.set(price_key, 0.0)
        try:
            generic_conf = float(self.generic_conf_var.get() or 0.5)
        except ValueError:
            generic_conf = 0.5
        generic_conf = max(0.0, min(1.0, generic_conf))
        try:
            generic_accuracy = float(self.generic_accuracy_var.get() or 1.0)
        except ValueError:
            generic_accuracy = 1.0
        generic_accuracy = round(max(0.01, min(1.0, generic_accuracy)), 2)
        try:
            generic_poll = int(float(self.generic_poll_var.get() or 150))
        except ValueError:
            generic_poll = 150
        generic_poll = max(100, min(2000, generic_poll))
        try:
            generic_settle = int(float(self.generic_settle_var.get() or 150))
        except ValueError:
            generic_settle = 150
        generic_settle = max(50, min(2000, generic_settle))
        try:
            generic_delay = int(float(self.generic_delay_var.get() or 0))
        except ValueError:
            generic_delay = 0
        generic_delay = max(0, min(2000, generic_delay))
        cfg.set("generic.min_confidence", generic_conf)
        cfg.set("generic.accuracy", generic_accuracy)
        cfg.set("generic.poll_ms", generic_poll)
        cfg.set("generic.answer_settle_ms", generic_settle)
        cfg.set("generic.answer_delay_ms", generic_delay)
        cfg.set("device.keep_screenshots", bool(self.keep_var.get()))
        cfg.set("agent.keep_temp_images", bool(self.agent_keep_var.get()))
        cfg.set("data.dir", self.data_var.get().strip())
        theme_name = "light" if self.theme_var.get() == "浅色" else "dark"
        cfg.set("ui.theme", theme_name)
        cfg.save()
        self.app.apply_theme(theme_name)
        self.ctx.save_key(key)
        page = getattr(self.app, "generic_page", None)
        if page is not None:
            page.reload_settings()
        self.app.set_status("设置已保存")
        messagebox.showinfo("已保存", "设置已保存到本机。\nAPI Key 已用 Windows DPAPI 加密。")

    def test(self) -> None:
        key = self._vars["api_key"].get().strip()
        if key:
            self.ctx._api_key = key
        self.test_btn.configure(state="disabled")
        self.test_var.set("测试中…")
        threading.Thread(target=self._test_worker, daemon=True).start()

    def _test_worker(self) -> None:
        try:
            client = self.ctx.make_api_client()
            reply = client.test()
            lines = [f"成功：{reply[:40]}", f"请求模型：{client.model}"]
            if client.raw_model and client.raw_model != client.model:
                lines.append(f"检测到 {client.raw_model}，已固定为 {DEEPSEEK_FLASH}")
            try:
                models = client.fetch_models()
            except Exception as exc:  # noqa: BLE001 - 模型列表失败不影响连通性结论
                models = []
                lines.append(f"模型列表获取失败：{exc}")
            if models:
                lines.append("接口模型：" + "、".join(models))
                if (any("deepseek" in name.lower() for name in models)
                        and DEEPSEEK_FLASH not in models):
                    lines.append(f"警告：接口未返回 {DEEPSEEK_FLASH}，请检查接口配置")
            self.app.ui_call(lambda: self._test_done(True, "\n".join(lines)))
        except Exception as exc:  # noqa: BLE001 - 需要把失败原因直接展示
            self.app.ui_call(lambda: self._test_done(False, f"失败：{exc}"))

    def _test_done(self, ok: bool, text: str) -> None:
        self.test_btn.configure(state="normal")
        self.test_var.set(text.splitlines()[0] if text else "")
        if ok:
            messagebox.showinfo("测试连接成功", text + "\n\n注意：这只证明文本可用，识图要等实际答题验证。")
        else:
            messagebox.showerror("测试连接失败", text)
