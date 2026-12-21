"""主窗口：侧边栏导航 + 页面标题栏 + 全局事件泵。"""

from __future__ import annotations

import queue
import threading
import tkinter as tk
from datetime import datetime
from tkinter import ttk

from ..ai.pricing import display_cost
from ..core.context import Context
from ..core.sound import play_task_chime
from ..device.adb import Adb
from ..device.ime import ImeManager
from . import theme
from .page_billing import BillingPage
from .page_chaoxing import ChaoxingPage
from .page_device import DevicePage
from .page_doc import DocPage
from .page_generic import GenericPage
from .page_history import HistoryPage
from .page_mirror import MirrorPage
from .page_settings import SettingsPage
from .page_zhidao import ZhidaoPage

SECTIONS = [
    ("设备", "连接手机、检查环境与调试"),
    ("投屏", "在电脑上查看并操作手机"),
    ("学习通", "自动翻题、作答、交卷"),
    ("知到", "问答发布与题目作答"),
    ("通用答题", "任意平台，有题就能答"),
    ("文档答题", "Word / PDF 作业，批量给出答案"),
    ("计费", "Token 用量与费用估算"),
    ("历史", "回看任务记录与题目详情"),
    ("设置", "模型、密钥与设备路径"),
]


class _SidebarItem(tk.Frame):
    """侧边栏导航项：选中时用强调色竖条 + 加粗文字，不只靠颜色区分。"""

    def __init__(self, parent, text: str, index: int, command, scale: float):
        super().__init__(parent, cursor="hand2")
        self._index = index
        self._command = command
        self._selected = False
        self._hover = False
        self._indicator = tk.Frame(self, width=max(2, int(3 * scale)))
        self._indicator.pack(side="left", fill="y")
        self._label = tk.Label(
            self, text=text, anchor="w",
            font=(theme.FONT_FAMILY, 10),
            padx=int(14 * scale), pady=int(9 * scale),
        )
        self._label.pack(side="left", fill="x", expand=True)
        for widget in (self, self._label):
            widget.bind("<Button-1>", lambda _e: self._command(self._index))
            widget.bind("<Enter>", self._on_enter)
            widget.bind("<Leave>", self._on_leave)

    def _on_enter(self, _event=None) -> None:
        self._hover = True
        self.restyle(self._palette)

    def _on_leave(self, _event=None) -> None:
        self._hover = False
        self.restyle(self._palette)

    def set_selected(self, selected: bool) -> None:
        self._selected = selected
        self.restyle(self._palette)

    def restyle(self, p: dict[str, str]) -> None:
        self._palette = p
        if self._selected:
            bg, fg = p["selected"], p["fg"]
            font = (theme.FONT_FAMILY, 10, "bold")
        elif self._hover:
            bg, fg = p["hover"], p["fg"]
            font = (theme.FONT_FAMILY, 10)
        else:
            bg, fg = p["sidebar"], p["sidebar_fg"]
            font = (theme.FONT_FAMILY, 10)
        self.configure(bg=bg)
        self._label.configure(bg=bg, fg=fg, font=font)
        self._indicator.configure(bg=p["accent"] if self._selected else bg)


class MainWindow(tk.Tk):
    def __init__(self, ctx: Context):
        super().__init__()
        self.ctx = ctx
        self._pages: list = []
        self._current = -1
        self._status_var = tk.StringVar(value="就绪")
        self._ai_var = tk.StringVar(value="AI · DeepSeek Flash")
        self.balance_var = tk.StringVar(value="余额 --")
        self._balance_busy = False
        self._pending_cost_text = ""
        self._reported_tasks: set[int] = set()
        self._title_var = tk.StringVar(value="")
        self._subtitle_var = tk.StringVar(value="")
        self._ui_queue: "queue.Queue" = queue.Queue()
        self._agent_pick_dialog = None
        self._agent_error_dialog = None
        self._build()
        self._pump_job = self.after(120, self._pump)
        self._balance_job = self.after(1200, self.refresh_balance_async)

    # --- 构建 ---
    def _build(self) -> None:
        self.title("课程助手 · Course Assistant")
        scale = theme.current_scale(self)
        self._ui_scale = scale
        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        width = min(int(1240 * scale), max(980, screen_w - 120))
        height = min(int(820 * scale), max(640, screen_h - 140))
        left = max(0, (screen_w - width) // 2)
        top = max(0, (screen_h - height) // 2)
        self.geometry(f"{width}x{height}+{left}+{top}")
        self.minsize(int(980 * scale), int(640 * scale))

        # 底部状态栏先占位，保证始终贴底
        self._status_bar = tk.Frame(self)
        self._status_bar.pack(side="bottom", fill="x")
        self._status_sep = tk.Frame(self._status_bar, height=1)
        self._status_sep.pack(fill="x")
        status_inner = ttk.Frame(self._status_bar, style="Status.TFrame")
        status_inner.pack(fill="x")
        ttk.Label(status_inner, textvariable=self._status_var,
                  style="Status.TLabel", anchor="w").pack(
            side="left", fill="x", expand=True
        )
        ttk.Label(status_inner, textvariable=self._ai_var,
                  style="StatusAccent.TLabel").pack(side="right")
        ttk.Label(status_inner, textvariable=self.balance_var,
                  style="Status.TLabel").pack(side="right", padx=(0, 16))

        shell = ttk.Frame(self)
        shell.pack(fill="both", expand=True)

        # 左侧边栏：默认比原来窄一点，当前宽度作为可拖动的上限
        self._sidebar_max = int(220 * scale)
        self._sidebar_default = int(180 * scale)
        self._sidebar_min = int(150 * scale)
        stored_width = int(self.ctx.cfg.get("ui.sidebar_width", 0) or 0)
        sidebar_width = (stored_width * scale) if stored_width else self._sidebar_default
        sidebar_width = max(self._sidebar_min, min(self._sidebar_max, int(sidebar_width)))
        self._sidebar = tk.Frame(shell, width=sidebar_width)
        self._sidebar.pack(side="left", fill="y")
        self._sidebar.pack_propagate(False)

        # 拖拽分隔条：视觉上是一条细线，但左右留出更宽的抓取区域
        self._sash = tk.Frame(shell, width=max(8, int(14 * scale)),
                              cursor="sb_h_double_arrow")
        self._sash.pack(side="left", fill="y")
        self._sash.pack_propagate(False)
        self._sash_line = tk.Frame(self._sash, width=max(1, int(scale)))
        self._sash_line.pack(side="left", fill="y")
        for grip in (self._sash, self._sash_line):
            grip.bind("<Button-1>", self._resize_start)
            grip.bind("<B1-Motion>", self._resize_drag)
            grip.bind("<ButtonRelease-1>", self._resize_end)
            grip.bind("<Enter>", self._resize_hover_on)
            grip.bind("<Leave>", self._resize_hover_off)
            grip.bind("<Double-Button-1>", self._resize_reset)

        self._brand = tk.Frame(self._sidebar)
        self._brand.pack(fill="x", padx=int(20 * scale),
                         pady=(int(24 * scale), int(16 * scale)))
        self._brand_title = tk.Label(
            self._brand, text="课程助手", anchor="w",
            font=(theme.FONT_FAMILY, 15, "bold"),
        )
        self._brand_title.pack(fill="x")
        self._brand_caption = tk.Label(
            self._brand, text="Course Assistant", anchor="w",
            font=(theme.FONT_FAMILY, 8),
        )
        self._brand_caption.pack(fill="x", pady=(1, 0))

        self._nav = tk.Frame(self._sidebar)
        self._nav.pack(fill="x")

        self._sidebar_footer = tk.Frame(self._sidebar)
        self._sidebar_footer.pack(side="bottom", fill="x", padx=int(20 * scale),
                                  pady=int(16 * scale))
        self._footer_label = tk.Label(
            self._sidebar_footer, text="本地运行 · 任务记录保存在本机",
            anchor="w", justify="left", font=(theme.FONT_FAMILY, 8),
            wraplength=max(int(90 * scale),
                           self._sidebar_default - int(40 * scale)),
        )
        self._footer_label.pack(fill="x")

        # 右侧主区
        main = ttk.Frame(shell)
        main.pack(side="left", fill="both", expand=True)

        toolbar = ttk.Frame(main)
        toolbar.pack(fill="x", padx=int(24 * scale),
                     pady=(int(18 * scale), int(12 * scale)))
        text_box = ttk.Frame(toolbar)
        text_box.pack(side="left")
        ttk.Label(text_box, textvariable=self._title_var,
                  style="PageTitle.TLabel").pack(anchor="w")
        ttk.Label(text_box, textvariable=self._subtitle_var,
                  style="Caption.TLabel").pack(anchor="w", pady=(2, 0))
        ttk.Button(toolbar, text="代理", command=self.open_agent_dialog).pack(
            side="right"
        )
        ttk.Button(toolbar, text="外观", command=self.toggle_theme,
                   style="Ghost.TButton").pack(side="right", padx=(0, 8))

        self._toolbar_sep = tk.Frame(main, height=1)
        self._toolbar_sep.pack(fill="x", padx=int(24 * scale))

        self._page_container = ttk.Frame(main)
        self._page_container.pack(fill="both", expand=True)
        self._page_container.rowconfigure(0, weight=1)
        self._page_container.columnconfigure(0, weight=1)

        self.device_page = DevicePage(self._page_container, self)
        self.mirror_page = MirrorPage(self._page_container, self)
        self.chaoxing_page = ChaoxingPage(self._page_container, self)
        self.zhidao_page = ZhidaoPage(self._page_container, self)
        self.generic_page = GenericPage(self._page_container, self)
        self.doc_page = DocPage(self._page_container, self)
        self.billing_page = BillingPage(self._page_container, self)
        self.history_page = HistoryPage(self._page_container, self)
        self.settings_page = SettingsPage(self._page_container, self)
        pages = [
            self.device_page, self.mirror_page, self.chaoxing_page,
            self.zhidao_page, self.generic_page, self.doc_page,
            self.billing_page, self.history_page, self.settings_page,
        ]
        self._pages = pages
        for page in pages:
            page.grid(row=0, column=0, sticky="nsew")

        # 导航项（页面建好后再建，回调可直接切换）
        self._nav_items: list[_SidebarItem] = []
        for index, (title, _subtitle) in enumerate(SECTIONS):
            item = _SidebarItem(self._nav, title, index, self._select, scale)
            item.pack(fill="x", padx=int(8 * scale), pady=1)
            self._nav_items.append(item)

        for index in range(len(SECTIONS)):
            self.bind_all(
                f"<Control-Key-{index + 1}>",
                lambda _e, i=index: self._select(i),
            )
        self.bind_all("<Control-comma>", lambda _e: self._select(8))

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._theme = str(self.ctx.cfg.get("ui.theme", "dark") or "dark")
        self.apply_theme(self._theme)
        self._select(0)

        forced = getattr(self.ctx.cfg, "forced_model", None)
        if forced:
            self.set_status(
                f"检测到模型 {forced} 不是 Flash，已自动固定为 deepseek-flash（V4.1 Flash）"
            )
        self.refresh_ai_source()

    # --- 主题与导航 ---
    def apply_theme(self, name: str) -> None:
        self._theme = name if name in theme.PALETTES else "dark"
        palette = theme.apply(self, self._theme)
        self._repaint_shell(palette)
        for page in self._pages:
            handler = getattr(page, "on_theme", None)
            if handler:
                handler(self._theme)

    def _repaint_shell(self, p: dict[str, str]) -> None:
        self._sidebar.configure(bg=p["sidebar"])
        self._brand.configure(bg=p["sidebar"])
        self._brand_title.configure(bg=p["sidebar"], fg=p["fg"])
        self._brand_caption.configure(bg=p["sidebar"], fg=p["sidebar_fg"])
        self._nav.configure(bg=p["sidebar"])
        self._sidebar_footer.configure(bg=p["sidebar"])
        self._footer_label.configure(bg=p["sidebar"], fg=p["sidebar_fg"])
        self._status_bar.configure(bg=p["status_bg"])
        self._status_sep.configure(bg=p["separator"])
        self._toolbar_sep.configure(bg=p["separator"])
        self._sash.configure(bg=p["bg"])
        self._sash_line.configure(bg=p["separator"])
        for item in getattr(self, "_nav_items", []):
            item.restyle(p)

    # --- 侧边栏宽度拖拽 ---
    def _resize_start(self, event) -> None:
        self._resize_origin = event.x_root
        self._resize_width = self._sidebar.winfo_width()

    def _apply_sidebar_width(self, width: int, save: bool = False) -> None:
        width = max(self._sidebar_min, min(self._sidebar_max, int(width)))
        self._sidebar.configure(width=width)
        self._footer_label.configure(
            wraplength=max(int(90 * self._ui_scale),
                           width - int(40 * self._ui_scale))
        )
        if save:
            # 存逻辑宽度，换到不同 DPI 的屏幕也能保持相近比例
            self.ctx.cfg.set("ui.sidebar_width",
                             round(width / max(1.0, self._ui_scale)))
            self.ctx.cfg.save()

    def _resize_drag(self, event) -> None:
        width = self._resize_width + (event.x_root - self._resize_origin)
        self._apply_sidebar_width(width)

    def _resize_end(self, _event=None) -> None:
        self._apply_sidebar_width(self._sidebar.winfo_width(), save=True)

    def _resize_reset(self, _event=None) -> None:
        self._apply_sidebar_width(self._sidebar_default, save=True)

    def _resize_hover_on(self, _event=None) -> None:
        self._sash_line.configure(bg=theme.palette(self._theme)["accent"])

    def _resize_hover_off(self, _event=None) -> None:
        self._sash_line.configure(bg=theme.palette(self._theme)["separator"])

    def _select(self, index: int) -> None:
        if not (0 <= index < len(self._pages)):
            return
        self._current = index
        page = self._pages[index]
        page.tkraise()
        title, subtitle = SECTIONS[index]
        self._title_var.set(title)
        self._subtitle_var.set(subtitle)
        for i, item in enumerate(self._nav_items):
            item.set_selected(i == index)

    def toggle_theme(self) -> None:
        name = "light" if self._theme == "dark" else "dark"
        self.ctx.cfg.set("ui.theme", name)
        self.ctx.cfg.save()
        self.apply_theme(name)
        settings = getattr(self, "settings_page", None)
        if settings is not None:
            settings.sync_theme_label(name)

    @property
    def theme_name(self) -> str:
        return getattr(self, "_theme", "dark")

    def open_tab(self, index: int) -> None:
        self._select(index)

    def open_agent_dialog(self) -> None:
        existing = self._agent_pick_dialog
        if existing is not None and existing.winfo_exists():
            existing.lift()
            existing.focus_set()
            return
        from .agent_dialog import AgentDialog

        self._agent_pick_dialog = AgentDialog(self)

    def refresh_ai_source(self) -> None:
        provider = str(self.ctx.cfg.get("agent.provider", "deepseek") or "deepseek")
        provider = provider.strip().lower()
        if provider in ("", "deepseek", "api"):
            text = "AI · DeepSeek Flash"
        else:
            from ..agent.discovery import find_status

            overrides = self.ctx.cfg.get("agent.paths", {}) or {}
            status = find_status(
                provider, overrides if isinstance(overrides, dict) else {},
                check_version=False,
            )
            text = f"AI · {status.spec.name if status else provider}"
        self._ai_var.set(text)

    def _show_agent_error(self, details: dict) -> None:
        existing = self._agent_error_dialog
        if existing is not None and existing.winfo_exists():
            existing.lift()
            return
        from .agent_dialog import AgentErrorDialog

        self._agent_error_dialog = AgentErrorDialog(self, self.ctx, details)

    def set_status(self, text: str) -> None:
        self._status_var.set(text)

    def refresh_balance_async(self) -> None:
        """后台查询余额，避免网络请求卡住界面。"""
        if self._balance_busy:
            return
        self._balance_busy = True
        self.balance_var.set("余额 查询中…")
        threading.Thread(target=self._balance_worker, daemon=True).start()

    def _balance_worker(self) -> None:
        text = "余额不可用"
        try:
            info = self.ctx.make_api_client().fetch_balance()
            total = str(info.get("total") or "").strip()
            available = info.get("available", True)
            if total and available:
                currency = str(info.get("currency") or "CNY").upper()
                symbol = "¥" if currency in ("CNY", "RMB", "CN") else f"{currency} "
                text = f"余额 {symbol}{total}"
            elif total:
                text = f"余额不可用（总额 {total}）"
        except Exception:  # noqa: BLE001 - 余额查询失败不影响主流程
            text = "余额不可用"

        def apply() -> None:
            self._balance_busy = False
            self.balance_var.set(text)
            if self._pending_cost_text:
                self.set_status(f"{self._pending_cost_text}，{text}")
                self._pending_cost_text = ""

        self.ui_call(apply)

    def _report_task_usage(self, task_id: int = 0) -> None:
        """任务结束后在本场任务只汇报一次花费与总用时，并刷新余额。"""
        if task_id:
            task = self.ctx.store.get_task(task_id)
            # 没产生 token 的任务不报花费，避免 0 元噪音
            if task is None or int(task["total_tokens"] or 0) <= 0:
                return
        else:
            task = self.ctx.store.latest_usage_task()
        if task is None:
            return
        task_id = int(task["id"])
        if task_id in self._reported_tasks:
            return
        self._reported_tasks.add(task_id)
        price_in = float(self.ctx.cfg.get("model.pricing.input_per_m", 0) or 0)
        price_out = float(self.ctx.cfg.get("model.pricing.output_per_m", 0) or 0)
        cost = display_cost(task["prompt_tokens"], task["completion_tokens"],
                            task["cost"], price_in, price_out)
        currency = str(self.ctx.cfg.get("model.currency", "CNY") or "CNY")
        duration = self._duration_text(task["started_at"], task["finished_at"])
        self._pending_cost_text = f"本次任务花费 {cost:.4f} {currency}"
        if duration:
            self._pending_cost_text += f"，本次任务总用时 {duration}"
        self.set_status(f"{self._pending_cost_text}，正在更新余额…")
        self.ctx.logger.info("任务 #%s 花费 %.4f %s", task_id, cost, currency)
        try:
            if task["kind"] == "chaoxing":
                self.chaoxing_page.append_system(self._pending_cost_text)
            elif task["kind"] == "zhidao_quiz":
                self.zhidao_page.append_system(self._pending_cost_text, "quiz")
            elif task["kind"] == "generic":
                self.generic_page.append_system(self._pending_cost_text)
            elif task["kind"] == "doc":
                self.doc_page.append_system(self._pending_cost_text)
            else:
                self.zhidao_page.append_system(self._pending_cost_text, "qa")
        except Exception:  # noqa: BLE001 - 页面日志写入失败不影响状态栏汇报
            self.ctx.logger.exception("写入任务花费日志失败")
        self.refresh_balance_async()

    @staticmethod
    def _duration_text(started_at, finished_at) -> str:
        """把任务的开始/结束时间差转成「X分Y秒」，计算失败时返回空串。"""
        try:
            start = datetime.strptime(str(started_at), "%Y-%m-%d %H:%M:%S")
            end = (datetime.strptime(str(finished_at), "%Y-%m-%d %H:%M:%S")
                   if finished_at else datetime.now())
        except (TypeError, ValueError):
            return ""
        seconds = max(0, int((end - start).total_seconds()))
        hours, remain = divmod(seconds, 3600)
        minutes, secs = divmod(remain, 60)
        if hours:
            return f"{hours}小时{minutes:02d}分{secs:02d}秒"
        if minutes:
            return f"{minutes}分{secs:02d}秒"
        return f"{secs}秒"

    def ui_call(self, fn) -> None:
        """工作线程更新界面的唯一入口：投递到主线程执行。"""
        self._ui_queue.put(fn)

    def _pump(self) -> None:
        while True:
            try:
                callback = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                callback()
            except Exception:  # noqa: BLE001 - 界面回调失败不能拖垮事件泵
                self.ctx.logger.exception("界面回调异常")
        for event in self.ctx.bus.drain():
            topic = event.get("topic", "")
            if topic == "chaoxing.state":
                progress = ""
                if event.get("index"):
                    progress = f"（{event.get('index')}/{event.get('total')}）"
                self.set_status(f"学习通：{event.get('message', '')}{progress}")
                if event.get("state") in ("awaiting_submit", "needs_manual", "done"):
                    play_task_chime()
            elif topic == "zhidao.state":
                progress = ""
                if event.get("index"):
                    progress = f"（{event.get('index')}/{event.get('total')}）"
                self.set_status(f"知到：{event.get('message', '')}{progress}")
                if event.get("state") in ("preview", "done"):
                    play_task_chime()
            elif topic == "zhidao.quiz.state":
                progress = ""
                if event.get("index"):
                    progress = f"（第 {event.get('index')} 题）"
                self.set_status(f"知到作答：{event.get('message', '')}{progress}")
                if event.get("state") in ("awaiting_submit", "needs_manual", "done"):
                    play_task_chime()
            elif topic == "zhidao.quiz.log":
                self.set_status(str(event.get("text", "")))
            elif topic == "generic.state":
                progress = ""
                if event.get("index"):
                    progress = f"（第 {event.get('index')} 题）"
                self.set_status(f"通用答题：{event.get('message', '')}{progress}")
                if event.get("state") in ("awaiting_submit", "needs_manual", "done"):
                    play_task_chime()
            elif topic == "generic.log":
                self.set_status(str(event.get("text", "")))
            elif topic == "doc.state":
                self.set_status(f"文档答题：{event.get('message', '')}")
                if event.get("state") in ("done", "error", "stopped"):
                    play_task_chime()
            elif topic == "doc.log":
                self.set_status(str(event.get("text", "")))
            elif topic == "agent.error":
                self._show_agent_error(event.get("error") or {})
            elif topic == "log":
                self.set_status(str(event.get("text", "")))
            elif topic in ("chaoxing.finished", "zhidao.finished",
                           "zhidao.quiz.finished", "generic.finished",
                           "doc.finished"):
                self._report_task_usage(int(event.get("task_id") or 0))
                play_task_chime()
            for page in self._pages:
                handler = getattr(page, "on_event", None)
                if handler:
                    handler(event)
        self._pump_job = self.after(120, self._pump)

    def _on_close(self) -> None:
        for job in (getattr(self, "_pump_job", None),
                    getattr(self, "_balance_job", None)):
            if job:
                try:
                    self.after_cancel(job)
                except tk.TclError:
                    pass
        try:
            self.ctx.resolve_agent_decision("stop")
            self.chaoxing_page.shutdown()
            self.zhidao_page.shutdown()
            self.generic_page.shutdown()
            self.doc_page.shutdown()
            self.mirror_page.shutdown()
            self._restore_ime()
        finally:
            self.destroy()

    def _restore_ime(self) -> None:
        """程序退出时兜底：如果还停在 ADBKeyboard，切回原来的输入法。"""
        try:
            adb = self.ctx.adb
            if adb is None:
                adb = Adb(self.ctx.cfg.adb_path,
                          self.ctx.cfg.get("device.serial", "") or "")
            ime = ImeManager(adb, "",
                             self.ctx.cfg.get("ime.fallback_restore", ""))
            if "adbkeyboard" in ime.current().lower():
                ime.restore()
        except Exception:
            pass
