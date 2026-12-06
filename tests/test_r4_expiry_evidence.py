from contextlib import closing
from dataclasses import replace
import sqlite3
import unittest

from pai import job_runner as JR
from pai.r4_expiry_evidence import (AuthorizedStopEvent, append_expiry_stop_event,
                                     finalize_expiry_from_evidence, prepare_expiry_evidence_schema)
from pai.r4_expiry_finalization import StopTarget
import test_r4_expiry_finalization as fixtures


OBSERVED = "2089-01-01T00:00:00.000Z"
NOW = "2090-01-01T00:00:00.000Z"
VALID = "2091-01-01T00:00:00.000Z"


class ExpiryEvidenceTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ExpiryFinalizationTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.candidate = self.fixture.candidate
        self.fixture.optional("running", execution=True, intent=True)
        self.fixture.expire_intent()
        self.assertEqual(self.fixture.request(), 1)
        with closing(JR._conn()) as db:
            prepare_expiry_evidence_schema(db)
        self.target = StopTarget(self.candidate, "p", 4, 13, "optional", 1, "cancel_requested", "opt-exec", 1)
        self.event = AuthorizedStopEvent("proof1", self.target, "verifier", "stopped_effects_resolved",
                                         "a" * 64, OBSERVED, VALID)

    def append(self, event, *, verify=True):
        with closing(JR._conn()) as db:
            db.create_function("strftime", -1, lambda *_: NOW)
            return append_expiry_stop_event(db, event.event_id, lambda *_: event if verify else None)

    def closeout(self, now=NOW):
        with closing(JR._conn()) as db:
            db.create_function("strftime", -1, lambda *_: now)
            return finalize_expiry_from_evidence(db, self.candidate)

    def test_durable_authenticated_record_selects_exact_generation(self):
        self.assertFalse(self.closeout())
        self.assertFalse(self.append(self.event, verify=False))
        self.assertFalse(self.append(replace(self.event, target=replace(self.target, generation=2))))
        self.assertFalse(self.append(replace(self.event, outcome="not_dispatched")))
        self.assertTrue(self.append(self.event))
        self.assertFalse(self.append(self.event))
        self.assertTrue(self.closeout())
        self.assertEqual(self.fixture.opt_state(), ("cancelled", 1, 2))
        self.assertFalse(self.closeout())

    def test_revocation_wins_timestamp_ties_and_delayed_evidence(self):
        self.assertTrue(self.append(self.event))
        withdrawn = replace(self.event, event_id="revoked", outcome="revoked", valid_until=None)
        self.assertTrue(self.append(withdrawn))
        self.assertFalse(self.append(replace(self.event, event_id="same-time")))
        self.assertFalse(self.append(replace(self.event, event_id="old", observed_at="2088-01-01T00:00:00.000Z")))
        self.assertFalse(self.closeout())
        self.assertTrue(self.append(replace(self.event, event_id="reverified",
                                            observed_at="2089-01-01T00:00:00.001Z")))
        self.assertTrue(self.closeout())

    def test_expired_or_stale_committed_evidence_cannot_close(self):
        self.assertTrue(self.append(self.event))
        self.assertFalse(self.closeout(VALID))
        with closing(JR._conn()) as db, db:
            db.execute("UPDATE r4_plan_versions SET aggregate_input_version=14")
        self.assertFalse(self.append(replace(self.event, event_id="old-binding")))
        self.assertFalse(self.closeout())
        self.assertEqual(self.fixture.opt_state(), ("cancel_requested", 1, 1))

    def test_pre_intent_and_malformed_evidence_rejected(self):
        self.assertFalse(self.append(replace(self.event, observed_at="2000-01-01T00:00:00.000Z")))
        self.assertFalse(self.append(replace(self.event, observed_at="2089-02-30T00:00:00.000Z")))
        self.assertFalse(self.append(replace(self.event, artifact_digest="not-a-digest")))

    def test_evidence_failure_does_not_overwrite_latest_proof(self):
        self.assertTrue(self.append(self.event))
        with closing(JR._conn()) as db, db:
            db.execute("""CREATE TRIGGER stop_event_failure BEFORE INSERT ON r4_expiry_stop_events
                         BEGIN SELECT RAISE(ABORT,'fixture'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.append(replace(self.event, event_id="revoked", outcome="revoked", valid_until=None))
        # A failed append cannot be represented as a recorded revocation.
        with closing(JR._conn()) as db:
            self.assertEqual(db.execute("SELECT outcome FROM r4_expiry_stop_events").fetchone()[0],
                             "stopped_effects_resolved")
