from contextlib import closing
import hashlib
from pathlib import Path
import os
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pai import job_runner as JR, job_worker
from pai.r4_readonly_actions import ReadGrant, ReadonlyActionRuntime
from pai.r4_worker_process import prepare_worker_process_schema
import test_r4_plan_aggregation as fixtures


@unittest.skipUnless(sys.platform == "linux", "Linux descriptor-based export reader")
class ManagedReadonlyActionsTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.PlanAggregationIntegrationTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        scratch = Path(self.enterContext(TemporaryDirectory()))
        self.root = scratch / "export"
        self.root.mkdir()
        self.outside = scratch / "outside"
        self.outside.mkdir()
        with closing(JR._conn()) as db:
            prepare_worker_process_schema(db)

    def setup_action(self, action, path, expected, *, grant_path=None, approved=True):
        import json
        with closing(JR._conn()) as db, db:
            db.execute("UPDATE jobs SET action_type=?,action_payload=? WHERE id='j'",
                       (action, json.dumps({"path": path})))
        grant = ReadGrant("j", action, grant_path or path, hashlib.sha256(expected).hexdigest())
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            runtime = ReadonlyActionRuntime(self.fixture.boundary, fd, (grant,) if approved else ())
        finally:
            os.close(fd)
        self.addCleanup(runtime.close)
        return runtime

    def start(self, runtime):
        with patch.object(job_worker, "_execute") as legacy:
            result = runtime.start("j")
        legacy.assert_not_called()
        return result

    def finish(self, runtime, result):
        with closing(JR._conn()) as db:
            return runtime.finish(db, result["execution_id"], wait_seconds=5)

    def test_text_only_returns_to_caller_after_durable_settlement(self):
        content = b"test private export"
        (self.root / "note.txt").write_bytes(content)
        runtime = self.setup_action("read_text", "note.txt", content)
        result = self.start(runtime)
        self.assertTrue(result["process_started"])
        self.assertEqual(self.finish(runtime, result), content)
        self.assertIsNone(self.finish(runtime, result))
        self.assertEqual(self.fixture.observe(), (("succeeded", 4, 12), ("done", 1)))
        with closing(JR._conn()) as db:
            self.assertNotIn(content.decode(), "\n".join(db.iterdump()))

    def test_directory_result_uses_exact_approved_sorted_snapshot(self):
        folder = self.root / "inventory"
        folder.mkdir()
        (folder / "z.txt").write_bytes(b"z")
        (folder / "a.txt").write_bytes(b"a")
        payload = b'["a.txt","z.txt"]'
        runtime = self.setup_action("list_dir", "inventory", payload)
        result = self.start(runtime)
        self.assertTrue(result["process_started"])
        self.assertEqual(self.finish(runtime, result), payload)

    def test_digest_change_fails_without_releasing_contents(self):
        (self.root / "note.txt").write_bytes(b"changed after snapshot")
        runtime = self.setup_action("read_text", "note.txt", b"old")
        result = self.start(runtime)
        self.assertTrue(result["process_started"])
        self.assertIsNone(self.finish(runtime, result))
        self.assertEqual(self.fixture.observe()[1], ("running", 1))

    def test_unapproved_resource_and_dotdot_do_not_claim_job(self):
        for path in ("other.txt", "../outside/secret.txt", "/etc/hosts"):
            with self.subTest(path=path):
                runtime = self.setup_action("read_text", path, b"x", grant_path="known.txt")
                self.assertEqual(self.start(runtime)["claimed"], 0)

    def test_symlink_directory_is_not_followed_even_with_matching_digest(self):
        (self.outside / "secret.txt").write_bytes(b"x")
        (self.root / "sub").symlink_to(self.outside)
        runtime = self.setup_action("read_text", "sub/secret.txt", b"x")
        self.assertFalse(self.start(runtime).get("process_started", False))

    def test_named_pipe_is_rejected_without_opening_it_for_io(self):
        os.mkfifo(self.root / "fifo")
        runtime = self.setup_action("read_text", "fifo", b"x")
        self.assertFalse(self.start(runtime).get("process_started", False))

    def test_revoked_current_approval_does_not_release_already_read_contents(self):
        (self.root / "note.txt").write_bytes(b"x")
        runtime = self.setup_action("read_text", "note.txt", b"x")
        result = self.start(runtime)
        self.assertTrue(result["process_started"])
        with closing(JR._conn()) as db, db:
            db.execute("UPDATE jobs SET approved=0 WHERE id='j'")
        self.assertIsNone(self.finish(runtime, result))
        self.assertEqual(self.fixture.observe()[1], ("running", 1))

    def test_over_limit_directory_does_not_emit_partial_result(self):
        folder = self.root / "inventory"
        folder.mkdir()
        for i in range(33):
            (folder / f"file-{i}").touch()
        runtime = self.setup_action("list_dir", "inventory", b"[]")
        result = self.start(runtime)
        self.assertTrue(result["process_started"])
        self.assertIsNone(self.finish(runtime, result))
