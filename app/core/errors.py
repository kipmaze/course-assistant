"""跨模块共享的异常类型。"""

from __future__ import annotations


class TaskStopped(Exception):
    """用户主动停止任务，或用户在 agent 失败弹窗里选择停止。"""
