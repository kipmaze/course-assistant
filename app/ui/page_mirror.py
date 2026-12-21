"""投屏页：嵌入 scrcpy，铺满/完整显示，分辨率与帧率选择，声音转发，全屏与缩放拖动。"""

from __future__ import annotations

import ctypes
import threading
import tkinter as tk
from ctypes import wintypes
from tkinter import ttk

from ..device.adb import Adb, AdbError
from ..device.mirror import Mirror

WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_QUIT = 0x0012
VK_ESCAPE = 0x1B


class _EscHook:
    """全局 Esc 监听：投屏子窗口拿到焦点时，Tk 收不到按键，必须用系统钩子。"""

    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._tid = 0
        self._hook = None
        self._proc = None
        self._event: threading.Event | None = None
        self._ready = threading.Event()
        self._stopping = False

    def start(self, event: threading.Event) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._event = event
        self._stopping = False
        self._ready.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=1.5)

    def stop(self) -> None:
        """只发退出消息；钩子必须由安装它的线程自己 Unhook，否则句柄泄漏。"""
        thread = self._thread
        if thread is None:
            return
        self._stopping = True
        tid = self._tid
        if thread.is_alive() and tid:
            ctypes.windll.user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
            thread.join(timeout=1.0)
        if thread.is_alive():
            # 线程没退干净就保留引用，避免钩子回调对象被回收；下次复用同一个 event
            self._thread = thread
            return
        self._thread = None
        self._tid = 0
        self._hook = None
        self._proc = None
        self._ready.clear()

    def _loop(self) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.CallNextHookEx.restype = ctypes.c_ssize_t
        user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                          ctypes.c_size_t, ctypes.c_ssize_t]
        user32.SetWindowsHookExW.restype = ctypes.c_void_p
        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, ctypes.c_void_p,
                                             ctypes.c_void_p, ctypes.c_uint]
        user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                       wintypes.UINT, wintypes.UINT]
        user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                        wintypes.UINT, wintypes.UINT, wintypes.UINT]
        self._tid = kernel32.GetCurrentThreadId()
        hookproc = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int,
                                      ctypes.c_size_t, ctypes.c_ssize_t)
        event = self._event

        # 先创建线程消息队列，保证其它线程的 PostThreadMessageW 不会丢
        msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)

        def proc(n_code, w_param, l_param):
            if n_code >= 0 and w_param == WM_KEYDOWN and event is not None:
                vk = ctypes.cast(l_param, ctypes.POINTER(wintypes.DWORD))[0]
                if vk == VK_ESCAPE:
                    event.set()
            return user32.CallNextHookEx(None, n_code, w_param, l_param)

        self._proc = hookproc(proc)
        self._hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._proc, None, 0)
        self._ready.set()
        if not self._hook:
            return
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            pass
        user32.UnhookWindowsHookEx(self._hook)
        self._hook = None

RESOLUTIONS = [
    ("原画（手机原生）", 0),
    ("1600", 1600),
    ("1080", 1080),
    ("720", 720),
]
RES_BY_LABEL = dict(RESOLUTIONS)
FPS_OPTIONS = [
    ("30 帧", 30),
    ("45 帧", 45),
    ("原帧率", 0),
]
FPS_BY_LABEL = dict(FPS_OPTIONS)


class MirrorPage(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, padding=(24, 8, 24, 16))
        self.app = app
        self.ctx = app.ctx
        self.mirror: Mirror | None = None
        self._retry_left = 0
        self._audio_fallback = False
        self._geo_job: str | None = None
        self._rot_stop: threading.Event | None = None
        self._last_rot: tuple[int, int] | None = None
        self.fs: tk.Frame | None = None
        self.fs_surface: tk.Frame | None = None
        self._saved_geometry: str | None = None
        self.fs_pill: tk.Toplevel | None = None
        self._esc = _EscHook()
        self._esc_event = threading.Event()
        self._esc_job: str | None = None
        self._build()

    def _build(self) -> None:
        bar = ttk.Frame(self)
        bar.pack(fill="x")
        self.start_btn = ttk.Button(bar, text="启动投屏", command=self.start,
                                    style="Accent.TButton")
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(bar, text="停止投屏", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=8)
        self.full_btn = ttk.Button(bar, text="全屏投屏", command=self.toggle_fullscreen,
                                   state="disabled")
        self.full_btn.pack(side="left")
        ttk.Button(bar, text="贴合窗口", command=self.fit).pack(side="left", padx=8)

        self.fill_var = tk.BooleanVar(value=bool(self.ctx.cfg.get("mirror.fill", True)))
        ttk.Checkbutton(bar, text="铺满（裁切）", variable=self.fill_var,
                        command=self._on_fill).pack(side="left", padx=(6, 0))

        opts = ttk.Frame(self)
        opts.pack(fill="x", pady=(10, 0))
        ttk.Label(opts, text="分辨率").pack(side="left")
        default = int(self.ctx.cfg.get("mirror.max_size", 0) or 0)
        label = next((name for name, value in RESOLUTIONS if value == default),
                     "原画（手机原生）")
        self.res_var = tk.StringVar(value=label)
        self.res_combo = ttk.Combobox(opts, textvariable=self.res_var, state="readonly",
                                      width=17, values=[name for name, _ in RESOLUTIONS])
        self.res_combo.pack(side="left", padx=(4, 14))
        self.res_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_resolution())

        ttk.Label(opts, text="帧率").pack(side="left")
        fps_default = int(self.ctx.cfg.get("mirror.max_fps", 0) or 0)
        fps_label = next((name for name, value in FPS_OPTIONS if value == fps_default),
                         "30 帧")
        self.fps_var = tk.StringVar(value=fps_label)
        self.fps_combo = ttk.Combobox(opts, textvariable=self.fps_var, state="readonly",
                                      width=10, values=[name for name, _ in FPS_OPTIONS])
        self.fps_combo.pack(side="left", padx=(4, 14))
        self.fps_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_fps())

        ttk.Label(opts, text="声音转发到电脑，手机静音", style="Hint.TLabel").pack(side="left")
        ttk.Label(opts, text="Ctrl+滚轮缩放 ｜ 按住鼠标中键拖动", style="Hint.TLabel").pack(
            side="right"
        )

        self.status_var = tk.StringVar(value="未启动。先插好手机，再点启动投屏。")
        ttk.Label(self, textvariable=self.status_var, style="Info.TLabel").pack(
            fill="x", pady=(8, 0)
        )

        self.surface = tk.Frame(self, bg="#0b0c0f", height=600,
                                highlightthickness=1, highlightbackground="#2a2e35")
        self.surface.pack(fill="both", expand=True, pady=(10, 0))
        self.surface.bind("<Configure>", lambda _e: self.fit())

        ttk.Label(
            self,
            text="全屏时竖屏完整显示、横屏自动铺满；窗口模式跟随「铺满（裁切）」开关。"
                 "Ctrl+滚轮缩放，按住鼠标中键拖动。"
                 "选“原帧率”可能超出个别手机的编码能力，scrcpy 会自动降分辨率。",
            style="Hint.TLabel",
        ).pack(fill="x", pady=(6, 0))

    def _max_size(self) -> int:
        return int(RES_BY_LABEL.get(self.res_var.get(), 0))

    def _max_fps(self) -> int:
        return int(FPS_BY_LABEL.get(self.fps_var.get(), 0))

    def _on_resolution(self) -> None:
        value = self._max_size()
        self.ctx.cfg.set("mirror.max_size", value)
        self.ctx.cfg.save()
        if self.mirror and self.mirror.running:
            self.status_var.set("分辨率已切换，正在重启投屏…")
            self._restart()

    def _on_fps(self) -> None:
        value = self._max_fps()
        self.ctx.cfg.set("mirror.max_fps", value)
        self.ctx.cfg.save()
        if self.mirror and self.mirror.running:
            self.status_var.set("帧率已切换，正在重启投屏…")
            self._restart()

    def _on_fill(self) -> None:
        self.ctx.cfg.set("mirror.fill", bool(self.fill_var.get()))
        self.ctx.cfg.save()
        self.fit()

    def start(self) -> None:
        try:
            adb = self.ctx.ensure_adb()
        except AdbError as exc:
            self.status_var.set(str(exc))
            return
        if not self.ctx.cfg.scrcpy_path:
            self.status_var.set("未找到 scrcpy.exe（vendor 目录）")
            return
        try:
            size = adb.window_size()
        except Exception:  # noqa: BLE001 - 拿不到分辨率时退化为铺满
            size = None
        if self.mirror is None:
            self.mirror = Mirror(
                self.ctx.cfg.scrcpy_path, adb.serial, self.ctx.bus,
                self.ctx.cfg.data_dir / "logs", self.ctx.logger, device_size=size,
            )
        else:
            self.mirror.device_size = size
        try:
            self.mirror.start(
                max_size=self._max_size(),
                max_fps=self._max_fps(),
                bit_rate=str(self.ctx.cfg.get("mirror.bit_rate", "12M") or "12M"),
                audio=True,
            )
        except Exception as exc:  # noqa: BLE001 - 启动失败要给用户看原因
            self.status_var.set(f"启动失败：{exc}")
            return
        self._audio_fallback = False
        self._start_rotation_watch(adb)
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.full_btn.configure(state="disabled")
        self.status_var.set(
            f"正在启动投屏（{self.res_var.get()}，{self.fps_var.get()}，声音转发）…"
        )
        self._retry_left = 33  # 约 10 秒，每 300ms 一次
        self.after(300, self._try_embed)
        self._schedule_geo()

    def _restart(self) -> None:
        if self.fs:
            self.exit_fullscreen()
        if self.mirror:
            self.mirror.stop()
        self.start()

    def _try_embed(self) -> None:
        if not self.mirror or not self.mirror.running:
            return
        if self.mirror.embedded:
            self._embedded_status()
            return
        parent = self.surface.winfo_id()
        if self.mirror.embed(parent, crop=self._crop_mode()):
            self._embedded_status()
            return
        self._retry_left -= 1
        if self._retry_left <= 0:
            if self.mirror.popped_out():
                self.status_var.set("嵌入失败，已降级为独立窗口（可继续使用）")
            return
        self.after(300, self._try_embed)

    def _embedded_status(self) -> None:
        self.full_btn.configure(state="normal")
        sound = "声音已转发到电脑，手机静音" if not self._audio_fallback else "声音转发失败，当前无声"
        mode = "铺满裁切" if self._crop_mode() else "完整显示"
        self.status_var.set(
            f"投屏已嵌入：{self.res_var.get()} / {self.fps_var.get()} / {mode}，{sound}"
        )

    def _start_rotation_watch(self, adb) -> None:
        self._stop_rotation_watch()
        try:
            self._last_rot = adb.window_size()
        except Exception:  # noqa: BLE001
            self._last_rot = None
        stop = threading.Event()
        self._rot_stop = stop
        threading.Thread(target=self._rotation_worker,
                         args=(adb.adb_path, adb.serial, stop), daemon=True).start()

    def _stop_rotation_watch(self) -> None:
        if self._rot_stop is not None:
            self._rot_stop.set()
            self._rot_stop = None

    def _rotation_worker(self, adb_path: str, serial: str, stop: threading.Event) -> None:
        adb = Adb(adb_path, serial)
        while not stop.wait(1.2):
            try:
                size = adb.display_size()
            except Exception:  # noqa: BLE001 - 查询失败继续下一轮
                continue
            if size and size != self._last_rot:
                self._last_rot = size
                self.app.ui_call(lambda s=size: self._apply_rotation(s))

    def _apply_rotation(self, size: tuple[int, int]) -> None:
        if not self.mirror or not self.mirror.running:
            return
        self.mirror.device_size = size
        self.mirror.video_size = size
        self.fit()
        orient = "横屏" if size[0] > size[1] else "竖屏"
        self.status_var.set(f"检测到{orient}（{size[0]}×{size[1]}），已自动重新适配")

    def _schedule_geo(self) -> None:
        if self._geo_job is None:
            self._geo_job = self.after(450, self._geo_tick)

    def _geo_tick(self) -> None:
        self._geo_job = None
        if not self.mirror or not self.mirror.running:
            return
        if not self.mirror.embedded:
            # scrcpy 重建窗口后重新嵌入
            self._retry_left = 20
            self._try_embed()
        else:
            if self.mirror.poll_video_size():
                self.fit()
                size = self.mirror.video_size
                if size:
                    orient = "横屏" if size[0] > size[1] else "竖屏"
                    self.status_var.set(
                        f"检测到{orient}（{size[0]}×{size[1]}），已重新适配窗口"
                    )
            self.mirror.ensure_geometry()
        self._schedule_geo()

    def _active_surface(self) -> tk.Frame:
        return self.fs_surface if self.fs_surface else self.surface

    def _video_size(self) -> tuple[int, int] | None:
        if not self.mirror:
            return None
        return self.mirror.video_size or self.mirror.device_size

    def _is_landscape(self) -> bool:
        size = self._video_size()
        return bool(size and size[0] > size[1])

    def _crop_mode(self) -> bool:
        """横屏视频铺满；竖屏全屏完整显示；窗口模式听「铺满（裁切）」开关。"""
        if self._is_landscape():
            return True
        if self.fs:
            return False
        return bool(self.fill_var.get())

    def fit(self) -> None:
        if self.mirror and self.mirror.embedded:
            self.mirror.fit(self._active_surface().winfo_id(), crop=self._crop_mode())

    # --- 全屏 ---
    def toggle_fullscreen(self) -> None:
        if self.fs:
            self.exit_fullscreen()
        else:
            self.enter_fullscreen()

    def enter_fullscreen(self) -> None:
        if not self.mirror or not self.mirror.embedded or self.fs:
            return
        root = self.winfo_toplevel()
        self._saved_geometry = root.geometry()
        # 用主窗口全屏 + 覆盖层，避免跨 Toplevel 重新挂载导致尺寸失效
        overlay = tk.Frame(root, bg="#000000")
        overlay.place(x=0, y=0, relwidth=1, relheight=1)
        overlay.lift()
        surface = tk.Frame(overlay, bg="#000000")
        surface.pack(fill="both", expand=True)
        self.fs = overlay
        self.fs_surface = surface
        root.attributes("-fullscreen", True)
        root.update_idletasks()
        root.update()
        self.mirror.set_parent(surface.winfo_id(), crop=self._crop_mode())
        # 布局稳定后多次适配，避免拿到旧尺寸
        surface.bind("<Configure>", lambda _e: self.fit())
        for delay in (0, 60, 150, 400, 900):
            self.after(delay, self.fit)

        width = self.winfo_screenwidth()
        height = self.winfo_screenheight()
        pill = tk.Toplevel(root)
        pill.overrideredirect(True)
        pill.attributes("-topmost", True)
        pill.geometry(f"330x50+{max(0, width - 350)}+16")
        button = tk.Button(
            pill, text="Esc / 点此退出全屏 ｜ 中键拖动 ｜ Ctrl+滚轮缩放", command=self.exit_fullscreen,
            bg="#c62828", fg="#ffffff", activebackground="#e53935",
            activeforeground="#ffffff", relief="flat", bd=0,
            font=("Microsoft YaHei UI", 10, "bold"),
        )
        button.pack(fill="both", expand=True)
        self.fs_pill = pill
        root.bind("<Escape>", lambda _e: self.exit_fullscreen())
        self._esc_event.clear()
        self._esc.start(self._esc_event)
        self._esc_job = self.after(120, self._poll_esc)
        self.full_btn.configure(text="退出全屏")
        self.status_var.set(
            "全屏投屏中：竖屏完整显示，横屏视频自动铺满；按 Esc 或右上角按钮退出"
        )

    def exit_fullscreen(self) -> None:
        if self.mirror and self.mirror.embedded and self.surface.winfo_exists():
            crop = self._is_landscape() or bool(self.fill_var.get())
            self.mirror.set_parent(self.surface.winfo_id(), crop=crop)
        self._clear_fullscreen()
        self.after(120, self.fit)
        self.status_var.set("已退出全屏")

    def _poll_esc(self) -> None:
        self._esc_job = None
        if not self.fs:
            return
        if self._esc_event.is_set():
            self._esc_event.clear()
            self.exit_fullscreen()
            return
        self._esc_job = self.after(120, self._poll_esc)

    def _clear_fullscreen(self) -> None:
        if self._esc_job is not None:
            try:
                self.after_cancel(self._esc_job)
            except Exception:  # noqa: BLE001
                pass
            self._esc_job = None
        self._esc.stop()
        self._esc_event.clear()
        root = self.winfo_toplevel()
        try:
            root.attributes("-fullscreen", False)
        except Exception:  # noqa: BLE001
            pass
        if self._saved_geometry:
            try:
                root.geometry(self._saved_geometry)
            except Exception:  # noqa: BLE001
                pass
        if self.fs_pill is not None:
            try:
                self.fs_pill.destroy()
            except Exception:  # noqa: BLE001
                pass
            self.fs_pill = None
        if self.fs is not None:
            try:
                self.fs.destroy()
            except Exception:  # noqa: BLE001
                pass
        self.fs = None
        self.fs_surface = None
        try:
            root.unbind("<Escape>")
        except Exception:  # noqa: BLE001
            pass
        self.full_btn.configure(text="全屏投屏")

    # --- 停止 ---
    def stop(self) -> None:
        if self.fs:
            self.exit_fullscreen()
        self._stop_rotation_watch()
        if self._geo_job is not None:
            try:
                self.after_cancel(self._geo_job)
            except Exception:  # noqa: BLE001
                pass
            self._geo_job = None
        if self.mirror:
            self.mirror.stop()
        self.start_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        self.full_btn.configure(state="disabled")
        self.status_var.set("已停止")

    def shutdown(self) -> None:
        if self.fs:
            self.exit_fullscreen()
        if self.mirror:
            self.mirror.stop()

    def _log_has_audio_error(self) -> bool:
        path = self.ctx.cfg.data_dir / "logs" / "scrcpy.log"
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")[-4000:]
        except OSError:
            return False
        lowered = text.lower()
        return "audio" in lowered and ("error" in lowered or "could not" in lowered)

    def on_event(self, event: dict) -> None:
        topic = event.get("topic")
        if topic == "mirror.exited" and event.get("code") not in (0, None):
            if self.fs:
                # 进程已退出，不能再 SetParent，直接清掉全屏容器
                self._clear_fullscreen()
            if (not self._audio_fallback) and self._log_has_audio_error() and self.mirror:
                self._audio_fallback = True
                self.status_var.set("声音转发启动失败，正在改用无声投屏重试…")
                self.start_btn.configure(state="disabled")
                self.stop_btn.configure(state="normal")
                self.after(400, self._retry_without_audio)
                return
            self.status_var.set(
                f"投屏进程退出（码 {event.get('code')}），详见 data/logs/scrcpy.log"
            )
            self.start_btn.configure(state="normal")
            self.stop_btn.configure(state="disabled")
            self.full_btn.configure(state="disabled")

    def _retry_without_audio(self) -> None:
        if not self.mirror:
            return
        try:
            adb = self.ctx.ensure_adb()
            self.mirror.device_size = adb.window_size()
            self.mirror.start(
                max_size=self._max_size(),
                max_fps=self._max_fps(),
                bit_rate=str(self.ctx.cfg.get("mirror.bit_rate", "12M") or "12M"),
                audio=False,
            )
        except Exception as exc:  # noqa: BLE001
            self.status_var.set(f"无声重试也失败：{exc}")
            self.start_btn.configure(state="normal")
            return
        self.status_var.set("正在启动无声投屏…")
        self._retry_left = 33
        self.after(300, self._try_embed)
