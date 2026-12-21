"""UI 层级解析：把 uiautomator dump 变成可查找的节点列表。"""

from __future__ import annotations

import re
from dataclasses import dataclass

import xml.etree.ElementTree as ET

_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")


@dataclass
class UiNode:
    text: str
    desc: str
    cls: str
    clickable: bool
    x1: int
    y1: int
    x2: int
    y2: int
    resource_id: str = ""
    checked: bool = False
    selected: bool = False

    @property
    def w(self) -> int:
        return self.x2 - self.x1

    @property
    def h(self) -> int:
        return self.y2 - self.y1

    @property
    def cx(self) -> int:
        return (self.x1 + self.x2) // 2

    @property
    def cy(self) -> int:
        return (self.y1 + self.y2) // 2


def parse_dump(raw: bytes | str) -> list[UiNode]:
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="replace")
    else:
        text = raw
    text = text.strip()
    start = text.find("<")
    if start < 0:
        return []
    text = text[start:]
    # adb 的 stdout 可能混入「UI hierchary dumped to」之类的尾巴，截断到根节点结束
    end = text.rfind("</hierarchy>")
    if end >= 0:
        text = text[:end + len("</hierarchy>")]
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return []

    nodes: list[UiNode] = []
    for node in root.iter("node"):
        match = _BOUNDS_RE.match(node.get("bounds", ""))
        if not match:
            continue
        x1, y1, x2, y2 = (int(v) for v in match.groups())
        nodes.append(
            UiNode(
                text=node.get("text", "") or "",
                desc=node.get("content-desc", "") or "",
                cls=node.get("class", "") or "",
                clickable=(node.get("clickable", "false") == "true"),
                x1=x1, y1=y1, x2=x2, y2=y2,
                resource_id=node.get("resource-id", "") or "",
                checked=(node.get("checked", "false") == "true"),
                selected=(node.get("selected", "false") == "true"),
            )
        )
    return nodes


def is_valid(nodes: list[UiNode], min_nodes: int = 5) -> bool:
    """页面切换瞬间会 dump 到全零布局：要求足够多的高节点且底边不重叠。"""
    tall = [n for n in nodes if n.h > 30]
    bottoms = {n.y2 for n in tall}
    return len(tall) >= min_nodes and len(bottoms) > 3


def find(nodes: list[UiNode], text: str, regex: bool = False,
         use_desc: bool = False, exact: bool = False) -> UiNode | None:
    if not text:
        return None
    for node in nodes:
        value = node.desc if use_desc else node.text
        if not value:
            continue
        if regex:
            if re.search(text, value):
                return node
        elif exact:
            if value.strip() == text:
                return node
        elif text in value:
            return node
    return None


def find_any(nodes: list[UiNode], texts: list[str], regex: bool = False,
             use_desc: bool = False) -> tuple[UiNode, str] | tuple[None, str]:
    for text in texts:
        hit = find(nodes, text, regex=regex, use_desc=use_desc)
        if hit:
            return hit, text
    return None, ""


def find_all(nodes: list[UiNode], regex: str) -> list[UiNode]:
    return [n for n in nodes if n.text and re.search(regex, n.text)]


def text_blob(nodes: list[UiNode]) -> str:
    parts: list[str] = []
    for node in nodes:
        if node.text:
            parts.append(node.text)
        if node.desc:
            parts.append(node.desc)
    return "\n".join(parts)


def scale_point(ratio_x: float, ratio_y: float, width: int, height: int) -> tuple[int, int]:
    return int(round(ratio_x * width)), int(round(ratio_y * height))
