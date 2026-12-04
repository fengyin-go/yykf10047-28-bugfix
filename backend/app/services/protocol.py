"""实验方案领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

方案撤回前必须核对结论审核台账：只要还有已确认结论以本条方案记录为依据，
撤回就被拒绝，并把具体采用记录告诉操作人。
"""

from __future__ import annotations

from app.services.base import BaseModuleService


class ProtocolService(BaseModuleService):
    MODULE = "protocol"
    ENTITY = "实验方案"
    OPERATION_TERM = "批准方案"
    ACTION_HOLD = None
    LIST_FIELDS = ["方案编号", "方案版本", "适用范围", "批准日期", "负责人", "附注"]
    REQUIRED_FIELDS = ["方案编号", "方案版本", "适用范围"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"批准方案": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def decorate(self, row):
        """方案行附带当前采用本记录的已确认结论，供撤回列表核对。"""
        result = super().decorate(row)
        if result is None:
            return None
        from app.store import store

        adoptions = store.references_for_protocol(result["id"], active_only=True)
        result["被结论采用"] = [
            {
                "结论记录": ref["conclusion_id"],
                "结论编号": ref["conclusion_code"],
                "方案记录": ref["protocol_id"],
                "方案编号": ref["protocol_code"],
                "方案版本": ref["protocol_version"],
            }
            for ref in adoptions
        ]
        result["被采用结论"] = "、".join(
            ref["conclusion_code"] for ref in adoptions if ref["conclusion_code"]
        )
        result["锁定状态"] = "已锁定" if adoptions else "未锁定"
        return result

    def validate_action(self, entry, action):
        if action != "撤回记录":
            return None
        from app.store import store

        adoptions = store.references_for_protocol(entry["id"], active_only=True)
        if not adoptions:
            return None
        details = "、".join(
            f"{row['conclusion_code'] or '结论'}（结论记录 {row['conclusion_id']}）"
            for row in adoptions
        )
        return (
            f"{self.ENTITY} {entry.get('方案编号', entry['id'])} "
            f"仍被已确认结论采用：{details}，不能撤回"
        )
