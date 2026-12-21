"""把统一的 ask_json 请求翻译成各家 agent 的 headless 命令。"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from ..ai.client import ModelError, extract_json
from .errors import AgentError

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


@dataclass
class Invocation:
    args: list[str]
    cwd: Path
    output_file: Path | None = None
    env: dict[str, str] | None = None
    extra: dict = field(default_factory=dict)


def build_prompt(system: str, user: str, image_path: Path | None,
                 text_context: str = "") -> str:
    parts = [system.strip(), "", "---", "", user.strip()]
    if text_context:
        parts.extend([
            "",
            "【手机界面文字（可能有噪声，仅作参考）】",
            text_context[:3000],
        ])
    if image_path is not None:
        parts.extend([
            "",
            f"题目截图路径：{image_path}",
            "请先用文件读取工具查看这张截图，再作答。",
            "如果图片无法读取，请直接使用上面的界面文字作答。",
        ])
    parts.extend(["", "只输出 JSON，不要输出 Markdown 代码块或解释文字。"])
    return "\n".join(parts)


def _build_invocation(agent_id: str, cli_path: str, prompt: str,
                      image_path: Path | None, workdir: Path,
                      api_key: str = "", model: str = "") -> Invocation:
    if agent_id == "claude":
        args = [cli_path, "-p", prompt]
        if model:
            args.extend(["--model", model])
        args.extend([
            "--tools", "Read",
            "--allowedTools", "Read",
            "--permission-mode", "dontAsk",
            "--add-dir", str(workdir),
            "--output-format", "text",
        ])
        return Invocation(args, workdir)
    if agent_id == "codex":
        output_file = workdir / "last_message.txt"
        args = [
            cli_path, "exec",
            "-s", "read-only",
            "--skip-git-repo-check",
            "-c", 'model_reasoning_effort="low"',
            "-c", "mcp_servers={}",
            "-C", str(workdir),
            "-o", str(output_file),
        ]
        if image_path is not None:
            args.extend(["-i", str(image_path)])
        # -i 是可变参数，必须用 -- 终止，否则 prompt 会被当成第二张图片
        args.extend(["--", prompt])
        return Invocation(args, workdir, output_file=output_file)
    if agent_id == "dsh":
        cli = Path(cli_path)
        if cli.suffix.lower() in (".cmd", ".bat"):
            # dsh.cmd 只是启动器；直接调用 Electron，避开 cmd 对含空格路径的引号问题
            install = cli.parents[4]
            exe = install / "DeepSeek Harness.exe"
            js = (install / "resources" / "app.asar" / "dsh" / "node_modules"
                  / "@deepseek-ai" / "dsh-desktop-host" / "lib" / "cli.js")
            if exe.exists():
                env = dict(os.environ)
                env["ELECTRON_RUN_AS_NODE"] = "1"
                if api_key:
                    env["DEEPSEEK_API_KEY"] = api_key
                args = [
                    str(exe), "--expose-internals", str(js),
                    "--profile", "headless",
                    "--permission-mode", "read-only",
                    "--approval-policy", "never",
                    "--add-dir", str(workdir),
                    prompt,
                ]
                return Invocation(args, workdir, env=env)
        args = [
            cli_path,
            "--profile", "headless",
            "--permission-mode", "read-only",
            "--approval-policy", "never",
            "--add-dir", str(workdir),
            prompt,
        ]
        env = dict(os.environ)
        if api_key:
            env["DEEPSEEK_API_KEY"] = api_key
        return Invocation(args, workdir, env=env)
    raise AgentError(agent_id, "not_ready", command=cli_path)


def _command_text(args: list[str]) -> str:
    return " ".join(f'"{a}"' if " " in a else a for a in args)


def _execute(inv: Invocation, timeout: int, agent_name: str) -> str:
    args = list(inv.args)
    if args[0].lower().endswith((".cmd", ".bat")):
        # 用 call 包一层：路径含空格时 cmd /c 的引号规则才不会把命令截断
        args = ["cmd", "/c", "call", *args]
    try:
        proc = subprocess.run(
            args, cwd=str(inv.cwd), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
            stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW,
            env=inv.env,
        )
    except subprocess.TimeoutExpired as exc:
        stderr = exc.stderr or ""
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", "replace")
        raise AgentError(
            agent_name, "timeout", command=_command_text(inv.args),
            stderr=str(stderr),
        ) from exc
    except OSError as exc:
        raise AgentError(
            agent_name, "not_ready", command=_command_text(inv.args),
            stderr=str(exc),
        ) from exc
    if proc.returncode != 0:
        raise AgentError(
            agent_name, "exit", command=_command_text(inv.args),
            returncode=proc.returncode, stderr=proc.stderr or "",
        )
    if inv.output_file is not None and inv.output_file.exists():
        text = inv.output_file.read_text(encoding="utf-8", errors="replace")
        if text.strip():
            return text
    return proc.stdout or ""


def run_agent(agent_id: str, cli_path: str, agent_name: str, prompt: str,
              image_path: Path | None, workdir: Path, timeout: int,
              api_key: str = "", model: str = "") -> dict:
    invocation = _build_invocation(
        agent_id, cli_path, prompt, image_path, workdir, api_key, model,
    )
    text = _execute(invocation, timeout, agent_name)
    try:
        return extract_json(text)
    except ModelError as exc:
        raise AgentError(
            agent_name, "invalid_json",
            command=_command_text(invocation.args),
            stderr=text or str(exc),
        ) from exc
