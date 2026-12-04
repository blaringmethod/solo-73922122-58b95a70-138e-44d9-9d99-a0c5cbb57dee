"""SQLite 存取层：释读条目、转引关系、卷册、核对结果。"""
from __future__ import annotations

import os
import sqlite3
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

CREATE TABLE IF NOT EXISTS plan_items (
    -- 最近一次试算给出的各卷待核条目，供回报时把"核过但未相符"的条目也记入核对结果
    volume_id  INTEGER NOT NULL REFERENCES volumes(id)  ON DELETE CASCADE,
    reading_id INTEGER NOT NULL REFERENCES readings(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY (volume_id, reading_id)
);
"""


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
        conn.commit()
    finally:
        conn.close()
