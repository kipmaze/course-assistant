"""输入法管理：输入中文必须切 ADBKeyboard，任务结束必须切回。"""

from __future__ import annotations

import re
import time

from .adb import Adb, AdbError

_IME_RE = re.compile(r"^[A-Za-z0-9_.]+/[A-Za-z0-9_.$\-]+$")


class ImeManager:
    def __init__(self, adb: Adb, input_ime: str, fallback_restore: str = ""):
        self.adb = adb
        self.input_ime = input_ime
        self.fallback_restore = fallback_restore
        self._saved = ""

    def current(self) -> str:
        """adb 服务重启会把 daemon 提示混进 stdout，必须过滤后取最后一行。"""
        out = self.adb.shell("settings get secure default_input_method")
        for line in reversed(out.splitlines()):
            line = line.strip()
            if _IME_RE.match(line):
                return line
        return ""

    def enable_typing(self) -> bool:
        if not self._saved:
            self._saved = self.current()
        try:
            self.adb.shell(f"ime enable {self.input_ime}")
            self.adb.shell(f"ime set {self.input_ime}")
        except AdbError:
            return False
        time.sleep(0.9)
        return self.current() == self.input_ime

    def restore(self) -> None:
        target = self._saved or self.fallback_restore
        if not target or "adbkeyboard" in target.lower():
            target = self.fallback_restore
        if not target:
            return
        try:
            self.adb.shell(f"ime set {target}")
            time.sleep(0.4)
        except AdbError:
            pass

    def installed(self) -> bool:
        try:
            out = self.adb.shell("ime list -s")
        except AdbError:
            return False
        return self.input_ime in out.split()

    def package_installed(self) -> bool:
        package = self.input_ime.split("/")[0]
        try:
            out = self.adb.shell(f"pm list packages {package}")
        except AdbError:
            return False
        return package in out

    def available(self) -> bool:
        try:
            out = self.adb.shell("ime list -a -s")
        except AdbError:
            return False
        return self.input_ime in out.split()

    def enable(self) -> bool:
        try:
            self.adb.shell(f"ime enable {self.input_ime}")
        except AdbError:
            return False
        return True
