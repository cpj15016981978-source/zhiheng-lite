# -*- coding: utf-8 -*-
"""core batch item2：Web 三条生成路径的会话上下文验收（HTTP 层）。

三条路径：
  1. SSE 主回答      POST /api/events
  2. 非流式回退      POST /api/chat   （客户端发 remember=false）
  3. 生成中追问      POST /api/chat   （主 SSE 还在跑时同一会话再发一句）

验收点：
  · 三条路径给同一 session 时，短期上下文证据/预算一致（同一份构建，不各写各的）；
  · 生成中追问能拿到主 SSE 已落库的当前轮 + 本会话更早的轮次，不拿 B 会话的；
  · 无 session / 非法 session 的旧客户端不建短期上下文，也不跨会话猜；
  · 审批/R0.1 入口闸行为不变（拦在编排层之前，不产生模型调用）；
  · 上下文构建不新增模型调用（仍然一轮一次），不联网。

真实 Orchestrator + 假模型网关 + 临时库；不调真模型、不连网。
运行：python -m unittest tests.test_webapp_session_context -v
"""
import http.client
import json
import os
import pathlib
import shutil
import sqlite3
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import webapp  # noqa: E402
from pai import model_gateway as MG  # noqa: E402
from pai import session_context as SESS  # noqa: E402
from pai.memory import Memory  # noqa: E402

A_TURNS = (("user", "A-ALPHA 请把下面这段写长一点"),
           ("ai", "A-ALPHA 这是上一轮的回答内容"))
B_TURNS = (("user", "B-BETA 别的会话的私有问句"),
           ("ai", "B-BETA 别的会话的私有回答"))
QUESTION = "把上一条缩短"


def _session_block(prompt):
    start = prompt.index(SESS.SESSION_BLOCK_HEADER)
    end = prompt.index("[用户]", start)
    return prompt[start:end].strip()


class WebappSessionPathsTest(unittest.TestCase):
    def setUp(self):
        webapp._SESSION_EPHEMERAL.clear()
        webapp._SESSION_EPHEMERAL_SEQ.clear()
        webapp._SESSION_EPHEMERAL_EPOCH.clear()
        webapp._SESSION_RW.clear()
        # 全套 discover 时，前面的测试可能留下 PAI_* 开关/后台线程；本类自己隔离。
        self._saved_env = {k: os.environ.pop(k) for k in list(os.environ)
                           if k.startswith("PAI_")}
        self.addCleanup(self._restore_env)
        self.tmp = tempfile.mkdtemp()
        db = pathlib.Path(self.tmp) / "memory.db"
        seed = Memory(str(db))
        for role, content in A_TURNS:
            seed.write_episode(role, content, "A")
        for role, content in B_TURNS:
            seed.write_episode(role, content, "B")
        seed.write_episode("user", "repeat", "C")  # 仅历史 user，模拟同文当前未落库
        seed.close()
        self.calls = []
        self.lock = threading.Lock()
        self.gate = None
        self._orig = MG.complete
        MG.complete = self._fake_complete
        self.httpd, self.thread = webapp.start(port=0, db_path=str(db), quiet=True)
        self.port = self.httpd.server_address[1]

    def _restore_env(self):
        for k, v in self._saved_env.items():
            os.environ[k] = v

    def tearDown(self):
        self.gate = None
        webapp._SESSION_EPHEMERAL.clear()
        MG.complete = self._orig
        webapp.stop(self.httpd, self.thread)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _fake_complete(self, prompt, models=None, opts=None, on_delta=None,
                       on_reasoning=None):
        with self.lock:
            self.calls.append(prompt)
        gate = self.gate
        if gate is not None:
            gate(prompt)
        out = "[test-mock] 已按上下文生成"
        if on_delta is not None:
            on_delta(out)
        return [{"model_id": "mock", "model": "mock", "output": out,
                 "cost": 0.0, "tokens": 0, "priced": True}]

    def prompts_matching(self, needle):
        with self.lock:
            return [p for p in self.calls if needle in p]

    def post(self, path, body, timeout=25):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request("POST", path,
                         body=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                         headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            return resp.status, resp.read().decode("utf-8", "replace")
        finally:
            conn.close()

    def post_json(self, path, body):
        status, raw = self.post(path, body)
        return status, json.loads(raw)

    def post_sse(self, body):
        status, raw = self.post("/api/events", body)
        events = []
        for chunk in raw.split("\n\n"):
            name, data = "message", ""
            for line in chunk.splitlines():
                if line.startswith("event:"):
                    name = line[len("event:"):].strip()
                elif line.startswith("data:"):
                    data += line[len("data:"):].strip()
            if data:
                try:
                    events.append((name, json.loads(data)))
                except ValueError:
                    events.append((name, {"_raw": data}))
        return status, events

    @staticmethod
    def sse_trace(events):
        done = [d for (name, d) in events if name == "done"]
        assert done, "SSE 没有 done 事件：%r" % (events,)
        return done[-1].get("trace") or {}

    def test_main_and_fallback_same_session_evidence_and_budget(self):
        # 先回退（remember=false，不写库），再主回答；两者看到的“此前往次”应一致。
        st, fb = self.post_json("/api/chat",
                                {"text": QUESTION, "session_id": "A",
                                 "remember": False})
        self.assertEqual(st, 200)
        p_fb = self.prompts_matching(QUESTION)[-1]
        self.calls.clear()

        st, events = self.post_sse({"text": QUESTION, "session_id": "A"})
        self.assertEqual(st, 200)
        trace_main = self.sse_trace(events)
        p_main = self.prompts_matching(QUESTION)[-1]

        sc_fb = fb["trace"]["session_context"]
        sc_main = trace_main["session_context"]
        for key in ("valid", "session_id", "profile", "source", "max_turns",
                    "max_chars"):
            self.assertEqual(sc_fb[key], sc_main[key], key)
        # 回退轮次通过进程内 overlay 进入下一轮，主回答比回退多这两轮。
        self.assertEqual(sc_main["turns"], sc_fb["turns"] + 2)
        self.assertIs(sc_fb["long_term"], False)
        self.assertIs(sc_main["long_term"], True)
        self.assertEqual(sc_fb["session_id"], "A")
        self.assertEqual(sc_fb["max_turns"], SESS.DEFAULT_MAX_TURNS)
        self.assertEqual(sc_fb["max_chars"], SESS.DEFAULT_MAX_CHARS)

        block_fb = _session_block(p_fb)
        block_main = _session_block(p_main)
        self.assertIn(block_fb, block_main,
                      "回退的旧短期段应仍是主回答短期段的子集")
        for block in (block_fb, block_main):
            self.assertIn(A_TURNS[0][1], block)
            self.assertIn(A_TURNS[1][1], block)
            self.assertNotIn("B-BETA", block)

    def test_followup_during_generation_uses_same_session_context(self):
        started = threading.Event()
        release = threading.Event()
        result = {}

        def gate(prompt):
            # 只拦住主 SSE 的当前用户输入；追问的 prompt 里没有 "[用户] SLOW-MAIN"。
            if "[用户] SLOW-MAIN 先做一段长分析" in prompt:
                started.set()
                release.wait(10)

        self.gate = gate

        def run_sse():
            try:
                result["out"] = self.post_sse(
                    {"text": "SLOW-MAIN 先做一段长分析", "session_id": "A"})
            except Exception as exc:  # pragma: no cover
                result["err"] = exc

        sse_thread = threading.Thread(target=run_sse, daemon=True)
        sse_thread.start()
        try:
            self.assertTrue(started.wait(8), "主 SSE 没有进入生成中状态")

            t0 = time.perf_counter()
            st, follow = self.post_json(
                "/api/chat", {"text": "追问：上一条继续", "session_id": "A",
                              "remember": False})
            elapsed = time.perf_counter() - t0
            self.assertEqual(st, 200)
            self.assertLess(elapsed, 3.0, "生成中追问被主 SSE 阻塞了（不再是连续对话）")
            self.assertIn("test-mock", follow["response"])

            p_follow = self.prompts_matching("追问：上一条继续")[-1]
            block = _session_block(p_follow)
            self.assertIn(A_TURNS[0][1], block, "追问应能看见本会话更早的轮次")
            self.assertIn(A_TURNS[1][1], block)
            self.assertIn("SLOW-MAIN 先做一段长分析", block,
                          "追问应能看见主 SSE 已落库的当前轮（user 侧）")
            self.assertNotIn("B-BETA", block)
            self.assertNotIn("[用户] SLOW-MAIN", p_follow,
                             "追问的当前输入不是主 SSE 那句，不能混用")
            sc = follow["trace"]["session_context"]
            self.assertTrue(sc["valid"])
            self.assertEqual(sc["session_id"], "A")
            self.assertEqual(sc["max_turns"], SESS.DEFAULT_MAX_TURNS)
            self.assertIs(sc["long_term"], False)
        finally:
            release.set()
            sse_thread.join(timeout=15)
        self.assertFalse(sse_thread.is_alive(), "主 SSE 没有在释放后结束")
        self.assertNotIn("err", result)
        trace_main = self.sse_trace(result["out"][1])
        self.assertTrue(trace_main["session_context"]["valid"])
        self.assertEqual(trace_main["session_context"]["session_id"], "A")

    def test_no_session_old_client_payload_compat(self):
        # 旧客户端：{text} 或 {text, remember}，没有 session 字段。
        st, out = self.post_json("/api/chat", {"text": "你好"})
        self.assertEqual(st, 200)
        self.assertIn("response", out)
        self.assertIn("trace", out)
        sc = out["trace"]["session_context"]
        self.assertFalse(sc["valid"])
        self.assertEqual(sc["reason"], "no_session")
        self.assertEqual(sc["turns"], 0)
        self.assertEqual(sc["max_turns"], SESS.DEFAULT_MAX_TURNS)
        self.assertNotIn(SESS.SESSION_BLOCK_HEADER,
                         self.prompts_matching("你好")[-1])

        self.calls.clear()
        st, events = self.post_sse({"text": "你好", "remember": False})
        self.assertEqual(st, 200)
        names = [n for (n, _d) in events]
        self.assertIn("delta", names)
        self.assertIn("done", names)
        trace = self.sse_trace(events)
        self.assertFalse(trace["session_context"]["valid"])
        self.assertNotIn(SESS.SESSION_BLOCK_HEADER,
                         self.prompts_matching("你好")[-1])

    def test_invalid_session_does_not_cross_sessions(self):
        st, out = self.post_json(
            "/api/chat", {"text": QUESTION, "session_id": "bad id!!",
                          "remember": False})
        self.assertEqual(st, 200)
        sc = out["trace"]["session_context"]
        self.assertFalse(sc["valid"])
        self.assertEqual(sc["reason"], "invalid_session_id")
        prompt = self.prompts_matching(QUESTION)[-1]
        self.assertNotIn(SESS.SESSION_BLOCK_HEADER, prompt)
        self.assertNotIn("B-BETA", prompt, "非法 session 不得退化成“取最近的会话”")
        self.assertNotIn("A-ALPHA", prompt)

    def test_conversation_id_alias_is_accepted(self):
        st, out = self.post_json(
            "/api/chat", {"text": QUESTION, "conversation_id": "A",
                          "remember": False})
        self.assertEqual(st, 200)
        sc = out["trace"]["session_context"]
        self.assertTrue(sc["valid"])
        self.assertEqual(sc["session_id"], "A")
        block = _session_block(self.prompts_matching(QUESTION)[-1])
        self.assertIn(A_TURNS[0][1], block)
        self.assertNotIn("B-BETA", block)

    def test_approval_gate_still_blocks_before_orchestrator(self):
        st, out = self.post_json(
            "/api/chat", {"text": "删除这个文件", "session_id": "A"})
        self.assertEqual(st, 200)
        self.assertTrue(out["trace"].get("blocked"))
        self.assertTrue(out["trace"].get("requires_approval"))
        with self.lock:
            self.assertEqual(self.calls, [], "入口闸拦截的请求不得产生模型调用")

    def test_one_shared_construction_helper_for_all_web_paths(self):
        src = pathlib.Path(webapp.__file__).read_text(encoding="utf-8")
        self.assertEqual(src.count("_session_ctx_args(payload)"), 3,
                         "定义 + SSE + /api/chat 两处调用，三条路径共用同一构造参数")
        self.assertIn("payload=payload", src, "SSE 路径必须把请求体带进 _sse_chat")
        self.assertIn("SESS.DEFAULT_BUDGET", src, "预算必须显式传入，不许各路径自造")

    def test_frontend_posts_session_id_on_all_generation_paths(self):
        html = (pathlib.Path(__file__).resolve().parents[1] / "web" / "chat.html").read_text(
            encoding="utf-8")
        self.assertIn("body: JSON.stringify({ text, remember: false, session_id: s.id }), signal: ctl.signal", html)
        self.assertIn("body: JSON.stringify({ text: finalText, remember: false, model, session_id: gen.sessionId }),", html)
        self.assertIn("body: JSON.stringify({text, model: model || '', session_id: s.id}), signal: ctrl.signal", html)

    def test_ephemeral_overlay_is_session_scoped_and_not_persisted(self):
        webapp._SESSION_EPHEMERAL.clear()
        webapp._record_ephemeral_turn({"session_id": "A"}, "追问A", "回答A", profile="work")
        self.assertEqual([x["content"] for x in webapp._session_extra_turns("work", "A")],
                         ["追问A", "回答A"])
        self.assertEqual(webapp._session_extra_turns("work", "B"), [])
        # 只验证进程内 scope；真正的“不写持久的 episodes”由 SESS/编排测试覆盖。
        self.assertNotIn("追问A", webapp._session_extra_turns("work", "B"))

    def test_ephemeral_followup_visible_on_next_main_turn_same_session_only(self):
        webapp._SESSION_EPHEMERAL.clear()
        status, first = self.post_json("/api/chat", {
            "text": "A-EPHEMERAL 追问", "remember": False, "session_id": "A"})
        self.assertEqual(status, 200)
        self.assertTrue(first.get("response"))
        status, second = self.post_json("/api/chat", {
            "text": "下一轮", "session_id": "A"})
        self.assertEqual(status, 200)
        p_main = self.prompts_matching("A-EPHEMERAL 追问")[-1]
        block = _session_block(p_main)
        self.assertEqual(block.count("A-EPHEMERAL 追问"), 1,
                         "当前/回退消息不能在短期段重复")
        self.assertNotIn("下一轮", block,
                         "当前消息不能在短期段重入")
        # B 会话不得看到 A 的 overlay。
        before = len(self.calls)
        status, _ = self.post_json("/api/chat", {
            "text": "B 下一轮", "session_id": "B"})
        self.assertEqual(status, 200)
        self.assertFalse(any("A-EPHEMERAL" in p for p in self.calls[before:]),
                         "overlay 不得跨会话")

    def test_overlay_binds_profile_and_session_and_evicts(self):
        webapp._SESSION_EPHEMERAL.clear()
        webapp._record_ephemeral_turn({"session_id": "S"}, "W", "w", profile="work")
        webapp._record_ephemeral_turn({"session_id": "S"}, "P", "p", profile="side")
        self.assertEqual([x["content"] for x in webapp._session_extra_turns("work", "S")],
                         ["W", "w"])
        self.assertEqual([x["content"] for x in webapp._session_extra_turns("side", "S")],
                         ["P", "p"])
        webapp._record_ephemeral_turn({"session_id": "S"}, "bad", "bad", profile=None)
        webapp._record_ephemeral_turn({"session_id": "bad id!"}, "bad", "bad", profile="work")
        self.assertEqual(webapp._session_extra_turns(None, "S"), [])
        self.assertEqual(webapp._session_extra_turns("work", "bad id!"), [])
        # 全局会话数 FIFO 淘汰；总字符上限裁最旧轮次。
        old_sessions = webapp.SHORT_MAX_SESSIONS
        old_chars = webapp.SHORT_MAX_TOTAL_CHARS
        try:
            webapp.SHORT_MAX_SESSIONS = 1
            webapp._SESSION_EPHEMERAL.clear()
            webapp._record_ephemeral_turn({"session_id": "A"}, "A", "a", profile="work")
            webapp._record_ephemeral_turn({"session_id": "B"}, "B", "b", profile="work")
            self.assertEqual(webapp._session_extra_turns("work", "A"), [])
            self.assertEqual(len(webapp._session_extra_turns("work", "B")), 2)
            webapp.SHORT_MAX_SESSIONS = old_sessions
            webapp.SHORT_MAX_TOTAL_CHARS = 3
            webapp._SESSION_EPHEMERAL.clear()
            webapp._record_ephemeral_turn({"session_id": "C"}, "12345", "67890", profile="work")
            rows = webapp._session_extra_turns("work", "C")
            self.assertLessEqual(sum(len(x["content"]) for x in rows), 3)
        finally:
            webapp.SHORT_MAX_SESSIONS = old_sessions
            webapp.SHORT_MAX_TOTAL_CHARS = old_chars

    def test_short_term_order_follows_episode_chronology(self):
        webapp._SESSION_EPHEMERAL.clear()
        # 逆序：Q2 先落 episodes，Q1 后发生且不落库；下一轮 Q3 必须看到 Q2 在 Q1 前。
        self.post_sse({"text": "Q2 normal", "session_id": "A"})
        self.post_json("/api/chat", {"text": "Q1 fallback", "remember": False,
                                     "session_id": "A"})
        self.post_json("/api/chat", {"text": "Q3 next", "session_id": "A"})
        p_reverse = self.prompts_matching("Q3 next")[-1]
        b_reverse = _session_block(p_reverse)
        self.assertLess(b_reverse.index("Q2 normal"), b_reverse.index("Q1 fallback"),
                        "Q2 已落库轮次必须排在晚发生的 Q1 前")
        self.assertNotIn("Q3 next", b_reverse, "当前轮不得重入短期段")
        # 正序：Q1 先发生、Q2 后落库，短期段仍按 Q1→Q2。
        self.post_json("/api/chat", {"text": "Q1 early", "remember": False,
                                     "session_id": "B"})
        self.post_sse({"text": "Q2 later", "session_id": "B"})
        self.post_json("/api/chat", {"text": "Q3 b", "session_id": "B"})
        p_forward = self.prompts_matching("Q3 b")[-1]
        b_forward = _session_block(p_forward)
        self.assertLess(b_forward.index("Q1 early"), b_forward.index("Q2 later"))
        self.assertNotIn("Q3 b", b_forward)

    def test_same_text_history_survives_unpersisted_current_turn(self):
        webapp._SESSION_EPHEMERAL.clear()
        # C 已有仅一条历史 user=repeat；remember:false 的当前请求也问 repeat（无 episode id）。
        self.post_json("/api/chat", {"text": "repeat", "remember": False,
                                     "session_id": "C"})
        p = self.prompts_matching("repeat")[-1]
        block = _session_block(p)
        self.assertIn("repeat", block, "未落库当前轮不得删掉同文历史")
        # 当前输入仍应在 [用户] 里出现；短期段里的历史不能被当前同文顶掉。
        tail = p[p.rindex("[用户]"):]
        self.assertIn("repeat", tail)
        # 已落库当前消息只排除当前 ID，较早同文历史仍保留。
        self.post_json("/api/chat", {"text": "repeat", "session_id": "D"})
        self.post_json("/api/chat", {"text": "repeat", "session_id": "D"})
        p2 = self.prompts_matching("repeat")[-1]
        block2 = _session_block(p2)
        self.assertEqual(block2.count("- 用户：repeat"), 1,
                         "已落库当前同文只排除当前 ID，较早同文仍保留")
        self.assertIn("repeat", p2[p2.rindex("[用户]"):])

    def test_receive_order_not_completion_order_for_concurrent_ephemeral(self):
        webapp._SESSION_EPHEMERAL.clear()
        entered = threading.Event()
        release = threading.Event()

        def gate(prompt):
            if "FIRST_MARK" in prompt:
                entered.set()
                if not release.wait(10):
                    raise TimeoutError("first request not released")

        self.gate = gate
        result = {}

        def first():
            try:
                result["first"] = self.post_json(
                    "/api/chat", {"text": "FIRST_MARK", "remember": False,
                                  "session_id": "R"})
            except Exception as exc:  # pragma: no cover
                result["first_error"] = exc

        t = threading.Thread(target=first, name="first", daemon=True)
        t.start()
        self.assertTrue(entered.wait(8), "first request must reach model")
        st2, second = self.post_json("/api/chat", {
            "text": "SECOND_MARK", "remember": False, "session_id": "R"})
        self.assertEqual(st2, 200)
        release.set()
        t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual(result.get("first", (None,))[0], 200)
        self.assertIn("[test-mock]", second.get("response", ""))
        self.post_json("/api/chat", {"text": "THIRD_MARK", "session_id": "R"})
        p3 = self.prompts_matching("THIRD_MARK")[-1]
        block = _session_block(p3)
        self.assertLess(block.index("FIRST_MARK"), block.index("SECOND_MARK"),
                        "先发后完必须按请求接收顺序，不按回包完成顺序")
        self.assertNotIn("THIRD_MARK", block)

    def test_ordinary_then_ephemeral_concurrent_order(self):
        webapp._SESSION_EPHEMERAL.clear()
        entered = threading.Event(); release = threading.Event()
        def gate(prompt):
            if "ORD_FIRST" in prompt:
                entered.set()
                if not release.wait(10):
                    raise TimeoutError("ordinary first not released")
        self.gate = gate
        result = {}
        def ordinary():
            try:
                result["ordinary"] = self.post_json(
                    "/api/chat", {"text": "ORD_FIRST", "session_id": "O"})
            except Exception as exc:  # pragma: no cover
                result["ordinary_error"] = exc
        t = threading.Thread(target=ordinary, name="ordinary", daemon=True)
        t.start()
        self.assertTrue(entered.wait(8), "ordinary request must reach model")
        second_started = threading.Event()
        def fallback():
            second_started.set()
            result["second"] = self.post_json(
                "/api/chat", {"text": "EPH_SECOND", "remember": False,
                              "session_id": "O"})
        ft = threading.Thread(target=fallback, name="fallback", daemon=True)
        ft.start()
        self.assertTrue(second_started.wait(5))
        release.set()
        t.join(10); ft.join(10)
        self.assertFalse(t.is_alive() or ft.is_alive())
        self.assertEqual(result.get("ordinary", (None,))[0], 200)
        self.assertEqual(result.get("second", (None,))[0], 200)
        self.post_json("/api/chat", {"text": "AFTER", "session_id": "O"})
        p3 = self.prompts_matching("AFTER")[-1]
        block = _session_block(p3)
        self.assertLess(block.index("ORD_FIRST"), block.index("EPH_SECOND"),
                        "普通轮先受理，必须排在后来回退的短期段前")
        self.assertNotIn("AFTER", block)

    def test_capacity_evicts_oldest_turn_when_first_completes_last(self):
        webapp._SESSION_EPHEMERAL.clear()
        res = [webapp._reserve_short_turn({"session_id": "CAP"}, "work")
               for _ in range(11)]
        # 1 最後回包，2..11 先完成
        for n in range(2, 12):
            r = res[n - 1]
            webapp._record_ephemeral_turn({"session_id": "CAP"}, "T%d" % n,
                                          "A%d" % n, profile="work", reservation=r)
        webapp._record_ephemeral_turn({"session_id": "CAP"}, "T1", "A1",
                                      profile="work", reservation=res[0])
        rows = webapp._session_extra_turns("work", "CAP")
        seqs = sorted({int(x["seq"]) for x in rows})
        self.assertEqual(seqs, list(range(2, 12)),
                         "容量应先按发送序归并再淘汰最早完整轮次")
        self.assertNotIn("T1", [x["content"] for x in rows])

    def test_active_lock_not_evicted_by_other_sessions(self):
        webapp._SESSION_RW.clear()
        lock_a = webapp._session_rw("work", "A")
        lock_a.write_acquire()
        try:
            for i in range(33):
                other = webapp._session_rw("work", "S%02d" % i)
                other.unpin()  # 其它会话查找后不使用，允许淘汰
            same = webapp._session_rw("work", "A")
            self.assertIs(same, lock_a, "使用中的锁不能被淘汰/替换")
            same.unpin()
            self.assertFalse(lock_a.idle())
        finally:
            lock_a.write_release()
            lock_a.unpin()
        self.assertTrue(lock_a.idle())

    def test_lock_released_when_model_raises(self):
        webapp._SESSION_RW.clear()
        with mock.patch.object(webapp.orch, "handle",
                               side_effect=RuntimeError("model boom")):
            st, _ = self.post_json("/api/chat", {"text": "boom", "session_id": "E"})
        self.assertGreaterEqual(st, 400)
        lock = webapp._session_rw("work", "E")
        lock.unpin()
        self.assertTrue(lock.idle(), "拿锁后异常也必须释放")

    def test_late_completion_after_session_eviction_is_ignored(self):
        webapp._SESSION_EPHEMERAL.clear()
        old = webapp._reserve_short_turn({"session_id": "EV"}, "work")
        webapp._record_ephemeral_turn({"session_id": "EV"}, "OLD", "OLD_A",
                                      profile="work", reservation=old)
        # 造 32+ 个其它会话，把 EV 淘汰。
        for i in range(34):
            r = webapp._reserve_short_turn({"session_id": "X%02d" % i}, "work")
            webapp._record_ephemeral_turn({"session_id": "X%02d" % i}, "X", "Y",
                                          profile="work", reservation=r)
        new = webapp._reserve_short_turn({"session_id": "EV"}, "work")
        webapp._record_ephemeral_turn({"session_id": "EV"}, "OLD", "OLD_A",
                                      profile="work", reservation=old)  # 迟到
        webapp._record_ephemeral_turn({"session_id": "EV"}, "NEW", "NEW_A",
                                      profile="work", reservation=new)
        rows = webapp._session_extra_turns("work", "EV")
        self.assertEqual([x["content"] for x in rows], ["NEW", "NEW_A"],
                         "淘汰后迟到回包不得写入新一轮")

    def test_session_metadata_tables_are_bounded_and_stale_ignored(self):
        webapp._SESSION_EPHEMERAL.clear()
        webapp._SESSION_EPHEMERAL_SEQ.clear()
        webapp._SESSION_EPHEMERAL_EPOCH.clear()
        old = webapp._reserve_short_turn({"session_id": "OLD"}, "work")
        for i in range(1000):
            webapp._reserve_short_turn({"session_id": "S%04d" % i}, "work")
        self.assertLessEqual(len(webapp._SESSION_EPHEMERAL_SEQ), 32)
        self.assertLessEqual(len(webapp._SESSION_EPHEMERAL_EPOCH), 32,
                             "淘汰代号不得无界保留")
        new = webapp._reserve_short_turn({"session_id": "OLD"}, "work")
        webapp._record_ephemeral_turn({"session_id": "OLD"}, "OLD", "OLD_A",
                                      profile="work", reservation=old)
        webapp._record_ephemeral_turn({"session_id": "OLD"}, "NEW", "NEW_A",
                                      profile="work", reservation=new)
        self.assertEqual([x["content"] for x in webapp._session_extra_turns("work", "OLD")],
                         ["NEW", "NEW_A"])

    def _find_reminder_thread(self):
        for _ in range(200):
            for t in threading.enumerate():
                if t.name == "pai-reminders":
                    return t
        return None

    def test_webapp_stop_joins_reminder_thread(self):
        reminder = self._find_reminder_thread()
        self.assertIsNotNone(reminder, "webapp.start 必须启动 pai-reminders")
        self.assertTrue(reminder.is_alive())
        webapp.stop(self.httpd, self.thread)
        self.assertFalse(reminder.is_alive(), "webapp.stop 后提醒线程必须已结束")
        webapp.stop(self.httpd, self.thread)  # 重复 stop 安全

    def test_webapp_restart_does_not_leave_old_reminder_thread(self):
        old = self.httpd.reminder.thread
        webapp.stop(self.httpd, self.thread)
        self.assertFalse(old.is_alive())
        # 在同一测试进程内再启动一次；必须得到新线程，旧线程不复活
        self.httpd, self.thread = webapp.start(
            port=0, db_path=str(pathlib.Path(self.tmp) / "memory.db"), quiet=True)
        new = self._find_reminder_thread()
        self.assertIsNotNone(new)
        self.assertIsNot(new, old)
        self.assertTrue(new.is_alive())
        webapp.stop(self.httpd, self.thread)
        self.assertFalse(new.is_alive())

    def test_raw_httpd_shutdown_joins_reminder(self):
        reminder = self.httpd.reminder.thread
        # 模拟 tests/test_continuity_recall_equivalence.py 的原始 teardown
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.assertFalse(reminder.is_alive(),
                         "直接 shutdown/server_close 也必须清理提醒线程")
        # 已停的线程不得再碰下一个临时库
        next_db = pathlib.Path(self.tmp) / "next_tasks.db"
        original_db = webapp.UNI.DB
        with mock.patch.object(webapp.UNI, "DB", next_db):
            self.assertFalse(next_db.exists(), "提醒线程已退出后不得再建新任务库")
        self.assertIs(webapp.UNI.DB, original_db, "测试结束后必须恢复任务库路径")

    def test_start_failure_rolls_back_listener_and_reminder(self):
        holder = {}
        base = webapp._LifecycleHTTPServer
        class RecordingServer(base):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                holder["server"] = self
        with mock.patch.object(webapp, "_LifecycleHTTPServer", RecordingServer), \
             mock.patch.object(webapp._ReminderRuntime, "start",
                               side_effect=RuntimeError("inject-start")):
            with self.assertRaisesRegex(RuntimeError, "inject-start"):
                webapp.start(port=0, db_path=str(pathlib.Path(self.tmp) / "fail.db"),
                             quiet=True)
        server = holder["server"]
        self.assertFalse(server.reminder.thread.is_alive(),
                         "啟動失敗不得留下提醒線程")
        # listener socket 必須已關閉；同 port 可再 bind
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            probe.bind(("127.0.0.1", server.server_address[1]))
        finally:
            probe.close()

    def test_reminder_stop_timeout_observable_and_retry(self):
        entered = threading.Event()
        release = threading.Event()
        class FakeMem:
            def __init__(self):
                self.released = threading.Event()
            def release_thread(self):
                self.released.set()
        mem = FakeMem()
        def fake_loop(mem_obj, stop=None):
            entered.set()
            release.wait(5)
        with mock.patch.object(webapp.UNI, "run_reminder_loop", side_effect=fake_loop):
            rt = webapp._ReminderRuntime(mem)
            rt.start()
            self.assertTrue(entered.wait(5))
            with self.assertRaises(RuntimeError):
                rt.stop_and_join(timeout=0.05)
            self.assertFalse(mem.released.is_set(),
                             "超時未停妥不得提前關 Memory")
            release.set()
            rt.stop_and_join(timeout=2)
        self.assertTrue(mem.released.is_set(), "卡點解除後可正常收尾")

    def test_start_timeout_releases_listener_and_cancels_late_init(self):
        a_mem = webapp.mem
        a_orch = webapp.orch
        a_httpd = self.httpd
        entered = threading.Event()
        release = threading.Event()
        closed = threading.Event()
        holder = {}
        base_mem = webapp.Memory
        class BlockingMemory(base_mem):
            def __init__(self, *a, **k):
                entered.set()
                if not release.wait(5):
                    raise TimeoutError("blocking memory not released")
                super().__init__(*a, **k)
            def close(self):
                try:
                    super().close()
                finally:
                    closed.set()
        base_srv = webapp._LifecycleHTTPServer
        class RecordingServer(base_srv):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                holder["server"] = self
        with mock.patch.object(webapp, "Memory", BlockingMemory), \
             mock.patch.object(webapp, "_LifecycleHTTPServer", RecordingServer):
            with self.assertRaisesRegex(RuntimeError, "启动超时"):
                webapp.start(port=0, db_path=str(pathlib.Path(self.tmp) / "timeout.db"),
                             quiet=True, ready_timeout=0.15)
        self.assertTrue(entered.wait(5))
        server = holder["server"]
        # 超时瞬间 listener 必须已释放（同 port 可重新 bind）
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            probe.bind(("127.0.0.1", server.server_address[1]))
        finally:
            probe.close()
        self.assertIsNone(server.reminder, "超时后不得启动提醒线程")
        release.set()
        self.assertTrue(closed.wait(5), "迟到初始化必须归还本次 Memory")
        self.assertIs(webapp.mem, a_mem, "B 超时不得覆盖 A 的 Memory")
        self.assertIs(webapp.orch, a_orch, "B 超时不得覆盖 A 的 Orchestrator")
        code = urllib.request.urlopen(
            "http://127.0.0.1:%d/api/state" % a_httpd.server_address[1], timeout=5).getcode()
        self.assertEqual(code, 200, "A 原 HTTP 路径必须仍可响应")
        self.assertFalse(any(t.name == "pai-reminders" for t in threading.enumerate()
                             if t is not getattr(a_httpd.reminder, "thread", None)),
                         "迟到线程不得启动提醒")

    def test_shutdown_timeout_closes_listener_and_defers_core(self):
        # 停掉本测试 setUp 的正常提醒线程，换成 Event 卡住的替身
        old = self.httpd.reminder
        old.stop_and_join(5)
        entered = threading.Event(); release = threading.Event()
        self.addCleanup(release.set)
        class FakeMem:
            def release_thread(self): pass
        def fake_loop(mem_obj, stop=None):
            entered.set()
            release.wait(5)
        with mock.patch.object(webapp.UNI, "run_reminder_loop", side_effect=fake_loop):
            rt = webapp._ReminderRuntime(FakeMem())
            self.httpd.attach_reminder(rt)
            rt.start()
            self.assertTrue(entered.wait(5))
            t0 = time.monotonic()
            with self.assertRaises(RuntimeError):
                self.httpd.shutdown(timeout=0.05)
            self.assertLess(time.monotonic() - t0, 2, "不得无限等待卡点")
        # 超时必须已撤 listener / 不再接新请求
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.settimeout(1)
        try:
            rc = probe.connect_ex(("127.0.0.1", self.port))
        finally:
            probe.close()
        self.assertNotEqual(rc, 0, "超时后端口必须已释放")
        self.assertTrue(rt.thread.is_alive(), "替身提醒线程应仍未退出")
        self.assertFalse(webapp.mem._closed, "不得提前关闭仍在用的 Memory")
        # 解除替身卡点后，线程最终退出，延迟 core 清理完成
        release.set(); rt.thread.join(5)
        self.assertFalse(rt.thread.is_alive())
        self.assertTrue(webapp.mem._closed, "替身退出后应完成延迟 core 清理")
        # 第二次清理不重复等同一卡点（已停，正常返回）
        self.httpd.shutdown(timeout=0.05)

    def test_timeout_wait_stops_accepting_before_reminder_exits(self):
        old = self.httpd.reminder
        old.stop_and_join(5)
        entered = threading.Event(); release = threading.Event()
        class FakeMem:
            def release_thread(self): pass
        def fake_loop(mem_obj, stop=None):
            entered.set(); release.wait(5)
        with mock.patch.object(webapp.UNI, "run_reminder_loop", side_effect=fake_loop):
            rt = webapp._ReminderRuntime(FakeMem())
            self.httpd.attach_reminder(rt)
            rt.start(); self.assertTrue(entered.wait(5))
            waiting = threading.Event()
            orig = rt.stop_and_join
            def blocked_join(timeout=30):
                waiting.set()
                return orig(5)
            rt.stop_and_join = blocked_join
            errors = []
            def stopper():
                try:
                    self.httpd.shutdown(timeout=5)
                except Exception as exc:
                    errors.append(repr(exc))
            t = threading.Thread(target=stopper, daemon=True)
            t.start()
            self.assertTrue(waiting.wait(2), "必须进入提醒等待")
            probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            probe.settimeout(1)
            try:
                rc = probe.connect_ex(("127.0.0.1", self.port))
            finally:
                probe.close()
            self.assertNotEqual(rc, 0, "等待提醒时不得再接受新请求")
            release.set(); t.join(5)
            self.assertFalse(t.is_alive())
            self.assertEqual(errors, [])

    def test_deferred_core_handshake_both_orders_closes_once(self):
        class Res:
            closes = 0
            def close(self):
                self.closes += 1
        srv = webapp._LifecycleHTTPServer.__new__(webapp._LifecycleHTTPServer)
        srv._deferred_lock = threading.Lock()
        srv._deferred_core = None
        srv._core_closed = False
        srv._reminder_exited = False
        r1 = Res()
        srv.close_deferred_core()          # 退出先
        srv.defer_core((r1, None, None))   # 登记后
        self.assertEqual(r1.closes, 1, "退出先也必须关闭一次")
        srv.defer_core((r1, None, None))
        srv.close_deferred_core()
        self.assertEqual(r1.closes, 1, "只能关闭一次")
        srv2 = webapp._LifecycleHTTPServer.__new__(webapp._LifecycleHTTPServer)
        srv2._deferred_lock = threading.Lock()
        srv2._deferred_core = None
        srv2._core_closed = False
        srv2._reminder_exited = False
        r2 = Res()
        srv2.defer_core((r2, None, None))  # 登记先
        self.assertEqual(r2.closes, 0)
        srv2.close_deferred_core()
        self.assertEqual(r2.closes, 1)
        srv2.defer_core((r2, None, None))
        srv2.close_deferred_core()
        self.assertEqual(r2.closes, 1, "只能关闭一次")

class SqliteOwnerCleanupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.httpd = None

    def tearDown(self):
        if self.httpd is not None:
            try:
                webapp.stop(self.httpd, getattr(self.httpd, "_test_thread", None))
            except Exception:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _start_capture(self):
        records = []
        orig = webapp.Memory._open_conn
        def wrapped(mem_self, *a, **k):
            conn = orig(mem_self, *a, **k)
            records.append((threading.current_thread().name, conn))
            return conn
        with mock.patch.object(webapp.Memory, "_open_conn", wrapped):
            httpd, thread = webapp.start(
                port=0, db_path=str(pathlib.Path(self.tmp) / "owner.db"),
                quiet=True)
        self.httpd = httpd
        httpd._test_thread = thread
        server_conns = [c for n, c in records if n == "pai-webapp"]
        self.assertTrue(server_conns, "必须抓到服务线程创建的 SQLite 连接")
        return httpd, thread, records, server_conns[0]

    def _assert_closed(self, conn):
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
        self.assertNotIn(conn, webapp.mem._conns,
                         "关闭后所有者登记必须移除")

    def test_normal_stop_closes_server_thread_connection(self):
        httpd, thread, _records, server_conn = self._start_capture()
        webapp.stop(httpd, thread)
        self._assert_closed(server_conn)

    def test_timeout_then_release_closes_owner_and_reminder_connections(self):
        httpd, thread, records, server_conn = self._start_capture()
        old = httpd.reminder
        old.stop_and_join(5)
        entered = threading.Event(); release = threading.Event()
        self.addCleanup(release.set)
        def fake_loop(mem_obj, stop=None):
            mem_obj.conn.execute("SELECT 1").fetchone()
            entered.set()
            release.wait(5)
        rrec = []
        orig = webapp.Memory._open_conn
        def wrapped(mem_self, *a, **k):
            conn = orig(mem_self, *a, **k)
            rrec.append((threading.current_thread().name, conn))
            return conn
        with mock.patch.object(webapp.UNI, "run_reminder_loop", side_effect=fake_loop), \
             mock.patch.object(webapp.Memory, "_open_conn", wrapped):
            rt = webapp._ReminderRuntime(webapp.mem)
            httpd.attach_reminder(rt)
            rt.start()
            self.assertTrue(entered.wait(5))
            with self.assertRaises(RuntimeError):
                httpd.shutdown(timeout=0.05)
            thread.join(5)
            self.assertFalse(thread.is_alive(), "服务线程应退出")
        self._assert_closed(server_conn)
        self.assertTrue(rt.thread.is_alive())
        reminder_conns = [c for n, c in rrec if n == "pai-reminders"]
        self.assertTrue(reminder_conns)
        reminder_conn = reminder_conns[-1]
        release.set(); rt.thread.join(5)
        self.assertFalse(rt.thread.is_alive())
        self._assert_closed(reminder_conn)
        # 重复清理不二次关同一连接、也不卡在同一等待
        httpd.server_close(timeout=0.05)
        self._assert_closed(server_conn)


if __name__ == "__main__":
    unittest.main(verbosity=2)
