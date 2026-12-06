"""Opt-in R4 expiry closeout. Records stop requests; never signals a worker."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import json
import re
import sqlite3
from typing import Callable

from pai.r4_plan_aggregation import read_committed_completion
from pai.r4_plan_contract import parse_utc_ms
from pai.r4_plan_definition import decode_registered_graph
from pai.r4_plan_expiry import _clock

_CAP = (1 << 63) - 1
_REF = re.compile(r"[A-Za-z0-9_.:~-]{1,128}")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_TERMINAL = frozenset(("done", "failed", "expired", "cancelled"))
_CANCELABLE = frozenset(("pending", "waiting", "cancel_requested"))
_STOP_OUTCOMES = frozenset(("not_dispatched", "stopped_effects_resolved"))


@dataclass(frozen=True)
class StopTarget:
    candidate_id: int
    plan_id: str
    lifecycle_version: int
    aggregate_input_version: int
    job_id: str
    job_version: int
    status: str
    execution_id: str | None
    generation: int | None


@dataclass(frozen=True)
class VerifiedStop:
    target: StopTarget
    outcome: str
    issuer_ref: str
    evidence_digest: str
    valid_until: str


# Read-only trusted authority (not a request body or process exit flag).
# It must verify that all execution instances for this Job are fenced and
# stopped, and that no outstanding action effect needs reconciliation.
ResolveStop = Callable[[sqlite3.Connection, StopTarget], VerifiedStop | None]


def _match(value, pattern=_REF):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _version(value, upper=_CAP):
    return type(value) is int and 0 <= value <= upper


@contextmanager
def _write(conn):
    if conn.in_transaction or conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise ValueError("expiry closeout requires its own transaction and foreign keys")
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _inputs(conn, candidate_id):
    plan = conn.execute("""
        SELECT p.id,v.lifecycle_version,v.aggregate_input_version,d.graph_json
        FROM r4_plan_expiry_intents i
        JOIN r4_plan_expiry_candidates c ON c.candidate_id=i.candidate_id AND c.plan_id=i.plan_id
        JOIN plans p ON p.id=i.plan_id
        JOIN r4_plan_versions v ON v.plan_id=p.id
        JOIN r4_plan_definitions d ON d.plan_id=p.id
        WHERE i.candidate_id=? AND p.status='cancelling' AND i.reason='deadline_expired'
          AND c.status='consumed' AND c.consumed_at IS NOT NULL
          AND c.lifecycle_version+1=i.cancelling_lifecycle_version
          AND v.lifecycle_version=i.cancelling_lifecycle_version
          AND c.aggregate_input_version=i.aggregate_input_version
          AND v.aggregate_input_version>=i.aggregate_input_version
    """, (candidate_id,)).fetchone()
    if plan is None:
        return None
    plan_id, life, aggregate, graph_json = plan
    graph = decode_registered_graph(graph_json)
    if graph is None or not _version(life, _CAP - 1) or not _version(aggregate):
        return None
    jobs = conn.execute("""
        SELECT j.id,j.status,v.job_version,v.is_required,x.execution_id,x.generation,
               x.claimed_at,x.dispatch_intent_at,x.plan_id,j.attempts
        FROM jobs j
        LEFT JOIN r4_job_versions v ON v.job_id=j.id
        LEFT JOIN r4_worker_executions x ON x.job_id=j.id AND NOT EXISTS (
            SELECT 1 FROM r4_worker_executions y WHERE y.job_id=j.id AND y.generation>x.generation
        )
        WHERE j.plan_id=? ORDER BY j.id
    """, (plan_id,)).fetchall()
    if (set(graph) != {j[0] for j in jobs} or not any(j[3] == 1 for j in jobs)
            or any(not _version(j[2]) or j[3] not in (0, 1) or not _version(j[9])
                   or (j[4] is not None and (not _match(j[4]) or j[8] != plan_id
                                            or not _version(j[5]) or j[5] == 0))
                   for j in jobs)):
        return None
    return plan_id, life, aggregate, [tuple(j) for j in jobs]


def _job_state(conn, plan_id, job, new_status, now, candidate_id, proof=None):
    job_id, status, version = job[:3]
    if (conn.execute("""
        UPDATE jobs SET status=?,updated_at=? WHERE id=? AND plan_id=? AND status=?
    """, (new_status, now, job_id, plan_id, status)).rowcount != 1 or conn.execute("""
        UPDATE r4_job_versions SET job_version=job_version+1 WHERE job_id=? AND job_version=?
    """, (job_id, version)).rowcount != 1):
        raise RuntimeError("R4 expiry lost Job CAS")
    payload = {"candidate_id": candidate_id, "previous_status": status, "job_version": version + 1}
    if proof is not None:
        payload.update(_proof_record(proof))
    conn.execute("INSERT INTO job_events(job_id,type,payload,at) VALUES (?,?,?,?)",
                 (job_id, "expiry_job_" + new_status, json.dumps(payload, sort_keys=True), now))


def _advance(conn, plan_id, life, aggregate, count, *, final):
    if conn.execute("""
        UPDATE r4_plan_versions SET lifecycle_version=lifecycle_version+?,
            aggregate_input_version=aggregate_input_version+?
        WHERE plan_id=? AND lifecycle_version=? AND aggregate_input_version=?
    """, (int(final), count, plan_id, life, aggregate)).rowcount != 1:
        raise RuntimeError("R4 expiry lost Plan version CAS")


def request_expiry_job_stops(conn: sqlite3.Connection, candidate_id: int) -> int:
    """Record cooperative stop state for running Jobs of this exact expiry only.

    Callers outside this module must handle actual interruption and reconciliation.
    Repeated calls do not advance the version or re-issue the requests.
    """
    if not _version(candidate_id) or candidate_id == 0:
        return 0
    with _write(conn):
        inputs = _inputs(conn, candidate_id)
        if inputs is None:
            return 0
        plan_id, life, aggregate, jobs = inputs
        running = [j for j in jobs if j[1] == "running"]
        if not running or aggregate > _CAP - len(running) or any(j[2] == _CAP for j in running):
            return 0
        now, _ = _clock(conn)
        for job in running:
            _job_state(conn, plan_id, job, "cancel_requested", now, candidate_id)
        _advance(conn, plan_id, life, aggregate, len(running), final=False)
        return len(running)


def _proof_record(proof):
    t = proof.target
    return {"job_id": t.job_id, "checked_job_version": t.job_version, "outcome": proof.outcome,
            "execution_id": t.execution_id, "generation": t.generation,
            "issuer": proof.issuer_ref, "digest": proof.evidence_digest,
            "valid_until": proof.valid_until}


def _valid_proof(proof, target, job):
    if (not isinstance(proof, VerifiedStop) or proof.target != target
            or not isinstance(proof.outcome, str) or proof.outcome not in _STOP_OUTCOMES
            or not _match(proof.issuer_ref) or not _match(proof.evidence_digest, _DIGEST)
            or parse_utc_ms(proof.valid_until) is None):
        return False
    if proof.outcome == "stopped_effects_resolved" and target.execution_id is None:
        return False
    if proof.outcome == "not_dispatched":
        # Absence of dispatch evidence does not by itself prove never dispatched.
        # A current trusted attestation is required, and positive evidence wins.
        if job[7] is not None or (job[4] is None and job[9] != 0):
            return False
        if job[4] is None and target.status not in ("pending", "cancelled", "expired"):
            return False
    return True


def finalize_expired_plan(conn: sqlite3.Connection, candidate_id: int, resolve: ResolveStop) -> bool:
    """Finalize this expiry under a write fence, or leave Plan and Jobs unchanged.

    Only exact version-bound proof from an explicitly supplied authority is
    accepted. A committed completion is sufficient for its already-done Job
    when no execution remains unsettled. Never change an existing Job terminal
    state, and never clear attempts, grant retries or infer effects from exit.
    """
    if not _version(candidate_id) or candidate_id == 0:
        return False
    with _write(conn):
        inputs = _inputs(conn, candidate_id)
        if inputs is None:
            return False
        plan_id, life, aggregate, jobs = inputs
        cancel = [j for j in jobs if j[1] in _CANCELABLE]
        if (any(j[1] not in _TERMINAL | _CANCELABLE for j in jobs)
                or aggregate > _CAP - len(cancel) or any(j[2] == _CAP for j in cancel)):
            return False
        verified = {}
        completed = {}
        for job in jobs:
            job_id, status, version, _, execution_id, generation, *_ = job
            if status == "done":
                evidence = read_committed_completion(conn, plan_id, job_id, version)
                if (evidence is None or evidence[0] != execution_id
                        or parse_utc_ms(evidence[1]) is None or job[7] is None
                        or conn.execute("""
                            SELECT 1 FROM r4_worker_executions
                            WHERE job_id=? AND (settled_at IS NULL OR plan_id!=?) LIMIT 1
                        """, (job_id, plan_id)).fetchone() is not None):
                    return False
                completed[job_id] = {"execution_id": execution_id, "committed_at": evidence[1]}
                continue
            target = StopTarget(candidate_id, plan_id, life, aggregate,
                                job_id, version, status, execution_id, generation)
            proof = resolve(conn, target)
            if not _valid_proof(proof, target, job):
                return False
            verified[job_id] = proof
        now, point = _clock(conn)
        if (any(parse_utc_ms(p.valid_until) <= point for p in verified.values())
                or any(parse_utc_ms(c["committed_at"]) > point for c in completed.values())):
            return False
        for job in cancel:
            _job_state(conn, plan_id, job, "cancelled", now, candidate_id, verified[job[0]])
        if conn.execute("""
            UPDATE plans SET status='expired',updated_at=? WHERE id=? AND status='cancelling'
              AND EXISTS (SELECT 1 FROM r4_plan_versions v WHERE v.plan_id=plans.id
                          AND v.lifecycle_version=? AND v.aggregate_input_version=?)
        """, (now, plan_id, life, aggregate)).rowcount != 1:
            raise RuntimeError("R4 expiry lost Plan CAS")
        _advance(conn, plan_id, life, aggregate, len(cancel), final=True)
        payload = {"candidate_id": candidate_id, "reason": "deadline_expired",
                   "stops": [_proof_record(p) for p in verified.values()], "completed": completed}
        conn.execute("""
            INSERT INTO r4_plan_aggregation_events(plan_id,lifecycle_version,aggregate_input_version,
                kind,trigger,request_id,at,payload)
            VALUES (?,?,?,'expiry_finalized','expiry_coordinator',?,?,?)
        """, (plan_id, life + 1, aggregate + len(cancel), f"expiry:{candidate_id}",
              now, json.dumps(payload, sort_keys=True)))
        return True
