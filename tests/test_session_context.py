# -*- coding: utf-8 -*-
"""core batch item2：同会话短期上下文（helper + 编排层）的确定性测试。

守的是什么：
  1. 同一会话只取本会话此前的轮次；A/B 两个会话互不串（顺序与并行都不串）。
  2. 预算显式：max_turns / max_chars 真生效，超了会截断/丢弃并在 trace 里留下计数。
  3. 短期轮次与长期记忆开关解耦：remember=false（ephemeral）时长期段关掉，
     本会话此前的轮次仍然进 prompt。
  4. 没有有效 session_id 时不建短期上下文，也不拿全局最近 episodes 顶替。
  5. “把上一条缩短”拿到的是 A 的紧邻上一条（user+ai），不是 B 的。

全部合成数据、临时库、假模型网关（不联网、不碰真实 data/）。
运行：python -m unittest tests.test_session_context -v
"""
import os
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pai import model_gateway as MG
from pai import session_context as SESS
from pai.memory import Memory
from pai.orchestrator import Orchestrator

# 同一进程里别的测试可能留下这些开关；测试期间清掉、结束还原，保证确定性。
_ENV_KEYS = ("PAI_SESSION_CONTEXT", "PAI_AGENT_ENGINE", "PAI_TOOL_USE",
             "PAI_SELF_REVIEW", "PAI_MEMORY_BRAIN", "PAI_WIKI", "PAI_ROUTER",
             "PAI_PROMPT_ORDER", "PAI_HIDE_RECALL")


def _fake_complete(calls, gate=None):
    """假网关：记录 prompt，可选在返回前过一道 gate（并行测试用）。"""
    def fake(prompt, models=None, opts=None, on_delta=None, on_reasoning=None):
        calls.append(prompt)
        if gate is not None:
            gate(prompt)
        out = "[test-mock] 已按上下文生成"
        if on_delta:
            on_delta(out)
        return [{"model_id": "mock", "model": "mock", "output": out,
                 "cost": 0.0, "tokens": 0, "priced": True}]
    return fake


class _Base(unittest.TestCase):
    def setUp(self):
        self._saved_env = {k: os.environ.pop(k, None) for k in _ENV_KEYS}
        self.addCleanup(self._restore_env)
        self.tmp = tempfile.mkdtemp()
        self.mem = Memory(os.path.join(self.tmp, "ctx.db"))
        self.orch = Orchestrator(self.mem)
        self.calls = []
        self._orig = MG.complete
        MG.complete = _fake_complete(self.calls)
        self.addCleanup(self._restore_gateway)
        self.addCleanup(self._close)

    def _restore_env(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _restore_gateway(self):
        MG.complete = self._orig

    def _close(self):
        try:
            self.mem.close()
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)

    def seed(self, session_id, turns):
        for role, content in turns:
            self.mem.write_episode(role, content, session_id)


A_TURNS = (("user", "A-ALPHA 请把下面这段写长一点"),
           ("ai", "A-ALPHA 这是上一轮的回答内容"))
B_TURNS = (("user", "B-BETA 别的会话的私有问句"),
           ("ai", "B-BETA 别的会话的私有回答"))


class SessionContextHelperTest(_Base):
    """helper 本身：边界、预算、开关分离。"""

    def test_only_same_session_turns(self):
        self.seed("A", A_TURNS)
        self.seed("B", B_TURNS)
        ctx = SESS.build(self.mem, text="把上一条缩短", session_id="A",
                         profile="work", long_term=True,
                         context_budget=SESS.DEFAULT_BUDGET)
        self.assertTrue(ctx["valid"])
        self.assertEqual([t["content"] for t in ctx["turns"]],
                         [x[1] for x in A_TURNS])
        self.assertNotIn("B-BETA", ctx["prompt"])

    def test_no_session_builds_nothing(self):
        self.seed("A", A_TURNS)
        ctx = SESS.build(self.mem, text="把上一条缩短", session_id=None,
                         context_budget=SESS.DEFAULT_BUDGET)
        self.assertFalse(ctx["valid"])
        self.assertEqual(ctx["reason"], "no_session")
        self.assertEqual(ctx["turns"], [])
        self.assertEqual(ctx["prompt"], "")

    def test_invalid_session_id_is_refused(self):
        self.seed("A", A_TURNS)
        for bad in ("", "   ", "bad id\n", "x" * 300, "会话/甲", 12.5):
            ctx = SESS.build(self.mem, text="把上一条缩短", session_id=bad,
                             context_budget=SESS.DEFAULT_BUDGET)
            self.assertFalse(ctx["valid"], bad)
            self.assertEqual(ctx["reason"], "invalid_session_id", bad)
            self.assertEqual(ctx["turns"], [])

    def test_unknown_profile_is_refused(self):
        self.seed("A", A_TURNS)
        ctx = SESS.build(self.mem, text="把上一条缩短", session_id="A",
                         profile="nope", context_budget=SESS.DEFAULT_BUDGET)
        self.assertFalse(ctx["valid"])
        self.assertEqual(ctx["reason"], "unknown_profile")

    def test_kill_switch_off_refuses(self):
        self.seed("A", A_TURNS)
        os.environ["PAI_SESSION_CONTEXT"] = "off"
        ctx = SESS.build(self.mem, text="把上一条缩短", session_id="A",
                         profile="work", context_budget=SESS.DEFAULT_BUDGET)
        self.assertFalse(ctx["valid"])
        self.assertEqual(ctx["reason"], "disabled")
        self.assertEqual(ctx["prompt"], "")

    def test_brand_new_session_starts_clean(self):
        self.seed("A", A_TURNS)
        ctx = SESS.build(self.mem, text="第一句", session_id="C",
                         profile="work", context_budget=SESS.DEFAULT_BUDGET)
        self.assertTrue(ctx["valid"])
        self.assertEqual(ctx["turns"], [])
        self.assertEqual(ctx["prompt"], "")
        self.assertEqual(ctx["short_term"]["turns_in_store"], 0)

    def test_current_user_text_not_duplicated(self):
        self.seed("A", A_TURNS + (("user", "把上一条缩短"),))
        ctx = SESS.build(self.mem, text="把上一条缩短", session_id="A",
                         profile="work", context_budget=SESS.DEFAULT_BUDGET)
        self.assertEqual([t["content"] for t in ctx["turns"]],
                         [x[1] for x in A_TURNS])
        self.assertEqual(ctx["short_term"]["turns_in_store"], len(A_TURNS))

    def test_budget_max_turns(self):
        self.seed("A", tuple(("user", "U%d" % i) for i in range(10)))
        budget = {"max_turns": 4, "max_chars": 3000}
        ctx = SESS.build(self.mem, text="问", session_id="A",
                         profile="work", context_budget=budget)
        self.assertEqual([t["content"] for t in ctx["turns"]],
                         ["U6", "U7", "U8", "U9"], "保留最新，丢最老")
        self.assertEqual(ctx["short_term"]["turns"], 4)
        self.assertEqual(ctx["short_term"]["max_turns"], 4)
        self.assertEqual(ctx["short_term"]["turns_in_store"], 10)
        self.assertEqual(ctx["short_term"]["dropped"], 6)

    def test_budget_max_chars_truncates_newest_then_drops_older(self):
        self.seed("A", (("user", "旧" * 10),
                        ("ai", "新" * 500)))
        budget = {"max_turns": 6, "max_chars": 200}
        ctx = SESS.build(self.mem, text="问", session_id="A",
                         profile="work", context_budget=budget)
        self.assertEqual(ctx["short_term"]["chars"], 200)
        self.assertTrue(ctx["short_term"]["truncated"])
        self.assertEqual(len(ctx["turns"]), 1, "最新一条截断后没有空间放更老的")
        self.assertEqual(len(ctx["turns"][0]["content"]), 200)
        self.assertNotIn("旧" * 10, ctx["prompt"])

    def test_long_term_toggle_does_not_change_short_term(self):
        self.seed("A", A_TURNS)
        on = SESS.build(self.mem, text="把上一条缩短", session_id="A",
                        profile="work", long_term=True,
                        context_budget=SESS.DEFAULT_BUDGET)
        off = SESS.build(self.mem, text="把上一条缩短", session_id="A",
                         profile="work", long_term=False,
                         context_budget=SESS.DEFAULT_BUDGET)
        self.assertEqual(on["turns"], off["turns"])
        self.assertEqual(on["prompt"], off["prompt"])
        self.assertIs(SESS.evidence(on)["long_term"], True)
        self.assertIs(SESS.evidence(off)["long_term"], False)

    def test_evidence_has_counts_but_no_turn_text(self):
        self.seed("A", A_TURNS)
        ctx = SESS.build(self.mem, text="把上一条缩短", session_id="A",
                         profile="work", context_budget=SESS.DEFAULT_BUDGET)
        ev = SESS.evidence(ctx)
        self.assertEqual(ev["turns"], 2)
        self.assertEqual(ev["source"], "episodes")
        self.assertNotIn("content", ev)
        self.assertNotIn("A-ALPHA", repr(ev), "trace 落库，不能带原文")

    def test_budget_is_clamped(self):
        normalized = SESS.normalize_budget({"max_turns": 9999, "max_chars": 10 ** 9})
        self.assertEqual(normalized["max_turns"], SESS.MAX_TURNS_CAP)
        self.assertEqual(normalized["max_chars"], SESS.MAX_CHARS_CAP)
        normalized = SESS.normalize_budget(None)
        self.assertEqual(normalized["max_turns"], SESS.DEFAULT_MAX_TURNS)
        self.assertEqual(normalized["max_chars"], SESS.DEFAULT_MAX_CHARS)


def _prompt_block(prompt):
    """从 prompt 里切出同会话短期上下文段（断言用；段外内容不参与）。"""
    start = prompt.index(SESS.SESSION_BLOCK_HEADER)
    end = prompt.index("[用户]", start)
    return prompt[start:end].strip()

class OrchestratorSessionContextTest(_Base):
    """编排层：三条路径同一份构建 + 长期开关分离 + 无 session 不猜。"""

    def _handle(self, text, **kwargs):
        kwargs.setdefault("context_profile", "work")
        kwargs.setdefault("context_budget", dict(SESS.DEFAULT_BUDGET))
        return self.orch.handle(text, **kwargs)

    def test_main_and_fallback_paths_build_same_evidence_and_budget(self):
        self.seed("A", A_TURNS)
        self.seed("B", B_TURNS)
        # 先跑非流式回退（remember=false → ephemeral），它不写库；
        # 再跑主回答：主回答会写当前 user episode，但构建时按“当前这句”排除。
        fb = self._handle("把上一条缩短", session_id="A", ephemeral=True)
        p_fb = self.calls[-1]
        self.calls.clear()
        main = self._handle("把上一条缩短", session_id="A")
        p_main = self.calls[-1]

        sc_fb = fb["trace"]["session_context"]
        sc_main = main["trace"]["session_context"]
        for key in ("valid", "session_id", "profile", "source", "max_turns",
                    "max_chars", "turns", "turns_in_store", "chars",
                    "dropped", "truncated"):
            self.assertEqual(sc_fb[key], sc_main[key], key)
        self.assertIs(sc_fb["long_term"], False)
        self.assertIs(sc_main["long_term"], True)
        self.assertEqual(sc_fb["turns"], len(A_TURNS))
        self.assertEqual(sc_fb["max_turns"], SESS.DEFAULT_MAX_TURNS)
        self.assertEqual(sc_fb["max_chars"], SESS.DEFAULT_MAX_CHARS)

        block_fb, block_main = _prompt_block(p_fb), _prompt_block(p_main)
        self.assertEqual(block_fb, block_main, "同一会话同一状态，短期段应逐字相同")
        for block in (block_fb, block_main):
            self.assertIn("A-ALPHA 请把下面这段写长一点", block)
            self.assertIn("A-ALPHA 这是上一轮的回答内容", block)
            self.assertNotIn("B-BETA", block)

    def test_shorten_previous_references_immediately_prior_a_turn_not_b(self):
        self.seed("A", A_TURNS)
        self.seed("B", B_TURNS)
        out = self._handle("把上一条缩短", session_id="A", ephemeral=True)
        prompt = self.calls[-1]
        block = _prompt_block(prompt)
        lines = [x for x in block.splitlines() if x.startswith("- ")]
        self.assertEqual(lines[-1], "- 月白：A-ALPHA 这是上一轮的回答内容",
                         "紧邻上一条必须是 A 的最后一句回答")
        self.assertIn("- 用户：A-ALPHA 请把下面这段写长一点", lines)
        self.assertNotIn("B-BETA", prompt, "长期记忆关闭时，B 的会话内容不得进 prompt")
        self.assertEqual(out["trace"]["session_context"]["session_id"], "A")

    def test_session_switch_does_not_reuse_previous_session(self):
        self.seed("A", A_TURNS)
        self._handle("新会话第一句", session_id="C")
        self.assertNotIn(SESS.SESSION_BLOCK_HEADER, self.calls[-1])
        self.calls.clear()
        self._handle("回到 A 继续", session_id="A")
        self.assertIn(SESS.SESSION_BLOCK_HEADER, self.calls[-1])
        self.assertIn("A-ALPHA 这是上一轮的回答内容", self.calls[-1])

    def test_long_term_off_still_has_short_term_but_no_long_term_memory(self):
        self.seed("A", A_TURNS)
        self.mem.upsert_fact("用户", "偏好颜色", "蓝色")
        out = self._handle("蓝色 上一条 缩短", session_id="A", ephemeral=True)
        prompt = self.calls[-1]
        sc = out["trace"]["session_context"]
        self.assertIs(sc["long_term"], False)
        self.assertGreaterEqual(sc["turns"], len(A_TURNS))
        self.assertIn("A-ALPHA 这是上一轮的回答内容", prompt)
        # 长期段被关掉：不在 [相关记忆]/[已知事实] 里出现既有长期记忆。
        self.assertIn("[相关记忆]\n- (无)", prompt)
        self.assertNotIn("- 用户 偏好颜色 = 蓝色", prompt)
        self.assertEqual(out["trace"]["recalled"], [])

    def test_long_term_on_includes_only_existing_memory(self):
        self.seed("A", A_TURNS)
        self.mem.upsert_fact("用户", "偏好颜色", "蓝色")
        out = self._handle("蓝色 上一条 缩短", session_id="A")
        prompt = self.calls[-1]
        self.assertIs(out["trace"]["session_context"]["long_term"], True)
        self.assertIn("- 用户 偏好颜色 = 蓝色", prompt,
                      "长期记忆开着时，既有事实照常进 grounded 上下文")
        self.assertIn("A-ALPHA 这是上一轮的回答内容", prompt)
        self.assertEqual(len(self.calls), 1, "一轮只允许一次模型调用（无静默额外调用）")

    def test_no_session_no_block_and_writes_use_process_session(self):
        self.seed("A", A_TURNS)
        out = self._handle("把上一条缩短")
        prompt = self.calls[-1]
        sc = out["trace"]["session_context"]
        self.assertFalse(sc["valid"])
        self.assertEqual(sc["reason"], "no_session")
        self.assertNotIn(SESS.SESSION_BLOCK_HEADER, prompt)
        # 旧客户端行为不变：episode 仍落在进程会话名下，/api/history 照旧。
        rows = [e for e in self.mem.recent_episodes(50)
                if e.get("session_id") == self.orch.session_id]
        self.assertGreaterEqual(len(rows), 2)
        self.assertFalse(any(e.get("session_id") == "A" and
                             "把上一条缩短" in e.get("content", "") for e in rows))

    def test_request_session_tags_episodes_together(self):
        self.seed("A", A_TURNS)
        before_process = [e for e in self.mem.recent_episodes(200)
                          if e.get("session_id") == self.orch.session_id]
        self._handle("A 会话新问题", session_id="A")
        after = [e for e in self.mem.recent_episodes(200)
                 if e.get("session_id") == "A"]
        self.assertEqual(after[-2]["role"], "user", "本轮 user 落在请求会话名下")
        self.assertIn("A 会话新问题", after[-2]["content"])
        self.assertEqual(after[-1]["role"], "ai")
        self.assertIn("test-mock", after[-1]["content"])
        still_process = [e for e in self.mem.recent_episodes(200)
                         if e.get("session_id") == self.orch.session_id]
        self.assertEqual(len(still_process), len(before_process),
                         "带 session 的轮次不得再落到进程会话名下")

    def test_parallel_requests_in_a_and_b_do_not_mix(self):
        self.seed("A", A_TURNS)
        self.seed("B", B_TURNS)
        prompts = {}
        lock = threading.Lock()
        start = threading.Event()
        errors = []

        def gate(prompt):
            with lock:
                prompts[threading.current_thread().name] = prompt

        MG.complete = _fake_complete([], gate=gate)

        errors = []

        def run(text, sid):
            start.wait(timeout=30)
            try:
                for _ in range(100):
                    self.orch.handle(text, ephemeral=True, session_id=sid,
                                     context_profile="work",
                                     context_budget=dict(SESS.DEFAULT_BUDGET))
            except Exception as exc:
                errors.append((threading.current_thread().name,
                               type(exc).__name__, str(exc)))

        t_a = threading.Thread(target=run, name="t-A",
                               args=("A 问", "A"), daemon=True)
        t_b = threading.Thread(target=run, name="t-B",
                               args=("B 问", "B"), daemon=True)
        t_a.start()
        t_b.start()
        start.set()
        t_a.join(timeout=45)
        t_b.join(timeout=45)
        self.assertFalse(t_a.is_alive() or t_b.is_alive(), "并行请求超时")
        self.assertEqual(errors, [], "并行线程不应报错：%r" % (errors,))
        self.assertEqual(set(prompts), {"t-A", "t-B"})
        self.assertIn("A-ALPHA 这是上一轮的回答内容", prompts["t-A"])
        self.assertNotIn("B-BETA", prompts["t-A"])
        self.assertIn("B-BETA 别的会话的私有回答", prompts["t-B"])
        self.assertNotIn("A-ALPHA", prompts["t-B"])

    def test_no_extra_model_calls_for_context(self):
        """上下文构建是纯本地读：同一轮不允许因为短期上下文多调一次模型。"""
        self.seed("A", A_TURNS)
        self._handle("把上一条缩短", session_id="A")
        self.assertEqual(len(self.calls), 1, "一轮只允许一次模型调用（上下文不调模型）")


class ExtraTurnsTest(_Base):
    def test_extra_turns_fill_ephemeral_followup_gap_without_crossing(self):
        self.seed("A", A_TURNS)
        self.seed("B", B_TURNS)
        extra = [{"role": "user", "content": "A-EPHEMERAL 追问"},
                 {"role": "ai", "content": "A-EPHEMERAL 回答"}]
        ctx = SESS.build(self.mem, text="下一轮", session_id="A", profile="work",
                         long_term=False, extra_turns=extra)
        self.assertIn("A-EPHEMERAL 追问", ctx["prompt"])
        self.assertIn("A-EPHEMERAL 回答", ctx["prompt"])
        self.assertNotIn("B-BETA", ctx["prompt"])
        ctx_b = SESS.build(self.mem, text="下一轮", session_id="B", profile="work",
                           long_term=False, extra_turns=[])
        self.assertNotIn("A-EPHEMERAL", ctx_b["prompt"])



    def test_two_threads_get_distinct_memory_connections(self):
        ids = []
        def worker():
            with self.mem.lease() as lease:
                ids.append(id(lease.conn))
        t1 = threading.Thread(target=worker, daemon=True)
        t2 = threading.Thread(target=worker, daemon=True)
        t1.start(); t2.start(); t1.join(10); t2.join(10)
        self.assertFalse(t1.is_alive() or t2.is_alive())
        self.assertEqual(len(ids), 2)
        self.assertNotEqual(ids[0], ids[1], "并发上下文不得共用同一 sqlite 连接")

    def test_generation_notebook_roundtrip_under_post_lease(self):
        os.environ["PAI_MEMORY_BRAIN"] = "on"
        self.addCleanup(os.environ.pop, "PAI_MEMORY_BRAIN", None)
        self.orch.handle("记下本轮主线", session_id="NB")
        data = self.mem.get_notebook("NB")
        self.assertEqual(data.get("last_user"), "记下本轮主线")
        self.assertIn("[test-mock]", data.get("last_answer", ""))

    def test_ephemeral_trace_reads_version_without_new_episode(self):
        before = len(self.mem.recent_episodes(200))
        out = self.orch.handle("短问", ephemeral=True, session_id="E")
        after = len(self.mem.recent_episodes(200))
        self.assertEqual(before, after, "remember:false 不得新增 episode")
        self.assertIn("version", out["trace"]["self"])
        self.assertEqual(self.mem.get_notebook("E"), {},
                         "remember:false 不得写 notebook")

    def test_nested_lease_inner_exit_keeps_outer_usable(self):
        with self.mem.lease() as outer:
            outer.conn.execute("SELECT 1").fetchone()
            with self.mem.lease() as inner:
                inner.conn.execute("SELECT 1").fetchone()
            # inner 退出不得关闭 outer 的连接
            outer.conn.execute("SELECT 1").fetchone()
            with self.assertRaises(RuntimeError):
                with self.mem.lease() as inner_error:
                    inner_error.conn.execute("SELECT 1").fetchone()
                    raise RuntimeError("inner boom")
        self.mem.release_thread()

    def test_close_during_active_lease_releases_exactly_once(self):
        ready = threading.Event(); release = threading.Event()
        errors = []

        def holder():
            lease = self.mem.lease()
            lease.__enter__()
            try:
                lease.conn.execute("SELECT 1").fetchone()
                ready.set()
                release.wait(10)
            finally:
                try:
                    lease.release()
                except Exception as exc:
                    errors.append(repr(exc))

        t = threading.Thread(target=holder, daemon=True)
        t.start()
        self.assertTrue(ready.wait(8))
        self.mem.close()
        # close 后新租约必须拒绝
        with self.assertRaises(Exception):
            self.mem.lease().__enter__()
        release.set(); t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual(errors, [])
        self.mem.close()  # 可重复调用

    def test_initialization_uses_one_connection(self):
        import tempfile as _tf
        path = os.path.join(_tf.mkdtemp(), "one.db")
        m = Memory(path)
        try:
            self.assertEqual(m.active_connections, 1,
                             "新建 Memory 不得在初始化时多开连接")
        finally:
            m.close()

    def test_close_race_after_connect_before_registration_explicit(self):
        import pai.memory as MEM
        entered = threading.Event(); resume = threading.Event()
        orig = MEM.sqlite3.connect
        def slow_connect(*a, **k):
            c = orig(*a, **k)
            entered.set()
            if not resume.wait(10):
                raise TimeoutError("race not resumed")
            return c
        errors = []
        def worker():
            try:
                lease = self.mem.lease()
                lease.__enter__(); lease.conn.execute("SELECT 1").fetchone(); lease.release()
            except Exception as exc:
                errors.append((type(exc).__name__, str(exc)))
        with mock.patch.object(MEM.sqlite3, "connect", side_effect=slow_connect):
            t = threading.Thread(target=worker, daemon=True); t.start()
            self.assertTrue(entered.wait(8))
            self.mem.close()
            resume.set(); t.join(10)
        self.assertFalse(t.is_alive())
        self.assertTrue(errors, "close 先发生必须拒绝这条未交付租约")
        self.assertEqual(self.mem.active_connections, 0,
                         "未交付连接和名额只能归还一次")

    def test_close_race_after_connect_before_registration_implicit(self):
        import pai.memory as MEM
        entered = threading.Event(); resume = threading.Event()
        orig = MEM.sqlite3.connect
        def slow_connect(*a, **k):
            c = orig(*a, **k)
            entered.set()
            if not resume.wait(10):
                raise TimeoutError("race not resumed")
            return c
        errors = []
        def worker():
            try:
                self.mem.conn.execute("SELECT 1").fetchone()
            except Exception as exc:
                errors.append((type(exc).__name__, str(exc)))
        with mock.patch.object(MEM.sqlite3, "connect", side_effect=slow_connect):
            t = threading.Thread(target=worker, daemon=True); t.start()
            self.assertTrue(entered.wait(8))
            self.mem.close()
            resume.set(); t.join(10)
        self.assertFalse(t.is_alive())
        self.assertTrue(errors, "隐式 conn 在 close 先发生时必须拒绝未交付连接")
        self.assertEqual(self.mem.active_connections, 0)

    def test_close_after_pending_before_register_is_rejected(self):
        entered = threading.Event(); resume = threading.Event()
        orig = self.mem._register_lease
        def blocked(lease):
            entered.set()
            if not resume.wait(10):
                raise TimeoutError("register not resumed")
            return orig(lease)
        self.mem._register_lease = blocked
        errors = []
        delivered = []
        def worker():
            lease = None
            try:
                lease = self.mem.lease()
                lease.__enter__()
                delivered.append(lease)
                lease.conn.execute("SELECT 1").fetchone()
                lease.release()
            except Exception as exc:
                errors.append((type(exc).__name__, str(exc)))
                if lease is not None and not delivered:
                    try: lease.release()
                    except Exception: pass
        t = threading.Thread(target=worker, daemon=True); t.start()
        self.assertTrue(entered.wait(8))
        self.mem.close()
        resume.set(); t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual(delivered, [], "close 先发生时不得交付租约；查询失败不算拒绝交付")
        self.assertEqual(len(errors), 1, errors)
        self.assertEqual(errors[0][0], "ProgrammingError")

    def test_close_does_not_take_held_implicit_conn_from_owner_thread(self):
        ready = threading.Event(); resume = threading.Event(); errors = []
        def worker():
            try:
                c = self.mem.conn
                c.execute("SELECT 1").fetchone()
                ready.set()
                if not resume.wait(10):
                    raise TimeoutError("implicit not resumed")
                c.execute("SELECT 1").fetchone()
            except Exception as exc:
                errors.append((type(exc).__name__, str(exc)))
            finally:
                self.mem.release_thread()
        t = threading.Thread(target=worker, daemon=True); t.start()
        self.assertTrue(ready.wait(8))
        self.mem.close()
        resume.set(); t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual(errors, [], "持有中的隐式连接不得被另一线程当空闲关闭")


if __name__ == "__main__":
    unittest.main(verbosity=2)
