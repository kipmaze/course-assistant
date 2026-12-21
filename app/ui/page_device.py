"""设备页：设备识别、自检、抓一屏调试。"""

from __future__ import annotations

import json
import threading
import tkinter as tk
from datetime import datetime
from tkinter import messagebox, ttk

from ..device.adb import Adb, AdbError
from ..device.env_check import EnvReport, apk_path, check_environment
from ..device.ime import ImeManager
from . import theme


class DevicePage(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, padding=(24, 8, 24, 16))
        self.app = app
        self.ctx = app.ctx
        self._devices: list[dict] = []
        self._build()
        self.after(400, self.refresh)

    def _build(self) -> None:
        row = ttk.Frame(self)
        row.pack(fill="x")
        ttk.Button(row, text="开启 USB 调试向导", command=self.usb_help,
                   style="Accent.TButton").pack(side="left")
        ttk.Button(row, text="刷新设备", command=self.refresh).pack(
            side="left", padx=(6, 0)
        )
        ttk.Button(row, text="唤醒并解锁", command=self.wake).pack(side="left", padx=6)
        ttk.Button(row, text="启动学习通", command=self.launch_chaoxing).pack(side="left")
        ttk.Button(row, text="环境自检", command=self.self_test).pack(side="left", padx=6)
        ttk.Button(row, text="抓取一屏（标定用）", command=self.capture_debug).pack(side="left")

        self.device_list = tk.Listbox(self, height=4)
        self.device_list.pack(fill="x", pady=(10, 6))

        info = ttk.LabelFrame(self, text="环境")
        info.pack(fill="x", pady=6)
        self.info_var = tk.StringVar(value="尚未检查")
        ttk.Label(info, textvariable=self.info_var, justify="left").pack(
            fill="x", padx=10, pady=8
        )

        out = ttk.LabelFrame(self, text="输出")
        out.pack(fill="both", expand=True)
        self.output = tk.Text(out, height=14, wrap="word")
        self.output.pack(fill="both", expand=True, padx=8, pady=8)

    # --- 操作 ---
    def usb_help(self) -> None:
        old = getattr(self, "_usb_dialog", None)
        if old is not None and old.winfo_exists():
            old.lift()
            old.focus_force()
            return
        self._usb_dialog = UsbHelpDialog(self, self)

    def refresh(self) -> None:
        self._run_bg(self._refresh_worker)

    def _refresh_worker(self) -> None:
        adb_path = self.ctx.cfg.adb_path
        if not adb_path:
            self._write("未找到 adb.exe：请放入 vendor 目录或在设置里指定")
            return
        adb = Adb(adb_path)
        devices = adb.devices()
        self._devices = devices
        self.app.ui_call(lambda: self._render_devices(devices))
        ready = [d for d in devices if d["state"] == "device"]
        if not ready:
            self._write("没有已授权设备。可点上方「开启 USB 调试向导」按步骤操作。")
            return
        adb.serial = ready[0]["serial"]
        self.ctx.adb = adb
        try:
            width, height = adb.window_size()
            pkg, activity = adb.foreground()
        except AdbError as exc:
            width = height = 0
            pkg, activity = "", ""
            self._write(str(exc))
        lines = [
            f"设备：{adb.serial}",
            f"分辨率：{width}x{height}",
            f"前台：{pkg}/{activity}" if pkg else "前台：未知",
            f"adb：{adb_path}",
            f"scrcpy：{self.ctx.cfg.scrcpy_path or '未找到'}",
        ]
        self.app.ui_call(lambda: self.info_var.set("\n".join(lines)))
        self._write("设备已就绪")

    def _render_devices(self, devices: list[dict]) -> None:
        self.device_list.delete(0, "end")
        for item in devices:
            self.device_list.insert("end", f"{item['serial']}  [{item['state']}]")

    def wake(self) -> None:
        self._run_bg(self._wake_worker)

    def _wake_worker(self) -> None:
        try:
            adb = self.ctx.ensure_adb()
            adb.wake()
            self._write("已发送唤醒指令")
        except AdbError as exc:
            self._write(str(exc))

    def launch_chaoxing(self) -> None:
        self._run_bg(self._launch_worker)

    def _launch_worker(self) -> None:
        try:
            adb = self.ctx.ensure_adb()
            adb.launch("com.chaoxing.mobile")
            self._write("已启动学习通")
        except AdbError as exc:
            self._write(str(exc))

    def self_test(self) -> None:
        dialog = self._ensure_env_dialog()
        self._start_env_check(dialog)

    def _ensure_env_dialog(self) -> "EnvDialog":
        old = getattr(self, "_env_dialog", None)
        if old is not None and old.winfo_exists():
            return old
        self._env_dialog = EnvDialog(self, self)
        return self._env_dialog

    def _start_env_check(self, dialog: "EnvDialog") -> None:
        """先让窗口显示「正在检测」，把耗时的 adb 查询放到后台。"""
        dialog.set_loading()
        self._run_bg(lambda: self._self_test_worker(dialog))

    def retry_env(self, dialog: "EnvDialog") -> None:
        self._start_env_check(dialog)

    def _self_test_worker(self, dialog: "EnvDialog") -> None:
        report = check_environment(self.ctx)
        for item in report.items:
            status = "通过" if item.ok else ("提示" if item.optional else "缺失")
            self._write(f"[{status}] {item.label}：{item.detail}")
            if not item.ok and item.fix:
                self._write(f"    处理：{item.fix}")
        if report.ok:
            self._write("环境自检通过：可以运行 Course Assistant")
        else:
            self._write(f"环境自检发现 {len(report.missing)} 项需要处理")
        self.app.ui_call(lambda: self._show_env_report(report, dialog))

    def _show_env_report(self, report: EnvReport, dialog: "EnvDialog") -> None:
        if dialog.winfo_exists():
            dialog.set_report(report)

    def install_ime(self, dialog: "EnvDialog") -> None:
        apk = apk_path()
        if not apk.exists():
            messagebox.showerror("缺少安装包",
                                 "vendor 目录没有 ADBKeyboard.apk，无法自动安装。",
                                 parent=dialog)
            return
        ime_item = next((item for item in dialog.report.items
                         if item.key == "ime"), None)
        enabled_only = bool(ime_item and "未安装" not in ime_item.detail)
        action = "启用" if enabled_only else "安装"
        size = apk.stat().st_size
        size_text = f"{size / 1024:.0f} KB" if size >= 1024 else f"{size} 字节"
        text = (
            f"将{action} ADBKeyboard（ADB 输入法）\n\n"
            f"安装包：{apk.name}（{size_text}）\n"
            "用途：让 Course Assistant 能向手机输入中文。\n\n"
            "对日常使用的影响：\n"
            "1. 不会自动替换你的默认输入法；\n"
            "2. 只在执行需要输入的任务时临时切换；\n"
            "3. 任务结束或程序退出时自动恢复原输入法；\n"
            "4. 不联网、不收集数据。\n\n"
            f"是否现在{action}？"
        )
        if not messagebox.askyesno(f"{action} ADBKeyboard", text, parent=dialog):
            return
        dialog.install_btn.state(["disabled"])
        dialog.text.configure(state="normal")
        dialog.text.insert("end", f"\n正在{action}，请稍候…\n", "fix")
        dialog.text.see("end")
        dialog.text.configure(state="disabled")

        def worker() -> None:
            try:
                adb = self.ctx.ensure_adb()
                ime = ImeManager(adb, self.ctx.cfg.get("ime.input", ""))
                if not ime.package_installed():
                    adb.install(str(apk))
                ime.enable()
                if not ime.package_installed():
                    raise RuntimeError("命令已执行，但系统里仍找不到 ADBKeyboard")
                self.app.ui_call(
                    lambda: self._on_ime_installed(dialog, True, "ADBKeyboard 已就绪")
                )
            except Exception as exc:
                self.app.ui_call(
                    lambda: self._on_ime_installed(dialog, False, str(exc))
                )

        threading.Thread(target=worker, daemon=True).start()

    def _on_ime_installed(self, dialog: "EnvDialog", ok: bool, message: str) -> None:
        if dialog.winfo_exists():
            dialog.destroy()
        if ok:
            messagebox.showinfo("环境自检", f"{message}，正在重新检测。")
        else:
            messagebox.showerror("安装失败", message)
        self.self_test()

    def capture_debug(self) -> None:
        self._run_bg(self._capture_worker)

    def _capture_worker(self) -> None:
        try:
            adb = self.ctx.ensure_adb()
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            folder = self.ctx.cfg.data_dir / "debug" / stamp
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "screen.png").write_bytes(adb.screencap())
            (folder / "ui.xml").write_bytes(adb.dump_xml())
            pkg, activity = adb.foreground()
            width, height = adb.window_size()
            meta = {
                "time": stamp,
                "serial": adb.serial,
                "foreground": f"{pkg}/{activity}",
                "size": f"{width}x{height}",
            }
            (folder / "meta.json").write_text(
                json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            self._write(f"已保存标定素材：{folder}")
        except AdbError as exc:
            self._write(str(exc))

    # --- 工具 ---
    def _run_bg(self, fn) -> None:
        threading.Thread(target=fn, daemon=True).start()

    def _write(self, text: str) -> None:
        def append() -> None:
            self.output.insert("end", f"{datetime.now():%H:%M:%S}  {text}\n")
            self.output.see("end")
        self.app.ui_call(append)

    def on_event(self, event: dict) -> None:
        if event.get("topic") == "mirror.exited":
            self._write("投屏进程已退出")


class EnvDialog(tk.Toplevel):
    """环境自检结果窗口：先即时打开，检测完成后再填入结果。"""

    def __init__(self, master, page: DevicePage, report: EnvReport | None = None):
        super().__init__(master)
        self.page = page
        self.report = report
        self.title("环境自检")
        self.transient(page.app)
        palette = theme.palette(page.app.theme_name)
        self.configure(bg=palette["bg"])
        theme.set_titlebar(self, page.app.theme_name == "dark")
        scale = theme.current_scale(self)
        width, height = int(760 * scale), int(540 * scale)
        screen_w, screen_h = self.winfo_screenwidth(), self.winfo_screenheight()
        x = max(0, (screen_w - width) // 2)
        y = max(0, (screen_h - height) // 2)
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.minsize(int(680 * scale), int(420 * scale))
        self._head = tk.StringVar()
        self._build(palette)
        if report is None:
            self.set_loading()
        else:
            self._render()
        self.grab_set()

    def _build(self, palette: dict) -> None:
        ttk.Label(self, textvariable=self._head,
                  style="Title.TLabel").pack(fill="x", padx=20, pady=(16, 6))
        body = ttk.Frame(self)
        body.pack(fill="both", expand=True, padx=20, pady=4)
        self.text = tk.Text(
            body, wrap="word", height=18,
            bg=palette["surface"], fg=palette["fg"],
            insertbackground=palette["fg"], relief="flat", borderwidth=0,
            highlightthickness=1, highlightbackground=palette["border"],
            highlightcolor=palette["accent"], padx=10, pady=8,
        )
        scroll = ttk.Scrollbar(body, orient="vertical",
                               command=self.text.yview)
        self.text.configure(yscrollcommand=scroll.set)
        self.text.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        self.text.tag_configure("ok", foreground=palette["success"])
        self.text.tag_configure("bad", foreground=palette["danger"])
        self.text.tag_configure("fix", foreground=palette["muted"])

        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=20, pady=(8, 16))
        ttk.Button(bar, text="重新检测", command=self._retry).pack(side="left")
        self.install_btn = ttk.Button(bar, text="安装 ADBKeyboard",
                                      command=self._install)
        self.install_btn.pack(side="left", padx=8)
        ttk.Button(bar, text="关闭", command=self.destroy).pack(side="right")

    def set_loading(self) -> None:
        self._head.set("正在检测…")
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("end", "正在检查 adb、设备连接与输入法，请稍候…\n")
        self.text.configure(state="disabled")
        self.install_btn.state(["disabled"])

    def set_report(self, report: EnvReport) -> None:
        self.report = report
        self._render()

    def _render(self) -> None:
        if self.report.ok:
            self._head.set("全部通过，可以运行 Course Assistant")
        else:
            self._head.set(f"发现 {len(self.report.missing)} 项需要处理")
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        for item in self.report.items:
            if item.ok:
                tag, status = "ok", "通过"
            elif item.optional:
                tag, status = "fix", "提示"
            else:
                tag, status = "bad", "缺失"
            self.text.insert("end", f"[{status}] {item.label}：{item.detail}\n",
                             tag)
            if not item.ok and item.fix:
                self.text.insert("end", f"    处理：{item.fix}\n", "fix")
        self.text.configure(state="disabled")

        ime_item = next((item for item in self.report.items
                         if item.key == "ime"), None)
        if ime_item is not None and not ime_item.ok:
            package_ok = "未安装" not in ime_item.detail
            if not package_ok and not apk_path().exists():
                self.install_btn.configure(text="缺少安装包")
                self.install_btn.state(["disabled"])
            else:
                self.install_btn.configure(
                    text="启用 ADBKeyboard" if package_ok else "安装 ADBKeyboard")
                self.install_btn.state(["!disabled"])
        else:
            self.install_btn.state(["disabled"])

    def _retry(self) -> None:
        self.page.retry_env(self)

    def _install(self) -> None:
        self.page.install_ime(self)


class UsbHelpDialog(tk.Toplevel):
    """分品牌引导开启 USB 调试，并实时检测连接/授权状态。"""

    STEPS = {
        "通用 Android": (
            "1. 打开手机「设置」。\n"
            "2. 进入「关于手机」，连续点击「版本号」7 次，直到提示“您已处于开发者模式”。\n"
            "3. 返回设置，进入「系统」或「更多设置」→「开发者选项」。\n"
            "4. 打开「USB 调试」。\n"
            "5. 插好数据线，手机弹出「允许 USB 调试吗？」时勾选“始终允许”，再点「允许」。\n"
            "6. 下拉通知栏，把 USB 用途改为「传输文件 / MTP」，不要停留在“仅充电”。"
        ),
        "小米 / 红米": (
            "1. 设置 →「我的设备」→「全部参数」→ 连续点击「MIUI 版本 / OS 版本」7 次。\n"
            "2. 返回设置 →「更多设置」→「开发者选项」。\n"
            "3. 打开「USB 调试」「USB 安装」「USB 调试（安全设置）」。\n"
            "   注：后两项需要登录小米账号并插卡，用于模拟点击。\n"
            "4. 插线后手机弹窗勾选“始终允许”并点「允许」。"
        ),
        "华为 / 荣耀": (
            "1. 设置 →「关于手机」→ 连续点击「版本号」7 次。\n"
            "2. 返回设置 →「系统和更新」→「开发人员选项」。\n"
            "3. 打开「USB 调试」。\n"
            "4. 插线后在手机弹窗勾选“始终允许”并点「确定」。\n"
            "   若只充电，请在通知栏把 USB 连接方式改为「传输文件」。"
        ),
        "OPPO / 一加 / realme": (
            "1. 设置 →「关于本机」→「版本信息」→ 连续点击「版本号」7 次。\n"
            "2. 返回设置 →「系统设置 / 其他设置」→「开发者选项」。\n"
            "3. 打开「USB 调试」。\n"
            "4. 插线后在弹窗点「允许」，并下拉通知栏把 USB 用途改成「传输文件」。"
        ),
        "vivo / iQOO": (
            "1. 设置 →「系统管理」→「关于手机」→ 连续点击「软件版本号」7 次。\n"
            "2. 返回设置 →「系统管理」→「开发者选项」。\n"
            "3. 打开「USB 调试」。\n"
            "4. 插线后在弹窗点「允许」，并在通知栏把 USB 用途改为「传输文件」。"
        ),
        "三星": (
            "1. 设置 →「关于手机」→「软件信息」→ 连续点击「编译编号」7 次。\n"
            "2. 返回设置 →「开发者选项」。\n"
            "3. 打开「USB 调试」。\n"
            "4. 插线后勾选“始终允许这台计算机”并点「允许」。"
        ),
    }

    def __init__(self, master, page: DevicePage):
        super().__init__(master)
        self.page = page
        self.app = page.app
        self._alive = True
        self.title("开启手机 USB 调试")
        self.transient(page.app)
        palette = theme.palette(self.app.theme_name)
        self.configure(bg=palette["bg"])
        theme.set_titlebar(self, self.app.theme_name == "dark")
        scale = theme.current_scale(self)
        width, height = int(760 * scale), int(600 * scale)
        screen_w, screen_h = self.winfo_screenwidth(), self.winfo_screenheight()
        x = max(0, (screen_w - width) // 2)
        y = max(0, (screen_h - height) // 2)
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.minsize(int(640 * scale), int(480 * scale))
        self._build(palette, scale)
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.grab_set()
        self.after(150, self._poll)

    def _build(self, palette: dict, scale: float) -> None:
        ttk.Label(self, text="开启手机 USB 调试", style="Title.TLabel").pack(
            fill="x", padx=20, pady=(16, 4)
        )
        note = (
            "Android 的安全限制决定了：任何电脑软件都不能在手机未授权时远程打开 USB 调试，"
            "必须由你在手机上手动开启一次。开启后本程序可长期使用。"
        )
        ttk.Label(self, text=note, style="Hint.TLabel",
                  wraplength=int(700 * scale), justify="left").pack(
            fill="x", padx=20, pady=(0, 8)
        )

        pick = ttk.Frame(self)
        pick.pack(fill="x", padx=20, pady=(0, 6))
        ttk.Label(pick, text="选择手机品牌：").pack(side="left")
        self.brand = tk.StringVar(value="通用 Android")
        combo = ttk.Combobox(pick, textvariable=self.brand, state="readonly",
                             values=list(self.STEPS), width=22)
        combo.pack(side="left", padx=6)
        combo.bind("<<ComboboxSelected>>", lambda _e: self._render_steps())
        ttk.Button(pick, text="复制步骤", command=self._copy).pack(side="right")

        body = ttk.Frame(self)
        body.pack(fill="both", expand=True, padx=20, pady=4)
        self.text = tk.Text(
            body, wrap="word", height=13,
            bg=palette["surface"], fg=palette["fg"],
            insertbackground=palette["fg"], relief="flat", borderwidth=0,
            highlightthickness=1, highlightbackground=palette["border"],
            padx=12, pady=10,
        )
        scroll = ttk.Scrollbar(body, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=scroll.set)
        self.text.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self._render_steps()

        status_box = ttk.LabelFrame(self, text="连接状态（自动检测）")
        status_box.pack(fill="x", padx=20, pady=(8, 4))
        self.status = tk.StringVar(value="正在检测…")
        ttk.Label(status_box, textvariable=self.status, justify="left",
                  wraplength=int(680 * scale)).pack(
            fill="x", padx=12, pady=8
        )

        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=20, pady=(4, 16))
        ttk.Button(bar, text="立即重新检测", command=self._poll).pack(side="left")
        ttk.Button(bar, text="关闭", command=self._close).pack(side="right")

    def _render_steps(self) -> None:
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("1.0", self.STEPS.get(self.brand.get(), ""))
        self.text.configure(state="disabled")

    def _copy(self) -> None:
        self.clipboard_clear()
        self.clipboard_append(self.STEPS.get(self.brand.get(), ""))
        self.status.set("步骤已复制到剪贴板，可以发给需要的人。")

    def _poll(self) -> None:
        if not self._alive:
            return
        self.status.set("正在检测手机连接状态…")
        threading.Thread(target=self._poll_worker, daemon=True).start()

    def _poll_worker(self) -> None:
        devices: list[dict] = []
        error = ""
        try:
            adb_path = self.page.ctx.cfg.adb_path
            if not adb_path:
                error = "未找到 adb.exe，请检查 vendor 目录或在设置里指定。"
            else:
                devices = Adb(adb_path).devices()
        except Exception as exc:  # noqa: BLE001 - 检测失败只提示，不崩溃
            error = str(exc)
        self.app.ui_call(lambda: self._apply(devices, error))

    def _apply(self, devices: list[dict], error: str) -> None:
        if not self._alive:
            return
        if error:
            self.status.set(f"检测失败：{error}")
        else:
            ready = [d for d in devices if d["state"] == "device"]
            pending = [d for d in devices if d["state"] == "unauthorized"]
            offline = [d for d in devices if d["state"] == "offline"]
            if ready:
                self.status.set(
                    f"已连接并授权：{ready[0]['serial']}。可以关闭本窗口，回到程序开始使用。"
                )
            elif pending:
                self.status.set(
                    "已检测到手机，但还没有授权。请解锁手机，在「允许 USB 调试吗？」"
                    "弹窗中勾选“始终允许”并点「允许」；如果没有弹窗，请拔插一次数据线。"
                )
            elif offline:
                self.status.set(
                    "手机已连接但处于离线状态。请拔插数据线，或在手机上重新确认 USB 调试授权。"
                )
            else:
                self.status.set(
                    "未检测到手机。请确认：① 数据线能传数据（不是纯充电线）；"
                    "② 手机已解锁；③ 通知栏的 USB 用途已改为「传输文件 / MTP」；"
                    "④ 已按上方步骤打开 USB 调试。"
                )
        if self._alive:
            self.after(1500, self._poll)

    def _close(self) -> None:
        self._alive = False
        self.destroy()
