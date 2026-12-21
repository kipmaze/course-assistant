"""把 skill 安装到勾选的 agent skill 目录，覆盖前自动备份。"""

from __future__ import annotations

import filecmp
import shutil
import sys
from datetime import datetime
from pathlib import Path

from ..core.config import bundle_root
from .discovery import discover

SKILL_NAME = "course-assistant"


def skill_source_dir() -> Path:
    candidates = [bundle_root() / "skill" / SKILL_NAME]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "skill" / SKILL_NAME)
    for path in candidates:
        if path.exists():
            return path
    return candidates[0]


def _same_tree(left: Path, right: Path) -> bool:
    left_files = {p.relative_to(left): p for p in left.rglob("*") if p.is_file()}
    right_files = {p.relative_to(right): p for p in right.rglob("*") if p.is_file()}
    if left_files.keys() != right_files.keys():
        return False
    return all(
        filecmp.cmp(left_files[key], right_files[key], shallow=False)
        for key in left_files
    )


def _backup_path(target: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = target.with_name(f"{target.name}.bak-{stamp}")
    index = 2
    while backup.exists():
        backup = target.with_name(f"{target.name}.bak-{stamp}-{index}")
        index += 1
    return backup


def install_skill(agent_ids: list[str], *, dry_run: bool = False,
                  force: bool = True,
                  overrides: dict[str, str] | None = None) -> list[dict]:
    source = skill_source_dir()
    if not source.exists():
        return [{
            "agent": "-", "name": "-", "ok": False,
            "message": f"找不到 skill 源目录：{source}",
        }]
    statuses = {status.spec.id: status for status in discover(overrides or {})}
    results: list[dict] = []
    for agent_id in agent_ids:
        status = statuses.get(agent_id)
        if status is None:
            results.append({
                "agent": agent_id, "name": agent_id, "ok": False,
                "message": "未知 agent",
            })
            continue
        name = status.spec.name
        if not status.installed:
            results.append({
                "agent": agent_id, "name": name, "ok": False,
                "message": "未安装，已跳过",
            })
            continue
        target = status.spec.skill_dir / SKILL_NAME
        if dry_run:
            results.append({
                "agent": agent_id, "name": name, "ok": True,
                "message": f"将写入 {target}",
            })
            continue
        try:
            if target.exists() and _same_tree(source, target):
                results.append({
                    "agent": agent_id, "name": name, "ok": True,
                    "message": f"已是最新：{target}",
                })
                continue
            if target.exists() and not force:
                results.append({
                    "agent": agent_id, "name": name, "ok": True,
                    "message": f"已存在，跳过：{target}",
                })
                continue
            if target.exists():
                backup = _backup_path(target)
                shutil.copytree(target, backup)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(source, target, dirs_exist_ok=True)
            results.append({
                "agent": agent_id, "name": name, "ok": True,
                "message": f"已安装：{target}",
            })
        except OSError as exc:
            results.append({
                "agent": agent_id, "name": name, "ok": False,
                "message": f"写入失败：{exc}",
            })
    return results
