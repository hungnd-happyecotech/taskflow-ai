"""SQLite bền (WAL). Mỗi chuyển trạng thái = 1 câu lệnh/transaction; events append-only."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from .models import Plan, Run, StepState

FINISHED_STATES = ("DONE", "CANCELLED")

SCHEMA = """
CREATE TABLE IF NOT EXISTS plans(plan_id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs(
  run_id TEXT PRIMARY KEY, work_code TEXT NOT NULL, request_id TEXT UNIQUE NOT NULL,
  lease_owner TEXT, lease_until REAL, data TEXT NOT NULL, finished INTEGER NOT NULL DEFAULT 0);
CREATE UNIQUE INDEX IF NOT EXISTS runs_active_work_code ON runs(work_code) WHERE finished = 0;
CREATE TABLE IF NOT EXISTS steps(run_id TEXT NOT NULL, step_id TEXT NOT NULL, data TEXT NOT NULL,
  PRIMARY KEY(run_id, step_id));
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, ts REAL NOT NULL, kind TEXT NOT NULL,
  actor TEXT, data TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
  BEGIN SELECT RAISE(ABORT, 'events là append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
  BEGIN SELECT RAISE(ABORT, 'events là append-only'); END;
"""


class Store:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=30)
        self._lock = threading.RLock()
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA busy_timeout=30000")
        self._migrate_runs()
        self._db.executescript(SCHEMA)

    # work_code duy nhất chỉ với run CHƯA kết thúc (DONE/CANCELLED được tạo run mới cùng mã) ------------------
    def _backfill_finished(self) -> None:
        for rid, data in self._db.execute("SELECT run_id, data FROM runs").fetchall():
            if json.loads(data).get("state") in FINISHED_STATES:
                self._db.execute("UPDATE runs SET finished=1 WHERE run_id=?", (rid,))

    def _migrate_runs(self) -> None:
        """DB tạo bằng schema cũ (``work_code UNIQUE``, chưa có cột ``finished``): dựng lại bảng runs trong MỘT transaction
        (lỗi ⇒ ROLLBACK, DB cũ còn nguyên). Idempotent: DB mới/đã migrate thì không làm gì."""
        row = self._db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='runs'").fetchone()
        if not row or "finished" in row[0]:
            return
        with self.tx():
            self._db.execute("ALTER TABLE runs RENAME TO runs_old")
            self._db.execute(
                "CREATE TABLE runs(run_id TEXT PRIMARY KEY, work_code TEXT NOT NULL, request_id TEXT UNIQUE NOT NULL, "
                "lease_owner TEXT, lease_until REAL, data TEXT NOT NULL, finished INTEGER NOT NULL DEFAULT 0)")
            self._db.execute("INSERT INTO runs(run_id,work_code,request_id,lease_owner,lease_until,data) "
                             "SELECT run_id,work_code,request_id,lease_owner,lease_until,data FROM runs_old")
            self._db.execute("DROP TABLE runs_old")
            self._backfill_finished()
            self._db.execute("CREATE UNIQUE INDEX IF NOT EXISTS runs_active_work_code ON runs(work_code) "
                             "WHERE finished = 0")

    @contextmanager
    def tx(self):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    # plans -------------------------------------------------------------
    def save_plan(self, plan: Plan) -> None:
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO plans VALUES(?,?)", (plan.plan_id, plan.model_dump_json()))

    def get_plan(self, plan_id: str) -> Plan | None:
        r = self._db.execute("SELECT data FROM plans WHERE plan_id=?", (plan_id,)).fetchone()
        return Plan.model_validate_json(r[0]) if r else None

    # runs --------------------------------------------------------------
    def insert_run(self, run: Run, steps: list[StepState]) -> None:
        with self.tx():
            self._db.execute("INSERT INTO runs(run_id,work_code,request_id,data,finished) VALUES(?,?,?,?,?)",
                             (run.run_id, run.work_code, run.request_id, run.model_dump_json(),
                              int(run.state in FINISHED_STATES)))
            for s in steps:
                self._db.execute("INSERT INTO steps VALUES(?,?,?)", (run.run_id, s.step_id, s.model_dump_json()))

    def save_run(self, run: Run) -> None:
        with self._lock:
            self._db.execute("UPDATE runs SET data=?, finished=? WHERE run_id=?",
                             (run.model_dump_json(), int(run.state in FINISHED_STATES), run.run_id))

    def _run(self, where: str, arg: str) -> Run | None:
        r = self._db.execute(f"SELECT data FROM runs WHERE {where}=?", (arg,)).fetchone()
        return Run.model_validate_json(r[0]) if r else None

    def get_run(self, run_id: str) -> Run | None:
        return self._run("run_id", run_id)

    def run_by_work_code(self, work_code: str) -> Run | None:
        """Run CHƯA kết thúc của mã đầu mục (tối đa 1: ràng buộc unique một phần)."""
        r = self._db.execute("SELECT data FROM runs WHERE work_code=? AND finished=0", (work_code,)).fetchone()
        return Run.model_validate_json(r[0]) if r else None

    def active_runs(self) -> list[Run]:
        """Mọi run CHƯA kết thúc (DONE/CANCELLED)."""
        return [Run.model_validate_json(r[0])
                for r in self._db.execute("SELECT data FROM runs WHERE finished=0").fetchall()]

    def count_runs(self, work_code: str) -> int:
        """Số run (kể cả đã DONE/CANCELLED) của mã đầu mục."""
        return self._db.execute("SELECT COUNT(*) FROM runs WHERE work_code=?", (work_code,)).fetchone()[0]

    def run_by_request_id(self, request_id: str) -> Run | None:
        return self._run("request_id", request_id)

    # steps -------------------------------------------------------------
    def save_step(self, run_id: str, s: StepState) -> None:
        with self._lock:
            self._db.execute("UPDATE steps SET data=? WHERE run_id=? AND step_id=?",
                             (s.model_dump_json(), run_id, s.step_id))

    def add_step(self, run_id: str, s: StepState) -> None:
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO steps VALUES(?,?,?)", (run_id, s.step_id, s.model_dump_json()))

    def load_steps(self, run_id: str) -> dict[str, StepState]:
        rows = self._db.execute("SELECT data FROM steps WHERE run_id=?", (run_id,)).fetchall()
        out = [StepState.model_validate_json(r[0]) for r in rows]
        return {s.step_id: s for s in out}

    # lease (CAS) -------------------------------------------------------
    def acquire_lease(self, run_id: str, owner: str, until: float, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self._lock:
            cur = self._db.execute(
                "UPDATE runs SET lease_owner=?, lease_until=? WHERE run_id=? "
                "AND (lease_owner IS NULL OR lease_until < ?)", (owner, until, run_id, now))
            return cur.rowcount == 1

    def release_lease(self, run_id: str, owner: str) -> None:
        with self._lock:
            self._db.execute("UPDATE runs SET lease_owner=NULL, lease_until=NULL WHERE run_id=? AND lease_owner=?",
                             (run_id, owner))

    def force_release_lease(self, run_id: str) -> None:
        with self._lock:
            self._db.execute("UPDATE runs SET lease_owner=NULL, lease_until=NULL WHERE run_id=?", (run_id,))

    # audit -------------------------------------------------------------
    def add_event(self, run_id: str | None, kind: str, actor: str | None, data: dict | None = None,
                  ts: float | None = None) -> None:
        with self._lock:
            self._db.execute("INSERT INTO events(run_id,ts,kind,actor,data) VALUES(?,?,?,?,?)",
                             (run_id, time.time() if ts is None else ts, kind, actor,
                              json.dumps(data or {}, ensure_ascii=False)))

    def events(self, run_id: str) -> list[dict]:
        rows = self._db.execute("SELECT ts,kind,actor,data FROM events WHERE run_id=? ORDER BY id", (run_id,))
        return [{"ts": r[0], "kind": r[1], "actor": r[2], "data": json.loads(r[3])} for r in rows]
