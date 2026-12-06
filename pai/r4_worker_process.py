"""Opt-in Worker launch gate for trusted cooperative child adapters, Linux only."""
from __future__ import annotations

import sqlite3
from subprocess import Popen
import sys
from threading import Lock
from typing import Callable

from pai.r4_claim_modes import claim_dispatch_allowed, claimed_recovery
from pai.r4_expiry_finalization import StopTarget, _write
from pai.r4_expiry_process import OwnedCooperativeProcess
from pai.r4_plan_contract import parse_utc_ms
from pai.r4_plan_expiry import _clock
from pai.r4_worker_boundary import ExecutionTicket


# Trusted in-process adapters only. A child must wait for START on its
# dedicated stdin pipe, perform no action before that frame, and exit on EOF
# before START. After START it must accept STOP. No default shell or argv.
SpawnCooperativeChild = Callable[[ExecutionTicket, dict], Popen]
AuthorizeStart = Callable[[sqlite3.Connection, ExecutionTicket], bool]


def prepare_worker_process_schema(conn: sqlite3.Connection) -> None:
    with _write(conn):
        conn.execute("SELECT execution_id FROM r4_worker_executions LIMIT 0")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS r4_worker_process_launches (
                execution_id TEXT PRIMARY KEY REFERENCES r4_worker_executions(execution_id),
                reserved_at TEXT NOT NULL
            )
        """)


def _live(conn: sqlite3.Connection, ticket: ExecutionTicket) -> tuple | None:
    t, b = ticket, ticket.binding
    if not claim_dispatch_allowed(conn, t.execution_id):
        return None
    row = conn.execute("""
        SELECT x.dispatch_intent_at,d.deadline_at
        FROM r4_worker_executions x
        JOIN jobs j ON j.id=x.job_id AND j.plan_id=x.plan_id AND j.status='running' AND (j.approved=1 OR ?=1)
        JOIN plans p ON p.id=j.plan_id AND p.status IN ('pending','running','waiting')
        JOIN r4_job_versions jv ON jv.job_id=j.id AND jv.job_version=x.job_version AND jv.is_required=1
        JOIN r4_plan_versions pv ON pv.plan_id=p.id AND pv.lifecycle_version=x.lifecycle_version
            AND pv.aggregate_input_version=x.aggregate_input_version
        JOIN r4_plan_definitions d ON d.plan_id=p.id
        WHERE x.execution_id=? AND x.generation=? AND x.plan_id=? AND x.job_id=? AND x.job_version=?
          AND x.lifecycle_version=? AND x.aggregate_input_version=? AND x.settled_at IS NULL
          AND NOT EXISTS (SELECT 1 FROM r4_worker_executions n
                          WHERE n.job_id=x.job_id AND n.generation>x.generation)
    """, (int(claimed_recovery(conn, t.execution_id)), t.execution_id,t.generation,b.plan_id,b.job_id,b.job_version,
          b.lifecycle_version,b.aggregate_input_version)).fetchone()
    if row is None:
        return None
    now_text, now = _clock(conn)
    dispatch, deadline = map(parse_utc_ms, row)
    return (now_text,) if dispatch is not None and deadline is not None and dispatch <= now < deadline else None


class WorkerProcessLauncher:
    """Own the exact child handle for each launched generation, never look up a PID."""

    def __init__(self, spawn: SpawnCooperativeChild):
        if sys.platform != "linux" or not callable(spawn):
            raise ValueError("R4 cooperative launch requires a trusted Linux adapter")
        self._spawn = spawn
        self._children: dict[str, OwnedCooperativeProcess] = {}
        self._lock = Lock()

    def owned(self, target: StopTarget) -> OwnedCooperativeProcess | None:
        if not isinstance(target, StopTarget) or not isinstance(target.execution_id, str):
            return None
        with self._lock:
            child = self._children.get(target.execution_id)
            return child if child is not None and child._matches(target) else None

    def forget_settled(self, ticket: ExecutionTicket) -> None:
        """Drop an exited handle after its caller commits authoritative settlement."""
        with self._lock:
            child = self._children.get(ticket.execution_id)
            if child is not None and child._ticket == ticket and child._process.poll() is not None:
                del self._children[ticket.execution_id]

    def launch(self, conn: sqlite3.Connection, ticket: ExecutionTicket, job: dict,
               allow_start: AuthorizeStart) -> bool:
        """Reserve once, spawn inert, then send START under a fresh SQLite fence.

        Reservation remains durable even if launch is uncertain or denied.
        A restart cannot rediscover a child by PID or automatically re-launch it.
        """
        if not isinstance(ticket, ExecutionTicket):
            return False
        with _write(conn):
            live = _live(conn, ticket)
            if live is None:
                return False
            if conn.execute("""
                INSERT INTO r4_worker_process_launches(execution_id,reserved_at) VALUES (?,?)
                ON CONFLICT(execution_id) DO NOTHING
            """, (ticket.execution_id, live[0])).rowcount != 1:
                return False
        proc = self._spawn(ticket, job)
        started = False
        try:
            child = OwnedCooperativeProcess(ticket, proc)
            with self._lock:
                with _write(conn):
                    if (_live(conn, ticket) is None or allow_start(conn, ticket) is not True
                            or _live(conn, ticket) is None):
                        return False
                    # Register before START; preserve the exact handle if COMMIT
                    # errors after sending START. Never infer a safe retry.
                    self._children[ticket.execution_id] = child
                    started = child._start()
                    if not started:
                        self._children.pop(ticket.execution_id, None)
                    return started
        finally:
            if not started and isinstance(proc, Popen) and proc.stdin is not None:
                proc.stdin.close()  # EOF terminates an inert child; never force-kill.
