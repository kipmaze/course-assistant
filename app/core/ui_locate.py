"""提交按钮的视觉兜底定位：界面树里找不到时，用截图让模型指出按钮位置。"""

from __future__ import annotations

import logging

SYSTEM = (
    "你是安卓界面定位助手。只输出 JSON，不要解释，不要输出 Markdown。"
)

PROMPT = (
    "这是一张安卓答题页截图。请找出可用于交卷/提交作业的按钮，"
    "按钮文字可能是「交卷」「提交作业」「提交试卷」「立即交卷」「交卷并提交」等。\n"
    "返回 JSON：{\"found\": true 或 false, \"x\": 按钮中心横向比例(0-1), "
    "\"y\": 按钮中心纵向比例(0-1), \"label\": \"按钮上的文字\"}。\n"
    "如果截图中没有交卷/提交按钮，返回 {\"found\": false, \"x\": 0, \"y\": 0, \"label\": \"\"}。"
    "不要猜，不要把「取消」「继续答题」「下一题」当成提交按钮。"
)


def locate_submit_button(client, adb) -> tuple[int, int, str] | None:
    """返回按钮中心的屏幕像素坐标；失败返回 None。"""
    if client is None:
        return None
    try:
        png = adb.screencap()
        width, height = adb.window_size()
        data = client.ask_json(SYSTEM, PROMPT, image_png=png)
    except Exception as exc:  # noqa: BLE001 - 兜底失败就走原来的等待流程
        logging.getLogger("course_assistant").info("视觉定位提交按钮失败：%s", exc)
        return None
    if not isinstance(data, dict) or not data.get("found"):
        return None
    try:
        x_ratio = float(data.get("x", 0))
        y_ratio = float(data.get("y", 0))
    except (TypeError, ValueError):
        return None
    if not (0 <= x_ratio <= 1 and 0 <= y_ratio <= 1):
        return None
    x = min(width - 1, max(0, int(width * x_ratio)))
    y = min(height - 1, max(0, int(height * y_ratio)))
    return x, y, str(data.get("label") or "交卷")
