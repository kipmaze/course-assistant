"""知到题目作答流水线（掌握度 / 作业 / 考试）。

边界：
1. 只作答当前页面的题，不做任何导航；用户自己打开到题目页。
2. 选项顺序随机，模型只给内容不给字母，一律按屏幕上的选项文字匹配。
3. 选择题/判断题/填空题置信度不足时暂停等人；问答题填完直接翻下一题。
4. 默认不自动提交；考试永不自动提交，即使界面开关开着也不生效。
5. 已作答的题只跳过不覆盖；同一题连续两次识别失败暂停。
"""

from __future__ import annotations

import difflib
import re
import threading
import time

from ..ai.client import ChatClient, ModelError
from ..ai.pricing import resolve_cost
from ..ai.prompts import SYSTEM_ZHIDAO_QUIZ, user_zhidao_quiz
from ..device.adb import Adb, AdbError
from ..device.ime import ImeManager
from ..device.ui import UiNode, find_any, text_blob
from ..vision.screen import Screen
from .context import Context
from .errors import TaskStopped
from .generic_quiz import GenericQuizRunner
from .ui_locate import locate_submit_button

SCENARIO_LABEL = {"mastery": "掌握度", "homework": "作业", "exam": "考试", "unknown": "未知场景"}
TYPE_BY_WORD = {
    "判断题": "judge",
    "单选题": "single",
    "多选题": "multiple",
    "填空题": "blank",
    "问答题": "short",
    "简答题": "short",
    "计算题": "short",
    "论述题": "short",
}
_INDEX_RE = re.compile(
    r"^\s*(\d{1,3})\s*[.、．]\s*"
    r"(判断题|单选题|多选题|填空题|问答题|简答题|计算题|论述题)?"
)
_INDEX_FALLBACK_RE = re.compile(r"第\s*(\d{1,3})\s*题")
_TOTAL_RE = re.compile(r"共\s*(\d{1,3})\s*题")
_LABEL_RE = re.compile(r"^\s*[A-Ha-h]\s*[.、．:：)）]\s*")
# 逗号夹在数字中间时是千分位（如 577,000），不能当多选分隔符
_SPLIT_RE = re.compile(r"[、;；\n]+|(?<!\d)[,，]|[,，](?!\d)")
_TRUE_WORDS = ("正确", "对", "是", "√", "真")
_FALSE_WORDS = ("错误", "错", "否", "×", "假")
_PLACEHOLDER_WORDS = (
    "在此输入你的答案", "请输入答案", "请输入你的答案", "作答区",
    "请输入", "请填写", "请作答", "输入答案", "点击输入", "点击此处",
    "写答案", "填写答案",
)
_PUNCT_RE = re.compile(r"[\s。，、；：！？,.!?;:~～\-—_（）()【】\[\]\"'“”‘’]+")


class ZhidaoQuizRunner:
    def __init__(self, ctx: Context):
        self.ctx = ctx
        self.profile = ctx.cfg.app_profile("zhidao")
        self.app_cfg = self.profile.get("app", {})
        self.package = self.app_cfg.get("package", "com.able.wisdomtree")
        self.quiz_cfg = self.profile.get("quiz", {})
        self.timing = self.profile.get("timing", {})

        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._resume = threading.Event()
        self._adb: Adb | None = None
        self._screen: Screen | None = None
        self._ime: ImeManager | None = None
        self._client: ChatClient | None = None
        self._task_id = 0
        self._state = "idle"
        self._activity = ""
        self._scenario = "unknown"
        self._limit = 0
        self._auto_submit = False
        self._min_conf = 0.5
        self._answered = 0
        self._last_answer = ""
        self._submit_tapped = False
        self._wrong_budget = 0.0
        self._page_progress_now: tuple[int, int] | None = None
        self._vision_tried = False
        self._blank_streak = 0

    # --- 对外接口 ---
    @property
    def state(self) -> str:
        return self._state

    @property
    def busy(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def last_answer(self) -> str:
        return self._last_answer

    def start(self, limit: int = 0, auto_submit: bool = False,
              min_confidence: float = 0.5) -> None:
        if self.busy:
            return
        self._limit = max(0, int(limit or 0))
        self._auto_submit = bool(auto_submit)
        try:
            self._min_conf = float(min_confidence)
        except (TypeError, ValueError):
            self._min_conf = 0.5
        self._min_conf = max(0.0, min(1.0, self._min_conf))
        self._answered = 0
        self._last_answer = ""
        self._scenario = "unknown"
        self._submit_tapped = False
        self._vision_tried = False
        self._wrong_budget = 0.0
        self._page_progress_now = None
        self._blank_streak = 0
        self._stop.clear()
        self._resume.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._resume.set()

    def resume(self) -> None:
        self._resume.set()

    # --- 事件 ---
    def _log(self, text: str) -> None:
        self.ctx.logger.info(text)
        self.ctx.bus.publish("zhidao.quiz.log", text=text)

    def _set_state(self, state: str, message: str = "", **extra) -> None:
        self._state = state
        self.ctx.bus.publish("zhidao.quiz.state", state=state, message=message, **extra)

    def _poll_s(self) -> float:
        try:
            ms = int(self.ctx.cfg.get("generic.poll_ms", 150))
        except (TypeError, ValueError):
            ms = 150
        return max(0.1, min(2.0, ms / 1000))

    def _settle_s(self) -> float:
        try:
            ms = int(self.ctx.cfg.get("generic.answer_settle_ms", 150))
        except (TypeError, ValueError):
            ms = 150
        return max(0.05, min(2.0, ms / 1000))

    def _answer_delay_s(self) -> float:
        try:
            ms = int(self.ctx.cfg.get("generic.answer_delay_ms", 0))
        except (TypeError, ValueError):
            ms = 0
        return max(0.0, min(2.0, ms / 1000))

    @staticmethod
    def _node_text(node: UiNode) -> str:
        """选项文字有时在 content-desc 里，取更长的那个。"""
        text = (node.text or "").strip()
        desc = (node.desc or "").strip()
        return desc if len(desc) > len(text) else text

    # --- 主流程 ---
    def _run(self) -> None:
        self._set_state("running", "正在准备")
        try:
            self._ensure_ready()
            page = self._wait_page()
            self._scenario = page["scenario"]
            label = SCENARIO_LABEL.get(self._scenario, "题目")
            self.ctx.store.update_task(self._task_id, title=f"知到-题目作答-{label}")
            if page["submitted"]:
                self._log("当前页面已是提交后的状态，无需作答")
                self._set_state("done", "该作业/练习已提交")
                self.ctx.store.finish_task(self._task_id, "done", f"{label}，已提交")
                return
            if self._auto_submit and self._scenario not in ("homework", "mastery"):
                self._log("当前是考试或场景无法确认，自动提交开关不生效；答完请手动提交")
            self._log(f"已进入{label}题目页，开始自动作答")

            outcome = self._answer_loop()
            if outcome == "submitted":
                self._set_state("done", "已检测到提交状态")
                self.ctx.store.finish_task(self._task_id, "done",
                                           f"{label}，成功作答 {self._answered} 题，已提交")
                return
            if outcome == "limit":
                self.ctx.store.finish_task(self._task_id, "aborted",
                                           f"{label}，成功作答 {self._answered} 题，达到上限")
                return
            if outcome != "finished":
                self.ctx.store.finish_task(self._task_id, "aborted",
                                           f"{label}，成功作答 {self._answered} 题，任务停止")
                return

            # 题号/进度显示还有后续题目时不能自动交卷，防止只答一题就提交
            progress = self._page_progress_now
            if self._can_auto_submit() and progress and progress[0] < progress[1]:
                self._log(
                    f"题号显示 {progress[0]}/{progress[1]}，还有后续题目，已停止自动提交"
                )
                self._set_state(
                    "needs_manual",
                    "题号显示还有后续题目，请检查是否漏翻页后再提交",
                )
                self.ctx.store.finish_task(
                    self._task_id, "aborted",
                    f"{label}，成功作答 {self._answered} 题，题号显示还有后续题目，未自动提交",
                )
                return

            # 全部题目已处理
            if self._can_auto_submit():
                self._log("题目已答完，开始自动提交")
                self._set_state("submitting", "已答完，正在自动提交")
                result = self._submit()
                if result == "submitted":
                    self._log("自动提交成功")
                    self._set_state("done", "已自动提交")
                    self.ctx.store.finish_task(
                        self._task_id, "done",
                        f"{label}，成功作答 {self._answered} 题，自动提交",
                    )
                    return
                if result == "blocked":
                    self._log("自动提交被拦截，已停止；请在手机上手动提交")
                    self._set_state("needs_manual", "已停止自动提交，请在手机上手动提交")
                else:
                    self._log("自动提交没有得到确认，已停止；请在手机上手动提交")
                    self._set_state("needs_manual", "自动提交未确认，请在手机上手动提交")
            elif self._auto_submit:
                self._log("自动提交只对作业/掌握度生效，考试永不自动提交")
                self._set_state("awaiting_submit", "考试不会自动提交，请在手机上手动提交")
            else:
                self._set_state("awaiting_submit", "已到最后一题，请在手机上手动提交")

            outcome = self._wait_submission()
            if outcome == "submitted":
                self.ctx.store.finish_task(self._task_id, "done",
                                           f"{label}，成功作答 {self._answered} 题，用户已提交")
            elif outcome == "left":
                self.ctx.store.finish_task(self._task_id, "aborted",
                                           f"{label}，成功作答 {self._answered} 题，已离开知到")
            else:
                self.ctx.store.finish_task(self._task_id, "aborted",
                                           f"{label}，成功作答 {self._answered} 题，等待提交超时")
        except TaskStopped as exc:
            self._log(f"任务停止：{exc}")
            self._set_state("stopped", str(exc))
            self.ctx.store.finish_task(self._task_id, "aborted", str(exc))
        except (AdbError, ModelError, RuntimeError) as exc:
            self._log(f"任务失败：{exc}")
            self._set_state("error", str(exc))
            self.ctx.store.finish_task(self._task_id, "failed", str(exc))
        except Exception as exc:  # noqa: BLE001 - 兜底，避免线程静默退出
            self.ctx.logger.exception("知到作答异常")
            self._set_state("error", f"未预期异常：{exc}")
            self.ctx.store.finish_task(self._task_id, "failed", f"未预期异常：{exc}")
        finally:
            if self._ime:
                self._ime.restore()
            self._flush_usage()
            self.ctx.bus.publish("zhidao.quiz.finished", task_id=self._task_id)
            self._stop.clear()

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

    def _ensure_ready(self) -> None:
        adb = self.ctx.ensure_adb()
        self._adb = adb
        self._screen = Screen(adb, self.ctx.cfg)
        adb.wake()
        self._ime = ImeManager(
            adb,
            self.ctx.cfg.get("ime.input", ""),
            self.ctx.cfg.get("ime.fallback_restore", ""),
        )
        self._client = self.ctx.make_client()
        self._client.max_tokens = max(int(self._client.max_tokens), 2000)
        self._client.reset_usage()
        self._task_id = self.ctx.store.create_task(
            "zhidao_quiz", "知到-题目作答", "auto", self._limit
        )
        pkg, activity = adb.foreground()
        self._activity = activity or ""

    # --- 页面识别 ---
    def _wait_page(self) -> dict:
        wait_min = float(self.timing.get("page_wait_min", 10))
        poll = max(0.15, self._poll_s())
        retry_delay = self._poll_s()
        deadline = time.time() + wait_min * 60
        announced = False
        in_app = False
        probes = 0
        empty_streak = 0
        last_note = 0.0
        while time.time() < deadline:
            if self._stop.is_set():
                raise TaskStopped("用户停止")
            probes += 1
            if probes % 12 == 0:
                in_app = False  # 每隔一段时间重新确认仍停在知到，避免用户切走后空转
            if not in_app:
                pkg, activity = self._adb.foreground()
                self._activity = activity or ""
                if pkg != self.package:
                    if not announced:
                        self._set_state("waiting_page",
                                        "请在手机上打开知到的题目页（掌握度/作业/考试）")
                        announced = True
                    time.sleep(poll)
                    continue
                in_app = True
            nodes = self._adb.dump_nodes(retry=2, retry_delay=retry_delay)
            if not nodes:
                empty_streak += 1
                if time.time() - last_note >= 6:
                    last_note = time.time()
                    self._set_state(
                        "waiting_page",
                        "没有读到知到界面：请解锁手机并停在题目页（黑屏/加载中也会这样）",
                    )
                    self._log(
                        f"等待题目页中（已尝试 {empty_streak} 次）：未读到界面节点，"
                        "请确认手机已解锁、知到题目已加载完成"
                    )
                time.sleep(poll)
                continue
            empty_streak = 0
            if self._handle_dialogs(nodes):
                continue
            page = self._detect(nodes)
            if page["submitted"] or page["ready"]:
                if not announced:
                    self._set_state("running", f"已进入{SCENARIO_LABEL.get(page['scenario'], '题目')}")
                return page
            if not announced:
                self._set_state("waiting_page",
                                "请在手机上打开知到的题目页，看到题目后会自动开始")
                announced = True
            time.sleep(poll)
        raise TaskStopped("等待题目页超时，请确认已打开知到并停在题目页")

    def _detect(self, nodes: list[UiNode]) -> dict:
        blob = text_blob(nodes)
        index = 0
        type_word = ""
        total = 0
        for node in nodes:
            text = self._node_text(node)
            if not text:
                continue
            if not total:
                match_total = _TOTAL_RE.search(text)
                if match_total:
                    total = int(match_total.group(1))
            if index:
                continue
            match = _INDEX_RE.match(text)
            if match and len(text) <= 30:
                index = int(match.group(1))
                type_word = match.group(2) or ""
                continue
            if len(text) <= 12:
                match = _INDEX_FALLBACK_RE.search(text)
                if match:
                    index = int(match.group(1))
        if not index:
            number = GenericQuizRunner._page_number(nodes)
            if number.isdigit():
                index = int(number)
        submit_words = self.quiz_cfg.get("submit", ["提交作业", "交卷"])
        nav_words = (self.quiz_cfg.get("next", ["下一题"])
                     + self.quiz_cfg.get("prev", ["上一题"])
                     + self.quiz_cfg.get("card", ["题卡"]))
        has_submit = any(word and word in blob for word in submit_words)
        has_nav = any(word and word in blob for word in nav_words)
        has_options = len(GenericQuizRunner._option_nodes(nodes)) >= 2
        has_edit = self._find_edit(nodes) is not None
        progress = GenericQuizRunner._page_progress(nodes)
        # 底部的「下一题/提交」有时被折叠或本身就是图片，只要屏幕上确实有题目
        # （题号、题型、选项、N/M 进度任一）就认为可以作答。
        # 只有输入框的填空题页仍要求出现提交/翻页按钮，避免把问答编辑页当成题目。
        has_question = bool(index or type_word or has_options or progress)
        if not has_question and has_edit and (has_submit or has_nav):
            has_question = True
        return {
            "submitted": self._is_submitted(nodes),
            "ready": has_question,
            "index": index,
            "total": total,
            "type_word": type_word,
            "scenario": self._scenario_of(nodes),
        }

    def _scenario_of(self, nodes: list[UiNode]) -> str:
        blob = text_blob(nodes)
        activity = (self._activity or "").lower()
        if any(word in blob for word in self.quiz_cfg.get("mastery_words", ["掌握度"])):
            return "mastery"
        if "mastery" in activity:
            return "mastery"
        if any(word and word in blob for word in self.quiz_cfg.get("exam_words",
                                                                 ["考试", "剩余时间", "倒计时"])):
            return "exam"
        # 考试页通常带 mm:ss 倒计时；无法确认时宁可当作考试，不自动提交
        if re.search(r"\b\d{1,3}\s*:\s*\d{2}\b", blob):
            return "exam"
        if any(word and word in blob for word in self.quiz_cfg.get("homework_words",
                                                                 ["作业", "单元测试"])):
            return "homework"
        return "unknown"

    def _can_auto_submit(self) -> bool:
        return self._auto_submit and self._scenario in ("homework", "mastery")

    def _find_submit_button(self, nodes: list[UiNode]) -> UiNode | None:
        words = self.quiz_cfg.get("submit", ["提交作业", "交卷"])

        def label(node: UiNode) -> str:
            return f"{node.text or ''}\n{node.desc or ''}".strip()

        for word in words:
            for node in nodes:
                if label(node) == word and node.h >= 20:
                    return node
        for word in words:
            for node in nodes:
                if word in label(node) and node.h >= 20:
                    return node
        return None

    def _answer_page_gone(self, nodes: list[UiNode]) -> bool:
        """提交后页面是否已经离开答题页（自动返回时页面不会再显示这些元素）。"""
        if not nodes:
            return False
        blob = text_blob(nodes)
        if any(word and word in blob for word in
               ("单选题", "多选题", "判断题", "填空题", "简答题", "论述题", "答题卡")):
            return False
        if any(word and word in blob for word in
               ("确认交卷", "确定交卷", "确认提交", "确定提交", "继续答题", "取消")):
            return False
        if self._find_submit_button(nodes) is not None:
            return False
        nav_words = (self.quiz_cfg.get("next", ["下一题"])
                     + self.quiz_cfg.get("prev", ["上一题"])
                     + self.quiz_cfg.get("card", ["题卡"]))
        if any(word and word in blob for word in nav_words):
            return False
        return True

    def _is_submitted(self, nodes: list[UiNode]) -> bool:
        blob = text_blob(nodes)
        strong = self.quiz_cfg.get(
            "submitted_words", ["提交成功", "交卷成功", "已交卷", "待批阅", "已批阅", "成绩"]
        )
        if any(word and word in blob for word in strong):
            return True
        if "查看详情" in blob or "查看试卷" in blob:
            if self._find_submit_button(nodes) is None:
                next_node, _ = find_any(nodes, self.quiz_cfg.get("next", ["下一题"]))
                if next_node is None:
                    return True
        return False

    def _handle_dialogs(self, nodes: list[UiNode]) -> bool:
        blob = text_blob(nodes)
        if "是否退出当前答题" in blob or "退出当前答题" in blob:
            for word in ("继续答题", "继续"):
                node, _ = find_any(nodes, [word], use_desc=True)
                if node:
                    self._adb.tap(node.cx, node.cy)
                    self._log("已取消退出答题，继续作答")
                    time.sleep(self._poll_s())
                    return True
        for word in ("我知道了", "知道了", "知道了，继续"):
            node, _ = find_any(nodes, [word])
            if node:
                self._adb.tap(node.cx, node.cy)
                self._log(f"关闭提示：{word}")
                time.sleep(self._poll_s())
                return True
        return False

    # --- 作答 ---
    def _answer_loop(self) -> str:
        while not self._stop.is_set():
            t_dump = time.time()
            nodes = self._adb.dump_nodes(retry=3, retry_delay=self._poll_s())
            dump_ms = int((time.time() - t_dump) * 1000)
            if not nodes:
                time.sleep(max(0.2, self._poll_s() * 2))
                continue
            if self._handle_dialogs(nodes):
                continue
            page = self._detect(nodes)
            if page["submitted"]:
                self._log("检测到已提交，结束作答")
                return "submitted"
            if not page["ready"]:
                time.sleep(max(0.2, self._poll_s() * 2))
                continue
            index = page["index"]
            total = page["total"]
            progress_now = GenericQuizRunner._page_progress(nodes)
            if not progress_now and index and total and index < total:
                progress_now = (index, total)
            self._page_progress_now = progress_now
            self._set_state("answering", f"正在作答第 {index} 题", index=index, total=total)
            try:
                t_shot = time.time()
                shot = self._screen.capture(f"zq{index}")
                shot_ms = int((time.time() - t_shot) * 1000)
                if self._screen.is_blank(shot.png):
                    self._blank_streak += 1
                    if self._blank_streak >= 12:
                        self._blank_streak = 0
                        self._pause("屏幕一直黑屏或加载中，请检查手机网络、解锁屏幕，"
                                    "重新进入题目页后点「继续」")
                    else:
                        self._log("屏幕是黑屏或加载中，暂不识别，等待题目显示")
                        time.sleep(max(0.5, self._poll_s() * 3))
                    continue
                self._blank_streak = 0
                t_ai = time.time()
                data = self._ask(index, page["type_word"], shot.png, text_blob(nodes))
                ai_ms = int((time.time() - t_ai) * 1000)
                qtype = self._qtype(data, page["type_word"])
                if (qtype in ("single", "multiple")
                        and not self._answer_matches_screen(nodes, data)):
                    self._log(f"第 {index} 题答案不在屏幕选项里，重新识别一次")
                    try:
                        data = self._ask(index, page["type_word"], shot.png,
                                         text_blob(nodes), strict=True)
                        qtype = self._qtype(data, page["type_word"])
                    except ModelError:
                        pass
            except ModelError as exc:
                self._log(f"第 {index} 题识别失败：{exc}")
                self._pause(f"第 {index} 题连续两次识别失败，"
                            "请在本页手动作答（不要自己翻页），完成后点「继续」")
                outcome = self._advance(index)
                if outcome != "advanced":
                    return self._finish_outcome(outcome)
                continue

            answer_text = self._answer_text(data)
            confidence = self._safe_float(data.get("confidence"))
            self._last_answer = answer_text

            if self._detect_answered(nodes, data, shot.png):
                self._publish_question(
                    index, total, qtype, data,
                    f"{answer_text}（此题已作答，自动跳过）", confidence,
                )
                self._log(f"第 {index} 题已作答，跳过不覆盖")
                self._publish_progress(index, total)
                outcome = self._advance(index)
                if outcome != "advanced":
                    return self._finish_outcome(outcome)
                continue

            if qtype == "unsupported":
                self._publish_question(index, total, qtype, data, answer_text, confidence)
                self._pause(f"第 {index} 题是特殊题型，"
                            "请在本页手动完成（不要自己翻页），完成后点「继续」")
                outcome = self._advance(index)
                if outcome != "advanced":
                    return self._finish_outcome(outcome)
                continue

            if qtype in ("single", "multiple", "judge") and confidence < self._min_conf:
                self._publish_question(index, total, qtype, data, answer_text, confidence)
                self._pause(
                    f"第 {index} 题置信度 {confidence:.2f} 低于阈值，"
                    "答案见右侧，核对完点「继续」"
                )
                outcome = self._advance(index)
                if outcome != "advanced":
                    return self._finish_outcome(outcome)
                continue

            actual_answer = answer_text
            apply_data = data
            intentional = False
            if qtype in ("single", "multiple", "judge"):
                wrong = self._maybe_wrong(data, qtype)
                if wrong is not None:
                    apply_data = dict(data)
                    apply_data["answer"] = wrong
                    actual_answer = self._answer_text(apply_data)
                    intentional = True
                    self._log(f"第 {index} 题按正确率设置故意答错")
            self._last_answer = actual_answer
            explanation = str(data.get("explanation", ""))
            if intentional:
                explanation = (
                    f"{explanation}（按正确率故意答错，正确答案：{answer_text}）"
                ).strip()
            self._publish_question(index, total, qtype, data, actual_answer,
                                   confidence, explanation)

            delay = self._answer_delay_s()
            if delay:
                time.sleep(delay)

            started = time.time()
            ok = self._apply(nodes, apply_data, qtype)
            if not ok and qtype in ("single", "multiple", "judge"):
                # 页面可能在识别期间轻微刷新，用新一屏再试一次
                fresh = self._adb.dump_nodes(retry=2, retry_delay=self._poll_s())
                if fresh:
                    ok = self._apply(fresh, apply_data, qtype)
            elapsed = int((time.time() - started) * 1000)
            self.ctx.store.add_question(
                self._task_id, index, total, qtype, str(data.get("stem", "")),
                str(data.get("options", "")), actual_answer,
                explanation, confidence,
                "answered" if ok else "failed", elapsed,
            )
            if not ok:
                self._pause(f"第 {index} 题自动作答失败，"
                            "请在本页手动完成（不要自己翻页），完成后点「继续」")
                outcome = self._advance(index)
                if outcome != "advanced":
                    return self._finish_outcome(outcome)
                continue

            self._answered += 1
            self._publish_progress(index, total)
            if qtype == "blank" and confidence < self._min_conf:
                self._pause(
                    f"第 {index} 题已填入，置信度 {confidence:.2f} 偏低，"
                    "请在手机上核对，确认后点「继续」"
                )
            if self._limit and self._answered >= self._limit:
                self._log(f"已答 {self._answered} 题，达到本次上限")
                self._set_state("paused", f"已答 {self._answered} 题，达到本次上限")
                return "limit"

            t_adv = time.time()
            outcome = self._advance(index)
            adv_ms = int((time.time() - t_adv) * 1000)
            self._log(
                f"第 {index} 题节奏：抓界面 {dump_ms}ms · 截图 {shot_ms}ms · "
                f"识别 {ai_ms}ms · 作答 {elapsed}ms · 翻页 {adv_ms}ms"
            )
            if outcome != "advanced":
                return self._finish_outcome(outcome)
        raise TaskStopped("用户停止")

    @staticmethod
    def _finish_outcome(outcome: str) -> str:
        if outcome == "submitted":
            return "submitted"
        if outcome == "limit":
            return "limit"
        return "finished"

    def _publish_progress(self, index: int, total: int) -> None:
        self.ctx.bus.publish("zhidao.quiz.progress", index=index, total=total,
                             answered=self._answered, scenario=self._scenario)

    def _ask(self, index: int, type_word: str, png: bytes,
             text_context: str = "", strict: bool = False) -> dict:
        last_error: Exception | None = None
        prompt = user_zhidao_quiz(index, type_word)
        if strict:
            prompt += (
                "\n上一次的答案在屏幕选项里找不到。"
                "请逐字复制一个屏幕上选项的原文，不要改写、概括或自己组织语言。"
            )
        for _ in range(2):
            try:
                data = self._client.ask_json(
                    SYSTEM_ZHIDAO_QUIZ, prompt, png,
                    text_context=text_context,
                )
                if not isinstance(data, dict) or "type" not in data:
                    raise ModelError("模型返回缺少 type 字段")
                if not isinstance(data.get("options"), list):
                    data["options"] = []
                return data
            except ModelError as exc:
                last_error = exc
                self._log(f"第 {index} 题识别失败，重试：{exc}")
                time.sleep(self._poll_s())
        raise ModelError(f"第 {index} 题连续两次失败：{last_error}")

    def _qtype(self, data: dict, word: str) -> str:
        qtype = str(data.get("type", "")).strip().lower()
        if qtype in ("single", "multiple", "judge", "blank", "short", "unsupported"):
            return qtype
        return TYPE_BY_WORD.get(word, "unsupported")

    @staticmethod
    def _safe_float(value) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _answer_text(data: dict) -> str:
        answer = data.get("answer", "")
        if isinstance(answer, list):
            return "、".join(str(a) for a in answer)
        return str(answer)

    def _answer_list(self, data: dict) -> list[str]:
        answer = data.get("answer", "")
        options = [str(option) for option in (data.get("options") or [])]
        if isinstance(answer, list):
            items = [str(a).strip() for a in answer]
        else:
            text = str(answer).strip()
            # 选项原文本身可能含顿号（如“母婴传播、血液传播和性传播”），
            # 整段能对上某个选项时绝不能先拆分，否则会被拆成多个假答案。
            whole = self._norm(text)
            keep_whole = bool(text and options and whole and any(
                whole in self._norm(option) for option in options if self._norm(option)
            ))
            if keep_whole:
                items = [text]
            else:
                items = [part.strip() for part in _SPLIT_RE.split(text)]
        items = [item for item in items if item]
        options = [str(option) for option in (data.get("options") or [])]
        if items and options and all(re.fullmatch(r"[A-Ha-h]", item) for item in items):
            mapped: list[str] = []
            for item in items:
                idx = ord(item.upper()) - 65
                if 0 <= idx < len(options):
                    mapped.append(options[idx])
            if mapped:
                return mapped
        return items

    def _answer_matches_screen(self, nodes: list[UiNode], data: dict) -> bool:
        answers = self._answer_list(data)
        if not answers:
            return False
        options = [str(option) for option in (data.get("options") or [])]
        used: set[int] = set()
        for answer in answers:
            node = self._match_option(nodes, answer, used)
            if node is None:
                node = self._match_option_fallback(nodes, answer, options, used)
            if node is None:
                return False
            used.add(id(node))
        return True

    def _match_option_fallback(self, nodes: list[UiNode], answer: str,
                               options: list[str], used: set[int]) -> UiNode | None:
        """选项文字没暴露在界面树时，用模型抄回的选项列表定位字母标号再点。"""
        if len(options) < 2:
            return None
        index = self._option_index(answer, options)
        if index < 0:
            return None
        return self._letter_node(nodes, chr(65 + index), used)

    @staticmethod
    def _option_index(answer: str, options: list[str]) -> int:
        target = ZhidaoQuizRunner._norm(answer)
        if not target:
            return -1
        best = -1
        best_score = 0.0
        for index, option in enumerate(options):
            core = ZhidaoQuizRunner._norm(option)
            if not core:
                continue
            if core == target or target in core:
                return index
            score = difflib.SequenceMatcher(None, target, core).ratio()
            if score > best_score:
                best_score = score
                best = index
        return best if best_score >= 0.6 else -1

    @staticmethod
    def _letter_node(nodes: list[UiNode], letter: str,
                     used: set[int] | None = None) -> UiNode | None:
        for node in nodes:
            if used and id(node) in used:
                continue
            text = ZhidaoQuizRunner._node_text(node).strip().upper()
            if text == letter and node.w <= 200 and node.h >= 20:
                return node
        return None

    def _maybe_wrong(self, data: dict, qtype: str):
        """按正确率累积误差：0.9 每 10 题错 1 题，0.99 每 100 题错 1 题。"""
        try:
            accuracy = float(self.ctx.cfg.get("generic.accuracy", 1.0))
        except (TypeError, ValueError):
            accuracy = 1.0
        accuracy = max(0.0, min(1.0, accuracy))
        if accuracy >= 1.0:
            return None
        self._wrong_budget += (1.0 - accuracy)
        if self._wrong_budget < 1.0 - 1e-9:
            return None
        wrong = None
        if qtype == "judge":
            correct = self._answer_text(data)
            want_true = any(word in correct for word in _TRUE_WORDS)
            wrong = "错误" if want_true else "正确"
        else:
            options = [str(option).strip() for option in (data.get("options") or [])
                       if str(option).strip()]
            correct = self._answer_list(data)
            # 先把答案映射成选项下标，避免“答案只是选项的一部分”时把正确项当错项
            correct_idx = {self._option_index(item, options) for item in correct}
            correct_idx.discard(-1)
            if correct_idx:
                candidates = [option for index, option in enumerate(options)
                              if index not in correct_idx]
                right_texts = [options[index] for index in sorted(correct_idx)]
            else:
                correct_norms = {self._norm(item) for item in correct}
                candidates = [option for option in options
                              if self._norm(option) not in correct_norms]
                right_texts = correct
            if candidates:
                if qtype == "multiple" and len(right_texts) >= 2:
                    wrong = right_texts[:-1] + [candidates[0]]
                else:
                    wrong = [candidates[0]]
        if wrong is None:
            return None
        self._wrong_budget -= 1.0
        return wrong

    def _publish_question(self, index: int, total: int, qtype: str, data: dict,
                          answer: str, confidence: float,
                          explanation: str | None = None) -> None:
        self.ctx.bus.publish(
            "zhidao.quiz.question",
            index=index, total=total, qtype=qtype,
            stem=str(data.get("stem", "")),
            options=data.get("options") or [],
            answer=answer,
            explanation=(
                str(data.get("explanation", ""))
                if explanation is None else explanation
            ),
            confidence=confidence,
        )

    def _detect_answered(self, nodes: list[UiNode], data: dict, png: bytes = b"") -> bool:
        qtype = str(data.get("type", "")).strip().lower()
        if qtype in ("blank", "short"):
            # 填空/问答只看输入框本身：空输入框必须继续填入，
            # 不能因为题干可点击、页面出现“正确答案”等文字就当成已作答。
            edit = self._find_edit(nodes)
            if edit is None:
                return False
            text = (edit.text or "").strip()
            return bool(text) and len(text) >= 2 and not any(
                word in text for word in _PLACEHOLDER_WORDS
            )
        if any(node.checked or node.selected for node in nodes):
            return True
        edit = self._find_edit(nodes)
        if edit:
            text = (edit.text or "").strip()
            if text and not any(word in text for word in _PLACEHOLDER_WORDS):
                return True
        if self._answer_area_text(nodes):
            return True
        blob = text_blob(nodes)
        if "正确答案" in blob or "已作答" in blob:
            return True
        if png and self._has_selected_option(png, nodes):
            return True
        answered = data.get("answered")
        if answered is True and self._safe_float(data.get("confidence")) >= 0.35:
            return True
        return False

    def _has_selected_option(self, png: bytes, nodes: list[UiNode]) -> bool:
        """知到不暴露 checked/selected：深色主题下已选选项的字母会由灰变白。

        取选项字母图标区域，算字形像素的平均亮度；明显高于其它选项的判为已选。
        浅色主题或读取失败时返回 False，交给模型判断。
        """
        letters = [node for node in nodes
                   if len((node.text or "").strip()) == 1
                   and (node.text or "").strip().upper() in "ABCDEFGH"
                   and node.h >= 25 and node.w <= 180]
        if len(letters) < 2:
            return False
        try:
            import io
            from collections import Counter
            from PIL import Image
        except Exception:
            return False
        try:
            image = Image.open(io.BytesIO(png)).convert("RGB")
        except Exception:
            return False
        lums: list[float] = []
        bg_lums: list[float] = []
        for node in letters:
            box = (max(0, node.x1), max(0, node.y1),
                   min(image.width, node.x2), min(image.height, node.y2))
            if box[2] <= box[0] or box[3] <= box[1]:
                continue
            pixels = list(image.crop(box).getdata())
            if not pixels:
                continue
            quant = [(r // 16 * 16, g // 16 * 16, b // 16 * 16) for r, g, b in pixels]
            bg = Counter(quant).most_common(1)[0][0]
            glyph = [p for p in pixels
                     if max(abs(p[i] - bg[i]) for i in range(3)) > 40]
            if not glyph:
                continue
            mean = [sum(p[i] for p in glyph) / len(glyph) for i in range(3)]
            lums.append(sum(mean) / 3)
            bg_lums.append(sum(bg) / 3)
        if len(lums) < 2:
            return False
        avg_bg = sum(bg_lums) / len(bg_lums)
        if avg_bg >= 110:
            return False
        threshold = max(sum(lums) / len(lums) + 25, avg_bg + 120)
        return any(lum >= threshold for lum in lums)

    def _apply(self, nodes: list[UiNode], data: dict, qtype: str) -> bool:
        try:
            if qtype == "judge":
                return self._tap_judge(nodes, self._answer_text(data))
            if qtype in ("blank", "short"):
                text = self._answer_text(data).replace("\n", " ").strip()
                if not text:
                    return False
                return self._fill_text(nodes, text)
            answers = self._answer_list(data)
            if not answers:
                return False
            return self._tap_options(nodes, answers, data.get("options") or [])
        except AdbError as exc:
            self._log(f"作答异常：{exc}")
            return False

    def _tap_options(self, nodes: list[UiNode], answers: list[str],
                     options: list[str] | None = None) -> bool:
        used: set[int] = set()
        tapped = 0
        for answer in answers:
            node = self._match_option(nodes, answer, used)
            if node is None:
                node = self._match_option_fallback(
                    nodes, answer, [str(option) for option in (options or [])], used
                )
            if node is None:
                self._log(f"屏幕上找不到选项「{answer[:18]}」，停止自动作答")
                return False
            used.add(id(node))
            if node.checked or node.selected:
                tapped += 1
                continue
            self._adb.tap(node.cx, node.cy)
            tapped += 1
            time.sleep(self._settle_s())
        return tapped > 0

    def _tap_judge(self, nodes: list[UiNode], answer: str) -> bool:
        answer = (answer or "").strip()
        want_true = any(word in answer for word in _TRUE_WORDS)
        want_false = any(word in answer for word in _FALSE_WORDS)
        if want_true == want_false:
            self._log(f"判断题答案不明确：{answer}")
            return False
        words = ("对", "正确", "是", "√", "真") if want_true else ("错", "错误", "否", "×", "假")
        best: UiNode | None = None
        for node in nodes:
            text = self._node_text(node)
            if not text or node.h < 40:
                continue
            core = self._norm(text)
            if core in words:
                best = node
                break
        if best is None:
            for node in nodes:
                text = self._node_text(node)
                if not text or node.h < 40:
                    continue
                core = self._norm(text)
                if any(core.startswith(word) and len(core) <= 6 for word in words):
                    best = node
                    break
        if best is None:
            self._log("屏幕上找不到判断题选项")
            return False
        self._adb.tap(best.cx, best.cy)
        time.sleep(self._settle_s())
        return True

    def _match_option(self, nodes: list[UiNode], answer: str,
                      used: set[int]) -> UiNode | None:
        target = self._norm(answer)
        if not target:
            return None
        max_len = int(self.quiz_cfg.get("option_max_len", 200))
        min_h = int(self.quiz_cfg.get("option_min_h", 40))
        best: UiNode | None = None
        best_score = 0.0
        for node in nodes:
            if id(node) in used:
                continue
            text = self._node_text(node)
            if not text or node.h < min_h or len(text) > max_len:
                continue
            core = self._norm(text)
            if not core:
                continue
            if core == target:
                score = 1.0
            elif len(target) <= 4:
                score = 0.85 if core.startswith(target) and len(core) <= 10 else 0.0
            elif target in core or core in target:
                score = 0.92
            else:
                score = difflib.SequenceMatcher(None, target, core).ratio()
            if score > best_score:
                best_score = score
                best = node
        if best is not None and best_score >= 0.6:
            return best
        return None

    def _find_edit(self, nodes: list[UiNode]) -> UiNode | None:
        classes = self.quiz_cfg.get("edit_class", ["EditText"])
        for cls in classes:
            for node in nodes:
                if cls in node.cls:
                    return node
        return None

    def _find_answer_entry(self, nodes: list[UiNode]) -> UiNode | None:
        edit = self._find_edit(nodes)
        if edit is not None:
            return edit
        for node in nodes:
            text = self._node_text(node)
            if node.clickable and text and any(word in text for word in _PLACEHOLDER_WORDS):
                return node
        return None

    def _answer_area_text(self, nodes: list[UiNode]) -> str:
        """作业页已填写后，答案区仍是 clickable TextView，只是占位文字被答案替换。"""
        submit_words = self.quiz_cfg.get("submit", ["提交作业", "交卷"])
        nav_words = (self.quiz_cfg.get("prev", ["上一题"])
                     + self.quiz_cfg.get("next", ["下一题"])
                     + self.quiz_cfg.get("card", ["题卡"]))
        for node in nodes:
            text = self._node_text(node)
            if not text or not node.clickable or node.h < 150 or len(text) < 2:
                continue
            if any(word in text for word in _PLACEHOLDER_WORDS):
                continue
            if any(word and word in text for word in submit_words):
                continue
            if any(word and word in text for word in nav_words):
                continue
            return text
        return ""

    def _find_confirm_text(self, nodes: list[UiNode],
                           words: list[str]) -> UiNode | None:
        for word in words:
            for node in nodes:
                if self._node_text(node) == word and node.h >= 25:
                    return node
        return None

    def _fill_text(self, nodes: list[UiNode], text: str) -> bool:
        entry = self._find_answer_entry(nodes)
        if entry is None:
            self._log("当前页面没有答案输入区")
            return False
        opened_editor = "EditText" not in entry.cls
        self._adb.tap(entry.cx, entry.cy)
        time.sleep(1.2 if opened_editor else 0.6)
        if opened_editor:
            fresh = self._adb.dump_nodes(retry=2)
            edit = self._find_edit(fresh)
            if edit is None:
                self._log("已点开答案输入区，但没有出现输入框")
                return False
            entry = edit
            self._adb.tap(entry.cx, entry.cy)
            time.sleep(0.6)
        if self._ime is None or not self._ime.enable_typing():
            self._log("ADBKeyboard 未就绪，无法写入中文")
            return False
        self._adb.input_text_b64(text)
        if not self._wait_edit_text(text[:6], 10.0):
            self._log("输入框里没有出现答案，可能输入失败")
            return False
        check = self._adb.dump_nodes(retry=2)
        if opened_editor:
            confirm = self._find_confirm_text(check, ["确定", "保存", "完成"])
            if confirm is not None:
                self._adb.tap(confirm.cx, confirm.cy)
                time.sleep(1.6)
                check = self._adb.dump_nodes(retry=2)
        box = self._find_edit(check)
        got = (box.text or "").strip() if box else self._answer_area_text(check)
        if text[:6] and text[:6] not in got:
            blob = text_blob(check)
            if text[:10] and text[:10] in blob:
                return True
            self._log("答案回读校验未通过，可能需要人工确认")
            return False
        return True

    def _wait_edit_text(self, prefix: str, timeout: float = 8.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            nodes = self._adb.dump_nodes(retry=2)
            box = self._find_edit(nodes)
            got = (box.text or "").strip() if box else ""
            if prefix and prefix in got:
                return True
            time.sleep(0.4)
        return False

    def _advance(self, index: int) -> str:
        retry_delay = self._poll_s()
        nodes = self._adb.dump_nodes(retry=2, retry_delay=retry_delay)
        next_words = self.quiz_cfg.get("next", ["下一题"])
        node, _ = find_any(nodes, next_words)
        if node is None:
            node, _ = find_any(nodes, next_words, use_desc=True)
        if node is None:
            # 长题目会把「下一题」折叠到下方：先滑一屏再找
            width, height = self._adb.window_size()
            self._adb.swipe(width // 2, int(height * 0.8),
                            width // 2, int(height * 0.32), 450)
            time.sleep(max(0.3, self._poll_s() * 2))
            nodes = self._adb.dump_nodes(retry=2, retry_delay=retry_delay)
            node, _ = find_any(nodes, next_words)
            if node is None:
                node, _ = find_any(nodes, next_words, use_desc=True)
        if node is None:
            self._log("没有找到「下一题」，按最后一题处理")
            return "last"

        key = GenericQuizRunner._question_key(nodes)
        progress = GenericQuizRunner._page_progress(nodes)
        self._adb.tap(node.cx, node.cy)
        deadline = time.time() + 6.0
        while time.time() < deadline:
            time.sleep(self._poll_s())
            fresh = self._adb.dump_nodes(retry=2, retry_delay=retry_delay)
            if not fresh:
                continue
            if self._handle_dialogs(fresh):
                continue
            page = self._detect(fresh)
            if page["submitted"]:
                return "submitted"
            new_progress = GenericQuizRunner._page_progress(fresh)
            if progress and new_progress and new_progress != progress:
                return "advanced"
            if page["ready"] and page["index"] and page["index"] != index:
                return "advanced"
            if page["ready"] and GenericQuizRunner._question_key(fresh) != key:
                return "advanced"
        self._log(f"点击「下一题」后题号仍是 {index}，按最后一题处理")
        return "last"

    # --- 暂停与继续 ---
    def _pause(self, message: str) -> None:
        self._set_state("needs_manual", message)
        self._wait_resume()

    def _wait_resume(self) -> None:
        self._resume.clear()
        while not self._stop.is_set():
            if self._resume.wait(timeout=0.5):
                return
        raise TaskStopped("用户停止")

    # --- 自动提交 ---
    def _submit(self) -> str:
        submit_words = self.quiz_cfg.get("submit", ["提交作业", "交卷"])
        confirm_words = self.quiz_cfg.get(
            "submit_confirm", ["确认提交", "确定提交", "确认交卷", "确定交卷", "确定", "确认"]
        )
        blocked_words = ("取消", "继续答题", "返回", "暂不", "再检查")
        # 「继续答题」是确认弹窗里的取消按钮，不能当成“还有未作答题目”的证据
        unsafe_words = [word for word in
                        self.quiz_cfg.get("unsafe_words", ["未作答", "未完成"])
                        if word != "继续答题"]
        tapped = False
        gone_streak = 0
        for attempt in range(10):
            if self._stop.is_set():
                raise TaskStopped("用户停止")
            nodes = self._adb.dump_nodes(retry=3, retry_delay=self._poll_s())
            blob = text_blob(nodes)
            if self._is_submitted(nodes):
                return "submitted"
            if self._submit_tapped and self._answer_page_gone(nodes):
                gone_streak += 1
                if gone_streak >= 2:
                    self._log("提交后页面已自动返回，按已提交处理")
                    return "submitted"
            else:
                gone_streak = 0
            if any(word and word in blob for word in unsafe_words):
                self._log(f"检测到未完成提示：{self._first_hit(blob, unsafe_words)}")
                return "blocked"
            confirm = self._find_confirm(nodes, confirm_words, blocked_words)
            if confirm is not None:
                self._log(f"提交确认弹窗：{(confirm.text or '').strip()[:20]}")
                self._adb.tap(confirm.cx, confirm.cy)
                time.sleep(self._poll_s())
                continue
            if not tapped:
                button = self._find_submit_button(nodes)
                if button is None and attempt == 0:
                    width, height = self._adb.window_size()
                    self._adb.swipe(width // 2, int(height * 0.8),
                                    width // 2, int(height * 0.25), 500)
                    time.sleep(self._poll_s())
                    continue
                if button is None:
                    if not self._vision_tried:
                        self._vision_tried = True
                        point = locate_submit_button(self._client, self._adb)
                        if point:
                            x, y, label = point
                            self._log(f"界面树没找到提交按钮，视觉定位到「{label}」")
                            self._adb.tap(x, y)
                            tapped = True
                            self._submit_tapped = True
                            time.sleep(self._poll_s())
                            continue
                    self._log("没有找到「提交作业/交卷」按钮")
                    return "unknown"
                self._log("点击「提交作业/交卷」")
                self._adb.tap(button.cx, button.cy)
                tapped = True
                self._submit_tapped = True
                time.sleep(self._poll_s())
                continue
            if find_any(nodes, submit_words)[0] is None:
                self._log("提交按钮已消失，等待结果页")
                time.sleep(self._poll_s())
                continue
            time.sleep(self._poll_s())
        return "unknown"

    @staticmethod
    def _first_hit(blob: str, words) -> str:
        for word in words:
            if word and word in blob:
                return word
        return ""

    @staticmethod
    def _find_confirm(nodes: list[UiNode], words: list[str],
                      blocked: tuple[str, ...]) -> UiNode | None:
        for word in words:
            for node in nodes:
                text = (node.text or "").strip()
                if text == word and node.h >= 25:
                    return node
        for word in words:
            for node in nodes:
                text = (node.text or "").strip()
                if word in text and node.h >= 25 and not any(b in text for b in blocked):
                    return node
        return None

    def _wait_submission(self) -> str:
        wait_min = float(self.ctx.cfg.get("timing.submit_wait_min", 30))
        poll = max(0.3, self._poll_s() * 2)
        if self._submit_tapped:
            wait_min = min(wait_min, float(self.timing.get("submit_auto_wait_min", 3)))
        self._set_state("awaiting_submit", "请在手机上点提交，程序会自动识别")
        deadline = time.time() + wait_min * 60
        gone_streak = 0
        while time.time() < deadline:
            if self._stop.is_set():
                raise TaskStopped("用户停止")
            nodes = self._adb.dump_nodes(retry=2, retry_delay=self._poll_s())
            if nodes and self._is_submitted(nodes):
                self._log("检测到已提交，任务完成")
                self._set_state("done", "已识别到提交状态")
                return "submitted"
            if self._submit_tapped and nodes and self._answer_page_gone(nodes):
                gone_streak += 1
                if gone_streak >= 2:
                    self._log("提交后页面已自动返回，按已提交处理")
                    self._set_state("done", "已提交（提交后页面自动返回）")
                    return "submitted"
            else:
                gone_streak = 0
            pkg, _ = self._adb.foreground()
            if pkg and pkg != self.package:
                self._log("已离开知到，提交状态未知")
                return "left"
            time.sleep(poll)
        return "timeout"

    # --- 文本工具 ---
    @staticmethod
    def _norm(text: str) -> str:
        core = _LABEL_RE.sub("", text or "")
        return _PUNCT_RE.sub("", core)
