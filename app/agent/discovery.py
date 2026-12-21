"""扫描本机 agent：是否安装、CLI 路径、版本、skill 目录。"""

from __future__ import annotations

import glob
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .spec import AgentSpec, SPECS, SPEC_BY_ID

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

_KEYS: dict[str, tuple[str, ...]] = {
    "claude": ("claude",),
    "codex": ("codex",),
    "dsh": ("deepseek harness", "deepseek-harness", "dsh"),
    "trae": ("trae",),
    "workbuddy": ("workbuddy", "work buddy"),
}


@dataclass
class AgentStatus:
    spec: AgentSpec
    installed: bool
    cli_path: str
    version: str
    skill_dir_exists: bool

    @property
    def can_auto(self) -> bool:
        return self.spec.kind == "cli" and bool(self.cli_path)

    @property
    def state_text(self) -> str:
        if not self.installed:
            return "未安装"
        if self.can_auto:
            return "可用"
        if self.spec.kind == "skill":
            return "仅 skill"
        return "已安装"


def _registry_entries() -> list[dict[str, str]]:
    try:
        import winreg
    except ImportError:
        return []
    roots = (
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE,
         r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
    )
    entries: list[dict[str, str]] = []
    for hive, sub in roots:
        try:
            key = winreg.OpenKey(hive, sub)
        except OSError:
            continue
        try:
            count = winreg.QueryInfoKey(key)[0]
            for index in range(count):
                try:
                    name = winreg.EnumKey(key, index)
                    with winreg.OpenKey(key, name) as item:
                        def value(field: str) -> str:
                            try:
                                raw, _ = winreg.QueryValueEx(item, field)
                                return str(raw or "")
                            except OSError:
                                return ""
                        display = value("DisplayName")
                        if display:
                            entries.append({
                                "name": display,
                                "version": value("DisplayVersion"),
                                "location": value("InstallLocation"),
                            })
                except OSError:
                    continue
        finally:
            key.Close()
    return entries


def _matches(spec: AgentSpec, display_name: str) -> bool:
    lowered = display_name.lower()
    keys = _KEYS.get(spec.id, ())
    # 每个 key 都是可接受的名称写法，命中任意一个即可
    return bool(keys) and any(key in lowered for key in keys)


def _find_cli(spec: AgentSpec, entries: list[dict[str, str]],
              overrides: dict[str, str]) -> str:
    custom = str(overrides.get(spec.id, "") or "").strip()
    if custom and Path(custom).exists():
        return custom
    for name in spec.cli_names:
        found = shutil.which(name)
        if found:
            return found
    for candidate in spec.cli_candidates:
        if candidate.exists():
            return str(candidate)
    for pattern in spec.cli_globs:
        for hit in glob.glob(pattern):
            if Path(hit).exists():
                return hit
    if spec.id == "dsh":
        for entry in entries:
            if not _matches(spec, entry["name"]):
                continue
            location = entry.get("location") or ""
            if not location:
                continue
            candidate = (Path(location) / "resources" / "runtime" / "cli" / "bin"
                         / "dsh.cmd")
            if candidate.exists():
                return str(candidate)
    return ""


def _is_installed(spec: AgentSpec, cli_path: str,
                  entries: list[dict[str, str]]) -> bool:
    if cli_path:
        return True
    if spec.skill_dir.parent.exists():
        return True
    return any(_matches(spec, entry["name"]) for entry in entries)


def _run_version(cli_path: str, args: tuple[str, ...]) -> str:
    command = [cli_path, *args]
    if cli_path.lower().endswith((".cmd", ".bat")):
        # 用 call 包一层：路径含空格时 cmd /c 的引号规则才不会把命令截断
        command = ["cmd", "/c", "call", *command]
    try:
        proc = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=8, creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    text = (proc.stdout or proc.stderr or "").strip()
    return text.splitlines()[0][:48] if text else ""


def _version(spec: AgentSpec, cli_path: str,
             entries: list[dict[str, str]]) -> str:
    if cli_path:
        text = _run_version(cli_path, spec.version_args)
        if text:
            return text
    for entry in entries:
        if _matches(spec, entry["name"]) and entry.get("version"):
            return entry["version"]
    return ""


def discover(overrides: dict[str, str] | None = None) -> list[AgentStatus]:
    overrides = overrides or {}
    entries = _registry_entries()
    statuses: list[AgentStatus] = []
    for spec in SPECS:
        cli_path = _find_cli(spec, entries, overrides)
        installed = _is_installed(spec, cli_path, entries)
        statuses.append(AgentStatus(
            spec=spec,
            installed=installed,
            cli_path=cli_path,
            version=_version(spec, cli_path, entries) if installed else "",
            skill_dir_exists=spec.skill_dir.exists(),
        ))
    return statuses


def find_status(agent_id: str,
                overrides: dict[str, str] | None = None,
                check_version: bool = True) -> AgentStatus | None:
    """只查一个 agent：界面刷新和任务启动不必为其它 agent 跑版本命令。"""
    spec = SPEC_BY_ID.get(agent_id)
    if spec is None:
        return None
    overrides = overrides or {}
    entries = _registry_entries()
    cli_path = _find_cli(spec, entries, overrides)
    installed = _is_installed(spec, cli_path, entries)
    version = ""
    if installed and check_version:
        version = _version(spec, cli_path, entries)
    return AgentStatus(
        spec=spec,
        installed=installed,
        cli_path=cli_path,
        version=version,
        skill_dir_exists=spec.skill_dir.exists(),
    )
