"""Opt-in R4 native Windows acceptance, not part of automated discovery."""
from argparse import ArgumentParser
from contextlib import closing
from datetime import datetime, timedelta
from functools import partial
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
from secrets import token_urlsafe
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pai.r4_prior_execution_reviews import (
    ApprovalBinding, PriorExecutionReview, prepare_prior_execution_schema, record_prior_execution_review,
)
from pai.r4_recovery_evidence import prepare_recovery_evidence_schema, read_review_bound_recovery_evidence
from pai.r4_recovery_readiness import RecoveryReadiness, VersionedRecoveryProof
from pai.r4_recovery_tx import RecoveryRequest, recover_job
from pai.r4_sqlite_store import SqliteRecoveryStore, prepare_recovery_schema
from pai.r4_web_approval import API_PATH, build_windows_approval_ingress
from pai.r4_windows_identity import Win32CredentialBackend, WindowsRecoveryIdentity
from test_r4_sqlite_store import apply_existing_jobs_ddl
from test_r4_web_approval import load_r4_handler


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def deadline(now):
    return (datetime.fromisoformat(now) + timedelta(minutes=10)).isoformat(
        timespec="milliseconds",
    ).replace("+00:00", "Z")


def accept(backend, confirm=None):
    sid = backend.interactive_sid()
    require(sid is not None, "No interactive Windows session")
    identity = WindowsRecoveryIdentity(sid, backend)
    binding = ApprovalBinding("acceptance-plan", "acceptance-job", 4, 3, 10)
    ref = "fixture:reviewed-local-log"
    nonce = token_urlsafe(24)

    with TemporaryDirectory(prefix="r4-acceptance-") as path:
        db = Path(path) / "acceptance.db"

        def connect():
            conn = sqlite3.connect(db)
            conn.execute("PRAGMA foreign_keys=ON")
            return conn

        with closing(connect()) as conn:
            apply_existing_jobs_ddl(conn)
            prepare_recovery_schema(conn)
            prepare_recovery_evidence_schema(conn)
            prepare_prior_execution_schema(conn)
            conn.executescript("""
                CREATE TABLE fixture_proof(ref TEXT PRIMARY KEY, log TEXT NOT NULL);
                INSERT INTO fixture_proof VALUES
                    ('fixture:reviewed-local-log', 'SYNTHETIC: prior execution did not dispatch work');
                INSERT INTO plans(id,goal,status,created_at,updated_at)
                    VALUES ('acceptance-plan','fixture','failed','before','before');
                INSERT INTO jobs(id,title,status,expires_at,plan_id,approved,attempts,created_at,updated_at)
                    VALUES ('acceptance-job','fixture','failed','later','acceptance-plan',0,2,'before','before');
                INSERT INTO r4_plan_versions VALUES ('acceptance-plan',3,10);
                INSERT INTO r4_job_versions VALUES ('acceptance-job',4,1,NULL,NULL);
            """)

        def reference_verified(conn, review):
            return review.binding == binding and conn.execute(
                "SELECT log FROM fixture_proof WHERE ref=?", (review.evidence_ref,),
            ).fetchone() == ("SYNTHETIC: prior execution did not dispatch work",)

        def review(verdict, review_id):
            with closing(connect()) as conn:
                now = conn.execute("SELECT strftime('%Y-%m-%dT%H:%M:%fZ','now')").fetchone()[0]
                return record_prior_execution_review(
                    conn, PriorExecutionReview(review_id, binding, sid, ref, verdict, deadline(now)),
                    confirm_reviewer=identity.confirm_prior_review,
                    verify_evidence_reference=reference_verified,
                )

        def fixture_proof(conn, candidate, now):
            if candidate != binding or conn.execute("SELECT 1 FROM fixture_proof WHERE ref=?", (ref,)).fetchone() is None:
                return None
            end = deadline(now)
            return VersionedRecoveryProof(candidate, end, end, end, True, True, 3)

        def state():
            with closing(connect()) as conn:
                return (
                    conn.execute("SELECT status,attempts,approved FROM jobs").fetchone(),
                    conn.execute("SELECT status FROM plans").fetchone(),
                    conn.execute("SELECT COUNT(*) FROM r4_recovery_evidence").fetchone()[0],
                    conn.execute("SELECT COUNT(*) FROM r4_prior_execution_reviews").fetchone()[0],
                )

        print("1/5 Cancel the native manual-review credential dialog.", flush=True)
        require(not review("safe_to_retry", "cancelled"), "Cancelled review was recorded")
        require(state() == (("failed", 2, 0), ("failed",), 0, 0), "Cancel changed fixture data")
        print("2/5 Review fixture log: SYNTHETIC: prior execution did not dispatch work.", flush=True)
        print("Confirm safe_to_retry using the enrolled local Windows test account.", flush=True)
        require(review("safe_to_retry", "safe-review"), "Manual review was not recorded")

        config = load_r4_handler()
        config["UI_NONCE"] = nonce
        config["os"] = SimpleNamespace(environ={"PAI_NATIVE_CONFIRM": "1"}, name=os.name)
        if confirm is not None:
            config["_native_confirm"] = confirm
        handler = config["Handler"]
        handler.log_message = lambda *args: None
        assessor = RecoveryReadiness(fixture_proof)
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            # Wait for any open native dialog to finish before deleting the fixture.
            server.daemon_threads = False
            thread = Thread(target=partial(server.serve_forever, poll_interval=0.05), daemon=True)
            thread.start()

            def call():
                with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=300)) as conn:
                    conn.request("POST", API_PATH, body=json.dumps({
                        "plan_id": binding.plan_id, "job_id": binding.job_id,
                    }), headers={"Origin": "http://127.0.0.1", "X-DSH-Nonce": nonce})
                    response = conn.getresponse()
                    return response.status, json.loads(response.read())

            try:
                server.r4_recovery_approval = None
                require(call()[0] == 503, "Default-disabled entry point unexpectedly enabled")
                expected_other = "S-1-0-0"  # Null SID cannot be the interactive user.
                server.r4_recovery_approval = build_windows_approval_ingress(
                    expected_other, connect, assessor, backend=backend,
                )
                require(call()[0] == 403, "Unenrolled account not blocked")
                server.r4_recovery_approval = build_windows_approval_ingress(
                    sid, connect, assessor, backend=backend,
                )
                print("3/5 Choose Yes in approval, then Cancel in Windows credentials.", flush=True)
                status, result = call()
                require(status == 403 and result.get("error") == "审批人二次验证未通过",
                        "Cancellation did not reach or block at secondary verification")
                require(state() == (("failed", 2, 0), ("failed",), 0, 1), "Denied approval changed fixture data")
                print("4/5 Choose Yes, then confirm with the same enrolled local test account.", flush=True)
                status, result = call()
                require(status == 201 and bool(result.get("approval_id")), "Approval was not recorded")
                require(state() == (("failed", 2, 0), ("failed",), 1, 1),
                        "Approval did not record exactly one entry or changed job state")
                print("5/5 Confirm an unsafe review with the same account.", flush=True)
                require(review("unsafe", "unsafe-review"), "New unsafe review was not recorded")
                with closing(connect()) as conn:
                    require(conn.execute("SELECT review_id FROM r4_recovery_review_links").fetchall()
                            == [("safe-review",)], "Approval did not bind to exact review")
                    require(not recover_job(
                        conn, SqliteRecoveryStore(read_review_bound_recovery_evidence),
                        RecoveryRequest(binding.plan_id, binding.job_id, result["approval_id"], "acceptance-only"),
                    ), "Stale approval unexpectedly allowed recovery")
                require(state() == (("failed", 2, 0), ("failed",), 1, 2),
                        "Stale approval changed data")
            finally:
                server.shutdown()
                thread.join()


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--interactive", action="store_true", help="open native credential dialogs")
    args = parser.parse_args()
    if not args.interactive or os.name != "nt":
        parser.error("--interactive and a Windows desktop session are required")
    try:
        accept(Win32CredentialBackend())
    except (RuntimeError, OSError, sqlite3.Error) as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    print("PASS: R4_WINDOWS_NATIVE_ACCEPTANCE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
