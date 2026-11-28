"""行为观测领域服务：在通用状态流转之上，把审核结果发布为年度纳入依据。"""
from __future__ import annotations

from typing import Any

from app import annual_basis
from app.services.base import BaseModuleService

# 这两个动作会改变"某年度哪些观测有权纳入"的集合，必须发布新依据。
BASIS_AFFECTING_ACTIONS = frozenset({"审核通过", "退回补充"})


class BehaviorObserveService(BaseModuleService):
    MODULE = "behavior_observe"
    ENTITY = "观测记录"
    OPERATION_TERM = "提交记录"
    LIST_FIELDS = ["观测对象", "行为类型", "起止时间", "参与个体数", "环境条件", "观测人", "观测日期", "备注说明"]
    REQUIRED_FIELDS = ["观测对象", "行为类型", "起止时间"]
    STATUS_ORDER = ["待提交", "已提交", "已审核", "待补充"]
    ACTION_RULES = {"提交记录": "已提交", "审核通过": "已审核", "退回补充": "待补充"}
    NEGATIVE_ACTIONS = []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        # 状态流转与依据发布放进同一把锁：年度汇总读取观测快照时不会
        # 夹在"状态已改、依据未发布"的中间态，也不会出现数量与来源不一致。
        with annual_basis.observation_basis_lock():
            entry, message = super().run_action(entry_id, action)
            if entry is None or action not in BASIS_AFFECTING_ACTIONS:
                return entry, message

            published = annual_basis.publish_for_observation(entry, action)
            if published:
                years = "、".join(str(item["year"]) for item in published)
                entry["纳入依据已发布年度"] = years
                entry["纳入依据版本"] = published[-1]["revision"]
                message = f"{message}，已发布{years}年度观测纳入依据"
            else:
                message = f"{message}，观测未落在可汇总年度，未生成纳入依据"
            return entry, message
