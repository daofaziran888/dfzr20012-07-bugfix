"""Durable module records; a write transaction holds its snapshot through validation."""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3
import threading

from app.seed import SEED_ROWS


# 跨模块动作（登记风险→派发建议、采纳建议→生成审批、撤回→撤销审批）
# 需要串行执行，否则两个请求会各自读到一个尚不完整的派发状态。
_ACTION_LOCK = threading.RLock()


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
            # 动作回执：记录一次动作实际派发了哪些草稿，页面的“建议办理回执”
            # 和后续重复提交都按它核对，避免按显示顺序猜草稿。
            db.execute(
                "CREATE TABLE IF NOT EXISTS action_receipts "
                "(module TEXT NOT NULL, entry_id INTEGER NOT NULL, action TEXT NOT NULL, "
                "payload TEXT NOT NULL, PRIMARY KEY (module, entry_id, action))"
            )

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @contextmanager
    def action(self):
        """把一个动作里的所有跨模块读写当作一个整体，串行执行。"""
        with _ACTION_LOCK:
            yield

    @contextmanager
    def edit(self, module):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            records = self.read(db, module)
            token = self.active.set((db, module, records))
            try:
                yield
                db.execute(
                    "UPDATE modules SET records=? WHERE name=?",
                    (json.dumps(records, ensure_ascii=False), module),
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
        active = self.active.get()
        if active:
            db, current, records = active
            return records if module == current else self.read(db, module)
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    def get_receipt(self, module, entry_id, action):
        """读取某条目某动作上一次实际派发留下的回执。"""
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT payload FROM action_receipts "
                "WHERE module=? AND entry_id=? AND action=?",
                (module, entry_id, action),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def save_receipt(self, module, entry_id, action, payload):
        with closing(self.connect()) as db, db:
            db.execute(
                "INSERT INTO action_receipts (module, entry_id, action, payload) "
                "VALUES (?,?,?,?) ON CONFLICT(module, entry_id, action) "
                "DO UPDATE SET payload=excluded.payload",
                (module, entry_id, action, json.dumps(payload, ensure_ascii=False)),
            )

    def clear_receipt(self, module, entry_id, action):
        with closing(self.connect()) as db, db:
            db.execute(
                "DELETE FROM action_receipts WHERE module=? AND entry_id=? AND action=?",
                (module, entry_id, action),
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
