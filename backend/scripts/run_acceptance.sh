#!/usr/bin/env bash
# 运行 S11 迁移全链路验收（草稿 300 / 已确认 540 → 切换失败 → 回滚 → 重迁 → 凭据补办）。
set -euo pipefail
cd "$(dirname "$0")/.."
if [ -x ".venv/bin/python" ]; then
  PY=".venv/bin/python"
else
  PY="python3"
fi
exec "$PY" scripts/acceptance_scenario.py "$@"
