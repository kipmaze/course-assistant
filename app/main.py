"""程序入口：装配上下文并启动界面。"""

from __future__ import annotations

from .core.config import Config
from .core.context import Context
from .core.events import EventBus
from .store.db import Store
from .store.log import setup_logging
from .store.secrets import SecretStore
from .ui.main_window import MainWindow


def main() -> int:
    cfg = Config.load()
    cfg.ensure_dirs()
    logger = setup_logging(cfg.data_dir / "logs")
    logger.info("Course Assistant 启动，数据目录：%s", cfg.data_dir)

    ctx = Context(
        cfg=cfg,
        store=Store(cfg.data_dir / "course.db"),
        secrets=SecretStore(cfg.data_dir / "secrets.dat"),
        bus=EventBus(),
        logger=logger,
    )
    ctx.load_key()

    app = MainWindow(ctx)
    app.mainloop()
    logger.info("Course Assistant 退出")
    return 0
