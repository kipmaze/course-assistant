"""界面主题：参照 Apple HIG 的语义色、字体层级与控件样式。

设计原则：
- 一套语义色同时覆盖浅色 / 深色，颜色只表达一种含义。
- 字体只用一种字族（Segoe UI），靠字号和字重建立层级。
- 控件保留系统习惯尺寸，桌面端最小点击区域约 28px。
"""

from __future__ import annotations

import ctypes
import tkinter as tk
from tkinter import ttk

PALETTES: dict[str, dict[str, str]] = {
    "dark": {
        "bg": "#1c1c1e",
        "panel": "#2c2c2e",
        "surface": "#242426",
        "field": "#2c2c2e",
        "fg": "#f5f5f7",
        "muted": "#a1a1a6",
        "sidebar": "#141416",
        "sidebar_fg": "#a1a1a6",
        "selected": "#2c2c2e",
        "border": "#3a3a3c",
        "separator": "#38383a",
        "accent": "#0a84ff",
        "accent_hover": "#3d9bff",
        "hover": "#323234",
        "tab_bg": "#242426",
        "tab_active": "#2c2c2e",
        "status_bg": "#141416",
        "select_fg": "#ffffff",
        "success": "#30d158",
        "warning": "#ff9f0a",
        "danger": "#ff453a",
    },
    "light": {
        "bg": "#f5f5f7",
        "panel": "#ffffff",
        "surface": "#ffffff",
        "field": "#ffffff",
        "fg": "#1d1d1f",
        "muted": "#6e6e73",
        "sidebar": "#e9e9ed",
        "sidebar_fg": "#4b4b50",
        "selected": "#dcdce3",
        "border": "#c7c7cc",
        "separator": "#d2d2d7",
        "accent": "#0071e3",
        "accent_hover": "#0062c4",
        "hover": "#e0e0e6",
        "tab_bg": "#ececf0",
        "tab_active": "#ffffff",
        "status_bg": "#ececf0",
        "select_fg": "#ffffff",
        "success": "#1a7f37",
        "warning": "#9a5b00",
        "danger": "#d70015",
    },
}

FONT_FAMILY = "Segoe UI"


def palette(name: str) -> dict[str, str]:
    return PALETTES.get(name, PALETTES["dark"])


def current_scale(root: tk.Misc) -> float:
    try:
        return max(1.0, float(root.tk.call("tk", "scaling")) / 1.3333)
    except (tk.TclError, ValueError):
        return 1.0


def set_titlebar(win: tk.Misc, dark: bool) -> None:
    """让 Windows 标题栏跟随深浅外观（Windows 10/11）。"""
    try:
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetAncestor(win.winfo_id(), 2)
        value = ctypes.c_int(1 if dark else 0)
        for attribute in (20, 19):
            result = ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attribute, ctypes.byref(value), ctypes.sizeof(value)
            )
            if result == 0:
                return
    except Exception:  # noqa: BLE001 - 非 Windows 或系统不支持时忽略
        pass


def apply(root: tk.Misc, name: str) -> dict[str, str]:
    p = palette(name)
    scale = current_scale(root)
    px = lambda value: max(1, int(round(value * scale)))  # noqa: E731
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass

    base_font = (FONT_FAMILY, 10)
    style.configure(".", font=base_font, background=p["bg"], foreground=p["fg"])
    style.configure("TFrame", background=p["bg"])
    style.configure("TLabel", background=p["bg"], foreground=p["fg"])

    # 字体层级：页面标题 / 卡片标题 / 数值 / 说明
    style.configure("PageTitle.TLabel", background=p["bg"], foreground=p["fg"],
                    font=(FONT_FAMILY, 18, "bold"))
    style.configure("Title.TLabel", background=p["bg"], foreground=p["fg"],
                    font=(FONT_FAMILY, 16, "bold"))
    style.configure("Caption.TLabel", background=p["bg"], foreground=p["muted"],
                    font=(FONT_FAMILY, 9))
    style.configure("Hint.TLabel", background=p["bg"], foreground=p["muted"],
                    font=(FONT_FAMILY, 9))
    style.configure("Info.TLabel", background=p["bg"], foreground=p["accent"],
                    font=(FONT_FAMILY, 10))
    style.configure("CardTitle.TLabel", background=p["panel"], foreground=p["muted"],
                    font=(FONT_FAMILY, 9, "bold"))
    style.configure("CardValue.TLabel", background=p["panel"], foreground=p["fg"],
                    font=(FONT_FAMILY, 11))
    style.configure("Card.TFrame", background=p["panel"])

    # 按钮：桌面端舒适点击区域，悬停 / 键盘焦点都有反馈
    style.configure(
        "TButton", padding=(px(14), px(7)), font=(FONT_FAMILY, 10),
        background=p["panel"], foreground=p["fg"], bordercolor=p["border"],
        focusthickness=px(1), focuscolor=p["accent"], relief="flat",
    )
    style.map(
        "TButton",
        background=[("disabled", p["bg"]), ("pressed", p["selected"]),
                    ("active", p["hover"])],
        foreground=[("disabled", p["muted"])],
        bordercolor=[("focus", p["accent"]), ("active", p["border"])],
    )
    style.configure(
        "Accent.TButton", padding=(px(16), px(8)), font=(FONT_FAMILY, 10, "bold"),
        background=p["accent"], foreground=p["select_fg"], bordercolor=p["accent"],
        focusthickness=px(1), focuscolor=p["select_fg"], relief="flat",
    )
    style.map(
        "Accent.TButton",
        background=[("disabled", p["border"]), ("pressed", p["accent_hover"]),
                    ("active", p["accent_hover"])],
        foreground=[("disabled", p["muted"])],
    )
    style.configure(
        "Ghost.TButton", padding=(px(12), px(6)), font=(FONT_FAMILY, 10),
        background=p["bg"], foreground=p["accent"], bordercolor=p["bg"],
        focusthickness=px(1), focuscolor=p["accent"], relief="flat",
    )
    style.map(
        "Ghost.TButton",
        background=[("active", p["hover"]), ("pressed", p["selected"])],
        foreground=[("disabled", p["muted"])],
    )
    style.configure("Danger.TButton", foreground=p["danger"])

    # 页签：仅知到页内部使用，做成轻量分段控件
    style.configure("TNotebook", background=p["bg"], borderwidth=0,
                    tabmargins=(0, 0, 0, px(8)))
    style.configure(
        "TNotebook.Tab", padding=(px(18), px(8)), font=(FONT_FAMILY, 10),
        background=p["tab_bg"], foreground=p["muted"], borderwidth=0,
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", p["tab_active"])],
        foreground=[("selected", p["accent"])],
        expand=[("selected", (0, 0, 0, 0))],
    )

    # 分组：只保留一条细边，避免卡片里再套一层底色
    style.configure(
        "TLabelframe", background=p["bg"], bordercolor=p["separator"],
        borderwidth=1, relief="solid", padding=px(10),
    )
    style.configure("TLabelframe.Label", background=p["bg"], foreground=p["muted"],
                    font=(FONT_FAMILY, 9, "bold"))

    for name_ in ("TEntry", "TSpinbox", "TCombobox"):
        style.configure(name_, fieldbackground=p["field"], background=p["field"],
                        foreground=p["fg"], bordercolor=p["border"],
                        lightcolor=p["border"], darkcolor=p["border"],
                        padding=px(7), insertcolor=p["fg"], arrowcolor=p["muted"])
    style.map("TEntry", bordercolor=[("focus", p["accent"])], lightcolor=[("focus", p["accent"])])
    style.map("TSpinbox", bordercolor=[("focus", p["accent"])],
              fieldbackground=[("disabled", p["bg"])])
    style.map("TCombobox",
              fieldbackground=[("readonly", p["field"])],
              foreground=[("readonly", p["fg"])],
              selectbackground=[("readonly", p["field"])],
              selectforeground=[("readonly", p["fg"])],
              bordercolor=[("focus", p["accent"])])
    style.configure("TCheckbutton", background=p["bg"], foreground=p["fg"],
                    focuscolor=p["bg"], padding=px(2))
    style.map("TCheckbutton",
              indicatorcolor=[("selected", p["accent"]), ("!selected", p["field"])])
    style.configure("TRadiobutton", background=p["bg"], foreground=p["fg"],
                    focuscolor=p["bg"], padding=px(2))
    style.map("TRadiobutton",
              indicatorcolor=[("selected", p["accent"]), ("!selected", p["field"])])

    # 列表：保持内容优先，表头轻、行高足够
    style.configure("Treeview", background=p["surface"], fieldbackground=p["surface"],
                    foreground=p["fg"], bordercolor=p["border"], borderwidth=0,
                    rowheight=px(30), font=(FONT_FAMILY, 10))
    style.configure("Treeview.Heading", background=p["panel"], foreground=p["muted"],
                    padding=(px(10), px(7)), font=(FONT_FAMILY, 9, "bold"),
                    bordercolor=p["separator"], relief="flat")
    style.map("Treeview.Heading", background=[("active", p["hover"])])
    style.map("Treeview",
              background=[("selected", p["accent"])],
              foreground=[("selected", p["select_fg"])])

    style.configure("TScrollbar", background=p["surface"], troughcolor=p["bg"],
                    bordercolor=p["bg"], arrowcolor=p["muted"],
                    lightcolor=p["surface"], darkcolor=p["surface"], gripcount=0)
    style.configure("TPanedwindow", background=p["bg"], sashwidth=px(6))
    style.configure("Horizontal.TProgressbar", background=p["accent"],
                    troughcolor=p["surface"], bordercolor=p["separator"],
                    lightcolor=p["accent"], darkcolor=p["accent"], thickness=px(6))

    # 底部状态栏
    style.configure("Status.TFrame", background=p["status_bg"])
    style.configure("Status.TLabel", background=p["status_bg"], foreground=p["muted"],
                    font=(FONT_FAMILY, 9), padding=(px(10), px(5)))
    style.configure("StatusAccent.TLabel", background=p["status_bg"],
                    foreground=p["accent"], font=(FONT_FAMILY, 9),
                    padding=(px(10), px(5)))

    # 下拉框弹出列表
    root.option_add("*TCombobox*Listbox.background", p["field"])
    root.option_add("*TCombobox*Listbox.foreground", p["fg"])
    root.option_add("*TCombobox*Listbox.selectBackground", p["accent"])
    root.option_add("*TCombobox*Listbox.selectForeground", p["select_fg"])

    if isinstance(root, (tk.Tk, tk.Toplevel)):
        root.configure(bg=p["bg"])
        set_titlebar(root, name == "dark")
    _restyle_tk_widgets(root, p, px)
    return p


def _restyle_tk_widgets(widget: tk.Misc, p: dict[str, str], px) -> None:
    """tk.Text / tk.Listbox 不走 ttk 样式，递归统一配色。"""
    for child in widget.winfo_children():
        if isinstance(child, tk.Text):
            child.configure(
                background=p["surface"], foreground=p["fg"],
                insertbackground=p["fg"], selectbackground=p["accent"],
                selectforeground=p["select_fg"], relief="flat",
                borderwidth=0, highlightthickness=1,
                highlightbackground=p["separator"], highlightcolor=p["accent"],
                padx=px(10), pady=px(8), spacing1=px(1), spacing3=px(2),
            )
        elif isinstance(child, tk.Listbox):
            child.configure(
                background=p["surface"], foreground=p["fg"],
                selectbackground=p["accent"], selectforeground=p["select_fg"],
                relief="flat", borderwidth=0, highlightthickness=1,
                highlightbackground=p["separator"], highlightcolor=p["accent"],
            )
        elif callable(getattr(child, "_theme_repaint", None)):
            child._theme_repaint(p)
        elif isinstance(child, tk.Toplevel):
            child.configure(bg=p["bg"])
        _restyle_tk_widgets(child, p, px)
