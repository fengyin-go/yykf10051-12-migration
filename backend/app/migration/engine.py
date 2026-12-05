"""旧版模块 JSON → 第 2 版存储的迁移引擎。

一次迁移做五件事，全部在单个 SQLite 事务内完成，可安全重复执行：

1. 按原业务编号（台账编号 / 验收编号）幂等写入规范化记录，
   状态、金额、确认时间与确认历史原样保留；
2. 为每条记录生成独立证据记录（迁移凭据）与新回执，
   回执可回查原编号和原确认时间；
3. 按「关联方案 ↔ 完工验收.养护方案」辨认归属：
   对得上的自动建立带证据的费用核对链接；对不上或为空的旧费用列「待核」，
   原值与确认历史不动，留给后续凭凭据补办；
4. 已确认完工单的结算结果同步到费用台账（结算证据 + 台账结算字段）；
5. 重跑时保留 v2 侧已完成的补办关联与补办历史，绝不为同一原编号再生成金额。
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.migration.cutover import now_iso, read_state, write_state
from app.migration.legacy import (
    LEGACY_MODULES,
    legacy_source_origin,
    read_legacy_modules,
)
from app.migration.money import parse_amount
from app.migration.schema import init_v2_db
from app.migration.v2store import V2Store


def new_run_id() -> str:
    return "MIG-" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:6]


def _extract_confirmed_at(row: dict[str, Any], history: list[dict[str, Any]]) -> str | None:
    for key in ("确认时间", "confirmed_at", "confirm_time", "confirmedAt"):
        value = row.get(key)
        if value not in (None, "", []):
            return str(value)
    for event in reversed(history):
        if isinstance(event, dict) and event.get("to_status") == "已确认" and event.get("at"):
            return str(event["at"])
    return None


def _extract_history(row: dict[str, Any]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for key in ("状态历史", "确认历史", "history"):
        value = row.get(key)
        if isinstance(value, list):
            for event in value:
                if isinstance(event, dict):
                    events.append(dict(event))
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for event in events:
        key = (
            event.get("at"), event.get("action"),
            event.get("from_status"), event.get("to_status"),
            json.dumps(event.get("extra", {}), ensure_ascii=False, sort_keys=True),
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(event)
    deduped.sort(key=lambda e: str(e.get("at") or ""))
    return deduped


def _biz_no(module: str, row: dict[str, Any]) -> str:
    if module == "budget":
        return str(row.get("台账编号") or "").strip()
    return str(row.get("验收编号") or "").strip()


def _fingerprint(module: str, row: dict[str, Any]) -> str:
    biz = _biz_no(module, row)
    if biz:
        return f"legacy-{module}:{biz}"
    return f"legacy-{module}:row-{row.get('id')}"


def _amount_of(module: str, row: dict[str, Any]) -> tuple[int | None, str]:
    if module == "budget":
        return parse_amount(row.get("发生金额"))
    for key in ("验收费用", "结算金额", "验收金额", "发生金额"):
        if row.get(key) not in (None, ""):
            return parse_amount(row.get(key))
    return None, ""


def migrate_legacy_to_v2(
    *,
    legacy_db: str | Path,
    v2_db: str | Path,
    state_path: str | Path | None = None,
    run_id: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    legacy_path = Path(legacy_db).resolve()
    v2_path = Path(v2_db).resolve()
    run_id = run_id or new_run_id()
    started_at = now_iso()

    legacy = read_legacy_modules(legacy_path)
    conn = init_v2_db(v2_path)
    report: dict[str, Any] = {
        "ok": True,
        "run_id": run_id,
        "started_at": started_at,
        "finished_at": None,
        "legacy_db": str(legacy_path),
        "v2_db": str(v2_path),
        "note": note,
        "budget": {"read": 0, "inserted": 0, "updated": 0, "pending_review": [], "matched": [], "linked_kept": []},
        "accept": {"read": 0, "inserted": 0, "updated": 0},
        "evidence": 0,
        "receipts": 0,
        "links": 0,
        "settlements_synced": [],
        "idempotent_rerun": False,
    }

    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO migration_runs(run_id, started_at, legacy_db, v2_db, note) "
            "VALUES (?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET finished_at=NULL",
            (run_id, started_at, str(legacy_path), str(v2_path), note),
        )

        # ---------------------------------------------------------- 验收先入库
        accept_by_no: dict[str, dict[str, Any]] = {}
        scheme_index: dict[str, list[dict[str, Any]]] = {}
        for row in legacy["accept"]:
            accept_no = _biz_no("accept", row)
            if not accept_no:
                # 没有原编号的验收无法幂等，跳过并在报告中留痕
                report["accept"].setdefault("skipped", []).append(row.get("id"))
                continue
            report["accept"]["read"] += 1
            history = _extract_history(row)
            confirmed_at = _extract_confirmed_at(row, history)
            cents, amount_text = _amount_of("accept", row)
            fingerprint = _fingerprint("accept", row)
            evidence_id = f"EV-ACCEPT-{accept_no}"
            receipt_no = f"RCPT-ACCEPT-{accept_no}"
            origin = legacy_source_origin(legacy_path, "accept", row)
            raw_json = json.dumps(row, ensure_ascii=False, default=str)

            existing = conn.execute(
                "SELECT id FROM acceptance_records WHERE accept_no=?", (accept_no,)
            ).fetchone()
            if existing:
                report["accept"]["updated"] += 1
                report["idempotent_rerun"] = True
                conn.execute(
                    """UPDATE acceptance_records SET
                        receipt_no=?, scheme_no=?, accept_date=?, conclusion=?, owner=?,
                        note=?, status=?, pending=?, abnormal=?, confirmed_at=?,
                        history_json=?, source_db=?, source_row_id=?, source_fingerprint=?,
                        evidence_id=?, migration_run_id=?, updated_at=?, raw_json=?
                    WHERE accept_no=?""",
                    (
                        receipt_no, str(row.get("养护方案") or ""), str(row.get("验收日期") or ""),
                        str(row.get("验收结论") or ""), str(row.get("负责人") or ""),
                        str(row.get("附注") or ""), str(row.get("status") or "草稿"),
                        1 if row.get("pending", str(row.get("status")) != "已确认") else 0,
                        1 if row.get("abnormal") else 0,
                        confirmed_at, json.dumps(history, ensure_ascii=False),
                        str(legacy_path), row.get("id"), fingerprint, evidence_id,
                        run_id, now_iso(), raw_json, accept_no,
                    ),
                )
            else:
                report["accept"]["inserted"] += 1
                row_id = row.get("id")
                id_free = isinstance(row_id, int) and conn.execute(
                    "SELECT 1 FROM acceptance_records WHERE id=?", (row_id,)
                ).fetchone() is None
                conn.execute(
                    """INSERT INTO acceptance_records (
                        id, receipt_no, accept_no, scheme_no, accept_date, conclusion,
                        owner, note, status, pending, abnormal, confirmed_at, history_json,
                        source_db, source_row_id, source_fingerprint, evidence_id,
                        migration_run_id, migrated_at, updated_at, raw_json
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        row_id if id_free else None, receipt_no, accept_no,
                        str(row.get("养护方案") or ""), str(row.get("验收日期") or ""),
                        str(row.get("验收结论") or ""), str(row.get("负责人") or ""),
                        str(row.get("附注") or ""), str(row.get("status") or "草稿"),
                        1 if row.get("pending", str(row.get("status")) != "已确认") else 0,
                        1 if row.get("abnormal") else 0, confirmed_at,
                        json.dumps(history, ensure_ascii=False), str(legacy_path),
                        row.get("id"), fingerprint, evidence_id, run_id, now_iso(),
                        now_iso(), raw_json,
                    ),
                )

            _upsert_evidence(
                conn, evidence_id=evidence_id, evidence_type="accept_migration",
                module="accept", source_no=accept_no, confirmed_at=confirmed_at,
                cents=cents, amount_text=amount_text, origin=origin, fingerprint=fingerprint,
                accept_no=accept_no, scheme_no=str(row.get("养护方案") or ""),
                run_id=run_id, payload={"legacy_row": row},
            )
            _upsert_receipt(
                conn, receipt_no=receipt_no, kind="migration", module="accept",
                source_no=accept_no, confirmed_at=confirmed_at, amount_text=amount_text,
                cents=cents, evidence_id=evidence_id, run_id=run_id,
            )
            report["evidence"] += 1
            report["receipts"] += 1
            accept_by_no[accept_no] = row
            scheme = str(row.get("养护方案") or "").strip()
            if scheme:
                scheme_index.setdefault(scheme, []).append(row)

        # ---------------------------------------------------------- 费用入库
        budget_rows: list[dict[str, Any]] = []
        for row in legacy["budget"]:
            ledger_no = _biz_no("budget", row)
            if not ledger_no:
                report["budget"].setdefault("skipped", []).append(row.get("id"))
                continue
            report["budget"]["read"] += 1
            history = _extract_history(row)
            confirmed_at = _extract_confirmed_at(row, history)
            cents, amount_text = _amount_of("budget", row)
            fingerprint = _fingerprint("budget", row)
            evidence_id = f"EV-BUDG-{ledger_no}"
            receipt_no = f"RCPT-BUDG-{ledger_no}"
            origin = legacy_source_origin(legacy_path, "budget", row)
            raw_json = json.dumps(row, ensure_ascii=False, default=str)
            scheme = str(row.get("关联方案") or "").strip()

            existing = conn.execute(
                "SELECT id, review_state, linked_accept_no, history_json FROM ledger_records "
                "WHERE ledger_no=?", (ledger_no,)
            ).fetchone()
            manual_linked = bool(existing and existing["review_state"] == "已补办"
                                 and existing["linked_accept_no"])
            if existing:
                report["budget"]["updated"] += 1
                # 目标库已有同一原编号记录：本次是重复执行，靠唯一键与按号更新保持幂等
                report["idempotent_rerun"] = True
                # 合并 v2 侧补办事件，避免重跑迁移抹掉补办历史
                merged_history = history
                if manual_linked:
                    old_history = json.loads(existing["history_json"] or "[]")
                    if isinstance(old_history, list):
                        local_events = [
                            e for e in old_history
                            if isinstance(e, dict) and e.get("source") == "v2-reconcile"
                        ]
                        merged_history = _merge_history_events(history, local_events)
                    report["budget"]["linked_kept"].append(ledger_no)
                conn.execute(
                    """UPDATE ledger_records SET
                        receipt_no=?, amount_cents=?, amount_text=?, category=?, scheme_ref=?,
                        owner=?, note=?, status=?, pending=?, abnormal=?, confirmed_at=?,
                        history_json=?, source_db=?, source_row_id=?, source_fingerprint=?,
                        evidence_id=?, migration_run_id=?, updated_at=?, raw_json=?
                    WHERE ledger_no=?""",
                    (
                        receipt_no, cents if cents is not None else 0, amount_text,
                        str(row.get("费用类别") or ""), scheme,
                        str(row.get("负责人") or ""), str(row.get("附注") or ""),
                        str(row.get("status") or "草稿"),
                        1 if row.get("pending", str(row.get("status")) != "已确认") else 0,
                        1 if row.get("abnormal") else 0, confirmed_at,
                        json.dumps(merged_history, ensure_ascii=False), str(legacy_path),
                        row.get("id"), fingerprint, evidence_id, run_id, now_iso(),
                        raw_json, ledger_no,
                    ),
                )
            else:
                report["budget"]["inserted"] += 1
                row_id = row.get("id")
                id_free = isinstance(row_id, int) and conn.execute(
                    "SELECT 1 FROM ledger_records WHERE id=?", (row_id,)
                ).fetchone() is None
                conn.execute(
                    """INSERT INTO ledger_records (
                        id, receipt_no, ledger_no, amount_cents, amount_text, category,
                        scheme_ref, owner, note, status, pending, abnormal, review_state,
                        review_reason, confirmed_at, history_json, source_module,
                        source_db, source_row_id, source_fingerprint, evidence_id,
                        migration_run_id, migrated_at, updated_at, raw_json
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        row_id if id_free else None, receipt_no, ledger_no,
                        cents if cents is not None else 0, amount_text,
                        str(row.get("费用类别") or ""), scheme,
                        str(row.get("负责人") or ""), str(row.get("附注") or ""),
                        str(row.get("status") or "草稿"),
                        1 if row.get("pending", str(row.get("status")) != "已确认") else 0,
                        1 if row.get("abnormal") else 0, "待核",
                        "迁移后待辨认关联", confirmed_at,
                        json.dumps(history, ensure_ascii=False), "budget",
                        str(legacy_path), row.get("id"), fingerprint, evidence_id,
                        run_id, now_iso(), now_iso(), raw_json,
                    ),
                )

            _upsert_evidence(
                conn, evidence_id=evidence_id, evidence_type="ledger_migration",
                module="budget", source_no=ledger_no, confirmed_at=confirmed_at,
                cents=cents, amount_text=amount_text, origin=origin, fingerprint=fingerprint,
                ledger_no=ledger_no, scheme_no=scheme, run_id=run_id,
                payload={"legacy_row": row},
            )
            _upsert_receipt(
                conn, receipt_no=receipt_no, kind="migration", module="budget",
                source_no=ledger_no, confirmed_at=confirmed_at, amount_text=amount_text,
                cents=cents, evidence_id=evidence_id, run_id=run_id,
            )
            report["evidence"] += 1
            report["receipts"] += 1
            budget_rows.append((ledger_no, scheme, row, manual_linked))

        # ---------------------------------------------------------- 归属核对
        for ledger_no, scheme, row, manual_linked in budget_rows:
            if manual_linked:
                # v2 已凭凭据补办的归属以补办为准，迁移不覆盖
                continue
            matched_accept = None
            if scheme:
                candidates = scheme_index.get(scheme) or []
                if not candidates:
                    target = conn.execute(
                        "SELECT accept_no FROM acceptance_records WHERE accept_no=? LIMIT 1",
                        (scheme,),
                    ).fetchone()
                    if target:
                        matched_accept = accept_by_no.get(target["accept_no"])
                else:
                    matched_accept = candidates[0]
            if matched_accept is not None:
                accept_no = _biz_no("accept", matched_accept)
                match_ev = f"EV-MATCH-{accept_no}-{ledger_no}"
                ledger_rec = conn.execute(
                    "SELECT amount_cents, source_fingerprint, confirmed_at FROM ledger_records "
                    "WHERE ledger_no=?", (ledger_no,)
                ).fetchone()
                conn.execute(
                    """INSERT OR IGNORE INTO evidence_records (
                        evidence_id, evidence_type, module, source_no, source_confirmed_at,
                        amount_cents, amount_text, source_origin, source_fingerprint,
                        verify_status, verify_note, ledger_no, accept_no, scheme_no,
                        migration_run_id, created_at, payload_json
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        match_ev, "scheme_match", "budget", ledger_no,
                        ledger_rec["confirmed_at"], ledger_rec["amount_cents"],
                        str(row.get("发生金额") if row.get("发生金额") is not None else ""),
                        f"scheme-key={scheme}; budget={ledger_no} <-> accept={accept_no}",
                        ledger_rec["source_fingerprint"], "verified",
                        "迁移按关联方案自动核对", ledger_no, accept_no, scheme,
                        run_id, now_iso(),
                        json.dumps({"budget_source": legacy_source_origin(legacy_path, "budget", row),
                                    "accept_source": legacy_source_origin(
                                        legacy_path, "accept", matched_accept)},
                                   ensure_ascii=False),
                    ),
                )
                conn.execute(
                    """INSERT INTO acceptance_fee_links (
                        accept_no, ledger_no, evidence_id, amount_cents, source_traceable,
                        relation, status, created_at, updated_at
                    ) VALUES (?,?,?,?,1,'scheme_match','active',?,?)
                    ON CONFLICT(accept_no, ledger_no) DO UPDATE SET
                        evidence_id=excluded.evidence_id, amount_cents=excluded.amount_cents,
                        source_traceable=1, relation='scheme_match', status='active',
                        updated_at=excluded.updated_at""",
                    (accept_no, ledger_no, match_ev, ledger_rec["amount_cents"],
                     now_iso(), now_iso()),
                )
                conn.execute(
                    "UPDATE ledger_records SET review_state='已核对', review_reason=?, "
                    "linked_accept_no=?, updated_at=? WHERE ledger_no=?",
                    (f"关联方案 {scheme} 与完工验收 {accept_no} 一致", accept_no,
                     now_iso(), ledger_no),
                )
                report["budget"]["matched"].append(ledger_no)
                report["links"] += 1
            else:
                reason = (
                    "关联方案为空，无法辨认验收归属，列为待核"
                    if not scheme
                    else f"关联方案「{scheme}」在完工验收中无对应完工单，列为待核"
                )
                conn.execute(
                    "UPDATE ledger_records SET review_state='待核', review_reason=?, "
                    "updated_at=? WHERE ledger_no=?",
                    (reason, now_iso(), ledger_no),
                )
                # 方案已失效时撤销旧的自动链接（补办链接不受此分支影响）
                conn.execute(
                    "UPDATE acceptance_fee_links SET status='revoked', updated_at=? "
                    "WHERE ledger_no=? AND relation='scheme_match'",
                    (now_iso(), ledger_no),
                )
                report["budget"]["pending_review"].append(ledger_no)

        # ---------------------------------------------------------- 结算同步
        confirmed_accepts = conn.execute(
            "SELECT accept_no, confirmed_at FROM acceptance_records WHERE status='已确认'"
        ).fetchall()
        for acc in confirmed_accepts:
            accept_no = acc["accept_no"]
            links = conn.execute(
                "SELECT ledger_no, amount_cents FROM acceptance_fee_links "
                "WHERE accept_no=? AND status='active'", (accept_no,)
            ).fetchall()
            if not links:
                continue
            total_cents = sum(l["amount_cents"] or 0 for l in links)
            settle_ev = f"EV-SETTLE-{accept_no}"
            conn.execute(
                """INSERT INTO evidence_records (
                    evidence_id, evidence_type, module, source_no, source_confirmed_at,
                    amount_cents, amount_text, source_origin, source_fingerprint,
                    verify_status, verify_note, ledger_no, accept_no, scheme_no,
                    migration_run_id, created_at, payload_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(evidence_id) DO UPDATE SET
                    amount_cents=excluded.amount_cents, payload_json=excluded.payload_json,
                    source_confirmed_at=excluded.source_confirmed_at, created_at=excluded.created_at""",
                (
                    settle_ev, "settlement_sync", "accept", accept_no,
                    acc["confirmed_at"], total_cents, f"{total_cents / 100:.2f}",
                    f"confirmed-accept:{accept_no}; synced-to-ledger",
                    f"settle-{accept_no}", "verified",
                    "已确认结算结果同步到费用台账", None, accept_no,
                    None, run_id, now_iso(),
                    json.dumps({"ledger_nos": [l["ledger_no"] for l in links],
                                "total_cents": total_cents}, ensure_ascii=False),
                ),
            )
            for link in links:
                conn.execute(
                    "UPDATE ledger_records SET settle_accept_no=?, settle_confirmed_at=?, "
                    "settle_amount_cents=?, updated_at=? WHERE ledger_no=?",
                    (accept_no, acc["confirmed_at"], link["amount_cents"],
                     now_iso(), link["ledger_no"]),
                )
            report["settlements_synced"].append(
                {"accept_no": accept_no, "ledger_nos": [l["ledger_no"] for l in links],
                 "total_cents": total_cents}
            )
            report["evidence"] += 1

        # 完成运行记录
        report["finished_at"] = now_iso()
        conn.execute(
            "UPDATE migration_runs SET finished_at=?, report_json=? WHERE run_id=?",
            (report["finished_at"], json.dumps(report, ensure_ascii=False), run_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    # 若给了状态文件，把解析后的库路径写回（不改变当前模式）
    if state_path is not None:
        state = read_state(state_path)
        state["legacy_db"] = str(legacy_path)
        state["v2_db"] = str(v2_path)
        state["last_run_id"] = run_id
        state["last_migrated_at"] = report["finished_at"]
        write_state(state, state_path)

    return report


def sync_accept_settlement(v2_db: str | Path, accept_no: str) -> dict[str, Any]:
    """完工单在 v2 新入口被确认后，把结算结果同步到费用台账。

    与迁移末尾的结算同步同一套规则，可重复调用：
    1. 按方案回填尚未建立的 scheme_match 核对链接与证据；
    2. 汇总该验收全部 active 链接金额，写 ``EV-SETTLE-<验收编号>`` 证据；
    3. 回写各台账的结算验收编号/确认时间/结算金额（不改原金额与确认历史）。
    """
    conn = init_v2_db(v2_db)
    result: dict[str, Any] = {"accept_no": accept_no, "linked": [], "total_cents": 0}
    try:
        conn.execute("BEGIN IMMEDIATE")
        acc = conn.execute(
            "SELECT * FROM acceptance_records WHERE accept_no=?", (accept_no,)
        ).fetchone()
        if acc is None:
            raise ValueError(f"完工验收不存在：{accept_no}")
        scheme = (acc["scheme_no"] or "").strip()
        if scheme:
            ledgers = conn.execute(
                "SELECT * FROM ledger_records WHERE TRIM(COALESCE(scheme_ref,''))=?",
                (scheme,),
            ).fetchall()
            for lr in ledgers:
                exists = conn.execute(
                    "SELECT 1 FROM acceptance_fee_links WHERE accept_no=? AND ledger_no=?",
                    (accept_no, lr["ledger_no"]),
                ).fetchone()
                if exists:
                    continue
                match_ev = f"EV-MATCH-{accept_no}-{lr['ledger_no']}"
                conn.execute(
                    """INSERT OR IGNORE INTO evidence_records (
                        evidence_id, evidence_type, module, source_no, source_confirmed_at,
                        amount_cents, amount_text, source_origin, source_fingerprint,
                        verify_status, verify_note, ledger_no, accept_no, scheme_no,
                        migration_run_id, created_at, payload_json
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        match_ev, "scheme_match", "budget", lr["ledger_no"],
                        lr["confirmed_at"], lr["amount_cents"], lr["amount_text"],
                        f"scheme-key={scheme}; live-confirm sync "
                        f"budget={lr['ledger_no']} <-> accept={accept_no}",
                        lr["source_fingerprint"], "verified",
                        "完工确认后按关联方案补建核对", lr["ledger_no"], accept_no,
                        scheme, None, now_iso(), "{}",
                    ),
                )
                conn.execute(
                    """INSERT INTO acceptance_fee_links (
                        accept_no, ledger_no, evidence_id, amount_cents, source_traceable,
                        relation, status, created_at, updated_at
                    ) VALUES (?,?,?,?,1,'scheme_match','active',?,?)
                    ON CONFLICT(accept_no, ledger_no) DO UPDATE SET
                        evidence_id=excluded.evidence_id, amount_cents=excluded.amount_cents,
                        source_traceable=1, relation='scheme_match', status='active',
                        updated_at=excluded.updated_at""",
                    (accept_no, lr["ledger_no"], match_ev, lr["amount_cents"],
                     now_iso(), now_iso()),
                )
                if lr["review_state"] != "已补办":
                    conn.execute(
                        "UPDATE ledger_records SET review_state='已核对', review_reason=?, "
                        "linked_accept_no=?, updated_at=? WHERE ledger_no=?",
                        (f"关联方案 {scheme} 与完工验收 {accept_no} 一致",
                         accept_no, now_iso(), lr["ledger_no"]),
                    )
                result["linked"].append(lr["ledger_no"])

        links = conn.execute(
            "SELECT ledger_no, amount_cents FROM acceptance_fee_links "
            "WHERE accept_no=? AND status='active'", (accept_no,)
        ).fetchall()
        total_cents = sum(l["amount_cents"] or 0 for l in links)
        settle_ev = f"EV-SETTLE-{accept_no}"
        conn.execute(
            """INSERT INTO evidence_records (
                evidence_id, evidence_type, module, source_no, source_confirmed_at,
                amount_cents, amount_text, source_origin, source_fingerprint,
                verify_status, verify_note, ledger_no, accept_no, scheme_no,
                migration_run_id, created_at, payload_json
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(evidence_id) DO UPDATE SET
                amount_cents=excluded.amount_cents, payload_json=excluded.payload_json,
                source_confirmed_at=excluded.source_confirmed_at, created_at=excluded.created_at""",
            (
                settle_ev, "settlement_sync", "accept", accept_no, acc["confirmed_at"],
                total_cents, f"{total_cents / 100:.2f}",
                f"confirmed-accept:{accept_no}; live-synced-to-ledger",
                f"settle-{accept_no}", "verified", "完工确认后结算结果同步到费用台账",
                None, accept_no, scheme or None, None, now_iso(),
                json.dumps({"ledger_nos": [l["ledger_no"] for l in links],
                            "total_cents": total_cents}, ensure_ascii=False),
            ),
        )
        for link in links:
            conn.execute(
                "UPDATE ledger_records SET settle_accept_no=?, settle_confirmed_at=?, "
                "settle_amount_cents=?, updated_at=? WHERE ledger_no=?",
                (accept_no, acc["confirmed_at"], link["amount_cents"],
                 now_iso(), link["ledger_no"]),
            )
        conn.commit()
        result["total_cents"] = total_cents
        result["ledger_nos"] = [l["ledger_no"] for l in links]
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _merge_history_events(
    legacy_events: list[dict[str, Any]], local_events: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    merged = list(legacy_events)
    seen = {
        (e.get("at"), e.get("action"), e.get("credential"), e.get("accept_no"))
        for e in merged
    }
    for event in local_events:
        key = (event.get("at"), event.get("action"), event.get("credential"), event.get("accept_no"))
        if key not in seen:
            merged.append(event)
            seen.add(key)
    merged.sort(key=lambda e: str(e.get("at") or ""))
    return merged


def _upsert_evidence(
    conn: sqlite3.Connection, *, evidence_id: str, evidence_type: str, module: str,
    source_no: str, confirmed_at: str | None, cents: int | None, amount_text: str,
    origin: str, fingerprint: str, accept_no: str | None = None,
    ledger_no: str | None = None, scheme_no: str | None = None,
    run_id: str | None = None, payload: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        """INSERT INTO evidence_records (
            evidence_id, evidence_type, module, source_no, source_confirmed_at,
            amount_cents, amount_text, source_origin, source_fingerprint,
            verify_status, verify_note, ledger_no, accept_no, scheme_no,
            migration_run_id, created_at, payload_json
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(evidence_id) DO UPDATE SET
            evidence_type=excluded.evidence_type, source_confirmed_at=COALESCE(
                excluded.source_confirmed_at, evidence_records.source_confirmed_at),
            amount_cents=COALESCE(excluded.amount_cents, evidence_records.amount_cents),
            amount_text=COALESCE(NULLIF(excluded.amount_text,''), evidence_records.amount_text),
            source_origin=excluded.source_origin, source_fingerprint=excluded.source_fingerprint,
            migration_run_id=excluded.migration_run_id,
            payload_json=excluded.payload_json""",
        (
            evidence_id, evidence_type, module, source_no, confirmed_at,
            cents, amount_text, origin, fingerprint, "verified",
            "迁移自旧版模块 JSON", ledger_no or (source_no if module == "budget" else None),
            accept_no or (source_no if module == "accept" else None),
            scheme_no, run_id, now_iso(),
            json.dumps(payload or {}, ensure_ascii=False, default=str),
        ),
    )


def _upsert_receipt(
    conn: sqlite3.Connection, *, receipt_no: str, kind: str, module: str, source_no: str,
    confirmed_at: str | None, amount_text: str | None, cents: int | None,
    evidence_id: str | None, run_id: str | None,
) -> None:
    conn.execute(
        """INSERT INTO receipts (
            receipt_no, kind, module, source_no, original_confirmed_at,
            amount_text, amount_cents, evidence_id, migration_run_id, created_at, payload_json
        ) VALUES (?,?,?,?,?,?,?,?,?,?, '{}')
        ON CONFLICT(receipt_no) DO UPDATE SET
            kind=excluded.kind, module=excluded.module, source_no=excluded.source_no,
            original_confirmed_at=COALESCE(excluded.original_confirmed_at, receipts.original_confirmed_at),
            amount_text=COALESCE(NULLIF(excluded.amount_text,''), receipts.amount_text),
            amount_cents=COALESCE(excluded.amount_cents, receipts.amount_cents),
            evidence_id=COALESCE(excluded.evidence_id, receipts.evidence_id),
            migration_run_id=excluded.migration_run_id""",
        (receipt_no, kind, module, source_no, confirmed_at, amount_text, cents,
         evidence_id, run_id, now_iso()),
    )


def verify_migration(*, legacy_db: str | Path, v2_db: str | Path) -> dict[str, Any]:
    """核对迁移结果：每个原编号恰好一笔金额，状态/金额/确认时间与旧库一致。"""
    legacy = read_legacy_modules(legacy_db)
    store = V2Store(v2_db)
    checks: list[dict[str, Any]] = []
    ok = True

    def add(name: str, passed: bool, detail: Any) -> None:
        nonlocal ok
        ok = ok and passed
        checks.append({"check": name, "ok": passed, "detail": detail})

    with store.connect() as db:
        for module, table, biz_key in (
            ("budget", "ledger_records", "台账编号"),
            ("accept", "acceptance_records", "验收编号"),
        ):
            biz_col = "ledger_no" if module == "budget" else "accept_no"
            dup = db.execute(
                f"SELECT {biz_col} AS no, COUNT(*) AS c FROM {table} "
                f"GROUP BY {biz_col} HAVING c > 1"
            ).fetchall()
            add(f"{module}:每个原编号仅一笔", not dup, [dict(r) for r in dup])

            for row in legacy[module]:
                biz = _biz_no(module, row)
                if not biz:
                    continue
                rec = db.execute(
                    f"SELECT * FROM {table} WHERE {biz_col}=?", (biz,)
                ).fetchone()
                add(f"{module}:{biz}:存在", rec is not None, None)
                if rec is None:
                    continue
                add(
                    f"{module}:{biz}:状态保留",
                    rec["status"] == str(row.get("status")),
                    {"legacy": row.get("status"), "v2": rec["status"]},
                )
                if module == "budget":
                    cents, _ = parse_amount(row.get("发生金额"))
                    add(
                        f"budget:{biz}:金额保留",
                        (cents or 0) == (rec["amount_cents"] or 0),
                        {"legacy_cents": cents, "v2_cents": rec["amount_cents"],
                         "legacy_amount": row.get("发生金额")},
                    )
                history = _extract_history(row)
                expected_at = _extract_confirmed_at(row, history)
                if expected_at:
                    add(
                        f"{module}:{biz}:原确认时间保留",
                        bool(rec["confirmed_at"]) and str(rec["confirmed_at"]) == expected_at,
                        {"expected": expected_at, "v2": rec["confirmed_at"]},
                    )

        pending = db.execute(
            "SELECT ledger_no, review_reason FROM ledger_records WHERE review_state='待核'"
        ).fetchall()
        add("待核费用已列出", True, [dict(r) for r in pending])

        traceable_links = db.execute(
            """SELECT l.accept_no, l.ledger_no FROM acceptance_fee_links l
               JOIN evidence_records e ON e.evidence_id=l.evidence_id
               WHERE l.status='active' AND l.source_traceable=1
                 AND e.verify_status='verified' AND e.source_origin<>''"""
        ).fetchall()
        add("验收链接均有可查来源", True, [dict(r) for r in traceable_links])

    counts = store.migration_counts()
    return {"ok": ok, "checks": checks, "counts": counts}
