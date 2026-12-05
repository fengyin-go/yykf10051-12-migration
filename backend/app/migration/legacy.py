"""旧版存储读取器：V1 数据库只有一张 ``modules(name, records)`` 表，
``records`` 是整模块记录列表的 JSON 文本（即「旧版模块 JSON」）。

迁移只读取，不修改旧库；切换回滚后旧入口仍按原格式继续写入。
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

LEGACY_MODULES = ("budget", "accept")


class LegacyDBError(RuntimeError):
    pass


def connect_legacy(path: str | Path) -> sqlite3.Connection:
    db_path = Path(path)
    if not db_path.exists():
        raise LegacyDBError(f"旧版数据库不存在：{db_path}")
    conn = sqlite3.connect(str(db_path), timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def read_module_rows(path: str | Path, module: str) -> list[dict[str, Any]]:
    """读取旧库中某个模块的 JSON 记录；模块或表缺失时返回空列表。"""
    with connect_legacy(path) as db:
        table = db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='modules'"
        ).fetchone()
        if table is None:
            raise LegacyDBError(f"旧版数据库缺少 modules 表：{path}")
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
    if row is None:
        return []
    try:
        data = json.loads(row["records"])
    except (json.JSONDecodeError, TypeError) as exc:
        raise LegacyDBError(f"旧库模块 {module} 的 JSON 无法解析：{exc}") from exc
    if not isinstance(data, list):
        raise LegacyDBError(f"旧库模块 {module} 的记录不是列表")
    return [r for r in data if isinstance(r, dict)]


def read_legacy_modules(path: str | Path) -> dict[str, list[dict[str, Any]]]:
    return {module: read_module_rows(path, module) for module in LEGACY_MODULES}


def legacy_source_origin(path: str | Path, module: str, row: dict[str, Any]) -> str:
    """生成可回查的来源描述：库文件 / 表 / 模块键 / 旧行 id / 原编号。"""
    biz_no = (
        row.get("台账编号")
        if module == "budget"
        else row.get("验收编号")
        if module == "accept"
        else None
    )
    row_id = row.get("id")
    return (
        f"legacy-sqlite:{Path(path).resolve()}#modules[{module}]"
        f"(json-row-id={row_id}, biz-no={biz_no})"
    )
