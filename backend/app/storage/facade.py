"""存储门面：按切换状态把模块分派到旧版 JSON 仓库或第 2 版存储。

默认（无切换状态或 mode=legacy）与改造前完全一致：全部模块走
:class:`app.store.Store` 的 ``modules(name, records)`` JSON 表。
当切换状态为 ``v2`` 时，仅 ``budget`` / ``accept`` 两个已迁移模块
走 :class:`app.migration.v2store.V2Store` 的规范化表，其余 16 个模块
仍留在旧库，保证既有跨模块逻辑与测试不受影响。
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator

from app.migration.cutover import read_state
from app.migration.v2store import V2Store, V2_MODULES
from app.store import store as legacy_store


class StorageFacade:
    def __init__(self) -> None:
        self._active: ContextVar[tuple[Any, str, list[dict[str, Any]]] | None] = ContextVar(
            "v2_transaction", default=None
        )
        self.mode = "legacy"
        self.state_path: str | None = None
        self.v2: V2Store | None = None
        self.reload()

    def reload(self) -> None:
        """重新读取切换状态（服务启动 / 测试切换沙箱后调用）。"""
        state = read_state(None)
        self.state_path = state.get("state_path")
        self.mode = state.get("mode", "legacy")
        if self.mode == "v2":
            self.v2 = V2Store(state["v2_db"])
        else:
            self.v2 = None

    # ------------------------------------------------------------- 读路径
    def rows(self, module: str) -> list[dict[str, Any]]:
        active = self._active.get()
        if active is not None:
            db, active_module, records = active
            if active_module == module:
                return records
        if self.mode == "v2" and module in V2_MODULES and self.v2 is not None:
            return self.v2.load_projection(None, module)
        return legacy_store.rows(module)

    def find(self, module: str, entry_id: int) -> dict[str, Any] | None:
        return next(
            (row for row in self.rows(module) if row.get("id") == entry_id),
            None,
        )

    def module_names(self) -> list[str]:
        return legacy_store.module_names()

    def overview(self) -> dict[str, Any]:
        return legacy_store.overview()

    # ------------------------------------------------------------- 写路径
    @contextmanager
    def edit(self, module: str) -> Iterator[None]:
        if self.mode == "v2" and module in V2_MODULES and self.v2 is not None:
            db = self.v2.connect()
            try:
                db.execute("BEGIN IMMEDIATE")
                records = self.v2.load_projection(db, module)
                token = self._active.set((db, module, records))
                try:
                    yield
                    self.v2.sync_projection(db, module, records)
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
                finally:
                    self._active.reset(token)
            finally:
                db.close()
            return

        # 旧版路径：复用原 Store 的事务与 ContextVar 快照语义
        with legacy_store.edit(module):
            yield

    # ------------------------------------------------------------- v2 便捷
    def v2_store(self) -> V2Store:
        if self.v2 is None:
            raise RuntimeError("当前不是 v2 存储模式（切换状态 mode != v2）")
        return self.v2


data_store = StorageFacade()
