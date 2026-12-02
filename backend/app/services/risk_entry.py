"""风险记录领域服务：接收扫描结果、触发修正建议生成、支持按合同和风险等级查询。

登记风险会派发一条修正建议草稿，并把“这一笔登记实际派发了哪条建议”
写入动作回执。重复提交（例如回执回传中断后重试）按回执恢复原建议，
不会再次派发；历史建议被撤回后才重新出具新建议，原回执仍保留其办理结论。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.store import store

DISPATCH_ACTION = "登记风险"
RECHECK_ACTION = "重新核对"
ACTIVE_STATUSES = ("草稿", "待确认")


class RiskEntryService(BaseModuleService):
    MODULE = "risk_entry"
    ENTITY = "风险条目"
    OPERATION_TERM = "登记风险"
    LIST_FIELDS = ["风险类型", "涉及条款", "严重程度", "处置状态", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["风险类型", "涉及条款", "严重程度"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"登记风险": "已确认", "重新核对": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
    DISPATCH_ACTIONS = (DISPATCH_ACTION, RECHECK_ACTION)
    UNSERIALIZED_ACTIONS = DISPATCH_ACTIONS

    def query_by_contract(self, contract_name: str) -> list[dict[str, Any]]:
        """按合同名称查询关联的所有风险记录。"""
        rows = store.rows(self.MODULE)
        return [
            row for row in rows
            if contract_name in str(row.get("涉及条款", ""))
        ]

    def query_by_risk_level(self, risk_level: str) -> list[dict[str, Any]]:
        """按风险等级查询风险记录。"""
        rows = store.rows(self.MODULE)
        return [
            row for row in rows
            if row.get("严重程度") == risk_level
        ]

    def get_risk_statistics(self) -> dict[str, Any]:
        """返回风险统计汇总：按等级和处置状态分组。"""
        rows = store.rows(self.MODULE)
        by_level = {"高风险": 0, "中风险": 0, "低风险": 0}
        by_disposal: dict[str, int] = {}
        for row in rows:
            level = row.get("严重程度", "")
            if level in by_level:
                by_level[level] += 1
            disposal = row.get("处置状态", "未处置")
            by_disposal[disposal] = by_disposal.get(disposal, 0) + 1

        return {
            "total": len(rows),
            "by_level": by_level,
            "by_disposal": by_disposal,
            "pending": sum(1 for row in rows if row.get("pending")),
            "abnormal": sum(1 for row in rows if row.get("abnormal")),
        }

    def _run_serialized_action(
        self, entry_id: int, action: str,
    ) -> tuple[dict[str, Any] | None, str]:
        """在 edit 上下文外执行跨模块派发，整段动作由基类保证串行。"""
        with store.edit(self.MODULE):
            entry, msg = self._run_action(entry_id, action)
        if entry is not None and action in self.DISPATCH_ACTIONS:
            replacement, dispatch_msg, newly_dispatched = self._ensure_dispatch(entry, action)
            if replacement is not None:
                entry["_dispatched_replacement_id"] = replacement.get("id")
                entry["_dispatched_replacement_code"] = replacement.get("登记编号", "")
                entry["_dispatched_replacement_status"] = replacement.get("status", "")
                entry["_dispatch_created"] = newly_dispatched
            msg = f"{msg}，{dispatch_msg}"
        return entry, msg

    def action_receipt(self, entry_id: int) -> dict[str, Any] | None:
        return self.receipt_for(entry_id)

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        return super()._run_action(entry_id, action)

    # ------------------------------------------------------------------
    # 派发与回执
    # ------------------------------------------------------------------
    def _dispatched_replacements(self, risk_entry: dict[str, Any]) -> list[dict[str, Any]]:
        """找出由这条风险登记派发的建议，包括旧数据（只有备注关联）的情况。"""
        risk_id = risk_entry.get("id")
        risk_code = str(risk_entry.get("登记编号", ""))
        linked: list[dict[str, Any]] = []
        for row in store.rows("replacement"):
            if row.get("_risk_id") == risk_id:
                linked.append(row)
                continue
            if risk_code and row.get("_linked_risk") == risk_code:
                linked.append(row)
                continue
            note = str(row.get("备注说明", "")).replace(" ", "")
            if risk_code and f"风险记录{risk_code}" in note and row not in linked:
                linked.append(row)
        return linked

    @staticmethod
    def _status(row: dict[str, Any] | None) -> str:
        return str(row.get("status", "")) if row else ""

    def _ensure_dispatch(
        self, risk_entry: dict[str, Any], action: str,
    ) -> tuple[dict[str, Any] | None, str, bool]:
        """登记/核对风险时保证这一笔登记只对应一条有效建议。

        返回 (建议, 提示, 是否本次新派发)。
        """
        risk_id = int(risk_entry["id"])
        receipt = store.get_receipt(self.MODULE, risk_id, DISPATCH_ACTION) or {}
        receipt.setdefault("history", [])
        dispatched = self._dispatched_replacements(risk_entry)
        by_id = {int(row["id"]): row for row in dispatched}
        active = sorted(
            [row for row in dispatched if self._status(row) in ACTIVE_STATUSES],
            key=lambda row: int(row["id"]),
        )

        canonical: dict[str, Any] | None = None
        receipt_id = receipt.get("replacement_id")
        if receipt_id in by_id and self._status(by_id[int(receipt_id)]) in ACTIVE_STATUSES:
            canonical = by_id[int(receipt_id)]
        elif active:
            # 有回执但回执指向的建议已撤回，或回执丢失：以仍然有效的那条为准。
            canonical = active[0]

        if canonical is not None:
            self._merge_duplicates(dispatched, canonical)
            self._record_receipt(risk_entry, canonical, receipt)
            return canonical, f"已恢复原登记派发的建议 {canonical.get('登记编号', '')}", False

        # 没有有效建议了。原请求的重试只是回放结果，不能再派发；
        # 只有业务显式“重新核对”才会出具新建议。
        previous = by_id.get(int(receipt_id)) if receipt_id in by_id else None
        if previous is None and dispatched:
            previous = max(dispatched, key=lambda row: int(row["id"]))
        if previous is not None and action != RECHECK_ACTION:
            return previous, (
                f"原登记派发的建议 {previous.get('登记编号', '')} 已撤回，不再另行派发；"
                "如需重新出具请使用重新核对"
            ), False

        seq = len(receipt.get("history") or []) + 1
        replacement = self._create_replacement_suggestion(
            risk_entry, dispatch_seq=seq, dispatch_action=action)
        self._merge_duplicates(dispatched + [replacement], replacement)
        self._record_receipt(risk_entry, replacement, receipt)
        if previous is not None:
            return replacement, (
                f"原建议已撤回，已重新核对并出具建议 {replacement.get('登记编号', '')}"
            ), True
        return replacement, f"已生成建议 {replacement.get('登记编号', '')}", True

    def _merge_duplicates(
        self, dispatched: list[dict[str, Any]], canonical: dict[str, Any],
    ) -> None:
        """把同一笔登记重复派发的有效草稿合并掉，页面不再出现两条相同草稿。"""
        with store.edit("replacement"):
            rows = store.rows("replacement")
            for row in rows:
                if row is canonical or row.get("id") == canonical.get("id"):
                    continue
                if row not in dispatched:
                    continue
                if self._status(row) not in ACTIVE_STATUSES:
                    continue
                row["status"] = "已撤回"
                row["pending"] = False
                row["_merged_into"] = canonical.get("id")
                note = str(row.get("备注说明", "")).strip()
                marker = "【重复派发已合并】"
                if marker not in note:
                    row["备注说明"] = f"{note}\n{marker}".strip()

    def _record_receipt(
        self, risk_entry: dict[str, Any], replacement: dict[str, Any],
        receipt: dict[str, Any],
    ) -> None:
        risk_id = int(risk_entry["id"])
        replacement_id = int(replacement["id"])
        history = [
            item for item in receipt.get("history", [])
            if int(item.get("replacement_id", 0)) != replacement_id
        ]
        history.append({
            "replacement_id": replacement_id,
            "replacement_code": replacement.get("登记编号", ""),
            "dispatch_seq": replacement.get("_dispatch_seq", len(history) + 1),
        })
        history.sort(key=lambda item: (int(item.get("replacement_id", 0))))
        payload = {
            "module": self.MODULE,
            "entry_id": risk_id,
            "action": DISPATCH_ACTION,
            "risk_code": risk_entry.get("登记编号", ""),
            "replacement_id": replacement_id,
            "replacement_code": replacement.get("登记编号", ""),
            "dispatch_id": replacement.get("_dispatch_id", ""),
            "dispatch_seq": int(replacement.get("_dispatch_seq", len(history))),
            "history": history,
            "recorded_at": datetime.now().isoformat(timespec="seconds"),
        }
        store.save_receipt(self.MODULE, risk_id, DISPATCH_ACTION, payload)

    def receipt_for(self, entry_id: int) -> dict[str, Any] | None:
        """返回一笔风险登记的派发回执，并补上每条建议当前的办理结论。"""
        receipt = store.get_receipt(self.MODULE, entry_id, DISPATCH_ACTION)
        if receipt is None:
            return None
        killed = {int(row["id"]): row for row in store.rows("replacement")}
        history: list[dict[str, Any]] = []
        for item in receipt.get("history", []):
            replacement = killed.get(int(item.get("replacement_id", 0)))
            status = self._status(replacement)
            merged = bool(replacement and replacement.get("_merged_into") is not None)
            history.append({
                **item,
                "replacement_status": status or "已不存在",
                "merged": merged,
                "conclusion": "重复派发已合并" if merged else self._conclusion(status),
            })
        current = next(
            (item for item in history
             if int(item["replacement_id"]) == int(receipt.get("replacement_id", 0))),
            None,
        )
        return {
            **receipt,
            "history": history,
            "original": history[0] if history else None,
            "current": current,
            "conclusion": (current or {}).get("conclusion", "未派发"),
        }

    @staticmethod
    def _conclusion(status: str) -> str:
        if status == "已撤回":
            return "已撤回"
        if status == "已确认":
            return "已采纳"
        if status == "待确认":
            return "待确认"
        if status == "草稿":
            return "待办理"
        return "未派发"

    def _create_replacement_suggestion(
        self, risk_entry: dict[str, Any], *,
        dispatch_seq: int = 1, dispatch_action: str = DISPATCH_ACTION,
    ) -> dict[str, Any]:
        """根据风险记录生成修正建议。"""
        resolution = risk_entry.get("_resolution", "")
        note = risk_entry.get("备注说明", "")
        risk_code = risk_entry.get("登记编号", "")

        with store.edit("replacement"):
            repl_rows = store.rows("replacement")
            max_id = max((int(row.get("id", 0)) for row in repl_rows), default=0) + 1
            dispatch_id = f"{risk_code or 'RISK-' + str(risk_entry.get('id'))}#{dispatch_seq}"

            repl_record = {
                "id": max_id,
                "原文摘录": str(risk_entry.get("涉及条款", "")),
                "风险说明": f"风险类型：{risk_entry.get('风险类型', '')}，严重程度：{risk_entry.get('严重程度', '')}",
                "修正方案": resolution or "请根据风险提示调整相关条款",
                "增补条款": "",
                "登记编号": f"REPL-{max_id:04d}",
                "负责人": risk_entry.get("负责人", "系统自动"),
                "生效版本": risk_entry.get("生效版本", ""),
                "备注说明": f"基于风险记录 {risk_code} 自动生成\n{note}",
                "status": "草稿",
                "pending": True,
                "abnormal": risk_entry.get("严重程度") == "高风险",
                "_risk_id": risk_entry.get("id"),
                "_risk_code": risk_code,
                "_linked_risk": risk_code,
                "_dispatch_action": dispatch_action,
                "_dispatch_seq": dispatch_seq,
                "_dispatch_id": dispatch_id,
            }
            repl_rows.append(repl_record)
            return repl_record
