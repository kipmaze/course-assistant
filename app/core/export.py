"""把任务里的题目与答案导出为 Word（.docx）或 PDF。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape

KIND_LABEL = {
    "chaoxing": "学习通作业",
    "zhidao_quiz": "知到题目作答",
    "generic": "通用答题",
    "doc": "文档答题",
    "zhidao": "知到问答",
}


def default_dir() -> Path:
    """默认导出到桌面；没有桌面目录时退回用户主目录。"""
    home = Path.home()
    for candidate in (home / "Desktop", home / "OneDrive" / "Desktop"):
        if candidate.is_dir():
            return candidate
    return home


def resolve_dir(raw: str) -> Path:
    text = (raw or "").strip()
    return Path(text).expanduser() if text else default_dir()


def task_label(task) -> str:
    return KIND_LABEL.get(task["kind"], task["kind"])


def _option_lines(raw) -> list[str]:
    """把数据库里的选项（可能是 JSON 列表）还原成一行一个选项。"""
    text = str(raw or "").strip()
    if text in ("", "[]", "{}", "null", "None"):
        return []
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return [line for line in text.splitlines() if line.strip()]
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    if isinstance(value, dict):
        return [f"{key}. {item}" for key, item in value.items()]
    return [str(value)]


def _unique_path(directory: Path, stem: str, suffix: str) -> Path:
    path = directory / f"{stem}{suffix}"
    number = 2
    while path.exists():
        path = directory / f"{stem}({number}){suffix}"
        number += 1
    return path


def export_tasks(store, task_ids: list[int], fmt: str, directory: Path) -> Path:
    """导出一个或多个任务；fmt 取 docx 或 pdf，返回生成的文件路径。"""
    groups = []
    for task_id in task_ids:
        task = store.get_task(int(task_id))
        if task is not None:
            groups.append((task, store.questions_of(int(task_id))))
    if not groups:
        raise ValueError("没有找到可导出的任务记录")

    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    if len(groups) == 1:
        task = groups[0][0]
        stem = f"题目答案_{task_label(task)}_任务{task['id']}_{stamp}"
    else:
        stem = f"题目答案_共{len(groups)}个任务_{stamp}"

    if fmt == "docx":
        path = _unique_path(directory, stem, ".docx")
        _write_docx(groups, path)
    elif fmt == "pdf":
        path = _unique_path(directory, stem, ".pdf")
        _write_pdf(groups, path)
    else:
        raise ValueError(f"不支持的导出格式：{fmt}")
    return path


# --- Word ---
def _write_docx(groups, path: Path) -> None:
    from docx import Document
    from docx.oxml.ns import qn
    from docx.shared import Pt, RGBColor

    doc = Document()
    for style_name in ("Normal", "Title", "Heading 1", "Heading 2"):
        try:
            style = doc.styles[style_name]
        except KeyError:
            continue
        style.font.name = "Microsoft YaHei"
        try:
            rpr = style.element.get_or_add_rPr()
            rpr.get_or_add_rFonts().set(qn("w:eastAsia"), "Microsoft YaHei")
        except Exception:  # noqa: BLE001 - 个别样式没有 rPr，忽略即可
            pass
        if style_name == "Normal":
            style.font.size = Pt(10.5)
        else:
            # 去掉 Word 内置标题的蓝色文字和蓝色下边框，与 PDF 保持一致
            style.font.color.rgb = RGBColor(0, 0, 0)
            ppr = style.element.find(qn("w:pPr"))
            if ppr is not None:
                for border in ppr.findall(qn("w:pBdr")):
                    ppr.remove(border)

    doc.add_heading("课程助手 · 题目与答案", 0)
    doc.add_paragraph(f"导出时间：{datetime.now():%Y-%m-%d %H:%M}")

    for task, rows in groups:
        doc.add_heading(f"{task_label(task)}（任务 {task['id']}）", level=1)
        doc.add_paragraph(
            f"状态：{task['status']} ｜ 开始：{task['started_at'] or '-'} ｜ "
            f"结束：{task['finished_at'] or '-'}"
        )
        if task["note"]:
            doc.add_paragraph(f"备注：{task['note']}")
        doc.add_paragraph(f"本任务费用：{float(task['cost'] or 0):.4f} 元")
        if not rows:
            doc.add_paragraph("（该任务没有题目记录）")
            continue
        for row in rows:
            doc.add_paragraph(f"{row['idx']}. [{row['qtype']}] {row['stem'] or ''}")
            for line in _option_lines(row["options"]):
                doc.add_paragraph(line)
            answer = doc.add_paragraph()
            answer.add_run("答案：").bold = True
            answer.add_run(row["answer"] or "（空）")
            if row["explanation"]:
                explain = doc.add_paragraph()
                explain.add_run("解析：").bold = True
                explain.add_run(row["explanation"])
            doc.add_paragraph("")
    doc.save(str(path))


# --- PDF ---
def _pdf_font() -> str:
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    candidates = [
        (r"C:\Windows\Fonts\msyh.ttc", 0),
        (r"C:\Windows\Fonts\msyh.ttf", 0),
        (r"C:\Windows\Fonts\simhei.ttf", 0),
        (r"C:\Windows\Fonts\simsun.ttc", 0),
    ]
    for filename, index in candidates:
        if not Path(filename).exists():
            continue
        try:
            pdfmetrics.registerFont(TTFont("CJK", filename, subfontIndex=index))
            return "CJK"
        except Exception:  # noqa: BLE001 - 换下一个字体继续尝试
            continue
    return "Helvetica"


def _pdf_text(text: str) -> str:
    return escape(str(text or "")).replace("\n", "<br/>")


def _write_pdf(groups, path: Path) -> None:
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

    font = _pdf_font()
    title_style = ParagraphStyle("Title", fontName=font, fontSize=20, leading=26,
                                 spaceAfter=6, alignment=TA_LEFT)
    h1_style = ParagraphStyle("H1", fontName=font, fontSize=14, leading=20,
                              spaceBefore=12, spaceAfter=6)
    meta_style = ParagraphStyle("Meta", fontName=font, fontSize=9, leading=14,
                                textColor="#666666", spaceAfter=4)
    body_style = ParagraphStyle("Body", fontName=font, fontSize=10.5, leading=17,
                                spaceAfter=3)
    answer_style = ParagraphStyle("Answer", parent=body_style, spaceBefore=2)

    story = [Paragraph("课程助手 · 题目与答案", title_style),
             Paragraph(f"导出时间：{datetime.now():%Y-%m-%d %H:%M}", meta_style),
             Spacer(1, 4 * mm)]

    for task, rows in groups:
        story.append(Paragraph(
            _pdf_text(f"{task_label(task)}（任务 {task['id']}）"), h1_style
        ))
        story.append(Paragraph(_pdf_text(
            f"状态：{task['status']} ｜ 开始：{task['started_at'] or '-'} ｜ "
            f"结束：{task['finished_at'] or '-'}"
        ), meta_style))
        if task["note"]:
            story.append(Paragraph(_pdf_text(f"备注：{task['note']}"), meta_style))
        story.append(Paragraph(
            _pdf_text(f"本任务费用：{float(task['cost'] or 0):.4f} 元"), meta_style
        ))
        if not rows:
            story.append(Paragraph("（该任务没有题目记录）", body_style))
            continue
        for row in rows:
            story.append(Paragraph(
                _pdf_text(f"{row['idx']}. [{row['qtype']}] {row['stem'] or ''}"),
                body_style,
            ))
            if row["options"]:
                for line in _option_lines(row["options"]):
                    story.append(Paragraph(_pdf_text(line), body_style))
            story.append(Paragraph(
                f"<b>答案：</b>{_pdf_text(row['answer'] or '（空）')}", answer_style
            ))
            if row["explanation"]:
                story.append(Paragraph(
                    f"<b>解析：</b>{_pdf_text(row['explanation'])}", body_style
                ))
            story.append(Spacer(1, 3 * mm))

    doc = SimpleDocTemplate(
        str(path), pagesize=A4,
        leftMargin=18 * mm, rightMargin=18 * mm,
        topMargin=16 * mm, bottomMargin=16 * mm,
        title="课程助手 · 题目与答案",
    )
    doc.build(story)
