"""agent 调用异常：把命令、退出码、stderr 和建议动作带给界面。"""

from __future__ import annotations

from ..ai.client import ModelError

_REASON_TEXT = {
    "not_ready": "找不到可用的 CLI",
    "timeout": "调用超时",
    "exit": "进程退出码非 0",
    "invalid_json": "返回内容不是合法 JSON",
    "unknown": "未知错误",
}

_SUGGESTIONS = {
    "not_ready": [
        "这个 agent 可能没有安装，或者 CLI 路径已经变了。",
        "点「重新扫描」；仍找不到就手动指定可执行文件。",
        "确认它能在这个电脑上正常启动。",
    ],
    "timeout": [
        "网络或 agent 服务响应太慢。",
        "检查网络后点「继续使用 agent」重试。",
        "持续超时可以改用 API 模型。",
    ],
    "exit": [
        "先在终端里手动运行一次该 agent，确认已登录、额度充足。",
        "查看下方 stderr；常见原因是未登录、权限不足、模型额度用完。",
        "确认 CLI 路径没有被移动或升级换目录。",
    ],
    "invalid_json": [
        "agent 返回的文字不是约定的 JSON。",
        "可以直接重试；多数情况下重试即可恢复。",
        "多次失败时改用 API 模型。",
    ],
    "unknown": [
        "查看下方命令和 stderr。",
        "检查 agent 是否可正常启动。",
        "可以重试，或改用 API 模型。",
    ],
}


class AgentError(ModelError):
    def __init__(self, agent: str, reason: str = "unknown", *,
                 command: str = "", returncode: int | None = None,
                 stderr: str = ""):
        self.agent = agent
        self.reason = reason if reason in _REASON_TEXT else "unknown"
        self.command = (command or "").strip()
        self.returncode = returncode
        self.stderr = (stderr or "").strip()
        super().__init__(self.summary())

    def summary(self) -> str:
        text = _REASON_TEXT[self.reason]
        if self.returncode is not None:
            text += f"（退出码 {self.returncode}）"
        return f"{self.agent} 调用失败：{text}"

    @property
    def suggestions(self) -> list[str]:
        return list(_SUGGESTIONS[self.reason])

    @property
    def details(self) -> dict:
        return {
            "agent": self.agent,
            "reason": self.reason,
            "reason_text": _REASON_TEXT[self.reason],
            "command": self.command[-1200:],
            "returncode": self.returncode,
            "stderr": self.stderr[-4000:],
            "suggestions": self.suggestions,
        }
