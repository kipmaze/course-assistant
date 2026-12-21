"""DeepSeek 官方计费规则（人民币 / 百万 tokens）。

价格来源：https://api-docs.deepseek.com/zh-cn/quick_start/pricing
- deepseek-flash = DeepSeek-V4.1-Flash-1017
- 高峰：北京时间周一至周五 09:00-12:00、14:00-18:00（不含法定节假日）
- 其余时段为空闲，价格为高峰的一半
- 未区分缓存命中时，按缓存未命中（更贵）估算
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from zoneinfo import ZoneInfo

CN_TZ = ZoneInfo("Asia/Shanghai")
DEEPSEEK_FLASH = "deepseek-flash"


@dataclass(frozen=True)
class Price:
    cache_hit_input: float
    cache_miss_input: float
    output: float


# 空闲 / 高峰
FLASH_OFF_PEAK = Price(0.02, 1.0, 4.0)
FLASH_PEAK = Price(0.04, 2.0, 8.0)
PRO_OFF_PEAK = Price(0.15, 4.5, 13.5)
PRO_PEAK = Price(0.30, 9.0, 27.0)

MODEL_PRICES: dict[str, tuple[Price, Price]] = {
    "deepseek-flash": (FLASH_OFF_PEAK, FLASH_PEAK),
    "deepseek-v4-pro": (PRO_OFF_PEAK, PRO_PEAK),
}

LEGACY_FLASH = {
    "deepseek-chat",
    "deepseek-v4-flash",
    "deepseek-v4-flash-vision-exp",
}


def normalize_model(model: str) -> str:
    name = (model or "").strip().lower()
    if name in LEGACY_FLASH:
        return "deepseek-flash"
    return name


def enforce_model(model: str) -> str:
    """DeepSeek 系列一律固定为 Flash，避免误调到 Pro；其他服务商保持原样。"""
    name = (model or "").strip()
    if normalize_model(name).startswith("deepseek"):
        return DEEPSEEK_FLASH
    return name


def is_peak(at: datetime | None = None) -> bool:
    """按北京时间判断是否高峰；法定节假日未单独维护，按工作日处理。"""
    moment = at or datetime.now(CN_TZ)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=CN_TZ)
    else:
        moment = moment.astimezone(CN_TZ)
    if moment.weekday() >= 5:
        return False
    current = moment.time()
    return time(9, 0) <= current < time(12, 0) or time(14, 0) <= current < time(18, 0)


def price_for(model: str, at: datetime | None = None) -> Price | None:
    pair = MODEL_PRICES.get(normalize_model(model))
    if not pair:
        return None
    return pair[1] if is_peak(at) else pair[0]


def cost_cny(model: str, prompt_tokens: int, completion_tokens: int,
             cache_hit_tokens: int = 0, cache_miss_tokens: int | None = None,
             at: datetime | None = None) -> float:
    price = price_for(model, at)
    if not price:
        return 0.0
    prompt = max(0, int(prompt_tokens or 0))
    hit = max(0, int(cache_hit_tokens or 0))
    if cache_miss_tokens is None:
        miss = max(0, prompt - hit)
    else:
        miss = max(0, int(cache_miss_tokens or 0))
    completion = max(0, int(completion_tokens or 0))
    return (
        hit * price.cache_hit_input
        + miss * price.cache_miss_input
        + completion * price.output
    ) / 1_000_000


def resolve_cost(model: str, prompt_tokens: int, completion_tokens: int,
                 client_cost: float, custom_input: float,
                 custom_output: float) -> float:
    """设置页自定义单价优先；都为 0 时用官方规则。"""
    if custom_input or custom_output:
        return (max(0, prompt_tokens) * custom_input
                + max(0, completion_tokens) * custom_output) / 1_000_000
    return max(0.0, float(client_cost or 0.0))


def display_cost(prompt_tokens: int, completion_tokens: int, stored_cost: float,
                 custom_input: float, custom_output: float) -> float:
    """计费页展示用：有自定义单价时按当前配置重算，否则用任务当时的估算。"""
    if custom_input or custom_output:
        return (max(0, int(prompt_tokens or 0)) * custom_input
                + max(0, int(completion_tokens or 0)) * custom_output) / 1_000_000
    return max(0.0, float(stored_cost or 0.0))


def current_period() -> str:
    return "高峰" if is_peak() else "空闲"
