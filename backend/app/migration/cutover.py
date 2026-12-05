"""上线切换状态：旧版入口（legacy JSON）与第 2 版存储（v2 SQLite）之间的开关。

状态保存在一个 JSON 文件里（路径由 ``CUTOVER_STATE`` 指定），
迁移 CLI、切换/回滚命令和服务进程共享同一份状态，保证：

- ``switch`` 把模式切到 ``v2``，并可武装一次性「首次启动故障」；
- 新服务首次启动执行 :func:`enforce_v2_boot_gate`，命中故障注入则
  消费武装并抛出 :class:`V2FirstBootFailure`，uvicorn 以非零码退出；
- ``rollback`` 把模式切回 ``legacy``，旧入口原库原编号继续可用；
- 重新迁移后再次 ``switch``（不再武装故障）即可正常启动。
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MODE_LEGACY = "legacy"
MODE_V2 = "v2"

BOOT_FAILURE_MARKER = "V2_FIRST_BOOT_FAILURE"


class V2FirstBootFailure(RuntimeError):
    """新存储上线后首次启动失败（故障注入或真实初始化错误）。"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def default_state_path() -> Path:
    return Path(
        os.environ.get(
            "CUTOVER_STATE",
            str(Path.cwd() / "runtime" / "cutover.json"),
        )
    )


def default_legacy_db() -> str:
    return os.environ.get("WORKBENCH_DB", str(Path.cwd() / "runtime" / "workbench.sqlite3"))


def default_v2_db() -> str:
    return os.environ.get("V2_DB", str(Path.cwd() / "runtime" / "workbench-v2.sqlite3"))


def read_state(path: str | Path | None = None) -> dict[str, Any]:
    state_path = Path(path) if path else default_state_path()
    if not state_path.exists():
        return {
            "mode": MODE_LEGACY,
            "state_path": str(state_path),
            "legacy_db": default_legacy_db(),
            "v2_db": default_v2_db(),
            "fail_first_boot": False,
            "boot_count": 0,
        }
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        data = {}
    data.setdefault("mode", MODE_LEGACY)
    data.setdefault("state_path", str(state_path))
    data.setdefault("legacy_db", default_legacy_db())
    data.setdefault("v2_db", default_v2_db())
    data.setdefault("fail_first_boot", False)
    data.setdefault("boot_count", 0)
    return data


def write_state(state: dict[str, Any], path: str | Path | None = None) -> Path:
    state_path = Path(path) if path else Path(state.get("state_path") or default_state_path())
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state["state_path"] = str(state_path)
    state["updated_at"] = now_iso()
    fd, tmp_name = tempfile.mkstemp(prefix=".cutover-", suffix=".json", dir=str(state_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_name, state_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return state_path


def arm_switch(
    *,
    state_path: str | Path | None = None,
    legacy_db: str | Path | None = None,
    v2_db: str | Path | None = None,
    fail_first_boot: bool = False,
    run_id: str | None = None,
) -> dict[str, Any]:
    state = read_state(state_path)
    state["mode"] = MODE_V2
    if legacy_db is not None:
        state["legacy_db"] = str(Path(legacy_db).resolve())
    if v2_db is not None:
        state["v2_db"] = str(Path(v2_db).resolve())
    state["fail_first_boot"] = bool(fail_first_boot)
    state["switched_at"] = now_iso()
    state["rollback_at"] = None
    if run_id:
        state["active_run_id"] = run_id
    write_state(state, state_path)
    return state


def rollback_state(state_path: str | Path | None = None) -> dict[str, Any]:
    state = read_state(state_path)
    state["mode"] = MODE_LEGACY
    state["fail_first_boot"] = False
    state["rollback_at"] = now_iso()
    write_state(state, state_path)
    return state


def _env_fault_armed() -> bool:
    return os.environ.get("V2_STARTUP_FAIL", os.environ.get("MIGRATION_FAIL_FIRST_BOOT", "")).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _flag_file(state: dict[str, Any]) -> Path:
    return Path(state["state_path"]).parent / "v2-fail-once.flag"


def enforce_v2_boot_gate(state_path: str | Path | None = None) -> None:
    """服务在 v2 模式启动时调用；命中故障注入则记录并抛出启动失败。

    故障来源（任一命中即可）：
    1. 切换时武装的 ``fail_first_boot`` 一次性标志（消费后清除）；
    2. 环境变量 ``V2_STARTUP_FAIL=1``（测试显式控制，不自动清除）；
    3. 状态目录下的 ``v2-fail-once.flag`` 文件（消费后删除）。
    """
    state = read_state(state_path)
    if state.get("mode") != MODE_V2:
        return

    armed = bool(state.get("fail_first_boot"))
    env_armed = _env_fault_armed()
    flag = _flag_file(state)
    file_armed = flag.exists()

    if armed or file_armed or env_armed:
        state["boot_count"] = int(state.get("boot_count", 0)) + 1
        state["last_boot_error"] = f"{BOOT_FAILURE_MARKER}: 切换后首次启动故障注入"
        state["last_boot_error_at"] = now_iso()
        if armed:
            state["fail_first_boot"] = False  # 一次性：本次失败已消费武装
        if file_armed:
            try:
                flag.unlink()
            except OSError:
                pass
        write_state(state, state_path)
        raise V2FirstBootFailure(
            f"{BOOT_FAILURE_MARKER}：第 2 版存储在上线切换后的首次启动失败"
            f"（armed={armed}, env={env_armed}, flag={file_armed}）"
        )

    state["boot_count"] = int(state.get("boot_count", 0)) + 1
    state["last_boot_ok_at"] = now_iso()
    state.pop("last_boot_error", None)
    write_state(state, state_path)
