"""Durable module records; a write transaction holds its snapshot through validation.

事务按需装载模块：在一次 ``store.edit`` 中读过的模块都会在提交时一起写回，
因此跨模块回写（例如结论审核锁定实验方案）不会只落一半。
"""

from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3

from app.seed import SEED_ROWS


class Transaction:
    """一次写事务的视图：已装载的模块记录与临时草稿。"""

    def __init__(self, db):
        self.db = db
        self.records: dict[str, list] = {}
        self.scratch: dict = {}

    def load(self, module):
        if module not in self.records:
            self.records[module] = Store.read(self.db, module)
        return self.records[module]


class Store:
    def __init__(self):
        self.path = Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.active = ContextVar("workbench_transaction", default=None)
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )
            # 结论审核台账：记录“哪条已确认结论采用了哪一版实验方案记录”，
            # 保存采用时的方案快照，方案后续撤回也能核对原版。
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS conclusion_references (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conclusion_id INTEGER NOT NULL,
                    conclusion_code TEXT NOT NULL DEFAULT '',
                    protocol_id INTEGER NOT NULL,
                    protocol_code TEXT NOT NULL DEFAULT '',
                    protocol_version TEXT NOT NULL DEFAULT '',
                    label TEXT NOT NULL DEFAULT '',
                    snapshot TEXT NOT NULL DEFAULT '{}',
                    active INTEGER NOT NULL DEFAULT 1,
                    request_key TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_refs_conclusion "
                "ON conclusion_references (conclusion_id, active)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_refs_protocol "
                "ON conclusion_references (protocol_id, active)"
            )
            # 动作回执：同一请求键（request_key）重试时查回原决定，
            # 不重新解析方案版本，避免把原引用改绑到新批准的版本。
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS action_receipts (
                    module TEXT NOT NULL,
                    entry_id INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    request_key TEXT NOT NULL,
                    ok INTEGER NOT NULL,
                    message TEXT NOT NULL,
                    entry TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (module, entry_id, action, request_key)
                )
                """
            )

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @contextmanager
    def edit(self, module):
        """在一次 BEGIN IMMEDIATE 事务里读写模块；事务内装载过的模块都会写回。"""
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            tx = Transaction(db)
            for name in (module,) if isinstance(module, str) else module:
                tx.load(name)
            token = self.active.set(tx)
            try:
                yield tx
                for name, records in tx.records.items():
                    db.execute(
                        "UPDATE modules SET records=? WHERE name=?",
                        (json.dumps(records, ensure_ascii=False), name),
                    )
            finally:
                self.active.reset(token)

    @staticmethod
    def read(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def module_names(self):
        return sorted(SEED_ROWS)

    def rows(self, module):
        tx = self.active.get()
        if tx is not None:
            return tx.load(module)
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    # ---- 结论审核台账 -----------------------------------------------------
    @contextmanager
    def _ref_connection(self):
        """台账读写沿用当前事务连接，保证与模块状态同一次提交。"""
        tx = self.active.get()
        if tx is not None:
            yield tx.db
            return
        with closing(self.connect()) as db, db:
            yield db

    @staticmethod
    def _ref_row(row) -> dict:
        keys = (
            "id", "conclusion_id", "conclusion_code", "protocol_id",
            "protocol_code", "protocol_version", "label", "active",
            "request_key", "created_at",
        )
        result = {key: value for key, value in zip(keys, row[:len(keys)])}
        snapshot = row[len(keys)]
        try:
            result["snapshot"] = json.loads(snapshot) if snapshot else {}
        except (TypeError, ValueError):
            result["snapshot"] = {}
        return result

    @staticmethod
    def _query_refs(db, *, conclusion_id=None, protocol_id=None, active=None):
        clauses, params = [], []
        if conclusion_id is not None:
            clauses.append("conclusion_id=?")
            params.append(conclusion_id)
        if protocol_id is not None:
            clauses.append("protocol_id=?")
            params.append(protocol_id)
        if active is not None:
            clauses.append("active=?")
            params.append(1 if active else 0)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = db.execute(
            "SELECT id, conclusion_id, conclusion_code, protocol_id, protocol_code, "
            "protocol_version, label, active, request_key, created_at, snapshot "
            f"FROM conclusion_references{where} ORDER BY id",
            params,
        ).fetchall()
        return [Store._ref_row(row) for row in rows]

    def references_for_conclusion(self, conclusion_id, *, active_only=False) -> list[dict]:
        with self._ref_connection() as db:
            return self._query_refs(
                db, conclusion_id=conclusion_id,
                active=True if active_only else None)

    def references_for_protocol(self, protocol_id, *, active_only=False) -> list[dict]:
        with self._ref_connection() as db:
            return self._query_refs(
                db, protocol_id=protocol_id,
                active=True if active_only else None)

    def all_references(
        self, *, conclusion_code=None, protocol_code=None,
        conclusion_id=None, protocol_id=None, active_only=False,
    ) -> list[dict]:
        with self._ref_connection() as db:
            rows = self._query_refs(
                db, conclusion_id=conclusion_id, protocol_id=protocol_id,
                active=True if active_only else None)
        if conclusion_code:
            rows = [
                row for row in rows
                if conclusion_code.casefold() in row["conclusion_code"].casefold()
            ]
        if protocol_code:
            rows = [
                row for row in rows
                if protocol_code.casefold() in row["protocol_code"].casefold()
            ]
        return rows

    def get_reference(self, reference_id) -> dict | None:
        with self._ref_connection() as db:
            row = db.execute(
                "SELECT id, conclusion_id, conclusion_code, protocol_id, protocol_code, "
                "protocol_version, label, active, request_key, created_at, snapshot "
                "FROM conclusion_references WHERE id=?",
                (reference_id,),
            ).fetchone()
        return self._ref_row(row) if row else None

    def add_reference(
        self, *, conclusion_id, conclusion_code, protocol_id, protocol_code,
        protocol_version, label, snapshot, request_key=None,
    ) -> dict:
        created = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._ref_connection() as db:
            cursor = db.execute(
                "INSERT INTO conclusion_references "
                "(conclusion_id, conclusion_code, protocol_id, protocol_code, "
                "protocol_version, label, snapshot, active, request_key, created_at) "
                "VALUES (?,?,?,?,?,?,?,1,?,?)",
                (
                    conclusion_id, conclusion_code, protocol_id, protocol_code,
                    protocol_version, label,
                    json.dumps(snapshot, ensure_ascii=False), request_key, created,
                ),
            )
            row = db.execute(
                "SELECT id, conclusion_id, conclusion_code, protocol_id, protocol_code, "
                "protocol_version, label, active, request_key, created_at, snapshot "
                "FROM conclusion_references WHERE id=?",
                (cursor.lastrowid,),
            ).fetchone()
            return self._ref_row(row)

    def deactivate_references(self, *, conclusion_id=None, protocol_id=None) -> None:
        conditions, params = [], []
        if conclusion_id is not None:
            conditions.append("conclusion_id=?")
            params.append(conclusion_id)
        if protocol_id is not None:
            conditions.append("protocol_id=?")
            params.append(protocol_id)
        if not conditions:
            return
        with self._ref_connection() as db:
            db.execute(
                f"UPDATE conclusion_references SET active=0 WHERE {' AND '.join(conditions)}",
                params,
            )

    # ---- 动作回执 ---------------------------------------------------------
    def get_receipt(self, module, entry_id, action, request_key) -> dict | None:
        if not request_key:
            return None
        with self._ref_connection() as db:
            row = db.execute(
                "SELECT ok, message, entry FROM action_receipts "
                "WHERE module=? AND entry_id=? AND action=? AND request_key=?",
                (module, entry_id, action, request_key),
            ).fetchone()
        if row is None:
            return None
        try:
            entry = json.loads(row[2]) if row[2] else None
        except (TypeError, ValueError):
            entry = None
        return {"ok": bool(row[0]), "message": row[1], "entry": entry}

    def save_receipt(self, module, entry_id, action, request_key, result) -> None:
        if not request_key:
            return
        ok = result[0] is not None
        message = result[1]
        entry = result[0]
        with self._ref_connection() as db:
            db.execute(
                "INSERT OR REPLACE INTO action_receipts "
                "(module, entry_id, action, request_key, ok, message, entry, created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    module, entry_id, action, request_key,
                    1 if ok else 0, message,
                    json.dumps(entry or {}, ensure_ascii=False),
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                ),
            )

    def overview(self):
        with closing(self.connect()) as db:
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                rows = json.loads(encoded)
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}


store = Store()
