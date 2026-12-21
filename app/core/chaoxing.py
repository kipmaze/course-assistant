"""学习通答题流水线。

原则：
1. 只作答，不交卷；最后一题答完停在提交页，由用户手动点击。
2. 用户从手机或投屏自行提交后，本流程靠状态词表自动识别并收尾。
3. 连线/拖拽/低置信题目一律停下来等人，绝不乱点。
"""

from __future__ import annotations

import re
import threading
import time

from ..ai.client import ChatClient, ModelError
from ..ai.pricing import resolve_cost
from ..ai.prompts import SYSTEM_ANSWER, user_answer_prompt
from ..device.adb import Adb, AdbError
from ..device.ime import ImeManager
from ..device.ui import UiNode, find, find_any, text_blob
from ..vision.screen import Screen
from .context import Context
from .errors import TaskStopped
from .ui_locate import locate_submit_button


class ChaoxingRunner:
    def __init__(self, ctx: Context):
        self.ctx = ctx
        self.profile = ctx.cfg.app_profile("chaoxing")
        self.app_cfg = self.profile.get("app", {})
        self.package = self.app_cfg.get("package", "com.chaoxing.mobile")
        self.anchors = self.profile.get("anchors", {})
        self.question_cfg = self.profile.get("question", {})
        self.index_re = self.question_cfg.get("index_fallback", r"(\d+)\s*[/／]\s*(\d+)")
        self.judge = self.profile.get("judge", {})
        self.status_words = self.profile.get("status", {})
        self.timing = self.profile.get("timing", {})

        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._resume = threading.Event()
        self._adb: Adb | None = None
        self._screen: Screen | None = None
        self._ime: ImeManager | None = None
        self._client: ChatClient | None = None
        self._task_id = 0
        self._last_answer = ""
        self._state = "idle"
        self._nodes: list[UiNode] = []
        self._limit = 0
        self._answered = 0
        self._auto_submit = False
        self._submit_tapped = False
        self._vision_tried = False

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

    def start(self, limit: int = 0, auto_submit: bool = False) -> None:
        if self.busy:
            return
        self._limit = max(0, int(limit or 0))
        self._answered = 0
        self._auto_submit = bool(auto_submit)
        self._submit_tapped = False
        self._vision_tried = False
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
        self.ctx.bus.publish("log", text=text)

    def _set_state(self, state: str, message: str = "", **extra) -> None:
        self._state = state
        self.ctx.bus.publish("chaoxing.state", state=state, message=message, **extra)

    # --- 主流程 ---
    def _run(self) -> None:
        self._set_state("running", "准备中")
        try:
            self._ensure_ready()
            page = self._wait_page()
            if page["submitted"]:
                self._log("页面已显示提交状态，无需作答")
                self._set_state("done", "该作业已提交")
                self.ctx.store.finish_task(self._task_id, "done", "已提交")
                return
            self._answer_loop(page["index"], page["total"])
            if self._limit and self._answered >= self._limit:
                self._log(f"已达到本次作答上限 {self._limit} 题，暂停（未进入交卷等待）")
                self._set_state("paused", f"已答 {self._answered} 题，按上限暂停")
                self.ctx.store.finish_task(self._task_id, "aborted", f"达到题数上限 {self._limit}")
                return
            if self._auto_submit:
                self._set_state("submitting", "全部题目已答完，正在自动交卷")
                if self._submit():
                    self._log("已自动交卷，任务完成")
                    self._set_state("done", "已自动交卷")
                    self.ctx.store.finish_task(self._task_id, "done", "自动交卷")
                    return
                self._log("自动交卷未确认，转为人工交卷：请在手机上点交卷，程序会继续检测")
                self._set_state(
                    "needs_manual",
                    "自动交卷没成功，请在手机上手动点交卷；程序会继续检测提交状态",
                )
            outcome = self._wait_submission()
            if outcome == "submitted":
                self.ctx.store.finish_task(self._task_id, "done", "用户已提交")
            elif outcome == "left":
                self.ctx.store.finish_task(self._task_id, "aborted", "已离开学习通，提交状态未知")
            else:
                self.ctx.store.finish_task(self._task_id, "aborted", "等待提交被停止")
        except TaskStopped as exc:
            self._log(f"任务停止：{exc}")
            self._set_state("stopped", str(exc))
            self.ctx.store.finish_task(self._task_id, "aborted", str(exc))
        except (AdbError, ModelError, RuntimeError) as exc:
            self._log(f"任务失败：{exc}")
            self._set_state("error", str(exc))
            self.ctx.store.finish_task(self._task_id, "failed", str(exc))
        finally:
            if self._ime:
                self._ime.restore()
            self._flush_usage()
            self.ctx.bus.publish("chaoxing.finished", task_id=self._task_id)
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
        self._client._check_ready()
        self._task_id = self.ctx.store.create_task("chaoxing", "学习通作业", "auto")
        pkg, _ = adb.foreground()
        if pkg != self.package:
            self._log("学习通不在前台，正在启动")
            adb.launch(self.package)
            time.sleep(2.5)

    # --- 页面识别 ---
    def _detect(self, nodes: list[UiNode]) -> dict:
        submitted = self._is_submitted(nodes)
        index = total = 0
        total_re = self.question_cfg.get("total_regex", r"共\s*(\d+)\s*题")
        index_re = self.question_cfg.get("index_regex", r"^\s*(\d+)\s*[.、．]\s*$")
        for node in nodes:
            if not node.text:
                continue
            if not total:
                match = re.search(total_re, node.text)
                if match:
                    total = int(match.group(1))
            if not index:
                match = re.search(index_re, node.text)
                if match:
                    index = int(match.group(1))
            fallback = re.search(self.index_re, node.text)
            if fallback and len(fallback.groups()) >= 2:
                index, total = int(fallback.group(1)), int(fallback.group(2))
                break
        popup = None
        for word in self.anchors.get("popup_close", []):
            hit = find(nodes, word, exact=True)
            if hit:
                popup = (hit, word)
                break
        return {"submitted": submitted, "index": index, "total": total, "popup": popup}

    def _is_submitted(self, nodes: list[UiNode]) -> bool:
        """区分“已交卷”和答题页上的“已完成 x/y”。

        强状态词（提交成功/待批阅/已交卷等）直接判定已提交；
        “已完成/重做/查看详情”这类弱状态词还要求页面上没有可点的
        「交卷/提交」和「下一题」按钮，避免答到一半被误判。
        """
        blob = text_blob(nodes)
        strong = ("提交成功", "交卷成功", "已交卷", "待批阅", "已提交")
        if any(word and word in blob for word in strong):
            return True
        if not any(word and word in blob for word in self.status_words.get("submitted", [])):
            return False
        submit_btn, _ = self._find_submit_button(
            nodes, self.anchors.get("submit", ["交卷", "提交作业", "提交"])
        )
        if submit_btn is not None and submit_btn.clickable:
            return False
        next_btn, _ = find_any(nodes, self.anchors.get("next", ["下一题"]))
        if next_btn is not None and next_btn.clickable:
            return False
        return True

    def _answer_page_gone(self, nodes: list[UiNode]) -> bool:
        """点了交卷后，答题页的关键元素是否都已消失（常见于交完自动返回）。"""
        if not nodes:
            return False
        blob = text_blob(nodes)
        if any(word and word in blob for word in
               ("单选题", "多选题", "判断题", "填空题", "简答题", "论述题", "答题卡")):
            return False
        if any(word and word in blob for word in
               ("确认交卷", "确定交卷", "确认提交", "确定提交", "继续答题", "取消")):
            return False
        submit_btn, _ = self._find_submit_button(
            nodes, self.anchors.get("submit", ["交卷", "提交作业", "提交"])
        )
        if submit_btn is not None:
            return False
        next_btn, _ = find_any(nodes, self.anchors.get("next", ["下一题"]))
        if next_btn is not None:
            return False
        return True

    def _wait_page(self) -> dict:
        wait_min = float(self.timing.get("page_wait_min", 10))
        poll = float(self.timing.get("page_poll_s", 1.5))
        deadline = time.time() + wait_min * 60
        waiting_announced = False
        while time.time() < deadline:
            if self._stop.is_set():
                raise TaskStopped("用户停止")
            nodes = self._adb.dump_nodes(retry=2)
            page = self._detect(nodes)
            if page["popup"]:
                node, word = page["popup"]
                self._log(f"关闭弹窗：{word}")
                self._adb.tap(node.cx, node.cy)
                time.sleep(1.2)
                continue
            if page["submitted"]:
                return page
            if page["total"] >= 1:
                self._nodes = nodes
                self._log(f"已进入作业：第 {page['index']}/{page['total']} 题")
                return page
            if not waiting_announced:
                self._set_state(
                    "waiting_page",
                    "请在手机上打开学习通里要做的作业，停在第一题；看到题目后会自动开始",
                )
                waiting_announced = True
            time.sleep(poll)
        raise TaskStopped("等待作业页面超时，请确认已打开作业")

    # --- 作答 ---
    def _answer_loop(self, index: int, total: int) -> None:
        last_index = -1
        stuck = 0
        while not self._stop.is_set():
            t_dump = time.time()
            nodes = self._adb.dump_nodes(retry=3)
            dump_ms = int((time.time() - t_dump) * 1000)
            page = self._detect(nodes)
            if page["popup"]:
                node, word = page["popup"]
                self._log(f"关闭弹窗：{word}")
                self._adb.tap(node.cx, node.cy)
                time.sleep(1.2)
                continue
            if page["submitted"]:
                self._log("检测到作业已提交，提前结束作答")
                return
            if page["total"] >= 1:
                index, total = page["index"], page["total"]
            max_questions = int(self.ctx.cfg.get("guard.max_questions", 60))
            if index > max_questions:
                raise TaskStopped(f"题号 {index} 超过安全上限 {max_questions}")

            if index == last_index:
                stuck += 1
                if stuck >= 3:
                    self._set_state("needs_manual", f"第 {index} 题翻页失败，请手动切到下一题后点继续", index=index, total=total)
                    self._wait_resume()
                    stuck = 0
            last_index = index

            self._set_state("answering", f"正在作答第 {index}/{total} 题", index=index, total=total)
            t_shot = time.time()
            shot = self._screen.capture(f"q{index}")
            shot_ms = int((time.time() - t_shot) * 1000)
            started = time.time()
            data = self._ask(index, total, shot.png, text_blob(nodes))
            elapsed = int((time.time() - started) * 1000)

            qtype = str(data.get("type", "")).lower()
            answer_text = self._answer_text(data)
            confidence = float(data.get("confidence") or 0)
            self._last_answer = answer_text
            self.ctx.bus.publish(
                "chaoxing.question",
                index=index, total=total, qtype=qtype,
                stem=str(data.get("stem", "")),
                options=data.get("options") or [],
                answer=answer_text,
                explanation=str(data.get("explanation", "")),
                confidence=confidence,
            )

            supported = qtype in ("single", "multiple", "judge", "blank", "short") and confidence >= 0.5
            status = "answered"
            apply_ms = 0
            if not supported:
                status = "unsupported" if qtype in ("unsupported", "") else "manual"
                reason = "题型暂不支持，请手动完成" if status == "unsupported" else "置信度不足，请人工确认"
                self.ctx.store.add_question(self._task_id, index, total, qtype, str(data.get("stem", "")),
                                            str(data.get("options", "")), answer_text,
                                            str(data.get("explanation", "")), confidence, status, elapsed)
                self._set_state("needs_manual",
                                f"第 {index} 题：{reason}。答案见右侧，处理完点「继续」",
                                index=index, total=total, qtype=qtype)
                self._wait_resume()
            else:
                t_apply = time.time()
                ok = self._apply_answer(data, qtype)
                apply_ms = int((time.time() - t_apply) * 1000)
                status = "answered" if ok else "failed"
                self.ctx.store.add_question(self._task_id, index, total, qtype, str(data.get("stem", "")),
                                            str(data.get("options", "")), answer_text,
                                            str(data.get("explanation", "")), confidence, status, elapsed)
                if not ok:
                    self._set_state("needs_manual", f"第 {index} 题自动点选失败，请手动完成后点「继续」",
                                    index=index, total=total)
                    self._wait_resume()

            self._answered += 1
            if self._limit and self._answered >= self._limit:
                self._log(f"本次已答 {self._answered} 题，达到上限，暂停")
                return

            if index >= total:
                self._log(f"已答到最后一题（{total}/{total}），停在提交前")
                return
            if self._stop.is_set():
                raise TaskStopped("用户停止")
            t_adv = time.time()
            self._advance(index)
            adv_ms = int((time.time() - t_adv) * 1000)
            self._log(
                f"第 {index}/{total} 题节奏：抓界面 {dump_ms}ms · 截图 {shot_ms}ms · "
                f"识别 {elapsed}ms · 作答 {apply_ms}ms · 翻页 {adv_ms}ms"
            )

    def _ask(self, index: int, total: int, png: bytes,
             text_context: str = "") -> dict:
        last_error: Exception | None = None
        for _ in range(2):
            try:
                data = self._client.ask_json(
                    SYSTEM_ANSWER, user_answer_prompt(index, total), png,
                    text_context=text_context,
                )
                if not isinstance(data, dict) or "type" not in data:
                    raise ModelError("模型返回缺少 type 字段")
                return data
            except ModelError as exc:
                last_error = exc
                self._log(f"第 {index} 题识别失败，重试：{exc}")
                time.sleep(1.0)
        raise ModelError(f"第 {index} 题连续两次失败：{last_error}")

    @staticmethod
    def _answer_text(data: dict) -> str:
        answer = data.get("answer", "")
        if isinstance(answer, list):
            return "、".join(str(a) for a in answer)
        return str(answer)

    def _apply_answer(self, data: dict, qtype: str) -> bool:
        nodes = self._adb.dump_nodes(retry=3)
        if not nodes:
            return False
        try:
            if qtype in ("blank", "short"):
                return self._fill_blank(nodes, self._answer_text(data))
            if qtype == "judge":
                return self._tap_judge(nodes, self._answer_text(data))
            letters = data.get("answer", [])
            if isinstance(letters, str):
                letters = [part for part in re.split(r"[、,，\s]+", letters.strip()) if part]
            options = [str(o) for o in (data.get("options") or [])]
            tapped = 0
            for letter in letters:
                node = self._find_option(nodes, str(letter).strip(), options)
                if not node:
                    self._log(f"找不到选项 {letter}，停止自动点选")
                    return False
                if node.checked or node.selected:
                    self._log(f"选项 {letter} 已是选中状态，跳过")
                    tapped += 1
                    continue
                self._adb.tap(node.cx, node.cy)
                tapped += 1
                time.sleep(0.6)
            time.sleep(int(self.ctx.cfg.get("timing.after_answer_ms", 900)) / 1000)
            return tapped > 0
        except AdbError as exc:
            self._log(f"点选异常：{exc}")
            return False

    @staticmethod
    def _find_option(nodes: list[UiNode], letter: str, options: list[str]) -> UiNode | None:
        # 学习通 WebView 里选项字母是独立节点（如 "A"），内容在图片里，优先精确匹配字母
        for node in nodes:
            if node.text.strip() == letter and node.w < 200:
                return node
        pattern = rf"^\s*{re.escape(letter)}\s*[.、．:：)）]"
        for node in nodes:
            if node.text and re.match(pattern, node.text):
                return node
        for option in options:
            label = re.sub(r"^\s*[A-Ha-h]\s*[.、．:：)）]\s*", "", option).strip()
            if len(label) >= 2:
                for node in nodes:
                    if node.text and label[:12] in node.text:
                        return node
        return None

    def _tap_judge(self, nodes: list[UiNode], answer: str) -> bool:
        answer = answer.strip()
        candidates: list[str] = []
        if any(w in answer for w in self.judge.get("true_words", ["正确"])):
            candidates = self.judge.get("true_words", ["正确", "对", "是", "√"])
        elif any(w in answer for w in self.judge.get("false_words", ["错误"])):
            candidates = self.judge.get("false_words", ["错误", "错", "否", "×"])
        for word in candidates:
            hit = find(nodes, word, exact=True)
            if hit and len(hit.text.strip()) <= 4:
                self._adb.tap(hit.cx, hit.cy)
                time.sleep(int(self.ctx.cfg.get("timing.after_answer_ms", 900)) / 1000)
                return True
        for word in candidates:
            hit = find(nodes, word)
            if hit and hit.h > 30:
                self._adb.tap(hit.cx, hit.cy)
                time.sleep(int(self.ctx.cfg.get("timing.after_answer_ms", 900)) / 1000)
                return True
        self._log("找不到判断题选项")
        return False

    def _fill_blank(self, nodes: list[UiNode], text: str) -> bool:
        edit = None
        for cls in self.anchors.get("edit_class", ["EditText"]):
            for node in nodes:
                if cls in node.cls:
                    edit = node
                    break
            if edit:
                break
        if not edit:
            # 问答题常是点击卡片后才展开编辑框
            placeholders = ("请输入", "请填写", "请作答", "输入答案", "点击输入",
                            "点击此处", "作答区", "写答案")
            for node in nodes:
                text = (node.text or "").strip() or (node.desc or "").strip()
                if node.clickable and text and any(word in text for word in placeholders):
                    self._adb.tap(node.cx, node.cy)
                    time.sleep(1.2)
                    fresh = self._adb.dump_nodes(retry=2)
                    edit = next((item for item in fresh if "EditText" in item.cls), None)
                    break
        if not edit:
            self._log("找不到填空输入框")
            return False
        self._adb.tap(edit.cx, edit.cy)
        time.sleep(0.8)
        if not self._ime.enable_typing():
            self._log("ADBKeyboard 未就绪，无法写入中文")
            return False
        self._adb.input_text_b64(text.replace("\n", " "))
        time.sleep(1.0)
        check = self._adb.dump_nodes(retry=2)
        blob = text_blob(check)
        if text[:6] and text[:6] not in blob:
            self._log("填空题回读校验未通过，可能需要人工确认")
        return True

    def _advance(self, index: int) -> None:
        nodes = self._adb.dump_nodes(retry=2)
        node, _ = find_any(nodes, self.anchors.get("next", ["下一题"]))
        if node:
            self._adb.tap(node.cx, node.cy)
        else:
            width, height = self._adb.window_size()
            self._adb.swipe(width // 2, int(height * 0.8), width // 2, int(height * 0.35), 500)
        time.sleep(1.4)

    # --- 人工接管 ---
    def _wait_resume(self) -> None:
        self._resume.clear()
        while not self._stop.is_set():
            if self._resume.wait(timeout=0.5):
                return
        raise TaskStopped("用户停止")

    def fill_last_answer(self) -> bool:
        """把最近一次答案写入手机输入框（大题用，交卷仍由用户点）。"""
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
            if not edit:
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

    # --- 自动交卷 ---
    def _submit(self) -> bool:
        """全部答完后自动点交卷：先点交卷，再处理二次确认弹窗，最后等提交状态。"""
        submit_words = self.anchors.get("submit", ["交卷", "提交作业", "提交"])
        confirm_words = self.anchors.get(
            "submit_confirm", ["确认交卷", "确定交卷", "继续交卷", "确认提交", "确定", "确认"]
        )
        submitted_words = self.status_words.get(
            "submit_success",
            ["已提交", "待批阅", "提交成功", "已交卷", "交卷成功"],
        )
        tapped = False
        gone_streak = 0
        for attempt in range(8):
            if self._stop.is_set():
                raise TaskStopped("用户停止")
            nodes = self._adb.dump_nodes(retry=3)
            if any(word and word in text_blob(nodes) for word in submitted_words):
                return True
            if self._submit_tapped and self._answer_page_gone(nodes):
                gone_streak += 1
                if gone_streak >= 2:
                    self._log("提交后页面已自动返回，按已提交处理")
                    return True
            else:
                gone_streak = 0

            if not tapped:
                button, word = self._find_submit_button(nodes, submit_words)
                if not button:
                    if attempt == 0:
                        # 长作业的交卷按钮在页面最底部，先滑到底再找
                        width, height = self._adb.window_size()
                        self._adb.swipe(width // 2, int(height * 0.8),
                                        width // 2, int(height * 0.2), 500)
                        time.sleep(1.2)
                        continue
                    if not self._vision_tried:
                        self._vision_tried = True
                        point = locate_submit_button(self._client, self._adb)
                        if point:
                            x, y, label = point
                            self._log(f"界面树没找到交卷按钮，视觉定位到「{label}」")
                            self._adb.tap(x, y)
                            tapped = True
                            self._submit_tapped = True
                            time.sleep(1.8)
                            continue
                    self._log("没有找到「交卷」按钮，可能已经提交或页面不支持自动交卷")
                    return False
                self._log(f"找到「{word}」，点击交卷")
                self._adb.tap(button.cx, button.cy)
                tapped = True
                self._submit_tapped = True
                time.sleep(1.8)
                continue

            confirm = self._find_submit_confirm(nodes, confirm_words)
            if confirm:
                self._log(f"弹窗确认：{confirm.text.strip()}")
                self._adb.tap(confirm.cx, confirm.cy)
                time.sleep(2.0)
                continue
            time.sleep(1.2)
        return False

    @staticmethod
    def _find_submit_button(nodes: list[UiNode], words: list[str]):
        def label(node: UiNode) -> str:
            return f"{node.text or ''}\n{node.desc or ''}".strip()

        for word in words:
            for node in nodes:
                if label(node) == word and node.h >= 20:
                    return node, word
        for word in words:
            for node in nodes:
                if word in label(node) and node.h >= 20 and node.clickable:
                    return node, word
        # 深色主题下部分按钮只有图标或文字节点不可点击，兜底按文字/描述定位后直接点中心
        for word in words:
            for node in nodes:
                if word in label(node) and node.h >= 20:
                    return node, word
        return find_any(nodes, words)

    @staticmethod
    def _find_submit_confirm(nodes: list[UiNode], words: list[str]) -> UiNode | None:
        blocked = ("取消", "继续答题", "返回", "暂不")
        for word in words:
            for node in nodes:
                if (node.text or "").strip() == word and node.h >= 25:
                    return node
        for word in words:
            for node in nodes:
                text = (node.text or "").strip()
                if word in text and node.h >= 25 and not any(b in text for b in blocked):
                    return node
        return None

    # --- 提交等待 ---
    def _wait_submission(self) -> str:
        wait_min = float(self.ctx.cfg.get("timing.submit_wait_min", 30))
        poll = float(self.ctx.cfg.get("timing.submit_poll_s", 3))
        if self._submit_tapped:
            # 已经点过交卷：若页面直接返回，几秒内就能确认；不必等满 30 分钟
            wait_min = min(wait_min, float(self.timing.get("submit_auto_wait_min", 3)))
        self._set_state("awaiting_submit", "已全部作答，请在手机或投屏里点交卷，程序会自动识别")
        deadline = time.time() + wait_min * 60
        gone_streak = 0
        while time.time() < deadline:
            if self._stop.is_set():
                raise TaskStopped("用户停止")
            nodes = self._adb.dump_nodes(retry=2)
            if self._is_submitted(nodes):
                self._log("检测到已提交，任务完成")
                self._set_state("done", "已识别到提交状态")
                return "submitted"
            if self._submit_tapped and self._answer_page_gone(nodes):
                gone_streak += 1
                if gone_streak >= 2:
                    self._log("提交后页面已自动返回，按已提交处理")
                    self._set_state("done", "已提交（提交后页面自动返回）")
                    return "submitted"
            else:
                gone_streak = 0
            pkg, _ = self._adb.foreground()
            if pkg and pkg != self.package:
                self._log(f"学习通已退到后台（当前 {pkg}），任务结束")
                self._set_state("left_app", "已离开学习通，未确认提交状态")
                return "left"
            time.sleep(poll)
        self._log("等待提交超时，未能确认提交结果")
        self._set_state("stopped", "等待提交超时，未确认是否提交成功")
        return "timeout"
