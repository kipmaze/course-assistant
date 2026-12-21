"""AgentClient：保持和 ChatClient 相同的 ask_json 接口，业务层无感切换。"""

from __future__ import annotations

import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from ..core.errors import TaskStopped
from .adapters import build_prompt, run_agent
from .discovery import AgentStatus
from .errors import AgentError


class AgentClient:
    def __init__(self, ctx: Any, status: AgentStatus):
        self.ctx = ctx
        self.status = status
        self.spec = status.spec
        self.cli_path = status.cli_path
        self.model = self.spec.name
        self.raw_model = self.spec.name
        self.max_tokens = 0
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.cache_hit_tokens = 0
        self.cache_miss_tokens = 0
        self.cost = 0.0
        self._timeout = int(ctx.cfg.get("agent.timeout_s", 60) or 60)
        if self.spec.id == "codex":
            # Codex 的高推理模型启动和首字延迟明显更长
            self._timeout = max(self._timeout, 240)
        override = str(ctx.cfg.get(f"agent.models.{self.spec.id}", "") or "").strip()
        self._model = override
        self._retries = max(0, int(ctx.cfg.get("agent.retries", 1) or 1))
        self._keep = bool(ctx.cfg.get("agent.keep_temp_images", False))
        shot_dir = str(ctx.cfg.get("device.screenshot_dir", "") or "").strip()
        self._keep_dir = Path(shot_dir).expanduser() if shot_dir else None
        self._fallback = None
        self._fallback_mode = False
        loader = getattr(ctx, "load_key", None)
        self._api_key = str(loader() if callable(loader) else "")

    # --- 与 ChatClient 兼容 ---
    def reset_usage(self) -> None:
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.cache_hit_tokens = 0
        self.cache_miss_tokens = 0
        self.cost = 0.0
        if self._fallback is not None:
            self._fallback.reset_usage()
        self._fallback = None
        self._fallback_mode = False

    def _check_ready(self) -> None:
        if not self.cli_path or not Path(self.cli_path).is_file():
            raise AgentError(
                self.spec.name, "not_ready", command=self.cli_path or self.spec.id
            )

    def ask_json(self, system: str, user: str,
                 image_png: bytes | None = None,
                 text_context: str = "") -> dict:
        if self._fallback_mode:
            return self._ask_api(system, user, image_png, text_context)
        self.calls += 1
        attempts = 0
        while True:
            try:
                # 放进循环里：CLI 中途被卸载/移动时也能走“继续/换 API/停止”弹窗
                self._check_ready()
                return self._call_once(system, user, image_png, text_context)
            except AgentError as exc:
                if attempts < self._retries:
                    attempts += 1
                    time.sleep(1.0)
                    continue
                choice = self.ctx.request_agent_decision(exc)
                if choice == "retry":
                    attempts = 0
                    continue
                if choice == "api":
                    self._fallback_mode = True
                    self.ctx.logger.info("agent 调用失败，用户选择改用 API：%s", exc)
                    return self._ask_api(system, user, image_png, text_context)
                raise TaskStopped("用户停止：agent 调用失败") from exc

    # --- 内部 ---
    def _api(self):
        if self._fallback is None:
            self._fallback = self.ctx.make_api_client()
        return self._fallback

    def _ask_api(self, system: str, user: str, image_png: bytes | None,
                 text_context: str = "") -> dict:
        """改用 API 后把真实 token / 费用同步回来，账单页才不会显示为 0。"""
        api = self._api()
        data = api.ask_json(system, user, image_png, text_context)
        self.prompt_tokens = api.prompt_tokens
        self.completion_tokens = api.completion_tokens
        self.cache_hit_tokens = api.cache_hit_tokens
        self.cache_miss_tokens = api.cache_miss_tokens
        self.cost = api.cost
        return data

    def _workdir(self) -> Path:
        base = Path(self.ctx.cfg.data_dir) / "agent_tmp"
        base.mkdir(parents=True, exist_ok=True)
        name = f"{self.spec.id}_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        path = base / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _call_once(self, system: str, user: str,
                   image_png: bytes | None, text_context: str = "") -> dict:
        workdir = self._workdir()
        image_path: Path | None = None
        try:
            if image_png:
                image_path = workdir / "shot.png"
                image_path.write_bytes(image_png)
                if self._keep:
                    self._save_shot(image_path)
            prompt = build_prompt(system, user, image_path, text_context)
            return run_agent(
                self.spec.id, self.cli_path, self.spec.name, prompt,
                image_path, workdir, self._timeout, api_key=self._api_key,
                model=self._model,
            )
        except AgentError:
            raise
        except OSError as exc:
            raise AgentError(
                self.spec.name, "not_ready",
                command=self.cli_path, stderr=str(exc),
            ) from exc
        finally:
            # 工作目录始终清理；需要保留的截图已经复制到用户指定目录
            shutil.rmtree(workdir, ignore_errors=True)

    def _save_shot(self, source: Path) -> None:
        base = self._keep_dir or (Path(self.ctx.cfg.data_dir) / "shots")
        base.mkdir(parents=True, exist_ok=True)
        name = f"{self.spec.id}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}.png"
        shutil.copyfile(source, base / name)
