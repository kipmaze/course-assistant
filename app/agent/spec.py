"""五个 agent 的静态定义：名称、能力、CLI 候选路径、skill 目录。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class AgentSpec:
    id: str
    name: str
    kind: str  # cli / skill
    skill_dir: Path
    cli_names: tuple[str, ...] = ()
    cli_candidates: tuple[Path, ...] = ()
    cli_globs: tuple[str, ...] = ()
    version_args: tuple[str, ...] = ("--version",)
    note: str = ""

    @property
    def can_auto(self) -> bool:
        return self.kind == "cli"


def _build_specs() -> tuple[AgentSpec, ...]:
    home = Path.home()
    local = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
    program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    return (
        AgentSpec(
            id="claude",
            name="Claude Code",
            kind="cli",
            skill_dir=home / ".claude" / "skills",
            cli_names=("claude",),
            cli_candidates=(local / "Programs" / "claude" / "claude.exe",),
            cli_globs=(
                str(local / "Microsoft" / "WinGet" / "Packages"
                    / "Anthropic.ClaudeCode_*" / "claude.exe"),
            ),
        ),
        AgentSpec(
            id="codex",
            name="Codex",
            kind="cli",
            skill_dir=home / ".codex" / "skills",
            cli_names=("codex",),
            cli_globs=(str(local / "OpenAI" / "Codex" / "bin" / "*" / "codex.exe"),),
        ),
        AgentSpec(
            id="dsh",
            name="DeepSeek Harness",
            kind="cli",
            skill_dir=home / ".dsh" / "skills",
            cli_names=("dsh",),
            cli_candidates=(
                local / "Programs" / "DeepSeek Harness" / "resources" / "runtime"
                / "cli" / "bin" / "dsh.cmd",
                program_files / "DeepSeek Harness" / "resources" / "runtime"
                / "cli" / "bin" / "dsh.cmd",
            ),
        ),
        AgentSpec(
            id="trae",
            name="Trae CN",
            kind="skill",
            skill_dir=home / ".trae-cn" / "skills",
            note="只有 IDE 内 skill，没有命令行入口",
        ),
        AgentSpec(
            id="workbuddy",
            name="WorkBuddy",
            kind="skill",
            skill_dir=home / ".workbuddy" / "skills",
            note="腾讯 WorkBuddy，只有 skill 目录，没有命令行入口",
        ),
    )


SPECS = _build_specs()
SPEC_BY_ID = {spec.id: spec for spec in SPECS}
