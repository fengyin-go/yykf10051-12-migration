# 路面检测协作台

检测员协同记录路面裂缝、坑槽和车辙检测数据，分段评定路况等级并核对养护建议。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 路段划分 | `segment` | 路段 | 路段编号、起点桩号、终点桩号 |
| 裂缝记录 | `crack` | 裂缝 | 裂缝编号、裂缝类型、裂缝长度 |
| 坑槽标记 | `pothole` | 坑槽 | 坑槽编号、坑槽面积、坑槽深度 |
| 车辙测量 | `rut` | 车辙 | 车辙编号、车辙深度、车辙宽度 |
| 路况评级 | `grade` | 路况评级 | 评级编号、路段编号、评定等级 |
| 养护方案 | `repair` | 养护方案 | 方案编号、病害类型、处置措施 |
| 纹理检测 | `texture` | 纹理 | 纹理编号、构造深度、摩擦系数 |
| 弯沉检测 | `deflection` | 弯沉 | 弯沉编号、弯沉数值、加载轴重 |
| 芯样采集 | `core` | 芯样 | 芯样编号、采集位置、芯样直径 |
| 标线评估 | `marking` | 标线 | 标线编号、标线类型、逆反射值 |
| 排水设施 | `drainage` | 排水设施 | 设施编号、设施类型、堵塞程度 |
| 材料取样 | `material` | 材料取样 | 取样编号、材料类型、取样日期 |
| 接缝检查 | `joint` | 接缝 | 接缝编号、接缝类型、嵌缝料状态 |
| 日常巡查 | `patrol` | 巡查 | 巡查编号、巡查路线、巡查日期 |
| 抗滑检测 | `skid` | 抗滑检测 | 检测编号、摆式摩擦值、检测速度 |
| 平整度测量 | `roughness` | 平整度 | 测量编号、IRI值、测量长度 |
| 桥面检测 | `bridge` | 桥面 | 桥面编号、桥面铺装、伸缩缝状态 |
| 气候记录 | `climate` | 气候 | 记录日期、气温读数、降水量值 |
| 完工验收 | `accept` | 完工验收 | 验收编号、养护方案、验收日期 |
| 费用台账 | `budget` | 费用台账 | 台账编号、费用类别、发生金额 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 费用台账 / 完工验收：旧版模块 JSON → 第 2 版存储

旧版存储是 `backend/app/store.py` 的 SQLite：`modules(name, records)` 一张表，
`records` 是整模块记录的 JSON 文本。第 2 版存储（`app/migration/` +
`app/storage/facade.py`）把 `budget`（费用台账）与 `accept`（完工验收）迁移为
规范化表，并新增**独立证据记录**（迁移凭据）、验收-费用核对关系和新回执，
支持按凭据核对一笔费用的验收归属。其余 18 个模块仍留在旧库。

### 数据与幂等

- `ledger_records.ledger_no` / `acceptance_records.accept_no` 唯一，
  迁移按原编号幂等 upsert：重复执行迁移绝不会给同一历史费用再产生一笔金额。
- 状态、金额（按 Decimal 转分存储，原始金额文本保留）、`确认时间` 与确认历史
  原样进入 v2；已确认但 `关联方案` 为空或匹配不到完工单的旧费用
  `review_state='待核'`，原值与确认历史不变。
- 关联方案与完工单 `养护方案` 一致的费用自动建立带 `scheme_match` 证据的
  核对链接；已确认完工单的结算结果写入 `EV-SETTLE-*` 证据并回写台账结算字段。
- 每条迁移记录有确定性凭据号（如 `EV-ACCEPT-ACCE-2026-001`、
  `EV-BUDG-BUDG-540`）和回执号（如 `RCPT-BUDG-BUDG-540`），
  回执可回查原编号、原金额与原确认时间。
- 待核费用可凭完工验收的迁移凭据补办：`POST /api/migration/reconcile`
  建立 `credential_reconcile` 链接（幂等），之后才计入
  `GET /api/migration/accept/{验收编号}/fees` 的本次验收费用；
  没有可核验来源的项目不会进入费用清单。补办后再跑迁移会保留补办关联与历史。

### 切换、故障与回滚

切换状态保存在 JSON 文件（`CUTOVER_STATE`，默认 `backend/runtime/cutover.json`）：

- `switch` 置 `mode=v2`，服务进程启动时门面改读 v2 库，
  FastAPI lifespan 执行 v2 启动闸门；
- `switch --fail-first-boot` 武装一次性故障：v2 首次启动抛出
  `V2_FIRST_BOOT_FAILURE`，uvicorn 非零退出（也可用环境变量
  `V2_STARTUP_FAIL=1` 或状态目录下 `v2-fail-once.flag` 触发）；
- `rollback` 置 `mode=legacy`，重启后旧入口（原 `modules` JSON 库，
  由 `WORKBENCH_DB` 指定）继续服务；切换窗口内返回成功的登记/确认
  都已写入旧库，回滚后用原编号（`GET /api/budget?keyword=台账编号`）
  与 `GET /api/accept/{id}` 仍可查询；
- 回滚后重新 `migrate`（增量带入窗口写入）再 `switch`（不武装故障）即可成功。

### 命令

```bash
cd backend
# 生成「草稿 300（BUDG-300）+ 已确认 540（BUDG-540）」旧库夹具
python migrate.py make-fixture --legacy /tmp/sbx/legacy.sqlite3
# 迁移并立即核对（可重复执行）
python migrate.py migrate --legacy /tmp/sbx/legacy.sqlite3 \
  --v2 /tmp/sbx/v2.sqlite3 --state /tmp/sbx/cutover.json --verify
# 首次切换并制造首次启动失败；然后回滚；再重迁、正常切换
python migrate.py switch   --state /tmp/sbx/cutover.json --fail-first-boot
python migrate.py rollback --state /tmp/sbx/cutover.json
python migrate.py migrate --legacy /tmp/sbx/legacy.sqlite3 \
  --v2 /tmp/sbx/v2.sqlite3 --state /tmp/sbx/cutover.json --verify
python migrate.py switch   --state /tmp/sbx/cutover.json
python migrate.py verify --legacy /tmp/sbx/legacy.sqlite3 --v2 /tmp/sbx/v2.sqlite3
python migrate.py status --state /tmp/sbx/cutover.json
```

启动服务时用环境变量指定现场：
`WORKBENCH_DB=/tmp/sbx/legacy.sqlite3 CUTOVER_STATE=/tmp/sbx/cutover.json
./run.sh`（v2 模式下 budget/accept 走 `cutover.json` 里的 `v2_db`）。

### 迁移相关 HTTP 接口（路由先于通用 `/{module}` 注册）

| 方法与路径 | 作用 |
| --- | --- |
| `GET /api/migration/status` | 当前模式、切换状态、v2 计数 |
| `POST /api/migration/migrate` | 进程内执行迁移（body 可带库路径） |
| `POST /api/migration/switch` / `POST /api/migration/rollback` | 切换 / 回滚状态（重启生效） |
| `GET /api/migration/evidence/{evidence_id}` | 凭据详情：原金额、来源、核验状态 |
| `GET /api/migration/accept/{accept_no}/credentials` | 某完工单的全部迁移凭据 |
| `GET /api/migration/ledger/{ledger_no}/receipt` | 新回执回查原编号/原确认时间/金额 |
| `POST /api/migration/reconcile` | `{credential, ledger_no}` 凭凭据补办验收归属（幂等） |
| `GET /api/migration/accept/{accept_no}/fees` | 验收费用清单：仅含来源可查证据的项目与合计 |

### 一键验收

```bash
cd backend
./scripts/run_acceptance.sh            # 63 条端到端断言，现场在 /tmp/s11-acceptance-*
.venv/bin/python -m pytest tests/test_migration_v2.py -q
S11_RUN_E2E=1 .venv/bin/python -m pytest tests/test_migration_v2.py::test_acceptance_scenario_script -q
```

`scripts/acceptance_scenario.py` 完整重演题述流程：300/540 迁移保留与待核 →
窗口旧入口确认完工单 + 登记 888 → 故障切换首次启动失败 → 回滚原编号查新金额
与完工确认 → 重迁切换、每号一笔、回执溯源 → 新入口确认指定方案并凭凭据补办
540 → 验收费用仅认来源可查项（最终 300+888+540=1728 元）。

