"""Explicit R4 Plan definitions; no legacy enrollment, recovery, or dispatch."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import hashlib
import json
import re
import sqlite3

from pai.r4_plan_contract import parse_utc_ms
from pai.r4_prior_execution_reviews import ApprovalBinding

_ID = re.compile(r"[A-Za-z0-9_.:~-]{1,128}")
_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"


@dataclass(frozen=True)
class JobDependencies:
    job_id: str
    predecessors: tuple[str, ...]


@dataclass(frozen=True)
class PlanDefinition:
    plan_id: str
    deadline_at: str
    attempt_policy_revision: str
    graph: tuple[JobDependencies, ...]


@dataclass(frozen=True)
class PlanGateEvidence:
    """Only Plan-owned facts; caller must independently verify the other gates."""

    binding: ApprovalBinding
    definition_digest: str
    deadline_at: str
    attempt_policy_revision: str


def _id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _edges(definition: PlanDefinition) -> dict[str, tuple[str, ...]] | None:
    if (not _id(definition.plan_id) or not _id(definition.attempt_policy_revision)
            or parse_utc_ms(definition.deadline_at) is None):
        return None
    return _validated_edges(definition.graph)


def _validated_edges(graph: tuple[JobDependencies, ...]) -> dict[str, tuple[str, ...]] | None:
    if not isinstance(graph, tuple) or not graph:
        return None
    edges: dict[str, tuple[str, ...]] = {}
    for node in graph:
        if (not isinstance(node, JobDependencies) or not _id(node.job_id) or node.job_id in edges
                or not isinstance(node.predecessors, tuple)
                or not all(_id(parent) for parent in node.predecessors)
                or len(set(node.predecessors)) != len(node.predecessors)):
            return None
        edges[node.job_id] = node.predecessors
    # Kahn's algorithm checks disconnected components as well as the target.
    incoming = {job: len(parents) for job, parents in edges.items()}
    dependents: dict[str, list[str]] = {job: [] for job in edges}
    for job, parents in edges.items():
        for parent in parents:
            if parent not in edges:
                return None
            dependents[parent].append(job)
    ready = deque(job for job, count in incoming.items() if count == 0)
    visited = 0
    while ready:
        job = ready.popleft()
        visited += 1
        for child in dependents[job]:
            incoming[child] -= 1
            if incoming[child] == 0:
                ready.append(child)
    return edges if visited == len(edges) else None


def _canonical_graph(edges: dict[str, tuple[str, ...]]) -> str:
    return json.dumps({job: sorted(parents) for job, parents in edges.items()},
                      sort_keys=True, separators=(",", ":"))


def decode_registered_graph(graph_json: str) -> dict[str, tuple[str, ...]] | None:
    """Read only a complete, canonical, acyclic Plan graph."""
    try:
        raw = json.loads(graph_json)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(raw, dict) or any(not isinstance(v, list) for v in raw.values()):
        return None
    edges = _validated_edges(tuple(JobDependencies(job, tuple(parents)) for job, parents in raw.items()))
    return edges if edges is not None and _canonical_graph(edges) == graph_json else None


def _read_graph_and_digest(
    plan_id: str, deadline: str, policy: str, graph_json: str,
) -> tuple[dict[str, tuple[str, ...]], str] | None:
    if not _id(plan_id) or not _id(policy) or parse_utc_ms(deadline) is None:
        return None
    edges = decode_registered_graph(graph_json)
    if edges is None:
        return None
    canonical = json.dumps([plan_id, deadline, policy, graph_json], separators=(",", ":"))
    return edges, hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def registered_plan_definition_digest(conn: sqlite3.Connection, plan_id: str, revision: str) -> str | None:
    """Identify the exact registered graph and policy reference before approval."""
    if not conn.in_transaction:
        raise ValueError("read the Plan definition inside the caller's transaction")
    row = conn.execute(
        "SELECT deadline_at,attempt_policy_revision,graph_json FROM r4_plan_definitions "
        "WHERE plan_id=? AND attempt_policy_revision=?", (plan_id, revision),
    ).fetchone()
    data = _read_graph_and_digest(plan_id, *row) if row is not None else None
    return data[1] if data is not None else None


def prepare_plan_definition_schema(conn: sqlite3.Connection) -> None:
    """Explicit additive setup; does not open a connection or mutate live rows."""
    if conn.in_transaction:
        raise ValueError("definition setup requires no active transaction")
    conn.execute("SELECT id FROM plans LIMIT 0")
    conn.execute("""CREATE TABLE IF NOT EXISTS r4_plan_definitions (
        plan_id TEXT PRIMARY KEY NOT NULL,
        deadline_at TEXT NOT NULL,
        attempt_policy_revision TEXT NOT NULL,
        graph_json TEXT NOT NULL
    )""")


def register_new_plan_definition(conn: sqlite3.Connection, definition: PlanDefinition) -> bool:
    """Reserve a new definition before operational Plan/Job creation.

    The trusted caller supplies the entire graph, including rows with no
    predecessors. No active Plan may be enrolled after the fact. This function
    creates neither a Plan nor a Job. Replacement requires a future explicit
    versioned protocol, not a repeated registration or an UPDATE.
    """
    if conn.in_transaction:
        raise ValueError("registration owns its transaction")
    edges = _edges(definition)
    if edges is None:
        return False
    conn.execute("BEGIN IMMEDIATE")
    try:
        result = conn.execute(f"""
            INSERT INTO r4_plan_definitions(plan_id,deadline_at,attempt_policy_revision,graph_json)
            SELECT ?,?,?,?
            WHERE NOT EXISTS (SELECT 1 FROM plans WHERE id=?)
              AND NOT EXISTS (SELECT 1 FROM jobs WHERE plan_id=?)
              AND {_NOW} < ?
            ON CONFLICT(plan_id) DO NOTHING
        """, (definition.plan_id, definition.deadline_at, definition.attempt_policy_revision,
              _canonical_graph(edges), definition.plan_id, definition.plan_id, definition.deadline_at))
        conn.execute("COMMIT")
        return result.rowcount == 1
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def read_plan_gate_evidence(conn: sqlite3.Connection, binding: ApprovalBinding) -> PlanGateEvidence | None:
    """Check local Plan facts at approval/consumption time, inside their transaction."""
    if not conn.in_transaction:
        raise ValueError("Plan evidence must be read in the caller's transaction")
    row = conn.execute(f"""
        SELECT d.deadline_at,d.attempt_policy_revision,d.graph_json,{_NOW}
        FROM r4_plan_definitions d
        JOIN plans p ON p.id=d.plan_id AND p.status='failed'
        JOIN r4_plan_versions pv ON pv.plan_id=p.id
        JOIN jobs j ON j.plan_id=p.id AND j.id=? AND j.status='failed'
        JOIN r4_job_versions jv ON jv.job_id=j.id AND jv.is_required=1
        WHERE d.plan_id=? AND jv.job_version=? AND pv.lifecycle_version=?
          AND pv.aggregate_input_version=?
    """, (binding.job_id, binding.plan_id, binding.job_version,
          binding.lifecycle_version, binding.aggregate_input_version)).fetchone()
    if row is None:
        return None
    deadline, policy, graph_json, db_now = row
    end, now = parse_utc_ms(deadline), parse_utc_ms(db_now)
    if end is None or now is None or end <= now:
        return None
    parsed = _read_graph_and_digest(binding.plan_id, deadline, policy, graph_json)
    if parsed is None:
        return None
    edges, digest = parsed
    jobs = dict(conn.execute("SELECT id,status FROM jobs WHERE plan_id=?", (binding.plan_id,)))
    if set(jobs) != set(edges) or binding.job_id not in edges:
        return None
    to_check = list(edges[binding.job_id])
    seen: set[str] = set()
    while to_check:
        predecessor = to_check.pop()
        if predecessor in seen:
            continue
        if jobs[predecessor] != "done":
            return None
        seen.add(predecessor)
        to_check.extend(edges[predecessor])
    return PlanGateEvidence(binding, digest, deadline, policy)
