"""配置加载：单一来源是 config/app.json，缺省值兜底，支持自定义数据目录。"""

from __future__ import annotations

import copy
import json
import shutil
import sys
from pathlib import Path
from typing import Any

from ..ai.pricing import enforce_model

DEFAULTS: dict[str, Any] = {
    "app": {"name": "Course Assistant", "version": "0.1.0"},
    "device": {
        "adb": "",
        "scrcpy": "",
        "serial": "",
        "keep_screenshots": False,
        "screenshot_dir": "",
    },
    "ime": {"input": "com.android.adbkeyboard/.AdbIME", "fallback_restore": ""},
    "timing": {
        "dump_retry": 4,
        "tap_delay_ms": 500,
        "after_answer_ms": 900,
        "submit_poll_s": 3,
        "submit_wait_min": 30,
    },
    "model": {
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-flash",
        "timeout_s": 60,
        "max_retries": 2,
        "max_tokens": 900,
        "temperature": 0.2,
        "max_calls_per_task": 200,
        "balance_url": "",
        "currency": "CNY",
        "pricing": {"input_per_m": 0, "output_per_m": 0},
    },
    "agent": {
        "provider": "deepseek",
        "timeout_s": 60,
        "retries": 1,
        "keep_temp_images": False,
        "paths": {},
        "models": {},
    },
    "mirror": {"max_size": 0, "max_fps": 30, "bit_rate": "12M", "audio": True,
               "fill": True},
    "ui": {"theme": "dark", "sidebar_width": 0},
    "guard": {"max_questions": 60},
    "quiz": {"max_questions": 0, "min_confidence": 0.5, "auto_submit": False},
    "generic": {
        "max_questions": 0,
        "min_confidence": 0.5,
        "accuracy": 1.0,
        "auto_submit": True,
        "poll_ms": 150,
        "answer_settle_ms": 150,
        "answer_delay_ms": 0,
        "manual_wait_min": 5,
    },
    "export": {"dir": ""},
    "data": {"dir": ""},
}


def bundle_root() -> Path:
    """只读资源根目录：源码运行时是项目根，打包后是解包目录。"""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    return Path(__file__).resolve().parents[2]


def app_root() -> Path:
    """可写根目录：源码运行时是项目根，打包后是 exe 所在目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


class Config:
    def __init__(self, data: dict[str, Any], path: Path | None):
        self.data = data
        self.path = path
        self.forced_model: str | None = None

    @classmethod
    def load(cls) -> "Config":
        path = bundle_root() / "config" / "app.json"
        raw: dict[str, Any] = {}
        if path.exists():
            with path.open("r", encoding="utf-8-sig") as fh:
                raw = json.load(fh)
        cfg = cls(_deep_merge(DEFAULTS, raw), path)
        # 用户改动保存在数据目录下的 user.json，优先级高于自带配置
        user_file = cfg.data_dir / "user.json"
        if user_file.exists():
            try:
                with user_file.open("r", encoding="utf-8-sig") as fh:
                    cfg.data = _deep_merge(cfg.data, json.load(fh))
                cfg.path = user_file
            except (OSError, json.JSONDecodeError):
                pass
        # 只使用 DeepSeek V4.1 Flash：配置里写了 Pro 或旧别名也收紧为 deepseek-flash
        model = str(cfg.get("model.model", "") or "").strip()
        forced = enforce_model(model)
        if model and forced != model:
            cfg.forced_model = model
        cfg.set("model.model", forced)
        return cfg

    # --- 读写 ---
    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def set(self, dotted: str, value: Any) -> None:
        parts = dotted.split(".")
        node = self.data
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value

    def save(self) -> None:
        # 保存到数据目录下的 user.json，避免改到打包内的只读副本
        target = self.data_dir / "user.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8") as fh:
            json.dump(self.data, fh, ensure_ascii=False, indent=2)

    # --- 路径 ---
    @property
    def data_dir(self) -> Path:
        custom = (self.get("data.dir") or "").strip()
        if custom:
            return Path(custom).expanduser()
        return app_root() / "data"

    def ensure_dirs(self) -> None:
        for sub in ("", "shots", "logs", "debug"):
            (self.data_dir / sub).mkdir(parents=True, exist_ok=True)

    def resolve_tool(self, key: str, filename: str) -> str:
        """解析 adb/scrcpy 路径：配置 > vendor 内置 > PATH。"""
        configured = (self.get(f"{key}") or "").strip()
        if configured and Path(configured).exists():
            return configured
        bundled = bundle_root() / "vendor" / filename
        if bundled.exists():
            return str(bundled)
        found = shutil.which(filename)
        return found or ""

    @property
    def adb_path(self) -> str:
        return self.resolve_tool("device.adb", "adb.exe")

    @property
    def scrcpy_path(self) -> str:
        return self.resolve_tool("device.scrcpy", "scrcpy.exe")

    def app_profile(self, name: str) -> dict[str, Any]:
        path = bundle_root() / "config" / f"{name}.json"
        if not path.exists():
            return {}
        with path.open("r", encoding="utf-8-sig") as fh:
            return json.load(fh)
