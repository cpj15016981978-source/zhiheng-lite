# -*- coding: utf-8 -*-
"""Focused contract and controlled-DOM tests for /chat job instructions."""
import http.client
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import webapp
from pai import job_runner as JR
from pai import paths as PATHS


ROOT = pathlib.Path(__file__).resolve().parents[1]
HTML = ROOT / "web" / "chat.html"
NODE = shutil.which("node")


class JobInstructionWindowContractTest(unittest.TestCase):
    def setUp(self):
        self.text = HTML.read_text(encoding="utf-8")

    def test_entry_is_agent_step_only_and_names_job(self):
        self.assertIn('id="jobInstruction"', self.text)
        self.assertIn("x.action_type === 'agent_step'", self.text)
        self.assertIn("job.action_type !== 'agent_step'", self.text)
        self.assertIn("data-job-instruct", self.text)
        self.assertIn("作业 ID：", self.text)
        self.assertIn("补充指令", self.text)

    def test_uses_existing_nonce_and_idempotency_key(self):
        self.assertIn("/instructions", self.text)
        self.assertIn("'Idempotency-Key': submitted.requestId", self.text)
        self.assertIn("'X-DSH-Nonce': window.__DSH_NONCE__", self.text)
        self.assertIn("idempotent_replay", self.text)

    def test_receipt_language_does_not_claim_execution(self):
        self.assertIn("已接收", self.text)
        self.assertNotIn("等待检查点", self.text)
        self.assertIn("由检查点交付", self.text)
        for marker in (
            "同键冲突",
            "明确未接收",
            "结果不明",
            "不自动重发",
            "草稿保留",
            "无权限",
        ):
            self.assertIn(marker, self.text)

    def test_state_is_per_job_and_late_responses_are_guarded(self):
        self.assertIn("const jobInstructionStores = new Map()", self.text)
        self.assertIn("function instructionStore(id)", self.text)
        self.assertIn("function jobFormReady()", self.text)
        self.assertIn("loadedJobId === selectedJobId", self.text)
        self.assertIn("revokeJobInstructionForm()", self.text)
        self.assertIn("store.requestId !== submitted.requestId", self.text)
        self.assertIn("store.text !== submitted.text", self.text)
        self.assertIn("store.requestId = null", self.text)
        self.assertIn("store.text = null", self.text)
        self.assertIn("{ requestId: submitted.requestId, text: submitted.text }", self.text)
        self.assertIn("viewToken !== jobViewToken", self.text)
        self.assertIn("jobInstructionStores", self.text)
        self.assertNotIn("localStorage.setItem('jobInstruction", self.text)
        self.assertNotIn("localStorage.getItem('jobInstruction", self.text)

    def test_event_check_locks_job_key_and_normalized_content(self):
        self.assertIn("String(p.request_id || '') === submitted.requestId", self.text)
        self.assertIn("normalizeInstruction(p.instruction) === submitted.text", self.text)
        self.assertIn("const draftNow", self.text)
        self.assertIn("draftNow !== submitted.text", self.text)
        self.assertIn("事件核对", self.text)


class JobInstructionAcceptanceApiTest(unittest.TestCase):
    """Exercise the existing endpoint with a temporary jobs DB and fakes."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.td.cleanup)
        self.job_db = mock.patch.object(
            JR, "DB_PATH", pathlib.Path(self.td.name) / "jobs.db")
        self.job_db.start()
        self.addCleanup(self.job_db.stop)
        self.data_dir = mock.patch.object(
            PATHS, "DATA_DIR", pathlib.Path(self.td.name))
        self.data_dir.start()
        self.addCleanup(self.data_dir.stop)
        self.env = mock.patch.dict(os.environ, {
            "PAI_JOB_RUNNER": "on", "PAI_JOB_WORKER": "on",
            "PAI_DEV_INSECURE": "1"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.audit_start = mock.patch.object(
            JR, "start_audit_projection", return_value=False)
        self.audit_start.start()
        self.addCleanup(self.audit_start.stop)
        self.worker_start = mock.patch.object(
            webapp.JW, "start_background", return_value=None)
        self.worker_start.start()
        self.addCleanup(self.worker_start.stop)
        self.reminder = mock.patch.object(
            webapp.UNI, "run_reminder_loop", return_value=None)
        self.reminder.start()
        self.addCleanup(self.reminder.stop)
        self.httpd, self.thread = webapp.start(
            port=0, db_path=str(pathlib.Path(self.td.name) / "memory.db"),
            quiet=True)
        self.addCleanup(lambda: webapp.stop(self.httpd, self.thread))
        self.port = self.httpd.server_address[1]
        _, html = self.req("GET", "/chat")
        match = re.search(r'window\.__DSH_NONCE__="([^"]+)"', html)
        self.assertTrue(match)
        self.nonce = match.group(1)

    def req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Content-Type": "application/json"}
        h.update(headers or {})
        conn.request(method, path, json.dumps(body or {}).encode("utf-8"), h)
        response = conn.getresponse()
        data = response.read().decode("utf-8", "replace")
        conn.close()
        return response.status, data

    def write_headers(self, key=None):
        h = {"Origin": "http://127.0.0.1:%d" % self.port,
             "X-DSH-Nonce": self.nonce}
        if key:
            h["Idempotency-Key"] = key
        return h

    def job(self, title="window"):
        return JR.create(title, "original", action_type="agent_step",
                         action_payload={"goal": "核对", "step": "检查"})

    def events(self, jid):
        return [e for e in JR.events(jid)
                if e.get("type") == "instruction_received"]

    def test_normal_and_same_key_replay_receive_once(self):
        job = self.job()
        path = "/api/jobs/%s/instructions" % job["id"]
        body = {"instruction": "检查日志"}
        status, raw = self.req(
            "POST", path, body, self.write_headers("same-key"))
        self.assertEqual(status, 202, raw)
        first = json.loads(raw)
        self.assertEqual(first["delivery"], "pending_checkpoint")
        self.assertFalse(first["idempotent_replay"])
        status, raw = self.req(
            "POST", path, body, self.write_headers("same-key"))
        self.assertEqual(status, 202, raw)
        replay = json.loads(raw)
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(len(self.events(job["id"])), 1)

    def test_new_key_same_content_after_confirmation_is_a_new_receipt(self):
        job = self.job()
        path = "/api/jobs/%s/instructions" % job["id"]
        body = {"instruction": "同文但新逻辑提交"}
        status, raw = self.req(
            "POST", path, body, self.write_headers("first-confirm"))
        self.assertEqual(status, 202, raw)
        self.assertFalse(json.loads(raw)["idempotent_replay"])
        status, raw = self.req(
            "POST", path, body, self.write_headers("second-confirm"))
        self.assertEqual(status, 202, raw)
        self.assertFalse(json.loads(raw)["idempotent_replay"])
        self.assertEqual(len(self.events(job["id"])), 2)

    def test_same_key_different_content_is_conflict_not_new_receipt(self):
        job = self.job()
        path = "/api/jobs/%s/instructions" % job["id"]
        self.req("POST", path, {"instruction": "第一版"},
                 self.write_headers("conflict-key"))
        status, raw = self.req(
            "POST", path, {"instruction": "第二版"},
            self.write_headers("conflict-key"))
        self.assertEqual(status, 409, raw)
        data = json.loads(raw)
        self.assertTrue(data["accepted"])
        self.assertEqual(data["error_code"], "IDEMPOTENCY_CONFLICT")
        self.assertEqual(len(self.events(job["id"])), 1)

    def test_old_receipt_after_action_started_still_replays_without_new_event(self):
        job = self.job()
        path = "/api/jobs/%s/instructions" % job["id"]
        body = {"instruction": "先收下"}
        status, raw = self.req(
            "POST", path, body, self.write_headers("old-receipt"))
        self.assertEqual(status, 202, raw)
        JR.add_event(job["id"], "action_started", {"checkpoint": "pre_action"})
        status, raw = self.req(
            "POST", path, body, self.write_headers("old-receipt"))
        self.assertEqual(status, 202, raw)
        self.assertTrue(json.loads(raw)["idempotent_replay"])
        self.assertEqual(len(self.events(job["id"])), 1)

    def test_action_started_rejects_without_new_event(self):
        job = self.job()
        JR.add_event(job["id"], "action_started", {"checkpoint": "pre_action"})
        status, raw = self.req(
            "POST", "/api/jobs/%s/instructions" % job["id"],
            {"instruction": "过窗"}, self.write_headers("late-key"))
        self.assertEqual(status, 400, raw)
        self.assertIn("已开始", raw)
        self.assertEqual(self.events(job["id"]), [])

    def test_unknown_commit_is_500_unknown_not_202(self):
        job = self.job()
        with mock.patch.object(
                JR, "add_instruction",
                side_effect=JR.InstructionAcceptanceUnknown("injected")):
            status, raw = self.req(
                "POST", "/api/jobs/%s/instructions" % job["id"],
                {"instruction": "未知"}, self.write_headers("unknown-key"))
        self.assertEqual(status, 500, raw)
        data = json.loads(raw)
        self.assertEqual(data["accepted"], "unknown")
        self.assertFalse(data["retryable"])
        self.assertEqual(self.events(job["id"]), [])

    def test_missing_nonce_is_rejected_before_receipt(self):
        job = self.job()
        status, raw = self.req(
            "POST", "/api/jobs/%s/instructions" % job["id"],
            {"instruction": "无 nonce"})
        self.assertEqual(status, 403, raw)
        self.assertEqual(self.events(job["id"]), [])


@unittest.skipUnless(NODE, "node is required for controlled-DOM regression")
class JobInstructionInteractiveTest(unittest.TestCase):
    """Controlled DOM + request doubles, not a text-only contract."""

    def _run(self, scenario):
        text = HTML.read_text(encoding="utf-8")
        start = text.index("  function closeJobs() {")
        end = text.index("  async function jobAction", start)
        block = text[start:end]
        harness = r'''
const els = {};
function el(id) {
  if (!els[id]) els[id] = {id, hidden: false, value: '', textContent: '', className: '', disabled: false,
    innerHTML: '', classList: {add(){}, remove(){}, contains(){return false}},
    querySelectorAll(){ return []; }};
  return els[id];
}
function $(sel) { return el(String(sel).replace(/^#/, '')); }
function escapeHtml(s) { return String(s == null ? '' : s); }
document_get_by_id = (id) => el(id);
global.window = {__DSH_NONCE__: 'nonce-test',
  crypto: {randomUUID: (() => { let n = 0; return () => 'uuid-' + (++n); })()}};
global.document = {querySelector: () => null, getElementById: (id) => el(id)};
const fetchCalls = [];
const queue = [];
global.fetch = async (url, opts) => {
  fetchCalls.push({url: String(url), opts: opts || {}});
  if (!queue.length) throw new Error('unexpected fetch: ' + url);
  return queue.shift()(url, opts);
};
global.AbortController = class { constructor() { this.signal = {}; } abort() {} };
function resp(status, payload, ok) {
  return {status, ok: ok === undefined ? (status >= 200 && status < 300) : ok,
    text: async () => JSON.stringify(payload || {}),
    json: async () => payload || {}};
}
function pushJob(id, title) {
  queue.push(async () => resp(200, {id, title, action_type: 'agent_step', result: null}));
  queue.push(async () => resp(200, {events: []}));
}
function pushEvents(events) { queue.push(async () => resp(200, {events})); }
function deferred() { let resolve, reject; const promise = new Promise((res, rej) => { resolve = res; reject = rej; }); return {promise, resolve, reject}; }
''' + block + r'''
// Controlled harness represents a successful /api/jobs list containing these test jobs.
jobsListReady = true;
jobsListIds = new Set(['A', 'B', 'C', 'D', 'E', 'F', 'G', 'H', 'K', 'M']);
(async () => {
  const out = {};
  // A 的未知结果 + 在途时切 B + 回 A：草稿/回执/键都按作业保存。
  pushJob('A', 'A 作业');
  await viewJob('A');
  el('jiText').value = 'A 未知草稿';
  let releaseA;
  const pendingA = new Promise(resolve => { releaseA = resolve; });
  queue.push(async () => pendingA);
  const sendingA = sendJobInstruction();
  await Promise.resolve();
  pushJob('B', 'B 作业');
  await viewJob('B');
  out.bAfterSwitch = {draft: el('jiText').value, receiptHidden: el('jiReceipt').hidden};
  releaseA(resp(500, {accepted: 'unknown', error_code: 'ACCEPTANCE_UNKNOWN'}));
  await sendingA;
  out.bAfterLate = {draft: el('jiText').value, receiptHidden: el('jiReceipt').hidden};
  pushJob('A', 'A 作业');
  await viewJob('A');
  out.aBack = {draft: el('jiText').value, receipt: el('jiReceipt').textContent,
    receiptHidden: el('jiReceipt').hidden};
  // 关闭任务面板再打开：同一页面内 A 的草稿/回执仍归 A。
  saveCurrentDraft();
  hideJobInstruction();
  pushJob('A', 'A 作业');
  await viewJob('A');
  out.closeReopen = {draft: el('jiText').value, receipt: el('jiReceipt').textContent,
    receiptHidden: el('jiReceipt').hidden};
  const sendsBefore = fetchCalls.filter(c => c.url.includes('/instructions')).length;
  const aKeyBefore = fetchCalls.filter(c => c.url.includes('/instructions')).at(-1).opts.headers['Idempotency-Key'];
  queue.push(async () => resp(202, {delivery: 'pending_checkpoint', idempotent_replay: true}));
  await sendJobInstruction();
  const sendsAfter = fetchCalls.filter(c => c.url.includes('/instructions'));
  out.sameKey = {before: aKeyBefore, after: sendsAfter.at(-1).opts.headers['Idempotency-Key'],
    added: sendsAfter.length - sendsBefore, receipt: el('jiReceipt').textContent,
    firstReceiptMeta: instructionStore('A').receipt.meta};
  out.executionWords = /等待|未执行|已执行/.test(el('jiReceipt').textContent);
  // 已确认后再次明确提交同一文字：新键，不得回放旧收件。
  el('jiText').value = 'A 未知草稿';
  queue.push(async () => resp(202, {delivery: 'pending_checkpoint', idempotent_replay: false}));
  await sendJobInstruction();
  const sendsAfterConfirm = fetchCalls.filter(c => c.url.includes('/instructions'));
  out.afterConfirm = {
    firstKey: sendsAfterConfirm.at(-2).opts.headers['Idempotency-Key'],
    secondKey: sendsAfterConfirm.at(-1).opts.headers['Idempotency-Key'],
    receipt: el('jiReceipt').textContent,
    receiptMeta: instructionStore('A').receipt.meta,
    draft: el('jiText').value
  };
  // 事件核对确认后，同样文字再次提交也要换新键。
  pushJob('K', 'K 作业');
  await viewJob('K');
  el('jiText').value = '事件确认文字';
  queue.push(async () => resp(500, {accepted: 'unknown', error_code: 'ACCEPTANCE_UNKNOWN'}));
  await sendJobInstruction();
  const k1 = fetchCalls.filter(c => c.url.includes('/instructions')).at(-1).opts.headers['Idempotency-Key'];
  const kStore = instructionStore('K');
  pushEvents([{type: 'instruction_received', payload: {
    request_id: k1, instruction: '事件确认文字', delivery: 'pending_checkpoint'}}]);
  await checkJobInstructionEvents();
  el('jiText').value = '事件确认文字';
  queue.push(async () => resp(202, {delivery: 'pending_checkpoint', idempotent_replay: false}));
  await sendJobInstruction();
  const k2 = fetchCalls.filter(c => c.url.includes('/instructions')).at(-1).opts.headers['Idempotency-Key'];
  out.afterEventConfirm = {firstKey: k1, secondKey: k2,
    receipt: el('jiReceipt').textContent,
    confirmedMeta: kStore.receipt && kStore.receipt.meta};
  // D：防重复点击——请求在途时第二次 send 不得再发请求。
  pushJob('D', 'D 作业');
  await viewJob('D');
  el('jiText').value = '只发一次';
  let releaseD;
  const pendingD = new Promise(resolve => { releaseD = resolve; });
  queue.push(async () => pendingD);
  const sendsBeforeDouble = fetchCalls.filter(c => c.url.includes('/instructions')).length;
  const firstSend = sendJobInstruction();
  const secondSend = sendJobInstruction();
  await Promise.resolve();
  const sendsDuringDouble = fetchCalls.filter(c => c.url.includes('/instructions')).length;
  releaseD(resp(202, {delivery: 'pending_checkpoint', idempotent_replay: false}));
  await Promise.all([firstSend, secondSend]);
  out.doubleClick = {added: sendsDuringDouble - sendsBeforeDouble,
    receipt: el('jiReceipt').textContent};

  // 切换加载竞态：F 详情在途时不得启用旧表单；再切 G、F 晚到不得解锁。
  pushJob('E', 'E 作业');
  await viewJob('E');
  el('jiText').value = 'E 的草稿';
  let releaseFJob, releaseFEvents;
  queue.push(async () => new Promise(resolve => { releaseFJob = resolve; }));
  queue.push(async () => new Promise(resolve => { releaseFEvents = resolve; }));
  const loadingF = viewJob('F');
  await Promise.resolve();
  out.loading = {hidden: el('jobInstruction').hidden,
    textDisabled: el('jiText').disabled, sendDisabled: el('jiSend').disabled};
  const postsBeforeLoading = fetchCalls.filter(c => c.url.includes('/instructions')).length;
  await sendJobInstruction();
  await checkJobInstructionEvents();
  out.loading.posts = fetchCalls.filter(c => c.url.includes('/instructions')).length - postsBeforeLoading;
  el('jiText').value = 'A 不应污染 F';
  saveCurrentDraft();  // 未加载，不能写入 F store
  out.fDraftAfterLoading = instructionStore('F').draft;
  pushJob('G', 'G 作业');
  await viewJob('G');
  releaseFJob(resp(200, {id: 'F', title: 'F 作业', action_type: 'agent_step', result: null}));
  releaseFEvents(resp(200, {events: []}));
  await loadingF;
  out.afterLateF = {title: el('jiJobId').textContent,
    hidden: el('jobInstruction').hidden, sendDisabled: el('jiSend').disabled};
  // F 失败详情也不能残留旧表单可发状态。
  queue.push(async () => resp(404, {error: 'not found'}, false));
  queue.push(async () => resp(404, {error: 'not found'}, false));
  await viewJob('H');
  out.failure = {hidden: el('jobInstruction').hidden,
    textDisabled: el('jiText').disabled, sendDisabled: el('jiSend').disabled};
  const postsBeforeFailure = fetchCalls.filter(c => c.url.includes('/instructions')).length;
  await sendJobInstruction();
  out.failure.posts = fetchCalls.filter(c => c.url.includes('/instructions')).length - postsBeforeFailure;
  // 有效目标恢复。
  pushJob('G', 'G 作业');
  await viewJob('G');
  el('jiText').value = 'G 正常';
  queue.push(async () => resp(202, {delivery: 'pending_checkpoint', idempotent_replay: false}));
  await sendJobInstruction();
  out.recovered = {receipt: el('jiReceipt').textContent, draft: el('jiText').value};

  // 冲突后旧请求键对应旧内容；用户已改草稿时事件核对不得认新内容。
  pushJob('C', 'C 作业');
  await viewJob('C');
  el('jiText').value = '旧内容';
  queue.push(async () => resp(202, {delivery: 'pending_checkpoint', idempotent_replay: false}));
  await sendJobInstruction();
  const cKey = fetchCalls.filter(c => c.url.includes('/instructions')).at(-1).opts.headers['Idempotency-Key'];
  const cStore = instructionStore('C');
  // 模拟服务端对该键已有旧回执，而当前提交收到同键冲突。
  cStore.requestId = cKey;
  cStore.text = '新内容';
  el('jiText').value = '新内容';
  queue.push(async () => resp(409, {accepted: true, error_code: 'IDEMPOTENCY_CONFLICT'}));
  await sendJobInstruction();
  out.conflict = {draft: el('jiText').value, receipt: el('jiReceipt').textContent};
  // 冲突后撞见同键旧内容事件；当前草稿仍是新内容。
  cStore.requestId = cKey;
  cStore.text = '旧内容';
  cStore.draft = '新内容';
  el('jiText').value = '新内容';
  pushEvents([{type: 'instruction_received', payload: {
    request_id: cKey, instruction: '旧内容', delivery: 'pending_checkpoint'}}]);
  await checkJobInstructionEvents();
  out.oldEvent = {draft: el('jiText').value, receipt: el('jiReceipt').textContent,
    pendingKey: cStore.requestId};
  // 旧查询晚到：用户已改草稿；仍确认旧提交，但不得清掉新草稿。
  cStore.requestId = cKey;
  cStore.text = '旧内容';
  cStore.draft = '旧内容';
  el('jiText').value = '旧内容';
  let releaseEvents;
  const pendingEvents = new Promise(resolve => { releaseEvents = resolve; });
  queue.push(async () => pendingEvents);
  const checking = checkJobInstructionEvents();
  await Promise.resolve();
  el('jiText').value = '更新后的草稿';
  cStore.draft = '更新后的草稿';
  releaseEvents(resp(200, {events: [{type: 'instruction_received', payload: {
    request_id: cKey, instruction: '旧内容', delivery: 'pending_checkpoint'}}]}));
  await checking;
  out.lateQuery = {draft: el('jiText').value, receipt: el('jiReceipt').textContent,
    pendingKey: cStore.requestId};

  // 明确边界：A 结果未知 → 开始事件核对 → 手改成 B → 匹配 A 的回包。
  pushJob('M', 'M 作业');
  await viewJob('M');
  el('jiText').value = 'A 原文';
  queue.push(async () => resp(500, {accepted: 'unknown', error_code: 'ACCEPTANCE_UNKNOWN'}));
  await sendJobInstruction();
  const mStore = instructionStore('M');
  const mKey = mStore.requestId;
  const postsBeforeM = fetchCalls.filter(c => c.url.includes('/instructions')).length;
  let releaseM;
  const pendingM = new Promise(resolve => { releaseM = resolve; });
  queue.push(async () => pendingM);
  const checkingM = checkJobInstructionEvents();
  await Promise.resolve();
  el('jiText').value = 'B 改稿';
  mStore.draft = 'B 改稿';
  releaseM(resp(200, {events: [{type: 'instruction_received', payload: {
    request_id: mKey, instruction: 'A 原文', delivery: 'pending_checkpoint'}}]}));
  await checkingM;
  out.draftChange = {draft: el('jiText').value, receipt: el('jiReceipt').textContent,
    pendingKey: mStore.requestId, posts:
      fetchCalls.filter(c => c.url.includes('/instructions')).length - postsBeforeM};
  el('jiText').value = 'A 原文';
  queue.push(async () => resp(202, {delivery: 'pending_checkpoint', idempotent_replay: false}));
  await sendJobInstruction();
  out.draftChange.newKey = fetchCalls.filter(c => c.url.includes('/instructions')).at(-1).opts.headers['Idempotency-Key'];
  out.draftChange.oldKey = mKey;
  // 没有未决项时再次核对，不得抹掉已确认回执。
  const beforeRecheck = el('jiReceipt').textContent;
  await checkJobInstructionEvents();
  out.noPendingRecheck = {before: beforeRecheck, after: el('jiReceipt').textContent,
    pendingKey: mStore.requestId};

  // J：列表在途 gate。详情先成功也不能显示/启用/发送；列表就绪后才恢复。
  jobsListReady = false;
  jobsListIds = new Set();
  pushJob('N', 'N 作业');
  await viewJob('N');
  const postsBeforeListGate = fetchCalls.filter(c => c.url.includes('/instructions')).length;
  await sendJobInstruction();
  out.listGate = {
    hidden: el('jobInstruction').hidden,
    textDisabled: el('jiText').disabled,
    sendDisabled: el('jiSend').disabled,
    posts: fetchCalls.filter(c => c.url.includes('/instructions')).length - postsBeforeListGate
  };
  jobsListReady = true;
  jobsListIds = new Set(['N']);
  renderJobInstruction();
  out.listGate.recovered = {
    hidden: el('jobInstruction').hidden,
    sendDisabled: el('jiSend').disabled
  };

  // O1：旧 A 列表成功晚到 + B 列表仍待；真实调用发送函数也必须零 POST。
  hideJobInstruction();
  jobsListReady = false; jobsListIds = new Set();
  const oldA = deferred(), newB = deferred();
  queue.push(async () => oldA.promise);
  const pOldA = loadJobs();
  queue.push(async () => newB.promise);
  const pNewB = loadJobs();
  pushJob('B', 'B 作业');
  await viewJob('B');
  const postsBeforeOverlap = fetchCalls.filter(c => c.url.includes('/instructions')).length;
  await sendJobInstruction();
  oldA.resolve(resp(200, {items: [{id: 'B', title: 'B 作业', action_type: 'agent_step'}], worker: {}}));
  await pOldA;
  out.overlapOldSuccess = {
    formHidden: el('jobInstruction').hidden,
    sendDisabled: el('jiSend').disabled,
    posts: fetchCalls.filter(c => c.url.includes('/instructions')).length - postsBeforeOverlap
  };
  newB.resolve(resp(503, {error: 'injected 503'}, false));
  await pNewB;
  await sendJobInstruction();
  out.overlapOldSuccess.after503Posts =
    fetchCalls.filter(c => c.url.includes('/instructions')).length - postsBeforeOverlap;
  out.overlapOldSuccess.after503Hidden = el('jobInstruction').hidden;

  // O2：旧 A 列表失败晚到，不能关闭已确认的 B。
  hideJobInstruction();
  jobsListReady = false; jobsListIds = new Set();
  const oldA2 = deferred(), newB2 = deferred();
  queue.push(async () => oldA2.promise);
  const pOldA2 = loadJobs();
  queue.push(async () => newB2.promise);
  const pNewB2 = loadJobs();
  pushJob('B', 'B 作业');
  await viewJob('B');
  newB2.resolve(resp(200, {items: [{id: 'B', title: 'B 作业', action_type: 'agent_step'}], worker: {}}));
  await pNewB2;
  out.oldFailureLateBefore = {
    hidden: el('jobInstruction').hidden,
    sendDisabled: el('jiSend').disabled
  };
  oldA2.reject(new Error('injected old list fail'));
  await pOldA2;
  out.oldFailureLateAfter = {
    hidden: el('jobInstruction').hidden,
    sendDisabled: el('jiSend').disabled
  };

  // O3：关闭后旧列表成功晚到，不能重新开放。
  hideJobInstruction();
  jobsListReady = false; jobsListIds = new Set();
  const oldClosed = deferred();
  queue.push(async () => oldClosed.promise);
  const pOldClosed = loadJobs();
  closeJobs();
  oldClosed.resolve(resp(200, {items: [{id: 'B', title: 'B 作业', action_type: 'agent_step'}], worker: {}}));
  await pOldClosed;
  out.closedOldList = {
    hidden: el('jobInstruction').hidden,
    ready: jobsListReady,
    sendDisabled: el('jiSend').disabled
  };
  console.log('@@DUI@@' + JSON.stringify(out));
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
'''
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False,
                                         encoding="utf-8") as f:
            f.write(harness)
            path = f.name
        try:
            proc = subprocess.run(
                [NODE, path], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30)
        finally:
            pathlib.Path(path).unlink(missing_ok=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        line = [x for x in proc.stdout.splitlines() if x.startswith("@@DUI@@")]
        self.assertEqual(len(line), 1, proc.stdout + proc.stderr)
        return json.loads(line[0][len("@@DUI@@"):])

    def test_list_must_be_ready_before_form_can_enable_or_send(self):
        out = self._run("")
        gate = out["listGate"]
        self.assertTrue(gate["hidden"])
        self.assertTrue(gate["textDisabled"])
        self.assertTrue(gate["sendDisabled"])
        self.assertEqual(gate["posts"], 0)
        self.assertFalse(gate["recovered"]["hidden"])
        self.assertFalse(gate["recovered"]["sendDisabled"])

    def test_overlapping_list_generations_cannot_unlock_or_close(self):
        out = self._run("")
        o1 = out["overlapOldSuccess"]
        self.assertTrue(o1["formHidden"])
        self.assertTrue(o1["sendDisabled"])
        self.assertEqual(o1["posts"], 0)
        self.assertTrue(o1["after503Hidden"])
        self.assertEqual(o1["after503Posts"], 0)
        self.assertFalse(out["oldFailureLateBefore"]["hidden"])
        self.assertFalse(out["oldFailureLateBefore"]["sendDisabled"])
        self.assertFalse(out["oldFailureLateAfter"]["hidden"])
        self.assertFalse(out["oldFailureLateAfter"]["sendDisabled"])
        self.assertTrue(out["closedOldList"]["hidden"])
        self.assertFalse(out["closedOldList"]["ready"])
        self.assertTrue(out["closedOldList"]["sendDisabled"])

    def test_switch_unknown_same_key_and_no_execution_claim(self):
        out = self._run("")
        self.assertEqual(out["bAfterSwitch"], {"draft": "", "receiptHidden": True})
        self.assertEqual(out["bAfterLate"], {"draft": "", "receiptHidden": True})
        self.assertEqual(out["aBack"]["draft"], "A 未知草稿")
        self.assertIn("结果不明", out["aBack"]["receipt"])
        self.assertFalse(out["aBack"]["receiptHidden"])
        self.assertEqual(out["closeReopen"]["draft"], "A 未知草稿")
        self.assertEqual(out["closeReopen"]["receipt"], out["aBack"]["receipt"])
        self.assertFalse(out["closeReopen"]["receiptHidden"])
        self.assertEqual(out["sameKey"]["before"], out["sameKey"]["after"])
        self.assertEqual(out["sameKey"]["added"], 1)
        self.assertIn("已接收", out["sameKey"]["receipt"])
        self.assertIn("同一请求键回执", out["sameKey"]["receipt"])
        self.assertFalse(out["executionWords"])
        self.assertEqual(out["doubleClick"]["added"], 1)
        self.assertIn("已接收", out["doubleClick"]["receipt"])
        self.assertEqual(out["loading"], {"hidden": True, "textDisabled": True,
                                          "sendDisabled": True, "posts": 0})
        self.assertEqual(out["fDraftAfterLoading"], "")
        self.assertEqual(out["afterLateF"]["title"], "作业 ID：G")
        self.assertFalse(out["afterLateF"]["hidden"])
        self.assertFalse(out["afterLateF"]["sendDisabled"])
        self.assertEqual(out["failure"], {"hidden": True, "textDisabled": True,
                                          "sendDisabled": True, "posts": 0})
        self.assertIn("已接收", out["recovered"]["receipt"])
        self.assertEqual(out["recovered"]["draft"], "")

    def test_confirmed_receipt_requires_new_key_for_identical_text(self):
        out = self._run("")
        # 未确认时手动重试沿用原键。
        self.assertEqual(out["sameKey"]["before"], out["sameKey"]["after"])
        # 确认后再次同文提交是新逻辑请求，键必须不同。
        self.assertNotEqual(out["afterConfirm"]["firstKey"],
                            out["afterConfirm"]["secondKey"])
        self.assertIn("已接收", out["afterConfirm"]["receipt"])
        self.assertEqual(out["afterConfirm"]["receiptMeta"]["requestId"],
                         out["afterConfirm"]["secondKey"])
        self.assertEqual(out["afterConfirm"]["draft"], "")
        # 事件核对确认后同样文字也必须换新键。
        self.assertNotEqual(out["afterEventConfirm"]["firstKey"],
                            out["afterEventConfirm"]["secondKey"])
        self.assertIn("已接收", out["afterEventConfirm"]["receipt"])

    def test_conflict_old_event_and_late_query_preserve_edited_draft(self):
        out = self._run("")
        self.assertIn("同键冲突", out["conflict"]["receipt"])
        self.assertEqual(out["conflict"]["draft"], "新内容")
        # 旧事件匹配旧提交：确认旧提交，但当前草稿仍是新内容且未被标为已收。
        self.assertIn("已接收", out["oldEvent"]["receipt"])
        self.assertIn("当前草稿", out["oldEvent"]["receipt"])
        self.assertEqual(out["oldEvent"]["draft"], "新内容")
        self.assertIsNone(out["oldEvent"]["pendingKey"])
        self.assertEqual(out["lateQuery"]["draft"], "更新后的草稿")
        self.assertIn("已接收", out["lateQuery"]["receipt"])
        self.assertIn("当前草稿", out["lateQuery"]["receipt"])
        self.assertIsNone(out["lateQuery"]["pendingKey"])

    def test_unknown_check_edit_draft_confirms_old_without_new_post(self):
        out = self._run("")
        change = out["draftChange"]
        self.assertIn("已接收", change["receipt"])
        self.assertIn("当前草稿", change["receipt"])
        self.assertEqual(change["draft"], "B 改稿")
        self.assertIsNone(change["pendingKey"])
        self.assertEqual(change["posts"], 0)
        self.assertNotEqual(change["oldKey"], change["newKey"])
        recheck = out["noPendingRecheck"]
        self.assertEqual(recheck["before"], recheck["after"])
        self.assertIsNone(recheck["pendingKey"])


if __name__ == "__main__":
    unittest.main()

