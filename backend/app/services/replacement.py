"""修正建议领域服务：采纳建议后触发审批流程，审批通过后触发签章。

采纳动作会写入“建议办理回执”，页面据此确认办理的是哪一条建议；
同一份建议只允许产生一份同源审批。撤回建议会同步撤掉尚未执行的审批节点，
采纳与撤回互斥，避免同一份建议既被确认撤回又生成可执行审批。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.store import store

ADOPT_ACTION = "采纳建议"
WITHDRAW_ACTION = "撤回记录"
# 这些审批状态表示审批尚未真正执行，可以被建议撤回一并作废。
PENDING_APPROVAL_STATUSES = ("草稿", "待确认")


class ReplacementService(BaseModuleService):
    MODULE = "replacement"
    ENTITY = "建议条目"
    OPERATION_TERM = "采纳建议"
    LIST_FIELDS = ["原文摘录", "风险说明", "修正方案", "增补条款", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["原文摘录", "风险说明", "修正方案"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"采纳建议": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
    UNSERIALIZED_ACTIONS = (ADOPT_ACTION, WITHDRAW_ACTION)

    def _run_serialized_action(
        self, entry_id: int, action: str,
    ) -> tuple[dict[str, Any] | None, str]:
        """采纳与撤回共用一把动作锁，审批联动在建议事务外完成。"""
        current = store.find(self.MODULE, entry_id)
        if current is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action == ADOPT_ACTION and current.get("status") == "已撤回":
            return None, (
                f"{self.ENTITY} {current.get('登记编号', entry_id)} 已撤回，不能采纳；"
                "请业务重新核对风险后使用新建议"
            )
        if action == WITHDRAW_ACTION:
            executed = [
                row for row in self._linked_approvals(current)
                if row.get("status") == "已确认"
            ]
            if executed:
                return None, (
                    f"{self.ENTITY} {current.get('登记编号', entry_id)} 的审批 "
                    f"{executed[0].get('登记编号', '')} 已通过，不能撤回"
                )
        with store.edit(self.MODULE):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            entry, msg = self._run_action(entry_id, action)
            # 状态转换立即落库，即便后续审批联动失败，建议状态也已被正确保存。
            if entry is None:
                return None, msg
            entry["pending"] = entry.get("status") not in ("已确认", "已撤回")

        if action == ADOPT_ACTION:
            # 采纳时确保只保留一份同源审批（重复点击也走同一份）。
            approval, approval_msg, created = self._ensure_approval_node(entry)
            self._save_adoption_receipt(entry, approval)
            if approval is not None:
                entry["_approval_id"] = approval.get("id")
                entry["_approval_code"] = approval.get("登记编号", "")
                entry["_approval_created"] = created
            msg = f"{msg}，{approval_msg}"
        elif action == WITHDRAW_ACTION:
            cancelled = self._cancel_pending_approvals(entry)
            if cancelled:
                msg = f"{msg}，已同步撤回 {len(cancelled)} 个未执行的审批节点"
        return entry, msg

    def action_receipt(self, entry_id: int) -> dict[str, Any] | None:
        return self.receipt_for(entry_id)

    # ------------------------------------------------------------------
    # 审批联动
    # ------------------------------------------------------------------
    def _linked_approvals(self, replacement: dict[str, Any]) -> list[dict[str, Any]]:
        replacement_id = replacement.get("id")
        replacement_code = str(replacement.get("登记编号", ""))
        linked: list[dict[str, Any]] = []
        for row in store.rows("approval"):
            if row.get("_replacement_id") == replacement_id:
                linked.append(row)
                continue
            if replacement_code and row.get("_replacement_code") == replacement_code:
                linked.append(row)
                continue
            note = str(row.get("备注说明", "")).replace(" ", "")
            if replacement_code and replacement_code in note and row not in linked:
                linked.append(row)
        return linked

    def _ensure_approval_node(
        self, replacement: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, str, bool]:
        """同一份建议只保留一个有效审批；重复采纳复用原审批。

        返回 (审批节点, 提示, 是否本次新建)。
        """
        linked = self._linked_approvals(replacement)
        # 历史重复派发的草稿已被合并到当前建议，它们残留的审批也一并收口。
        sibling_ids = {
            int(row["id"]) for row in store.rows(self.MODULE)
            if row.get("_merged_into") == replacement.get("id")
        }
        if sibling_ids:
            linked += [
                row for row in store.rows("approval")
                if row.get("_replacement_id") in sibling_ids
                and row.get("_replacement_id") != replacement.get("id")
                and row not in linked
            ]
        effective = sorted(
            [row for row in linked if row.get("status") != "已撤回"],
            key=lambda row: int(row["id"]),
        )
        if effective:
            canonical = effective[0]
            self._merge_duplicate_approvals(linked, canonical)
            self._bind_approval(canonical, replacement)
            return canonical, (
                f"已复用建议 {replacement.get('登记编号', '')} 的审批 "
                f"{canonical.get('登记编号', '')}"
            ), False

        approval = self._create_approval_node(replacement)
        return approval, f"已生成审批 {approval.get('登记编号', '')}", True

    def _bind_approval(
        self, approval: dict[str, Any], replacement: dict[str, Any],
    ) -> None:
        """把旧审批（只靠备注关联）补上具体建议标识，审批从此按这份建议受理。"""
        if approval.get("_replacement_id") == replacement.get("id"):
            return
        with store.edit("approval"):
            row = store.find("approval", approval.get("id"))
            if row is None:
                return
            row["_replacement_id"] = replacement.get("id")
            row["_replacement_code"] = replacement.get("登记编号", "")
            row["_risk_id"] = replacement.get("_risk_id")
            row["_dispatch_id"] = replacement.get("_dispatch_id")

    def _merge_duplicate_approvals(
        self, linked: list[dict[str, Any]], canonical: dict[str, Any],
    ) -> None:
        with store.edit("approval"):
            rows = store.rows("approval")
            for row in rows:
                if row.get("id") == canonical.get("id") or row not in linked:
                    continue
                if row.get("status") in ("已确认", "已撤回"):
                    continue
                row["status"] = "已撤回"
                row["pending"] = False
                row["流转状态"] = "已作废"
                row["_merged_into"] = canonical.get("id")
                note = str(row.get("备注说明", "")).strip()
                marker = "【重复采纳已合并】"
                if marker not in note:
                    row["备注说明"] = f"{note}\n{marker}".strip()

    def _create_approval_node(self, replacement: dict[str, Any]) -> dict[str, Any]:
        """为采纳的修正建议创建审批节点到审批流程模块。"""
        with store.edit("approval"):
            approval_rows = store.rows("approval")
            max_id = max((int(row.get("id", 0)) for row in approval_rows), default=0) + 1

            approval_record = {
                "id": max_id,
                "审批人": replacement.get("负责人", ""),
                "审批意见": "",
                "审批时间": "",
                "流转状态": "待审批",
                "登记编号": f"APPR-{max_id:04d}",
                "负责人": replacement.get("负责人", ""),
                "生效版本": replacement.get("生效版本", ""),
                "备注说明": f"修正建议「{replacement.get('登记编号', '')}」已采纳，待审批\n"
                           f"修正方案：{replacement.get('修正方案', '')}",
                "status": "草稿",
                "pending": True,
                "abnormal": False,
                "_replacement_id": replacement.get("id"),
                "_replacement_code": replacement.get("登记编号", ""),
                "_risk_id": replacement.get("_risk_id"),
                "_dispatch_id": replacement.get("_dispatch_id"),
            }
            approval_rows.append(approval_record)
            return approval_record

    def _cancel_pending_approvals(
        self, replacement: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """撤回建议时作废尚未执行的审批节点，已执行的审批保持原状。"""
        cancelled: list[dict[str, Any]] = []
        with store.edit("approval"):
            for row in self._linked_approvals(replacement):
                if row.get("status") not in PENDING_APPROVAL_STATUSES:
                    continue
                row["status"] = "已撤回"
                row["pending"] = False
                row["流转状态"] = "已作废"
                row["_cancelled_by_replacement"] = replacement.get("id")
                note = str(row.get("备注说明", "")).strip()
                marker = "【建议已撤回，审批作废】"
                if marker not in note:
                    row["备注说明"] = f"{note}\n{marker}".strip()
                cancelled.append(row)
        return cancelled

    # ------------------------------------------------------------------
    # 办理回执
    # ------------------------------------------------------------------
    def _save_adoption_receipt(
        self, replacement: dict[str, Any], approval: dict[str, Any] | None,
    ) -> None:
        replacement_id = int(replacement["id"])
        payload = {
            "module": self.MODULE,
            "entry_id": replacement_id,
            "action": ADOPT_ACTION,
            "replacement_id": replacement_id,
            "replacement_code": replacement.get("登记编号", ""),
            "replacement_status": replacement.get("status", ""),
            "risk_id": replacement.get("_risk_id"),
            "dispatch_id": replacement.get("_dispatch_id"),
            "approval_id": approval.get("id") if approval else None,
            "approval_code": approval.get("登记编号", "") if approval else "",
            "recorded_at": datetime.now().isoformat(timespec="seconds"),
        }
        store.save_receipt(self.MODULE, replacement_id, ADOPT_ACTION, payload)

    def receipt_for(self, entry_id: int) -> dict[str, Any] | None:
        """建议办理回执：确认采纳的是哪一条建议、受理了哪份审批。"""
        receipt = store.get_receipt(self.MODULE, entry_id, ADOPT_ACTION)
        if receipt is None:
            return None
        replacement = store.find(self.MODULE, entry_id)
        approval = None
        if receipt.get("approval_id") is not None:
            approval = store.find("approval", int(receipt["approval_id"]))
        approval_status = str(approval.get("status", "")) if approval else ""
        return {
            **receipt,
            "replacement_status": str(replacement.get("status", "")) if replacement else "已不存在",
            "approval_status": approval_status or "未生成",
            "approval_conclusion": self._approval_conclusion(approval_status),
        }

    @staticmethod
    def _approval_conclusion(status: str) -> str:
        if status == "已确认":
            return "审批已通过"
        if status == "已撤回":
            return "审批已撤回"
        if status in PENDING_APPROVAL_STATUSES:
            return "审批待处理"
        return "无审批"

    def get_suggestions_for_contract(self, contract_name: str) -> list[dict[str, Any]]:
        """获取指定合同的所有修正建议。"""
        rows = store.rows(self.MODULE)
        return [
            row for row in rows
            if contract_name in str(row.get("原文摘录", ""))
        ]
