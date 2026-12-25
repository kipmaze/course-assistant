"""判断题选项解析与定位。

兼容三类界面：
1. 选项文字是 对 / 错、正确 / 错误、√ / ×；
2. 选项带字母标号，如「A 正确」「B. 错误」「A、对」；
3. 界面树只暴露字母节点 A / B（内容在图片里），按 A=正确、B=错误 兜底。

模型返回的答案同样兼容「正确/错误」和「A/B」。
"""

from __future__ import annotations

import re

TRUE_WORDS = ("正确", "对", "是", "√", "真")
FALSE_WORDS = ("错误", "错", "否", "×", "假")
_NEG_WORDS = ("不正确", "不对", "非")
_LABEL_RE = re.compile(r"^\s*([A-Ha-h])\s*(?:[.、．:：)）]\s*|\s*)(.*)$", re.S)
_PUNCT_RE = re.compile(r"[\s。，、；：！？,.!?;:~～\-—_（）()【】\[\]\"'“”‘’]+")


def _clean(text: str) -> str:
    return _PUNCT_RE.sub("", text or "")


def _word_truth(text: str, true_words, false_words) -> bool | None:
    if not text:
        return None
    if text in _NEG_WORDS or any(text.startswith(word) for word in _NEG_WORDS):
        return False
    has_true = any(word in text for word in true_words)
    has_false = any(word in text for word in false_words)
    if has_false and not has_true:
        return False
    if has_true and not has_false:
        return True
    if any(text.startswith(word) for word in false_words):
        return False
    if any(text.startswith(word) for word in true_words):
        return True
    return None


def resolve_truth(answer: str, true_words=TRUE_WORDS, false_words=FALSE_WORDS) -> bool | None:
    """把模型答案解析成 True（正确）/ False（错误）/ None（无法判断）。"""
    raw = str(answer or "").strip()
    if not raw:
        return None
    core = _clean(raw)
    upper = core.upper()
    if upper in ("T", "TRUE", "YES", "Y", "F", "FALSE", "NO", "N"):
        return upper in ("T", "TRUE", "YES", "Y")
    direct = _word_truth(core, true_words, false_words)
    if direct is not None:
        return direct
    match = _LABEL_RE.match(raw)
    if match:
        letter, rest = match.group(1).upper(), match.group(2).strip()
        rest_truth = _word_truth(_clean(rest), true_words, false_words)
        if rest_truth is not None:
            return rest_truth
        if letter == "A":
            return True
        if letter == "B":
            return False
    return None


def find_judge_option(nodes, want_true: bool, true_words=TRUE_WORDS, false_words=FALSE_WORDS,
                      get_text=None, min_h: int = 30):
    """在界面树里找到「正确」或「错误」对应的可点节点。"""
    words = tuple(true_words if want_true else false_words)
    get = get_text or (lambda node: (node.text or "").strip())

    entries = []
    for node in nodes:
        raw = (get(node) or "").strip()
        if not raw or node.h < min_h:
            continue
        entries.append((node, raw, _clean(raw)))

    # 1) 纯文字选项：对 / 错 / 正确 / 错误 / √ / ×
    for node, _raw, core in entries:
        if core in words:
            return node
    # 2) 以选项文字开头，如「正确选项」
    for node, _raw, core in entries:
        if any(core.startswith(word) and len(core) <= 6 for word in words):
            return node
    # 3) 带字母标号的选项：A 正确 / A. 对 / A对 / B、错误
    for node, raw, _core in entries:
        match = _LABEL_RE.match(raw)
        if not match:
            continue
        rest = _clean(match.group(2))
        if rest and any(rest == word or rest.startswith(word) for word in words):
            return node
    # 4) 界面树只有字母节点（选项内容在图片里）：A=正确，B=错误
    want_letter = "A" if want_true else "B"
    for node, _raw, core in entries:
        if core.upper() == want_letter and node.w <= 200:
            return node
    return None
