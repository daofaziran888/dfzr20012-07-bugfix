"""审批流程领域服务：审批通过后触发签章流程，关联修正建议。

审批必须落到具体一份修正建议上：审批通过前重新核对建议状态，
已撤回的建议不得再生成可执行签章，保证撤回与采纳不会同时成立。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store

APPROVE_ACTION = "审批通过"


class ApprovalService(BaseModuleService):
    MODULE = "approval"
    ENTITY = "审批节点"
    OPERATION_TERM = "审批通过"
    LIST_FIELDS = ["审批人", "审批意见", "审批时间", "流转状态", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["审批人", "审批意见", "审批时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"审批通过": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
    UNSERIALIZED_ACTIONS = (APPROVE_ACTION,)

    def _run_serialized_action(
        self, entry_id: int, action: str,
    ) -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            if action == APPROVE_ACTION:
                if entry.get("status") == "已撤回":
                    return None, (
                        f"审批节点 {entry.get('登记编号', entry_id)} 已作废，不能执行审批"
                    )
                replacement = self._linked_replacement(entry)
                if replacement is not None and replacement.get("status") == "已撤回":
                    return None, (
                        f"修正建议 {replacement.get('登记编号', '')} 已撤回，"
                        "不能执行审批"
                    )
            entry, msg = self._run_action(entry_id, action)
            if entry is None:
                return None, msg
        if entry and action == APPROVE_ACTION:
            entry["流转状态"] = str(entry.get("流转状态", "")).replace("待审批", "已审批")
            self._create_stamp_record(entry)
        return entry, msg

    def _linked_replacement(self, approval: dict[str, Any]) -> dict[str, Any] | None:
        replacement_id = approval.get("_replacement_id")
        if replacement_id is not None:
            found = store.find("replacement", int(replacement_id))
            if found is not None:
                return found
        code = str(approval.get("_replacement_code", "")
                   or approval.get("备注说明", ""))
        for row in store.rows("replacement"):
            if row.get("登记编号") and row["登记编号"] in code:
                return row
        return None

    def _create_stamp_record(self, approval: dict[str, Any]) -> None:
        """审批通过后自动创建签章记录到签章管理模块；重复审批不重复签章。"""
        existing = [
            row for row in store.rows("stamp")
            if row.get("_approval_id") == approval.get("id")
        ]
        if existing:
            return
        with store.edit("stamp"):
            stamp_rows = store.rows("stamp")
            max_id = max((int(row.get("id", 0)) for row in stamp_rows), default=0) + 1

            stamp_record = {
                "id": max_id,
                "签章类型": "合同专用章",
                "用章时间": approval.get("审批时间", ""),
                "用章人员": approval.get("审批人", ""),
                "审批单号": approval.get("登记编号", ""),
                "登记编号": f"STAM-{max_id:04d}",
                "负责人": approval.get("审批人", ""),
                "生效版本": approval.get("生效版本", ""),
                "备注说明": f"审批通过后自动生成签章申请\n"
                           f"关联审批：{approval.get('登记编号', '')}\n"
                           f"原修正建议：{approval.get('_replacement_code', '')}",
                "status": "草稿",
                "pending": True,
                "abnormal": False,
                "_approval_id": approval.get("id"),
                "_approval_code": approval.get("登记编号", ""),
            }
            stamp_rows.append(stamp_record)

    def get_approval_chain(self, replacement_id: int) -> list[dict[str, Any]]:
        """获取某个修正建议的审批流转链。"""
        rows = store.rows(self.MODULE)
        return sorted(
            [row for row in rows if row.get("_replacement_id") == replacement_id],
            key=lambda r: r.get("id", 0),
        )
