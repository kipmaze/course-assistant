"""adb 薄封装：设备、dump、截图、点按、滑动、中文输入。"""

from __future__ import annotations

import os
import re
import subprocess
import time

from .ui import UiNode, is_valid, parse_dump

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_FOCUS_RE = re.compile(r"([A-Za-z][\w.]*)/([\w.$]+)")
_PKG_RE = re.compile(r"^[A-Za-z][\w.]*$")
_DISPLAY_RE = re.compile(r"cur=(\d+)x(\d+)")


class AdbError(RuntimeError):
    pass


class Adb:
    def __init__(self, adb_path: str, serial: str = ""):
        if not adb_path:
            raise AdbError("未找到 adb，请把 adb.exe 放进 vendor 目录或在设置里指定路径")
        self.adb_path = adb_path
        self.serial = serial
        self._fast_fail = 0  # 连续失败两次后不再尝试 /dev/tty 快速 dump

    # --- 进程 ---
    def _cmd(self, args: list[str]) -> list[str]:
        cmd = [self.adb_path]
        if self.serial:
            cmd += ["-s", self.serial]
        return cmd + args

    @staticmethod
    def _decode(raw: bytes) -> str:
        for enc in ("utf-8", "gbk"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", errors="replace")

    def _run(self, args: list[str], timeout: int = 20, binary: bool = False):
        try:
            proc = subprocess.run(
                self._cmd(args), capture_output=True, timeout=timeout,
                creationflags=CREATE_NO_WINDOW,
            )
        except subprocess.TimeoutExpired as exc:
            raise AdbError(f"adb 超时：{' '.join(args)}") from exc
        if proc.returncode != 0:
            message = self._decode(proc.stderr).strip() or self._decode(proc.stdout).strip()
            raise AdbError(f"adb 失败：{' '.join(args)} -> {message}")
        return proc.stdout if binary else self._decode(proc.stdout)

    def shell(self, command: str, timeout: int = 20) -> str:
        return self._run(["shell", command], timeout=timeout).strip()

    def install(self, apk_path: str, timeout: int = 180) -> str:
        return self._run(["install", "-r", str(apk_path)], timeout=timeout).strip()

    # --- 设备 ---
    def devices(self) -> list[dict[str, str]]:
        out = self._run(["devices", "-l"])
        result: list[dict[str, str]] = []
        for line in out.splitlines()[1:]:
            line = line.strip()
            if not line or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) >= 2:
                result.append({"serial": parts[0], "state": parts[1], "raw": line})
        return result

    def ensure_device(self) -> str:
        devices = self.devices()
        ready = [d for d in devices if d["state"] == "device"]
        if not ready:
            states = ", ".join(f"{d['serial']}({d['state']})" for d in devices) or "无"
            raise AdbError(f"没有已授权的设备，当前：{states}。请插好数据线并在手机上允许 USB 调试")
        serials = [d["serial"] for d in ready]
        if self.serial not in serials:
            self.serial = serials[0]
        return self.serial

    # --- 屏幕信息 ---
    def window_size(self) -> tuple[int, int]:
        out = self.shell("wm size")
        sizes = re.findall(r"(\d+)x(\d+)", out)
        if not sizes:
            raise AdbError("无法读取屏幕分辨率")
        width, height = sizes[-1]  # 有 Override size 时以它为准
        return int(width), int(height)

    def display_size(self) -> tuple[int, int]:
        """当前显示尺寸：横竖屏切换后会交换宽高。"""
        out = self.shell("dumpsys window displays | grep -m1 'cur='", timeout=15)
        match = _DISPLAY_RE.search(out)
        if not match:
            raise AdbError("无法读取当前显示尺寸")
        return int(match.group(1)), int(match.group(2))

    def foreground(self) -> tuple[str, str]:
        try:
            out = self.shell("dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'", timeout=15)
        except AdbError:
            out = self.shell("dumpsys window", timeout=30)
        for line in out.splitlines():
            if "mCurrentFocus" not in line and "mFocusedApp" not in line:
                continue
            match = _FOCUS_RE.search(line)
            if match:
                return match.group(1), match.group(2)
        return "", ""

    # --- 截图与 dump ---
    def screencap(self, attempts: int = 2) -> bytes:
        last = b""
        for _ in range(attempts):
            raw = self._run(["exec-out", "screencap", "-p"], timeout=30, binary=True)
            last = raw
            if raw[:8] == b"\x89PNG\r\n\x1a\n":
                return raw
            time.sleep(0.4)
        raise AdbError(f"截图失败（{len(last)} 字节，非 PNG）")

    def dump_xml(self) -> bytes:
        # 快速路径：一次 exec-out 直接把 XML 打到 stdout，省掉 rm + cat 两次往返。
        raw = self._fast_dump()
        if raw:
            return raw
        # 兜底：放在 /data/local/tmp，避免在手机存储根目录留下文件被相册索引。
        # 必须先删旧文件：uiautomator dump 失败时会留下上一次的 XML，
        # 直接 cat 会把过期页面当成当前页面。
        remote = "/data/local/tmp/ca-ui.xml"
        if self._try_dump(remote):
            return self._cat_xml(remote)
        return self._dump_with_animations_off(remote)

    def _fast_dump(self) -> bytes:
        if self._fast_fail >= 2:
            return b""
        try:
            raw = self._run(
                ["exec-out", "uiautomator", "dump", "--compressed", "/dev/tty"],
                timeout=8, binary=True,
            )
        except AdbError:
            self._fast_fail += 1
            return b""
        start = raw.find(b"<?xml")
        if start < 0:
            self._fast_fail += 1
            return b""
        # /dev/tty 会把「UI hierchary dumped to」也打到 stdout，必须截断，
        # 否则 XML 解析失败，会被误判成“读不到界面”。
        end = raw.find(b"</hierarchy>")
        if end >= 0:
            raw = raw[start:end + len(b"</hierarchy>")]
        else:
            raw = raw[start:]
        self._fast_fail = 0
        return raw

    def _try_dump(self, remote: str) -> bool:
        try:
            self.shell(f"rm -f {remote}", timeout=5)
            out = self.shell(f"uiautomator dump --compressed {remote}", timeout=15)
            return "dumped" in out.lower()
        except AdbError:
            return False

    def _cat_xml(self, remote: str) -> bytes:
        try:
            return self._run(["exec-out", "cat", remote],
                             timeout=15, binary=True)
        except AdbError:
            return b""

    def _dump_with_animations_off(self, remote: str) -> bytes:
        """页面有持续动画时 uiautomator 会报 could not get idle state。

        临时把三个动画缩放设为 0，dump 完立即恢复原值。
        """
        keys = ("animator_duration_scale", "transition_animation_scale",
                "window_animation_scale")
        saved: dict[str, str] = {}
        try:
            for key in keys:
                saved[key] = self.shell(
                    f"settings get global {key}", timeout=5).strip()
                self.shell(f"settings put global {key} 0", timeout=5)
            time.sleep(0.4)
            if self._try_dump(remote):
                return self._cat_xml(remote)
            return b""
        except AdbError:
            return b""
        finally:
            for key, value in saved.items():
                if value and value != "null":
                    try:
                        self.shell(f"settings put global {key} {value}",
                                   timeout=5)
                    except AdbError:
                        pass

    def dump_nodes(self, retry: int = 4, min_nodes: int = 5,
                   retry_delay: float = 0.7) -> list[UiNode]:
        for _ in range(max(1, retry)):
            try:
                nodes = parse_dump(self.dump_xml())
                if is_valid(nodes, min_nodes=min_nodes):
                    return nodes
                if not nodes:
                    # 空布局通常是加载中/被系统窗遮挡，立刻重试也一样，交给调用方等待
                    break
            except AdbError:
                pass
            time.sleep(max(0.05, retry_delay))
        return []

    # --- 输入 ---
    def tap(self, x: int, y: int) -> None:
        self.shell(f"input tap {int(x)} {int(y)}")

    def swipe(self, x1: int, y1: int, x2: int, y2: int, ms: int = 450) -> None:
        self.shell(f"input swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int(ms)}")

    def keyevent(self, key: int | str) -> None:
        self.shell(f"input keyevent {key}")

    def back(self) -> None:
        self.keyevent(4)

    def wake(self) -> None:
        self.keyevent("KEYCODE_WAKEUP")
        self.shell("wm dismiss-keyguard")

    def input_text_b64(self, text: str) -> None:
        import base64
        payload = base64.b64encode(text.encode("utf-8")).decode("ascii")
        self.shell(f"am broadcast -a ADB_INPUT_B64 --es msg {payload}")

    def launch(self, package: str) -> None:
        if not _PKG_RE.match(package):
            raise AdbError(f"包名不合法：{package}")
        self.shell(f"monkey -p {package} -c android.intent.category.LAUNCHER 1", timeout=25)
