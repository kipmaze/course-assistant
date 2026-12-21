"""通用答题流水线：任意 App / 任意平台，只要屏幕上有题就能作答。

边界：
1. 不绑定包名，只处理手机当前前台页面；用户自己把题目打开。
2. 选项顺序未知，模型只给选项原文，一律按屏幕文字匹配，绝不按字母硬记。
3. 平台没有统一的题号，靠页面文本指纹判断是否翻页成功。
4. 特殊题型或低置信度会暂停等人；答完可按开关自动提交。
5. 已经作答的题只跳过不覆盖；连续识别不到题目会暂停。
"""

from __future__ import annotations

import difflib
import hashlib
import re
import threading
import time

from ..ai.client import ChatClient, ModelError
from ..ai.pricing import resolve_cost
from ..ai.prompts import SYSTEM_GENERIC_QUIZ, user_generic_quiz
from ..device.adb import Adb, AdbError
from ..device.ime import ImeManager
from ..device.ui import UiNode, find_any, text_blob
from ..vision.screen import Screen
from .context import Context
from .errors import TaskStopped
from .ui_locate import locate_submit_button

_TYPE_RE = re.compile(
    r"(不定项选择题|判断题|单选题|多选题|填空题|问答题|简答题|计算题|论述题)"
)
_LABEL_RE = re.compile(r"^\s*[A-Ha-h]\s*[.、．:：)）]\s*")
# 选项前缀：A. / A、 / A） 或 “A 文本”（WebView 常用空格分隔）
_OPTION_RE = re.compile(r"^\s*[A-Ha-h](?:\s*[.、．:：)）]\s*|\s+)\S+")
# 逗号夹在数字中间时是千分位（如 577,000），不能当多选分隔符
_SPLIT_RE = re.compile(r"[、;；\n]+|(?<!\d)[,，]|[,，](?!\d)")
_PUNCT_RE = re.compile(r"[\s。，、；：！？,.!?;:~～\-—_（）()【】\[\]\"'“”‘’]+")
_PLACEHOLDER_WORDS = (
    "在此输入你的答案", "请输入答案", "请输入你的答案", "作答区",
    "请输入", "请填写", "请作答", "输入答案", "点击输入", "点击此处",
    "写答案", "填写答案",
)

_QTYPE_WORDS = ("单选题", "多选题", "判断题", "填空题", "问答题", "简答题",
                "计算题", "论述题", "不定项选择题")
_NEXT_WORDS = ("下一题", "下一頁", "下一页", "下一步", "下一道题", "下一道",
               "继续做题", "继续作答")
_SUBMIT_WORDS = ("交卷", "提交作业", "提交试卷", "立即交卷", "交卷并提交",
                 "提交答案", "提交", "完成提交", "保存并提交")
_SUBMIT_CONFIRM = ("确认交卷", "确定交卷", "继续交卷", "确认提交", "确定提交",
                   "确认", "确定")
_TRUE_WORDS = ("正确", "对", "是", "√", "真")
_FALSE_WORDS = ("错误", "错", "否", "×", "假")

# 提交时平台提示“还有题没做完”的常见写法：检测到就停止自动提交，绝不点确认
_UNFINISHED_RES = (
    re.compile(r"未作答"),
    re.compile(r"未答完"),
    re.compile(r"未做完"),
    re.compile(r"没(?:有)?(?:作答|做完|答完)"),
    re.compile(r"(?:还|尚)有?\s*\d+\s*(?:道|题|个)?\s*题?\s*(?:未|没)"),
    re.compile(r"(?:还|尚)有[^。\n]{0,12}(?:未|没(?:有)?)(?:作答|答|做|完成)"),
)

# 翻页时短暂出现、不能算作“题目变化”的提示文字
_TRANSIENT_RES = re.compile(
    r"(最后一题|已到最后一|已经是最后|不能继续|请稍候|请稍后|加载中|正在加载|网络异常|提交成功|已提交)"
)

# 题号：第 N 题；整段文本就是 N/M 时才当作进度（避免把题干里的分数当题号）
_QNUM_RE = re.compile(r"第\s*(\d{1,3})\s*题")
_PROGRESS_RE = re.compile(
    r"\s*(?:(?:进度|题号|第)\s*[:：]?\s*)?"
    r"(\d{1,3})\s*[/／]\s*(\d{1,3})\s*(?:题|页)?\s*"
)

# 页面指纹里要去掉的动态内容：倒计时、题号、页码，避免每秒变化被当成翻页
_SIG_STRIP = (
    re.compile(r"\d{1,3}\s*:\s*\d{2}"),
    re.compile(r"第\s*\d+\s*题"),
    re.compile(r"\d+\s*[/／]\s*\d+"),
    re.compile(r"^\s*\d{1,3}\s*$"),
    re.compile(r"剩余\s*\d+\s*秒"),
    re.compile(r"剩余\s*\d+\s*分\s*\d+\s*秒"),
    re.compile(r"倒计时\s*[:：]?\s*\d+"),
)


class GenericQuizRunner:
    def __init__(self, ctx: Context):
        self.ctx = ctx
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._resume = threading.Event()
        self._adb: Adb | None = None
        self._screen: Screen | None = None
        self._ime: ImeManager | None = None
        self._client: ChatClient | None = None
        self._task_id = 0
        self._state = "idle"
        self._limit = 0
        self._min_conf = 0.5
        self._answered = 0
        self._last_answer = ""
        self._auto_submit = False
        self._submit_tapped = False
        self._vision_tried = False
        self._start_pkg = ""
        self._submit_box: tuple[int, int, int, int] | None = None
        self._wrong_budget = 0.0
        self._page_progress_now: tuple[int, int] | None = None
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
        self._submit_tapped = False
        self._vision_tried = False
        self._answer_seq = 0
        self._wrong_budget = 0.0
        self._page_progress_now = None
        self._submit_box = None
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
        self.ctx.bus.publish("generic.log", text=text)

    def _set_state(self, state: str, message: str = "", **extra) -> None:
        self._state = state
        self.ctx.bus.publish("generic.state", state=state, message=message, **extra)

    def _poll_s(self) -> float:
        """截图/界面判断间隔，可在设置页调整；默认 250ms。"""
        try:
            ms = int(self.ctx.cfg.get("generic.poll_ms", 250))
        except (TypeError, ValueError):
            ms = 250
        return max(0.1, min(2.0, ms / 1000))

    def _settle_s(self) -> float:
        """点击选项后的短暂等待，默认 150ms；足够快又不至于丢点击。"""
        try:
            ms = int(self.ctx.cfg.get("generic.answer_settle_ms", 150))
        except (TypeError, ValueError):
            ms = 150
        return max(0.05, min(2.0, ms / 1000))

    def _answer_delay_s(self) -> float:
        """识别出答案后、真正点选前的等待，默认 0（立即作答）。"""
        try:
            ms = int(self.ctx.cfg.get("generic.answer_delay_ms", 0))
        except (TypeError, ValueError):
            ms = 0
        return max(0.0, min(2.0, ms / 1000))

    def _wait_change(self, before: list[UiNode], timeout: float = 2.0) -> bool:
        """点击后快速轮询：页面文本指纹一变就返回，不再固定等很久。"""
        base = self._signature(before)
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(self._poll_s())
            fresh = self._adb.dump_nodes(retry=2)
            if fresh and self._signature(fresh) != base:
                return True
        return False

    @staticmethod
    def _has_unfinished(nodes: list[UiNode]) -> bool:
        """只在短文本/按钮里找未完成提示，且要求同时存在弹窗按钮。"""
        texts = [(node.text or "").strip() for node in nodes
                 if node.text and len(node.text.strip()) <= 60]
        hint = any(any(pattern.search(text) for pattern in _UNFINISHED_RES)
                   for text in texts)
        if not hint:
            return False
        buttons = ("取消", "继续答题", "返回修改", "继续做题", "确定", "确认", "是")
        return any(text in buttons for text in texts)

    # --- 主流程 ---
    def _run(self) -> None:
        self._set_state("running", "正在准备")
        try:
            self._ensure_ready()
            page = self._wait_page()
            if page["submitted"]:
                self._log("当前页面已是提交后的状态，无需作答")
                self._set_state("done", "该页面已提交")
                self.ctx.store.finish_task(self._task_id, "done", "已提交")
                return

            outcome = self._answer_loop()
            if outcome == "submitted":
                self._set_state("done", "已检测到提交状态")
                self.ctx.store.finish_task(
                    self._task_id, "done",
                    f"成功作答 {self._answered} 题，已提交",
                )
                return
            if outcome == "limit":
                self.ctx.store.finish_task(
                    self._task_id, "aborted",
                    f"成功作答 {self._answered} 题，达到本次上限",
                )
                return
            if outcome != "finished":
                self.ctx.store.finish_task(
                    self._task_id, "aborted",
                    f"成功作答 {self._answered} 题，任务停止",
                )
                return

            # 题号显示还有后续题目时不能自动交卷，防止只答一题就提交
            progress = self._page_progress_now
            if self._auto_submit and progress and progress[0] < progress[1]:
                self._log(
                    f"题号显示 {progress[0]}/{progress[1]}，还有后续题目，已停止自动提交"
                )
                self._set_state(
                    "needs_manual",
                    "题号显示还有后续题目，请检查是否漏翻页后再提交",
                )
                self.ctx.store.finish_task(
                    self._task_id, "aborted",
                    f"成功作答 {self._answered} 题，题号显示还有后续题目，未自动提交",
                )
                return

            # 最后一题已处理完
            if self._auto_submit:
                self._log("题目已答完，开始自动提交")
                self._set_state("submitting", "已答完，正在自动提交")
                result = self._submit()
                if result == "submitted":
                    self._log("自动提交成功")
                    self._set_state("done", "已自动提交")
                    self.ctx.store.finish_task(
                        self._task_id, "done",
                        f"成功作答 {self._answered} 题，自动提交",
                    )
                    return
                if result == "blocked":
                    self._log("检测到有未作答题目，已停止自动提交；请手动处理")
                    self._set_state(
                        "needs_manual",
                        "有题目未作答，已停止自动提交；请手动完成后提交",
                    )
                    self.ctx.store.finish_task(
                        self._task_id, "aborted",
                        f"成功作答 {self._answered} 题，自动提交被拦截（有未作答题目）",
                    )
                    return
                else:
                    self._log("自动提交没有得到确认，已停止；请在手机上手动提交")
                    self._set_state("needs_manual", "自动提交未确认，请在手机上手动提交")
            else:
                self._set_state("awaiting_submit", "已到最后一题，请在手机上手动提交")

            outcome = self._wait_submission()
            if outcome == "submitted":
                self.ctx.store.finish_task(
                    self._task_id, "done",
                    f"成功作答 {self._answered} 题，用户已提交",
                )
            elif outcome == "left":
                self.ctx.store.finish_task(
                    self._task_id, "aborted",
                    f"成功作答 {self._answered} 题，已离开题目页面",
                )
            else:
                self.ctx.store.finish_task(
                    self._task_id, "aborted",
                    f"成功作答 {self._answered} 题，等待提交超时",
                )
        except TaskStopped as exc:
            self._log(f"任务停止：{exc}")
            self._set_state("stopped", str(exc))
            self.ctx.store.finish_task(self._task_id, "aborted", str(exc))
        except (AdbError, ModelError, RuntimeError) as exc:
            self._log(f"任务失败：{exc}")
            self._set_state("error", str(exc))
            self.ctx.store.finish_task(self._task_id, "failed", str(exc))
        except Exception as exc:  # noqa: BLE001 - 兜底，避免线程静默退出
            self.ctx.logger.exception("通用答题异常")
            self._set_state("error", f"未预期异常：{exc}")
            self.ctx.store.finish_task(self._task_id, "failed", f"未预期异常：{exc}")
        finally:
            if self._ime:
                self._ime.restore()
            self._flush_usage()
            self.ctx.bus.publish("generic.finished", task_id=self._task_id)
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
        started = time.time()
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
            "generic", "通用答题", "auto", self._limit
        )
        # 前台包名等提交时再查，启动阶段少一次 adb 调用
        self._log(f"准备完成（{int((time.time() - started) * 1000)}ms），开始识别题目")
        self._set_state("waiting_page", "正在读取手机屏幕，请确保已解锁并停在题目页")

    # --- 页面识别 ---
    def _wait_page(self) -> dict:
        wait_min = float(self.ctx.cfg.get("timing.page_wait_min", 10))
        poll = max(0.12, self._poll_s())
        deadline = time.time() + wait_min * 60
        announced = False
        empty_streak = 0
        last_note = 0.0
        while time.time() < deadline:
            if self._stop.is_set():
                raise TaskStopped("用户停止")
            nodes = self._adb.dump_nodes(retry=2, retry_delay=self._poll_s())
            if not nodes:
                empty_streak += 1
                if time.time() - last_note >= 6:
                    last_note = time.time()
                    self._set_state(
                        "waiting_page",
                        "没有读到题目界面：请解锁手机并停在题目页（黑屏/加载中也会这样）",
                    )
                    self._log(
                        f"等待题目页中（已尝试 {empty_streak} 次）：未读到界面节点，"
                        "请确认手机已解锁、题目已加载完成"
                    )
                time.sleep(poll)
                continue
            empty_streak = 0
            if self._handle_dialogs(nodes):
                continue
            if self._is_submitted(nodes):
                return {"submitted": True}
            if self._looks_like_question(nodes):
                self._log("已识别到题目页面，开始自动作答")
                return {"submitted": False}
            if not announced:
                self._set_state(
                    "waiting_page",
                    "请把要作答的题目停在屏幕上；看到题目后会自动开始",
                )
                announced = True
            time.sleep(poll)
        raise TaskStopped("等待题目页超时，请确认当前屏幕已经打开一道题")

    @staticmethod
    def _looks_like_question(nodes: list[UiNode]) -> bool:
        blob = text_blob(nodes)
        if any(word in blob for word in _QTYPE_WORDS):
            return True
        if len(GenericQuizRunner._option_nodes(nodes)) >= 2:
            return True
        has_next = any(word in blob for word in _NEXT_WORDS)
        has_submit = any(word in blob for word in _SUBMIT_WORDS)
        has_edit = any("EditText" in node.cls for node in nodes)
        return has_next and (has_submit or has_edit)

    @staticmethod
    def _node_text(node: UiNode) -> str:
        """WebView 平台的选项常写在 content-desc 里，取更长的那个。"""
        text = (node.text or "").strip()
        desc = (node.desc or "").strip()
        return desc if len(desc) > len(text) else text

    @staticmethod
    def _option_nodes(nodes: list[UiNode]) -> list[UiNode]:
        found: list[UiNode] = []
        for node in nodes:
            text = GenericQuizRunner._node_text(node)
            if not text or node.h < 20:
                continue
            if _OPTION_RE.match(text) and len(text) <= 220:
                found.append(node)
                continue
            if (len(text) == 1 and text.upper() in "ABCDEFGH"
                    and node.w <= 180 and node.h >= 20):
                found.append(node)
        return found

    def _is_submitted(self, nodes: list[UiNode]) -> bool:
        blob = text_blob(nodes)
        strong = ("提交成功", "交卷成功", "已交卷", "待批阅", "已批阅",
                  "已提交", "成绩已发布", "考试已结束")
        if any(word in blob for word in strong):
            return True
        weak = ("已完成", "查看详情", "查看试卷", "重做", "重新作答")
        if not any(word in blob for word in weak):
            return False
        if self._find_submit_button(nodes) is not None:
            return False
        if find_any(nodes, _NEXT_WORDS)[0] is not None:
            return False
        if self._find_edit(nodes) is not None:
            return False
        return True

    def _answer_page_gone(self, nodes: list[UiNode]) -> bool:
        """提交后页面是否已经离开答题页（常见于交完自动返回）。"""
        if not nodes:
            return False
        blob = text_blob(nodes)
        if any(word in blob for word in _QTYPE_WORDS):
            return False
        if any(word in blob for word in
               ("确认交卷", "确定交卷", "确认提交", "确定提交", "继续答题", "取消")):
            return False
        if self._find_submit_button(nodes) is not None:
            return False
        if find_any(nodes, _NEXT_WORDS)[0] is not None:
            return False
        if self._find_edit(nodes) is not None:
            return False
        return True

    @staticmethod
    def _signature(nodes: list[UiNode]) -> str:
        parts: list[str] = []
        for node in nodes:
            if node.h < 20:
                continue
            text = f"{node.text or ''}|{node.desc or ''}"
            for pattern in _SIG_STRIP:
                text = pattern.sub("", text)
            text = text.strip("| \t")
            if text:
                parts.append(text)
        return hashlib.md5("\n".join(parts).encode("utf-8", "ignore")).hexdigest()

    @classmethod
    def _question_key(cls, nodes: list[UiNode]) -> str:
        """题目本体指纹：选项 + 全部正文 + 页面题号，忽略按钮和临时 toast。"""
        option_texts: list[str] = []
        for node in cls._option_nodes(nodes):
            text = cls._clean_text(cls._node_text(node))
            if text:
                option_texts.append(text)
        option_set = set(option_texts)
        body_texts: list[str] = []
        for node in nodes:
            text = cls._clean_text(cls._node_text(node))
            if len(text) < 6 or text in option_set:
                continue
            if len(text) <= 24 and _TRANSIENT_RES.search(text):
                continue
            body_texts.append(text)
        parts = sorted(set(option_texts)) + sorted(set(body_texts))
        number = cls._page_number(nodes)
        if number:
            parts.append(f"#{number}")
        body = "\n".join(parts)
        if not body:
            return cls._signature(nodes)
        return hashlib.md5(body.encode("utf-8", "ignore")).hexdigest()

    @staticmethod
    def _page_number(nodes: list[UiNode]) -> str:
        """读取屏幕上的题号（第 N 题 / N/M），用来快速确认是否真的翻页。"""
        for node in nodes:
            text = GenericQuizRunner._node_text(node)
            if not text or len(text) > 24:
                continue
            match = _QNUM_RE.search(text)
            if match:
                return match.group(1)
            match = _PROGRESS_RE.fullmatch(text)
            if match:
                return f"{match.group(1)}/{match.group(2)}"
        return ""

    @staticmethod
    def _page_progress(nodes: list[UiNode]) -> tuple[int, int] | None:
        """读取 N/M 形式的进度，用来防止还没到最后一题就自动交卷。"""
        for node in nodes:
            text = GenericQuizRunner._node_text(node)
            if not text or len(text) > 24:
                continue
            match = _PROGRESS_RE.fullmatch(text)
            if match:
                return int(match.group(1)), int(match.group(2))
        return None

    @staticmethod
    def _clean_text(text: str) -> str:
        text = (text or "").strip()
        for pattern in _SIG_STRIP:
            text = pattern.sub("", text)
        return text.strip("| \t")

    @staticmethod
    def _type_word(nodes: list[UiNode]) -> str:
        for node in nodes:
            text = GenericQuizRunner._node_text(node)
            if not text or len(text) > 30:
                continue
            match = _TYPE_RE.search(text)
            if match:
                return match.group(1)
        return ""

    def _handle_dialogs(self, nodes: list[UiNode]) -> bool:
        for word in ("我知道了", "知道了", "以后再说", "下次再说", "暂不更新"):
            node, _ = find_any(nodes, [word])
            if node is not None and node.h >= 25:
                self._adb.tap(node.cx, node.cy)
                self._log(f"关闭提示：{word}")
                time.sleep(1.0)
                return True
        return False

    # --- 作答 ---
    def _answer_loop(self) -> str:
        index = 0
        empty_streak = 0
        processed: set[str] = set()
        repeat_hits = 0
        while not self._stop.is_set():
            t_dump = time.time()
            nodes = self._adb.dump_nodes(retry=3, retry_delay=self._poll_s())
            dump_ms = int((time.time() - t_dump) * 1000)
            if not nodes:
                time.sleep(max(0.3, self._poll_s() * 2))
                continue
            if self._handle_dialogs(nodes):
                continue
            if self._is_submitted(nodes):
                self._log("检测到已提交，结束作答")
                return "submitted"
            if not self._looks_like_question(nodes):
                time.sleep(max(0.3, self._poll_s() * 2))
                continue

            self._page_progress_now = self._page_progress(nodes)
            key = self._question_key(nodes)
            if key in processed:
                # 同一题又出现：先等一下再确认，避免把翻页动画误判成重复
                time.sleep(max(0.15, self._poll_s()))
                fresh = self._adb.dump_nodes(retry=2)
                if fresh is None or not self._looks_like_question(fresh):
                    continue
                fresh_key = self._question_key(fresh)
                if fresh_key == key:
                    repeat_hits += 1
                    self._log("页面仍停在同一题，尝试翻页")
                    if repeat_hits >= 2:
                        self._log("多次翻页都没有变化，按最后一题处理")
                        return "finished"
                    outcome = self._advance(nodes)
                    if outcome != "advanced":
                        return self._finish_outcome(outcome)
                    continue
                nodes = fresh
                key = fresh_key
            repeat_hits = 0

            index += 1
            max_questions = int(self.ctx.cfg.get("guard.max_questions", 60))
            if index > max_questions:
                raise TaskStopped(f"题号 {index} 超过安全上限 {max_questions}")
            self._set_state("answering", f"正在作答第 {index} 题")
            try:
                t_shot = time.time()
                shot = self._screen.capture(f"gq{index}")
                shot_ms = int((time.time() - t_shot) * 1000)
                if self._screen.is_blank(shot.png):
                    index -= 1
                    self._blank_streak += 1
                    if self._blank_streak >= 12:
                        self._blank_streak = 0
                        self._pause("屏幕一直黑屏或加载中，请检查手机网络、解锁屏幕，"
                                    "重新打开题目页后点「继续」")
                    else:
                        self._log("屏幕是黑屏或加载中，暂不识别，等待题目显示")
                        time.sleep(max(0.5, self._poll_s() * 3))
                    continue
                self._blank_streak = 0
                # 明显的已作答页面直接跳过，不再调用 AI：整场复刷时速度提升最明显
                if self._looks_answered(nodes, shot.png):
                    self._publish_node_preview(index, nodes)
                    self._log(f"第 {index} 题已作答，跳过不覆盖（未调用 AI）")
                    self._publish_progress(index)
                    processed.add(key)
                    outcome = self._advance(nodes)
                    if outcome != "advanced":
                        return self._finish_outcome(outcome)
                    continue
                t_ai = time.time()
                data = self._ask(index, self._type_word(nodes), shot.png,
                                 text_blob(nodes))
                ai_ms = int((time.time() - t_ai) * 1000)
            except ModelError as exc:
                self._log(f"第 {index} 题识别失败：{exc}")
                processed.add(key)
                self._pause("识别失败，请手动完成本题（不要自己翻页），完成后点「继续」")
                outcome = self._advance(nodes)
                if outcome != "advanced":
                    return self._finish_outcome(outcome)
                continue

            if not bool(data.get("has_question", True)):
                index -= 1
                empty_streak += 1
                self._log("当前页面没有识别到题目")
                if empty_streak >= 5:
                    self._pause("识别不到题目，请手动把题目显示出来，然后点「继续」")
                    empty_streak = 0
                else:
                    time.sleep(max(0.3, self._poll_s() * 2))
                continue
            empty_streak = 0
            processed.add(key)

            qtype = str(data.get("type", "")).strip().lower()
            if qtype not in ("single", "multiple", "judge", "blank", "short",
                             "unsupported"):
                qtype = "unsupported"
            answer_text = self._answer_text(data)
            confidence = self._safe_float(data.get("confidence"))
            self._last_answer = answer_text

            if self._detect_answered(nodes, data, shot.png):
                self._publish_ai_question(
                    index, data, qtype,
                    f"{answer_text}（此题已作答，自动跳过）", confidence,
                )
                self._log(f"第 {index} 题已作答，跳过不覆盖")
                self._publish_progress(index)
                outcome = self._advance(nodes)
                if outcome != "advanced":
                    return self._finish_outcome(outcome)
                continue

            if qtype == "unsupported":
                self._publish_ai_question(index, data, qtype, answer_text, confidence)
                self._log(f"第 {index} 题是特殊题型，需要人工处理")
                self._pause(f"第 {index} 题是特殊题型，"
                            "请在本页手动完成（不要自己翻页），完成后点「继续」")
                outcome = self._advance(nodes)
                if outcome != "advanced":
                    return self._finish_outcome(outcome)
                continue

            if qtype in ("single", "multiple", "judge") and confidence < self._min_conf:
                self._publish_ai_question(index, data, qtype, answer_text, confidence)
                self._log(f"第 {index} 题置信度 {confidence:.2f} 低于阈值")
                self._pause(
                    f"第 {index} 题置信度 {confidence:.2f} 偏低，"
                    "答案见右侧，核对完点「继续」"
                )
                outcome = self._advance(nodes)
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
            self._publish_ai_question(
                index, data, qtype, actual_answer, confidence,
                explanation=explanation,
            )

            delay = self._answer_delay_s()
            if delay:
                time.sleep(delay)

            started = time.time()
            ok = self._apply(nodes, apply_data, qtype, shot.png)
            if not ok:
                # 点选失败时再确认一次：有些平台答过之后选项会收起/变灰，
                # 界面树匹配不到，但其实已经作答，不能误报失败。
                fresh = self._adb.dump_nodes(retry=2)
                if fresh and self._looks_answered(fresh, shot.png):
                    self._log(f"第 {index} 题页面已是作答状态，按已作答处理")
                    ok = True
            elapsed = int((time.time() - started) * 1000)
            self.ctx.store.add_question(
                self._task_id, index, 0, qtype, str(data.get("stem", "")),
                str(data.get("options", "")), actual_answer,
                explanation, confidence,
                "answered" if ok else "failed", elapsed,
            )
            if not ok:
                self._log(f"第 {index} 题自动作答失败")
                self._pause(f"第 {index} 题自动作答失败，"
                            "请在本页手动完成（不要自己翻页），完成后点「继续」")
                outcome = self._advance(nodes)
                if outcome != "advanced":
                    return self._finish_outcome(outcome)
                continue

            self._answered += 1
            self._publish_progress(index)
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
            outcome = self._advance(nodes)
            adv_ms = int((time.time() - t_adv) * 1000)
            self._log(
                f"第 {index} 题节奏：抓界面 {dump_ms}ms · 截图 {shot_ms}ms · "
                f"识别 {ai_ms}ms · 作答 {elapsed}ms · 翻页 {adv_ms}ms"
            )
            if outcome != "advanced":
                return self._finish_outcome(outcome)
        raise TaskStopped("用户停止")

    def _publish_ai_question(self, index: int, data: dict, qtype: str,
                             answer: str, confidence: float,
                             explanation: str | None = None) -> None:
        self.ctx.bus.publish(
            "generic.question",
            index=index, qtype=qtype,
            stem=str(data.get("stem", "")),
            options=data.get("options") or [],
            answer=answer,
            explanation=(
                str(data.get("explanation", ""))
                if explanation is None else explanation
            ),
            confidence=confidence,
        )

    def _publish_node_preview(self, index: int, nodes: list[UiNode]) -> None:
        """跳过已作答题时，用界面文字更新预览，避免预览停在上一题。"""
        options = [self._clean_text(self._node_text(node))
                   for node in self._option_nodes(nodes)]
        options = [option for option in options if option]
        option_set = set(options)
        stem = ""
        for node in nodes:
            text = self._clean_text(self._node_text(node))
            if len(text) >= 4 and text not in option_set:
                stem = text
                break
        self.ctx.bus.publish(
            "generic.question",
            index=index, qtype=self._type_word(nodes) or "unknown",
            stem=stem,
            options=options,
            answer="（此题已作答，自动跳过）",
            explanation="",
            confidence=1.0,
        )

    def _publish_progress(self, index: int) -> None:
        self.ctx.bus.publish("generic.progress", index=index, answered=self._answered)

    @staticmethod
    def _finish_outcome(outcome: str) -> str:
        if outcome == "submitted":
            return "submitted"
        if outcome == "limit":
            return "limit"
        return "finished"

    def _ask(self, index: int, type_word: str, png: bytes,
             text_context: str = "") -> dict:
        last_error: Exception | None = None
        for _ in range(2):
            try:
                data = self._client.ask_json(
                    SYSTEM_GENERIC_QUIZ, user_generic_quiz(index, type_word), png,
                    text_context=text_context,
                )
                if not isinstance(data, dict):
                    raise ModelError("模型返回不是 JSON 对象")
                if not isinstance(data.get("options"), list):
                    data["options"] = []
                return data
            except ModelError as exc:
                last_error = exc
                self._log(f"第 {index} 题识别失败，重试：{exc}")
                time.sleep(1.0)
        raise ModelError(f"第 {index} 题连续两次失败：{last_error}")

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
            # 选项原文本身可能含顿号，整段能对上一个选项时不要拆分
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

    def _looks_answered(self, nodes: list[UiNode], png: bytes = b"") -> bool:
        """不依赖模型，直接从界面树/截图判断这一题是否已经作答过。"""
        if any(node.checked or node.selected for node in nodes):
            return True
        edit = self._find_edit(nodes)
        if edit is not None:
            text = (edit.text or "").strip()
            # 有输入框且为空，说明这道填空/问答还没作答，必须继续填
            return bool(text) and not any(
                word in text for word in _PLACEHOLDER_WORDS
            )
        blob = text_blob(nodes)
        if any(word in blob for word in ("正确答案", "已作答")):
            return True
        if png and self._has_selected_option(png, nodes):
            return True
        return False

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
            correct_norms = {self._norm(item) for item in correct}
            candidates = [option for option in options
                          if self._norm(option) not in correct_norms]
            if candidates:
                if qtype == "multiple" and len(correct) >= 2:
                    wrong = correct[:-1] + [candidates[0]]
                else:
                    wrong = [candidates[0]]
        if wrong is None:
            return None
        self._wrong_budget -= 1.0
        return wrong

    def _detect_answered(self, nodes: list[UiNode], data: dict,
                         png: bytes = b"") -> bool:
        if self._looks_answered(nodes, png):
            return True
        # 模型看到勾选/高亮时也算已答：不再要求很高的置信度，避免漏判后重复点选
        answered = data.get("answered")
        if answered is True and self._safe_float(data.get("confidence")) >= 0.35:
            return True
        return False

    def _has_selected_option(self, png: bytes, nodes: list[UiNode]) -> bool:
        """部分平台不暴露 checked/selected：深色主题下已选选项的字母会变亮。

        取选项字母区域，算字形像素平均亮度；明显高于其它选项的判为已选。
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

    def _apply(self, nodes: list[UiNode], data: dict, qtype: str,
               png: bytes = b"") -> bool:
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
        words = ("对", "正确", "是", "√", "真") if want_true else (
            "错", "错误", "否", "×", "假")
        best: UiNode | None = None
        for node in nodes:
            text = self._node_text(node)
            if not text or node.h < 30:
                continue
            core = self._norm(text)
            if core in words:
                best = node
                break
        if best is None:
            for node in nodes:
                text = self._node_text(node)
                if not text or node.h < 30:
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
        best: UiNode | None = None
        best_score = 0.0
        for node in nodes:
            if id(node) in used:
                continue
            text = self._node_text(node)
            if not text or node.h < 30 or len(text) > 220:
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
        target = GenericQuizRunner._norm(answer)
        if not target:
            return -1
        best = -1
        best_score = 0.0
        for index, option in enumerate(options):
            core = GenericQuizRunner._norm(option)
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
            text = GenericQuizRunner._node_text(node).strip().upper()
            if text == letter and node.w <= 200 and node.h >= 20:
                return node
        return None

    def _find_edit(self, nodes: list[UiNode]) -> UiNode | None:
        for node in nodes:
            if "EditText" in node.cls:
                return node
        return None

    def _find_answer_entry(self, nodes: list[UiNode]) -> UiNode | None:
        edit = self._find_edit(nodes)
        if edit is not None:
            return edit
        for node in nodes:
            text = (node.text or "").strip()
            if node.clickable and text and any(word in text for word in _PLACEHOLDER_WORDS):
                return node
        return None

    def _answer_area_text(self, nodes: list[UiNode]) -> str:
        """已填写后答案区可能仍是 clickable TextView，只是占位文字被答案替换。"""
        for node in nodes:
            text = (node.text or "").strip()
            if not text or not node.clickable or node.h < 150 or len(text) < 2:
                continue
            if any(word in text for word in _PLACEHOLDER_WORDS):
                continue
            if any(word in text for word in _SUBMIT_WORDS):
                continue
            if any(word in text for word in _NEXT_WORDS):
                continue
            return text
        return ""

    @staticmethod
    def _find_confirm_text(nodes: list[UiNode], words: list[str]) -> UiNode | None:
        for word in words:
            for node in nodes:
                if (node.text or "").strip() == word and node.h >= 25:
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

    def _advance(self, nodes: list[UiNode]) -> str:
        # 重新抓一屏：答题后「下一题」可能变成「交卷」，不能按旧坐标点
        before = self._adb.dump_nodes(retry=2, retry_delay=self._poll_s()) or nodes
        node = self._find_next(before)
        if node is None:
            # 长题目会把「下一题」折叠到屏幕下方：先滑一屏再找，避免把同一题当新题
            width, height = self._adb.window_size()
            self._adb.swipe(width // 2, int(height * 0.8),
                            width // 2, int(height * 0.32), 450)
            time.sleep(max(0.3, self._poll_s() * 2))
            after = self._adb.dump_nodes(retry=2, retry_delay=self._poll_s())
            if after:
                self._handle_dialogs(after)
                before = after
                node = self._find_next(after)
        if node is None:
            self._log("没有找到「下一题」，按最后一题处理")
            return "last"

        number = self._page_number(before)
        current = self._question_key(before)
        self._adb.tap(node.cx, node.cy)
        deadline = time.time() + 6.0
        while time.time() < deadline:
            time.sleep(self._poll_s())
            fresh = self._adb.dump_nodes(retry=2, retry_delay=self._poll_s())
            if not fresh:
                continue
            if self._handle_dialogs(fresh):
                continue
            if self._is_submitted(fresh):
                return "submitted"
            if number:
                new_number = self._page_number(fresh)
                if new_number and new_number != number:
                    return "advanced"
            if self._question_key(fresh) != current:
                return "advanced"
        self._log("点击「下一题」后页面没有变化，按最后一题处理")
        return "last"

    @staticmethod
    def _find_next(nodes: list[UiNode]) -> UiNode | None:
        """只认短文本的翻页按钮；优先屏幕最下方的那个，避免点到题干里的“下一题”。"""
        candidates: list[UiNode] = []
        for node in nodes:
            text = f"{node.text or ''}\n{node.desc or ''}".strip()
            if not text or len(text) > 12 or node.h < 20:
                continue
            if any(word in text for word in _NEXT_WORDS):
                candidates.append(node)
        if not candidates:
            return None
        return max(candidates, key=lambda node: node.y2)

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

    def fill_last_answer(self) -> bool:
        """把最近一次答案写入手机输入框（大题用，提交仍由用户点）。"""
        if not self._last_answer:
            return False
        adb = self.ctx.ensure_adb()
        ime = ImeManager(adb, self.ctx.cfg.get("ime.input", ""),
                         self.ctx.cfg.get("ime.fallback_restore", ""))
        try:
            nodes = adb.dump_nodes(retry=3)
            edit = None
            for node in nodes:
                if "EditText" in node.cls:
                    edit = node
                    break
            if edit is None:
                self._log("当前页面没有输入框")
                return False
            adb.tap(edit.cx, edit.cy)
            time.sleep(0.8)
            if not ime.enable_typing():
                self._log("ADBKeyboard 未就绪")
                return False
            adb.input_text_b64(self._last_answer.replace("\n", " "))
            time.sleep(0.8)
            self._log("答案已填入输入框，请自行检查后提交")
            return True
        except AdbError as exc:
            self._log(f"填入失败：{exc}")
            return False
        finally:
            ime.restore()

    # --- 自动提交 ---
    def _submit(self) -> str:
        blocked_words = ("取消", "继续答题", "返回", "暂不", "再检查")
        tapped = False
        confirm_rounds = 0
        for attempt in range(8):
            if self._stop.is_set():
                raise TaskStopped("用户停止")
            nodes = self._adb.dump_nodes(retry=3, retry_delay=self._poll_s())
            if not nodes:
                time.sleep(self._poll_s())
                continue
            if self._is_submitted(nodes):
                return "submitted"
            if self._submit_tapped and self._answer_page_gone(nodes):
                time.sleep(self._poll_s())
                again = self._adb.dump_nodes(retry=2)
                if again and self._answer_page_gone(again):
                    self._log("提交后页面已自动返回，按已提交处理")
                    return "submitted"
                continue
            # 点过提交后，先看“还有题没做完”的提示：绝不点确认，直接停
            if self._submit_tapped and self._has_unfinished(nodes):
                self._log("提示还有未作答题目，已停止自动提交")
                back, _ = find_any(nodes, ["继续答题", "返回修改", "取消"])
                if back is not None and back.h >= 25:
                    self._adb.tap(back.cx, back.cy)
                    time.sleep(self._poll_s())
                return "blocked"
            if self._submit_tapped:
                confirm = self._find_confirm(nodes, _SUBMIT_CONFIRM, blocked_words)
                if confirm is not None:
                    if confirm_rounds >= 2:
                        self._log("确认弹窗反复出现，停止自动提交")
                        return "unknown"
                    confirm_rounds += 1
                    self._log(f"提交确认弹窗：{(confirm.text or '').strip()[:20]}")
                    self._adb.tap(confirm.cx, confirm.cy)
                    if not self._wait_change(nodes, 2.0):
                        self._log("确认提交后页面没有变化，停止自动提交")
                        return "blocked"
                    continue
            if not tapped:
                button = self._find_submit_button(nodes)
                if button is None and attempt == 0:
                    width, height = self._adb.window_size()
                    self._adb.swipe(width // 2, int(height * 0.8),
                                    width // 2, int(height * 0.25), 450)
                    time.sleep(max(0.3, self._poll_s() * 2))
                    continue
                if button is None:
                    if not self._vision_tried:
                        self._vision_tried = True
                        point = locate_submit_button(self._client, self._adb)
                        if point:
                            x, y, label = point
                            self._log(f"界面树没找到提交按钮，视觉定位到「{label}」")
                            self._adb.tap(x, y)
                            self._submit_box = (x - 5, y - 5, x + 5, y + 5)
                            tapped = True
                            self._submit_tapped = True
                            time.sleep(self._poll_s())
                            continue
                    self._log("没有找到提交按钮")
                    return "unknown"
                self._log("点击提交按钮")
                self._adb.tap(button.cx, button.cy)
                self._submit_box = (button.x1, button.y1, button.x2, button.y2)
                tapped = True
                self._submit_tapped = True
                time.sleep(self._poll_s())
                continue
            time.sleep(self._poll_s())
        return "unknown"

    def _find_submit_button(self, nodes: list[UiNode]) -> UiNode | None:
        def label(node: UiNode) -> str:
            return f"{node.text or ''}\n{node.desc or ''}".strip()

        def usable(node: UiNode) -> bool:
            text = label(node)
            return not any(word in text for word in ("成功", "已完成", "已提交", "已交卷"))

        for word in _SUBMIT_WORDS:
            for node in nodes:
                if label(node) == word and node.h >= 20 and usable(node):
                    return node
        for word in _SUBMIT_WORDS:
            for node in nodes:
                text = label(node)
                if (word in text and node.clickable and len(text) <= 20
                        and node.h >= 20 and usable(node)):
                    return node
        # 深色主题下部分按钮不可点击，兜底只认短文本，避免误点题干
        for word in _SUBMIT_WORDS:
            for node in nodes:
                text = label(node)
                if (word in text and len(text) <= 12 and 20 <= node.h <= 160
                        and usable(node)):
                    return node
        return None

    def _find_confirm(self, nodes: list[UiNode], words: list[str],
                      blocked: tuple[str, ...]) -> UiNode | None:
        """找弹窗里的确认按钮；跳过刚才点过的提交按钮，避免重复点。"""
        def is_submit_button(node: UiNode) -> bool:
            box = self._submit_box
            return bool(box) and (node.x1, node.y1, node.x2, node.y2) == box

        for word in words:
            for node in nodes:
                text = (node.text or "").strip()
                if text == word and node.h >= 25 and not is_submit_button(node):
                    return node
        for word in words:
            for node in nodes:
                text = (node.text or "").strip()
                if (word in text and node.h >= 25
                        and not any(b in text for b in blocked)
                        and not is_submit_button(node)):
                    return node
        return None

    def _wait_submission(self) -> str:
        # 通用平台无法确认是否考试：手动等待默认只等 5 分钟，避免看起来卡死
        if not self._start_pkg:
            pkg, _ = self._adb.foreground()
            self._start_pkg = pkg or ""
        wait_min = float(self.ctx.cfg.get("generic.manual_wait_min", 5))
        poll = max(0.4, self._poll_s() * 2)
        if self._submit_tapped:
            wait_min = min(wait_min, 2.0)
        self._set_state("awaiting_submit", "请在手机上点提交，程序会自动识别")
        deadline = time.time() + wait_min * 60
        gone_streak = 0
        left = 0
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
            if pkg and self._start_pkg and pkg != self._start_pkg:
                left += 1
                if left >= 2:
                    self._log(f"已离开原来的题目页面（当前 {pkg}），任务结束")
                    return "left"
            else:
                left = 0
            time.sleep(poll)
        self._log("等待提交超时，未能确认提交结果")
        self._set_state("stopped", "等待提交超时，未确认是否提交成功")
        return "timeout"

    @staticmethod
    def _norm(text: str) -> str:
        core = _LABEL_RE.sub("", text or "")
        return _PUNCT_RE.sub("", core)
