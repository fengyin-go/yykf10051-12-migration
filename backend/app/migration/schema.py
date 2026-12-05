"""第 2 版存储 schema：台账/验收的规范化记录 + 独立证据记录 + 核对关系 + 回执。

设计要点：
- 原业务编号（台账编号/验收编号）唯一，迁移重跑按编号幂等 upsert，
  同一历史费用永远只有一笔金额；
- 每条迁移记录都有一条独立证据（迁移凭据），写清原金额与来源；
- 验收与费用的归属通过 ``acceptance_fee_links`` 显式核对，
  只有带可核验证据的链接才计入本次验收费用；
- ``receipts`` 是新回执读模型，回执可回查原编号与原确认时间。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

V2_SCHEMA_VERSION = 2

V2_DDL = """
CREATE TABLE IF NOT EXISTS migration_runs (
    run_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    legacy_db TEXT NOT NULL,
    v2_db TEXT NOT NULL,
    note TEXT,
    report_json TEXT
);

CREATE TABLE IF NOT EXISTS ledger_records (
    id INTEGER PRIMARY KEY,
    receipt_no TEXT NOT NULL UNIQUE,
    ledger_no TEXT NOT NULL UNIQUE,
    amount_cents INTEGER NOT NULL,
    amount_text TEXT NOT NULL,
    category TEXT,
    scheme_ref TEXT,
    owner TEXT,
    note TEXT,
    status TEXT NOT NULL,
    pending INTEGER NOT NULL DEFAULT 1,
    abnormal INTEGER NOT NULL DEFAULT 0,
    review_state TEXT NOT NULL DEFAULT '已核对',
    review_reason TEXT,
    confirmed_at TEXT,
    history_json TEXT NOT NULL DEFAULT '[]',
    source_module TEXT NOT NULL DEFAULT 'budget',
    source_db TEXT,
    source_row_id INTEGER,
    source_fingerprint TEXT NOT NULL UNIQUE,
    evidence_id TEXT,
    linked_accept_no TEXT,
    settle_accept_no TEXT,
    settle_confirmed_at TEXT,
    settle_amount_cents INTEGER,
    migration_run_id TEXT,
    migrated_at TEXT,
    updated_at TEXT,
    raw_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS acceptance_records (
    id INTEGER PRIMARY KEY,
    receipt_no TEXT NOT NULL UNIQUE,
    accept_no TEXT NOT NULL UNIQUE,
    scheme_no TEXT,
    accept_date TEXT,
    conclusion TEXT,
    owner TEXT,
    note TEXT,
    status TEXT NOT NULL,
    pending INTEGER NOT NULL DEFAULT 1,
    abnormal INTEGER NOT NULL DEFAULT 0,
    confirmed_at TEXT,
    history_json TEXT NOT NULL DEFAULT '[]',
    source_db TEXT,
    source_row_id INTEGER,
    source_fingerprint TEXT NOT NULL UNIQUE,
    evidence_id TEXT,
    migration_run_id TEXT,
    migrated_at TEXT,
    updated_at TEXT,
    raw_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS evidence_records (
    evidence_id TEXT PRIMARY KEY,
    evidence_type TEXT NOT NULL,
    module TEXT NOT NULL,
    source_no TEXT NOT NULL,
    source_confirmed_at TEXT,
    amount_cents INTEGER,
    amount_text TEXT,
    source_origin TEXT NOT NULL,
    source_fingerprint TEXT,
    verify_status TEXT NOT NULL DEFAULT 'verified',
    verify_note TEXT,
    ledger_no TEXT,
    accept_no TEXT,
    scheme_no TEXT,
    migration_run_id TEXT,
    created_at TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS acceptance_fee_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    accept_no TEXT NOT NULL,
    ledger_no TEXT NOT NULL,
    evidence_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    source_traceable INTEGER NOT NULL DEFAULT 1,
    relation TEXT NOT NULL DEFAULT 'scheme_match',
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT,
    UNIQUE(accept_no, ledger_no)
);

CREATE TABLE IF NOT EXISTS receipts (
    receipt_no TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    module TEXT NOT NULL,
    source_no TEXT NOT NULL,
    original_confirmed_at TEXT,
    amount_text TEXT,
    amount_cents INTEGER,
    evidence_id TEXT,
    migration_run_id TEXT,
    created_at TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_ledger_review ON ledger_records(review_state);
CREATE INDEX IF NOT EXISTS idx_ledger_scheme ON ledger_records(scheme_ref);
CREATE INDEX IF NOT EXISTS idx_accept_scheme ON acceptance_records(scheme_no);
CREATE INDEX IF NOT EXISTS idx_links_accept ON acceptance_fee_links(accept_no, status);
CREATE INDEX IF NOT EXISTS idx_evidence_accept ON evidence_records(accept_no);
CREATE INDEX IF NOT EXISTS idx_evidence_ledger ON evidence_records(ledger_no);
"""


def connect_v2(path: str | Path) -> sqlite3.Connection:
    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def init_v2_db(path: str | Path) -> sqlite3.Connection:
    """创建（或确认）第 2 版 schema，返回已打开的连接。"""
    conn = connect_v2(path)
    conn.executescript(V2_DDL)
    conn.execute(f"PRAGMA user_version={V2_SCHEMA_VERSION}")
    conn.commit()
    return conn
