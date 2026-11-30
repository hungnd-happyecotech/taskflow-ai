"""SQLite bền (WAL). Mỗi chuyển trạng thái = 1 câu lệnh/transaction; events append-only."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from .models import Plan, Run, StepState

SCHEMA = """
CREATE TABLE IF NOT EXISTS plans(plan_id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs(
  run_id TEXT PRIMARY KEY, work_code TEXT UNIQUE NOT NULL, request_id TEXT UNIQUE NOT NULL,
  lease_owner TEXT, lease_until REAL, data TEXT NOT NULL);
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
        self._db.executescript(SCHEMA)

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
            self._db.execute("INSERT INTO runs(run_id,work_code,request_id,data) VALUES(?,?,?,?)",
                             (run.run_id, run.work_code, run.request_id, run.model_dump_json()))
            for s in steps:
                self._db.execute("INSERT INTO steps VALUES(?,?,?)", (run.run_id, s.step_id, s.model_dump_json()))

    def save_run(self, run: Run) -> None:
        with self._lock:
            self._db.execute("UPDATE runs SET data=? WHERE run_id=?", (run.model_dump_json(), run.run_id))

    def _run(self, where: str, arg: str) -> Run | None:
        r = self._db.execute(f"SELECT data FROM runs WHERE {where}=?", (arg,)).fetchone()
        return Run.model_validate_json(r[0]) if r else None

    def get_run(self, run_id: str) -> Run | None:
        return self._run("run_id", run_id)

    def run_by_work_code(self, work_code: str) -> Run | None:
        return self._run("work_code", work_code)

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
