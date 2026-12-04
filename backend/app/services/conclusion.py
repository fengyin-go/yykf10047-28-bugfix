"""实验结论领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

结论审核必须把“采用了哪一版实验方案”写进引用台账。台账记录方案记录 id、
方案编号、方案版本和采用时的快照，方案撤回时据此核对，历史已确认结论也能回查原版。
"""

from __future__ import annotations

from app.services.base import BaseModuleService


def _approved_match(protocols, code):
    """按方案编号取当前可用的已批准记录；多条取最近批准（编号最大）的一条。"""
    matches = [
        row for row in protocols
        if str(row.get("方案编号") or "").strip().casefold() == code.casefold()
        and row.get("status") == "已确认"
    ]
    return max(matches, key=lambda row: int(row.get("id", 0))) if matches else None


def active_reference(row):
    """读取结论当前生效的采用记录；台账为空的历史结论按方案编号兜底核对。"""
    from app.store import store

    references = store.references_for_conclusion(row["id"], active_only=True)
    if references:
        return references[0]
    # 历史上已确认、但台账建立前就完成的结论：仍按编号从方案表回查原版。
    if row.get("status") != "已确认":
        return None
    code = str(row.get("关联方案") or "").strip()
    if not code:
        return None
    candidates = [
        item for item in store.rows("protocol")
        if str(item.get("方案编号") or "").strip().casefold() == code.casefold()
    ]
    if not candidates:
        return None
    protocol = max(candidates, key=lambda item: int(item.get("id", 0)))
    return {
        "id": None,
        "conclusion_id": row["id"],
        "conclusion_code": str(row.get("结论编号") or ""),
        "protocol_id": int(protocol["id"]),
        "protocol_code": str(protocol.get("方案编号") or ""),
        "protocol_version": str(protocol.get("方案版本") or ""),
        "label": f"{protocol.get('方案编号') or ''} {protocol.get('方案版本') or ''}".strip(),
        "active": 1,
        "request_key": None,
        "created_at": "",
        "snapshot": dict(protocol),
        "historical": True,
    }


class ConclusionService(BaseModuleService):
    MODULE = "conclusion"
    ENTITY = "实验结论"
    OPERATION_TERM = "结论审核"
    ACTION_HOLD = None
    LIST_FIELDS = ["结论编号", "关联方案", "结论摘要", "数据附件", "负责人", "附注"]
    REQUIRED_FIELDS = ["结论编号", "关联方案", "结论摘要"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"结论审核": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def decorate(self, row):
        """结论行附带当前采用的方案记录，供结论审核台账按编号核对。"""
        result = super().decorate(row)
        if result is None:
            return None
        reference = active_reference(result)
        result["采用方案记录"] = reference["protocol_id"] if reference else None
        result["采用方案编号"] = reference["protocol_code"] if reference else ""
        result["采用方案版本"] = reference["protocol_version"] if reference else ""
        result["采用方案"] = reference["label"] if reference else ""
        result["引用来源"] = (
            "历史核对" if reference and reference.get("historical") else
            "审核台账" if reference else ""
        )
        result["采用方案（原版）"] = (
            {
                "方案记录": reference["protocol_id"],
                "方案编号": reference["protocol_code"],
                "方案版本": reference["protocol_version"],
                "采用记录": reference["id"],
                "快照": reference.get("snapshot", {}),
            }
            if reference else None
        )
        return result

    def validate_action(self, entry, action):
        if action == "结论审核":
            from app.store import store

            tx = store.active.get()
            # 已确认且已有采用记录的结论再次审核时沿用原采用记录，
            # 不会因为后来批准的方案版本而悄悄改绑。
            existing = store.references_for_conclusion(entry["id"], active_only=True)
            if entry.get("status") == "已确认" and existing:
                if tx is not None:
                    tx.scratch["preserve_reference"] = True
                return None
            protocol_id, message = self._resolve_protocol(entry)
            if protocol_id is None:
                return message
            if tx is not None:
                # 同一事务内固定采用记录，after_action 直接读回，不再重新解析。
                tx.scratch["protocol_id"] = protocol_id
            return None
        if action == "撤回记录":
            # 已审核结论被撤回后，其引用不再生效，方案可以另行采用。
            from app.store import store
            store.deactivate_references(conclusion_id=entry["id"])
        return None

    @staticmethod
    def _resolve_protocol(entry):
        """按关联方案编号找到当前可用的已批准方案记录。

        返回 (protocol_id, message)：protocol_id 为 None 时说明找不到可用版本，
        message 写明原因；此时结论状态保持不变。
        """
        from app.store import store

        reference = entry.get("关联方案")
        code = str(reference or "").strip()
        if not code:
            return None, "缺少关联方案，无法审核"

        protocol = _approved_match(store.rows("protocol"), code)
        if protocol is None:
            return None, f"关联方案 {code} 找不到可用版本，结论状态保持不变"
        # 多条已批准记录时取最近批准的一条；重试回执会固定当初采用的那一版。
        return int(protocol["id"]), f"采用方案记录 {protocol['id']}"

    def after_action(self, entry, action):
        if action == "结论审核" and entry.get("status") == "已确认":
            from app.store import store

            tx = store.active.get()
            if tx is not None and tx.scratch.get("preserve_reference"):
                # 原采用记录保持生效，仅补充方案附注，不改动台账。
                keep = store.references_for_conclusion(entry["id"], active_only=True)
                for reference in keep:
                    protocol = next(
                        (row for row in store.rows("protocol")
                         if row["id"] == reference["protocol_id"]), None)
                    if protocol is not None:
                        note = f"[已被{entry.get('结论编号', '')}采用]"
                        if note not in str(protocol.get("附注") or ""):
                            protocol["附注"] = (
                                str(protocol.get("附注") or "") + " " + note).strip()
                return
            protocol_id = tx.scratch.get("protocol_id") if tx is not None else None
            if protocol_id is None:
                protocol_id, _ = self._resolve_protocol(entry)
            if protocol_id is None:
                return
            protocol = next(
                (row for row in store.rows("protocol") if row["id"] == protocol_id),
                None,
            )
            if protocol is None:
                return
            code = str(protocol.get("方案编号") or "")
            version = str(protocol.get("方案版本") or "")
            label = f"{code} {version}".strip()
            # 同一条结论重复审核时先作废旧引用，保证台账与结论一一对应。
            store.deactivate_references(conclusion_id=entry["id"])
            store.add_reference(
                conclusion_id=entry["id"],
                conclusion_code=str(entry.get("结论编号") or ""),
                protocol_id=protocol_id,
                protocol_code=code,
                protocol_version=version,
                label=label,
                snapshot=dict(protocol),
                request_key=store.active.get().scratch.get("request_key")
                if store.active.get() is not None else None,
            )
            note = f"[已被{entry.get('结论编号', '')}采用]"
            if note not in str(protocol.get("附注") or ""):
                protocol["附注"] = (str(protocol.get("附注") or "") + " " + note).strip()
