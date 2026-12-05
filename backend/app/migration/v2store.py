"""第 2 版存储的仓库与「旧模块 JSON 形状」投影。

通用领域服务（``BaseModuleService``）依赖 ``rows/find/edit`` 的列表契约；
本模块把规范化表投影回与旧版行同构的 dict 列表，使 budget/accept 的
登记、动作、历史逻辑无需重写即可运行在 v2 存储上。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterator

from app.migration.money import format_cents, parse_amount
from app.migration.schema import connect_v2, init_v2_db


class V2StorageError(RuntimeError):
    """v2 存储业务约束错误（重复编号、凭据不可用等）。"""


class ReconcileError(V2StorageError):
    pass


V2_MODULES = ("budget", "accept")

_BUDGET_COLUMNS = [
    "id", "receipt_no", "ledger_no", "amount_cents", "amount_text", "category",
    "scheme_ref", "owner", "note", "status", "pending", "abnormal", "review_state",
    "review_reason", "confirmed_at", "history_json", "source_module", "source_db",
    "source_row_id", "source_fingerprint", "evidence_id", "linked_accept_no",
    "settle_accept_no", "settle_confirmed_at", "settle_amount_cents",
    "migration_run_id", "migrated_at", "updated_at", "raw_json",
]
_ACCEPT_COLUMNS = [
    "id", "receipt_no", "accept_no", "scheme_no", "accept_date", "conclusion",
    "owner", "note", "status", "pending", "abnormal", "confirmed_at",
    "history_json", "source_db", "source_row_id", "source_fingerprint",
    "evidence_id", "migration_run_id", "migrated_at", "updated_at", "raw_json",
]


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _loads(text: Any, default: Any) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return default


def _history_views(history: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    confirm = [
        e for e in history
        if isinstance(e, dict)
        and (e.get("to_status") == "已确认" or e.get("action") in ("台账确认", "验收确认"))
    ]
    return history, confirm


class V2Store:
    def __init__(self, path: str):
        self.path = str(path)
        self.conn = init_v2_db(self.path)
        self.conn.close()

    def connect(self) -> sqlite3.Connection:
        return connect_v2(self.path)

    # ------------------------------------------------------------------ 投影
    def load_projection(
        self, db: sqlite3.Connection | None, module: str
    ) -> list[dict[str, Any]]:
        own = db is None
        conn = db or self.connect()
        try:
            if module == "budget":
                rows = conn.execute(
                    "SELECT * FROM ledger_records ORDER BY id"
                ).fetchall()
                return [self._budget_to_dict(r) for r in rows]
            if module == "accept":
                rows = conn.execute(
                    "SELECT * FROM acceptance_records ORDER BY id"
                ).fetchall()
                return [self._accept_to_dict(r) for r in rows]
            return []
        finally:
            if own:
                conn.close()

    @staticmethod
    def _budget_to_dict(r: sqlite3.Row) -> dict[str, Any]:
        raw = _loads(r["raw_json"], {})
        if not isinstance(raw, dict):
            raw = {}
        history = _loads(r["history_json"], [])
        history = history if isinstance(history, list) else []
        all_history, confirm_history = _history_views(history)
        amount_value: Any = raw.get("发生金额")
        if amount_value is None:
            amount_value = r["amount_text"]
            cents = r["amount_cents"]
            if cents is not None and cents % 100 == 0:
                amount_value = cents // 100
        data: dict[str, Any] = dict(raw)  # 保留旧行全部原始字段
        data.update({
            "id": r["id"],
            "台账编号": r["ledger_no"],
            "费用类别": r["category"] if r["category"] is not None else raw.get("费用类别", ""),
            "发生金额": amount_value,
            "关联方案": r["scheme_ref"] if r["scheme_ref"] is not None else raw.get("关联方案", ""),
            "负责人": r["owner"] if r["owner"] is not None else raw.get("负责人", ""),
            "附注": r["note"] if r["note"] is not None else raw.get("附注", ""),
            "status": r["status"],
            "pending": bool(r["pending"]),
            "abnormal": bool(r["abnormal"]),
            "核对状态": r["review_state"],
            "核对说明": r["review_reason"] or "",
            "确认时间": r["confirmed_at"] or "",
            "状态历史": all_history,
            "确认历史": confirm_history,
            "receipt_no": r["receipt_no"],
            "迁移凭据": r["evidence_id"] or "",
            "evidence_id": r["evidence_id"],
            "关联验收编号": r["linked_accept_no"] or "",
            "结算验收编号": r["settle_accept_no"] or "",
            "结算确认时间": r["settle_confirmed_at"] or "",
            "结算金额": format_cents(r["settle_amount_cents"]),
            "amount_cents": r["amount_cents"],
            "source_fingerprint": r["source_fingerprint"],
            "migrated_at": r["migrated_at"],
            "updated_at": r["updated_at"],
        })
        return data

    @staticmethod
    def _accept_to_dict(r: sqlite3.Row) -> dict[str, Any]:
        raw = _loads(r["raw_json"], {})
        if not isinstance(raw, dict):
            raw = {}
        history = _loads(r["history_json"], [])
        history = history if isinstance(history, list) else []
        all_history, confirm_history = _history_views(history)
        data: dict[str, Any] = dict(raw)
        data.update({
            "id": r["id"],
            "验收编号": r["accept_no"],
            "养护方案": r["scheme_no"] if r["scheme_no"] is not None else raw.get("养护方案", ""),
            "验收日期": r["accept_date"] if r["accept_date"] is not None else raw.get("验收日期", ""),
            "验收结论": r["conclusion"] if r["conclusion"] is not None else raw.get("验收结论", ""),
            "负责人": r["owner"] if r["owner"] is not None else raw.get("负责人", ""),
            "附注": r["note"] if r["note"] is not None else raw.get("附注", ""),
            "status": r["status"],
            "pending": bool(r["pending"]),
            "abnormal": bool(r["abnormal"]),
            "确认时间": r["confirmed_at"] or "",
            "状态历史": all_history,
            "确认历史": confirm_history,
            "receipt_no": r["receipt_no"],
            "迁移凭据": r["evidence_id"] or "",
            "evidence_id": r["evidence_id"],
            "amount_cents": r["amount_cents"] if "amount_cents" in r.keys() else None,
            "source_fingerprint": r["source_fingerprint"],
            "migrated_at": r["migrated_at"],
            "updated_at": r["updated_at"],
        })
        return data

    # ------------------------------------------------------------ 投影回写
    def sync_projection(
        self, db: sqlite3.Connection, module: str, records: list[dict[str, Any]]
    ) -> None:
        """把服务层 mutate 过的投影列表持久化；新行插入、旧行按 id 更新。"""
        if module == "budget":
            self._sync_budget(db, records)
        elif module == "accept":
            self._sync_accept(db, records)

    def _sync_budget(self, db: sqlite3.Connection, records: list[dict[str, Any]]) -> None:
        for entry in records:
            entry_id = entry.get("id")
            ledger_no = str(entry.get("台账编号") or "").strip()
            if not ledger_no:
                raise V2StorageError("费用台账记录缺少台账编号，无法写入 v2 存储")
            cents, amount_text = parse_amount(entry.get("发生金额"))
            history = entry.get("状态历史")
            if not isinstance(history, list):
                history = entry.get("确认历史") if isinstance(entry.get("确认历史"), list) else []
            confirmed_at = entry.get("确认时间") or None
            review_state = entry.get("核对状态") or "已核对"
            exists = db.execute(
                "SELECT id FROM ledger_records WHERE id=?", (entry_id,)
            ).fetchone() if entry_id is not None else None
            receipt_no = entry.get("receipt_no") or f"RCPT-BUDG-{ledger_no}"
            if exists:
                db.execute(
                    """UPDATE ledger_records SET
                        receipt_no=?, ledger_no=?, amount_cents=?, amount_text=?,
                        category=?, scheme_ref=?, owner=?, note=?, status=?, pending=?,
                        abnormal=?, review_state=COALESCE(?, review_state),
                        confirmed_at=COALESCE(?, confirmed_at),
                        history_json=?, updated_at=?
                    WHERE id=?""",
                    (
                        receipt_no, ledger_no, cents if cents is not None else 0, amount_text,
                        entry.get("费用类别") or "", entry.get("关联方案") or "",
                        entry.get("负责人") or "", entry.get("附注") or "",
                        entry.get("status") or "草稿", 1 if entry.get("pending") else 0,
                        1 if entry.get("abnormal") else 0, review_state, confirmed_at,
                        json.dumps(history, ensure_ascii=False), now_iso(), entry_id,
                    ),
                )
                self._upsert_receipt(
                    db, receipt_no, "registration", "budget", ledger_no,
                    confirmed_at, amount_text, cents, entry.get("evidence_id"),
                )
            else:
                fingerprint = f"live-budget:{ledger_no}"
                db.execute(
                    """INSERT INTO ledger_records (
                        id, receipt_no, ledger_no, amount_cents, amount_text, category,
                        scheme_ref, owner, note, status, pending, abnormal, review_state,
                        review_reason, confirmed_at, history_json, source_module,
                        source_fingerprint, evidence_id, migrated_at, updated_at, raw_json
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        entry_id if isinstance(entry_id, int) else None,
                        receipt_no, ledger_no, cents if cents is not None else 0, amount_text,
                        entry.get("费用类别") or "", entry.get("关联方案") or "",
                        entry.get("负责人") or "", entry.get("附注") or "",
                        entry.get("status") or "草稿", 1 if entry.get("pending") is not False else 1,
                        1 if entry.get("abnormal") else 0, review_state,
                        entry.get("核对说明"), confirmed_at,
                        json.dumps(history, ensure_ascii=False), "budget", fingerprint,
                        entry.get("evidence_id"), now_iso(), now_iso(),
                        json.dumps(entry, ensure_ascii=False, default=str),
                    ),
                )
                self._upsert_receipt(
                    db, receipt_no, "registration", "budget", ledger_no,
                    confirmed_at, amount_text, cents, entry.get("evidence_id"),
                )
                self._classify_new_ledger(db, ledger_no)

    def _sync_accept(self, db: sqlite3.Connection, records: list[dict[str, Any]]) -> None:
        for entry in records:
            entry_id = entry.get("id")
            accept_no = str(entry.get("验收编号") or "").strip()
            if not accept_no:
                raise V2StorageError("完工验收记录缺少验收编号，无法写入 v2 存储")
            history = entry.get("状态历史")
            if not isinstance(history, list):
                history = entry.get("确认历史") if isinstance(entry.get("确认历史"), list) else []
            confirmed_at = entry.get("确认时间") or None
            exists = db.execute(
                "SELECT id FROM acceptance_records WHERE id=?", (entry_id,)
            ).fetchone() if entry_id is not None else None
            receipt_no = entry.get("receipt_no") or f"RCPT-ACCEPT-{accept_no}"
            if exists:
                db.execute(
                    """UPDATE acceptance_records SET
                        receipt_no=?, accept_no=?, scheme_no=?, accept_date=?, conclusion=?,
                        owner=?, note=?, status=?, pending=?, abnormal=?,
                        confirmed_at=COALESCE(?, confirmed_at), history_json=?, updated_at=?
                    WHERE id=?""",
                    (
                        receipt_no, accept_no, entry.get("养护方案") or "",
                        entry.get("验收日期") or "", entry.get("验收结论") or "",
                        entry.get("负责人") or "", entry.get("附注") or "",
                        entry.get("status") or "草稿", 1 if entry.get("pending") else 0,
                        1 if entry.get("abnormal") else 0, confirmed_at,
                        json.dumps(history, ensure_ascii=False), now_iso(), entry_id,
                    ),
                )
                self._upsert_receipt(
                    db, receipt_no, "confirmation", "accept", accept_no,
                    confirmed_at, None, None, entry.get("evidence_id"),
                )
            else:
                fingerprint = f"live-accept:{accept_no}"
                db.execute(
                    """INSERT INTO acceptance_records (
                        id, receipt_no, accept_no, scheme_no, accept_date, conclusion,
                        owner, note, status, pending, abnormal, confirmed_at, history_json,
                        source_fingerprint, evidence_id, migrated_at, updated_at, raw_json
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        entry_id if isinstance(entry_id, int) else None,
                        receipt_no, accept_no, entry.get("养护方案") or "",
                        entry.get("验收日期") or "", entry.get("验收结论") or "",
                        entry.get("负责人") or "", entry.get("附注") or "",
                        entry.get("status") or "草稿",
                        1 if entry.get("pending") is not False else 1,
                        1 if entry.get("abnormal") else 0, confirmed_at,
                        json.dumps(history, ensure_ascii=False), fingerprint,
                        entry.get("evidence_id"), now_iso(), now_iso(),
                        json.dumps(entry, ensure_ascii=False, default=str),
                    ),
                )
                self._upsert_receipt(
                    db, receipt_no, "registration", "accept", accept_no,
                    confirmed_at, None, None, entry.get("evidence_id"),
                )

    @staticmethod
    def _upsert_receipt(
        db: sqlite3.Connection, receipt_no: str, kind: str, module: str,
        source_no: str, confirmed_at: str | None, amount_text: str | None,
        amount_cents: int | None, evidence_id: str | None, run_id: str | None = None,
    ) -> None:
        db.execute(
            """INSERT INTO receipts (
                receipt_no, kind, module, source_no, original_confirmed_at,
                amount_text, amount_cents, evidence_id, migration_run_id, created_at, payload_json
            ) VALUES (?,?,?,?,?,?,?,?,?,?, '{}')
            ON CONFLICT(receipt_no) DO UPDATE SET
                kind=excluded.kind, module=excluded.module, source_no=excluded.source_no,
                original_confirmed_at=COALESCE(excluded.original_confirmed_at, receipts.original_confirmed_at),
                amount_text=COALESCE(excluded.amount_text, receipts.amount_text),
                amount_cents=COALESCE(excluded.amount_cents, receipts.amount_cents),
                evidence_id=COALESCE(excluded.evidence_id, receipts.evidence_id)""",
            (receipt_no, kind, module, source_no, confirmed_at, amount_text,
             amount_cents, evidence_id, run_id, now_iso()),
        )

    def _classify_new_ledger(self, db: sqlite3.Connection, ledger_no: str) -> None:
        """新登记费用按关联方案自动核对完工单；辨不清则列待核。"""
        ledger = db.execute(
            "SELECT * FROM ledger_records WHERE ledger_no=?", (ledger_no,)
        ).fetchone()
        if ledger is None:
            return
        scheme = (ledger["scheme_ref"] or "").strip()
        accept = None
        if scheme:
            accept = db.execute(
                "SELECT * FROM acceptance_records WHERE TRIM(scheme_no)=? OR accept_no=? LIMIT 1",
                (scheme, scheme),
            ).fetchone()
        if accept is not None:
            match_ev = f"EV-MATCH-{accept['accept_no']}-{ledger_no}"
            db.execute(
                """INSERT OR IGNORE INTO evidence_records (
                    evidence_id, evidence_type, module, source_no, source_confirmed_at,
                    amount_cents, amount_text, source_origin, source_fingerprint,
                    verify_status, verify_note, ledger_no, accept_no, scheme_no,
                    migration_run_id, created_at, payload_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (match_ev, "scheme_match", "budget", ledger_no, ledger["confirmed_at"],
                 ledger["amount_cents"], ledger["amount_text"],
                 f"v2-live:budget/{ledger_no} <-> accept/{accept['accept_no']} scheme={scheme}",
                 ledger["source_fingerprint"], "verified", "新登记按关联方案自动核对",
                 ledger_no, accept["accept_no"], scheme, None, now_iso(), "{}"),
            )
            db.execute(
                """INSERT INTO acceptance_fee_links (
                    accept_no, ledger_no, evidence_id, amount_cents, source_traceable,
                    relation, status, created_at, updated_at
                ) VALUES (?,?,?,?,1,'scheme_match','active',?,?)
                ON CONFLICT(accept_no, ledger_no) DO UPDATE SET
                    evidence_id=excluded.evidence_id, amount_cents=excluded.amount_cents,
                    source_traceable=1, relation='scheme_match', status='active', updated_at=excluded.updated_at""",
                (accept["accept_no"], ledger_no, match_ev, ledger["amount_cents"],
                 now_iso(), now_iso()),
            )
            db.execute(
                "UPDATE ledger_records SET review_state='已核对', review_reason=?, "
                "linked_accept_no=?, updated_at=? WHERE ledger_no=?",
                (f"关联方案 {scheme} 与完工验收 {accept['accept_no']} 一致",
                 accept["accept_no"], now_iso(), ledger_no),
            )
        else:
            reason = "关联方案为空，无法辨认验收归属" if not scheme else f"关联方案「{scheme}」无对应完工单"
            db.execute(
                "UPDATE ledger_records SET review_state='待核', review_reason=?, updated_at=? "
                "WHERE ledger_no=?",
                (reason, now_iso(), ledger_no),
            )

    # ------------------------------------------------------------ 查询/核对
    def get_ledger(self, ledger_no: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM ledger_records WHERE ledger_no=?", (ledger_no,)
            ).fetchone()
            return self._budget_to_dict(row) if row else None

    def get_accept(self, accept_no: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM acceptance_records WHERE accept_no=?", (accept_no,)
            ).fetchone()
            return self._accept_to_dict(row) if row else None

    def get_evidence(self, evidence_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM evidence_records WHERE evidence_id=?", (evidence_id,)
            ).fetchone()
            return dict(row) if row else None

    def list_credentials_for_accept(self, accept_no: str) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM evidence_records WHERE accept_no=? ORDER BY created_at, evidence_id",
                (accept_no,),
            ).fetchall()
            return [dict(r) for r in rows]

    def reconcile(
        self,
        *,
        credential: str,
        ledger_no: str | None = None,
        ledger_id: int | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """用完工验收的迁移凭据把一笔（可能关联不清的）旧费用补办到该验收。

        规则：凭据必须存在且核验通过、必须指向确定的完工单；费用必须存在；
        幂等——同一验收+台账重复补办不会产生第二笔金额或第二条链接。
        """
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            ev = db.execute(
                "SELECT * FROM evidence_records WHERE evidence_id=?", (credential,)
            ).fetchone()
            if ev is None:
                raise ReconcileError(f"迁移凭据不存在：{credential}")
            if ev["verify_status"] != "verified":
                raise ReconcileError(f"凭据 {credential} 核验状态为 {ev['verify_status']}，不能用于补办")
            accept_no = ev["accept_no"]
            if not accept_no:
                raise ReconcileError(f"凭据 {credential} 未指向任何完工验收，不能作为验收归属依据")
            accept = db.execute(
                "SELECT accept_no FROM acceptance_records WHERE accept_no=?", (accept_no,)
            ).fetchone()
            if accept is None:
                raise ReconcileError(f"凭据指向的完工验收 {accept_no} 不存在")

            ledger_row = None
            if ledger_no:
                ledger_row = db.execute(
                    "SELECT * FROM ledger_records WHERE ledger_no=?", (ledger_no,)
                ).fetchone()
            elif ledger_id is not None:
                ledger_row = db.execute(
                    "SELECT * FROM ledger_records WHERE id=?", (ledger_id,)
                ).fetchone()
            else:
                raise ReconcileError("必须提供台账编号或台账 id")
            if ledger_row is None:
                raise ReconcileError("费用台账记录不存在，无法补办")
            ledger_no = ledger_row["ledger_no"]

            existing = db.execute(
                "SELECT * FROM acceptance_fee_links WHERE accept_no=? AND ledger_no=?",
                (accept_no, ledger_no),
            ).fetchone()
            idempotent = bool(existing and existing["status"] == "active")

            link_ev_id = credential
            if not idempotent:
                rcn_ev = f"EV-RCN-{accept_no}-{ledger_no}"
                db.execute(
                    """INSERT OR IGNORE INTO evidence_records (
                        evidence_id, evidence_type, module, source_no, source_confirmed_at,
                        amount_cents, amount_text, source_origin, source_fingerprint,
                        verify_status, verify_note, ledger_no, accept_no, scheme_no,
                        migration_run_id, created_at, payload_json
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        rcn_ev, "manual_reconcile", "budget", ledger_no,
                        ledger_row["confirmed_at"], ledger_row["amount_cents"],
                        ledger_row["amount_text"],
                        f"credential={credential}; reconcile accept={accept_no}",
                        ledger_row["source_fingerprint"], "verified",
                        note or "凭完工验收迁移凭据补办验收归属",
                        ledger_no, accept_no, ev["scheme_no"],
                        None, now_iso(),
                        json.dumps({"based_on_credential": credential, "note": note},
                                   ensure_ascii=False),
                    ),
                )
                db.execute(
                    """INSERT INTO acceptance_fee_links (
                        accept_no, ledger_no, evidence_id, amount_cents, source_traceable,
                        relation, status, created_at, updated_at
                    ) VALUES (?,?,?,?,1,'credential_reconcile','active',?,?)
                    ON CONFLICT(accept_no, ledger_no) DO UPDATE SET
                        evidence_id=excluded.evidence_id, amount_cents=excluded.amount_cents,
                        source_traceable=1, relation='credential_reconcile',
                        status='active', updated_at=excluded.updated_at""",
                    (accept_no, ledger_no, link_ev_id, ledger_row["amount_cents"],
                     now_iso(), now_iso()),
                )

            history = _loads(ledger_row["history_json"], [])
            if not isinstance(history, list):
                history = []
            if not idempotent:
                history.append({
                    "at": now_iso(),
                    "action": "凭据补办",
                    "from_status": ledger_row["status"],
                    "to_status": ledger_row["status"],
                    "from_review": ledger_row["review_state"],
                    "to_review": "已补办",
                    "credential": credential,
                    "accept_no": accept_no,
                    "note": note or "凭迁移凭据核对来源后补办验收归属",
                    "source": "v2-reconcile",
                })
            db.execute(
                """UPDATE ledger_records SET
                    review_state='已补办',
                    review_reason=?,
                    linked_accept_no=?,
                    history_json=?,
                    updated_at=?
                WHERE ledger_no=?""",
                (f"凭迁移凭据 {credential} 补办至完工验收 {accept_no}",
                 accept_no, json.dumps(history, ensure_ascii=False), now_iso(), ledger_no),
            )
            db.commit()

        ledger = self.get_ledger(ledger_no)
        link = self.get_link(accept_no, ledger_no)
        return {
            "idempotent": idempotent,
            "ledger": ledger,
            "link": link,
            "credential": self.get_evidence(credential),
        }

    def get_link(self, accept_no: str, ledger_no: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM acceptance_fee_links WHERE accept_no=? AND ledger_no=?",
                (accept_no, ledger_no),
            ).fetchone()
            return dict(row) if row else None

    def list_accept_fees(self, accept_no: str) -> dict[str, Any]:
        with self.connect() as db:
            accept_row = db.execute(
                "SELECT * FROM acceptance_records WHERE accept_no=?", (accept_no,)
            ).fetchone()
            if accept_row is None:
                raise ReconcileError(f"完工验收不存在：{accept_no}")
            link_rows = db.execute(
                """SELECT l.*, lr.status AS ledger_status, lr.review_state,
                          lr.confirmed_at AS ledger_confirmed_at, lr.amount_text,
                          lr.receipt_no AS ledger_receipt_no, lr.owner, lr.note,
                          e.source_origin, e.verify_status AS evidence_verify,
                          e.evidence_type, e.source_confirmed_at AS evidence_confirmed_at
                   FROM acceptance_fee_links l
                   JOIN ledger_records lr ON lr.ledger_no = l.ledger_no
                   LEFT JOIN evidence_records e ON e.evidence_id = l.evidence_id
                   WHERE l.accept_no=? AND l.status='active'
                   ORDER BY l.id""",
                (accept_no,),
            ).fetchall()
            fees = []
            total = 0
            for r in link_rows:
                traceable = bool(r["source_traceable"]) and r["evidence_verify"] == "verified" \
                    and bool(r["source_origin"])
                total += r["amount_cents"] or 0
                fees.append({
                    "ledger_no": r["ledger_no"],
                    "receipt_no": r["ledger_receipt_no"],
                    "amount_cents": r["amount_cents"],
                    "amount": (r["amount_cents"] // 100 if (r["amount_cents"] or 0) % 100 == 0
                               else round((r["amount_cents"] or 0) / 100, 2)),
                    "amount_text": r["amount_text"],
                    "ledger_status": r["ledger_status"],
                    "review_state": r["review_state"],
                    "confirmed_at": r["ledger_confirmed_at"],
                    "owner": r["owner"],
                    "note": r["note"],
                    "evidence_id": r["evidence_id"],
                    "evidence_type": r["evidence_type"],
                    "source_origin": r["source_origin"],
                    "source_confirmed_at": r["evidence_confirmed_at"],
                    "source_traceable": traceable,
                    "relation": r["relation"],
                    "link_created_at": r["created_at"],
                })
            linked_nos = {f["ledger_no"] for f in fees}
            candidates = [
                self._budget_to_dict(r)
                for r in db.execute(
                    "SELECT * FROM ledger_records WHERE review_state='待核' ORDER BY id"
                ).fetchall()
                if r["ledger_no"] not in linked_nos
            ]
            return {
                "accept_no": accept_no,
                "accept_status": accept_row["status"],
                "scheme_no": accept_row["scheme_no"],
                "accept_confirmed_at": accept_row["confirmed_at"],
                "fees": fees,
                "fee_count": len(fees),
                "total_amount_cents": total,
                "total_amount_text": format_cents(total),
                "traceable_only": True,
                "pending_verify_candidates": [
                    {"ledger_no": c["台账编号"], "amount": c["发生金额"],
                     "review_reason": c["核对说明"]}
                    for c in candidates
                ],
            }

    def migration_counts(self) -> dict[str, int]:
        with self.connect() as db:
            def count(table: str) -> int:
                return db.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()["c"]
            return {
                "ledger": count("ledger_records"),
                "accept": count("acceptance_records"),
                "evidence": count("evidence_records"),
                "links": count("acceptance_fee_links"),
                "receipts": count("receipts"),
                "pending_review": db.execute(
                    "SELECT COUNT(*) AS c FROM ledger_records WHERE review_state='待核'"
                ).fetchone()["c"],
            }
