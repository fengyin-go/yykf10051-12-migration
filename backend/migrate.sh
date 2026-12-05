#!/usr/bin/env bash
# 费用台账/完工验收 旧版 JSON -> v2 存储迁移工具入口。
# 用法见：.venv/bin/python -m app.migration.cli --help
set -euo pipefail
cd "$(dirname "$0")"
if [ -x ".venv/bin/python" ]; then
  exec .venv/bin/python -m app.migration.cli "$@"
else
  exec python3 -m app.migration.cli "$@"
fi
