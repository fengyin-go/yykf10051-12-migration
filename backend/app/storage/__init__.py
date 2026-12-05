"""存储层：旧版模块 JSON 仓库 + v2 迁移存储的统一门面。"""
from app.storage.facade import StorageFacade, data_store

__all__ = ["StorageFacade", "data_store"]
