"""鼠标悬停提示和圆形帮助按钮。"""

from __future__ import annotations

import re
import tkinter as tk
import tkinter.font as tkfont
from tkinter import messagebox

from . import theme

# 中文断行时不能出现在行首/行尾的标点
_NO_LINE_START = "，。、；：！？）》」』】”’%"
_NO_LINE_END = "（《「『【“‘"
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-/:]*|.")


def _wrap(text: str, font: tkfont.Font, max_width: int) -> list[str]:
    """按像素宽度断行，避免中文标点落在行首、英文单词被拆开。"""
    lines: list[str] = []
    line = ""
    width = 0.0
    for token in _TOKEN_RE.findall(text):
        token_width = font.measure(token)
        if line and width + token_width > max_width:
            if token in _NO_LINE_START:
                # 标点不放行首，允许略微悬挂
                line += token
                lines.append(line)
                line, width = "", 0.0
                continue
            if line and line[-1] in _NO_LINE_END:
                moved = line[-1]
                line = line[:-1]
                lines.append(line)
                line, width = moved, float(font.measure(moved))
            else:
                lines.append(line)
                line, width = "", 0.0
        line += token
        width += token_width
    if line:
        lines.append(line)
    return lines

# 提示文字支持的轻量排版：
#   "# " 开头  -> 小标题（强调色加粗）
#   "- " 开头  -> 圆点列表项
#   空行       -> 段落间距
#   其他       -> 普通段落


def plain_text(text: str) -> str:
    """去掉排版标记，供消息框等纯文本场景使用。"""
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.rstrip()
        if line.startswith("# "):
            if lines:
                lines.append("")
            lines.append(line[2:])
        elif line.startswith("- "):
            lines.append("• " + line[2:])
        else:
            lines.append(line)
    return "\n".join(lines)


class Tooltip:
    """鼠标停留在控件上时显示一段说明。"""

    def __init__(self, widget: tk.Misc, text: str, app=None,
                 delay: int = 300, wraplength: int = 560):
        self.widget = widget
        self.text = text
        self.app = app
        self.delay = delay
        self.wraplength = wraplength
        self._after: str | None = None
        self._tip: tk.Toplevel | None = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")
        widget.bind("<Destroy>", self._hide, add="+")

    def _schedule(self, _event=None) -> None:
        self._cancel()
        self._after = self.widget.after(self.delay, self._show)

    def _cancel(self) -> None:
        if self._after:
            try:
                self.widget.after_cancel(self._after)
            except tk.TclError:
                pass
            self._after = None

    def _show(self) -> None:
        self._after = None
        if self._tip is not None or not self.widget.winfo_exists():
            return
        name = getattr(self.app, "theme_name", "dark") if self.app else "dark"
        p = theme.palette(name)
        tip = tk.Toplevel(self.widget)
        tip.wm_overrideredirect(True)
        try:
            tip.attributes("-topmost", True)
        except tk.TclError:
            pass

        # 1px 边框 + 内边距，做成一张小卡片
        card = tk.Frame(tip, bg=p["border"])
        card.pack()
        inner = tk.Frame(card, bg=p["surface"], padx=14, pady=11)
        inner.pack(padx=1, pady=1)
        body_font = tkfont.Font(self.widget, family=theme.FONT_FAMILY, size=9)

        first = True
        for raw in self.text.splitlines():
            line = raw.rstrip()
            if not line.strip():
                tk.Frame(inner, bg=p["surface"], height=6).pack(fill="x")
                continue
            if line.startswith("# "):
                label = tk.Label(
                    inner, text=line[2:], bg=p["surface"], fg=p["accent"],
                    font=(theme.FONT_FAMILY, 9, "bold"), anchor="w",
                    justify="left", wraplength=self.wraplength,
                )
                label.pack(fill="x", anchor="w", pady=(0 if first else 10, 4))
            elif line.startswith("- "):
                row = tk.Frame(inner, bg=p["surface"])
                row.pack(fill="x", anchor="w", pady=1)
                tk.Label(
                    row, text="•", bg=p["surface"], fg=p["accent"],
                    font=(theme.FONT_FAMILY, 9, "bold"), width=2,
                    anchor="nw",
                ).pack(side="left", anchor="n")
                wrapped = "\n".join(
                    _wrap(line[2:], body_font, self.wraplength - 22)
                )
                tk.Label(
                    row, text=wrapped, bg=p["surface"], fg=p["fg"],
                    font=(theme.FONT_FAMILY, 9), anchor="w", justify="left",
                ).pack(side="left", fill="x", expand=True, anchor="n")
            else:
                wrapped = "\n".join(_wrap(line, body_font, self.wraplength))
                label = tk.Label(
                    inner, text=wrapped, bg=p["surface"], fg=p["fg"],
                    font=(theme.FONT_FAMILY, 9), anchor="w", justify="left",
                )
                label.pack(fill="x", anchor="w", pady=1)
            first = False

        tip.update_idletasks()
        x = self.widget.winfo_rootx() + self.widget.winfo_width() + 8
        y = self.widget.winfo_rooty() - 4
        w, h = tip.winfo_reqwidth(), tip.winfo_reqheight()
        sw, sh = tip.winfo_screenwidth(), tip.winfo_screenheight()
        if x + w > sw - 10:
            x = self.widget.winfo_rootx() - w - 8
        if y + h > sh - 10:
            y = sh - h - 10
        x = max(10, x)
        y = max(10, y)
        tip.wm_geometry(f"+{x}+{y}")
        self._tip = tip

    def _hide(self, _event=None) -> None:
        self._cancel()
        if self._tip is not None:
            try:
                self._tip.destroy()
            except tk.TclError:
                pass
            self._tip = None


class HelpButton(tk.Canvas):
    """一个小圆形「?」按钮：悬停看说明，点击也能弹出同样的说明。"""

    SIZE = 18

    def __init__(self, parent: tk.Misc, text: str, app=None,
                 title: str = "说明", **kwargs):
        name = getattr(app, "theme_name", "dark") if app else "dark"
        p = theme.palette(name)
        scale = min(theme.current_scale(parent), 1.5)
        size = max(14, int(round(self.SIZE * scale)))
        super().__init__(
            parent, width=size, height=size, bg=p["bg"],
            highlightthickness=0, borderwidth=0, cursor="hand2",
            takefocus=0, **kwargs,
        )
        self._p = p
        self._text = text
        self._title = title
        self._oval = self.create_oval(
            1, 1, size - 1, size - 1,
            outline=p["border"], fill=p["panel"], width=1,
        )
        self._q = self.create_text(
            size / 2, size / 2, text="?",
            fill=p["muted"], font=(theme.FONT_FAMILY, 8, "bold"),
        )
        self.bind("<Button-1>", self._click)
        self.bind("<Enter>", self._hover, add="+")
        self.bind("<Leave>", self._unhover, add="+")
        self.tooltip = Tooltip(self, text, app)
        self._theme_repaint = self._repaint

    def _click(self, _event=None) -> None:
        messagebox.showinfo(self._title, plain_text(self._text),
                            parent=self.winfo_toplevel())

    def _hover(self, _event=None) -> None:
        self.itemconfigure(self._oval, outline=self._p["accent"],
                           fill=self._p["hover"])
        self.itemconfigure(self._q, fill=self._p["accent"])

    def _unhover(self, _event=None) -> None:
        self.itemconfigure(self._oval, outline=self._p["border"],
                           fill=self._p["panel"])
        self.itemconfigure(self._q, fill=self._p["muted"])

    def _repaint(self, p: dict) -> None:
        self._p = p
        self.configure(bg=p["bg"])
        self.itemconfigure(self._oval, outline=p["border"], fill=p["panel"])
        self.itemconfigure(self._q, fill=p["muted"])
