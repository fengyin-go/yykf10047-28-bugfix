"""跨模块验收：实验结论审核与实验方案撤回之间必须对得上同一份引用台账。"""

import os
import tempfile
import threading

import pytest

os.environ.setdefault("WORKBENCH_DB", tempfile.mktemp(suffix=".sqlite3"))

from app.services import service_for  # noqa: E402
from app.store import store  # noqa: E402


def _protocol(code, version):
    service = service_for("protocol")
    entry, missing = service.create_entry(
        {"方案编号": code, "方案版本": version, "适用范围": "验证"})
    assert entry is not None, missing
    service.run_action(entry["id"], "批准方案")
    return entry["id"]


def _conclusion(code, protocol_code):
    service = service_for("conclusion")
    entry, missing = service.create_entry(
        {"结论编号": code, "关联方案": protocol_code, "结论摘要": "验证"})
    assert entry is not None, missing
    return entry["id"]


def test_approve_and_review_write_ledger_in_both_tables():
    """已批准的 P17 V2 审核到 C17 后，两张表都能按编号查到同一引用。"""
    protocol_id = _protocol("P17", "V2")
    conclusion_id = _conclusion("C17", "P17")

    result, message = service_for("conclusion").run_action(conclusion_id, "结论审核")
    assert result is not None, message
    assert result["status"] == "已确认"

    protocol = service_for("protocol").get_entry(protocol_id)
    conclusion = service_for("conclusion").get_entry(conclusion_id)
    assert protocol["被采用结论"] == "C17"
    assert protocol["锁定状态"] == "已锁定"
    assert conclusion["采用方案记录"] == protocol_id
    assert conclusion["采用方案编号"] == "P17"
    assert conclusion["采用方案版本"] == "V2"

    ledger = store.all_references(conclusion_code="C17", protocol_code="P17")
    assert len(ledger) == 1
    assert ledger[0]["protocol_id"] == protocol_id
    assert ledger[0]["protocol_version"] == "V2"
    assert ledger[0]["active"] == 1


def test_review_missing_protocol_keeps_status():
    """对不存在的方案点审核：结论留在原状态并说明找不到可用版本。"""
    conclusion_id = _conclusion("C99", "P99")
    result, message = service_for("conclusion").run_action(conclusion_id, "结论审核")
    assert result is None
    assert "找不到可用版本" in message
    assert service_for("conclusion").get_entry(conclusion_id)["status"] == "草稿"
    assert store.references_for_conclusion(conclusion_id) == []


def test_withdraw_locked_protocol_rejected_with_record():
    """拒绝撤回时说明具体采用记录；历史已确认结论仍可核对原版。"""
    protocol_id = _protocol("P18", "V2")
    conclusion_id = _conclusion("C18", "P18")
    service_for("conclusion").run_action(conclusion_id, "结论审核")

    result, message = service_for("protocol").run_action(protocol_id, "撤回记录")
    assert result is None
    assert "C18" in message
    assert str(conclusion_id) in message
    assert service_for("protocol").get_entry(protocol_id)["status"] == "已确认"

    reference = store.references_for_protocol(protocol_id, active_only=True)[0]
    assert reference["snapshot"]["方案版本"] == "V2"


def test_withdrawn_protocol_cannot_be_adopted():
    """已撤回的方案不能再被新审核采用。"""
    protocol_id = _protocol("P19", "V2")
    service_for("protocol").run_action(protocol_id, "撤回记录")
    assert service_for("protocol").get_entry(protocol_id)["status"] == "已撤回"

    conclusion_id = _conclusion("C19", "P19")
    result, message = service_for("conclusion").run_action(conclusion_id, "结论审核")
    assert result is None
    assert "找不到可用版本" in message
    assert service_for("conclusion").get_entry(conclusion_id)["status"] == "草稿"


def test_withdraw_and_review_never_both_succeed():
    """V2 撤回与 C17 审核交叠：结果不能同时出现审核成功和引用失效。"""

    def scenario(review_first):
        token = f"race-{review_first}-{threading.get_ident()}"
        protocol_id = _protocol(f"PR-{token}", "V2")
        conclusion_id = _conclusion(f"CR-{token}", f"PR-{token}")
        barrier = threading.Barrier(2)
        outcome = {}

        def review():
            barrier.wait()
            outcome["review"] = service_for("conclusion").run_action(
                conclusion_id, "结论审核")

        def withdraw():
            barrier.wait()
            outcome["withdraw"] = service_for("protocol").run_action(
                protocol_id, "撤回记录")

        if review_first:
            threads = [threading.Thread(target=review), threading.Thread(target=withdraw)]
        else:
            threads = [threading.Thread(target=withdraw), threading.Thread(target=review)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        reviewed = outcome["review"][0] is not None
        withdrawn = outcome["withdraw"][0] is not None
        if reviewed:
            assert not withdrawn, "审核成功时方案撤回必须被拒绝"
            assert store.references_for_protocol(protocol_id, active_only=True)
            assert service_for("conclusion").get_entry(conclusion_id)["status"] == "已确认"
        else:
            assert withdrawn
            assert service_for("protocol").get_entry(protocol_id)["status"] == "已撤回"
            assert service_for("conclusion").get_entry(conclusion_id)["status"] == "草稿"
            assert not store.references_for_conclusion(conclusion_id, active_only=True)

    scenario(review_first=True)
    scenario(review_first=False)


def test_lost_response_retry_reads_original_decision():
    """失去 C17 响应后重试：V3 已获批仍读回原审核结果，引用不改绑到 V3。"""
    v2_id = _protocol("P20", "V2")
    conclusion_id = _conclusion("C20", "P20")

    first, message = service_for("conclusion").run_action(
        conclusion_id, "结论审核", request_key="req-c20")
    assert first is not None, message
    assert first["采用方案版本"] == "V2"

    v3_id = _protocol("P20", "V3")
    retried, message = service_for("conclusion").run_action(
        conclusion_id, "结论审核", request_key="req-c20")
    assert retried is not None
    assert retried["采用方案记录"] == v2_id
    assert retried["采用方案版本"] == "V2"

    active = store.references_for_conclusion(conclusion_id, active_only=True)
    assert [(row["protocol_id"], row["protocol_version"]) for row in active] == [
        (v2_id, "V2")]


def test_recheck_review_keeps_original_reference():
    """已确认结论再次审核不会因为后来批准的版本改绑。"""
    v2_id = _protocol("P21", "V2")
    conclusion_id = _conclusion("C21", "P21")
    service_for("conclusion").run_action(conclusion_id, "结论审核")
    _protocol("P21", "V3")
    result, _ = service_for("conclusion").run_action(conclusion_id, "结论审核")
    assert result["采用方案记录"] == v2_id
    assert result["采用方案版本"] == "V2"


def test_withdraw_conclusion_releases_protocol():
    """结论撤回后引用失效，方案可以撤回；台账仍保留原版可核对。"""
    protocol_id = _protocol("P22", "V2")
    conclusion_id = _conclusion("C22", "P22")
    service_for("conclusion").run_action(conclusion_id, "结论审核")
    assert service_for("protocol").run_action(protocol_id, "撤回记录")[0] is None

    service_for("conclusion").run_action(conclusion_id, "撤回记录")
    result, message = service_for("protocol").run_action(protocol_id, "撤回记录")
    assert result is not None, message

    history = store.references_for_protocol(protocol_id)
    assert history and history[0]["active"] == 0
    assert history[0]["protocol_version"] == "V2"


def test_ledger_lookup_by_conclusion_code():
    """审核读取兼容历史结论按编号核对的入口。"""
    protocol_id = _protocol("P23", "V2")
    conclusion_id = _conclusion("C23", "P23")
    service_for("conclusion").run_action(conclusion_id, "结论审核")
    ledger = store.all_references(conclusion_code="C23")
    assert [row["protocol_id"] for row in ledger] == [protocol_id]
    assert ledger[0]["snapshot"]["方案版本"] == "V2"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
