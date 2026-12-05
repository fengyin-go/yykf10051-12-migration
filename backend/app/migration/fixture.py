"""构造验收场景使用的旧版 SQLite 库（modules + 模块 JSON）。

固定数据与任务叙述一一对应：

- 费用台账 ``BUDG-300``：草稿、300 元，关联指定方案 ``REPA-2026-001``；
- 费用台账 ``BUDG-540``：已确认、540 元，关联方案为空（关联不清 → 待核），
  带原确认时间与确认历史，迁移必须原样保留；
- 完工验收 ``ACCE-2026-001``：待确认的指定方案完工单
  （迁移切换窗口里由验收员确认）。
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

CANONICAL_SCHEME = "REPA-2026-001"
CANONICAL_ACCEPT_NO = "ACCE-2026-001"
BUDGET_DRAFT_NO = "BUDG-300"
BUDGET_CONFIRMED_NO = "BUDG-540"
CONFIRMED_AT_540 = "2026-11-18T10:30:00+08:00"

CANONICAL_BUDGET: list[dict[str, Any]] = [
    {
        "id": 1,
        "status": "草稿",
        "pending": True,
        "abnormal": False,
        "台账编号": BUDGET_DRAFT_NO,
        "费用类别": "路面养护费",
        "发生金额": 300,
        "关联方案": CANONICAL_SCHEME,
        "负责人": "费用员小林",
        "附注": "草稿登记 300 元，关联指定养护方案",
    },
    {
        "id": 2,
        "status": "已确认",
        "pending": False,
        "abnormal": False,
        "台账编号": BUDGET_CONFIRMED_NO,
        "费用类别": "竣工结算费",
        "发生金额": 540,
        "关联方案": "",
        "负责人": "费用员小林",
        "附注": "历史已确认费用，方案关联为空，需要核对补办",
        "确认时间": CONFIRMED_AT_540,
        "确认历史": [
            {
                "action": "台账确认",
                "at": CONFIRMED_AT_540,
                "from_status": "待确认",
                "to_status": "已确认",
                "operator": "费用员老王",
                "note": "旧入口台账确认",
            }
        ],
    },
]

CANONICAL_ACCEPT: list[dict[str, Any]] = [
    {
        "id": 1,
        "status": "待确认",
        "pending": True,
        "abnormal": False,
        "验收编号": CANONICAL_ACCEPT_NO,
        "养护方案": CANONICAL_SCHEME,
        "验收日期": "2026-11-20",
        "验收结论": "",
        "负责人": "验收员小陈",
        "附注": "指定方案 REPA-2026-001 的完工单，切换窗口内确认",
    }
]


def build_legacy_fixture(path: str | Path, *, with_accept: bool = True) -> Path:
    """在 ``path`` 创建旧版库并写入 canonical budget/accept JSON。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()
    conn = sqlite3.connect(str(target))
    try:
        conn.execute(
            "CREATE TABLE modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
        )
        conn.executemany(
            "INSERT INTO modules(name, records) VALUES (?, ?)",
            [
                ("budget", json.dumps(CANONICAL_BUDGET, ensure_ascii=False)),
                ("accept", json.dumps(CANONICAL_ACCEPT if with_accept else [], ensure_ascii=False)),
            ],
        )
        conn.commit()
    finally:
        conn.close()
    return target
