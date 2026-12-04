"""SQLite 存取层：释读条目、转引关系、卷册、核对结果。"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import uuid
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,          -- 条目代码，全稿唯一
    note TEXT NOT NULL DEFAULT ''       -- 释读内容 / 备注
);

CREATE TABLE IF NOT EXISTS citations (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    src_id INTEGER NOT NULL REFERENCES readings(id) ON DELETE CASCADE,  -- 转引方
    dst_id INTEGER NOT NULL REFERENCES readings(id) ON DELETE CASCADE,  -- 被引方（出处）
    UNIQUE (src_id, dst_id),
    CHECK (src_id <> dst_id)            -- 不允许自引
);

CREATE TABLE IF NOT EXISTS volumes (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    label   TEXT NOT NULL UNIQUE,       -- 卷目标签
    minutes INTEGER NOT NULL CHECK (minutes >= 0)  -- 调取分钟数
);

CREATE TABLE IF NOT EXISTS volume_entries (
    volume_id  INTEGER NOT NULL REFERENCES volumes(id)  ON DELETE CASCADE,
    reading_id INTEGER NOT NULL REFERENCES readings(id) ON DELETE CASCADE,
    PRIMARY KEY (volume_id, reading_id)  -- 该卷能核的条目
);

CREATE TABLE IF NOT EXISTS reports (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    volume_id   INTEGER NOT NULL UNIQUE REFERENCES volumes(id) ON DELETE CASCADE,
    reported_at TEXT NOT NULL           -- 一卷只回报一次，回报后不再列入建议
);

CREATE TABLE IF NOT EXISTS verifications (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    volume_id  INTEGER NOT NULL REFERENCES volumes(id)  ON DELETE CASCADE,
    reading_id INTEGER NOT NULL REFERENCES readings(id) ON DELETE CASCADE,
    matched    INTEGER NOT NULL CHECK (matched IN (0, 1)),  -- 1=核对相符
    checked_at TEXT NOT NULL,
    UNIQUE (volume_id, reading_id)
);

CREATE TABLE IF NOT EXISTS plan_checklists (
    -- 每次试算为每个入选卷生成一份待核清单快照，并附带回报凭据。
    -- 重算、重启都不会删除旧快照，校勘员可按原清单回报。
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    volume_id  INTEGER NOT NULL REFERENCES volumes(id) ON DELETE CASCADE,
    token      TEXT NOT NULL UNIQUE,     -- 回报凭据（不透明字符串）
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checklist_items (
    checklist_id INTEGER NOT NULL REFERENCES plan_checklists(id) ON DELETE CASCADE,
    reading_id   INTEGER NOT NULL REFERENCES readings(id) ON DELETE CASCADE,
    PRIMARY KEY (checklist_id, reading_id)  -- 该快照要求核对的条目
);

CREATE TABLE IF NOT EXISTS plan_items (
    -- 旧版遗留的"最近一次试算清单"。升级时由 migrate_legacy_plan_items
    -- 转成 plan_checklists 快照；新版不再写入此表。
    volume_id  INTEGER NOT NULL REFERENCES volumes(id)  ON DELETE CASCADE,
    reading_id INTEGER NOT NULL REFERENCES readings(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY (volume_id, reading_id)
);
"""


def new_token() -> str:
    """生成一份待核清单的回报凭据。"""
    return uuid.uuid4().hex


def content_token(volume_label: str, reading_codes) -> str:
    """按"卷标签 + 清单内容"推导确定性凭据。

    旧版只能存下每卷最近一次清单，无法知道回报时校勘员拿的是哪一份；
    升级时用这个确定性凭据为"同卷只有一种清单内容"的卷补发凭据，
    这样旧清单也能继续凭凭据回报，且不需保存旧试算次数。
    """
    material = "\x1f".join([volume_label, *sorted(reading_codes)])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def migrate_legacy_plan_items(conn: sqlite3.Connection) -> None:
    """把旧版 plan_items 转成可凭凭据回报的清单快照。幂等，可反复调用。

    旧版 plan_items 只保留每卷"最近一次"清单，created_at 为同一次试算的
    批量时间；按 (卷, created_at) 分组还原成一份份快照。若库里还留着
    同卷不同内容的旧清单，会给每份各自补发凭据（新代码不再制造这种状态）。
    """
    legacy = conn.execute(
        "SELECT volume_id, reading_id, created_at FROM plan_items "
        "ORDER BY volume_id, created_at, reading_id").fetchall()
    if not legacy:
        return

    groups: dict[int, dict[str, list[int]]] = {}
    for row in legacy:
        groups.setdefault(row["volume_id"], {}).setdefault(
            row["created_at"], []).append(row["reading_id"])
    labels = {row["id"]: row["label"]
              for row in conn.execute("SELECT id, label FROM volumes")}
    code_by_id = {row["id"]: row["code"]
                  for row in conn.execute("SELECT id, code FROM readings")}

    for volume_id, by_time in groups.items():
        existing_contents = {
            frozenset(r["reading_id"] for r in conn.execute(
                "SELECT reading_id FROM checklist_items WHERE checklist_id = ?",
                (row["id"],)))
            for row in conn.execute(
                "SELECT id FROM plan_checklists WHERE volume_id = ?", (volume_id,))}
        for created_at, reading_ids in by_time.items():
            ids = sorted(set(reading_ids))
            if frozenset(ids) in existing_contents:
                continue  # 这份旧清单已经迁移过
            token = content_token(labels.get(volume_id, str(volume_id)),
                                  [code_by_id.get(rid, str(rid)) for rid in ids])
            checklist_id = _insert_checklist(conn, volume_id, token, created_at)
            _insert_items(conn, checklist_id, ids)
            existing_contents.add(frozenset(ids))
    conn.execute("DELETE FROM plan_items")


def create_checklist(conn, volume_id: int, token: str, created_at: str) -> int:
    """持久化一份待核清单快照，返回其 id。"""
    return _insert_checklist(conn, volume_id, token, created_at)


def add_checklist_items(conn, checklist_id: int, reading_ids) -> None:
    """把条目挂到一份待核清单快照上。"""
    _insert_items(conn, checklist_id, reading_ids)


def _insert_checklist(conn, volume_id, token, created_at) -> int:
    # token 冲突时换一个确定性后缀，保证旧格式清单也能补到凭据
    candidate = token
    suffix = 0
    while True:
        exists = conn.execute(
            "SELECT 1 FROM plan_checklists WHERE token = ?", (candidate,)).fetchone()
        if not exists:
            break
        suffix += 1
        candidate = f"{token}-{suffix}"
    cur = conn.execute(
        "INSERT INTO plan_checklists(volume_id, token, created_at) VALUES (?, ?, ?)",
        (volume_id, candidate, created_at))
    return cur.lastrowid


def _insert_items(conn, checklist_id, reading_ids) -> None:
    for rid in reading_ids:
        conn.execute(
            "INSERT OR IGNORE INTO checklist_items(checklist_id, reading_id) "
            "VALUES (?, ?)", (checklist_id, rid))


def db_path() -> str:
    return os.environ.get("DB_PATH", "app.db")


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db() -> None:
    path = db_path()
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        migrate_legacy_plan_items(conn)
        conn.commit()
    finally:
        conn.close()
