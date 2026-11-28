"""年度总结领域服务：提交/发布沿已确认的观测纳入依据校验，并冻结归档。"""
from __future__ import annotations

from typing import Any

from app import annual_basis
from app.services.base import BaseModuleService


class AnnualSummaryService(BaseModuleService):
    MODULE = "annual_summary"
    ENTITY = "总结报告"
    OPERATION_TERM = "提交报告"
    LIST_FIELDS = ["报告年份", "覆盖物种", "主要发现", "数据总量", "保护建议", "编制人", "报告状态", "备注说明"]
    REQUIRED_FIELDS = ["报告年份", "覆盖物种", "主要发现"]
    STATUS_ORDER = ["编制中", "已提交", "已审核", "已发布"]
    ACTION_RULES = {"提交报告": "已提交", "审核通过": "已审核", "发布报告": "已发布"}
    NEGATIVE_ACTIONS = []

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        """详情附带观测纳入依据，审核员据此核对数量、来源和有效时段。"""
        entry = super().get_entry(entry_id)
        if entry is None:
            return None
        enriched = dict(entry)
        if str(entry.get("status")) == "已发布":
            basis = annual_basis.frozen_basis_for_entry(entry)
        else:
            year = annual_basis.report_year(entry)
            basis = annual_basis.current_basis(year) if year is not None else None
        enriched["纳入依据"] = basis
        enriched["归档"] = annual_basis.report_archives(entry_id)
        return enriched

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        with annual_basis.observation_basis_lock():
            if action == "提交报告":
                result = annual_basis.submit_report(entry_id)
                # 资源路由以 entry 是否为 None 判定 ok；被拒绝时不能返回条目。
                if not result.get("ok"):
                    return None, str(result.get("message") or "提交失败")
                return result.get("entry"), str(result.get("message") or "")
            if action == "审核通过":
                validation = annual_basis.ledger.validate(entry_id)
                if not validation["ok"]:
                    return None, str(validation.get("message") or "纳入依据已变化，须重新编制")
                entry = validation["entry"]
                entry["status"] = "已审核"
                entry["pending"] = True
                entry["abnormal"] = False
                entry["stale"] = False
                entry["submission_state"] = "仍可提交"
                return entry, f"{self.ENTITY}已审核通过，观测纳入依据与已确认结果一致"
            if action == "发布报告":
                result = annual_basis.publish_report(entry_id)
                if not result.get("ok"):
                    return None, str(result.get("message") or "发布失败")
                return result.get("entry"), str(result.get("message") or "")
            return super().run_action(entry_id, action)
