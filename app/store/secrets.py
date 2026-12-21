"""Windows DPAPI 加密存放模型密钥，日志与导出永不含明文。"""

from __future__ import annotations

import base64
import ctypes
import json
from ctypes import wintypes
from pathlib import Path
from typing import Any


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _to_blob(data: bytes) -> _Blob:
    buf = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))


def _from_blob(blob: _Blob) -> bytes:
    return ctypes.string_at(blob.pbData, blob.cbData)


def protect(data: bytes) -> bytes:
    out = _Blob()
    if not ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(_to_blob(data)), "course-assistant", None, None, None, 0, ctypes.byref(out)
    ):
        raise OSError("DPAPI 加密失败")
    return _from_blob(out)


def unprotect(data: bytes) -> bytes:
    out = _Blob()
    if not ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(_to_blob(data)), None, None, None, None, 0, ctypes.byref(out)
    ):
        raise OSError("DPAPI 解密失败")
    return _from_blob(out)


class SecretStore:
    def __init__(self, path: Path):
        self.path = path

    def load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            raw = base64.b64decode(self.path.read_bytes())
            return json.loads(unprotect(raw).decode("utf-8"))
        except Exception:
            return {}

    def save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.path.write_bytes(base64.b64encode(protect(payload)))
