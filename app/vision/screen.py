"""截图策略：默认不落盘，只在用户开启保留时写到指定目录。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ..core.config import Config
from ..device.adb import Adb


@dataclass
class Shot:
    png: bytes
    path: Path | None = None


class Screen:
    def __init__(self, adb: Adb, cfg: Config):
        self.adb = adb
        self.cfg = cfg

    def _keep_dir(self) -> Path:
        custom = (self.cfg.get("device.screenshot_dir") or "").strip()
        target = Path(custom).expanduser() if custom else self.cfg.data_dir / "shots"
        target.mkdir(parents=True, exist_ok=True)
        return target

    @staticmethod
    def is_blank(png: bytes, dark: int = 12, ratio: float = 0.985) -> bool:
        """整屏几乎全黑：多为加载中、息屏或系统弹窗遮挡，此时不能交给模型猜。"""
        try:
            import io
            from PIL import Image
        except Exception:
            return False
        try:
            image = Image.open(io.BytesIO(png)).convert("L")
        except Exception:
            return False
        image.thumbnail((64, 64))
        pixels = list(image.getdata())
        if not pixels:
            return False
        dark_count = sum(1 for value in pixels if value < dark)
        return dark_count / len(pixels) >= ratio

    def capture(self, tag: str = "shot") -> Shot:
        png = self.adb.screencap()
        if self.cfg.get("device.keep_screenshots"):
            name = f"{datetime.now():%Y%m%d-%H%M%S}-{tag}.png"
            path = self._keep_dir() / name
            path.write_bytes(png)
            return Shot(png=png, path=path)
        return Shot(png=png)
