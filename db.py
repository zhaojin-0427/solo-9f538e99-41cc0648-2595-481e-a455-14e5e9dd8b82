"""SQLite 持久化：印版、着墨格、观测、展签结论、残拓对位。"""

import os
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS blocks (
  id     INTEGER PRIMARY KEY AUTOINCREMENT,
  name   TEXT NOT NULL,
  color  TEXT NOT NULL,
  hex    TEXT NOT NULL DEFAULT '#888888'
);
CREATE TABLE IF NOT EXISTS block_cells (
  block_id INTEGER NOT NULL REFERENCES blocks(id) ON DELETE CASCADE,
  x INTEGER NOT NULL CHECK (x BETWEEN 0 AND 31),
  y INTEGER NOT NULL CHECK (y BETWEEN 0 AND 31),
  PRIMARY KEY (block_id, x, y)
);
CREATE TABLE IF NOT EXISTS observations (
  x INTEGER NOT NULL CHECK (x BETWEEN 0 AND 31),
  y INTEGER NOT NULL CHECK (y BETWEEN 0 AND 31),
  color TEXT NOT NULL,
  PRIMARY KEY (x, y)
);
-- 展签结论：a 先于 b 印刷。status: active=在展签上, pending=待复核（已撤下）
CREATE TABLE IF NOT EXISTS label_entries (
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  a_id    INTEGER,
  b_id    INTEGER,
  a_name  TEXT NOT NULL,
  b_name  TEXT NOT NULL,
  a_color TEXT NOT NULL,
  b_color TEXT NOT NULL,
  status  TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'pending')),
  reason  TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
-- 残拓对位作业：两张残拓与印版格图横向对位（行号已对齐，仅整格横移）
-- baseline 为开始对位时印版着墨格快照，写回前据以检查原版是否被改动
CREATE TABLE IF NOT EXISTS align_sessions (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  block_id INTEGER NOT NULL REFERENCES blocks(id) ON DELETE CASCADE,
  width    INTEGER NOT NULL CHECK (width BETWEEN 1 AND 32),
  left_min INTEGER NOT NULL,
  left_max INTEGER NOT NULL,
  baseline TEXT NOT NULL,
  status   TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done')),
  confirmed_left INTEGER,
  created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
-- 对位点记：sheet=1 第一张（版面坐标），sheet=2 第二张（纸面坐标，x 为距纸左缘列数）
-- inked: 1=着墨 0=留白。点记随点随存，写回被退回时点记仍保留。
CREATE TABLE IF NOT EXISTS align_marks (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id INTEGER NOT NULL REFERENCES align_sessions(id) ON DELETE CASCADE,
  sheet      INTEGER NOT NULL CHECK (sheet IN (1, 2)),
  x          INTEGER NOT NULL CHECK (x BETWEEN 0 AND 31),
  y          INTEGER NOT NULL CHECK (y BETWEEN 0 AND 31),
  inked      INTEGER NOT NULL CHECK (inked IN (0, 1)),
  UNIQUE (session_id, sheet, x, y)
);
"""


def connect(db_path):
    directory = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(db_path):
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()
