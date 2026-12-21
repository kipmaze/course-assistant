"""运行环境自检：检查 adb、设备、USB 调试、输入法和常用 App。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from ..core.config import bundle_root
from .adb import Adb, AdbError
from .ime import ImeManager


@dataclass
class EnvItem:
    key: str
    label: str
    ok: bool
    detail: str = ""
    fix: str = ""
    action: str = ""
    optional: bool = False


@dataclass
class EnvReport:
    items: list[EnvItem] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(item.ok or item.optional for item in self.items)

    @property
    def missing(self) -> list[EnvItem]:
        return [item for item in self.items if not item.ok and not item.optional]


def apk_path() -> Path:
    return bundle_root() / "vendor" / "ADBKeyboard.apk"


def check_environment(ctx) -> EnvReport:
    items: list[EnvItem] = []
    cfg = ctx.cfg
    adb_path = cfg.adb_path
    scrcpy_path = cfg.scrcpy_path
    items.append(EnvItem("adb", "ADB", bool(adb_path), adb_path or "未找到",
                         "把 adb.exe 放进 vendor 目录，或在设置里指定"))
    items.append(EnvItem("scrcpy", "投屏组件", bool(scrcpy_path),
                         scrcpy_path or "未找到",
                         "把 scrcpy 放进 vendor 目录，或在设置里指定"))
    key = ctx.load_key()
    items.append(EnvItem("api_key", "API Key", bool(key),
                         "已配置" if key else "未配置",
                         "在设置页填写 API Key"))
    model = str(cfg.get("model.model", "") or "")
    items.append(EnvItem("model", "模型", bool(model), model or "未配置",
                         "在设置页选择模型"))

    apk = apk_path()
    items.append(EnvItem("apk", "ADBKeyboard 安装包", apk.exists(),
                         f"{apk.name}（{apk.stat().st_size} 字节）" if apk.exists()
                         else "vendor 目录缺少 ADBKeyboard.apk",
                         "重新下载 ADBKeyboard.apk 放到 vendor 目录",
                         optional=True))

    if not adb_path:
        items.append(EnvItem("device", "设备连接", False, "无法检查（缺少 adb）",
                             "先准备 adb.exe"))
        return EnvReport(items)

    adb = Adb(adb_path)
    try:
        devices = adb.devices()
    except AdbError as exc:
        items.append(EnvItem("device", "设备连接", False, str(exc),
                             "检查数据线和 adb 驱动"))
        return EnvReport(items)

    ready = [d for d in devices if d["state"] == "device"]
    unauthorized = [d for d in devices if d["state"] == "unauthorized"]
    if not ready:
        detail = "未检测到设备"
        fix = "用数据线连接手机，打开开发者选项 → USB 调试"
        if unauthorized:
            detail = "USB 调试未授权"
            fix = "在手机弹窗里点“允许”"
        items.append(EnvItem("device", "设备连接", False, detail, fix))
        return EnvReport(items)

    serial = ready[0]["serial"]
    adb.serial = serial
    items.append(EnvItem("device", "设备连接", True, serial))
    items.append(EnvItem("usb", "USB 调试", True, "已授权"))

    release = ""
    sdk = 0
    try:
        release = adb.shell("getprop ro.build.version.release", timeout=8)
        sdk_raw = adb.shell("getprop ro.build.version.sdk", timeout=8)
        match = re.search(r"\d+", sdk_raw)
        sdk = int(match.group()) if match else 0
    except AdbError:
        pass
    items.append(EnvItem("android", "Android 版本", sdk >= 24,
                         f"{release or '未知'}（SDK {sdk or '未知'}）",
                         "需要 Android 7.0 及以上"))

    width = height = 0
    try:
        width, height = adb.window_size()
    except AdbError:
        pass
    items.append(EnvItem("screen", "屏幕", width > 0,
                         f"{width}x{height}" if width else "未读取到",
                         "解锁手机后重试"))

    locked = False
    try:
        out = adb.shell(
            "dumpsys window | grep -E 'mDreamingLockscreen|mShowingLockscreen'",
            timeout=8,
        )
        locked = ("mDreamingLockscreen=true" in out
                  or "mShowingLockscreen=true" in out)
    except AdbError:
        pass
    items.append(EnvItem("unlock", "屏幕解锁", not locked,
                         "已解锁" if not locked else "当前是锁屏状态",
                         "先解锁手机"))

    for package, label in (("com.able.wisdomtree", "知到"),
                           ("com.chaoxing.mobile", "学习通")):
        try:
            out = adb.shell(f"pm list packages {package}", timeout=10)
            ok = package in out
        except AdbError:
            ok = False
        items.append(EnvItem(package, label, ok,
                             "已安装" if ok else "未安装",
                             f"在手机上安装{label} App", optional=True))

    ime = ImeManager(adb, cfg.get("ime.input", ""))
    package_ok = ime.package_installed()
    enabled_ok = ime.installed()
    available_ok = ime.available()
    if not package_ok:
        detail = "未安装"
        fix = "点击下方“安装 ADBKeyboard”，或把 ADBKeyboard.apk 放到 vendor 目录后重试"
    elif not enabled_ok:
        detail = "已安装，但未启用"
        fix = "点击下方“启用 ADBKeyboard”"
    else:
        detail = "已安装并启用"
        fix = ""
    if package_ok and not available_ok:
        detail += "（系统未识别）"
    items.append(EnvItem("ime", "ADBKeyboard 输入法",
                         package_ok and enabled_ok, detail, fix,
                         action="" if package_ok and enabled_ok else "install_ime"))
    return EnvReport(items)
