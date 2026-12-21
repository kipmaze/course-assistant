"""代理弹窗，以及 agent 调用失败时的三选一弹窗。"""

from __future__ import annotations

import ctypes
import threading
import tkinter as tk
import tkinter.font as tkfont
from ctypes import wintypes
from tkinter import filedialog, messagebox, ttk

from ..agent.discovery import AgentStatus, discover
from ..agent.installer import install_skill
from . import theme
from .tooltip import HelpButton, Tooltip, plain_text

AGENT_HELP = (
    "# 最简单的用法（推荐）\n"
    "保持「默认 API 模型」选中，点右下角「用默认 API 模型并保存」，回主界面正常开始即可。"
    "它使用设置页配置的 API Key 和模型，不绑定 DeepSeek，Kimi、阿里云等 "
    "OpenAI 兼容接口都可以。\n"
    "# 想用 CLI 代理\n"
    "- 支持 Claude Code、Codex、DeepSeek Harness。\n"
    "- 先在命令行确认能运行 claude、codex 或 dsh，并已登录。\n"
    "- 点「重新扫描」，在「AI 来源」列选中它，再点「保存」。\n"
    "- 程序会直接调用 CLI，不打开它们的窗口，消耗 CLI 当前登录的额度。\n"
    "# 想用 Trae / WorkBuddy\n"
    "- 它们没有命令行，不能作为自动 AI 来源，只能装 skill 手动问答。\n"
    "- 勾选右侧「安装 skill」，点「安装所选 skill」，再重启它。\n"
    "- 在对话里说「使用 course-assistant skill，回答我接下来发的题目」，"
    "然后发题目截图或文字。\n"
    "- Codex、Claude Code、DeepSeek Harness 也可以这样手动用。"
)


def _work_area(screen_w: int, screen_h: int) -> tuple[int, int, int, int]:
    """屏幕可用区域（排除任务栏），拿不到时退回整块屏幕。"""
    rect = wintypes.RECT()
    try:
        if ctypes.windll.user32.SystemParametersInfoW(
            0x0030, 0, ctypes.byref(rect), 0
        ):
            return rect.left, rect.top, rect.right, rect.bottom
    except Exception:  # noqa: BLE001 - 非 Windows 或调用失败时用整屏
        pass
    return 0, 0, screen_w, screen_h


def _center(win: tk.Toplevel, parent: tk.Misc, width: int, height: int) -> None:
    win.update_idletasks()
    screen_w, screen_h = win.winfo_screenwidth(), win.winfo_screenheight()
    left, top, right, bottom = _work_area(screen_w, screen_h)
    x = (left + right - width) // 2
    y = (top + bottom - height) // 2
    parent_x = parent.winfo_rootx() + (parent.winfo_width() - width) // 2
    parent_y = parent.winfo_rooty() + (parent.winfo_height() - height) // 2
    if left <= parent_x and parent_x + width <= right:
        x = parent_x
    if top <= parent_y and parent_y + height <= bottom:
        y = parent_y
    # 保证整个窗口（尤其底部按钮）落在任务栏上方
    x = min(max(x, left + 8), max(left + 8, right - width - 8))
    y = min(max(y, top + 8), max(top + 8, bottom - height - 8))
    win.geometry(f"{width}x{height}+{x}+{y}")


class AgentDialog(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.ctx = app.ctx
        self.title("代理")
        self.transient(app)
        self.grab_set()
        palette = theme.palette(app.theme_name)
        self.configure(bg=palette["bg"])
        theme.set_titlebar(self, app.theme_name == "dark")
        self.resizable(True, True)
        self._statuses: list[AgentStatus] = []
        self._install_vars: dict[str, tk.BooleanVar] = {}
        self._scanning = False
        provider = str(self.ctx.cfg.get("agent.provider", "deepseek") or "deepseek")
        self.source_var = tk.StringVar(value=provider)

        # 先建好按钮再 pack，保证 pack 能拿到 footer 的真实高度；
        # 否则 footer 先占 0 高，内容区会盖住按钮。
        self._footer = ttk.Frame(self, padding=(20, 12, 20, 16))
        self._build_footer()
        self._footer.pack(side="bottom", fill="x")

        holder = ttk.Frame(self)
        holder.pack(side="top", fill="both", expand=True)
        self._canvas = tk.Canvas(holder, highlightthickness=0, bg=palette["bg"])
        scroll = ttk.Scrollbar(holder, orient="vertical",
                               command=self._canvas.yview)
        self._canvas.configure(yscrollcommand=scroll.set)
        self._canvas.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self._body = ttk.Frame(self._canvas, padding=20)
        self._body_id = self._canvas.create_window((0, 0), window=self._body,
                                                   anchor="nw")
        self._body.bind("<Configure>", self._on_body_configure)
        self._canvas.bind("<Configure>", self._on_canvas_configure)

        self._reload()
        self.protocol("WM_DELETE_WINDOW", self._close)
        # 按内容实际需要撑开；高分屏只适度放大，避免一开就占满屏幕
        self.update_idletasks()
        scale = theme.current_scale(self)
        factor = 1 + (scale - 1) * 0.4
        left, top, right, bottom = _work_area(self.winfo_screenwidth(),
                                             self.winfo_screenheight())
        avail_w, avail_h = right - left, bottom - top
        need_w = (max(self._body.winfo_reqwidth(), self._footer.winfo_reqwidth())
                  + int(60 * factor))
        need_h = (self._body.winfo_reqheight()
                  + self._footer.winfo_reqheight() + int(80 * factor))
        width = min(max(int(1360 * factor), need_w), avail_w - int(40 * factor))
        height = min(max(int(820 * factor), need_h), avail_h - int(40 * factor))
        # 最小宽度至少容得下整排按钮，手动缩小时蓝色按钮也不会被截断
        min_w = max(int(1100 * factor),
                    self._footer.winfo_reqwidth() + int(40 * factor))
        self.minsize(min(min_w, width), min(int(650 * factor), height))
        _center(self, app, width, height)

    def _on_body_configure(self, _event=None) -> None:
        self._canvas.configure(scrollregion=self._canvas.bbox("all"))

    def _on_canvas_configure(self, event) -> None:
        self._canvas.itemconfigure(self._body_id, width=event.width)
        hint = getattr(self, "_hint", None)
        if hint is not None:
            hint.configure(wraplength=max(400, event.width - 40))

    # --- 构建 ---
    def _build_footer(self) -> None:
        self._rescan_btn = ttk.Button(self._footer, text="重新扫描",
                                      command=self._reload)
        self._rescan_btn.pack(side="left")
        ttk.Button(self._footer, text="手动指定 CLI", command=self._manual_cli).pack(
            side="left", padx=6
        )
        ttk.Button(self._footer, text="安装所选 skill", command=self._install).pack(
            side="left", padx=6
        )
        ttk.Button(self._footer, text="怎么选？", command=self._help).pack(
            side="left", padx=6
        )
        ttk.Button(self._footer, text="关闭", command=self._close).pack(side="right")
        ttk.Button(self._footer, text="保存", command=self._save).pack(
            side="right", padx=6
        )
        ttk.Button(
            self._footer,
            text="用默认 API 模型并保存",
            command=self._use_builtin,
            style="Accent.TButton",
        ).pack(side="right", padx=6)

    def _overrides(self) -> dict[str, str]:
        overrides = self.ctx.cfg.get("agent.paths", {}) or {}
        return overrides if isinstance(overrides, dict) else {}

    def _reload(self) -> None:
        """先立刻显示窗口，再把本机 CLI 扫描放到后台线程。"""
        if self._scanning:
            return
        self._scanning = True
        self._clear_body()
        row = self._build_intro()
        self._add_row(row, "默认 API 模型", "可用", "跟随设置",
                      "跟随设置页的接口与模型",
                      "-", "deepseek", None)
        ttk.Label(self._body, text="正在扫描本机可用的 CLI…",
                  style="Hint.TLabel").grid(
            row=row + 1, column=0, columnspan=7, sticky="w", pady=(6, 0)
        )
        self._body.rowconfigure(row + 1, weight=1)
        for col in range(6):
            self._body.columnconfigure(col, weight=1 if col in (3, 4) else 0)
        self._rescan_btn.state(["disabled"])
        threading.Thread(target=self._scan_worker, daemon=True).start()

    def _scan_worker(self) -> None:
        error = ""
        try:
            statuses = discover(self._overrides())
        except Exception as exc:  # noqa: BLE001 - 扫描失败也要把原因显示出来
            statuses, error = [], str(exc)
        self.app.ui_call(lambda: self._render_statuses(statuses, error))

    def _render_statuses(self, statuses: list[AgentStatus], error: str) -> None:
        if not self.winfo_exists():
            return
        self._scanning = False
        self._statuses = statuses
        self._clear_body()
        row = self._build_intro()
        if error:
            ttk.Label(self._body, text=f"扫描失败：{error}",
                      style="Hint.TLabel").grid(
                row=row, column=0, columnspan=7, sticky="w", pady=(0, 4)
            )
            row += 1
        self._add_row(row, "默认 API 模型", "可用", "跟随设置",
                      "跟随设置页的接口与模型",
                      "-", "deepseek", None)
        row += 1
        for status in statuses:
            self._add_row(
                row, status.spec.name, status.state_text,
                status.version or "-",
                status.cli_path or status.spec.note or "-",
                str(status.spec.skill_dir),
                status.spec.id if status.can_auto else "",
                status,
            )
            row += 1
        for col in range(6):
            self._body.columnconfigure(col, weight=1 if col in (3, 4) else 0)
        self._body.rowconfigure(row, weight=1)
        self._rescan_btn.state(["!disabled"])
        self._maybe_warn_missing(self.source_var.get())

    def _clear_body(self) -> None:
        for child in self._body.winfo_children():
            child.destroy()
        self._install_vars.clear()

    def _build_intro(self) -> int:
        """标题、推荐语和表头；返回下一个可用的行号。"""
        head = ttk.Frame(self._body)
        head.grid(row=0, column=0, columnspan=7, sticky="w", pady=(0, 4))
        ttk.Label(head, text="代理", style="Title.TLabel").pack(side="left")
        HelpButton(head, AGENT_HELP, self.app, title="代理怎么用").pack(
            side="left", padx=(8, 0)
        )
        self._hint = ttk.Label(
            self._body,
            text="推荐：保持「默认 API 模型」选中，点右下角「用默认 API 模型并保存」。"
                 "想用 CLI 代理就在「AI 来源」列选中它再保存；鼠标移到「?」看完整说明。",
            style="Hint.TLabel", wraplength=1100, justify="left",
        )
        self._hint.grid(row=1, column=0, columnspan=7, sticky="w", pady=(0, 8))
        ttk.Separator(self._body).grid(row=2, column=0, columnspan=7,
                                      sticky="ew", pady=(0, 8))
        ttk.Label(
            self._body,
            text="高级选项（不懂可以忽略，直接用上面的「用默认 API 模型并保存」）",
            style="Hint.TLabel",
        ).grid(row=3, column=0, columnspan=7, sticky="w", pady=(0, 4))

        headers = ["代理", "状态", "版本", "CLI / 说明", "skill 目录", "AI 来源", "安装 skill"]
        for col, text in enumerate(headers):
            ttk.Label(self._body, text=text).grid(
                row=4, column=col, sticky="w", padx=(0, 10), pady=(0, 6)
            )
        return 5

    def _add_row(self, row: int, name: str, state: str, version: str,
                 cli_text: str, skill_dir: str, source_value: str,
                 status: AgentStatus | None) -> None:
        ttk.Label(self._body, text=name).grid(
            row=row, column=0, sticky="w", padx=(0, 10), pady=4
        )
        ttk.Label(self._body, text=state, style="Info.TLabel").grid(
            row=row, column=1, sticky="w", padx=(0, 10), pady=4
        )
        ttk.Label(self._body, text=version or "-").grid(
            row=row, column=2, sticky="w", padx=(0, 10), pady=4
        )
        is_path = cli_text.startswith(("C:", "D:", "E:", "\\", "/", "~"))
        shown_cli = self._one_line(cli_text, 250) if is_path else cli_text
        cli_label = ttk.Label(self._body, text=shown_cli)
        cli_label.grid(row=row, column=3, sticky="w", padx=(0, 10), pady=4)
        if is_path:
            Tooltip(cli_label, cli_text, self.app)
        skill_text = self._one_line(skill_dir, 280)
        skill_label = ttk.Label(self._body, text=skill_text)
        skill_label.grid(row=row, column=4, sticky="w", padx=(0, 10), pady=4)
        if skill_dir and skill_dir != "-":
            Tooltip(skill_label, skill_dir, self.app)
        radio = ttk.Radiobutton(
            self._body, text="", variable=self.source_var, value=source_value
        )
        if status is not None and not status.can_auto:
            radio.state(["disabled"])
        radio.grid(row=row, column=5, sticky="w", padx=(0, 10), pady=4)
        if status is None:
            ttk.Label(self._body, text="-").grid(row=row, column=6, sticky="w", pady=4)
            return
        var = tk.BooleanVar(value=False)
        self._install_vars[status.spec.id] = var
        check = ttk.Checkbutton(self._body, variable=var)
        if not status.installed:
            check.state(["disabled"])
        check.grid(row=row, column=6, sticky="w", pady=4)

    def _one_line(self, text: str, base_px: int) -> str:
        """长路径只显示一行；放不下时保留头尾、中间省略，悬停可看完整路径。"""
        if not text or text in ("-", "—"):
            return text or "-"
        limit = max(80, int(base_px * theme.current_scale(self)))
        font = tkfont.Font(font=("Segoe UI", 10))
        if font.measure(text) <= limit:
            return text
        for keep in range(len(text) - 1, 9, -1):
            head = keep * 2 // 3
            tail = keep - head
            candidate = text[:head] + "…" + text[-tail:]
            if font.measure(candidate) <= limit:
                return candidate
        return text[:9] + "…"

    def _maybe_warn_missing(self, provider: str) -> None:
        if provider == "deepseek":
            return
        status = next((s for s in self._statuses if s.spec.id == provider), None)
        if status is None or not status.can_auto:
            self.source_var.set("deepseek")
            messagebox.showwarning(
                "AI 来源不可用",
                f"之前选择的「{provider}」现在没有可用的 CLI，已临时切回默认 API 模型。\n"
                "请重新扫描，或手动指定它的 CLI 后再保存。",
                parent=self,
            )

    # --- 动作 ---
    def _manual_cli(self) -> None:
        agent_id = self.source_var.get()
        if agent_id == "deepseek":
            messagebox.showinfo("提示", "先在上方选中一个代理，再手动指定它的 CLI。")
            return
        status = next((s for s in self._statuses if s.spec.id == agent_id), None)
        if status is None:
            return
        path = filedialog.askopenfilename(
            title=f"选择 {status.spec.name} 的 CLI",
            filetypes=[("可执行文件", "*.exe *.cmd *.bat"), ("所有文件", "*.*")],
        )
        if not path:
            return
        paths = dict(self.ctx.cfg.get("agent.paths", {}) or {})
        paths[agent_id] = path
        self.ctx.cfg.set("agent.paths", paths)
        self.ctx.cfg.save()
        self._reload()

    def _install(self) -> None:
        selected = [agent_id for agent_id, var in self._install_vars.items() if var.get()]
        if not selected:
            messagebox.showinfo("没有选择", "先勾选要安装 skill 的代理。")
            return
        results = install_skill(selected, overrides=self._overrides())
        lines = [f"{item['name']}：{item['message']}" for item in results]
        for item in results:
            self.ctx.logger.info("skill 安装 %s：%s", item["name"], item["message"])
        messagebox.showinfo("安装结果", "\n".join(lines))
        self._reload()

    def _use_builtin(self) -> None:
        """最省事的路径：直接用默认 API 模型，不碰代理。"""
        self.source_var.set("deepseek")
        self._save()

    def _help(self) -> None:
        messagebox.showinfo("怎么选", plain_text(AGENT_HELP), parent=self)

    def _save(self) -> None:
        provider = self.source_var.get()
        if provider != "deepseek":
            status = next((s for s in self._statuses if s.spec.id == provider), None)
            if status is None or not status.can_auto:
                messagebox.showwarning(
                    "不能保存",
                    "这个代理没有可用的 CLI，不能作为自动 AI 来源。\n"
                    "请重新扫描或手动指定 CLI。",
                )
                return
        self.ctx.cfg.set("agent.provider", provider)
        self.ctx.cfg.save()
        self.ctx.logger.info("AI 来源切换为 %s", provider)
        self.app.refresh_ai_source()
        self._close()

    def _close(self) -> None:
        self.app._agent_pick_dialog = None
        self.destroy()


class AgentErrorDialog(tk.Toplevel):
    def __init__(self, app, ctx, details: dict):
        super().__init__(app)
        self.app = app
        self.ctx = ctx
        self.details = details or {}
        self.title("代理调用失败")
        self.transient(app)
        self.grab_set()
        self.attributes("-topmost", True)
        palette = theme.palette(app.theme_name)
        self.configure(bg=palette["bg"])
        self._build(palette)
        self.protocol("WM_DELETE_WINDOW", self._stop)
        _center(self, app, 820, 600)

    def _build(self, palette: dict) -> None:
        body = ttk.Frame(self, padding=16)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="代理调用失败", style="Title.TLabel").pack(anchor="w")
        agent = self.details.get("agent", "agent")
        reason = self.details.get("reason_text", "未知错误")
        ttk.Label(
            body,
            text=f"{agent} 调用失败：{reason}",
            style="Info.TLabel",
        ).pack(anchor="w", pady=(6, 4))

        text = tk.Text(
            body, height=11, wrap="word", relief="flat", borderwidth=0,
            highlightthickness=1, padx=10, pady=8,
            bg=palette["surface"], fg=palette["fg"],
            insertbackground=palette["fg"],
            selectbackground=palette["accent"],
            selectforeground=palette["select_fg"],
            highlightbackground=palette["border"],
            highlightcolor=palette["accent"],
        )
        text.pack(fill="both", expand=True, pady=6)
        lines = [
            f"代理：{agent}",
            f"原因：{reason}",
            f"命令：{self.details.get('command') or '-'}",
            f"退出码：{self.details.get('returncode') if self.details.get('returncode') is not None else '-'}",
            "",
            "stderr（最后 4000 字）：",
            self.details.get("stderr") or "（空）",
        ]
        text.insert("1.0", "\n".join(lines))
        text.configure(state="disabled")

        self._actions = ttk.Frame(body)
        self._actions.pack(fill="x", pady=(6, 0))
        ttk.Button(self._actions, text="继续使用代理", command=self._continue_agent,
                   style="Accent.TButton").pack(side="left")
        ttk.Button(self._actions, text="改用默认 API 模型", command=self._use_api).pack(
            side="left", padx=8
        )
        ttk.Button(self._actions, text="停止任务", command=self._stop).pack(side="left")

        self._suggest = ttk.Frame(body)
        suggestions = self.details.get("suggestions") or []
        ttk.Label(self._suggest, text="可能原因与建议", style="Info.TLabel").pack(
            anchor="w", pady=(8, 4)
        )
        for index, item in enumerate(suggestions, start=1):
            ttk.Label(self._suggest, text=f"{index}. {item}", wraplength=740,
                      justify="left").pack(anchor="w", pady=2)
        buttons = ttk.Frame(self._suggest)
        buttons.pack(fill="x", pady=(8, 0))
        ttk.Button(buttons, text="重试", command=self._retry,
                   style="Accent.TButton").pack(side="left")
        ttk.Button(buttons, text="返回", command=self._back).pack(side="left", padx=8)

    # --- 动作 ---
    def _continue_agent(self) -> None:
        self._actions.pack_forget()
        self._suggest.pack(fill="x", pady=(4, 0))

    def _back(self) -> None:
        self._suggest.pack_forget()
        self._actions.pack(fill="x", pady=(6, 0))

    def _retry(self) -> None:
        self._resolve("retry")

    def _use_api(self) -> None:
        key = self.ctx.load_key()
        base = str(self.ctx.cfg.get("model.base_url", "") or "").strip()
        if not key or not base:
            messagebox.showwarning(
                "API 模型不可用",
                "设置页还没有配置 API Key 或接口地址。\n"
                "请先去「设置」里填好，再回来选「改用 API 模型」。",
                parent=self,
            )
            return
        self._resolve("api")

    def _stop(self) -> None:
        self._resolve("stop")

    def _resolve(self, choice: str) -> None:
        self.ctx.resolve_agent_decision(choice)
        self.app._agent_error_dialog = None
        self.destroy()
