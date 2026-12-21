"""运行时上下文：把配置、存储、设备、事件总线串在一起，界面与任务共用。"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import Any

from ..ai.client import ChatClient, ModelError
from ..device.adb import Adb
from ..store.db import Store
from ..store.secrets import SecretStore
from .config import Config
from .events import EventBus


@dataclass
class Context:
    cfg: Config
    store: Store
    secrets: SecretStore
    bus: EventBus
    logger: logging.Logger
    adb: Adb | None = None
    _api_key: str = field(default="", repr=False)
    _agent_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _agent_choice: str = ""
    _agent_error: dict[str, Any] | None = None

    def load_key(self) -> str:
        data = self.secrets.load()
        self._api_key = data.get("api_key", "")
        return self._api_key

    def save_key(self, key: str) -> None:
        self._api_key = key
        data = self.secrets.load()
        data["api_key"] = key
        self.secrets.save(data)

    def ensure_adb(self) -> Adb:
        if self.adb is None:
            self.adb = Adb(self.cfg.adb_path, self.cfg.get("device.serial", "") or "")
        self.adb.ensure_device()
        return self.adb

    def make_api_client(self) -> ChatClient:
        key = self._api_key or self.load_key()
        return ChatClient(
            base_url=self.cfg.get("model.base_url", ""),
            model=self.cfg.get("model.model", ""),
            api_key=key,
            timeout=int(self.cfg.get("model.timeout_s", 60)),
            retries=int(self.cfg.get("model.max_retries", 2)),
            max_tokens=int(self.cfg.get("model.max_tokens", 900)),
            temperature=float(self.cfg.get("model.temperature", 0.2)),
            call_limit=int(self.cfg.get("model.max_calls_per_task", 200)),
            balance_url=self.cfg.get("model.balance_url", "") or "",
        )

    def make_client(self) -> ChatClient:
        """按当前选择返回 API 客户端或 agent 客户端，两者 ask_json 接口一致。"""
        provider = str(self.cfg.get("agent.provider", "deepseek") or "deepseek")
        provider = provider.strip().lower()
        if provider in ("", "deepseek", "api"):
            return self.make_api_client()
        from ..agent.client import AgentClient
        from ..agent.discovery import find_status

        overrides = self.cfg.get("agent.paths", {}) or {}
        status = find_status(provider, overrides if isinstance(overrides, dict) else {},
                             check_version=False)
        if status is None or not status.can_auto:
            raise ModelError(
                f"当前选择的 AI 来源「{provider}」没有可用的 CLI。"
                "请在「代理」里重新扫描，或切回默认 API 模型。"
            )
        return AgentClient(self, status)

    def request_agent_decision(self, error) -> str:
        """工作线程调用：把失败信息发给界面，等待用户选择 retry / api / stop。"""
        self._agent_choice = ""
        self._agent_error = getattr(error, "details", {"message": str(error)})
        self._agent_event.clear()
        self.bus.publish("agent.error", error=self._agent_error)
        if not self._agent_event.wait(timeout=300):
            return "stop"
        return self._agent_choice or "stop"

    def resolve_agent_decision(self, choice: str) -> None:
        """界面调用：回传用户选择。"""
        if choice not in ("retry", "api", "stop"):
            choice = "stop"
        self._agent_choice = choice
        self._agent_event.set()
