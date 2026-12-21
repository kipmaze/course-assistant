"""线程与界面之间的最小事件总线：工作线程 publish，主线程定时 drain。"""

from __future__ import annotations

import queue
import time
from typing import Any


class EventBus:
    def __init__(self) -> None:
        self._queue: "queue.Queue[dict[str, Any]]" = queue.Queue()

    def publish(self, topic: str, **payload: Any) -> None:
        payload["topic"] = topic
        payload["ts"] = time.time()
        self._queue.put(payload)

    def drain(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        while True:
            try:
                items.append(self._queue.get_nowait())
            except queue.Empty:
                break
        return items
