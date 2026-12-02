"""风险登记→建议派发→审批办理的一致性测试。

覆盖：重复登记风险只派发一条草稿、回执回传中断后重试恢复原建议、
建议撤回后重新核对出具新建议、撤回与采纳交叉、审批按具体建议受理。
"""
from __future__ import annotations

import os

import pytest

os.environ["WORKBENCH_DB"] = "runtime/test_workbench.sqlite3"

pytestmark = pytest.mark.usefixtures("clean_db")


def _new_risk(identifier: str = "一致性测试合同") -> dict:
    from app.services.clause_scanner import ClauseScannerService
    from app.services.rule_set import RuleSetService
    from app.services.risk_entry import RiskEntryService
    from app.store import store

    RuleSetService().import_builtin_rules()
    ClauseScannerService().scan_contract(
        identifier, "违约金超过合同总额百分之五十.甲方可随时单方解除合同.")
    risks = RiskEntryService().query_by_contract(identifier)
    assert risks, "扫描应产生风险记录"
    return risks[0]


def _dispatched(risk_id: int) -> list[dict]:
    from app.store import store
    return [row for row in store.rows("replacement") if row.get("_risk_id") == risk_id]


def _active(risk_id: int) -> list[dict]:
    return [row for row in _dispatched(risk_id) if row["status"] in ("草稿", "待确认")]


def _approvals(replacement_id: int) -> list[dict]:
    from app.store import store
    return [row for row in store.rows("approval")
            if row.get("_replacement_id") == replacement_id]


def test_repeated_registration_dispatches_single_draft():
    from app.services.risk_entry import RiskEntryService

    risk = _new_risk()
    svc = RiskEntryService()
    first, msg = svc.run_action(risk["id"], "登记风险")
    assert first is not None, msg
    second, msg = svc.run_action(risk["id"], "登记风险")
    assert second is not None, msg

    assert len(_dispatched(risk["id"])) == 1, "同一笔登记不应重复派发草稿"
    assert len(_active(risk["id"])) == 1
    # 两次请求回执指向同一条建议
    first_receipt = svc.action_receipt(risk["id"])
    assert first_receipt["replacement_id"] == second["_dispatched_replacement_id"]
    assert "已恢复" in msg


def test_retry_after_receipt_lost_returns_original_suggestion():
    from app.services.risk_entry import RiskEntryService
    from app.store import store

    risk = _new_risk()
    svc = RiskEntryService()
    entry, _ = svc.run_action(risk["id"], "登记风险")
    dispatched = entry["_dispatched_replacement_id"]

    # 模拟回执未送达：只清掉页面的接收状态，后台回执仍在
    receipt = svc.action_receipt(risk["id"])
    assert receipt["current"]["replacement_id"] == dispatched

    # 再做一次原请求（例如列表上又点了一次登记风险）
    retried, msg = svc.run_action(risk["id"], "登记风险")
    assert retried["_dispatched_replacement_id"] == dispatched
    assert "已恢复" in msg
    assert len(_dispatched(risk["id"])) == 1
    assert len(store.rows("replacement")) == 1 + 3  # 3 条种子建议


def test_withdrawn_suggestion_cannot_be_adopted_and_recheck_issues_new_one():
    from app.services.risk_entry import RiskEntryService
    from app.services.replacement import ReplacementService

    risk = _new_risk()
    risk_svc = RiskEntryService()
    entry, _ = risk_svc.run_action(risk["id"], "登记风险")
    old_id = entry["_dispatched_replacement_id"]

    rep_svc = ReplacementService()
    withdrawn, msg = rep_svc.run_action(old_id, "撤回记录")
    assert withdrawn is not None, msg
    assert withdrawn["status"] == "已撤回"

    blocked, block_msg = rep_svc.run_action(old_id, "采纳建议")
    assert blocked is None
    assert "已撤回" in block_msg
    assert not _approvals(old_id), "已撤回建议不能产生审批"

    # 业务重新核对后出具新建议
    rechecked, msg = risk_svc.run_action(risk["id"], "重新核对")
    assert rechecked is not None, msg
    receipt = risk_svc.action_receipt(risk["id"])
    new_id = receipt["current"]["replacement_id"]
    assert new_id != old_id
    assert receipt["original"]["replacement_id"] == old_id
    assert receipt["original"]["conclusion"] == "已撤回"
    assert len(_dispatched(risk["id"])) == 2, "重新核对只新增一条建议"

    adopted, msg = rep_svc.run_action(new_id, "采纳建议")
    assert adopted is not None, msg
    assert adopted["status"] == "已确认"
    approvals = _approvals(new_id)
    assert len(approvals) == 1

    # 旧建议的办理回执仍对应已撤回的原建议，不被新单覆盖
    old_receipt = risk_svc.action_receipt(risk["id"])
    assert old_receipt["original"]["replacement_id"] == old_id
    assert old_receipt["original"]["conclusion"] == "已撤回"


def test_repeated_adoption_reuses_single_approval():
    from app.services.replacement import ReplacementService

    risk = _new_risk()
    from app.services.risk_entry import RiskEntryService
    entry, _ = RiskEntryService().run_action(risk["id"], "登记风险")
    replacement_id = entry["_dispatched_replacement_id"]

    svc = ReplacementService()
    first, msg = svc.run_action(replacement_id, "采纳建议")
    assert first is not None, msg
    second, msg = svc.run_action(replacement_id, "采纳建议")
    assert second is not None, msg

    approvals = _approvals(replacement_id)
    assert len(approvals) == 1, "同一份建议只能有一份同源审批"
    assert second["_approval_id"] == first["_approval_id"]
    assert "已复用" in msg


def test_withdraw_cancels_pending_approval_and_blocks_approve():
    from app.services.risk_entry import RiskEntryService
    from app.services.replacement import ReplacementService
    from app.services.approval import ApprovalService

    risk = _new_risk()
    entry, _ = RiskEntryService().run_action(risk["id"], "登记风险")
    replacement_id = entry["_dispatched_replacement_id"]

    rep_svc = ReplacementService()
    adopted, _ = rep_svc.run_action(replacement_id, "采纳建议")
    approval_id = adopted["_approval_id"]

    withdrawn, msg = rep_svc.run_action(replacement_id, "撤回记录")
    assert withdrawn is not None, msg
    assert withdrawn["status"] == "已撤回"

    approval = next(row for row in _approvals(replacement_id) if row["id"] == approval_id)
    assert approval["status"] == "已撤回", "撤回建议应作废尚未执行的审批"

    blocked, block_msg = ApprovalService().run_action(approval_id, "审批通过")
    assert blocked is None, "已撤回建议的审批不能通过"
    assert "撤回" in block_msg or "作废" in block_msg


def test_adopted_suggestion_cannot_then_be_withdrawn_confirmed():
    """采纳后建议状态为已确认，撤回后不能再保留可执行审批。"""
    from app.services.risk_entry import RiskEntryService
    from app.services.replacement import ReplacementService

    risk = _new_risk()
    entry, _ = RiskEntryService().run_action(risk["id"], "登记风险")
    replacement_id = entry["_dispatched_replacement_id"]

    rep_svc = ReplacementService()
    rep_svc.run_action(replacement_id, "采纳建议")
    withdrawn, msg = rep_svc.run_action(replacement_id, "撤回记录")
    assert withdrawn is not None, msg

    from app.store import store
    replacement = store.find("replacement", replacement_id)
    assert replacement["status"] == "已撤回"
    assert all(row["status"] == "已撤回" for row in _approvals(replacement_id))


def test_withdrawn_suggestion_is_terminal_even_with_prior_approval():
    """已撤回建议是终态：再次采纳必须拒绝，只能由风险重新核对出具新建议。"""
    from app.services.risk_entry import RiskEntryService
    from app.services.replacement import ReplacementService
    from app.store import store

    risk = _new_risk()
    entry, _ = RiskEntryService().run_action(risk["id"], "登记风险")
    replacement_id = entry["_dispatched_replacement_id"]

    rep_svc = ReplacementService()
    adopted, _ = rep_svc.run_action(replacement_id, "采纳建议")
    approval_id = adopted["_approval_id"]
    rep_svc.run_action(replacement_id, "撤回记录")

    blocked, msg = rep_svc.run_action(replacement_id, "采纳建议")
    assert blocked is None
    assert "已撤回" in msg
    assert store.find("replacement", replacement_id)["status"] == "已撤回"
    assert store.find("approval", approval_id)["status"] == "已撤回"
    assert len(_approvals(replacement_id)) == 1


def test_executed_approval_blocks_suggestion_withdrawal():
    """审批已执行后不能再撤回建议，避免既确认通过又标记撤回。"""
    from app.services.risk_entry import RiskEntryService
    from app.services.replacement import ReplacementService
    from app.services.approval import ApprovalService
    from app.store import store

    risk = _new_risk()
    entry, _ = RiskEntryService().run_action(risk["id"], "登记风险")
    replacement_id = entry["_dispatched_replacement_id"]

    rep_svc = ReplacementService()
    adopted, _ = rep_svc.run_action(replacement_id, "采纳建议")
    approval_id = adopted["_approval_id"]
    ApprovalService().run_action(approval_id, "审批通过")

    blocked, msg = rep_svc.run_action(replacement_id, "撤回记录")
    assert blocked is None
    assert "已通过" in msg
    assert store.find("replacement", replacement_id)["status"] == "已确认"
    stamps = [s for s in store.rows("stamp") if s.get("_approval_id") == approval_id]
    assert len(stamps) == 1


def test_stale_suggestion_without_dispatch_cannot_be_readopted():
    """种子等无派发来源的已撤回建议，不能被重新激活。"""
    from app.services.replacement import ReplacementService
    from app.store import store

    seed = store.find("replacement", 1)
    assert seed.get("_dispatch_id") is None
    svc = ReplacementService()
    svc.run_action(1, "撤回记录")
    blocked, msg = svc.run_action(1, "采纳建议")
    assert blocked is None
    assert "已撤回" in msg


def test_legacy_approval_is_reused_not_duplicated():
    """种子审批只靠备注关联建议，采纳时不能另起一份同源审批。"""
    from app.services.replacement import ReplacementService
    from app.store import store

    before = [row for row in store.rows("approval")
              if "REPL-0001" in str(row.get("备注说明", ""))]
    assert len(before) == 1
    entry, msg = ReplacementService().run_action(1, "采纳建议")
    assert entry is not None, msg
    after = [row for row in store.rows("approval")
             if "REPL-0001" in str(row.get("备注说明", ""))
             and row.get("_cancelled_by_replacement") is None
             and row.get("status") != "已撤回"]
    assert len(after) == 1, "旧审批应被复用而不是残留两份"
    assert entry["_approval_id"] == before[0]["id"]


def test_adoption_receipt_identifies_exact_suggestion():
    from app.services.risk_entry import RiskEntryService
    from app.services.replacement import ReplacementService

    risk = _new_risk()
    entry, _ = RiskEntryService().run_action(risk["id"], "登记风险")
    replacement_id = entry["_dispatched_replacement_id"]

    rep_svc = ReplacementService()
    rep_svc.run_action(replacement_id, "采纳建议")
    receipt = rep_svc.action_receipt(replacement_id)
    assert receipt["replacement_id"] == replacement_id
    assert receipt["replacement_code"] == entry["_dispatched_replacement_code"]
    assert receipt["approval_conclusion"] == "审批待处理"

    # 其他建议没有这份回执
    other = next(row["id"] for row in _dispatched(risk["id"]) if row["id"] != replacement_id) \
        if len(_dispatched(risk["id"])) > 1 else None
    if other is not None:
        assert rep_svc.action_receipt(other) is None


def test_approval_binds_to_its_own_suggestion():
    from app.services.risk_entry import RiskEntryService
    from app.services.replacement import ReplacementService
    from app.services.approval import ApprovalService
    from app.store import store

    risk = _new_risk()
    entry, _ = RiskEntryService().run_action(risk["id"], "登记风险")
    replacement_id = entry["_dispatched_replacement_id"]

    rep_svc = ReplacementService()
    adopted, _ = rep_svc.run_action(replacement_id, "采纳建议")
    approval_id = adopted["_approval_id"]

    approval = store.find("approval", approval_id)
    assert approval["_replacement_id"] == replacement_id
    assert ApprovalService().get_approval_chain(replacement_id) == [approval]

    approved, msg = ApprovalService().run_action(approval_id, "审批通过")
    assert approved is not None, msg
    assert approved["流转状态"] == "已审批"
    stamps = [s for s in store.rows("stamp") if s.get("_approval_id") == approval_id]
    assert len(stamps) == 1

    # 重复审批通过不重复签章
    ApprovalService().run_action(approval_id, "审批通过")
    stamps = [s for s in store.rows("stamp") if s.get("_approval_id") == approval_id]
    assert len(stamps) == 1


def test_legacy_duplicate_drafts_are_merged_on_retry():
    """修复前已生成的两条相同草稿，重试时合并为一条，残留审批也收口。"""
    from app.services.risk_entry import RiskEntryService
    from app.services.replacement import ReplacementService
    from app.store import store
    import app.routers.resource  # noqa: F401  确保服务注册顺序不变

    risk = _new_risk()
    svc = RiskEntryService()
    # 模拟旧版本行为：同一风险直接写两条草稿（无回执）
    for _ in range(2):
        svc._create_replacement_suggestion(risk)
    legacy = [row for row in _dispatched(risk["id"])]
    assert len(legacy) == 2

    entry, msg = svc.run_action(risk["id"], "登记风险")
    assert entry is not None, msg
    active = [row for row in _dispatched(risk["id"]) if row["status"] in ("草稿", "待确认")]
    assert len(active) == 1, "重复草稿应被合并为一条"
    assert "已恢复" in msg

    # 两条草稿各自的审批不能都保持有效
    rep_svc = ReplacementService()
    for row in legacy:
        rep_svc.run_action(row["id"], "采纳建议")
    live = [row for row in store.rows("approval")
            if row.get("_replacement_id") in {r["id"] for r in legacy}
            and row["status"] != "已撤回"]
    assert len(live) == 1, "同一笔登记只应留一份有效审批"
