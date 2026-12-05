#!/usr/bin/env python3
"""迁移工具的仓库根入口：等价于 ``python -m app.migration.cli``。

示例：
    python migrate.py make-fixture --legacy runtime/legacy.sqlite3
    python migrate.py migrate --legacy runtime/workbench.sqlite3 \
        --v2 runtime/workbench-v2.sqlite3 --state runtime/cutover.json --verify
    python migrate.py switch --state runtime/cutover.json --fail-first-boot
    python migrate.py rollback --state runtime/cutover.json
    python migrate.py status  --state runtime/cutover.json
    python migrate.py verify  --legacy runtime/workbench.sqlite3 \
        --v2 runtime/workbench-v2.sqlite3
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.migration.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
