"""A local project store with atomic revisions."""
import json
import sqlite3
import re
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Conflict(RuntimeError):
    pass


class Store:
    def __init__(self, directory):
        self.root = Path(directory)
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = self.root / "projects.sqlite3"
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, state TEXT NOT NULL, rev INTEGER NOT NULL)")

    def connect(self):
        return sqlite3.connect(self.db, timeout=10)

    def create(self, name, mode):
        p = {"id": uuid4().hex, "name": name, "mode": mode, "created": now(), "updated": now(),
             "rev": 0, "notes": "", "sources": [], "artifacts": {}, "history": [],
             "selection": None, "selection_history": [], "plan_version": 0, "evidence": [], "logs": []}
        with self.connect() as conn:
            conn.execute("INSERT INTO projects VALUES (?, ?, 0)", (p["id"], json.dumps(p, ensure_ascii=False)))
        return p

    def get(self, pid):
        with self.connect() as conn:
            row = conn.execute("SELECT state FROM projects WHERE id = ?", (pid,)).fetchone()
        if not row:
            raise ValueError("找不到该项目。")
        return json.loads(row[0])

    def list(self):
        with self.connect() as conn:
            rows = conn.execute("SELECT state FROM projects").fetchall()
        items = (json.loads(row[0]) for row in rows)
        return sorted(({k: p[k] for k in ("id", "name", "mode", "updated")} for p in items),
                      key=lambda p: p["updated"], reverse=True)

    def save(self, p):
        rev = p["rev"]
        updated = {**p, "rev": rev + 1, "updated": now()}
        with self.connect() as conn:
            cur = conn.execute("UPDATE projects SET state=?, rev=? WHERE id=? AND rev=?",
                               (json.dumps(updated, ensure_ascii=False, allow_nan=False), updated["rev"], p["id"], rev))
            if not cur.rowcount:
                raise Conflict("项目已在其他操作中更新。请重新加载再继续。")
        p.update(updated)
        return p

    def blob(self, pid, file_id):
        if not re.fullmatch(r"[a-f0-9]{32}", pid) or not re.fullmatch(r"[SF]-[a-f0-9]{12}", file_id):
            raise ValueError("文件标识无效。")
        return self.root / pid / file_id

    def write_blob(self, pid, file_id, data):
        path = self.blob(pid, file_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
