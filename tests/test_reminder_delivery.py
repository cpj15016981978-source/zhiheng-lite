# -*- coding: utf-8 -*-
"""提醒唯一 claim/deliver 路径（core batch item3）的确定性回归。

覆盖：并行双轮询只投一次、失败不当成功且可重试、不确定状态不盲投、
普通提醒 + 定时报表各自恰好一次、领取后重启/陈年领取的安全恢复、旧库兼容。
全部使用临时 tasks.db / memory.db 与固定时钟，不碰默认库。
"""
import datetime
import json
import pathlib
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock

from pai import job_worker as W
from pai import unified as U
from pai.memory import Memory

NOW = datetime.datetime(2026, 1, 15, 10, 30)
TODAY = "2026-01-15"
OLD_TS = "2026-01-15 09:00:00"


class _ReminderCase(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self.td.name)
        self.db_patch = mock.patch.object(U, "DB", self.root / "tasks.db")
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        # 审计只断言事实，不写真实 audit.db。
        self.audit_patch = mock.patch("pai.exec_guard.audit")
        self.audit = self.audit_patch.start()
        self.addCleanup(self.audit_patch.stop)
        self.mem = Memory(str(self.root / "memory.db"))
        self.addCleanup(self.mem.close)
        self._silence_beep()

    def _silence_beep(self):
        try:
            import winsound
        except Exception:
            return
        p = mock.patch.object(winsound, "MessageBeep", lambda *a, **k: True)
        p.start()
        self.addCleanup(p.stop)

    def add_due(self, prompt="喝水", time_str="10:29", **kw):
        msg = U.add_task(time_str, prompt, **kw)
        self.assertIn("已加", msg)
        return 1

    def durable_mem(self):
        mem = Memory(str(self.root / "memory.db"))
        self.addCleanup(mem.close)
        return mem

    def insert_run(self, rid, state, token="tok", updated_at=OLD_TS,
                   day=TODAY, **cols):
        fields = {"rid": rid, "day": day, "state": state, "token": token,
                  "owner": "dead-worker", "attempts": 1,
                  "claimed_at": updated_at, "updated_at": updated_at}
        fields.update(cols)
        names = ",".join(fields)
        marks = ",".join("?" for _ in fields)
        with sqlite3.connect(U.DB) as c:
            c.execute("INSERT INTO reminder_runs(%s) VALUES(%s)" % (names, marks),
                      tuple(fields.values()))

    def audit_decisions(self):
        return [(c.args[2] if len(c.args) > 2 else c.kwargs.get("decision"))
                for c in self.audit.call_args_list]


class ClaimDeliveryTest(_ReminderCase):
    def test_two_parallel_pollers_deliver_exactly_once(self):
        self.add_due("喝水")
        mem2 = self.durable_mem()
        barrier = threading.Barrier(2, timeout=5)
        results, errors = [], []

        def poller(mem):
            try:
                barrier.wait()
                results.append(U.run_due_once(mem, now=NOW))
            except Exception as exc:  # pragma: no cover - 失败时给出原因
                errors.append(exc)

        threads = [threading.Thread(target=poller, args=(self.mem,)),
                   threading.Thread(target=poller, args=(mem2,))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertTrue(all(r["ok"] for r in results), "成功的一轮扫描应报 ok")
        self.assertEqual(sum(r["delivered"] for r in results), 1,
                         "两条并行轮询只能有一次投递")
        self.assertEqual(sum(r["claimed"] for r in results), 1)
        self.assertEqual(len(self.mem.read_outbox()), 1, "只应有一条可见提醒")
        row = U.run_state(1, now=NOW)
        self.assertEqual(row["state"], "delivered")
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(U.due(NOW), [])
        # 之后无论哪个入口再扫，都不能重复。
        self.assertEqual(U.run_due_once(self.mem, now=NOW)["delivered"], 0)
        self.assertEqual(W.run_due_reminders(mem=self.mem, now=NOW)["delivered"], 0)
        self.assertEqual(len(self.mem.read_outbox()), 1)

    def test_second_poller_skips_while_first_is_inside_lease(self):
        self.add_due("喝水")
        # 模拟另一个执行器刚刚领取、还在投递租约内。
        self.insert_run(1, U.RUN_CLAIMED, token="live-token",
                        updated_at=NOW.strftime("%Y-%m-%d %H:%M:%S"))
        out = U.run_due_once(self.mem, now=NOW)
        self.assertEqual(out["claimed"], 0, "租约内的领取不允许被抢")
        self.assertEqual(len(self.mem.read_outbox()), 0)
        self.assertEqual(U.run_state(1, now=NOW)["state"], "claimed")


class FailureTest(_ReminderCase):
    def test_failed_delivery_is_never_success_and_is_retryable(self):
        self.add_due("喝水")
        with mock.patch.object(self.mem, "push_outbox_once",
                               side_effect=RuntimeError("outbox down")):
            scan = U.run_due_once(self.mem, now=NOW)
        self.assertEqual(scan["delivered"], 0)
        self.assertEqual(scan["failed"], 1)
        self.assertFalse(scan["ok"], "失败的一轮扫描不能整体报成功")
        self.assertFalse(scan["items"][0]["ok"])
        self.assertEqual(scan["items"][0]["status"], "failed")
        self.assertEqual(len(self.mem.read_outbox()), 0, "失败不得留下已送达提醒")
        state = U.run_state(1, now=NOW)
        self.assertEqual(state["state"], "failed")
        self.assertIn("outbox down", state["last_error"])
        self.assertEqual(state["outbox_id"], 0)
        # 旧字段 last_run 不能被写成当天（否则当天不会再重试）。
        self.assertTrue(U.due(NOW), "失败后仍应在待投递集合里")
        self.assertTrue(any(d == "deny" for d in self.audit_decisions()),
                        "失败应记 deny 审计")
        self.assertFalse(any(d == "allow" for d in self.audit_decisions()),
                         "失败不得记 allow 审计")
        # 恢复后同一轮询重试成功；且只有一次可见提醒。
        retry = U.run_due_once(self.mem, now=NOW)
        self.assertEqual(retry["delivered"], 1)
        self.assertEqual(len(self.mem.read_outbox()), 1)
        self.assertEqual(U.run_state(1, now=NOW)["state"], "delivered")
        self.assertEqual(U.due(NOW), [])

    def test_no_delivery_media_does_not_claim_success(self):
        self.add_due("喝水")
        out = U.run_due_once(None, now=NOW)
        self.assertEqual(out["delivered"], 0)
        self.assertEqual(out["claimed"], 0)
        self.assertEqual(self.mem.read_outbox(), [])
        self.assertTrue(U.due(NOW), "没有投递通道时不能当成已发")
        self.assertIsNone(U.run_state(1, now=NOW))


class ReportTest(_ReminderCase):
    def test_ordinary_reminder_and_scheduled_report_deliver_once_each(self):
        self.add_due("喝水")
        self.add_due("报表 sales.csv", name="定时报表",
                     action="report", payload="sales.csv")
        generator = mock.Mock(return_value={
            "ok": True, "excel": "out/report.xlsx", "markdown": "out/report.md"})
        with mock.patch.object(U, "_office_report", generator):
            fired = U.fire_due(self.mem, now=NOW)
            self.assertEqual(len(fired), 2)
            self.assertEqual(generator.call_count, 1, "定时报表只生成一次")
            rows = self.mem.read_outbox()
            self.assertEqual(len(rows), 2)
            by_channel = {r["channel"]: r for r in rows}
            self.assertEqual(set(by_channel), {"reminder", "report"})
            self.assertEqual(by_channel["reminder"]["message"], "喝水")
            self.assertIn("out/report.xlsx", by_channel["report"]["message"])
            self.assertEqual(U.run_state(1, now=NOW)["state"], "delivered")
            self.assertEqual(U.run_state(2, now=NOW)["state"], "delivered")
            self.assertEqual(U.fire_due(self.mem, now=NOW), [])
            self.assertEqual(len(self.mem.read_outbox()), 2)
            self.assertEqual(generator.call_count, 1)

    def test_report_push_failure_reuses_receipt_without_regenerating(self):
        self.add_due("报表 sales.csv", name="定时报表",
                     action="report", payload="sales.csv")
        generator = mock.Mock(return_value={
            "ok": True, "excel": "out/report.xlsx", "markdown": ""})
        with mock.patch.object(U, "_office_report", generator):
            with mock.patch.object(self.mem, "push_outbox_once",
                                   side_effect=RuntimeError("push down")):
                first = U.run_due_once(self.mem, now=NOW)
            self.assertEqual(first["failed"], 1)
            self.assertEqual(first["delivered"], 0)
            self.assertEqual(generator.call_count, 1)
            state = U.run_state(1, now=NOW)
            self.assertEqual(state["state"], "failed")
            self.assertIn("sales.csv", state["result"],
                          "报表收据必须先落库，重试才能复用")
            self.assertEqual(len(self.mem.read_outbox()), 0)
            second = U.run_due_once(self.mem, now=NOW)
            self.assertEqual(second["delivered"], 1)
            self.assertEqual(generator.call_count, 1,
                             "重试只补投递，不能重复生成报表")
            self.assertEqual(len(self.mem.read_outbox()), 1)
            self.assertEqual(U.run_state(1, now=NOW)["state"], "delivered")

    def test_report_generation_failure_is_failed_not_success(self):
        self.add_due("报表 sales.csv", name="定时报表",
                     action="report", payload="sales.csv")
        generator = mock.Mock(side_effect=RuntimeError("pandas missing"))
        with mock.patch.object(U, "_office_report", generator):
            scan = U.run_due_once(self.mem, now=NOW)
            self.assertEqual(scan["failed"], 1)
            self.assertEqual(scan["delivered"], 0)
            self.assertEqual(len(self.mem.read_outbox()), 0)
            self.assertEqual(U.run_state(1, now=NOW)["state"], "failed")
            self.assertTrue(U.due(NOW))
            generator.side_effect = None
            generator.return_value = {"ok": True, "excel": "out/report.xlsx"}
            self.assertEqual(U.run_due_once(self.mem, now=NOW)["delivered"], 1)
            self.assertEqual(len(self.mem.read_outbox()), 1)


class RecoveryTest(_ReminderCase):
    def test_restart_after_claim_reclaims_stale_run_and_delivers_once(self):
        self.add_due("喝水")
        # 领取后进程退出：状态停在 claimed，租约早已过期。
        self.insert_run(1, U.RUN_CLAIMED, token="dead-token")
        scan = U.run_due_once(self.mem, now=NOW)
        self.assertEqual(scan["delivered"], 1)
        self.assertEqual(len(self.mem.read_outbox()), 1)
        state = U.run_state(1, now=NOW)
        self.assertEqual(state["state"], "delivered")
        self.assertGreaterEqual(state["attempts"], 2, "接管必须换新的一次尝试")
        self.assertEqual(U.due(NOW), [])
        self.assertEqual(U.run_due_once(self.mem, now=NOW)["delivered"], 0)
        self.assertEqual(len(self.mem.read_outbox()), 1)

    def test_crash_after_delivery_before_ack_is_reconciled_not_duplicated(self):
        self.add_due("喝水")
        # 投递（outbox）已提交，但状态没来得及回写就崩溃。
        self.mem.push_outbox("喝水", trigger_id=1, channel="reminder")
        self.insert_run(1, U.RUN_DELIVERING, token="dead-token",
                        outbox_hwm=0, channel="reminder", message="喝水")
        scan = U.run_due_once(self.mem, now=NOW)
        self.assertEqual(scan["delivered"], 0, "恢复不是一次新的投递")
        self.assertEqual(len(self.mem.read_outbox()), 1, "恢复不得重复投递")
        state = U.run_state(1, now=NOW)
        self.assertEqual(state["state"], "delivered")
        self.assertIsNotNone(state["delivered_at"])
        self.assertEqual(U.due(NOW), [])

    def test_changed_prompt_after_crash_keeps_original_delivery_signature(self):
        # 崩溃点在 outbox 已写、状态未写：即使提醒文案之后被改，也以已投递的
        # 那条为准，不能因为文案不同再投一条。
        self.add_due("喝水")
        self.mem.push_outbox("喝水", trigger_id=1, channel="reminder")
        self.insert_run(1, U.RUN_DELIVERING, token="dead-token",
                        outbox_hwm=0, channel="reminder", message="喝水")
        U.update_task(1, prompt="喝温水")
        scan = U.run_due_once(self.mem, now=NOW)
        self.assertEqual(scan["delivered"], 0)
        self.assertEqual(len(self.mem.read_outbox()), 1)
        self.assertEqual(U.run_state(1, now=NOW)["state"], "delivered")


class UncertainTest(_ReminderCase):
    def test_uncertain_after_ack_loss_is_not_retried_blindly(self):
        self.add_due("喝水")
        real_push = self.mem.push_outbox_once
        real_read = self.mem.read_outbox
        reads = {"n": 0}

        def flaky_push(message, **kw):
            real_push(message, **kw)   # 投递其实已经提交
            raise RuntimeError("ack lost")  # 但调用方没拿到回执

        def flaky_read():
            reads["n"] += 1
            if reads["n"] >= 3:         # 投递后的一次核对读不到 outbox
                raise RuntimeError("outbox unreadable")
            return real_read()

        with mock.patch.object(self.mem, "push_outbox_once", side_effect=flaky_push), \
                mock.patch.object(self.mem, "read_outbox", side_effect=flaky_read):
            scan = U.run_due_once(self.mem, now=NOW)
        self.assertEqual(scan["delivered"], 0)
        self.assertEqual(scan["uncertain"], 1)
        self.assertFalse(scan["ok"], "状态不明的一轮扫描不能整体报成功")
        self.assertFalse(scan["items"][0]["ok"])
        self.assertEqual(U.run_state(1, now=NOW)["state"], "uncertain")
        self.assertEqual(len(real_read()), 1, "实际只投出去一次")
        # 状态不明时自动轮询不得重投，也不得报成功。
        again = U.run_due_once(self.mem, now=NOW)
        self.assertEqual(again["claimed"], 0)
        self.assertEqual(len(real_read()), 1)
        self.assertEqual(U.run_state(1, now=NOW)["state"], "uncertain")
        self.assertTrue(U.due(NOW))
        # 显式对账：outbox 里已有这条 → 补记 delivered，不重复投。
        summary = U.reconcile_reminder(self.mem, now=NOW)
        self.assertEqual(summary["delivered"], 1)
        self.assertEqual(len(real_read()), 1)
        state = U.run_state(1, now=NOW)
        self.assertEqual(state["state"], "delivered")
        self.assertEqual(U.due(NOW), [])
        self.assertEqual(U.run_due_once(self.mem, now=NOW)["delivered"], 0)

    def test_uncertain_without_outbox_reconciles_to_retryable_then_delivers(self):
        self.add_due("喝水")
        real_read = self.mem.read_outbox
        reads = {"n": 0}

        def flaky_read():
            reads["n"] += 1
            if reads["n"] >= 3:
                raise RuntimeError("outbox unreadable")
            return real_read()

        with mock.patch.object(self.mem, "push_outbox_once",
                               side_effect=RuntimeError("push down")), \
                mock.patch.object(self.mem, "read_outbox", side_effect=flaky_read):
            first = U.run_due_once(self.mem, now=NOW)
        self.assertEqual(first["uncertain"], 1)
        self.assertEqual(len(real_read()), 0)
        self.assertEqual(U.run_state(1, now=NOW)["state"], "uncertain")
        # 明确要求：不明状态不自动重试。
        self.assertEqual(U.run_due_once(self.mem, now=NOW)["claimed"], 0)
        # 显式对账确认没投出去 → 转为可重试，下一轮正常投递且只投一次。
        summary = U.reconcile_reminder(self.mem, now=NOW)
        self.assertEqual(summary["retryable"], 1)
        self.assertEqual(len(real_read()), 0)
        self.assertEqual(U.run_state(1, now=NOW)["state"], "failed")
        final = U.run_due_once(self.mem, now=NOW)
        self.assertEqual(final["delivered"], 1)
        self.assertEqual(len(real_read()), 1)
        self.assertEqual(U.run_state(1, now=NOW)["state"], "delivered")


class WorkerEntryTest(_ReminderCase):
    def test_job_worker_entry_shares_the_same_claim_path(self):
        self.add_due("喝水")
        out = W.run_due_reminders(mem=self.mem, now=NOW)
        self.assertTrue(out["ok"])
        self.assertEqual(out["delivered"], 1)
        self.assertEqual(len(self.mem.read_outbox()), 1)
        self.assertEqual(U.run_state(1, now=NOW)["state"], "delivered")
        # 两个入口先后调用，也只有一次投递。
        self.assertEqual(U.run_due_once(self.mem, now=NOW)["delivered"], 0)
        self.assertEqual(W.run_due_reminders(mem=self.mem, now=NOW)["delivered"], 0)
        self.assertEqual(len(self.mem.read_outbox()), 1)

    def test_worker_entry_reports_failure_without_marking_delivered(self):
        self.add_due("喝水")
        with mock.patch.object(self.mem, "push_outbox_once",
                               side_effect=RuntimeError("push down")):
            out = W.run_due_reminders(mem=self.mem, now=NOW)
        self.assertEqual(out["failed"], 1)
        self.assertEqual(out["delivered"], 0)
        self.assertFalse(out["ok"])
        self.assertEqual(U.run_state(1, now=NOW)["state"], "failed")
        self.assertEqual(self.mem.read_outbox(), [])
        self.assertTrue(U.due(NOW))

    def test_worker_cron_is_only_a_fallback_while_web_loop_is_active(self):
        self.add_due("喝水")
        with mock.patch.object(U, "_LOOP_ACTIVE", 1):
            self.assertTrue(U.reminder_loop_active())
            out = W.run_due_reminders(now=NOW)   # 不给 mem：cron 不应另开收件箱
        self.assertEqual(out["skipped"], "web_loop_active")
        self.assertEqual(out["delivered"], 0)
        self.assertEqual(self.mem.read_outbox(), [])
        self.assertTrue(U.due(NOW), "兜底让位时提醒仍待投递，不能算已发")
        # Web 轮询不在时，兼容入口拿显式收件箱仍走同一条路径。
        self.assertEqual(
            W.run_due_reminders(mem=self.mem, now=NOW)["delivered"], 1)
        self.assertEqual(len(self.mem.read_outbox()), 1)

    def test_reminder_loop_marks_itself_active_only_while_running(self):
        # 同一进程内其它 Web 测试可能留下后台轮询；本测试只验证本线程的 active 生命周期。
        U._LOOP_ACTIVE = 0
        seen = []
        stop = threading.Event()
        real = U.run_due_once

        def fake_run_due_once(*a, **kw):
            seen.append(U.reminder_loop_active())
            stop.set()
            return real(*a, **kw)

        self.assertFalse(U.reminder_loop_active())
        with mock.patch.object(U, "run_due_once", side_effect=fake_run_due_once):
            thread = threading.Thread(
                target=U.run_reminder_loop, args=(self.mem, stop, 0.01))
            thread.start()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(seen, [True], "循环运行时应标记 active")
        self.assertFalse(U.reminder_loop_active(), "循环退出后必须复位")


class LeaseRaceTest(_ReminderCase):
    def test_expired_lease_race_cannot_duplicate_outbox(self):
        """A 在 push_outbox 前暂停；B 跨租约接管并写；A 恢复后不得再写第二条。"""
        self.add_due("喝水")
        mem_a = self.mem
        mem_b = self.durable_mem()
        claims = U.claim_due(mem_a, now=NOW, owner="A")
        self.assertEqual(len(claims), 1)
        claim_a = claims[0]
        entered = threading.Event()
        release = threading.Event()
        real_push = getattr(mem_a, "push_outbox_once", None) or mem_a.push_outbox

        def paused_push(message, trigger_id=None, channel="cli", dedupe_key=""):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("A did not get release")
            try:
                return real_push(message, trigger_id=trigger_id, channel=channel,
                                 dedupe_key=dedupe_key)
            except TypeError:
                return real_push(message, trigger_id=trigger_id, channel=channel)

        if hasattr(mem_a, "push_outbox_once"):
            mem_a.push_outbox_once = paused_push
        else:
            mem_a.push_outbox = paused_push
        result = {}

        def run_a():
            result["a"] = U.deliver_claim(mem_a, claim_a, now=NOW)

        t = threading.Thread(target=run_a, name="A", daemon=True)
        t.start()
        self.assertTrue(entered.wait(5), "A must reach the outbox write boundary")
        later = NOW + datetime.timedelta(seconds=U._lease_seconds() + 1)
        b = U.run_due_once(mem_b, now=later, owner="B")
        release.set()
        t.join(5)
        self.assertFalse(t.is_alive())
        rows = mem_b.read_outbox()
        self.assertEqual(len(rows), 1, "同一天同一提醒只允许一条可见 outbox")
        self.assertEqual(b["delivered"], 1, b)
        self.assertEqual(b["items"][0]["outbox_id"], rows[0]["id"])
        self.assertIn(result["a"]["status"], ("uncertain", "claim_lost"))
        # 次日仍可投递；历史 outbox 不删不改。
        next_day = later + datetime.timedelta(days=1)
        again = U.run_due_once(mem_b, now=next_day, owner="B2")
        self.assertEqual(again["delivered"], 1, again)
        self.assertEqual(len(mem_b.read_outbox()), 2)


class MigrationRaceTest(_ReminderCase):
    def test_two_connections_migrate_old_outbox_concurrently(self):
        """两边都先看到缺列，再同时 ALTER：不得有一方初始化失败。"""
        # 先造旧 outbox（无 dedupe_key）并留一条历史。
        db = self.root / "migration.db"
        with sqlite3.connect(db) as c:
            c.execute("""CREATE TABLE outbox(
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
                trigger_id INTEGER, channel TEXT NOT NULL DEFAULT 'cli',
                message TEXT NOT NULL, is_read INTEGER NOT NULL DEFAULT 0)""")
            c.execute("INSERT INTO outbox(ts,trigger_id,channel,message,is_read) VALUES(?,?,?,?,0)",
                      ("2026-01-01 00:00:00", 1, "reminder", "历史提醒"))
        from pai import memory as M
        barrier = threading.Barrier(2, timeout=5)
        real_cols = M._outbox_columns
        errors = []

        def gated(conn):
            cols = real_cols(conn)
            barrier.wait()
            return cols

        def open_one():
            try:
                M.Memory(str(db)).close()
            except Exception as exc:  # pragma: no cover - 红时给出原因
                errors.append(exc)

        with mock.patch.object(M, "_outbox_columns", side_effect=gated):
            threads = [threading.Thread(target=open_one) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(5)
                self.assertFalse(t.is_alive())
        self.assertEqual(errors, [], errors)
        with sqlite3.connect(db) as c:
            cols = {r[1] for r in c.execute("PRAGMA table_info(outbox)")}
            self.assertIn("dedupe_key", cols)
            idx = c.execute("PRAGMA index_list(outbox)").fetchall()
            self.assertTrue(any(r[1] == "idx_outbox_dedupe" for r in idx), idx)
            rows = c.execute("SELECT message FROM outbox").fetchall()
            self.assertEqual([r[0] for r in rows], ["历史提醒"], "历史 outbox 不得删除/改写")


class LegacyConfigTest(_ReminderCase):
    def _old_db(self):
        # 独立的旧库文件：避免其他后台/测试线程先在 tasks.db 建出新表。
        db = pathlib.Path(self.root) / "legacy_tasks.db"
        U.DB = db
        with sqlite3.connect(db) as c:
            c.execute("""CREATE TABLE reminders(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL, time_str TEXT NOT NULL, prompt TEXT NOT NULL,
                last_run TEXT, enabled INTEGER NOT NULL DEFAULT 1)""")
            # 今天还没发：应投递。
            c.execute("INSERT INTO reminders(name,time_str,prompt,last_run,enabled) "
                      "VALUES('旧提醒','10:29','旧喝水',NULL,1)")
            # 旧版本已发（last_run=当天）：不得重复。
            c.execute("INSERT INTO reminders(name,time_str,prompt,last_run,enabled) "
                      "VALUES('今天已发','10:29','旧吃药','%s 09:00',1)" % TODAY)
            # 昨天发过：今天应投递。
            c.execute("INSERT INTO reminders(name,time_str,prompt,last_run,enabled) "
                      "VALUES('昨天发过','10:29','旧散步','2026-01-14 09:00',1)")
            # 关闭的提醒：不得投递。
            c.execute("INSERT INTO reminders(name,time_str,prompt,last_run,enabled) "
                      "VALUES('关闭的','10:29','旧关闭',NULL,0)")

    def test_old_schema_opens_and_old_last_run_is_respected(self):
        self._old_db()
        scan = U.run_due_once(self.mem, now=NOW)
        self.assertEqual(scan["delivered"], 2)
        rows = self.mem.read_outbox()
        self.assertEqual([r["trigger_id"] for r in rows], [1, 3])
        self.assertEqual([r["message"] for r in rows], ["旧喝水", "旧散步"])
        # 旧库自动补出新列/新表，旧字段语义不变。
        with sqlite3.connect(U.DB) as c:
            cols = {r[1] for r in c.execute("PRAGMA table_info(reminders)")}
            self.assertTrue({"action", "payload", "last_run"} <= cols)
            self.assertTrue(c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='reminder_runs'").fetchone())
        self.assertEqual(U.run_state(2, now=NOW), None,
                         "旧版本当天已发的提醒不产生新领取记录")
        self.assertEqual(U.due(NOW), [])
        self.assertIn("旧", U.list_tasks())

    def test_old_due_tuple_shape_and_mark_done_still_work(self):
        self.add_due("喝水")
        rows = U.due(NOW)
        self.assertEqual(len(rows), 1)
        rid, name, prompt, action, payload = rows[0]
        self.assertEqual((prompt, action, payload), ("喝水", "reminder", ""))
        U.mark_done(rid, NOW)
        self.assertEqual(U.due(NOW), [])
        self.assertEqual(U.run_due_once(self.mem, now=NOW)["delivered"], 0,
                         "旧 mark_done 写出的 last_run 仍能阻止重复投递")


if __name__ == "__main__":
    unittest.main()
