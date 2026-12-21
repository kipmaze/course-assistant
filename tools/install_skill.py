"""把 course-assistant skill 安装到本机已识别的 agent skill 目录。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.agent.discovery import discover  # noqa: E402
from app.agent.installer import SKILL_NAME, install_skill, skill_source_dir  # noqa: E402


def _print_status() -> list:
    statuses = discover()
    print(f"skill 源目录：{skill_source_dir()}")
    print("")
    for status in statuses:
        print(f"[{status.state_text}] {status.spec.name}  {status.version or ''}")
        print(f"    CLI  ：{status.cli_path or '-'}")
        print(f"    skill：{status.spec.skill_dir}")
    print("")
    return statuses


def main() -> int:
    parser = argparse.ArgumentParser(
        description="把 course-assistant skill 安装到已识别的 agent skill 目录。"
    )
    parser.add_argument("--list", action="store_true", help="只列出扫描结果")
    parser.add_argument("--agents", default="",
                        help="逗号分隔的 agent id：claude,codex,dsh,trae,workbuddy")
    parser.add_argument("--all", action="store_true", help="安装到所有已安装的 agent")
    parser.add_argument("--dry-run", action="store_true", help="只显示将写入的路径")
    parser.add_argument("--yes", action="store_true", help="不再询问，直接安装")
    args = parser.parse_args()

    statuses = _print_status()
    if args.list:
        return 0

    if args.all:
        selected = [s.spec.id for s in statuses if s.installed]
    elif args.agents:
        selected = [item.strip() for item in args.agents.split(",") if item.strip()]
    else:
        selected = [s.spec.id for s in statuses if s.installed]

    if not selected:
        print("没有找到可安装的 agent。")
        return 1

    print("")
    print("将安装到：")
    by_id = {s.spec.id: s for s in statuses}
    for agent_id in selected:
        status = by_id.get(agent_id)
        if status is None:
            print(f"  - {agent_id}：未知 agent")
            continue
        print(f"  - {status.spec.name}：{status.spec.skill_dir / SKILL_NAME}"
              f"（{status.state_text}）")

    if not args.dry_run and not args.yes:
        try:
            input("\n回车确认安装，Ctrl+C 取消...")
        except KeyboardInterrupt:
            print("\n已取消。")
            return 130

    print("")
    results = install_skill(selected, dry_run=args.dry_run)
    for result in results:
        mark = "OK" if result["ok"] else "SKIP"
        print(f"[{mark}] {result['name']}：{result['message']}")

    if not args.dry_run:
        print("\n装完请重启对应的 agent，让它重新加载 skill。")
    return 0 if all(result["ok"] for result in results) else 2


if __name__ == "__main__":
    raise SystemExit(main())
