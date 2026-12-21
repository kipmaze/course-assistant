"""OpenAI 兼容模型客户端：单图 + 文本，强制 JSON 输出，带重试与调用上限。"""

from __future__ import annotations

import base64
import json
import re
import time

import requests

from .pricing import cost_cny, enforce_model, price_for

_FENCE_RE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")


class ModelError(RuntimeError):
    pass


def extract_json(text: str) -> dict:
    text = (text or "").strip()
    text = _FENCE_RE.sub("", text).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise ModelError(f"模型没有返回 JSON：{text[:120]}")
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError as exc:
        raise ModelError(f"模型返回的 JSON 解析失败：{exc}") from exc


class ChatClient:
    def __init__(self, base_url: str, model: str, api_key: str, *,
                 timeout: int = 60, retries: int = 2, max_tokens: int = 900,
                 temperature: float = 0.2, call_limit: int = 200,
                 balance_url: str = ""):
        self.base_url = (base_url or "").rstrip("/")
        self.raw_model = (model or "").strip()
        # 请求边界再加一道锁：deepseek 系列只允许调用 Flash
        self.model = enforce_model(self.raw_model)
        self.api_key = api_key or ""
        self.timeout = timeout
        self.retries = max(0, retries)
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.call_limit = call_limit
        self.balance_url = balance_url or ""
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.cache_hit_tokens = 0
        self.cache_miss_tokens = 0
        self.cost = 0.0

    def reset_usage(self) -> None:
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.cache_hit_tokens = 0
        self.cache_miss_tokens = 0
        self.cost = 0.0

    def _endpoint(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    def _check_ready(self) -> None:
        if not self.base_url:
            raise ModelError("未配置接口地址（设置页填写 base_url）")
        if not self.model:
            raise ModelError("未配置模型名（设置页填写 model）")
        if not self.api_key:
            raise ModelError("未配置 API Key（设置页填写，DPAPI 加密保存）")

    def _post(self, payload: dict) -> str:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                resp = requests.post(self._endpoint(), headers=headers, json=payload,
                                     timeout=self.timeout)
            except requests.RequestException as exc:
                last_error = exc
                time.sleep(1.2 * (attempt + 1))
                continue
            if resp.status_code == 200:
                data = resp.json()
                usage = data.get("usage") or {}
                prompt = int(usage.get("prompt_tokens") or 0)
                completion = int(usage.get("completion_tokens") or 0)
                details = usage.get("prompt_tokens_details") or {}
                hit = usage.get("prompt_cache_hit_tokens")
                if hit is None:
                    hit = details.get("cached_tokens")
                miss = usage.get("prompt_cache_miss_tokens")
                hit = int(hit or 0)
                miss = int(miss) if miss is not None else max(0, prompt - hit)
                self.prompt_tokens += prompt
                self.completion_tokens += completion
                self.cache_hit_tokens += hit
                self.cache_miss_tokens += miss
                self.cost += cost_cny(self.model, prompt, completion, hit, miss)
                try:
                    return data["choices"][0]["message"]["content"]
                except (KeyError, IndexError, TypeError) as exc:
                    raise ModelError(f"接口返回结构异常：{str(data)[:160]}") from exc
            if resp.status_code in (401, 403):
                raise ModelError("API Key 无效或无权限（401/403）")
            if resp.status_code == 404:
                raise ModelError("接口地址不存在（404），检查 base_url 是否需要带 /v1")
            body = resp.text[:300]
            if resp.status_code == 400 and ("image" in body.lower() or "vision" in body.lower()
                                            or "multimodal" in body.lower()):
                raise ModelError(f"当前模型不支持图片输入，请换多模态模型：{body}")
            if resp.status_code == 429:
                last_error = ModelError("请求过于频繁（429），稍后重试")
                time.sleep(3 * (attempt + 1))
                continue
            last_error = ModelError(f"HTTP {resp.status_code}: {body}")
            time.sleep(1.0 * (attempt + 1))
        raise ModelError(f"模型请求失败：{last_error}")

    def ask_json(self, system: str, user: str, image_png: bytes | None = None,
                 text_context: str = "") -> dict:
        self._check_ready()
        if self.calls >= self.call_limit:
            raise ModelError(f"本次任务调用已达上限 {self.call_limit} 次，已停止以控制费用")
        user_text = user
        if text_context:
            user_text += (
                "\n\n【手机界面文字（可能有噪声，仅作参考）】\n"
                + text_context[:3000]
            )
        content: list[dict] = [{"type": "text", "text": user_text}]
        if image_png:
            b64 = base64.b64encode(image_png).decode("ascii")
            content.append({
                "type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{b64}"},
            })
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": content},
            ],
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        if price_for(self.model):
            # DeepSeek Flash 默认开思考模式，会吃光 max_tokens；这里只要最终 JSON
            payload["thinking"] = {"type": "disabled"}
        self.calls += 1
        return extract_json(self._post(payload))

    def test(self) -> str:
        self._check_ready()
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": "只回复两个字：可用"}],
            "temperature": 0,
            "max_tokens": 16,
        }
        if price_for(self.model):
            payload["thinking"] = {"type": "disabled"}
        return self._post(payload).strip()

    def _balance_endpoint(self) -> str:
        if self.balance_url:
            return self.balance_url
        root = self.base_url
        if root.endswith("/v1"):
            root = root[:-3]
        return f"{root}/user/balance"

    def _root(self) -> str:
        root = self.base_url
        if root.endswith("/chat/completions"):
            root = root[: -len("/chat/completions")]
        return root

    def fetch_models(self) -> list[str]:
        """读取接口的模型列表（OpenAI 兼容 /models）。"""
        self._check_ready()
        root = self._root()
        url = f"{root}/models"
        try:
            resp = requests.get(
                url, headers={"Authorization": f"Bearer {self.api_key}"}, timeout=20
            )
        except requests.RequestException as exc:
            raise ModelError(f"模型检测网络失败：{exc}") from exc
        if resp.status_code != 200:
            raise ModelError(f"模型检测失败 HTTP {resp.status_code}: {resp.text[:120]}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise ModelError("模型检测返回的不是 JSON") from exc
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise ModelError("模型检测返回结构异常")
        return [str(item.get("id", "")).strip() for item in items
                if isinstance(item, dict) and item.get("id")]

    def fetch_balance(self) -> dict:
        """查询余额：DeepSeek 有 /user/balance，其他服务商多数不支持。"""
        self._check_ready()
        try:
            resp = requests.get(
                self._balance_endpoint(),
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=20,
            )
        except requests.RequestException as exc:
            raise ModelError(f"余额查询网络失败：{exc}") from exc
        if resp.status_code == 404:
            raise ModelError("该服务商不支持余额查询接口")
        if resp.status_code != 200:
            raise ModelError(f"余额查询失败 HTTP {resp.status_code}: {resp.text[:120]}")
        data = resp.json()
        infos = data.get("balance_infos") or []
        if not infos:
            raise ModelError("余额接口返回结构与预期不符")
        info = infos[0]
        return {
            "available": data.get("is_available"),
            "currency": info.get("currency", ""),
            "total": info.get("total_balance", ""),
            "granted": info.get("granted_balance", ""),
            "topped_up": info.get("topped_up_balance", ""),
        }
