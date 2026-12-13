# -*- coding: utf-8 -*-
"""批次 item 4：两条"语义不变"优化的等价证明与计数证据。

A) 连续性（pai/continuity.py + webapp 的 /api/continuity）
   旧写法先 CT.all_threads(profile)，随后 CT.due(profile) 又把 continuity.json
   读/parse 一遍——同一个响应 2 次读盘 / 2 次 JSON.parse。due(profile, threads=...)
   接收同一份已经读好的列表后只读一次；本文件钉住：
     · due(threads=all_threads(profile)) 与 due(profile) 输出完全相同（含顺序）；
     · /api/continuity 响应字节与"旧写法参考实现"逐字节相同；
     · 一次请求只读一次文件（旧写法 2 次），且 due 拿到的是同一份列表对象；
     · 文件坏掉时外部行为不变：threads=[]、due=[]、HTTP 200、不抛。

B) 召回（pai/memory.py）
   Memory.recall() 旧写法对每条候选重复 set(_tokens(query))、重扫 8 个别名组。
   现在查询侧一次算好，经【可选关键字参数】传给 _score()。本文件钉住：
     · recall() 与"逐条调用 _score（不传预计算参数）"的参考实现完全一致
       （候选集合、分数、排序、截断、老记忆可见性、整句短语、单字、别名兜底）；
     · 与改动前逐行冻结的旧算法也完全一致（独立参考，不只信 _score 自己）；
     · _score 省略预计算参数时，18 个代表性输入的分数与改动前快照逐位相同
       （workspace.score_of 就是直接这样调 _score 的）；
     · 2.5k facts + 10k episodes 上用 unittest.mock 包住 _tokens/_alias_* 统计
       before/after——生产代码里没有任何计数器。

MEASURED（本机 2026-12-11 实测，Python 3.13.5，固定 now=2026-10-20T12:00:00；
数据即 InstrumentedCountsTest 的 12,500 条候选。测试只断言计数，不断言耗时）：
   查询 "爷爷挨饿"：
     _tokens(query) 调用       12,501 → 1        （总 _tokens 25,001 → 12,501）
     别名组循环扫描             99,880 → 24,978   （每条 8 组 → 每条 2 组）
     一次 recall 墙钟           约 401ms → 271ms（两个进程各测一次，仅参考）
   查询 "GPT 4o"（0 命中，查询侧无别名词）：
     别名组循环扫描            100,000 → 8
   两个查询的新旧输出（ids、分数、顺序、截断）完全一致。

运行：
   python -m unittest tests.test_continuity_recall_equivalence -v
"""
from __future__ import annotations

import datetime
import inspect
import json
import os
import pathlib
import shutil
import sys
import tempfile
import unittest
import urllib.request
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from pai import continuity as CT  # noqa: E402
from pai import memory as M2  # noqa: E402
from pai.memory import Memory  # noqa: E402


# ---------------------------------------------------------------------------
# 公共固定数据
# ---------------------------------------------------------------------------

FIXED_NOW = "2026-10-20T12:00:00"


def _continuity_items():
    """固定续线数据：到点/未来/无 due/坏 due/已关闭/别的 profile 都覆盖。"""
    past = "2000-01-01T00:00:00+08:00"
    naive_past = "2000-01-02T00:00:00"          # 无 tz：旧实现按本地时区解释
    future = "2999-01-01T00:00:00+08:00"
    rows = [
        ("overdue-1", "work", "open", past, "2026-12-01T00:00:00+08:00"),
        ("overdue-2", "work", "open", naive_past, "2026-12-02T00:00:00+08:00"),
        ("future-1", "work", "open", future, "2026-12-03T00:00:00+08:00"),
        ("no-due", "work", "open", "", "2026-12-04T00:00:00+08:00"),
        ("bad-due", "work", "open", "不是日期", "2026-12-05T00:00:00+08:00"),
        ("done-1", "work", "done", past, "2026-12-06T00:00:00+08:00"),
        ("side-1", "side", "open", past, "2026-12-07T00:00:00+08:00"),
    ]
    return [
        {"id": i, "profile": p, "status": s, "title": "线-" + i,
         "last_step": "上一步-" + i, "next_step": "下一步-" + i,
         "evidence": "证据-" + i, "due": due, "updated": updated,
         "created": updated}
        for i, p, s, due, updated in rows
    ]


def _write_continuity(path):
    path.write_text(json.dumps(_continuity_items(), ensure_ascii=False, indent=2),
                    encoding="utf-8")


def _old_due_reference(profile="work"):
    """改动前 due() 的逐行参考实现（自己再调一次 all_threads）。"""
    now = datetime.datetime.now().astimezone()
    out = []
    for x in CT.all_threads(profile):
        d = str(x.get("due") or "").strip()
        if not d:
            continue
        try:
            when = datetime.datetime.fromisoformat(d)
            if when.tzinfo is None:
                when = when.astimezone()
            if when <= now:
                out.append(x)
        except ValueError:
            pass
    return out


def _old_route_payload(profile="work"):
    """改动前 /api/continuity 的参考实现：threads 与 due 各自读一次文件。"""
    return {"threads": CT.all_threads(profile), "due": _old_due_reference(profile)}


def _route_bytes(payload):
    """与 Handler._send 相同的序列化方式（json.dumps ensure_ascii=False）。"""
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


# ---------------------------------------------------------------------------
# B 的参考实现
# ---------------------------------------------------------------------------

def _old_score(query, text, ts, now_dt, prior):
    """改动前 _score 的逐行冻结（独立参考 + before 计数用）。

    生产代码已不再走这条函数；它只用于证明"新 recall 输出的就是旧算法的输出"。
    """
    q_tokens = set(M2._tokens(query))
    if not q_tokens or not text:
        return 0.0
    if query.strip() and query.strip() in text:
        return round(1.0 * prior * M2._decay(ts, now_dt), 6)
    content_tokens = set(M2._tokens(text))
    hit = 0
    for t in q_tokens:
        if len(t) == 1:
            hit += 1 if t in text else 0
        elif t in content_tokens:
            hit += 1
        elif any(alt in content_tokens for alt in M2._ALIAS.get(t, ())):
            hit += 1
    if hit == 0 and M2._alias_hit(query, text):
        hit = 1
    cover = hit / len(q_tokens)
    if cover <= 0:
        return 0.0
    return round(cover * prior * M2._decay(ts, now_dt), 6)


def _recall_with(mem, scorer, query, k=5, now=None):
    """改动前 recall() 的逐行参考：候选/排序/截断不动，只换 _score 的调用方式。

    scorer 用 M2._score（不传预计算参数）= 任务要求的旧算法参考；
    换成 _old_score 则是"改动前源码冻结版"，两把尺子都量一遍。
    """
    q = (query or "").strip()
    if not M2._tokens(q):
        return []
    now_dt = M2._as_dt(now) or datetime.datetime.now()
    results = []
    for r in mem.conn.execute("SELECT * FROM episodes ORDER BY id DESC"):
        score = scorer(q, r["content"], r["ts"], now_dt, M2._TYPE_PRIOR["episode"])
        if score > 0:
            results.append({"item": {"type": "episode", **dict(r)}, "relevance": score})
    for r in mem.conn.execute("SELECT * FROM facts"):
        text = f'{r["subject"]} {r["predicate"]} {r["object"]}'
        score = scorer(q, text, r["ts"], now_dt, M2._TYPE_PRIOR["fact"])
        if score > 0:
            results.append({"item": {"type": "fact", **dict(r)}, "relevance": score})
    results.sort(key=lambda x: (-x["relevance"], x["item"]["id"]))
    return results[:k]


def _new_recall(mem, query, k=5, now=None):
    return mem.recall(query, k=k, now=now)


# ---------------------------------------------------------------------------
# A. due() 等价（不依赖 HTTP）
# ---------------------------------------------------------------------------

class DueEquivalenceTest(unittest.TestCase):
    def setUp(self):
        self._old_path = CT.PATH
        self.tmpdir = pathlib.Path(tempfile.mkdtemp())
        CT.PATH = self.tmpdir / "continuity.json"
        _write_continuity(CT.PATH)

    def tearDown(self):
        CT.PATH = self._old_path
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_signature_accepts_optional_threads(self):
        params = inspect.signature(CT.due).parameters
        self.assertIn("threads", params)
        self.assertIsNone(params["threads"].default)

    def test_due_with_threads_equals_due_default(self):
        threads = CT.all_threads("work")
        expected = CT.due("work")
        self.assertEqual(expected, CT.due("work", threads=threads))
        due_ids = [x["id"] for x in expected]
        self.assertEqual(["overdue-2", "overdue-1"], due_ids,
                         "到点线顺序必须跟随 all_threads 的 updated 倒序")

    def test_threads_positional_argument_works(self):
        threads = CT.all_threads("work")
        self.assertEqual(CT.due("work"), CT.due("work", threads))

    def test_due_does_not_read_when_threads_given(self):
        threads = CT.all_threads("work")
        expected = CT.due("work", threads=threads)
        with mock.patch.object(CT, "_read", side_effect=AssertionError("不该再读文件")):
            self.assertEqual(expected, CT.due("work", threads=threads))
            self.assertEqual([], CT.due("work", threads=[]))

    def test_due_default_still_reads_exactly_once(self):
        counts = {"n": 0}
        orig = CT._read

        def counted():
            counts["n"] += 1
            return orig()

        with mock.patch.object(CT, "_read", side_effect=counted):
            out = CT.due("work")
        self.assertEqual(1, counts["n"])
        self.assertEqual([x["id"] for x in _old_due_reference("work")],
                         [x["id"] for x in out])

    def test_old_call_pattern_two_reads_new_pattern_one(self):
        """直接量化 item A：旧调用形态 2 次读文件，新形态 1 次。"""
        counts = {"n": 0}
        orig = CT._read

        def counted():
            counts["n"] += 1
            return orig()

        with mock.patch.object(CT, "_read", side_effect=counted):
            old_due = CT.due("work")            # 内含 all_threads → 第 1 次
            CT.all_threads("work")              # 旧路由的另一半 → 第 2 次
        self.assertEqual(2, counts["n"])

        counts["n"] = 0
        with mock.patch.object(CT, "_read", side_effect=counted):
            threads = CT.all_threads("work")    # 第 1 次
            new_due = CT.due("work", threads=threads)   # 不再读
        self.assertEqual(1, counts["n"])
        self.assertEqual(old_due, new_due)

    def test_bad_due_values_are_skipped_like_before(self):
        due_ids = [x["id"] for x in CT.due("work")]
        self.assertNotIn("future-1", due_ids)
        self.assertNotIn("no-due", due_ids)
        self.assertNotIn("bad-due", due_ids)
        self.assertNotIn("done-1", due_ids, "已关闭的线不进 due")
        self.assertNotIn("side-1", due_ids, "别的 profile 不进 due")

    def test_read_error_behavior_unchanged(self):
        CT.PATH.write_text("{ 这不是合法 JSON", encoding="utf-8")
        self.assertEqual([], CT.all_threads("work"))
        self.assertEqual([], CT.due("work"))
        self.assertEqual([], CT.due("work", threads=CT.all_threads("work")))


# ---------------------------------------------------------------------------
# A. /api/continuity 路由：响应字节相同 + 只读一次
# ---------------------------------------------------------------------------

class ContinuityRouteTest(unittest.TestCase):
    def setUp(self):
        import webapp  # 局部导入：只有这一组测试需要起 HTTP 服务
        self.webapp = webapp
        self._old_path = CT.PATH
        self._old_profile = os.environ.get("PAI_PROFILE")
        os.environ["PAI_PROFILE"] = "work"
        self.tmpdir = pathlib.Path(tempfile.mkdtemp())
        CT.PATH = self.tmpdir / "continuity.json"
        _write_continuity(CT.PATH)
        # 后台 proactive 线程启动时会立刻调 CT.all_threads；测试里把它静音，
        # 否则会污染本用例的读盘计数/调用计数。
        self._pa_patch = mock.patch.object(webapp.PA, "run_background",
                                           lambda *a, **k: None)
        self._pa_patch.start()
        self.httpd, self.thread = webapp.start(
            port=0, db_path=str(self.tmpdir / "route.db"), quiet=True)
        self.port = self.httpd.server_address[1]

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self._pa_patch.stop()
        CT.PATH = self._old_path
        if self._old_profile is None:
            os.environ.pop("PAI_PROFILE", None)
        else:
            os.environ["PAI_PROFILE"] = self._old_profile
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self):
        req = urllib.request.Request(
            "http://127.0.0.1:%d/api/continuity" % self.port, method="GET")
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read()

    def test_response_bytes_identical_and_single_read(self):
        expected = _route_bytes(_old_route_payload("work"))
        seen = {"reads": 0, "all_threads": 0}
        orig_read = CT._read
        orig_all = CT.all_threads
        orig_due = CT.due

        def read():
            seen["reads"] += 1
            return orig_read()

        def all_threads(profile="work", include_done=False):
            seen["all_threads"] += 1
            seen["threads"] = orig_all(profile, include_done=include_done)
            return seen["threads"]

        def due(profile="work", threads=None):
            seen["due_threads"] = threads
            return orig_due(profile, threads=threads)

        with mock.patch.object(CT, "_read", side_effect=read), \
                mock.patch.object(CT, "all_threads", side_effect=all_threads), \
                mock.patch.object(CT, "due", side_effect=due):
            status, raw = self._get()

        self.assertEqual(200, status)
        self.assertEqual(expected, raw, "响应字节必须与旧写法逐字节相同")
        self.assertEqual(1, seen["reads"],
                         "continuity.json 一次请求只该读一次（旧写法 2 次）")
        self.assertEqual(1, seen["all_threads"], "threads 列表只该读一次")
        self.assertIs(seen["due_threads"], seen["threads"],
                      "due 必须复用同一份列表对象，而不是自己再读一遍")

    def test_read_error_response_still_identical(self):
        CT.PATH.write_text("{ 坏文件", encoding="utf-8")
        counts = {"n": 0}
        orig_read = CT._read

        def counted():
            counts["n"] += 1
            return orig_read()

        with mock.patch.object(CT, "_read", side_effect=counted):
            status, raw = self._get()
        self.assertEqual(200, status)
        self.assertEqual(_route_bytes({"threads": [], "due": []}), raw)
        self.assertEqual(1, counts["n"], "读失败也只该尝试读一次")


# ---------------------------------------------------------------------------
# B. _score 省略预计算参数时，公开行为与改动前快照一致
# ---------------------------------------------------------------------------

# 改动前用当前实现实测抓下来的基准（p1=prior 1.0，p09=prior 0.9）。
_SCORE_SNAPSHOT = [
    ("爷爷挨饿", "我爷爷1959年在挨饿", "2026-10-20T12:00:00", 0.666667, 0.6),
    ("挨饿", "他当年吃不饱", "2026-10-20T12:00:00", 1.0, 0.9),
    ("睡不着", "他最近失眠", "2026-10-20T12:00:00", 0.5, 0.45),
    ("爷爷", "我爷爷1959年在挨饿", "2026-10-20T12:00:00", 1.0, 0.9),
    ("GPT", "gpt-4o mini", "2026-10-20T12:00:00", 1.0, 0.9),
    ("茶", "他爱喝茶", "2021-01-01T00:00:00", 0.017897, 0.016108),
    ("阿明 床垫", "我叫阿明，做了十几年床垫", "2026-10-20T12:00:00", 1.0, 0.9),
    ("爷爷挨饿", "我爷爷1959年在挨饿，他总讲那段事", "2015-01-01T00:00:00",
     0.000186, 0.000167),
    ("爷爷 去世", "我爷爷生前总讲过去的事", "2026-10-20T12:00:00", 0.5, 0.45),
    ("床垫", "床褥很硬", "2026-10-20T12:00:00", 1.0, 0.9),
    ("无所谓", "今天天气不错", "2026-10-20T12:00:00", 0.0, 0.0),
    ("", "今天天气不错", "2026-10-20T12:00:00", 0.0, 0.0),
    ("爷爷", "", "2026-10-20T12:00:00", 0.0, 0.0),
    ("，。", "今天天气不错", "2026-10-20T12:00:00", 0.0, 0.0),
    (" 爷爷挨饿 ", "他说爷爷挨饿那年", "2026-10-20T12:00:00", 1.0, 0.9),
    ("爷爷", "爷爷的事", "2015-01-01T00:00:00", 0.000279, 0.000251),
    ("1959", "我爷爷1959年在挨饿", "2026-10-20T12:00:00", 1.0, 0.9),
    ("gpt 4o", "GPT 4o Mini 1959", "2026-10-20T12:00:00", 1.0, 0.9),
]


class ScoreDefaultPathTest(unittest.TestCase):
    """workspace.score_of 直接调 _score；省略预计算参数必须与改前逐位一致。"""

    def test_precompute_args_are_optional_keywords(self):
        params = inspect.signature(M2._score).parameters
        for name in ("q_tokens", "alias_groups"):
            self.assertIn(name, params)
            self.assertIsNone(params[name].default)
            self.assertEqual(inspect.Parameter.KEYWORD_ONLY, params[name].kind,
                             "%s 必须是可选关键字参数，位置参数契约不动" % name)

    def test_score_without_precomputed_args_matches_baseline(self):
        now_dt = M2._as_dt(FIXED_NOW)
        for query, text, ts, expected, expected09 in _SCORE_SNAPSHOT:
            self.assertEqual(expected, M2._score(query, text, ts, now_dt, 1.0),
                             "prior=1.0 分数变了：%r / %r" % (query, text))
            self.assertEqual(expected09, M2._score(query, text, ts, now_dt, 0.9),
                             "prior=0.9 分数变了：%r / %r" % (query, text))

    def test_precomputed_args_produce_identical_scores(self):
        now_dt = M2._as_dt(FIXED_NOW)
        for query, text, ts, _expected, _expected09 in _SCORE_SNAPSHOT:
            q_tokens = set(M2._tokens(query))
            alias_groups = M2._alias_groups_for(query)
            self.assertEqual(
                M2._score(query, text, ts, now_dt, 1.0),
                M2._score(query, text, ts, now_dt, 1.0,
                          q_tokens=q_tokens, alias_groups=alias_groups),
                "预计算路径与现算路径分数不一致：%r / %r" % (query, text))

    def test_workspace_score_of_keeps_using_unchanged_score(self):
        from pai import workspace as W
        item = {"kind": "episode", "id": 1, "text": "我爷爷1959年在挨饿",
                "ts": FIXED_NOW}
        score, reason = W.score_of(item, "爷爷挨饿", M2._as_dt(FIXED_NOW))
        self.assertEqual(0.666667, score)
        self.assertEqual("", reason)


# ---------------------------------------------------------------------------
# B. recall() 等价：小固定库逐条比对（旧参考 / 冻结旧算法 / 新实现）
# ---------------------------------------------------------------------------

_EPISODES = [
    ("2015-01-01T00:00:00", "我爷爷1959年在挨饿，他总讲那段事"),
    ("2019-05-01T00:00:00", "爷爷在2015年过世"),
    ("2026-10-20T12:00:00", "我叫阿明，做了十几年床垫"),
    ("2026-10-20T12:00:00", "今天天气不错"),
    ("2026-10-20T12:00:00", "GPT 4o Mini 参数是1959亿"),
    ("2020-01-01T00:00:00", "他爱喝茶，每天一杯"),
    ("2021-01-01T00:00:00", "爷爷 挨饿"),
    ("2022-01-01T00:00:00", "茶"),
    ("2023-01-01T00:00:00", "床褥很硬"),
    ("2026-10-20T12:00:00", "周报：完成审批链修复"),
    ("2026-10-20T12:00:00", "周报：完成审批链修复"),
    ("2016-01-01T00:00:00", "他最近失眠"),
]

_FACTS = [
    ("用户", "家族记忆", "爷爷1959年挨饿", "2015-01-01T00:00:00"),
    ("他", "近况", "最近失眠", "2026-10-20T12:00:00"),
    ("用户", "姓名", "阿明", "2026-10-20T12:00:00"),
    ("用户", "职业", "做了十几年床垫", "2026-10-20T12:00:00"),
    ("用户", "习惯", "每天喝茶", "2020-01-01T00:00:00"),
    ("机器", "型号", "GPT 4o Mini", "2026-10-20T12:00:00"),
    ("用户", "偏好", "茶", "2022-01-01T00:00:00"),
]

_EQUIV_QUERIES = (
    "爷爷挨饿", "挨饿 爷爷", "爷爷", "失眠", "睡不着", "睡不好",
    "床垫", "床褥", "阿明 床垫", "茶", "GPT 1959", "爷爷 挨饿",
    "爷爷 去世", "1949", "周报 审批", "无关话题", "，。", "   ",
    "1959", "gpt mini",
)

_EQUIV_KS = (1, 3, 5, 10, 100)


class RecallEquivalenceTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = pathlib.Path(tempfile.mkdtemp())
        self.m = Memory(str(self.tmpdir / "equiv.db"))
        for ts, content in _EPISODES:
            self.m.conn.execute(
                "INSERT INTO episodes(ts, role, content, session_id) VALUES(?,?,?,?)",
                (ts, "user", content, "s"))
        for subject, predicate, obj, ts in _FACTS:
            self.m.conn.execute(
                "INSERT INTO facts(subject, predicate, object, ts, confidence,"
                " source_episode_id) VALUES(?,?,?,?,?,?)",
                (subject, predicate, obj, ts, 1.0, None))
        self.m.conn.commit()

    def tearDown(self):
        self.m.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_recall_matches_both_old_references_exactly(self):
        for query in _EQUIV_QUERIES:
            for k in _EQUIV_KS:
                new = _new_recall(self.m, query, k=k, now=FIXED_NOW)
                ref = _recall_with(self.m, M2._score, query, k=k, now=FIXED_NOW)
                frozen = _recall_with(self.m, _old_score, query, k=k, now=FIXED_NOW)
                ctx = "query=%r k=%d" % (query, k)
                self.assertEqual(ref, new, "与 _score 旧参考实现不一致：" + ctx)
                self.assertEqual(frozen, new, "与冻结旧算法不一致：" + ctx)
                for row in new:
                    self.assertGreaterEqual(row["relevance"], 0.0)
                    self.assertLessEqual(row["relevance"], 1.0)

    def test_return_shape_unchanged(self):
        rows = _new_recall(self.m, "爷爷挨饿", k=5, now=FIXED_NOW)
        self.assertTrue(rows)
        for row in rows:
            self.assertIn("item", row)
            self.assertIn("relevance", row)
            self.assertIsInstance(row["relevance"], float)
            self.assertIn(row["item"]["type"], ("episode", "fact"))
        scores = [row["relevance"] for row in rows]
        self.assertEqual(sorted(scores, reverse=True), scores)
        self.assertLessEqual(len(rows), 5)

    def test_empty_query_returns_nothing_like_before(self):
        for query in ("", "   ", "，。！？"):
            self.assertEqual([], _new_recall(self.m, query, now=FIXED_NOW), query)

    def test_three_char_alias_fallback_all_directions(self):
        """睡不着/失眠/睡不好 与 挨饿/吃不饱/饿肚子 的整词兜底必须还在。"""
        for query in ("睡不着", "失眠", "睡不好"):
            rows = _new_recall(self.m, query, k=10, now=FIXED_NOW)
            self.assertTrue(rows, query)
            self.assertEqual(_recall_with(self.m, M2._score, query, k=10,
                                          now=FIXED_NOW), rows, query)
            self.assertEqual(_recall_with(self.m, _old_score, query, k=10,
                                          now=FIXED_NOW), rows, query)
        # 换一组词查同一批记忆：词面不同也必须命中（_alias_hit 兜底）。
        rows = _new_recall(self.m, "饿肚子", k=10, now=FIXED_NOW)
        self.assertTrue(rows)
        self.assertEqual(_recall_with(self.m, M2._score, "饿肚子", k=10,
                                      now=FIXED_NOW), rows)

    def test_whole_query_phrase_still_strongest_signal(self):
        """整句短语命中走 1.0 分支，分数必须仍等于 prior*decay。"""
        rows = _new_recall(self.m, "爷爷 挨饿", k=1, now=FIXED_NOW)
        self.assertTrue(rows)
        decay = M2._decay("2021-01-01T00:00:00", M2._as_dt(FIXED_NOW))
        self.assertEqual(round(1.0 * M2._TYPE_PRIOR["episode"] * decay, 6),
                         rows[0]["relevance"])
        self.assertEqual(_recall_with(self.m, M2._score, "爷爷 挨饿", k=1,
                                      now=FIXED_NOW), rows)

    def test_old_memory_is_still_recalled(self):
        """2015 年的老记忆必须还能被看见（候选集合没切窗口）。"""
        rows = _new_recall(self.m, "爷爷挨饿", k=100, now=FIXED_NOW)
        episode_ids = [r["item"]["id"] for r in rows if r["item"]["type"] == "episode"]
        self.assertIn(1, episode_ids, "最老的 episode 必须还在候选集合里")
        self.assertEqual(_recall_with(self.m, M2._score, "爷爷挨饿", k=100,
                                      now=FIXED_NOW), rows)
        self.assertEqual(_recall_with(self.m, _old_score, "爷爷挨饿", k=100,
                                      now=FIXED_NOW), rows)

    def test_ancient_memory_beyond_500_rows_still_recalled(self):
        """改动前 500 条扫描窗口已被 Stage 0 取消；这里再证一次没被本批改回来。"""
        m = Memory(str(self.tmpdir / "old.db"))
        try:
            cur = m.conn.execute(
                "INSERT INTO episodes(ts, role, content, session_id) VALUES(?,?,?,?)",
                ("2015-01-01T00:00:00", "user", "爷爷1959年挨饿", "ancient"))
            ancient = cur.lastrowid
            for i in range(505):
                m.conn.execute(
                    "INSERT INTO episodes(ts, role, content, session_id)"
                    " VALUES(?,?,?,?)",
                    (FIXED_NOW, "user", "无关内容%d" % i, "s"))
            m.conn.commit()
            rows = _new_recall(m, "爷爷挨饿", k=100, now=FIXED_NOW)
            episode_ids = [r["item"]["id"] for r in rows
                           if r["item"]["type"] == "episode"]
            self.assertIn(ancient, episode_ids, "500 条之后的老记忆也必须召回")
            self.assertEqual(_recall_with(m, M2._score, "爷爷挨饿", k=100,
                                          now=FIXED_NOW), rows)
            self.assertEqual(_recall_with(m, _old_score, "爷爷挨饿", k=100,
                                          now=FIXED_NOW), rows)
        finally:
            m.close()

    def test_no_now_path_matches_reference_ids(self):
        """不传 now 也要能跑（编排层没改）；时钟差只影响末位分数，顺序一致。"""
        new = _new_recall(self.m, "爷爷挨饿", k=10)
        ref = _recall_with(self.m, M2._score, "爷爷挨饿", k=10)
        self.assertEqual([(r["item"]["type"], r["item"]["id"]) for r in ref],
                         [(r["item"]["type"], r["item"]["id"]) for r in new])


# ---------------------------------------------------------------------------
# B. 2.5k facts + 10k episodes 的计数证据（mock 包装，生产代码无计数器）
# ---------------------------------------------------------------------------

class InstrumentedCountsTest(unittest.TestCase):
    N_EPISODES = 10000
    N_FACTS = 2500
    N_ITEMS = N_EPISODES + N_FACTS
    NOW = FIXED_NOW

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = pathlib.Path(tempfile.mkdtemp())
        cls.m = Memory(str(cls.tmpdir / "big.db"))
        episodes = [("2015-01-01T00:00:00", "user",
                     "我爷爷1959年在挨饿，这是最老的一条记录", "s")]
        for i in range(9):
            episodes.append(("2026-10-20T12:00:00", "user",
                             "我爷爷1959年在挨饿 记录%d" % i, "s"))
        for i in range(cls.N_EPISODES - len(episodes)):
            episodes.append(("2026-10-20T12:00:00", "user",
                             "例行记录%d：今天天气不错" % i, "s"))
        facts = [("用户", "家族记忆", "爷爷1959年挨饿", "2026-10-20T12:00:00",
                  1.0, None) for _ in range(5)]
        for i in range(cls.N_FACTS - len(facts)):
            facts.append(("用户", "日常", "例行记录%d" % i,
                          "2026-10-20T12:00:00", 1.0, None))
        with cls.m.conn:
            cls.m.conn.executemany(
                "INSERT INTO episodes(ts, role, content, session_id)"
                " VALUES(?,?,?,?)", episodes)
            cls.m.conn.executemany(
                "INSERT INTO facts(subject, predicate, object, ts, confidence,"
                " source_episode_id) VALUES(?,?,?,?,?,?)", facts)

    @classmethod
    def tearDownClass(cls):
        cls.m.close()
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    # ---- 计数用的 mock 包装（只测不改生产）----

    def _run_old(self, query):
        counts = {"token_query": 0, "token_content": 0, "alias_hit_calls": 0}
        orig_tokens, orig_alias_hit = M2._tokens, M2._alias_hit

        def tokens(s):
            if s == query:
                counts["token_query"] += 1
            else:
                counts["token_content"] += 1
            return orig_tokens(s)

        def alias_hit(q, text):
            counts["alias_hit_calls"] += 1
            return orig_alias_hit(q, text)

        with mock.patch.object(M2, "_tokens", side_effect=tokens), \
                mock.patch.object(M2, "_alias_hit", side_effect=alias_hit):
            rows = _recall_with(self.m, _old_score, query, k=10 ** 9, now=self.NOW)
        counts["alias_group_iters"] = (
            counts["alias_hit_calls"] * len(M2._ALIAS_GROUPS))
        counts["token_total"] = counts["token_query"] + counts["token_content"]
        counts["rows"] = len(rows)
        return rows, counts

    def _run_new(self, query):
        counts = {"token_query": 0, "token_content": 0,
                  "alias_groups_for_calls": 0, "alias_text_hit_calls": 0,
                  "alias_text_group_iters": 0}
        orig_tokens = M2._tokens
        orig_groups = M2._alias_groups_for
        orig_text_hit = M2._alias_text_hit

        def tokens(s):
            if s == query:
                counts["token_query"] += 1
            else:
                counts["token_content"] += 1
            return orig_tokens(s)

        def groups(q):
            counts["alias_groups_for_calls"] += 1
            return orig_groups(q)

        def text_hit(text, alias_groups):
            counts["alias_text_hit_calls"] += 1
            counts["alias_text_group_iters"] += len(alias_groups)
            return orig_text_hit(text, alias_groups)

        with mock.patch.object(M2, "_tokens", side_effect=tokens), \
                mock.patch.object(M2, "_alias_groups_for", side_effect=groups), \
                mock.patch.object(M2, "_alias_text_hit", side_effect=text_hit):
            rows = _new_recall(self.m, query, k=10 ** 9, now=self.NOW)
        counts["alias_group_iters"] = (
            counts["alias_groups_for_calls"] * len(M2._ALIAS_GROUPS)
            + counts["alias_text_group_iters"])
        counts["token_total"] = counts["token_query"] + counts["token_content"]
        counts["rows"] = len(rows)
        return rows, counts

    def test_counts_with_alias_query(self):
        """查询 "爷爷挨饿"：15 条相关（10 episodes + 5 facts）全部有分。"""
        query = "爷爷挨饿"
        zero_hit = self.N_ITEMS - 15
        expected_groups = M2._alias_groups_for(query)
        self.assertEqual(2, len(expected_groups), "该查询应命中 2 个别名组")

        old_rows, old = self._run_old(query)
        new_rows, new = self._run_new(query)
        self.assertEqual(old_rows, new_rows, "12.5k 条数据上新旧输出必须一致")

        # before：每条候选都重切一次 query；别名兜底逐条扫全部 8 组。
        self.assertEqual(self.N_ITEMS + 1, old["token_query"])
        self.assertEqual(self.N_ITEMS, old["token_content"])
        self.assertEqual(2 * self.N_ITEMS + 1, old["token_total"])
        self.assertEqual(zero_hit, old["alias_hit_calls"])
        self.assertEqual(zero_hit * len(M2._ALIAS_GROUPS),
                         old["alias_group_iters"])

        # after：查询侧 token 只切 1 次；别名组只在查询侧扫一次，
        # 逐条兜底只看"查询里真的出现过"的那 2 组。
        self.assertEqual(1, new["token_query"])
        self.assertEqual(self.N_ITEMS, new["token_content"])
        self.assertEqual(self.N_ITEMS + 1, new["token_total"])
        self.assertEqual(1, new["alias_groups_for_calls"])
        self.assertEqual(
            len(M2._ALIAS_GROUPS) + zero_hit * len(expected_groups),
            new["alias_group_iters"])
        self.assertLess(new["alias_group_iters"], old["alias_group_iters"] // 3)

    def test_counts_with_alias_free_query(self):
        """查询 "GPT 4o"：0 命中且查询里没有别名词，别名组预计算应为空。"""
        query = "GPT 4o"
        zero_hit = self.N_ITEMS
        expected_groups = M2._alias_groups_for(query)
        self.assertEqual((), expected_groups)
        old_rows, old = self._run_old(query)
        new_rows, new = self._run_new(query)
        self.assertEqual([], old_rows)
        self.assertEqual([], new_rows)

        self.assertEqual(zero_hit, old["alias_hit_calls"])
        self.assertEqual(zero_hit * len(M2._ALIAS_GROUPS),
                         old["alias_group_iters"])
        self.assertEqual(1, new["alias_groups_for_calls"])
        self.assertEqual(len(M2._ALIAS_GROUPS), new["alias_group_iters"])
        self.assertEqual(1, new["token_query"])
        self.assertEqual(self.N_ITEMS + 1, new["token_total"])
        self.assertEqual(2 * self.N_ITEMS + 1, old["token_total"])

    def test_ancient_memory_visible_in_large_db(self):
        rows = _new_recall(self.m, "爷爷挨饿", k=100, now=self.NOW)
        episode_ids = [r["item"]["id"] for r in rows
                       if r["item"]["type"] == "episode"]
        self.assertIn(1, episode_ids, "1 万条之后，2015 年的老记忆也必须召回")
        self.assertEqual(_recall_with(self.m, M2._score, "爷爷挨饿", k=100,
                                      now=self.NOW), rows)
        self.assertEqual(_recall_with(self.m, _old_score, "爷爷挨饿", k=100,
                                      now=self.NOW), rows)


if __name__ == "__main__":
    unittest.main(verbosity=2)
