"""迁移与独立证据接口：迁移执行、切换/回滚状态、凭据核对、回执回查、
凭凭据补办验收归属、验收费用清单（只有来源可查的项目计入）。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.migration.cutover import arm_switch, read_state, rollback_state
from app.migration.engine import migrate_legacy_to_v2, verify_migration
from app.migration.v2store import ReconcileError, V2Store
from app.storage import data_store

router = APIRouter(prefix="/api/migration", tags=["迁移与凭据"])


class MigrateRequest(BaseModel):
    legacy_db: str | None = None
    v2_db: str | None = None
    state: str | None = None
    run_id: str | None = None
    note: str | None = None
    verify: bool = True


class SwitchRequest(BaseModel):
    state: str | None = None
    legacy_db: str | None = None
    v2_db: str | None = None
    fail_first_boot: bool = False


class RollbackRequest(BaseModel):
    state: str | None = None


class ReconcileRequest(BaseModel):
    credential: str
    ledger_no: str | None = None
    ledger_id: int | None = None
    note: str | None = None


def _v2() -> V2Store:
    if data_store.mode == "v2" and data_store.v2 is not None:
        return data_store.v2
    state = read_state()
    path = state.get("v2_db")
    if not path or not Path(path).exists():
        raise HTTPException(status_code=409, detail="v2 存储尚未迁移或路径未配置")
    return V2Store(path)


@router.get("/status")
def migration_status() -> dict[str, Any]:
    state = read_state()
    payload: dict[str, Any] = {"process_mode": data_store.mode, "state": state}
    v2_path = state.get("v2_db")
    if v2_path and Path(v2_path).exists():
        try:
            payload["v2_counts"] = V2Store(v2_path).migration_counts()
        except Exception as exc:  # noqa: BLE001
            payload["v2_error"] = f"{type(exc).__name__}: {exc}"
    return payload


@router.post("/migrate")
def http_migrate(body: MigrateRequest) -> dict[str, Any]:
    state = read_state(body.state)
    legacy = body.legacy_db or state.get("legacy_db")
    v2 = body.v2_db or state.get("v2_db")
    if not legacy or not v2:
        raise HTTPException(status_code=400, detail="必须提供 legacy_db 与 v2_db（或通过 state 关联）")
    report = migrate_legacy_to_v2(
        legacy_db=legacy, v2_db=v2, state_path=body.state,
        run_id=body.run_id, note=body.note,
    )
    verification = verify_migration(legacy_db=legacy, v2_db=v2) if body.verify else None
    return {"ok": True, "report": report, "verify": verification}


@router.post("/switch")
def http_switch(body: SwitchRequest) -> dict[str, Any]:
    state = arm_switch(
        state_path=body.state, legacy_db=body.legacy_db, v2_db=body.v2_db,
        fail_first_boot=body.fail_first_boot,
    )
    return {
        "ok": True,
        "mode": state["mode"],
        "fail_first_boot": state["fail_first_boot"],
        "state_path": state["state_path"],
        "restart_required": True,
        "message": "切换状态已写入，重启服务后新存储生效",
    }


@router.post("/rollback")
def http_rollback(body: RollbackRequest) -> dict[str, Any]:
    state = rollback_state(body.state)
    return {
        "ok": True,
        "mode": state["mode"],
        "rollback_at": state["rollback_at"],
        "state_path": state["state_path"],
        "restart_required": True,
        "message": "已回退旧版入口，重启服务后原编号查询与确认均可继续使用",
    }


@router.get("/evidence/{evidence_id}")
def get_evidence(evidence_id: str) -> dict[str, Any]:
    evidence = _v2().get_evidence(evidence_id)
    if evidence is None:
        raise HTTPException(status_code=404, detail=f"迁移凭据不存在：{evidence_id}")
    return evidence


@router.get("/accept/{accept_no}/credentials")
def accept_credentials(accept_no: str) -> dict[str, Any]:
    store = _v2()
    credentials = store.list_credentials_for_accept(accept_no)
    if not credentials and store.get_accept(accept_no) is None:
        raise HTTPException(status_code=404, detail=f"完工验收不存在：{accept_no}")
    return {"accept_no": accept_no, "count": len(credentials), "credentials": credentials}


@router.get("/ledger/{ledger_no}/receipt")
def ledger_receipt(ledger_no: str) -> dict[str, Any]:
    store = _v2()
    ledger = store.get_ledger(ledger_no)
    if ledger is None:
        raise HTTPException(status_code=404, detail=f"费用台账不存在：{ledger_no}")
    with store.connect() as db:
        row = db.execute(
            "SELECT * FROM receipts WHERE source_no=? AND module='budget' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (ledger_no,),
        ).fetchone()
        receipt = dict(row) if row else None
    return {
        "receipt": receipt,
        "trace": {
            "receipt_no": ledger.get("receipt_no"),
            "original_ledger_no": ledger.get("台账编号"),
            "original_confirmed_at": ledger.get("确认时间"),
            "original_amount": ledger.get("发生金额"),
            "review_state": ledger.get("核对状态"),
            "evidence_id": ledger.get("evidence_id"),
            "linked_accept_no": ledger.get("关联验收编号"),
        },
        "ledger": ledger,
    }


@router.post("/reconcile")
def reconcile_fee(body: ReconcileRequest) -> dict[str, Any]:
    try:
        result = _v2().reconcile(
            credential=body.credential,
            ledger_no=body.ledger_no,
            ledger_id=body.ledger_id,
            note=body.note,
        )
    except ReconcileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    ledger = result["ledger"]
    return {
        "ok": True,
        "message": f"已凭凭据 {body.credential} 把 {ledger['台账编号']} 补办到完工验收",
        "idempotent": result["idempotent"],
        "entry": ledger,
        "link": result["link"],
        "credential": result["credential"],
    }


@router.get("/accept/{accept_no}/fees")
def accept_fees(accept_no: str) -> dict[str, Any]:
    try:
        return _v2().list_accept_fees(accept_no)
    except ReconcileError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
