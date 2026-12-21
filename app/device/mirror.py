"""scrcpy 投屏：启动、窗口嵌入、原画/分辨率选择、声音转发、全屏、缩放与拖动。

scrcpy 5.x 没有 --window-parent 参数，这里用 Win32 SetParent 把它的窗口
嵌进 tkinter 的 Frame；失败时不阻断流程，保留独立窗口可用。
"""

from __future__ import annotations

import ctypes
import re
import subprocess
import threading
import time
import uuid
from ctypes import wintypes
from pathlib import Path

from ..core.events import EventBus

CREATE_NO_WINDOW = 0x08000000
GWL_STYLE = -16
WS_CHILD = 0x40000000
WS_POPUP = 0x80000000
WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
WS_SYSMENU = 0x00080000
WS_BORDER = 0x00800000
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020

WH_MOUSE_LL = 14
VK_MBUTTON = 0x04
WM_MOUSEMOVE = 0x0200
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_MOUSEWHEEL = 0x020A
WM_QUIT = 0x0012
VK_CONTROL = 0x11
MK_MBUTTON = 0x0010
PM_NOREMOVE = 0x0000

_TEXTURE_RE = re.compile(r"Texture[^:]*:\s*(\d+)x(\d+)")

LRESULT = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)


class _Rect(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _Point(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _MsllHookStruct(ctypes.Structure):
    _fields_ = [("pt", _Point), ("mouseData", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


_USER32 = None


def _user32():
    """缓存 user32 及其函数签名。

    低层鼠标钩子每次移动都会回调，如果每帧都重新 WinDLL + 设置 argtypes，
    很容易超过 Windows 的 LowLevelHooksTimeout 而被系统静默卸载，表现就是
    “中键拖动一开始能动、随后失灵”。这里只初始化一次。
    """
    global _USER32
    if _USER32 is not None:
        return _USER32
    lib = ctypes.WinDLL("user32", use_last_error=True)
    lib.FindWindowW.restype = wintypes.HWND
    lib.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    lib.SetParent.restype = wintypes.HWND
    lib.SetParent.argtypes = [wintypes.HWND, wintypes.HWND]
    lib.GetParent.restype = wintypes.HWND
    lib.GetParent.argtypes = [wintypes.HWND]
    lib.GetWindowLongW.restype = ctypes.c_long
    lib.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    lib.SetWindowLongW.restype = ctypes.c_long
    lib.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
    lib.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                 ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    lib.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(_Rect)]
    lib.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_Rect)]
    lib.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(_Point)]
    lib.GetAsyncKeyState.argtypes = [ctypes.c_int]
    lib.GetAsyncKeyState.restype = ctypes.c_short
    lib.WindowFromPoint.restype = wintypes.HWND
    lib.WindowFromPoint.argtypes = [_Point]
    lib.IsWindow.argtypes = [wintypes.HWND]
    lib.IsWindow.restype = wintypes.BOOL
    lib.GetCursorPos.argtypes = [ctypes.POINTER(_Point)]
    lib.GetCursorPos.restype = wintypes.BOOL
    lib.GetAsyncKeyState.argtypes = [ctypes.c_int]
    lib.GetAsyncKeyState.restype = ctypes.c_short
    lib.IsChild.argtypes = [wintypes.HWND, wintypes.HWND]
    lib.IsChild.restype = wintypes.BOOL
    lib.SetWindowsHookExW.restype = ctypes.c_void_p
    lib.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, ctypes.c_void_p,
                                      wintypes.DWORD]
    lib.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
    lib.CallNextHookEx.restype = LRESULT
    lib.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                   wintypes.WPARAM, wintypes.LPARAM]
    lib.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                wintypes.UINT, wintypes.UINT]
    lib.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    lib.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    lib.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT,
                                       wintypes.WPARAM, wintypes.LPARAM]
    lib.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                 wintypes.UINT, wintypes.UINT, wintypes.UINT]
    _USER32 = lib
    return lib


class Mirror:
    def __init__(self, scrcpy_path: str, serial: str, bus: EventBus,
                 log_dir: Path, logger=None,
                 device_size: tuple[int, int] | None = None):
        self.scrcpy_path = scrcpy_path
        self.serial = serial
        self.bus = bus
        self.log_dir = log_dir
        self.logger = logger
        self.device_size = device_size
        self._proc: subprocess.Popen | None = None
        self._title = ""
        self._hwnd = 0
        self._parent_hwnd = 0
        self._started_at = 0.0
        self._embedded = False
        self._log_file = None
        self._log_offset = 0
        self._monitor: threading.Thread | None = None
        self._base_size = (1, 1)
        self._zoom = 1.0
        self._desired: tuple[int, int, int, int] | None = None
        self._drag_anchor: tuple[int, int, int, int] | None = None
        self._drag_polling = False
        self._geo_lock = threading.Lock()
        self._hook = None
        self._hook_proc = None
        self._hook_thread: threading.Thread | None = None
        self._hook_tid = 0
        self._hook_ready = threading.Event()
        self.video_size: tuple[int, int] | None = None

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    @property
    def embedded(self) -> bool:
        return self._embedded

    @property
    def hwnd(self) -> int:
        return self._hwnd

    @property
    def parent_hwnd(self) -> int:
        return self._parent_hwnd

    def start(self, max_size: int = 0, max_fps: int = 30, bit_rate: str = "12M",
              audio: bool = True) -> None:
        if self.running:
            return
        if not self.scrcpy_path:
            raise RuntimeError("未找到 scrcpy.exe")
        self._title = f"CA-{uuid.uuid4().hex[:8]}"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._log_file = (self.log_dir / "scrcpy.log").open("ab")
        try:
            self._log_offset = self._log_file.tell()
        except OSError:
            self._log_offset = 0
        self.video_size = None
        args = [
            self.scrcpy_path,
            f"--serial={self.serial}",
            f"--window-title={self._title}",
            f"--max-size={max(0, int(max_size))}",
            f"--max-fps={max_fps}",
            f"--video-bit-rate={bit_rate}",
            "--stay-awake",
            "--disable-screensaver",
        ]
        if audio:
            args += [
                "--audio-codec=opus",
                "--audio-source=output",
                "--audio-buffer=80",
            ]
        else:
            args.append("--no-audio")
        self._proc = subprocess.Popen(
            args, stdout=self._log_file, stderr=self._log_file,
            creationflags=CREATE_NO_WINDOW,
        )
        self._started_at = time.time()
        self._embedded = False
        self._hwnd = 0
        self._parent_hwnd = 0
        self._zoom = 1.0
        self.bus.publish("mirror.started", title=self._title)
        self._monitor = threading.Thread(target=self._watch, daemon=True)
        self._monitor.start()

    def _watch(self) -> None:
        proc = self._proc
        if proc is None:
            return
        code = proc.wait()
        if self._proc is proc:
            self._proc = None
            self.bus.publish("mirror.exited", code=code,
                             log=str(self.log_dir / "scrcpy.log"))

    def find_window(self) -> int:
        if not self._title:
            return 0
        hwnd = _user32().FindWindowW(None, self._title)
        return int(hwnd or 0)

    def poll_video_size(self) -> bool:
        """从 scrcpy 日志读取最新画面尺寸；手机横竖屏切换时比例会变。"""
        path = self.log_dir / "scrcpy.log"
        try:
            size = path.stat().st_size
            with path.open("rb") as fh:
                fh.seek(max(self._log_offset, size - 4096))
                text = fh.read().decode("utf-8", "ignore")
        except OSError:
            return False
        matches = _TEXTURE_RE.findall(text)
        if not matches:
            return False
        try:
            width, height = int(matches[-1][0]), int(matches[-1][1])
        except (TypeError, ValueError, IndexError):
            return False
        if width <= 0 or height <= 0:
            return False
        if self.device_size:
            dw, dh = self.device_size
            if (dw > 0 and dh > 0 and (width > height) == (dw > dh)
                    and abs(width / height - dw / dh) < 0.02):
                # 只是解码对齐产生的几像素差异，不重复触发适配
                self.video_size = (width, height)
                return False
        if self.video_size == (width, height):
            return False
        self.video_size = (width, height)
        self.device_size = (width, height)
        return True

    def embed(self, parent_hwnd: int, crop: bool = False) -> bool:
        """把投屏窗口嵌进父窗口；找不到窗口时返回 False，由调用方决定何时放弃。"""
        if self._embedded:
            return True
        hwnd = self.find_window()
        if not hwnd or not parent_hwnd:
            return False
        lib = _user32()
        style = lib.GetWindowLongW(hwnd, GWL_STYLE)
        style = (style & ~(WS_POPUP | WS_CAPTION | WS_THICKFRAME | WS_SYSMENU
                           | WS_BORDER)) | WS_CHILD
        lib.SetWindowLongW(hwnd, GWL_STYLE, style)
        # 样式变化后通知一次窗口重算边框，之后的 fit/拖动不再带 FRAMECHANGED，
        # 避免每次鼠标移动都重算非客户区导致卡顿。
        lib.SetWindowPos(hwnd, 0, 0, 0, 0, 0,
                         SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE
                         | SWP_FRAMECHANGED)
        lib.SetParent(hwnd, parent_hwnd)
        self._hwnd = hwnd
        self._parent_hwnd = parent_hwnd
        self._embedded = True
        self.fit(parent_hwnd, crop=crop)
        self._log(f"embed hwnd={hwnd} parent={parent_hwnd} crop={crop}")
        self._install_hook()
        self.bus.publish("mirror.embedded")
        return True

    def set_parent(self, parent_hwnd: int, crop: bool = False) -> bool:
        """全屏/退出全屏时把同一个 scrcpy 窗口挪到新的父容器。

        crop=True 时按“铺满并裁切”缩放（全屏用），否则按“完整显示”缩放。
        """
        if not self._hwnd or not parent_hwnd:
            return False
        _user32().SetParent(self._hwnd, parent_hwnd)
        self._parent_hwnd = parent_hwnd
        self.fit(parent_hwnd, crop=crop)
        self._log(f"set_parent parent={parent_hwnd} crop={crop}")
        return True

    def fit(self, parent_hwnd: int | None = None, crop: bool = False) -> None:
        parent = parent_hwnd or self._parent_hwnd
        with self._geo_lock:
            if not self._hwnd or not parent:
                return
            rect = _Rect()
            if not _user32().GetClientRect(parent, ctypes.byref(rect)):
                return
            width = max(1, rect.right - rect.left)
            height = max(1, rect.bottom - rect.top)
            if self.device_size:
                dw, dh = self.device_size
                if crop:
                    # 铺满：取较大的缩放比，超出部分由父窗口裁切，四周无黑边
                    scale = max(width / max(1, dw), height / max(1, dh))
                else:
                    # 完整显示：取较小的缩放比，并留一点边距方便中键拖动
                    scale = min(width / max(1, dw), height / max(1, dh)) * 0.96
                win_w = max(1, int(dw * scale))
                win_h = max(1, int(dh * scale))
            else:
                win_w, win_h = width, height
            self._base_size = (win_w, win_h)
            self._zoom = 1.0
            left = (width - win_w) // 2
            top = (height - win_h) // 2
            self._apply(left, top, win_w, win_h)

    def _apply(self, left: int, top: int, width: int, height: int,
               framechanged: bool = False) -> None:
        if not self._hwnd:
            return
        self._desired = (int(left), int(top), int(width), int(height))
        flags = SWP_NOZORDER | SWP_NOACTIVATE
        if framechanged:
            flags |= SWP_FRAMECHANGED
        _user32().SetWindowPos(
            self._hwnd, 0, int(left), int(top), int(width), int(height), flags,
        )

    def ensure_geometry(self) -> None:
        """scrcpy 启动后会按自己的规则改窗口大小，这里持续把它拉回目标几何。"""
        with self._geo_lock:
            if not (self._embedded and self._hwnd and self.running and self._desired):
                return
            lib = _user32()
            if not lib.IsWindow(self._hwnd):
                # scrcpy 重建了窗口：标记为未嵌入，交给界面重新嵌入
                self._embedded = False
                self._hwnd = 0
                self._desired = None
                return
            rect = self._window_rect()
            surface = self._surface_rect()
            if not rect or not surface:
                return
            left, top, width, height = self._desired
            expected = (surface[0] + left, surface[1] + top,
                        surface[0] + left + width, surface[1] + top + height)
            if any(abs(a - b) > 4 for a, b in zip(rect, expected)):
                self._apply(left, top, width, height)

    def popped_out(self) -> bool:
        """超过 10 秒还没嵌入成功，视为降级为独立窗口。"""
        return (not self._embedded) and self.running and (time.time() - self._started_at > 10)

    # --- Ctrl+滚轮缩放 / 中键拖动 ---
    def _install_hook(self) -> None:
        if self._hook_proc is not None:
            return
        self._hook_proc = HOOKPROC(self._mouse_proc)
        self._hook_ready.clear()
        self._hook_thread = threading.Thread(target=self._hook_loop, daemon=True)
        self._hook_thread.start()
        self._hook_ready.wait(timeout=2)

    def _uninstall_hook(self) -> None:
        thread = self._hook_thread
        if thread and thread.is_alive():
            if self._hook_tid:
                _user32().PostThreadMessageW(self._hook_tid, WM_QUIT, 0, 0)
            thread.join(timeout=2)
        self._hook_thread = None
        self._hook_tid = 0
        self._hook = None
        self._hook_proc = None
        self._drag_anchor = None
        self._hook_ready.clear()

    def _log(self, message: str) -> None:
        if self.logger is not None:
            try:
                self.logger.info(message)
            except Exception:  # noqa: BLE001 - 日志失败不影响投屏
                pass

    def _hook_loop(self) -> None:
        lib = _user32()
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._hook_tid = kernel32.GetCurrentThreadId()
        msg = wintypes.MSG()
        lib.PeekMessageW(ctypes.byref(msg), None, 0x0400, 0x0400, PM_NOREMOVE)
        self._hook = lib.SetWindowsHookExW(WH_MOUSE_LL, self._hook_proc, None, 0)
        self._hook_ready.set()
        self._log(f"hook install handle={self._hook} tid={self._hook_tid}")
        if not self._hook:
            return
        while lib.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            lib.TranslateMessage(ctypes.byref(msg))
            lib.DispatchMessageW(ctypes.byref(msg))
        lib.UnhookWindowsHookEx(self._hook)

    def _mouse_proc(self, n_code, w_param, l_param):
        lib = _user32()
        if n_code < 0:
            return lib.CallNextHookEx(None, n_code, w_param, l_param)
        try:
            info = ctypes.cast(l_param, ctypes.POINTER(_MsllHookStruct)).contents
            cx, cy = info.pt.x, info.pt.y
            if self._drag_anchor is not None:
                if w_param == WM_MOUSEMOVE:
                    sx, sy, sl, st = self._drag_anchor
                    self._drag_to(sl + cx - sx, st + cy - sy)
                    return 1
                if w_param == WM_MBUTTONUP:
                    self._drag_anchor = None
                    return 1
            # 光标必须落在投屏舞台上（黑边区域也算），且该位置的窗口属于本程序，
            # 这样即使视频画面比舞台小，在黑边上拖动/缩放到能生效。
            surface = self._surface_rect()
            if not surface:
                return lib.CallNextHookEx(None, n_code, w_param, l_param)
            if not (surface[0] <= cx < surface[2] and surface[1] <= cy < surface[3]):
                return lib.CallNextHookEx(None, n_code, w_param, l_param)
            target = lib.WindowFromPoint(_Point(cx, cy))
            parent = self._parent_hwnd
            if not target or (target != parent and target != self._hwnd
                              and not lib.IsChild(parent, target)):
                return lib.CallNextHookEx(None, n_code, w_param, l_param)
            if w_param == WM_MOUSEWHEEL:
                if not (lib.GetAsyncKeyState(VK_CONTROL) & 0x8000):
                    return lib.CallNextHookEx(None, n_code, w_param, l_param)
                raw = (info.mouseData >> 16) & 0xFFFF
                delta = ctypes.c_short(raw).value
                factor = 1.1 ** (delta / 120.0)
                self._zoom_at(cx, cy, factor)
                return 1
            if w_param == WM_MBUTTONDOWN:
                rect = self._window_rect()
                if rect:
                    self._drag_anchor = (cx, cy, rect[0], rect[1])
                    self._log(f"drag start cursor=({cx},{cy}) rect={rect}")
                    self._start_drag_poll()
                return 1
            if w_param == WM_MBUTTONUP and self._drag_anchor is not None:
                self._drag_anchor = None
                return 1
        except Exception:  # noqa: BLE001 - 钩子里不能抛异常，否则会卡住鼠标
            pass
        return lib.CallNextHookEx(None, n_code, w_param, l_param)

    def _window_rect(self) -> tuple[int, int, int, int] | None:
        if not self._hwnd:
            return None
        rect = _Rect()
        if not _user32().GetWindowRect(self._hwnd, ctypes.byref(rect)):
            return None
        return rect.left, rect.top, rect.right, rect.bottom

    def _surface_rect(self) -> tuple[int, int, int, int] | None:
        if not self._parent_hwnd:
            return None
        lib = _user32()
        rect = _Rect()
        if not lib.GetClientRect(self._parent_hwnd, ctypes.byref(rect)):
            return None
        point = _Point(0, 0)
        if not lib.ClientToScreen(self._parent_hwnd, ctypes.byref(point)):
            return None
        return (point.x, point.y, point.x + rect.right, point.y + rect.bottom)

    @staticmethod
    def _clamp(left: int, top: int, width: int, height: int,
               surface: tuple[int, int, int, int]) -> tuple[int, int]:
        sl, st, sr, sb = surface
        # 完整显示时留出约 18% 的可拖动余量，保证中键拖动始终跟手
        margin_x = int((sr - sl) * 0.18) if width <= sr - sl else 0
        margin_y = int((sb - st) * 0.18) if height <= sb - st else 0
        left_lo = min(sl, sr - width) - margin_x
        left_hi = max(sl, sr - width) + margin_x
        top_lo = min(st, sb - height) - margin_y
        top_hi = max(st, sb - height) + margin_y
        return (max(left_lo, min(left_hi, left)),
                max(top_lo, min(top_hi, top)))

    def _zoom_at(self, cx: int, cy: int, factor: float) -> None:
        with self._geo_lock:
            rect = self._window_rect()
            surface = self._surface_rect()
            if not rect or not surface:
                return
            new_zoom = max(0.2, min(6.0, self._zoom * factor))
            if abs(new_zoom - self._zoom) < 0.001:
                return
            old_w = max(1, rect[2] - rect[0])
            old_h = max(1, rect[3] - rect[1])
            fx = min(1.0, max(0.0, (cx - rect[0]) / old_w))
            fy = min(1.0, max(0.0, (cy - rect[1]) / old_h))
            win_w = max(1, int(self._base_size[0] * new_zoom))
            win_h = max(1, int(self._base_size[1] * new_zoom))
            left = int(cx - fx * win_w)
            top = int(cy - fy * win_h)
            left, top = self._clamp(left, top, win_w, win_h, surface)
            self._zoom = new_zoom
            # _apply 用的是相对父窗口客户区的坐标，这里从屏幕坐标换算回去
            self._apply(left - surface[0], top - surface[1], win_w, win_h)

    def _drag_to(self, left: int, top: int) -> None:
        """中键拖动：按按下时的锚点绝对定位，做到 1:1 跟手。"""
        with self._geo_lock:
            rect = self._window_rect()
            surface = self._surface_rect()
            if not rect or not surface:
                return
            win_w = max(1, rect[2] - rect[0])
            win_h = max(1, rect[3] - rect[1])
            left, top = self._clamp(left, top, win_w, win_h, surface)
            self._apply(left - surface[0], top - surface[1], win_w, win_h)

    def _start_drag_poll(self) -> None:
        if self._drag_polling:
            return
        self._drag_polling = True
        threading.Thread(target=self._drag_poll, daemon=True).start()

    def _drag_poll(self) -> None:
        """兜底：不依赖 WM_MOUSEMOVE，直接轮询光标位置，防止鼠标驱动吞掉移动事件。"""
        lib = _user32()
        last = None
        try:
            while self._drag_anchor is not None:
                if not (lib.GetAsyncKeyState(VK_MBUTTON) & 0x8000):
                    break
                point = _Point()
                if not lib.GetCursorPos(ctypes.byref(point)):
                    break
                anchor = self._drag_anchor
                if anchor:
                    self._drag_to(anchor[2] + point.x - anchor[0],
                                  anchor[3] + point.y - anchor[1])
                    last = (point.x, point.y)
                time.sleep(0.012)
        finally:
            self._drag_polling = False
            if last:
                self._log(f"drag poll ended cursor={last} rect={self._window_rect()}")

    def stop(self) -> None:
        self._uninstall_hook()
        proc = self._proc
        self._proc = None
        self._embedded = False
        self._hwnd = 0
        self._parent_hwnd = 0
        self._desired = None
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        if self._log_file:
            try:
                self._log_file.close()
            except Exception:
                pass
            self._log_file = None
        self.bus.publish("mirror.stopped")
