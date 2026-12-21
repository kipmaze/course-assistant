"""知到（智慧树）问答流水线。

边界：
1. 只发布问答，不做任何提交类动作；发布默认一次授权批量执行，可选择逐条确认。
2. 发布前必须经过预览，可编辑、可删除；敏感词命中不发布。
3. 三道校验：输入框非空、屏蔽弹窗、发布后到「我参与的」逐条核对。
4. 回答一律以当前列表里可见的标题为目标，不凭空编标题。
"""

from __future__ import annotations

import random
import re
import threading
import time
from dataclasses import dataclass

from ..ai.client import ChatClient, ModelError
from ..ai.pricing import resolve_cost
from ..ai.prompts import (
    SYSTEM_ZHIDAO_ANSWER,
    SYSTEM_ZHIDAO_COURSE,
    SYSTEM_ZHIDAO_QUESTION,
    user_zhidao_answers,
    user_zhidao_questions,
)
from ..device.adb import Adb, AdbError
from ..device.ime import ImeManager
from ..device.ui import UiNode, find, text_blob
from ..vision.screen import Screen
from .context import Context
from .errors import TaskStopped

MODES = {"question": "仅提问", "answer": "仅回答", "both": "提问+回答"}

_TIME_RE = re.compile(
    r"^(\d+\s*(秒|分钟|小时|天|周|月)前|\d{1,2}[-/.]\d{1,2}([-/.]\d{2,4})?|"
    r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d+)$"
)
_META_RE = re.compile(r"^(回答|浏览|点赞|评论|分享|关注|粉丝)\s*\d+")
_ORG_RE = re.compile(r"^[\u4e00-\u9fff]{2,15}(大学|学院|学校|中学|小学|教育局|有限公司)$")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


@dataclass
class ZdItem:
    uid: int
    kind: str  # question / answer
    title: str
    content: str
    status: str = "pending"
    note: str = ""

    def as_dict(self) -> dict:
        return {"uid": self.uid, "kind": self.kind, "title": self.title,
                "content": self.content, "status": self.status, "note": self.note}

    @classmethod
    def from_dict(cls, data: dict) -> "ZdItem":
        return cls(
            uid=int(data.get("uid") or 0),
            kind=str(data.get("kind") or "question"),
            title=str(data.get("title") or ""),
            content=str(data.get("content") or ""),
            status=str(data.get("status") or "pending"),
            note=str(data.get("note") or ""),
        )


class ZhidaoRunner:
    def __init__(self, ctx: Context):
        self.ctx = ctx
        self.profile = ctx.cfg.app_profile("zhidao")
        self.app_cfg = self.profile.get("app", {})
        self.package = self.app_cfg.get("package", "com.able.wisdomtree")
        self.anchors = self.profile.get("anchors", {})
        self.points = self.profile.get("points", {})
        self.popups = self.profile.get("popups", [])
        self.list_cfg = self.profile.get("list", {})
        self.timing = self.profile.get("timing", {})
        self.verify_cfg = self.profile.get("verify", {})
        self.sensitive = [w for w in self.profile.get("sensitive_words", []) if w]

        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._approve = threading.Event()
        self._approve_value = True
        self._adb: Adb | None = None
        self._screen: Screen | None = None
        self._ime: ImeManager | None = None
        self._client: ChatClient | None = None
        self._task_id = 0
        self._preview_task_id = 0
        self._state = "idle"
        self._course = ""
        self._topic = ""
        self._items: list[ZdItem] = []
        self._nav_tried = False

    # --- 对外接口 ---
    @property
    def state(self) -> str:
        return self._state

    @property
    def busy(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def identify_course(self) -> None:
        self._start(self._identify_run)

    def start_generate(self, mode: str, course: str, q_count: int, a_count: int) -> None:
        self._start(lambda: self._generate_run(mode, course, q_count, a_count))

    def start_publish(self, items: list[dict], confirm_each: bool) -> None:
        self._start(lambda: self._publish_run(items, confirm_each))

    def start_auto(self, mode: str, course: str, q_count: int, a_count: int,
                   confirm_each: bool = False) -> None:
        """一键全自动：识别课程 → 生成内容 → 自动发布 → 自动核对。"""
        self._start(lambda: self._auto_run(mode, course, q_count, a_count, confirm_each))

    def approve(self, value: bool) -> None:
        self._approve_value = bool(value)
        self._approve.set()

    def stop(self) -> None:
        self._stop.set()
        self._approve.set()

    def _start(self, target) -> None:
        if self.busy:
            return
        self._stop.clear()
        self._approve.clear()
        self._nav_tried = False
        self._thread = threading.Thread(target=self._guard(target), daemon=True)
        self._thread.start()

    # --- 基础设施 ---
    def _log(self, text: str) -> None:
        self.ctx.logger.info(text)
        self.ctx.bus.publish("log", text=text)

    def _set_state(self, state: str, message: str = "", **extra) -> None:
        self._state = state
        self.ctx.bus.publish("zhidao.state", state=state, message=message, **extra)

    def _guard(self, target):
        def wrapper() -> None:
            try:
                target()
            except TaskStopped as exc:
                self._log(f"任务停止：{exc}")
                self._set_state("stopped", str(exc))
            except (AdbError, ModelError, RuntimeError) as exc:
                self._log(f"任务失败：{exc}")
                self._set_state("error", str(exc))
            except Exception as exc:  # noqa: BLE001 - 兜底，避免线程静默退出
                self.ctx.logger.exception("知到任务异常")
                self._set_state("error", f"未预期异常：{exc}")
            finally:
                if self._ime:
                    self._ime.restore()
                self.ctx.bus.publish("zhidao.finished", task_id=self._task_id)
                self._stop.clear()
        return wrapper

    def _ensure_device(self) -> None:
        self._adb = self.ctx.ensure_adb()
        if not self._screen:
            self._screen = Screen(self._adb, self.ctx.cfg)
        if not self._client:
            self._client = self.ctx.make_client()
            self._client.max_tokens = max(int(self._client.max_tokens), 2000)

    def _ensure_foreground(self) -> None:
        self._adb.wake()
        pkg, _ = self._adb.foreground()
        if pkg != self.package:
            self._log("知到不在前台，正在启动")
            self._adb.launch(self.package)
            time.sleep(4.5)

    def _flush_usage(self) -> None:
        if not self._task_id or not self._client:
            return
        prompt = self._client.prompt_tokens
        completion = self._client.completion_tokens
        price_in = float(self.ctx.cfg.get("model.pricing.input_per_m", 0) or 0)
        price_out = float(self.ctx.cfg.get("model.pricing.output_per_m", 0) or 0)
        cost = resolve_cost(self._client.model, prompt, completion,
                            self._client.cost, price_in, price_out)
        self.ctx.store.set_usage(self._task_id, prompt, completion, prompt + completion,
                                 cost, self._client.model)
        self.ctx.bus.publish("usage", task_id=self._task_id, prompt=prompt,
                             completion=completion, total=prompt + completion, cost=cost)

    def _new_task(self, title: str, mode: str, target: int) -> None:
        self._task_id = self.ctx.store.create_task("zhidao", title, mode, target)
        if self._client:
            self._client.reset_usage()

    # --- 识屏确认课程 ---
    def _identify_run(self) -> None:
        self._set_state("identifying", "正在识屏确认课程")
        self._ensure_device()
        self._ensure_foreground()
        nodes = self._adb.dump_nodes(retry=2)
        self._handle_popups(nodes)
        shot = self._screen.capture("zhidao-course")
        self._new_task("知到-识屏识别课程", "identify", 0)
        try:
            data = self._client.ask_json(
                SYSTEM_ZHIDAO_COURSE, "请识别当前课程并只返回 JSON。", shot.png,
                text_context=text_blob(nodes),
            )
            course = str(data.get("course", "")).strip()
            topic = str(data.get("topic", "")).strip()
            confidence = float(data.get("confidence") or 0)
            if not course or confidence < 0.4:
                raise RuntimeError("没有识别出课程名。请在手机上打开课程问答页，或手动填写课程名")
            self._course = course
            self._topic = topic
            self.ctx.bus.publish("zhidao.course", course=course,
                                 course_topic=topic, confidence=confidence)
            self._log(f"识别到课程：{course}（置信度 {confidence:.2f}）")
            self._set_state("idle", f"已识别课程：{course}")
            self.ctx.store.finish_task(self._task_id, "done", course)
        except Exception:
            if self._task_id:
                self.ctx.store.finish_task(self._task_id, "failed", "识屏失败")
            raise
        finally:
            self._flush_usage()

    # --- 一键全自动 ---
    def _auto_run(self, mode: str, course: str, q_count: int, a_count: int,
                  confirm_each: bool) -> None:
        mode = mode if mode in MODES else "question"
        q_count = max(0, int(q_count or 0)) if mode in ("question", "both") else 0
        a_count = max(0, int(a_count or 0)) if mode in ("answer", "both") else 0
        if q_count + a_count <= 0:
            raise RuntimeError("请把要生成的条数设为大于 0")

        self._set_state("running", "一键全自动：正在准备")
        self._ensure_device()
        self._ensure_foreground()

        # 回答必须逐条看「最新」：先取最新一题，答完再看最新；没有新题再取下面一题。
        if mode == "answer":
            self._answer_latest_loop(course, a_count)
            return
        if mode == "both" and a_count > 0:
            if q_count > 0:
                self._new_task(f"知到-仅提问-{course or '待识别'}", "question", q_count)
                self._set_state("generating", "第一步：生成提问")
                try:
                    q_items = self._generate_items("question", course, q_count, 0)
                except Exception:
                    if self._task_id:
                        self.ctx.store.finish_task(self._task_id, "failed",
                                                   "自动生成提问失败")
                    raise
                self._items = q_items
                self._preview_task_id = self._task_id
                self._set_state("publishing", f"第二步：发布 {len(q_items)} 条提问")
                self._publish_run([item.as_dict() for item in q_items], confirm_each)
            self._answer_latest_loop(course, a_count)
            return

        self._new_task(f"知到-全自动-{course or '待识别'}", mode, q_count + a_count)
        self._set_state("generating", "第一步：识别课程并生成内容")
        try:
            items = self._generate_items(mode, course, q_count, a_count)
        except Exception:
            if self._task_id:
                self.ctx.store.finish_task(self._task_id, "failed", "自动生成失败")
            raise
        finally:
            self._flush_usage()

        self._items = items
        self._preview_task_id = self._task_id
        self._set_state("publishing", f"第二步：自动发布 {len(items)} 条")
        self._publish_run([item.as_dict() for item in items], confirm_each)

    # --- 生成预览 ---
    def _generate_items(self, mode: str, course: str, q_count: int,
                        a_count: int) -> list[ZdItem]:
        """生成内容并发出预览事件；任务生命周期由调用方负责。"""
        course, topic = self._resolve_course(course)
        if mode in ("question", "both") and not course:
            raise RuntimeError("仅提问需要先识别或填写课程名，避免问错课程")
        self.ctx.store.update_task(
            self._task_id, title=f"知到-{MODES[mode]}-{course or '未指定课程'}"
        )
        self._set_state("waiting_page",
                        "请在手机上进入课程问答列表（能看到 热门/最新），程序会自动继续")
        nodes = self._ensure_qa_list(course)
        items: list[ZdItem] = []
        if q_count:
            items.extend(self._generate_questions(course, topic, q_count))
        if a_count:
            # 回答改为逐条：预览只生成当前最新 1 条，避免标题被新题顶下去
            blocked = self._known_titles() | {item.title for item in items}
            titles = self._titles_from(nodes, blocked,
                                       self._course_keywords(course))
            if not titles:
                titles = self._titles_from(nodes, blocked, None)
            if not titles and not items:
                raise RuntimeError("列表里没有找到可回答的问题，请确认已进入课程问答列表")
            if titles:
                items.extend(self._generate_answers(course, [titles[0]]))
                if a_count > 1:
                    self._log("回答已改为逐条：本次预览只生成最新 1 条，"
                              "发布后可再次生成")
            else:
                self._log("没有找到新的可回答标题，回答部分跳过")

        if not items:
            raise RuntimeError("模型没有生成可用内容，请重试或人工填写")

        for index, item in enumerate(items, start=1):
            item.uid = index
            self._mark_sensitive(item)

        self.ctx.bus.publish("zhidao.generated", items=[item.as_dict() for item in items])
        self._log(f"内容已生成：提问 {self._count(items, 'question')} 条，"
                  f"回答 {self._count(items, 'answer')} 条")
        return items

    def _generate_run(self, mode: str, course: str, q_count: int, a_count: int) -> None:
        mode = mode if mode in MODES else "question"
        q_count = max(0, int(q_count or 0)) if mode in ("question", "both") else 0
        a_count = max(0, int(a_count or 0)) if mode in ("answer", "both") else 0
        if q_count + a_count <= 0:
            raise RuntimeError("请把要生成的条数设为大于 0")

        self._set_state("generating", "正在识屏并生成预览")
        self._ensure_device()
        self._ensure_foreground()
        self._new_task(f"知到-{MODES[mode]}-{course or '待识别'}", mode,
                       q_count + a_count)
        try:
            items = self._generate_items(mode, course, q_count, a_count)
            self._items = items
            self._preview_task_id = self._task_id
            self._set_state("preview", "预览已生成，可编辑、删除后点「开始发布」")
            self.ctx.store.finish_task(self._task_id, "preview", "已生成预览，等待发布")
        except Exception:
            if self._task_id:
                self.ctx.store.finish_task(self._task_id, "failed", "生成预览失败")
            raise
        finally:
            self._flush_usage()

    def _resolve_course(self, course: str) -> tuple[str, str]:
        course = (course or "").strip()
        if course:
            # 记住课程名，发布阶段 _ensure_qa_list 才能自动回到对应问答列表
            self._course = course
            return course, self._topic
        if self._course:
            return self._course, self._topic
        shot = self._screen.capture("zhidao-course")
        data = self._client.ask_json(
            SYSTEM_ZHIDAO_COURSE, "请识别当前课程并只返回 JSON。", shot.png
        )
        self._course = str(data.get("course", "")).strip()
        self._topic = str(data.get("topic", "")).strip()
        confidence = float(data.get("confidence") or 0)
        if self._course:
            self.ctx.bus.publish("zhidao.course", course=self._course,
                                 course_topic=self._topic, confidence=confidence)
            self._log(f"识屏识别到课程：{self._course}（置信度 {confidence:.2f}）")
        return self._course, self._topic

    @staticmethod
    def _count(items: list[ZdItem], kind: str) -> int:
        return sum(1 for item in items if item.kind == kind)

    def _known_titles(self) -> set[str]:
        return (self.ctx.store.post_titles("zhidao_question")
                | self.ctx.store.post_titles("zhidao_answer"))

    def _generate_questions(self, course: str, topic: str, count: int) -> list[ZdItem]:
        chunk = 6
        out: list[ZdItem] = []
        seen = set(self.ctx.store.post_titles("zhidao_question"))
        attempts = 0
        while len(out) < count and attempts < 6:
            need = min(chunk, count - len(out))
            data = self._client.ask_json(
                SYSTEM_ZHIDAO_QUESTION,
                user_zhidao_questions(course, topic, need, sorted(seen)),
            )
            items = data.get("items") if isinstance(data, dict) else None
            added = 0
            for raw in items or []:
                if not isinstance(raw, dict):
                    continue
                title = self._one_line(str(raw.get("title", "")))
                content = self._one_line(str(raw.get("content", "")))
                if not content or len(content) < 10:
                    continue
                if not title:
                    title = content[:20]
                if not title.endswith(("？", "?")):
                    title += "？"
                core = title.rstrip("？?")
                if core and core not in content:
                    content = f"{title} {content}"
                if title in seen:
                    continue
                seen.add(title)
                out.append(ZdItem(0, "question", title, content))
                added += 1
                if len(out) >= count:
                    break
            attempts = 0 if added else attempts + 1
            if not added:
                self._log("模型这一批没有给出新提问，继续补充")
        if len(out) < count:
            self._log(f"提问只生成了 {len(out)}/{count} 条，缺少的部分请重试生成或手动添加")
        return out

    def _generate_answers(self, course: str, titles: list[str]) -> list[ZdItem]:
        pending = list(dict.fromkeys(titles))
        results: dict[str, str] = {}
        for _ in range(4):
            if not pending:
                break
            chunk = pending[:6]
            data = self._client.ask_json(SYSTEM_ZHIDAO_ANSWER,
                                         user_zhidao_answers(course, chunk))
            items = data.get("items") if isinstance(data, dict) else None
            for raw in items or []:
                if not isinstance(raw, dict):
                    continue
                title = self._one_line(str(raw.get("title", "")))
                content = self._one_line(str(raw.get("content", "")))
                if not content or len(content) < 10:
                    continue
                match = self._match_title(title, chunk)
                if match and match not in results:
                    results[match] = content
            pending = [title for title in pending if title not in results]
            if pending:
                self._log(f"还有 {len(pending)} 条回答没生成，补一次")

        out: list[ZdItem] = []
        for title in titles:
            content = results.get(title)
            if content:
                out.append(ZdItem(0, "answer", title, content))
        if len(out) < len(titles):
            self._log(f"回答只生成了 {len(out)}/{len(titles)} 条，其余可手动补")
        return out

    @staticmethod
    def _match_title(candidate: str, titles: list[str]) -> str:
        if candidate in titles:
            return candidate
        norm = re.sub(r"\s+", "", candidate)
        for title in titles:
            if re.sub(r"\s+", "", title) == norm:
                return title
        return ""

    @staticmethod
    def _one_line(text: str) -> str:
        return re.sub(r"\s+", " ", (text or "").replace("\n", " ")).strip()

    def _mark_sensitive(self, item: ZdItem) -> None:
        word = self.sensitive_hit(item.content)
        if word:
            item.status = "sensitive"
            item.note = f"含敏感词：{word}"

    def sensitive_hit(self, text: str) -> str:
        for word in self.sensitive:
            if word and word in (text or ""):
                return word
        return ""

    # --- 标题采集 ---
    def _collect_titles(self, nodes: list[UiNode], exclude: set[str],
                        exclude_more: set[str], need: int,
                        keywords: set[str] | None = None) -> list[str]:
        blocked = set(exclude) | set(exclude_more)
        titles = self._titles_from(nodes, blocked, keywords)
        rounds = max(4, int(self.list_cfg.get("scroll_rounds", 4) or 4))
        no_more = self.anchors.get("no_more", "没有更多了")
        for _ in range(rounds):
            if len(titles) >= need:
                break
            if no_more in text_blob(nodes):
                break
            width, height = self._adb.window_size()
            self._adb.swipe(width // 2, int(height * 0.78), width // 2, int(height * 0.42), 500)
            time.sleep(1.8)
            nodes = self._adb.dump_nodes(retry=2)
            if self._handle_popups(nodes):
                continue
            for title in self._titles_from(nodes, blocked | set(titles), keywords):
                titles.append(title)
        return titles[:need]

    @staticmethod
    def _course_keywords(course: str) -> set[str]:
        """从课程名提取主题词，避免回答到别的课程或无关帖子。"""
        core = re.sub(r"(理论课|课程|课)$", "", (course or "").strip())
        parts = [part for part in re.split(r"[、，,\s与和及/]+", core) if len(part) >= 2]
        words: set[str] = set()
        for part in parts:
            words.add(part)
            if len(part) >= 4:
                words.add(part[:2])
        return words

    def _titles_from(self, nodes: list[UiNode], blocked: set[str],
                     keywords: set[str] | None = None) -> list[str]:
        exclude = set(self.anchors.get("list_exclude", []))
        bad_words = self.anchors.get("list_exclude_contains", [])
        min_len = int(self.list_cfg.get("min_title_len", 8))
        max_len = int(self.list_cfg.get("max_title_len", 100))
        max_titles = int(self.list_cfg.get("max_titles", 24))
        found: list[str] = []
        for node in sorted(nodes, key=lambda n: n.y1):
            text = (node.text or "").strip()
            if not text or node.h < 25:
                continue
            if text in exclude or text in blocked:
                continue
            if any(word and word in text for word in bad_words):
                continue
            if len(text) < min_len or len(text) > max_len:
                continue
            if _TIME_RE.match(text) or _META_RE.match(text) or _ORG_RE.match(text):
                continue
            if len(_CJK_RE.findall(text)) < 4:
                continue
            if keywords and not any(word in text for word in keywords):
                continue
            if text not in found:
                found.append(text)
            if len(found) >= max_titles:
                break
        return found

    # --- 页面与弹窗 ---
    def _qa_list(self, nodes: list[UiNode]) -> bool:
        blob = text_blob(nodes)
        hot = self.anchors.get("tab_hot", "热门")
        latest = self.anchors.get("tab_latest", "最新")
        return hot in blob and latest in blob

    def _point(self, name: str) -> tuple[int, int] | None:
        ratio = self.points.get(name)
        if not ratio:
            return None
        width, height = self._adb.window_size()
        return int(round(float(ratio[0]) * width)), int(round(float(ratio[1]) * height))

    def _tap_point(self, name: str) -> bool:
        point = self._point(name)
        if not point:
            self._log(f"配置里缺少坐标：{name}")
            return False
        self._adb.tap(*point)
        return True

    def _handle_popups(self, nodes: list[UiNode]) -> bool:
        blob = text_blob(nodes)
        for rule in self.popups:
            match = rule.get("match", "")
            if not match or match not in blob:
                continue
            action = rule.get("action", "point")
            handled = False
            if action in ("text", "text_or_point"):
                node = find(nodes, rule.get("text", match), exact=True)
                if node:
                    self._adb.tap(node.cx, node.cy)
                    handled = True
            if not handled and action in ("point", "text_or_point"):
                handled = self._tap_point(rule.get("target", ""))
            if handled:
                self._log(f"已处理弹窗：{match}")
                time.sleep(1.2)
                return True
        return False

    def _ensure_qa_list(self, course: str,
                        prefer_latest: bool = True) -> list[UiNode]:
        wait_min = float(self.timing.get("page_wait_min", 10))
        poll = float(self.timing.get("page_poll_s", 1.5))
        deadline = time.time() + wait_min * 60
        announced = False
        switched = False
        while time.time() < deadline:
            if self._stop.is_set():
                raise TaskStopped("用户停止")
            nodes = self._adb.dump_nodes(retry=2)
            if self._handle_popups(nodes):
                continue
            if self._qa_list(nodes):
                # 回答必须用「最新」：热门里的问题大多已经答过，详情页不会出现回答入口。
                if prefer_latest and not switched:
                    latest = find(nodes, self.anchors.get("tab_latest", "最新"))
                    if latest:
                        self._adb.tap(latest.cx, latest.cy)
                        time.sleep(2.2)
                        switched = True
                        continue
                return nodes
            if course and not self._nav_tried:
                self._nav_tried = True
                if self._navigate_course(course):
                    continue
            if not announced:
                self._set_state("waiting_page",
                                "请在手机上进入课程问答列表（能看到 热门/最新），或填写课程名让程序自动进入")
                announced = True
            time.sleep(poll)
        raise TaskStopped("等待课程问答列表超时，请确认已打开课程问答页")

    def _navigate_course(self, course: str) -> bool:
        self._log(f"尝试自动进入课程：{course}")
        home = self._ensure_home()
        if not home:
            self._log("没有回到「我的课程」首页，自动导航放弃")
            return False
        width, height = self._adb.window_size()
        card = None
        for _ in range(3):
            nodes = self._adb.dump_nodes(retry=2)
            if self._handle_popups(nodes):
                continue
            card = find(nodes, course)
            if card:
                break
            self._adb.swipe(width // 2, int(height * 0.78), width // 2, int(height * 0.48), 500)
            time.sleep(1.8)
        if not card:
            self._log("首页没有找到课程卡片，自动导航放弃")
            return False
        self._adb.tap(card.cx, card.cy)
        time.sleep(3.5)
        for _ in range(3):
            nodes = self._adb.dump_nodes(retry=2)
            if not self._handle_popups(nodes):
                break
            time.sleep(1.3)
        nodes = self._adb.dump_nodes(retry=2)
        target = self.anchors.get("qa_entry", "问答")
        candidates = [n for n in nodes if (n.text or "").strip() == target]
        if not candidates:
            self._log("课程页没有找到「问答」入口")
            return False
        low = [n for n in candidates if n.cy > height * 0.6]
        node = max(low or candidates, key=lambda n: n.cy)
        self._adb.tap(node.cx, node.cy)
        time.sleep(3.5)
        for _ in range(3):
            nodes = self._adb.dump_nodes(retry=2)
            if not self._handle_popups(nodes):
                break
            time.sleep(1.5)
        return self._qa_list(nodes)

    def _ensure_home(self) -> list[UiNode] | None:
        hints = [self.anchors.get("home_hint", "我的课程"), "本学期课程"]
        for _ in range(8):
            pkg, _ = self._adb.foreground()
            if pkg != self.package:
                # 已经离开知到就不要再按返回，避免把用户其它 App 也退掉
                self._log("知到不在前台，重新启动而不是继续返回")
                self._adb.launch(self.package)
                time.sleep(4.5)
                continue
            nodes = self._adb.dump_nodes(retry=2)
            if self._handle_popups(nodes):
                continue
            if any(find(nodes, hint) for hint in hints):
                return nodes
            # 已经在「学习」首页，只是列表被滑下去了：往上滑回顶部，不要按返回退出 App
            if find(nodes, "对话") and find(nodes, "我的"):
                width, height = self._adb.window_size()
                self._adb.swipe(width // 2, int(height * 0.35), width // 2,
                                int(height * 0.82), 450)
                time.sleep(1.5)
                continue
            self._adb.back()
            time.sleep(1.5)
        self._adb.launch(self.package)
        time.sleep(4.5)
        self._tap_point("study_tab")
        for _ in range(6):
            time.sleep(1.8)
            nodes = self._adb.dump_nodes(retry=2)
            if any(find(nodes, hint) for hint in hints):
                return nodes
        return None

    def _back_to_list(self) -> None:
        for _ in range(2):
            if self._qa_list(self._adb.dump_nodes(retry=1)):
                return
            self._adb.back()
            time.sleep(float(self.timing.get("after_back_ms", 1800)) / 1000)

    # --- 发布 ---
    def _publish_run(self, raw_items: list[dict], confirm_each: bool) -> None:
        items = [ZdItem.from_dict(raw) for raw in raw_items]
        runnable = [item for item in items if item.status == "pending"]
        # 先回答后提问：回答针对的是发布前列表里已经存在的问题，避免被新提问顶到下面
        runnable.sort(key=lambda item: 0 if item.kind == "answer" else 1)
        skipped_sensitive = [item for item in items if item.status == "sensitive"]
        if skipped_sensitive:
            self._log(f"有 {len(skipped_sensitive)} 条命中敏感词，不会发布；请编辑后再试")
        if not runnable:
            raise RuntimeError("没有可发布的条目。敏感词条目需要先改写")

        self._set_state("publishing", "正在准备发布")
        self._ensure_device()
        self._ensure_ime()
        self._ensure_foreground()
        if self._preview_task_id and self.ctx.store.get_task(self._preview_task_id):
            self._task_id = self._preview_task_id
            self.ctx.store.update_task(self._task_id, status="running",
                                       target_count=len(runnable))
        else:
            self._new_task("知到-人工预览发布", "custom", len(runnable))
            self._preview_task_id = self._task_id
        self._items = items

        posted: list[ZdItem] = []
        blocked = 0
        failed = 0
        try:
            self._ensure_qa_list(self._course)
            for index, item in enumerate(runnable, start=1):
                if self._stop.is_set():
                    raise TaskStopped("用户停止")
                if confirm_each:
                    self.ctx.bus.publish("zhidao.confirm_item", index=index,
                                         total=len(runnable), item=item.as_dict())
                    self._approve.clear()
                    while not self._approve.wait(timeout=0.5):
                        if self._stop.is_set():
                            raise TaskStopped("用户停止")
                    if not self._approve_value:
                        item.status = "skipped"
                        item.note = "用户跳过"
                        self._emit_item(index, len(runnable), item)
                        continue

                self._set_state("publishing",
                                f"正在发布第 {index}/{len(runnable)} 条：{item.title[:18]}",
                                index=index, total=len(runnable))
                t_item = time.time()
                try:
                    if item.kind == "question":
                        result = self._publish_question(item)
                    else:
                        result = self._publish_answer(item)
                except AdbError as exc:
                    item.status = "failed"
                    item.note = str(exc)[:120]
                    self._log(f"第 {index} 条发布异常：{exc}")
                    self.ctx.store.add_post(f"zhidao_{item.kind}", item.title,
                                            item.content, item.status)
                    failed += 1
                    self._emit_item(index, len(runnable), item)
                    if failed >= 5:
                        raise RuntimeError("累计发布失败 5 条，已停止，请检查设备和页面")
                    continue

                item.status = result
                if result == "POSTED":
                    item.note = "已发布"
                    posted.append(item)
                elif result == "BLOCKED":
                    item.note = "被平台屏蔽，未计数"
                    blocked += 1
                elif result == "EMPTY":
                    item.note = "输入框为空，已跳过"
                    failed += 1
                elif result in ("NOTFOUND", "NOBTN"):
                    item.note = "未找到目标问题，已跳过"
                    self._log(f"第 {index} 条未找到问题，已跳过")
                else:
                    item.note = "没有找到回答入口，已跳过"
                    failed += 1
                self.ctx.store.add_post(f"zhidao_{item.kind}", item.title,
                                        item.content, item.status)
                self._emit_item(index, len(runnable), item)
                self._log(
                    f"第 {index} 条发布节奏：本条耗时 "
                    f"{int((time.time() - t_item) * 1000)}ms（{result}）"
                )

                if index < len(runnable) and not self._stop.is_set():
                    delay = random.uniform(
                        float(self.timing.get("min_delay_s", 8)),
                        float(self.timing.get("max_delay_s", 15)),
                    )
                    self._log(f"等待 {delay:.1f} 秒后继续")
                    time.sleep(delay)

            if posted and not self._stop.is_set():
                self._verify_posts(posted)

            note = f"成功 {len(posted)}，被屏蔽 {blocked}，异常 {failed}"
            self._log(f"发布结束：{note}")
            self._set_state("done", note)
            self.ctx.store.finish_task(self._task_id, "done", note)
        except TaskStopped:
            note = f"已停止：成功 {len(posted)}，被屏蔽 {blocked}，异常 {failed}"
            self.ctx.store.finish_task(self._task_id, "aborted", note)
            raise
        except Exception:
            self.ctx.store.finish_task(
                self._task_id, "failed",
                f"成功 {len(posted)}，被屏蔽 {blocked}，异常 {failed}",
            )
            raise
        finally:
            self._flush_usage()

    def _answer_latest_loop(self, course: str, count: int) -> None:
        """逐条回答最新问题：每次只取当前最新一题，答完再看最新。

        最新板块会不断刷新，预先识别 N 个标题再逐条发布会被新题顶下去，
        所以这里改成“取最新一题 -> 生成 -> 发布 -> 再看最新”，
        如果没有新题，就取下面一题。
        """
        count = max(0, int(count or 0))
        if count <= 0:
            return
        self._new_task(f"知到-最新逐条回答-{course or '待识别'}",
                       "answer", count)
        self._preview_task_id = self._task_id
        posted: list[ZdItem] = []
        blocked = 0
        failed = 0
        skipped: set[str] = set()
        done = 0
        attempts = 0
        max_attempts = max(count * 3, count + 6)
        try:
            self._ensure_ime()
            self._set_state("publishing",
                            f"逐条回答最新问题：目标 {count} 条")
            while done < count and attempts < max_attempts:
                if self._stop.is_set():
                    raise TaskStopped("用户停止")
                attempts += 1
                nodes = self._ensure_qa_list(course, prefer_latest=True)
                keywords = self._course_keywords(course)
                blocked_titles = (self._known_titles() | skipped
                                  | {posted_item.title for posted_item in posted})
                titles = self._titles_from(nodes, blocked_titles, keywords)
                if not titles:
                    titles = self._titles_from(nodes, blocked_titles, None)
                if not titles:
                    # 最新没刷新出可用标题时，往下找一题
                    width, height = self._adb.window_size()
                    self._adb.swipe(width // 2, int(height * 0.75),
                                    width // 2, int(height * 0.42), 500)
                    time.sleep(1.6)
                    nodes = self._adb.dump_nodes(retry=2)
                    titles = self._titles_from(nodes, blocked_titles, keywords)
                    if not titles:
                        titles = self._titles_from(nodes, blocked_titles, None)
                if not titles:
                    self._log("列表里没有新的可回答标题，结束逐条回答")
                    break

                title = titles[0]
                self._log(f"选取最新问题：{title[:36]}")
                items = self._generate_answers(course, [title])
                if not items:
                    skipped.add(title)
                    self._log("这条没有生成回答，换下面一题")
                    continue

                item = items[0]
                item.uid = attempts
                index = done + 1
                self._emit_item(index, count, item)
                self._set_state("publishing",
                                f"正在回答最新第 {index}/{count} 条：{title[:18]}",
                                index=index, total=count)
                try:
                    result = self._publish_answer(item)
                except AdbError as exc:
                    item.status = "failed"
                    item.note = str(exc)[:120]
                    failed += 1
                    self._log(f"回答异常：{exc}")
                    self.ctx.store.add_post("zhidao_answer", item.title,
                                            item.content, item.status)
                    self._emit_item(index, count, item)
                    if failed >= 5:
                        raise RuntimeError("累计回答失败 5 条，已停止，请检查设备和页面")
                    continue

                item.status = result
                if result == "POSTED":
                    item.note = "已发布"
                    posted.append(item)
                    done += 1
                elif result == "BLOCKED":
                    item.note = "被平台屏蔽，未计数"
                    blocked += 1
                elif result == "EMPTY":
                    item.note = "输入框为空，已跳过"
                    failed += 1
                elif result in ("NOTFOUND", "NOBTN"):
                    item.note = "未找到最新问题或没有回答入口，已跳过"
                    skipped.add(title)
                else:
                    item.note = "没有回答入口，已跳过"
                    failed += 1
                    skipped.add(title)
                self.ctx.store.add_post("zhidao_answer", item.title,
                                        item.content, item.status)
                self._emit_item(done if result == "POSTED" else index,
                                count, item)

                if result != "POSTED":
                    time.sleep(1.5)
                    continue
                if done < count and not self._stop.is_set():
                    delay = random.uniform(
                        float(self.timing.get("min_delay_s", 8)),
                        float(self.timing.get("max_delay_s", 15)),
                    )
                    self._log(f"等待 {delay:.1f} 秒后看最新问题")
                    time.sleep(delay)

            if posted and not self._stop.is_set():
                self._verify_posts(posted)
            note = f"逐条回答：成功 {len(posted)}，被屏蔽 {blocked}，异常 {failed}"
            self._log(note)
            self._set_state("done", note)
            self.ctx.store.finish_task(self._task_id, "done", note)
        except TaskStopped:
            note = f"已停止：成功 {len(posted)}，被屏蔽 {blocked}，异常 {failed}"
            self.ctx.store.finish_task(self._task_id, "aborted", note)
            raise
        except Exception:
            self.ctx.store.finish_task(
                self._task_id, "failed",
                f"成功 {len(posted)}，被屏蔽 {blocked}，异常 {failed}",
            )
            raise
        finally:
            self._flush_usage()

    def _emit_item(self, index: int, total: int, item: ZdItem) -> None:
        self.ctx.bus.publish("zhidao.item", index=index, total=total,
                             item=item.as_dict())

    def _ensure_ime(self) -> None:
        self._ime = ImeManager(
            self._adb,
            self.ctx.cfg.get("ime.input", ""),
            self.ctx.cfg.get("ime.fallback_restore", ""),
        )
        if not self._ime.enable_typing():
            raise RuntimeError("ADBKeyboard 未就绪，无法写入中文。请确认已安装 ADBKeyboard")

    def _publish_question(self, item: ZdItem) -> str:
        self._ensure_qa_list(self._course)
        if not self._tap_point("pencil"):
            raise RuntimeError("配置里缺少提问悬浮笔坐标")
        time.sleep(float(self.timing.get("open_editor_ms", 2600)) / 1000)
        nodes = self._adb.dump_nodes(retry=2)
        if self._handle_popups(nodes):
            nodes = self._adb.dump_nodes(retry=2)
        if not self._has_editor(nodes):
            self._log("没有打开编辑框，再点一次悬浮笔")
            self._tap_point("pencil")
            time.sleep(2.0)
            nodes = self._adb.dump_nodes(retry=2)
        result = self._fill_and_publish(item.content)
        if result == "EMPTY":
            self._back_to_list()
        else:
            nodes = self._adb.dump_nodes(retry=2)
            if self._has_editor(nodes):
                self._back_to_list()
        return result

    def _answer_scroll_rounds(self) -> int:
        """滑动找题的上限，默认 12 屏；配置里写了正数则优先用配置。"""
        for cfg in (self.timing, self.list_cfg):
            try:
                value = int(cfg.get("answer_scroll_rounds", 0) or 0)
            except (TypeError, ValueError):
                value = 0
            if value > 0:
                return value
        return 12

    def _answer_button_texts(self) -> list[str]:
        texts = self.anchors.get("answer_buttons")
        if isinstance(texts, list) and texts:
            result = [str(text).strip() for text in texts if str(text).strip()]
            if result:
                return result
        return [self.anchors.get("answer_button", "我来回答")]

    def _find_answer_button(self, nodes: list[UiNode]) -> UiNode | None:
        for text in self._answer_button_texts():
            for node in nodes:
                if (node.text or "").strip() == text and node.h > 20:
                    return node
        return None

    def _answer_count_near(self, nodes: list[UiNode],
                           card: UiNode | None) -> UiNode | None:
        """标题旁边通常有「0回答」，点它也能进问题详情。"""
        if card is None:
            return None
        candidates = []
        for node in nodes:
            text = (node.text or "").strip()
            if not re.match(r"^\d+\s*回答$", text):
                continue
            if card.y2 - 20 <= node.y1 <= card.y2 + 320:
                candidates.append(node)
        return min(candidates, key=lambda n: n.y1) if candidates else None

    def _wait_answer_button(self, title: str,
                            timeout: float = 8.0) -> tuple[UiNode | None, bool]:
        """详情页等待回答按钮。返回 (按钮, 是否已进入详情页)。

        详情页是 H5，点击后可能先显示「加载中…」；列表页也有标题，
        所以只有「标题还在、热门/最新消失」同时成立才算进入详情。
        """
        deadline = time.time() + timeout
        in_detail = False
        while True:
            nodes = self._adb.dump_nodes(retry=2)
            if self._handle_popups(nodes):
                continue
            in_detail = (not self._qa_list(nodes)
                         and bool(self._find_title(nodes, title)))
            button = self._find_answer_button(nodes)
            if button or time.time() >= deadline:
                return button, in_detail
            time.sleep(1.2)

    def _publish_answer(self, item: ZdItem) -> str:
        misses = 0
        no_more = self.anchors.get("no_more", "没有更多了")
        self._ensure_qa_list(self._course)
        for _ in range(self._answer_scroll_rounds()):
            nodes = self._adb.dump_nodes(retry=2)
            if self._handle_popups(nodes):
                continue
            card = self._find_title(nodes, item.title)
            if not card:
                if no_more in text_blob(nodes):
                    self._log("列表已经到底，仍然没有找到目标问题")
                    break
                width, height = self._adb.window_size()
                self._adb.swipe(width // 2, int(height * 0.78), width // 2,
                                int(height * 0.45), 500)
                time.sleep(1.9)
                continue
            self._adb.tap(card.cx, card.cy)
            time.sleep(float(self.timing.get("after_tap_ms", 2400)) / 1000)
            button, in_detail = self._wait_answer_button(item.title)
            if not in_detail:
                # 标题点击可能只展开卡片；改点标题旁的「0回答」进入详情
                nodes_now = self._adb.dump_nodes(retry=2)
                card_now = self._find_title(nodes_now, item.title) or card
                count = self._answer_count_near(nodes_now, card_now)
                if count:
                    self._log("标题没有打开详情，改点回答数进入")
                    self._adb.tap(count.cx, count.cy)
                    time.sleep(2.0)
                    button, in_detail = self._wait_answer_button(
                        item.title, timeout=6.0)
            if not button and in_detail:
                # 回答栏可能在详情页底部，先上滑一屏再找
                width, height = self._adb.window_size()
                self._adb.swipe(width // 2, int(height * 0.75),
                                width // 2, int(height * 0.35), 500)
                time.sleep(1.6)
                button, in_detail = self._wait_answer_button(
                    item.title, timeout=4.0)
            if not button and in_detail:
                # 兜底：详情页底部固定回答栏，按配置坐标点一次
                point = self._point("answer_button")
                if point:
                    self._log("没有找到回答按钮文字，尝试底部回答栏")
                    self._adb.tap(*point)
                    time.sleep(2.0)
                    nodes_now = self._adb.dump_nodes(retry=2)
                    if not self._has_editor(nodes_now):
                        btn = self._find_answer_button(nodes_now)
                        if btn:
                            self._adb.tap(btn.cx, btn.cy)
                            time.sleep(2.0)
                            nodes_now = self._adb.dump_nodes(retry=2)
                    if self._has_editor(nodes_now) or find(nodes_now, "写回答"):
                        result = self._fill_and_publish(item.content)
                        self._back_to_list()
                        return result
            if not button:
                nodes_now = self._adb.dump_nodes(retry=2)
                self._log(
                    f"没有回答入口（{'已进详情' if in_detail else '未进详情'}），"
                    f"页面文字：{text_blob(nodes_now)[:120]}"
                )
                misses += 1
                self._back_to_list()
                if misses >= 2:
                    return "NOBTN"
                continue
            self._adb.tap(button.cx, button.cy)
            time.sleep(2.3)
            result = self._fill_and_publish(item.content)
            self._back_to_list()
            return result
        return "NOTFOUND"

    @staticmethod
    def _norm_title(text: str) -> str:
        text = (text or "").replace("…", "").replace("...", "")
        text = re.sub(r"\s+", "", text)
        return text.strip("。，、；：！？,.!?;:~～-—_【】[]（）()〈〉《》\"'“”‘’")

    def _find_title(self, nodes: list[UiNode], title: str) -> UiNode | None:
        hit = find(nodes, title)
        if hit and hit.h > 25:
            return hit
        target = self._norm_title(title)
        if not target:
            return None
        pool = [node for node in nodes
                if node.h > 25 and (node.text or "").strip()]
        for node in pool:
            text = self._norm_title(node.text)
            if text and (target in text or text in target):
                return node
        for size in range(min(10, len(target)), 5, -1):
            core = target[:size]
            for node in pool:
                if core in self._norm_title(node.text):
                    return node
        return None

    @staticmethod
    def _has_editor(nodes: list[UiNode]) -> bool:
        return any("EditText" in node.cls for node in nodes)

    @staticmethod
    def _editor_text(nodes: list[UiNode]) -> str:
        for node in nodes:
            if "EditText" in node.cls:
                return (node.text or "").strip()
        return ""

    def _fill_and_publish(self, content: str) -> str:
        text = self._one_line(content)
        if not self._tap_point("editor"):
            raise RuntimeError("配置里缺少输入框坐标")
        time.sleep(0.8)
        self._adb.input_text_b64(text)
        time.sleep(float(self.timing.get("after_type_ms", 1500)) / 1000)
        nodes = self._adb.dump_nodes(retry=2)
        if len(self._editor_text(nodes)) < 5:
            self._log("输入框回读为空，重发一次")
            self._adb.input_text_b64(text)
            time.sleep(1.6)
            nodes = self._adb.dump_nodes(retry=2)
        if len(self._editor_text(nodes)) < 5:
            self._log("输入框仍然为空，跳过这条，绝不空发布")
            return "EMPTY"

        if not self._tap_point("publish"):
            raise RuntimeError("配置里缺少发布按钮坐标")
        time.sleep(float(self.timing.get("after_publish_ms", 4800)) / 1000)
        nodes = self._adb.dump_nodes(retry=2)
        if self.anchors.get("blocked_text", "下次再说") in text_blob(nodes):
            self._log("发布后被平台屏蔽")
            self._handle_popups(nodes)
            return "BLOCKED"
        return "POSTED"

    # --- 发布后核对 ---
    def _verify_posts(self, posted: list[ZdItem]) -> None:
        self._set_state("verifying", "正在到「我参与的」逐条核对")
        for kind, label in (("question", "提问"), ("answer", "回答")):
            expected = [item for item in posted if item.kind == kind]
            if not expected:
                continue
            self._verify_kind(kind, label, expected)

    def _verify_kind(self, kind: str, label: str, items: list[ZdItem]) -> None:
        self._back_to_list()
        tab = "tab_my_answers" if kind == "answer" else "tab_my_questions"
        tab_label = self.anchors.get(tab, "我的回答" if kind == "answer" else "我的提问")

        # 引导层会吞掉第一次点击：先清弹窗，再确认是否已进入「我参与的」
        entered = False
        for _ in range(3):
            nodes = self._adb.dump_nodes(retry=2)
            if self._handle_popups(nodes):
                continue
            if find(nodes, "我的评论"):
                entered = True
                break
            node = find(nodes, "我参与的")
            if node:
                self._adb.tap(node.cx, node.cy)
            elif not self._tap_point("my_entry"):
                return
            time.sleep(2.5)
        if not entered:
            self._log(f"{label}核对：没能进入「我参与的」，本次核对跳过")
            return

        # 点对应页签，按文本定位；点不到再用坐标兜底
        for _ in range(3):
            nodes = self._adb.dump_nodes(retry=2)
            if self._handle_popups(nodes):
                continue
            node = find(nodes, tab_label)
            if node:
                self._adb.tap(node.cx, node.cy)
                break
            if not self._tap_point(tab):
                break
            time.sleep(2.0)
        time.sleep(3.5)
        self._handle_popups(self._adb.dump_nodes(retry=2))

        max_chars = int(self.verify_cfg.get("match_chars", 12))
        max_scroll = int(self.verify_cfg.get("max_scroll", 12))
        found: set[str] = set()
        for _ in range(max_scroll):
            nodes = self._adb.dump_nodes(retry=2)
            if self._handle_popups(nodes):
                continue
            blob = text_blob(nodes)
            for item in items:
                if item.uid in found:
                    continue
                keys = [item.title[:max_chars], item.content[:max_chars]]
                if any(key and key in blob for key in keys):
                    found.add(item.uid)
            if len(found) >= len(items):
                break
            if self.anchors.get("no_more", "没有更多了") in blob:
                break
            width, height = self._adb.window_size()
            self._adb.swipe(width // 2, int(height * 0.83), width // 2,
                            int(height * 0.33), 450)
            time.sleep(1.7)

        missing = [item.title for item in items if item.uid not in found]
        self.ctx.bus.publish("zhidao.verify", kind=kind, label=label,
                             matched=len(found), total=len(items), missing=missing[:20])
        if missing:
            self._log(f"{label}核对：{len(found)}/{len(items)} 条在列表中找到，"
                      f"缺失 {len(missing)} 条（{missing[0][:20]}…）。"
                      "日志成功不代表一定发布成功，请以列表为准")
        else:
            self._log(f"{label}核对：{len(found)}/{len(items)} 条全部在列表中找到")
        self._back_to_list()
