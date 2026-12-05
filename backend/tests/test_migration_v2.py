"""S11 迁移到 v2 存储的领域测试（进程内，不依赖网络/httpx）。

完整 HTTP 编排验收见 scripts/acceptance_scenario.py（63 条断言）；
本文件覆盖迁移幂等、原值保留、待核分类、故障闸门、门面路由与凭据补办规则。
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from app.migration.cutover import (
    V2FirstBootFailure,
    arm_switch,
    enforce_v2_boot_gate,
    rollback_state,
)
from app.migration.cli import main as cli_main
from app.migration.engine import migrate_legacy_to_v2, verify_migration
from app.migration.fixture import (
    BUDGET_CONFIRMED_NO,
    BUDGET_DRAFT_NO,
    CANONICAL_ACCEPT_NO,
    CANONICAL_SCHEME,
    CONFIRMED_AT_540,
    build_legacy_fixture,
)
from app.migration.v2store import ReconcileError, V2Store
from app.services import SERVICES
from app.storage.facade import data_store

BACKEND = Path(__file__).resolve().parents[1]


@pytest.fixture()
def sandbox(tmp_path: Path) -> dict[str, Path]:
    legacy = tmp_path / "legacy.sqlite3"
    v2 = tmp_path / "v2.sqlite3"
    state = tmp_path / "cutover.json"
    build_legacy_fixture(legacy)
    return {"dir": tmp_path, "legacy": legacy, "v2": v2, "state": state}


def _migrate(sandbox: dict[str, Path], **kw):
    return migrate_legacy_to_v2(
        legacy_db=sandbox["legacy"], v2_db=sandbox["v2"],
        state_path=sandbox["state"], **kw,
    )


def _raw(db_path: Path, sql: str, params=()):
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


def _write_legacy_module(db_path: Path, module: str, rows: list[dict]) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute("SELECT records FROM modules WHERE name=?", (module,)).fetchone()
        data = json.loads(row[0]) if row else []
        data.extend(rows)
        conn.execute(
            "INSERT INTO modules(name, records) VALUES (?,?) "
            "ON CONFLICT(name) DO UPDATE SET records=excluded.records",
            (module, json.dumps(data, ensure_ascii=False)),
        )
        conn.commit()
    finally:
        conn.close()


def _replace_legacy_module(db_path: Path, module: str, rows: list[dict]) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO modules(name, records) VALUES (?,?) "
            "ON CONFLICT(name) DO UPDATE SET records=excluded.records",
            (module, json.dumps(rows, ensure_ascii=False)),
        )
        conn.commit()
    finally:
        conn.close()


class TestMigrationPreservation:
    def test_records_status_amount_and_history_preserved(self, sandbox):
        report = _migrate(sandbox)
        assert report["ok"] is True
        assert report["budget"]["inserted"] == 2
        assert report["budget"]["pending_review"] == [BUDGET_CONFIRMED_NO]
        assert report["budget"]["matched"] == [BUDGET_DRAFT_NO]

        ledgers = {r["ledger_no"]: r for r in _raw(sandbox["v2"], "SELECT * FROM ledger_records")}
        assert ledgers[BUDGET_DRAFT_NO]["status"] == "草稿"
        assert ledgers[BUDGET_DRAFT_NO]["amount_cents"] == 30000
        assert ledgers[BUDGET_CONFIRMED_NO]["status"] == "已确认"
        assert ledgers[BUDGET_CONFIRMED_NO]["amount_cents"] == 54000
        assert ledgers[BUDGET_CONFIRMED_NO]["confirmed_at"] == CONFIRMED_AT_540
        assert ledgers[BUDGET_CONFIRMED_NO]["review_state"] == "待核"
        history = json.loads(ledgers[BUDGET_CONFIRMED_NO]["history_json"])
        assert history[0]["action"] == "台账确认"

        accept = _raw(sandbox["v2"], "SELECT * FROM acceptance_records")[0]
        assert accept["accept_no"] == CANONICAL_ACCEPT_NO
        assert accept["scheme_no"] == CANONICAL_SCHEME
        assert accept["status"] == "待确认"

        result = verify_migration(legacy_db=sandbox["legacy"], v2_db=sandbox["v2"])
        assert result["ok"] is True
        assert not [c for c in result["checks"] if not c["ok"]]

    def test_each_original_number_has_exactly_one_amount_after_repeated_runs(self, sandbox):
        _migrate(sandbox)
        second = _migrate(sandbox, run_id="MIG-SECOND")
        third = _migrate(sandbox, run_id="MIG-THIRD")
        assert second["idempotent_rerun"] is True
        assert third["budget"]["inserted"] == 0

        dups = _raw(
            sandbox["v2"],
            "SELECT ledger_no, COUNT(*) c FROM ledger_records GROUP BY ledger_no HAVING c>1",
        )
        assert dups == []
        counts = {
            t: _raw(sandbox["v2"], f"SELECT COUNT(*) c FROM {t}")[0]["c"]
            for t in ("ledger_records", "acceptance_records", "receipts")
        }
        assert counts == {"ledger_records": 2, "acceptance_records": 1, "receipts": 3}

    def test_migration_credentials_and_receipts_trace_origin(self, sandbox):
        _migrate(sandbox)
        store = V2Store(str(sandbox["v2"]))
        ev = store.get_evidence("EV-BUDG-BUDG-540")
        assert ev["verify_status"] == "verified"
        assert ev["amount_cents"] == 54000
        assert "legacy-sqlite:" in ev["source_origin"] and "modules[budget]" in ev["source_origin"]

        receipt = _raw(sandbox["v2"], "SELECT * FROM receipts WHERE receipt_no=?",
                       ("RCPT-BUDG-BUDG-540",))[0]
        assert receipt["source_no"] == BUDGET_CONFIRMED_NO
        assert receipt["original_confirmed_at"] == CONFIRMED_AT_540
        assert receipt["amount_cents"] == 54000


class TestCutoverGate:
    def test_armed_first_boot_failure_is_one_shot(self, sandbox, monkeypatch):
        arm_switch(state_path=sandbox["state"], legacy_db=sandbox["legacy"],
                   v2_db=sandbox["v2"], fail_first_boot=True)
        with pytest.raises(V2FirstBootFailure, match="V2_FIRST_BOOT_FAILURE"):
            enforce_v2_boot_gate(sandbox["state"])
        state = json.loads(sandbox["state"].read_text(encoding="utf-8"))
        assert state["fail_first_boot"] is False
        assert state["boot_count"] == 1
        # 武装已消费：再次启动不再失败
        enforce_v2_boot_gate(sandbox["state"])
        state = json.loads(sandbox["state"].read_text(encoding="utf-8"))
        assert state["boot_count"] == 2 and state.get("last_boot_ok_at")

    def test_env_fault_works_and_rollback_clears_mode(self, sandbox, monkeypatch):
        arm_switch(state_path=sandbox["state"], v2_db=sandbox["v2"])
        monkeypatch.setenv("V2_STARTUP_FAIL", "1")
        with pytest.raises(V2FirstBootFailure):
            enforce_v2_boot_gate(sandbox["state"])
        monkeypatch.delenv("V2_STARTUP_FAIL")
        rollback_state(sandbox["state"])
        # legacy 模式下闸门直接放行
        enforce_v2_boot_gate(sandbox["state"])
        state = json.loads(sandbox["state"].read_text(encoding="utf-8"))
        assert state["mode"] == "legacy"


class TestWindowWritesAndReMigration:
    def test_window_confirm_and_registration_then_incremental_migration(self, sandbox):
        _migrate(sandbox)
        window_at = "2026-12-05T16:40:00+08:00"
        # 模拟切换窗口里旧入口（modules JSON）的两笔成功业务
        accept_rows = json.loads(
            _raw(sandbox["legacy"], "SELECT records FROM modules WHERE name='accept'")[0]["records"]
        )
        accept_rows[0]["status"] = "已确认"
        accept_rows[0]["pending"] = False
        accept_rows[0]["确认时间"] = window_at
        accept_rows[0]["确认历史"] = [{
            "action": "验收确认", "at": window_at, "from_status": "待确认",
            "to_status": "已确认",
        }]
        _replace_legacy_module(sandbox["legacy"], "accept", accept_rows)
        _write_legacy_module(sandbox["legacy"], "budget", [{
            "id": 3, "status": "草稿", "pending": True, "abnormal": False,
            "台账编号": "BUDG-NEW-001", "费用类别": "方案登记费", "发生金额": 888,
            "关联方案": CANONICAL_SCHEME, "负责人": "费用员小林", "附注": "窗口登记",
            "状态历史": [{"at": window_at, "action": "登记", "to_status": "草稿"}],
        }])

        report = _migrate(sandbox)
        assert report["budget"]["read"] == 3
        assert report["budget"]["inserted"] == 1
        assert set(report["budget"]["matched"]) == {BUDGET_DRAFT_NO, "BUDG-NEW-001"}
        assert report["budget"]["pending_review"] == [BUDGET_CONFIRMED_NO]

        acc = _raw(sandbox["v2"],
                   "SELECT confirmed_at, status FROM acceptance_records WHERE accept_no=?",
                   (CANONICAL_ACCEPT_NO,))[0]
        assert acc["status"] == "已确认" and acc["confirmed_at"] == window_at

        links = _raw(sandbox["v2"],
                     "SELECT ledger_no FROM acceptance_fee_links WHERE accept_no=? AND status='active' "
                     "ORDER BY ledger_no", (CANONICAL_ACCEPT_NO,))
        assert [r["ledger_no"] for r in links] == ["BUDG-300", "BUDG-NEW-001"]

        settle = _raw(sandbox["v2"],
                      "SELECT amount_cents FROM evidence_records WHERE evidence_id='EV-SETTLE-ACCE-2026-001'")
        assert settle[0]["amount_cents"] == 118800


class TestReconcileAndFeeGate:
    def test_reconcile_with_accept_credential_resolves_pending_fee(self, sandbox):
        _migrate(sandbox)
        store = V2Store(str(sandbox["v2"]))
        with pytest.raises(ReconcileError):
            store.reconcile(credential="EV-NOPE", ledger_no=BUDGET_DRAFT_NO)
        with pytest.raises(ReconcileError):
            store.reconcile(credential="EV-ACCEPT-ACCE-2026-001")

        result = store.reconcile(
            credential="EV-ACCEPT-ACCE-2026-001", ledger_no=BUDGET_CONFIRMED_NO)
        assert result["idempotent"] is False
        ledger = result["ledger"]
        assert ledger["发生金额"] == 540 and ledger["status"] == "已确认"
        assert ledger["确认时间"] == CONFIRMED_AT_540  # 原值与确认历史不动
        assert ledger["核对状态"] == "已补办"

        again = store.reconcile(
            credential="EV-ACCEPT-ACCE-2026-001", ledger_no=BUDGET_CONFIRMED_NO)
        assert again["idempotent"] is True
        link_count = _raw(sandbox["v2"],
                           "SELECT COUNT(*) c FROM acceptance_fee_links "
                           "WHERE accept_no=? AND ledger_no=?",
                           (CANONICAL_ACCEPT_NO, BUDGET_CONFIRMED_NO))[0]["c"]
        assert link_count == 1

        fees = store.list_accept_fees(CANONICAL_ACCEPT_NO)
        nos = {f["ledger_no"] for f in fees["fees"]}
        assert nos == {BUDGET_DRAFT_NO, BUDGET_CONFIRMED_NO}
        assert fees["total_amount_cents"] == 84000  # 300 + 540（本夹具无窗口新费用）
        assert all(f["source_traceable"] for f in fees["fees"])

    def test_pending_evidence_cannot_back_reconcile(self, sandbox):
        _migrate(sandbox)
        conn = sqlite3.connect(str(sandbox["v2"]))
        conn.execute(
            "UPDATE evidence_records SET verify_status='pending' WHERE evidence_id=?",
            ("EV-ACCEPT-ACCE-2026-001",),
        )
        conn.commit()
        conn.close()
        store = V2Store(str(sandbox["v2"]))
        with pytest.raises(ReconcileError, match="核验状态"):
            store.reconcile(credential="EV-ACCEPT-ACCE-2026-001",
                            ledger_no=BUDGET_CONFIRMED_NO)

    def test_remigration_preserves_manual_reconcile(self, sandbox):
        _migrate(sandbox)
        store = V2Store(str(sandbox["v2"]))
        store.reconcile(credential="EV-ACCEPT-ACCE-2026-001",
                        ledger_no=BUDGET_CONFIRMED_NO, note="补办")
        _migrate(sandbox)  # 补办后重启迁移
        row = _raw(sandbox["v2"],
                   "SELECT review_state, linked_accept_no, history_json FROM ledger_records "
                   "WHERE ledger_no=?", (BUDGET_CONFIRMED_NO,))[0]
        assert row["review_state"] == "已补办"
        assert row["linked_accept_no"] == CANONICAL_ACCEPT_NO
        assert any(e.get("action") == "凭据补办" for e in json.loads(row["history_json"]))
        assert _raw(sandbox["v2"],
                    "SELECT COUNT(*) c FROM ledger_records WHERE ledger_no=?",
                    (BUDGET_CONFIRMED_NO,))[0]["c"] == 1


class TestFacadeRoutingWithServices:
    def test_budget_and_accept_services_run_on_v2(self, sandbox, monkeypatch):
        _migrate(sandbox)
        monkeypatch.setenv("CUTOVER_STATE", str(sandbox["state"]))
        arm_switch(state_path=sandbox["state"], v2_db=sandbox["v2"])
        data_store.reload()
        try:
            assert data_store.mode == "v2"
            budget_svc = SERVICES["budget"]
            accept_svc = SERVICES["accept"]

            items, total = budget_svc.list_entries(page=1, size=50)
            assert total == 2
            assert {i["台账编号"] for i in items} == {BUDGET_DRAFT_NO, BUDGET_CONFIRMED_NO}

            # 费用台账在 v2 上执行确认：状态与确认时间经投影回写
            draft = next(i for i in items if i["台账编号"] == BUDGET_DRAFT_NO)
            b_entry, b_msg = budget_svc.run_action(draft["id"], "台账确认")
            assert b_entry is not None and b_entry["status"] == "已确认"
            assert b_entry["确认时间"]
            b_stored = V2Store(str(sandbox["v2"])).get_ledger(BUDGET_DRAFT_NO)
            assert b_stored["status"] == "已确认"
            assert b_stored["确认时间"] == b_entry["确认时间"]

            acc_items, _ = accept_svc.list_entries(page=1, size=50)
            acc_id = acc_items[0]["id"]
            entry, msg = accept_svc.run_action(acc_id, "验收确认")
            assert entry is not None and entry["status"] == "已确认"
            assert entry["确认时间"]
            # 动作经门面写回 v2，且历史已落库
            stored = V2Store(str(sandbox["v2"])).get_accept(CANONICAL_ACCEPT_NO)
            assert stored["status"] == "已确认" and stored["确认时间"] == entry["确认时间"]
            # 确认提交后结算结果同步到已方案核对的 BUDG-300（300 元）
            settle = _raw(
                sandbox["v2"],
                "SELECT amount_cents FROM evidence_records "
                "WHERE evidence_id='EV-SETTLE-ACCE-2026-001'",
            )
            assert settle and settle[0]["amount_cents"] == 30000
            b300 = _raw(
                sandbox["v2"],
                "SELECT settle_accept_no, settle_amount_cents FROM ledger_records "
                "WHERE ledger_no=?", (BUDGET_DRAFT_NO,),
            )[0]
            assert b300["settle_accept_no"] == CANONICAL_ACCEPT_NO
            assert b300["settle_amount_cents"] == 30000

            # v2 新登记：编号唯一、按方案自动核对
            created, missing = budget_svc.create_entry({
                "台账编号": "BUDG-LIVE-1", "费用类别": "测试费", "发生金额": "12.50",
                "关联方案": CANONICAL_SCHEME,
            })
            assert missing == [] and created is not None
            live = V2Store(str(sandbox["v2"])).get_ledger("BUDG-LIVE-1")
            assert live["amount_cents"] == 1250
            assert live["核对状态"] == "已核对"
            fees = V2Store(str(sandbox["v2"])).list_accept_fees(CANONICAL_ACCEPT_NO)
            assert "BUDG-LIVE-1" in {f["ledger_no"] for f in fees["fees"]}
        finally:
            monkeypatch.delenv("CUTOVER_STATE", raising=False)
            data_store.reload()
        assert data_store.mode == "legacy"


class TestCli:
    def test_cli_migrate_verify_status(self, sandbox, capsys):
        rc = cli_main(["migrate", "--legacy", str(sandbox["legacy"]),
                       "--v2", str(sandbox["v2"]), "--state", str(sandbox["state"]),
                       "--verify"])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is True and out["verify"]["ok"] is True

        rc = cli_main(["status", "--state", str(sandbox["state"])])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["v2_counts"]["ledger"] == 2


@pytest.mark.skipif(not os.environ.get("S11_RUN_E2E"),
                    reason="完整 HTTP 编排较慢，设置 S11_RUN_E2E=1 时运行 scripts/acceptance_scenario.py")
def test_acceptance_scenario_script(tmp_path: Path):
    script = BACKEND / "scripts" / "acceptance_scenario.py"
    proc = subprocess.run(
        [sys.executable, str(script), "--workdir", str(tmp_path / "e2e")],
        capture_output=True, text=True, timeout=420,
    )
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
    result = json.loads((tmp_path / "e2e" / "acceptance-result.json").read_text(encoding="utf-8"))
    assert result["fail"] == 0 and result["pass"] >= 60
