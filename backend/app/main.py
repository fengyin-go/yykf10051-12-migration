"""路面检测协作台 后端服务入口。

启动：uvicorn app.main:app --host 127.0.0.1 --port 8000
健康检查：GET /api/health

存储模式由切换状态文件（环境变量 CUTOVER_STATE）决定：
- legacy（默认）：全部模块使用旧版 modules-JSON SQLite；
- v2：费用台账/完工验收使用第 2 版规范化存储 + 独立证据，其余模块仍在旧库。
v2 首次启动会经过启动故障闸门（迁移切换演练用）。
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import settings
from app.migration.cutover import V2FirstBootFailure, enforce_v2_boot_gate
from app.migration.v2store import V2StorageError
from app.routers import ROUTERS
from app.storage import data_store
from app.store import store


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 每个进程启动时重新读取切换状态；v2 模式执行首次启动故障闸门。
    data_store.reload()
    if data_store.mode == "v2":
        enforce_v2_boot_gate()
    yield


app = FastAPI(title="路面检测协作台", version="2.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(V2StorageError)
async def v2_storage_error_handler(request: Request, exc: V2StorageError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"ok": False, "message": str(exc)})


@app.get("/api/health")
def health() -> dict[str, object]:
    """健康检查：确认服务已经监听、示例数据已经就绪、当前存储模式。"""
    return {
        "ok": True,
        "app": settings.app_name,
        "modules": len(store.module_names()),
        "storage": data_store.mode,
    }


@app.get("/api/overview")
def overview() -> dict[str, object]:
    """运营概览：把各业务模块的待处理量汇总成看板卡片。"""
    return store.overview()


# 迁移/凭据路由在前，通用资源路由在后（见 app/routers/__init__.py 说明）。
for module_router in ROUTERS:
    app.include_router(module_router)
