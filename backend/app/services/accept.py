"""完工验收领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

v2 存储模式下，「验收确认」提交后把结算结果与方案匹配链接同步到费用台账
（独立证据 + 核对关系），使验收费用清单能按来源核对。
"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.storage import data_store


class AcceptService(BaseModuleService):
    MODULE = "accept"
    ENTITY = "完工验收"
    OPERATION_TERM = "验收确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["验收编号", "养护方案", "验收日期", "验收结论", "负责人", "附注"]
    REQUIRED_FIELDS = ["验收编号", "养护方案", "验收日期"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"验收确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def after_commit_action(self, entry: dict, action: str) -> None:
        if action != "验收确认" or data_store.mode != "v2" or data_store.v2 is None:
            return
        accept_no = entry.get("验收编号")
        if not accept_no:
            return
        # 懒导入：避免服务层与迁移包在模块加载期产生耦合。
        from app.migration.engine import sync_accept_settlement

        sync_accept_settlement(data_store.v2.path, str(accept_no))
