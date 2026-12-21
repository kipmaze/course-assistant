"""文档答题：读取 Word / PDF 作业，批量提取题目并给出答案（不要求填回文档）。"""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

from ..ai.client import ModelError
from ..ai.prompts import SYSTEM_DOC_QUIZ, user_doc_quiz
from .context import Context
from .errors import TaskStopped

_CHUNK_CHARS = 5000
_CHUNK_OVERLAP = 200
_QUESTION_START = re.compile(
    r"(?m)^\s*(?:第\s*\d{1,3}\s*[题、.．:]|"
    r"[（(]\s*\d{1,3}\s*[）)]|"
    r"\d{1,3}\s*[、.．)）]|"
    r"[一二三四五六七八九十]{1,3}\s*[、.．])"
)


def extract_document_text(path: Path) -> str:
    """按扩展名提取文档文字；不支持的类型抛出带说明的 ValueError。"""
    suffix = path.suffix.lower()
    if suffix == ".docx":
        from docx import Document

        document = Document(str(path))
        parts = [paragraph.text for paragraph in document.paragraphs]
        for table in document.tables:
            for row in table.rows:
                parts.append(" | ".join(cell.text.strip() for cell in row.cells))
        return "\n".join(parts).strip()
    if suffix == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        pages = [(page.extract_text() or "") for page in reader.pages]
        return "\n".join(pages).strip()
    if suffix in (".txt", ".md"):
        for encoding in ("utf-8-sig", "utf-8", "gb18030"):
            try:
                return path.read_text(encoding=encoding).strip()
            except UnicodeDecodeError:
                continue
        return path.read_text(encoding="utf-8", errors="ignore").strip()
    if suffix == ".doc":
        raise ValueError("旧版 .doc 无法直接读取，请另存为 .docx 或 PDF 后再试")
    raise ValueError("只支持 .docx / .pdf / .txt / .md 文件")


def split_chunks(text: str, limit: int = _CHUNK_CHARS) -> list[str]:
    """按题号/段落切块，块之间留少量重叠，避免题目被截断。"""
    cleaned = re.sub(r"[ \t]+\n", "\n", text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if not cleaned:
        return []
    if len(cleaned) <= limit:
        return [cleaned]

    starts = [0]
    for match in _QUESTION_START.finditer(cleaned):
        if match.start() > starts[-1] + 80:
            starts.append(match.start())
    starts.append(len(cleaned))

    chunks: list[str] = []
    current = ""
    for index in range(len(starts) - 1):
        segment = cleaned[starts[index]:starts[index + 1]].strip()
        if not segment:
            continue
        while len(segment) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(segment[:limit])
            segment = segment[limit:]
        if len(current) + len(segment) + 2 > limit and current:
            chunks.append(current)
            current = segment
        else:
            current = f"{current}\n\n{segment}".strip() if current else segment
    if current:
        chunks.append(current)

    if _CHUNK_OVERLAP > 0 and len(chunks) > 1:
        overlapped = [chunks[0]]
        for chunk in chunks[1:]:
            tail = overlapped[-1][-_CHUNK_OVERLAP:]
            overlapped.append(f"{tail}\n{chunk}")
        chunks = overlapped
    return chunks


class DocQuizRunner:
    """后台线程：提取文档 → 分段调用模型 → 发布题目与答案。"""

    def __init__(self, ctx: Context):
        self.ctx = ctx
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._client = None
        self._task_id = 0
        self._state = "idle"
        self._answered = 0
        self._limit = 0
        self._path: Path | None = None
        self._seen: set[str] = set()

    # --- 对外接口 ---
    @property
    def busy(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def state(self) -> str:
        return self._state

    def start(self, path: str, limit: int = 0) -> None:
        if self.busy:
            return
        self._path = Path(path)
        self._limit = max(0, int(limit or 0))
        self._answered = 0
        self._seen = set()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    # --- 事件 ---
    def _log(self, text: str) -> None:
        self.ctx.logger.info(text)
        self.ctx.bus.publish("doc.log", text=text)

    def _set_state(self, state: str, message: str = "", **extra) -> None:
        self._state = state
        self.ctx.bus.publish("doc.state", state=state, message=message, **extra)

    # --- 主流程 ---
    def _run(self) -> None:
        path = self._path
        if path is None or not path.exists():
            self._set_state("error", "请选择一个存在的 Word / PDF 文件")
            self.ctx.bus.publish("doc.finished", task_id=0)
            return
        try:
            self._set_state("extracting", f"正在读取 {path.name}")
            text = extract_document_text(path)
            chunks = split_chunks(text)
            if not chunks:
                self._set_state("error", "文档里没有读到文字，可能是扫描版 PDF，请先转成可复制文字的文档")
                self.ctx.bus.publish("doc.finished", task_id=0)
                return
            self._log(f"已读取 {len(text)} 字，切成 {len(chunks)} 段开始作答")

            self._client = self.ctx.make_client()
            self._client.max_tokens = max(int(self._client.max_tokens), 4000)
            self._client.reset_usage()
            title = f"文档答题 · {path.name}"[:80]
            self._task_id = self.ctx.store.create_task("doc", title, "doc", self._limit)
            self._set_state("answering", f"共 {len(chunks)} 段，正在逐段识别题目")

            seen: set[str] = set()
            for part, chunk in enumerate(chunks, 1):
                if self._stop.is_set():
                    raise TaskStopped("用户停止")
                if self._limit and self._answered >= self._limit:
                    self._log(f"已给出 {self._answered} 题答案，达到本次上限")
                    break
                self._set_state("answering",
                                f"正在识别第 {part}/{len(chunks)} 段", part=part,
                                parts=len(chunks))
                started = time.time()
                data = self._client.ask_json(
                    SYSTEM_DOC_QUIZ, user_doc_quiz(part, len(chunks), chunk)
                )
                elapsed = int((time.time() - started) * 1000)
                questions = data.get("questions")
                if not isinstance(questions, list):
                    questions = [data] if data.get("stem") else []
                for item in questions:
                    if self._stop.is_set():
                        raise TaskStopped("用户停止")
                    if self._limit and self._answered >= self._limit:
                        break
                    self._emit_question(item, elapsed)
                self._log(f"第 {part}/{len(chunks)} 段完成，累计 {self._answered} 题")

            if self._stop.is_set():
                raise TaskStopped("用户停止")
            status = "done" if not self._limit or self._answered < self._limit else "aborted"
            note = f"共给出 {self._answered} 题答案"
            self.ctx.store.finish_task(self._task_id, status, note)
            self._set_state("done", note)
        except TaskStopped as exc:
            self._log(f"任务停止：{exc}")
            self._set_state("stopped", str(exc))
            self.ctx.store.finish_task(self._task_id, "aborted", str(exc))
        except (ModelError, ValueError, OSError, RuntimeError) as exc:
            self._log(f"文档答题失败：{exc}")
            self._set_state("error", str(exc))
            self.ctx.store.finish_task(self._task_id, "failed", str(exc))
        except Exception as exc:  # noqa: BLE001 - 兜底，避免线程静默退出
            self.ctx.logger.exception("文档答题异常")
            self._set_state("error", f"未预期异常：{exc}")
            self.ctx.store.finish_task(self._task_id, "failed", f"未预期异常：{exc}")
        finally:
            self._flush_usage()
            self.ctx.bus.publish("doc.finished", task_id=self._task_id)
            self._stop.clear()

    def _emit_question(self, item: dict, elapsed: int) -> None:
        if not isinstance(item, dict):
            return
        stem = str(item.get("stem", "")).strip()
        if not stem:
            return
        key = re.sub(r"[\s。，、；：！？,.!?;:~～\-—_（）()【】\[\]\"'“”‘’]+", "", stem)[:30]
        if key and key in self._seen:
            return
        if key:
            self._seen.add(key)
        qtype = str(item.get("type", "")).strip().lower()
        if qtype not in ("single", "multiple", "judge", "blank", "short", "unsupported"):
            qtype = "unsupported"
        options = item.get("options")
        options = [str(option) for option in options] if isinstance(options, list) else []
        answer = item.get("answer", "")
        if isinstance(answer, list):
            answer = "、".join(str(part) for part in answer)
        answer = str(answer).strip()
        try:
            confidence = float(item.get("confidence") or 0)
        except (TypeError, ValueError):
            confidence = 0.0
        explanation = str(item.get("explanation", "")).strip()

        self._answered += 1
        self.ctx.store.add_question(
            self._task_id, self._answered, 0, qtype, stem,
            json.dumps(options, ensure_ascii=False), answer, explanation,
            confidence, "answered", elapsed,
        )
        self.ctx.bus.publish(
            "doc.question",
            index=self._answered, total=0, qtype=qtype, stem=stem,
            options=options, answer=answer, explanation=explanation,
            confidence=confidence,
        )
        self.ctx.bus.publish("doc.progress", index=self._answered,
                             answered=self._answered)

    def _flush_usage(self) -> None:
        if not self._task_id or self._client is None:
            return
        prompt = self._client.prompt_tokens
        completion = self._client.completion_tokens
        price_in = float(self.ctx.cfg.get("model.pricing.input_per_m", 0) or 0)
        price_out = float(self.ctx.cfg.get("model.pricing.output_per_m", 0) or 0)
        from ..ai.pricing import resolve_cost

        cost = resolve_cost(self._client.model, prompt, completion,
                            self._client.cost, price_in, price_out)
        self.ctx.store.set_usage(self._task_id, prompt, completion,
                                 prompt + completion, cost, self._client.model)
        self.ctx.bus.publish("usage", task_id=self._task_id, prompt=prompt,
                             completion=completion, total=prompt + completion,
                             cost=cost)
