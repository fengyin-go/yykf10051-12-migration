"""迁移命令行入口：

    python -m app.migration.cli make-fixture --legacy runtime/legacy-demo.sqlite3
    python -m app.migration.cli migrate   --legacy <旧库> --v2 <新库> [--state cutover.json]
    python -m app.migration.cli switch    --state cutover.json [--fail-first-boot]
    python -m app.migration.cli rollback  --state cutover.json
    python -m app.migration.cli status    [--state cutover.json]
    python -m app.migration.cli verify    --legacy <旧库> --v2 <新库>

所有命令默认输出 JSON，便于验收脚本与运维编排解析。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from app.migration.cutover import (
    arm_switch,
    read_state,
    rollback_state,
)
from app.migration.engine import migrate_legacy_to_v2, verify_migration
from app.migration.fixture import build_legacy_fixture
from app.migration.v2store import V2Store


def _emit(payload: dict[str, Any], indent: int = 2) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=indent, default=str))


def _resolve_paths(args: argparse.Namespace) -> tuple[str, str, str | None]:
    state_path = getattr(args, "state", None)
    state = read_state(state_path)
    legacy = args.legacy or state.get("legacy_db")
    v2 = args.v2 or state.get("v2_db")
    if not legacy:
        raise SystemExit("缺少 --legacy 旧库路径（也可先通过 --state 关联）")
    if not v2:
        raise SystemExit("缺少 --v2 新库路径（也可先通过 --state 关联）")
    return legacy, v2, state_path


def cmd_make_fixture(args: argparse.Namespace) -> int:
    path = build_legacy_fixture(args.legacy)
    _emit({"ok": True, "command": "make-fixture", "legacy_db": str(path)})
    return 0


def cmd_migrate(args: argparse.Namespace) -> int:
    legacy, v2, state_path = _resolve_paths(args)
    report = migrate_legacy_to_v2(
        legacy_db=legacy,
        v2_db=v2,
        state_path=state_path,
        run_id=args.run_id,
        note=args.note,
    )
    verification = verify_migration(legacy_db=legacy, v2_db=v2) if args.verify else None
    _emit({"ok": True, "command": "migrate", "report": report, "verify": verification})
    if verification and not verification["ok"]:
        return 2
    return 0


def cmd_switch(args: argparse.Namespace) -> int:
    state = arm_switch(
        state_path=args.state,
        legacy_db=args.legacy,
        v2_db=args.v2,
        fail_first_boot=args.fail_first_boot,
    )
    _emit({
        "ok": True,
        "command": "switch",
        "mode": state["mode"],
        "fail_first_boot": state["fail_first_boot"],
        "state_path": state["state_path"],
        "hint": "重启服务使新存储生效；若武装了首次启动故障，v2 进程将启动失败",
        "state": state,
    })
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    state = rollback_state(args.state)
    _emit({
        "ok": True,
        "command": "rollback",
        "mode": state["mode"],
        "rollback_at": state["rollback_at"],
        "state_path": state["state_path"],
        "hint": "重启服务即回到旧版模块 JSON 入口，旧库中的成功登记/确认仍可按原编号查询",
    })
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    state = read_state(args.state)
    payload: dict[str, Any] = {"ok": True, "command": "status", "state": state}
    v2_path = state.get("v2_db")
    if v2_path and Path(v2_path).exists():
        try:
            payload["v2_counts"] = V2Store(v2_path).migration_counts()
        except Exception as exc:  # noqa: BLE001 - 状态命令需要把存储异常展示出来
            payload["v2_error"] = str(exc)
    _emit(payload)
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    result = verify_migration(legacy_db=args.legacy, v2_db=args.v2)
    failed = [c for c in result["checks"] if not c["ok"]]
    _emit({"ok": result["ok"], "command": "verify", "counts": result["counts"],
           "failed_checks": failed, "checks_total": len(result["checks"])})
    return 0 if result["ok"] else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="app.migration.cli",
        description="费用台账/完工验收 旧版模块 JSON → v2 存储迁移与切换工具",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_fixture = sub.add_parser("make-fixture", help="生成包含 300 草稿/540 已确认的旧库夹具")
    p_fixture.add_argument("--legacy", required=True)
    p_fixture.set_defaults(func=cmd_make_fixture)

    p_migrate = sub.add_parser("migrate", help="执行（可重复的幂等）迁移")
    p_migrate.add_argument("--legacy")
    p_migrate.add_argument("--v2")
    p_migrate.add_argument("--state")
    p_migrate.add_argument("--run-id")
    p_migrate.add_argument("--note")
    p_migrate.add_argument("--verify", action="store_true", help="迁移后立即核对")
    p_migrate.set_defaults(func=cmd_migrate)

    p_switch = sub.add_parser("switch", help="把上线模式切到 v2")
    p_switch.add_argument("--state")
    p_switch.add_argument("--legacy")
    p_switch.add_argument("--v2")
    p_switch.add_argument("--fail-first-boot", action="store_true",
                          help="武装一次性故障：v2 首次启动失败")
    p_switch.set_defaults(func=cmd_switch)

    p_rollback = sub.add_parser("rollback", help="回退到旧版入口")
    p_rollback.add_argument("--state")
    p_rollback.set_defaults(func=cmd_rollback)

    p_status = sub.add_parser("status", help="查看切换状态与 v2 计数")
    p_status.add_argument("--state")
    p_status.set_defaults(func=cmd_status)

    p_verify = sub.add_parser("verify", help="核对迁移一致性（每原编号一笔金额等）")
    p_verify.add_argument("--legacy", required=True)
    p_verify.add_argument("--v2", required=True)
    p_verify.set_defaults(func=cmd_verify)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:  # noqa: BLE001 - CLI 顶层统一输出错误 JSON
        _emit({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return 1


if __name__ == "__main__":
    sys.exit(main())
