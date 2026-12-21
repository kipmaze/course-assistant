"""本地 SQLite 存储：任务、逐题记录、知到发布去重、弹窗规则。"""

from __future__ import annotations

import csv
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    title TEXT,
    mode TEXT,
    target_count INTEGER,
    status TEXT NOT NULL DEFAULT 'running',
    started_at TEXT,
    finished_at TEXT,
    note TEXT,
    model TEXT,
    prompt_tokens INTEGER DEFAULT 0,
    completion_tokens INTEGER DEFAULT 0,
    total_tokens INTEGER DEFAULT 0,
    cost REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    idx INTEGER,
    total INTEGER,
    qtype TEXT,
    stem TEXT,
    options TEXT,
    answer TEXT,
    explanation TEXT,
    confidence REAL,
    status TEXT,
    elapsed_ms INTEGER,
    created_at TEXT,
    FOREIGN KEY(task_id) REFERENCES tasks(id)
);
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    title TEXT,
    body TEXT,
    status TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS popup_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    package TEXT,
    page_anchor TEXT,
    x_ratio REAL,
    y_ratio REAL,
    note TEXT,
    created_at TEXT
);
"""


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Store:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _init(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            # 老数据库补列，避免升级后建表语句不生效
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)")}
            for name, ddl in (
                ("model", "TEXT"),
                ("prompt_tokens", "INTEGER DEFAULT 0"),
                ("completion_tokens", "INTEGER DEFAULT 0"),
                ("total_tokens", "INTEGER DEFAULT 0"),
                ("cost", "REAL DEFAULT 0"),
            ):
                if name not in columns:
                    conn.execute(f"ALTER TABLE tasks ADD COLUMN {name} {ddl}")

    # --- 任务 ---
    def create_task(self, kind: str, title: str, mode: str = "", target_count: int = 0) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO tasks(kind,title,mode,target_count,status,started_at) VALUES(?,?,?,?,?,?)",
                (kind, title, mode, target_count, "running", now_text()),
            )
            return int(cur.lastrowid)

    def update_task(self, task_id: int, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        with self._connect() as conn:
            conn.execute(f"UPDATE tasks SET {cols} WHERE id=?", (*fields.values(), task_id))

    def finish_task(self, task_id: int, status: str, note: str = "") -> None:
        self.update_task(task_id, status=status, note=note, finished_at=now_text())

    def set_usage(self, task_id: int, prompt_tokens: int, completion_tokens: int,
                  total_tokens: int, cost: float, model: str) -> None:
        self.update_task(task_id, prompt_tokens=prompt_tokens,
                         completion_tokens=completion_tokens,
                         total_tokens=total_tokens, cost=round(cost, 6), model=model)

    def latest_usage_task(self) -> sqlite3.Row | None:
        """最近一次真正产生 token 的任务；发布阶段的任务 token 为 0，不应盖住生成任务。"""
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM tasks WHERE total_tokens>0 ORDER BY id DESC LIMIT 1"
            ).fetchone()

    def usage_summary(self) -> dict[str, float]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(prompt_tokens),0) p, COALESCE(SUM(completion_tokens),0) c,"
                " COALESCE(SUM(total_tokens),0) t, COALESCE(SUM(cost),0) cost FROM tasks"
            ).fetchone()
        return {"prompt": row["p"], "completion": row["c"], "total": row["t"], "cost": row["cost"]}

    def list_tasks(self, limit: int = 200) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM tasks ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()

    def get_task(self, task_id: int) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()

    def delete_tasks(self, task_ids: list[int]) -> int:
        """删除选中的历史任务及其题目记录，返回删除的任务数。"""
        ids = [int(task_id) for task_id in task_ids if int(task_id) > 0]
        if not ids:
            return 0
        marks = ",".join("?" for _ in ids)
        with self._connect() as conn:
            conn.execute(f"DELETE FROM questions WHERE task_id IN ({marks})", ids)
            cur = conn.execute(f"DELETE FROM tasks WHERE id IN ({marks})", ids)
            return int(cur.rowcount or 0)

    def clear_all(self) -> None:
        """清空所有运行时数据（任务、题目、发布记录、弹窗规则），配置不受影响。"""
        with self._connect() as conn:
            for table in ("questions", "tasks", "posts", "popup_rules"):
                conn.execute(f"DELETE FROM {table}")
            conn.execute(
                "DELETE FROM sqlite_sequence WHERE name IN "
                "('tasks','questions','posts','popup_rules')"
            )

    # --- 题目 ---
    def add_question(self, task_id: int, idx: int, total: int, qtype: str, stem: str,
                     options: str, answer: str, explanation: str, confidence: float,
                     status: str, elapsed_ms: int) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO questions(task_id,idx,total,qtype,stem,options,answer,explanation,"
                "confidence,status,elapsed_ms,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (task_id, idx, total, qtype, stem, options, answer, explanation,
                 confidence, status, elapsed_ms, now_text()),
            )
            return int(cur.lastrowid)

    def questions_of(self, task_id: int) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM questions WHERE task_id=? ORDER BY idx", (task_id,)
            ).fetchall()

    def export_questions_csv(self, task_id: int, target: Path) -> Path:
        rows = self.questions_of(task_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(["题号", "题型", "题干", "选项", "答案", "解析", "状态"])
            for r in rows:
                writer.writerow([r["idx"], r["qtype"], r["stem"], r["options"],
                                 r["answer"], r["explanation"], r["status"]])
        return target

    # --- 知到发布记录（第二刀使用，表结构先建好） ---
    def add_post(self, kind: str, title: str, body: str, status: str) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO posts(kind,title,body,status,created_at) VALUES(?,?,?,?,?)",
                (kind, title, body, status, now_text()),
            )
            return int(cur.lastrowid)

    def post_titles(self, kind: str) -> set[str]:
        """只把真正发布成功的标题算作历史，被屏蔽的允许改写后重发。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT title FROM posts WHERE kind=? AND status='POSTED'", (kind,)
            ).fetchall()
        return {r["title"] for r in rows if r["title"]}

    # --- 弹窗规则 ---
    def add_popup_rule(self, package: str, page_anchor: str, x_ratio: float,
                       y_ratio: float, note: str = "") -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO popup_rules(package,page_anchor,x_ratio,y_ratio,note,created_at)"
                " VALUES(?,?,?,?,?,?)",
                (package, page_anchor, x_ratio, y_ratio, note, now_text()),
            )
            return int(cur.lastrowid)

    def popup_rules(self, package: str) -> Iterable[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM popup_rules WHERE package=? ORDER BY id DESC", (package,)
            ).fetchall()
