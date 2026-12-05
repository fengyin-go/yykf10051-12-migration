#!/usr/bin/env python3
"""S11 验收场景：费用台账 + 完工验收 旧版模块 JSON → v2 存储迁移全链路。

严格按照任务叙述编排并断言：

1. 含草稿 300 元（BUDG-300）与已确认 540 元（BUDG-540）的旧库迁移到 v2，
   两条记录状态/金额/原确认时间保留；关联不清的 BUDG-540 列为「待核」。
2. 切换窗口在旧入口完成两笔业务：验收员确认指定完工单 ACCE-2026-001、
   费用员为方案 REPA-2026-001 登记新金额 BUDG-NEW-001=888；
   武装故障后首次 v2 启动失败；回滚旧版后用原编号仍可查到新金额与完工确认。
3. 重新迁移与切换：每个原台账号只有一笔金额；新回执可回查原编号与原确认时间；
   重跑迁移不产生重复金额，且保留补办结果。
4. 在新入口确认指定方案完工单（幂等），凭其迁移凭据把待核的 BUDG-540
   补办到验收；验收费用清单只含来源可查（独立证据）的项目。

仅使用标准库；服务进程通过 backend/.venv 的 uvicorn 启动。
用法：python scripts/acceptance_scenario.py [--workdir DIR] [--port PORT]
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

BACKEND = Path(__file__).resolve().parents[1]
VENV_PY = BACKEND / ".venv" / "bin" / "python"
PY = str(VENV_PY) if VENV_PY.exists() else sys.executable

PASS = 0
FAIL = 0
FAILURES: list[str] = []


def check(name: str, condition: bool, detail: Any = None) -> None:
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        FAILURES.append(name)
        print(f"  [FAIL] {name} :: {json.dumps(detail, ensure_ascii=False, default=str)[:500]}")


def section(title: str) -> None:
    print(f"\n===== {title} =====")


# ---------------------------------------------------------------- 基础工具
def run_cli(*args: str, cwd: Path = BACKEND, env: dict[str, str] | None = None) -> tuple[int, dict[str, Any] | None, str]:
    proc = subprocess.run(
        [PY, "-m", "app.migration.cli", *args],
        cwd=str(cwd), capture_output=True, text=True, env=env or os.environ.copy(),
        timeout=120,
    )
    data = None
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        pass
    if proc.returncode != 0 and data is None:
        print("  CLI stderr:", proc.stderr[-1200:])
    return proc.returncode, data, proc.stdout


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Http:
    def __init__(self, port: int):
        self.base = f"http://127.0.0.1:{port}"

    def call(self, method: str, path: str, body: dict[str, Any] | None = None,
             query: dict[str, str] | None = None, timeout: float = 10) -> tuple[int, Any]:
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return exc.code, json.loads(raw)
            except json.JSONDecodeError:
                return exc.code, {"raw": raw}
        except urllib.error.URLError as exc:
            return 0, {"error": str(exc)}

    def wait_health(self, timeout: float = 30) -> dict[str, Any] | None:
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            status, data = self.call("GET", "/api/health", timeout=2)
            if status == 200 and isinstance(data, dict) and data.get("ok"):
                return data
            last = data
            time.sleep(0.5)
        return last


class Server:
    def __init__(self, workdir: Path, port: int, log_name: str, extra_env: dict[str, str]):
        self.workdir = workdir
        self.port = port
        self.log_path = workdir / log_name
        self.log_fh = open(self.log_path, "w", encoding="utf-8")
        env = os.environ.copy()
        env.update({k: str(v) for k, v in extra_env.items()})
        env["PYTHONUNBUFFERED"] = "1"
        self.proc = subprocess.Popen(
            [PY, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=str(BACKEND), stdout=self.log_fh, stderr=subprocess.STDOUT, env=env,
        )
        self.http = Http(port)

    def wait_up(self, timeout: float = 30) -> dict[str, Any] | None:
        return self.http.wait_health(timeout)

    def wait_exit(self, timeout: float = 30) -> int | None:
        try:
            return self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)
        self.log_fh.close()

    def log_text(self) -> str:
        return self.log_path.read_text(encoding="utf-8", errors="replace")


def sqlite_rows(db_path: Path, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def legacy_module_rows(db_path: Path, module: str) -> list[dict[str, Any]]:
    rows = sqlite_rows(db_path, "SELECT records FROM modules WHERE name=?", (module,))
    return json.loads(rows[0]["records"]) if rows else []


# ---------------------------------------------------------------- 主流程
def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workdir", default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()

    workdir = Path(args.workdir) if args.workdir else Path(
        f"/tmp/s11-acceptance-{os.getpid()}"
    )
    workdir.mkdir(parents=True, exist_ok=True)
    port = args.port or free_port()
    legacy_db = workdir / "legacy.sqlite3"
    v2_db = workdir / "v2.sqlite3"
    state = workdir / "cutover.json"
    print(f"工作目录: {workdir}\nPython: {PY}\n端口: {port}")

    # ============================================================ 1. 旧库迁移
    section("步骤 1：草稿 300 + 已确认 540 旧库迁移到 v2")
    rc, data, _ = run_cli("make-fixture", "--legacy", str(legacy_db))
    check("生成旧版夹具成功", rc == 0 and data and data.get("ok"), data)

    budget_legacy = legacy_module_rows(legacy_db, "budget")
    accept_legacy = legacy_module_rows(legacy_db, "accept")
    check("旧库含草稿 300", any(
        r.get("台账编号") == "BUDG-300" and r.get("发生金额") == 300 and r.get("status") == "草稿"
        for r in budget_legacy))
    check("旧库含已确认 540（带原确认时间）", any(
        r.get("台账编号") == "BUDG-540" and r.get("发生金额") == 540
        and r.get("status") == "已确认" and r.get("确认时间") == "2026-11-18T10:30:00+08:00"
        for r in budget_legacy))
    check("旧库含指定方案待确认完工单", any(
        r.get("验收编号") == "ACCE-2026-001" and r.get("养护方案") == "REPA-2026-001"
        and r.get("status") == "待确认" for r in accept_legacy))

    rc, data, _ = run_cli("migrate", "--legacy", str(legacy_db), "--v2", str(v2_db),
                           "--state", str(state), "--verify")
    check("首次迁移命令成功且内置核对通过", rc == 0 and data and data.get("ok")
          and data["verify"]["ok"], data and data.get("verify", {}).get("failed_checks"))
    rep = data["report"]
    check("首次迁移写入 2 条费用、1 条验收（无更新）",
          rep["budget"]["read"] == 2 and rep["budget"]["inserted"] == 2
          and rep["accept"]["inserted"] == 1, rep["budget"])
    check("BUDG-540 关联不清被列为待核", rep["budget"]["pending_review"] == ["BUDG-540"],
          rep["budget"]["pending_review"])
    check("BUDG-300 按方案自动核对", rep["budget"]["matched"] == ["BUDG-300"],
          rep["budget"]["matched"])

    rows = sqlite_rows(v2_db, "SELECT * FROM ledger_records ORDER BY id")
    by_no = {r["ledger_no"]: r for r in rows}
    check("v2 中 BUDG-300 状态/金额保留（草稿/30000 分）",
          by_no["BUDG-300"]["status"] == "草稿" and by_no["BUDG-300"]["amount_cents"] == 30000,
          by_no.get("BUDG-300"))
    check("v2 中 BUDG-540 状态/金额/原确认时间保留（已确认/54000 分）",
          by_no["BUDG-540"]["status"] == "已确认" and by_no["BUDG-540"]["amount_cents"] == 54000
          and by_no["BUDG-540"]["confirmed_at"] == "2026-11-18T10:30:00+08:00",
          by_no.get("BUDG-540"))
    check("BUDG-540 核对状态为待核且保留确认历史",
          by_no["BUDG-540"]["review_state"] == "待核"
          and json.loads(by_no["BUDG-540"]["history_json"])[0]["action"] == "台账确认",
          by_no.get("BUDG-540"))
    acc = sqlite_rows(v2_db, "SELECT * FROM acceptance_records")[0]
    check("v2 完工单状态/方案保留", acc["accept_no"] == "ACCE-2026-001"
          and acc["scheme_no"] == "REPA-2026-001" and acc["status"] == "待确认", dict(acc))
    evs = sqlite_rows(v2_db, "SELECT evidence_id, verify_status, source_origin FROM evidence_records")
    check("每条记录都有独立迁移凭据且来源可查",
          {"EV-BUDG-BUDG-300", "EV-BUDG-BUDG-540", "EV-ACCEPT-ACCE-2026-001"}
          <= {e["evidence_id"] for e in evs}
          and all(e["verify_status"] == "verified" and e["source_origin"] for e in evs), evs)

    # ============================================ 2. 切换窗口：旧入口两笔业务
    section("步骤 2a：切换窗口仍在旧入口完成验收确认与金额登记")
    old_env = {"WORKBENCH_DB": str(legacy_db), "CUTOVER_STATE": str(state)}
    srv_old = Server(workdir, port, "server-old-window.log", old_env)
    health = srv_old.wait_up()
    check("旧版入口启动健康（storage=legacy）",
          bool(health) and health.get("storage") == "legacy", health)

    status, data = srv_old.http.call("GET", "/api/accept", query={"keyword": "ACCE-2026-001"})
    accept_item = data["items"][0] if status == 200 and data.get("items") else None
    check("旧入口可检索指定完工单", accept_item is not None and accept_item["status"] == "待确认",
          data)
    accept_id = accept_item["id"]

    status, data = srv_old.http.call("POST", f"/api/accept/{accept_id}/actions",
                                     {"action": "验收确认"})
    check("旧入口验收确认返回成功", status == 200 and data.get("ok")
          and data["entry"]["status"] == "已确认", data)
    window_confirm_at = data["entry"].get("确认时间")
    check("确认动作落了确认时间（供迁移回执回查）", bool(window_confirm_at), data["entry"])

    new_values = {
        "台账编号": "BUDG-NEW-001",
        "费用类别": "方案登记费",
        "发生金额": 888,
        "关联方案": "REPA-2026-001",
        "负责人": "费用员小林",
        "附注": "切换窗口为指定方案登记的新金额",
    }
    status, data = srv_old.http.call("POST", "/api/budget", {"values": new_values})
    check("新登记获得成功应答", status == 200 and data.get("ok")
          and data["entry"]["台账编号"] == "BUDG-NEW-001"
          and data["entry"]["发生金额"] == 888, data)
    new_ledger_id = data["entry"]["id"]

    # 两笔写入必须落在旧库文件里（回滚后原入口才能查到）
    budget_after = legacy_module_rows(legacy_db, "budget")
    accept_after = legacy_module_rows(legacy_db, "accept")
    check("旧库已持久化新登记 BUDG-NEW-001=888", any(
        r.get("台账编号") == "BUDG-NEW-001" and r.get("发生金额") == 888 for r in budget_after))
    check("旧库已持久化完工单确认（含确认时间）", any(
        r.get("验收编号") == "ACCE-2026-001" and r.get("status") == "已确认"
        and r.get("确认时间") == window_confirm_at for r in accept_after))
    srv_old.stop()

    # ============================================== 3. 首次切换后启动失败
    section("步骤 2b：武装故障，首次部署切换到 v2 后启动失败")
    rc, data, _ = run_cli("switch", "--state", str(state), "--fail-first-boot")
    check("切换命令写入 v2 模式并武装首次故障",
          rc == 0 and data and data["mode"] == "v2" and data["fail_first_boot"] is True, data)

    srv_bad = Server(workdir, port, "server-v2-failed.log", old_env)
    exit_code = srv_bad.wait_exit(timeout=30)
    check("v2 首次启动进程非零退出（启动失败）", exit_code not in (None, 0),
          {"exit_code": exit_code})
    health_after = srv_bad.http.wait_health(timeout=3)
    check("故障启动期间健康检查不可用", health_after is None or health_after.get("ok") is not True,
          health_after)
    log_text = srv_bad.log_text()
    check("启动日志包含稳定故障标记 V2_FIRST_BOOT_FAILURE",
          "V2_FIRST_BOOT_FAILURE" in log_text and "Application startup failed" in log_text,
          log_text[-800:])
    srv_bad.stop()
    state_json = json.loads(state.read_text(encoding="utf-8"))
    check("一次性故障武装已被消费（不会反复失败）",
          state_json["mode"] == "v2" and state_json["fail_first_boot"] is False
          and state_json.get("last_boot_error", "").startswith("V2_FIRST_BOOT_FAILURE"),
          state_json)

    # ====================================================== 4. 回滚旧版查询
    section("步骤 2c：回退旧版，用原编号检索新金额与完工确认")
    rc, data, _ = run_cli("rollback", "--state", str(state))
    check("回滚命令把模式切回 legacy", rc == 0 and data and data["mode"] == "legacy", data)

    srv_rb = Server(workdir, port, "server-rollback.log", old_env)
    health = srv_rb.wait_up()
    check("回滚后旧版入口重启健康", bool(health) and health.get("storage") == "legacy", health)

    status, data = srv_rb.http.call("GET", "/api/budget", query={"keyword": "BUDG-NEW-001"})
    items = data.get("items", []) if status == 200 else []
    check("用原编号 BUDG-NEW-001 检索到切换窗口登记的新金额 888",
          len(items) == 1 and items[0]["台账编号"] == "BUDG-NEW-001"
          and items[0]["发生金额"] == 888 and items[0]["id"] == new_ledger_id,
          data)
    status, data = srv_rb.http.call(
        "GET", "/api/budget", query={"台账编号": "BUDG-NEW-001"})
    check("按台账编号精确过滤同样可查", status == 200 and len(data.get("items", [])) == 1, data)

    status, data = srv_rb.http.call("GET", f"/api/accept/{accept_id}")
    check("回滚后完工单确认仍可通过原入口访问且为已确认",
          status == 200 and data.get("验收编号") == "ACCE-2026-001"
          and data.get("status") == "已确认" and data.get("确认时间") == window_confirm_at,
          data)
    status, data = srv_rb.http.call("GET", "/api/budget", query={"keyword": "BUDG-540"})
    check("历史已确认 540 费用在旧入口原值不变",
          status == 200 and len(data["items"]) == 1
          and data["items"][0]["发生金额"] == 540 and data["items"][0]["status"] == "已确认",
          data)
    srv_rb.stop()

    # ====================================== 5. 重新迁移、切换、幂等与回执
    section("步骤 3：重新执行迁移与切换，核对一笔金额与回执溯源")
    rc, data, _ = run_cli("migrate", "--legacy", str(legacy_db), "--v2", str(v2_db),
                          "--state", str(state), "--verify")
    check("重新迁移成功且核对通过", rc == 0 and data and data["verify"]["ok"],
          data and data.get("verify", {}).get("failed_checks"))
    rep2 = data["report"]
    check("增量迁移识别 3 笔费用：1 笔新增（窗口登记）、2 笔更新",
          rep2["budget"]["read"] == 3 and rep2["budget"]["inserted"] == 1
          and rep2["budget"]["updated"] == 2 and rep2["idempotent_rerun"] is True,
          rep2["budget"])
    check("窗口新费用按方案自动核对，BUDG-540 仍待核",
          set(rep2["budget"]["matched"]) == {"BUDG-300", "BUDG-NEW-001"}
          and rep2["budget"]["pending_review"] == ["BUDG-540"],
          {"matched": rep2["budget"]["matched"], "pending": rep2["budget"]["pending_review"]})
    check("已确认完工单的结算结果同步到台账（118800 分 = 300+888）",
          any(s["accept_no"] == "ACCE-2026-001" and s["total_cents"] == 118800
              and set(s["ledger_nos"]) == {"BUDG-300", "BUDG-NEW-001"}
              for s in rep2["settlements_synced"]),
          rep2["settlements_synced"])

    dup = sqlite_rows(v2_db,
                      "SELECT ledger_no, COUNT(*) c FROM ledger_records GROUP BY ledger_no HAVING c>1")
    check("每个原台账号在 v2 只保留一笔金额（无重复行）", dup == [], dup)
    final_ledger = {r["ledger_no"]: r for r in sqlite_rows(v2_db, "SELECT * FROM ledger_records")}
    check("三条费用金额与状态正确（300 草稿 / 540 已确认 / 888 草稿）",
          final_ledger["BUDG-300"]["amount_cents"] == 30000 and final_ledger["BUDG-300"]["status"] == "草稿"
          and final_ledger["BUDG-540"]["amount_cents"] == 54000 and final_ledger["BUDG-540"]["status"] == "已确认"
          and final_ledger["BUDG-NEW-001"]["amount_cents"] == 88800
          and final_ledger["BUDG-NEW-001"]["status"] == "草稿",
          {k: (v["amount_cents"], v["status"], v["review_state"]) for k, v in final_ledger.items()})
    acc2 = sqlite_rows(v2_db, "SELECT * FROM acceptance_records WHERE accept_no='ACCE-2026-001'")[0]
    check("重迁移后完工单确认时间回查为窗口确认时间",
          acc2["status"] == "已确认" and acc2["confirmed_at"] == window_confirm_at, dict(acc2))
    links = sqlite_rows(v2_db,
                        "SELECT accept_no, ledger_no, relation, source_traceable, status "
                        "FROM acceptance_fee_links ORDER BY ledger_no")
    check("自动核对链接恰好两条且来源可追溯，BUDG-540 尚无链接",
          {(l["accept_no"], l["ledger_no"], l["status"], l["source_traceable"]) for l in links}
          == {("ACCE-2026-001", "BUDG-300", "active", 1),
              ("ACCE-2026-001", "BUDG-NEW-001", "active", 1)}, links)

    # 再跑一次迁移，验证「重启迁移不产生第二笔金额」
    rc, data3, _ = run_cli("migrate", "--legacy", str(legacy_db), "--v2", str(v2_db))
    check("第三次迁移（重复执行）成功", rc == 0 and data3 and data3["ok"], data3)
    dup = sqlite_rows(v2_db,
                      "SELECT ledger_no, COUNT(*) c FROM ledger_records GROUP BY ledger_no HAVING c>1")
    counts_after_rerun = sqlite_rows(v2_db, "SELECT COUNT(*) c FROM ledger_records")[0]["c"]
    check("重复迁移后仍为 3 条费用、无重复金额", dup == [] and counts_after_rerun == 3,
          {"dup": dup, "count": counts_after_rerun})

    rc, data, _ = run_cli("switch", "--state", str(state))
    check("再次切换到 v2（不再武装故障）", rc == 0 and data and data["mode"] == "v2"
          and data["fail_first_boot"] is False, data)

    srv_v2 = Server(workdir, port, "server-v2-ok.log", old_env)
    health = srv_v2.wait_up()
    check("重新切换后 v2 服务首次启动成功", bool(health) and health.get("storage") == "v2", health)

    status, data = srv_v2.http.call("GET", "/api/budget", query={"size": "200"})
    items = data.get("items", []) if status == 200 else []
    nos = [i["台账编号"] for i in items]
    check("v2 费用列表返回全部原台账号且无重复",
          status == 200 and sorted(nos) == ["BUDG-300", "BUDG-540", "BUDG-NEW-001"]
          and len(nos) == len(set(nos)), nos)
    api_by_no = {i["台账编号"]: i for i in items}
    check("API 中两条历史记录状态与金额保留",
          api_by_no["BUDG-300"]["发生金额"] == 300 and api_by_no["BUDG-300"]["status"] == "草稿"
          and api_by_no["BUDG-540"]["发生金额"] == 540 and api_by_no["BUDG-540"]["status"] == "已确认"
          and api_by_no["BUDG-540"]["确认时间"] == "2026-11-18T10:30:00+08:00",
          {k: {"amount": v.get("发生金额"), "status": v.get("status"),
               "confirmed_at": v.get("确认时间"), "review": v.get("核对状态")}
           for k, v in api_by_no.items()})

    status, data = srv_v2.http.call("GET", "/api/migration/ledger/BUDG-540/receipt")
    trace = data.get("trace", {}) if status == 200 else {}
    check("新回执可回查原编号与原确认时间（BUDG-540）",
          status == 200 and trace.get("original_ledger_no") == "BUDG-540"
          and trace.get("original_confirmed_at") == "2026-11-18T10:30:00+08:00"
          and trace.get("original_amount") == 540 and trace.get("receipt_no") == "RCPT-BUDG-BUDG-540",
          data)
    status, data = srv_v2.http.call("GET", "/api/migration/evidence/EV-ACCEPT-ACCE-2026-001")
    check("完工验收迁移凭据可核对原确认时间与来源",
          status == 200 and data.get("source_no") == "ACCE-2026-001"
          and data.get("source_confirmed_at") == window_confirm_at
          and "legacy-sqlite:" in data.get("source_origin", "")
          and "modules[accept]" in data.get("source_origin", ""), data)
    status, data = srv_v2.http.call("GET", "/api/migration/status")
    check("迁移状态接口显示 v2 计数（3 费用/1 待核）",
          status == 200 and data.get("process_mode") == "v2"
          and data["v2_counts"]["ledger"] == 3 and data["v2_counts"]["pending_review"] == 1, data)

    # ==================================== 6. 新入口确认方案 + 凭据补办验收费用
    section("步骤 4：完工验收确认指定方案，凭迁移凭据在费用台账补办")
    status, fees_before = srv_v2.http.call("GET", "/api/migration/accept/ACCE-2026-001/fees")
    before_nos = {f["ledger_no"] for f in fees_before.get("fees", [])} if status == 200 else set()
    check("补办前验收费用清单只含方案可核对的两笔（300/888），待核 540 被排除",
          status == 200 and before_nos == {"BUDG-300", "BUDG-NEW-001"}
          and fees_before["total_amount_cents"] == 118800
          and all(f["source_traceable"] for f in fees_before["fees"]),
          fees_before)

    # 在新 v2 入口再次执行指定方案的验收确认（幂等：不覆盖原确认时间）
    status, data = srv_v2.http.call("GET", "/api/accept", query={"keyword": "ACCE-2026-001"})
    v2_accept_id = data["items"][0]["id"]
    status, data = srv_v2.http.call("POST", f"/api/accept/{v2_accept_id}/actions",
                                    {"action": "验收确认"})
    check("新入口对指定方案执行验收确认（已确认则幂等）",
          status == 200 and data.get("ok") and data["entry"]["status"] == "已确认"
          and data["entry"].get("确认时间") == window_confirm_at, data)

    status, creds = srv_v2.http.call(
        "GET", "/api/migration/accept/ACCE-2026-001/credentials")
    credential_id = "EV-ACCEPT-ACCE-2026-001"
    check("取到完工验收的迁移凭据",
          status == 200 and any(c["evidence_id"] == credential_id
                                 and c["evidence_type"] == "accept_migration"
                                 and c["verify_status"] == "verified"
                                 for c in creds.get("credentials", [])), creds)

    status, data = srv_v2.http.call("POST", "/api/migration/reconcile", {
        "credential": credential_id, "ledger_no": "BUDG-540",
        "note": "验收员确认指定方案后，费用人员凭完工单迁移凭据补办历史 540 元",
    })
    check("凭迁移凭据补办 BUDG-540 成功",
          status == 200 and data.get("ok") and data.get("idempotent") is False
          and data["entry"]["台账编号"] == "BUDG-540"
          and data["entry"]["发生金额"] == 540 and data["entry"]["status"] == "已确认"
          and data["entry"]["确认时间"] == "2026-11-18T10:30:00+08:00"
          and data["entry"]["核对状态"] == "已补办"
          and data["link"]["relation"] == "credential_reconcile"
          and data["link"]["source_traceable"] == 1, data)

    status, data2 = srv_v2.http.call("POST", "/api/migration/reconcile", {
        "credential": credential_id, "ledger_no": "BUDG-540"})
    check("重复补办幂等（不产生第二条链接/金额）",
          status == 200 and data2.get("ok") and data2.get("idempotent") is True, data2)
    pair_links = sqlite_rows(
        v2_db,
        "SELECT COUNT(*) c FROM acceptance_fee_links WHERE accept_no='ACCE-2026-001' "
        "AND ledger_no='BUDG-540' AND status='active'")
    check("数据库中该验收-费用关系只有一条", pair_links[0]["c"] == 1, pair_links)

    status, fees_after = srv_v2.http.call("GET", "/api/migration/accept/ACCE-2026-001/fees")
    after = fees_after.get("fees", []) if status == 200 else []
    after_map = {f["ledger_no"]: f for f in after}
    check("补办后验收费用清单包含全部三笔且合计 1728 元",
          status == 200 and set(after_map) == {"BUDG-300", "BUDG-540", "BUDG-NEW-001"}
          and fees_after["total_amount_cents"] == 172800, fees_after)
    check("补办的 540 元凭独立证据可查清来源后才计入",
          after_map.get("BUDG-540", {}).get("source_traceable") is True
          and after_map["BUDG-540"]["evidence_id"] == credential_id
          and "legacy-sqlite:" in (after_map["BUDG-540"].get("source_origin") or ""),
          after_map.get("BUDG-540"))

    # 反向/非法凭据闸门
    status, data = srv_v2.http.call("POST", "/api/migration/reconcile", {
        "credential": "EV-NOT-EXIST", "ledger_no": "BUDG-300"})
    check("不存在的凭据被拒绝（400）", status == 400 and data.get("ok") is not True, data)
    status, data = srv_v2.http.call("POST", "/api/migration/reconcile",
                                    {"credential": credential_id})
    check("缺少台账编号的补办被拒绝（400）", status == 400, data)
    status, data = srv_v2.http.call("GET", "/api/migration/accept/NO-SUCH-ACCEPT/fees")
    check("未知完工单费用清单返回 404", status == 404, data)

    # 补办后再重启迁移：补办结果与金额都不能被破坏/重复
    rc, data, _ = run_cli("migrate", "--legacy", str(legacy_db), "--v2", str(v2_db),
                          "--verify")
    check("补办后再次迁移仍成功且核对通过", rc == 0 and data and data["verify"]["ok"],
          data and data.get("verify", {}).get("failed_checks"))
    b540 = sqlite_rows(v2_db, "SELECT * FROM ledger_records WHERE ledger_no='BUDG-540'")[0]
    b540_hist = json.loads(b540["history_json"])
    check("重迁移保留 BUDG-540 的已补办关联、原值与原确认历史及补办事件",
          b540["review_state"] == "已补办" and b540["linked_accept_no"] == "ACCE-2026-001"
          and b540["amount_cents"] == 54000
          and b540["confirmed_at"] == "2026-11-18T10:30:00+08:00"
          and any(e.get("action") == "凭据补办" for e in b540_hist),
          {"review": b540["review_state"], "hist": b540_hist})
    dup = sqlite_rows(v2_db,
                      "SELECT ledger_no, COUNT(*) c FROM ledger_records GROUP BY ledger_no HAVING c>1")
    check("最终每个原台账号仍只有一笔金额", dup == [], dup)
    status, fees_final = srv_v2.http.call("GET", "/api/migration/accept/ACCE-2026-001/fees")
    check("运行中的 v2 服务读到的最终验收费用仍为三笔 1728 元",
          status == 200 and fees_final["fee_count"] == 3
          and fees_final["total_amount_cents"] == 172800, fees_final)

    srv_v2.stop()

    # ---------------------------------------------------------------- 汇总
    result = {"workdir": str(workdir), "pass": PASS, "fail": FAIL,
              "failures": FAILURES, "port": port}
    (workdir / "acceptance-result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n===== 验收结果：{PASS} 通过 / {FAIL} 失败 =====")
    if FAIL:
        print("失败项：")
        for name in FAILURES:
            print("  -", name)
        print(f"\n现场目录保留在：{workdir}（含服务日志与数据库）")
        return 1
    print(f"全部场景断言通过。现场目录：{workdir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
