# -*- coding: utf-8 -*-
"""Focused V2 workbench contracts (no browser needed except Node export unit)."""
import json
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
HTML = ROOT / "web" / "chat.html"
NODE = shutil.which("node")


class WorkbenchV2ContractTest(unittest.TestCase):
    def setUp(self):
        self.text = HTML.read_text(encoding="utf-8")

    def test_followup_button_and_same_send_path(self):
        self.assertIn('id="followupBtn"', self.text)
        self.assertIn("followupBtn.onclick", self.text)
        self.assertIn("function setStreaming(on)", self.text)
        self.assertIn("updateFollowupButton();", self.text)
        self.assertIn("sendConcurrent(raw)", self.text)

    def test_export_takes_clicked_session_id(self):
        self.assertIn("function exportSession(targetId)", self.text)
        self.assertIn("targetId\n      ? state.sessions.find", self.text)
        self.assertIn("exportSession(s.id)", self.text)
        self.assertNotIn("setTimeout(exportSession, 0)", self.text)
        self.assertIn("function buildExportPayload(s)", self.text)

    def test_collapse_invalidates_and_reopens(self):
        self.assertIn("function invalidateTaskRailForCollapse()", self.text)
        self.assertIn("taskRailToken += 1;", self.text)
        self.assertIn("if (!collapsed && was) loadTaskRail();", self.text)
        self.assertIn("saveCurrentDraft();", self.text)

    def test_followup_block_keeps_visible_entry_and_draft(self):
        self.assertIn("followupBtn.onclick = () => { send(); updateFollowupButton(); }",
                      self.text)
        self.assertIn("updateFollowupButton();\n          return;", self.text)
        self.assertIn("autoGrow();\n    updateFollowupButton();", self.text)

    def test_stop_targets_main_generation_not_active_last(self):
        self.assertIn("let mainGeneration = null;", self.text)
        self.assertIn("const gen = {sessionId: s.id, message: ai, active: true,", self.text)
        self.assertIn("ctrl: null, fallbackCtrl: null, timers: new Set()};", self.text)
        self.assertIn("const genLive = () => gen === mainGeneration && gen.active;", self.text)
        self.assertIn("function invalidateMainGeneration(gen)", self.text)
        self.assertIn("gen.active = false;", self.text)
        self.assertIn("gen.fallbackCtrl.abort()", self.text)
        self.assertIn("if (!genLive()) return;", self.text)
        self.assertIn("if (!gen || gen !== mainGeneration) return;", self.text)
        self.assertIn("state.sessions.find(x => String(x.id) === String(gen.sessionId))",
                      self.text)
        self.assertIn("gen.message", self.text)
        # Stop must not append to active()'s last message.
        stop = self.text[self.text.index("  function stop() {"):
                         self.text.index("  async function regenerate()", self.text.index("  function stop() {"))]
        self.assertNotIn("const last = s && s.messages[s.messages.length - 1];", stop)
        self.assertIn("last.content = (last.content || '') + '\\n\\n（已停止）';", stop)

    def test_single_fallback_owner_per_main_generation(self):
        self.assertIn("let fallbackStarted = false;", self.text)
        self.assertIn("function startFallback()", self.text)
        self.assertIn("if (!genLive() || doneSeen || fallbackStarted) return false;", self.text)
        self.assertIn("fallbackStarted = true;", self.text)
        self.assertIn("if (!genLive() || fallbackStarted) return;", self.text)
        self.assertIn("if (ctrl.signal.aborted || !genLive() || fallbackStarted) return;",
                      self.text)
        self.assertIn("else startFallback();", self.text)
        self.assertNotIn("fallbackStarted = true; clearFallback(); nonStream(text);", self.text)

    def test_both_approval_links(self):
        self.assertIn('<a href="/approvals">待审批</a>', self.text)
        self.assertIn('<a href="/files">文件审批</a>', self.text)

    @unittest.skipUnless(NODE, "node required")
    def test_export_payload_is_target_session_not_active(self):
        text = self.text
        start = text.index("  function buildExportPayload(s) {")
        end = text.index("  function exportSession(targetId)", start)
        block = text[start:end]
        harness = block + r'''
const B = {id:'B', title:'导出B', messages:[{role:'assistant', content:'B body'}]};
const C = {id:'C', title:'导出C', messages:[{role:'assistant', content:'C body'}]};
const payload = buildExportPayload(B);
console.log('@@EXP@@' + JSON.stringify({
  name: payload.name,
  hasB: payload.text.includes('B body'),
  hasC: payload.text.includes('C body'),
  activeC: C.title
}));
'''
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False,
                                         encoding="utf-8") as f:
            f.write(harness)
            path = f.name
        try:
            proc = subprocess.run([NODE, path], capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=20)
        finally:
            pathlib.Path(path).unlink(missing_ok=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        line = [x for x in proc.stdout.splitlines() if x.startswith("@@EXP@@")]
        self.assertEqual(len(line), 1, proc.stdout + proc.stderr)
        result = json.loads(line[0][len("@@EXP@@"):])
        self.assertEqual(result["name"], "导出B.md")
        self.assertTrue(result["hasB"])
        self.assertFalse(result["hasC"])

    @unittest.skipUnless(NODE, "node required")
    def test_export_session_targets_clicked_session_while_active_other(self):
        text = self.text
        start = text.index("  function buildExportPayload(s) {")
        end = text.index("  // events", start)
        block = text[start:end]
        harness = block + r'''
const B = {id:'B', title:'导出B', messages:[{role:'assistant', content:'B body'}]};
const C = {id:'C', title:'导出C', messages:[{role:'assistant', content:'C body'}]};
const state = {sessions:[B,C], active:'C'};
const active = () => C;
global.toast = () => {};
let captured = {};
global.document = {createElement: () => ({click(){ captured.name = this.download; }, remove(){}}),
  body:{appendChild(){}}};
global.URL = {createObjectURL(blob){ captured.blob = blob; return 'blob:test'; },
  revokeObjectURL(){}};
global.setTimeout = () => 0;
(async () => {
  exportSession('B');
  captured.text = await captured.blob.text();
  console.log('@@EXPS@@' + JSON.stringify({
    name: captured.name,
    hasB: captured.text.includes('B body'),
    hasC: captured.text.includes('C body'),
    active: state.active
  }));
})().catch(e => { console.error(e.stack || e); process.exit(1); });
'''
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False,
                                         encoding="utf-8") as f:
            f.write(harness)
            path = f.name
        try:
            proc = subprocess.run([NODE, path], capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=20)
        finally:
            pathlib.Path(path).unlink(missing_ok=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        line = [x for x in proc.stdout.splitlines() if x.startswith("@@EXPS@@")]
        self.assertEqual(len(line), 1, proc.stdout + proc.stderr)
        result = json.loads(line[0][len("@@EXPS@@"):])
        self.assertEqual(result["name"], "导出B.md")
        self.assertTrue(result["hasB"])
        self.assertFalse(result["hasC"])
        self.assertEqual(result["active"], "C")

    def test_task_rail_skips_prefetch_when_already_collapsed(self):
        self.assertIn("if (!document.querySelector('.app').classList.contains('task-collapsed')) {", self.text)
        self.assertIn("taskRailNote('右栏已收起，展开后加载任务。');", self.text)
        self.assertIn("if (!collapsed && was) loadTaskRail();", self.text)

    def test_task_rail_items_are_keyboard_accessible_native_buttons(self):
        self.assertIn('<button type="button" class="task-item', self.text)
        self.assertNotIn('<div class="task-item', self.text)
        self.assertIn("focusWasInRail", self.text)
        self.assertIn("if (collapsed && focusWasInRail && b)", self.text)
        self.assertIn("b.focus();", self.text)
        self.assertIn(".task-item:focus-visible", self.text)
        # 原生 button 由浏览器处理 Enter/Space，不能再有重复 keydown 触发。
        self.assertNotIn("task-item\" +", self.text)


    _model_harness_prologue = "\nconst els = {};\nfunction el(id) { if (!els[id]) els[id] = {textContent: '', title: '', innerHTML: '', classList: {remove(){}, add(){}}}; return els[id]; }\nconst modelSelect = {\n  options: [], selectedIndex: 0, disabled: false, onchange: null,\n  get value() { return this.options[this.selectedIndex] ? this.options[this.selectedIndex].value : ''; },\n  set value(v) { const i = this.options.findIndex(o => o.value === v); if (i >= 0) this.selectedIndex = i; },\n  set innerHTML(v) { if (v === '') { this.options.length = 0; this.selectedIndex = 0; } },\n  appendChild(o) { this.options.push(o); if (this.options.length === 1) this.selectedIndex = 0; }\n};\nconst modelMeta = el('modelMeta');\nconst modePill = el('modePill');\nconst modelMenu = el('modelMenu');\nconst globalModelSelect = {value: 'deepseek:chat'};\nconst globalModelMsg = el('globalModelMsg');\nconst localStorage = {setItem(){}, getItem(){return null;}};\nfunction $(sel) {\n  if (sel === '#modelMeta') return modelMeta;\n  if (sel === '#modelModePill') return modePill;\n  if (sel === '#globalModelSelect') return globalModelSelect;\n  if (sel === '#globalModelMsg') return globalModelMsg;\n  return el(String(sel).replace(/^#/, ''));\n}\nglobal.document = {createElement: () => ({}), querySelector: () => null};\nglobal.toast = (t) => { toasts.push(String(t)); };\nlet backendMode = 'balanced';\nlet customStatusName = '';\nlet customItems = [];\nlet postQueue = [];\nlet getModeCalls = 0;\nlet modeGetFail = false;\nlet holdModeGet = false;\nlet modeGetHolds = [];\nlet modeGetStatus = 200;\nlet modeGetPayload = null;\nlet writeStarts = 0;\nlet maxWriteStarts = 0;\nlet globalPostQueue = [];\nconst MODEL_KEY = 'chuixue.model.v1';\nlet toasts = [];\nfunction resp(status, payload) {\n  return {status, ok: status >= 200 && status < 300, json: async () => payload || {}};\n}\nglobal.fetch = async (url, opts) => {\n  url = String(url); opts = opts || {};\n  if (url === '/api/settings/model_mode' && !opts.method) {\n    getModeCalls += 1;\n    if (modeGetFail) throw new Error('readback timeout');\n    if (modeGetStatus !== 200) return resp(modeGetStatus, {ok: false, error: 'mode unavailable'});\n    if (modeGetPayload !== null) return resp(200, modeGetPayload);\n    if (holdModeGet) return new Promise(resolve => modeGetHolds.push(() => resolve(resp(200, {mode: backendMode}))));\n    return resp(200, {mode: backendMode});\n  }\n  if (url === '/api/custom_models') return resp(200, {items: customItems});\n  if (url === '/api/settings/custom_model' && !opts.method) return resp(200, {name: customStatusName});\n  if (url === '/api/settings/model_mode' && opts.method === 'POST') {\n    writeStarts += 1; maxWriteStarts = Math.max(maxWriteStarts, writeStarts);\n    return new Promise((resolve, reject) => postQueue.push({resolve: (v) => {writeStarts -= 1; resolve(v);}, reject, body: opts.body}));\n  }\n  if (url === '/api/model' && opts.method === 'POST') {\n    writeStarts += 1; maxWriteStarts = Math.max(maxWriteStarts, writeStarts);\n    return new Promise((resolve, reject) => globalPostQueue.push({resolve: (v) => {writeStarts -= 1; resolve(v);}, reject, body: opts.body}));\n  }\n  return resp(200, {});\n};\nconst flush = () => new Promise(r => setTimeout(r, 0));\n"
    _model_harness_epilogue = "\n(async () => {\n  await loadScenarios(); await flush(); await flush();\n  const out = {initial: modelMeta.textContent, options: modelSelect.options.map(o => o.value)};\n\n  // Initial read interleaving: a stale load must not overwrite a newer switch.\n  holdModeGet = true;\n  const staleLoad = loadScenarios();\n  await flush();\n  modelSelect.value = 'cloud'; modelSelect.onchange(); await flush();\n  backendMode = 'cloud';\n  postQueue.shift().resolve(resp(200, {ok: true, mode: 'cloud'})); await flush();\n  holdModeGet = false;\n  backendMode = 'low';\n  modeGetHolds.shift()(); await staleLoad; await flush();\n  out.staleInitial = {meta: modelMeta.textContent, value: modelSelect.value};\n\n  // Race: cloud then low. Only the latest low may win; a late cloud response\n  // must not leave backendMode=cloud after low was confirmed.\n  modelSelect.value = 'cloud'; modelSelect.onchange();\n  modelSelect.value = 'low'; modelSelect.onchange();\n  await flush();\n  out.pending_after_two = postQueue.length;\n  const q = postQueue.splice(0);\n  if (q.length >= 2) {\n    // parent-style concurrent handlers: resolve low first, then stale cloud\n    backendMode = 'low'; q[1].resolve(resp(200, {ok: true, mode: 'low'})); await flush();\n    backendMode = 'cloud'; q[0].resolve(resp(200, {ok: true, mode: 'cloud'})); await flush();\n  } else {\n    backendMode = 'cloud'; q[0].resolve(resp(200, {ok: true, mode: 'cloud'})); await flush(); await flush();\n    const q2 = postQueue.splice(0);\n    if (q2.length) { backendMode = 'low'; q2[0].resolve(resp(200, {ok: true, mode: 'low'})); await flush(); }\n  }\n  out.race = {backendMode, meta: modelMeta.textContent, pill: modePill.textContent, posts: postQueue.length};\n\n  // Explicit failure: POST 500 must read back authoritative mode.\n  await loadScenarios(); await flush();\n  const getBefore = getModeCalls;\n  modelSelect.value = 'cloud'; modelSelect.onchange(); await flush();\n  const bad = postQueue.shift();\n  backendMode = 'balanced';\n  bad.resolve(resp(500, {ok: false, error: 'switch rejected'})); await flush(); await flush();\n  out.failure = {meta: modelMeta.textContent, reads: getModeCalls - getBefore,\n                 toast: toasts.slice(-1)[0] || ''};\n\n  // Uncertain reply: POST throws + readback throws -> unverified, no retry.\n  await loadScenarios(); await flush();\n  const postsBefore = postQueue.length;\n  modelSelect.value = 'hybrid'; modelSelect.onchange(); await flush();\n  const uncertainReq = postQueue.shift();\n  modeGetFail = true;\n  uncertainReq.reject(new Error('timeout')); await flush(); await flush();\n  modeGetFail = false;\n  out.uncertain = {meta: modelMeta.textContent, posts: postQueue.length - postsBefore,\n                   toast: toasts.slice(-1)[0] || ''};\n\n  // 503 readback must not confirm/fake a mode.\n  await loadScenarios(); await flush();\n  modelSelect.value = 'cloud'; modelSelect.onchange(); await flush();\n  const bad503Req = postQueue.shift();\n  modeGetStatus = 503;\n  bad503Req.resolve(resp(500, {ok: false, error: 'switch rejected'})); await flush(); await flush();\n  out.bad503 = {meta: modelMeta.textContent, disabled: modelSelect.disabled};\n  modeGetStatus = 200;\n\n  // 200 but contract invalid -> unverified, not balanced.\n  modeGetPayload = {};\n  await loadScenarios(); await flush();\n  out.invalid200 = {meta: modelMeta.textContent};\n  modeGetPayload = null;\n\n  // Recovery with a genuinely valid authority response.\n  await loadScenarios(); await flush();\n  out.recovered = {meta: modelMeta.textContent};\n\n  // Both real entry handlers share the same serialized write chain.\n  writeStarts = 0; maxWriteStarts = 0; postQueue = []; globalPostQueue = [];\n  await loadScenarios(); await flush();\n  const modePending = modelModeSwitch('cloud'); await flush();\n  const startsAfterMode = writeStarts;\n  const globalPending = applyGlobalModel(); await flush();\n  out.globalConcurrent = {startsAfterMode,\n                          maxBeforeResolve: maxWriteStarts};\n  postQueue.shift().resolve(resp(200, {ok: true, mode: 'cloud'})); await modePending; await flush();\n  out.afterMode = {starts: writeStarts, globalPending: globalPostQueue.length};\n  globalPostQueue.shift().resolve(resp(200, {ok: true, provider: 'deepseek', model: 'chat'}));\n  await globalPending; await flush();\n  out.globalFinal = {maxWriteStarts, meta: modelMeta.textContent,\n                     msg: globalModelMsg.textContent};\n  // Global first, then topbar: final confirmed must be the queued topbar low.\n  writeStarts = 0; maxWriteStarts = 0; postQueue = []; globalPostQueue = [];\n  await loadScenarios(); await flush();\n  const globalFirst = applyGlobalModel(); await flush();\n  const startsGlobal = writeStarts;\n  const lowPending = modelModeSwitch('low'); await flush();\n  const startsAfterLowEnqueue = writeStarts;\n  globalPostQueue.shift().resolve(resp(200, {ok: true, provider: 'deepseek', model: 'chat'}));\n  await globalFirst; await flush(); await flush();\n  postQueue.shift().resolve(resp(200, {ok: true, mode: 'low'}));\n  await lowPending; await flush();\n  out.globalFirst = {startsGlobal, startsAfterLowEnqueue, finalMeta: modelMeta.textContent,\n                     maxWriteStarts};\n\n  // Bad JSON on a 200 mode response must not confirm the requested value.\n  await loadScenarios(); await flush();\n  postQueue = []; writeStarts = 0; maxWriteStarts = 0;\n  modelSelect.value = 'cloud'; modelSelect.onchange(); await flush();\n  const badJsonReq = postQueue.shift();\n  badJsonReq.resolve({status: 200, ok: true, json: async () => { throw new Error('bad json'); }});\n  await flush(); await flush();\n  out.badJson = {meta: modelMeta.textContent, toast: toasts.slice(-1)[0] || ''};\n\n  // Global empty/bad JSON must not be reported as switched.\n  await loadScenarios(); await flush();\n  globalPostQueue = []; writeStarts = 0; maxWriteStarts = 0;\n  const globalBad = applyGlobalModel(); await flush();\n  globalPostQueue.shift().resolve({status: 200, ok: true, json: async () => ({})});\n  await globalBad; await flush();\n  out.globalBad = {meta: modelMeta.textContent, msg: globalModelMsg.textContent};\n  // Cold start legal custom/no selection: options + handler must exist.\n  backendMode = 'custom'; customStatusName = ''; customItems = [];\n  await loadScenarios(); await flush();\n  out.customEmpty = {meta: modelMeta.textContent, value: modelSelect.value,\n                     handler: typeof modelSelect.onchange, options: modelSelect.options.map(o => o.value)};\n\n  // Legal custom with confirmed name.\n  customStatusName = 'foo'; customItems = [{name: 'foo', label: 'Foo'}];\n  await loadScenarios(); await flush();\n  out.customSelected = {meta: modelMeta.textContent, value: modelSelect.value,\n                        options: modelSelect.options.map(o => o.value)};\n\n  // Initial 503: handler remains usable; manual switch then confirms.\n  customStatusName = ''; customItems = [];\n  modeGetStatus = 503;\n  await loadScenarios(); await flush();\n  out.cold503 = {meta: modelMeta.textContent, handler: typeof modelSelect.onchange};\n  modeGetStatus = 200;\n  modelSelect.value = 'low'; modelModeSwitch('low'); await flush();\n  postQueue.shift().resolve(resp(200, {ok: true, mode: 'low'})); await flush(); await flush();\n  out.coldRecovered = {meta: modelMeta.textContent};\n  // Real settings sequence: old preset mode + confirmed custom name.\n  backendMode = 'low'; customStatusName = 'fixture';\n  customItems = [{name: 'fixture', label: 'Fixture'}];\n  await loadScenarios(); await flush();\n  out.realSequence = {meta: modelMeta.textContent, value: modelSelect.value};\n\n  // 503 read: explicit unverified placeholder selected, presets still selectable.\n  backendMode = 'low'; customStatusName = ''; customItems = [];\n  modeGetStatus = 503;\n  await loadScenarios(); await flush();\n  out.placeholder = {meta: modelMeta.textContent, value: modelSelect.value,\n                     hasPlaceholder: modelSelect.options.some(o => o.value === '__unverified'),\n                     presets: modelSelect.options.filter(o => ['low','balanced','hybrid','cloud'].includes(o.value)).map(o => o.value)};\n  modeGetStatus = 200;\n  console.log('@@MODEL@@' + JSON.stringify(out));\n})().catch(e => { console.error(e && e.stack || e); process.exit(1); });\n"

    def test_model_mode_switch_serialized_and_nonconfirmed_never_wins(self):
        text = self.text
        start = text.index("  const SCENARIOS = [")
        end = text.index("  loadScenarios();", start) + len("  loadScenarios();")
        block = text[start:end]
        gstart = text.index("  async function applyGlobalModel() {")
        gend = text.index("  async function modelRoute()", gstart)
        harness = self._model_harness_prologue + block + text[gstart:gend] + self._model_harness_epilogue
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False,
                                         encoding="utf-8") as f:
            f.write(harness)
            path = f.name
        try:
            proc = subprocess.run([NODE, path], capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=20)
        finally:
            pathlib.Path(path).unlink(missing_ok=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        line = [x for x in proc.stdout.splitlines() if x.startswith("@@MODEL@@")]
        self.assertEqual(len(line), 1, proc.stdout + proc.stderr)
        out = json.loads(line[0][len("@@MODEL@@"):])
        self.assertEqual(out["initial"], "本地增强")
        self.assertEqual(out["staleInitial"]["meta"], "API 模式", out)
        self.assertEqual(out["staleInitial"]["value"], "cloud", out)
        self.assertEqual(out["race"]["backendMode"], "low", out)
        self.assertEqual(out["race"]["meta"], "免费本地", out)
        self.assertIn("切换失败", out["failure"]["toast"])
        self.assertGreater(out["failure"]["reads"], 0, out)
        self.assertEqual(out["failure"]["meta"], "本地增强", out)
        self.assertEqual(out["uncertain"]["meta"], "模型未验证", out)
        self.assertEqual(out["uncertain"]["posts"], 0, out)
        self.assertEqual(out["bad503"]["meta"], "模型未验证", out)
        self.assertFalse(out["bad503"]["disabled"], out)
        self.assertEqual(out["invalid200"]["meta"], "模型未验证", out)
        self.assertEqual(out["recovered"]["meta"], "本地增强", out)
        self.assertEqual(out["globalConcurrent"]["startsAfterMode"], 1, out)
        self.assertLessEqual(out["globalConcurrent"]["maxBeforeResolve"], 1, out)
        self.assertEqual(out["afterMode"]["globalPending"], 1, out)
        self.assertLessEqual(out["globalFinal"]["maxWriteStarts"], 1, out)
        self.assertEqual(out["globalFirst"]["startsGlobal"], 1, out)
        self.assertEqual(out["globalFirst"]["startsAfterLowEnqueue"], 1, out)
        self.assertLessEqual(out["globalFirst"]["maxWriteStarts"], 1, out)
        self.assertEqual(out["globalFirst"]["finalMeta"], "免费本地", out)
        self.assertNotIn("已切换", out["badJson"]["toast"], out)
        self.assertEqual(out["badJson"]["meta"], "本地增强", out)
        self.assertNotIn("已切换", out["globalBad"]["msg"], out)
        self.assertEqual(out["globalBad"]["meta"], "模型未验证", out)
        self.assertEqual(out["customEmpty"]["meta"], "未选预设", out)
        self.assertEqual(out["customEmpty"]["handler"], "function", out)
        self.assertIn("custom", out["customEmpty"]["options"], out)
        self.assertEqual(out["customSelected"]["meta"], "模型 · Foo", out)
        self.assertEqual(out["customSelected"]["value"], "custom:foo", out)
        self.assertEqual(out["cold503"]["handler"], "function", out)
        self.assertEqual(out["coldRecovered"]["meta"], "免费本地", out)
        self.assertEqual(out["realSequence"]["meta"], "模型 · Fixture", out)
        self.assertEqual(out["realSequence"]["value"], "custom:fixture", out)
        self.assertEqual(out["placeholder"]["meta"], "模型未验证", out)
        self.assertEqual(out["placeholder"]["value"], "__unverified", out)
        self.assertTrue(out["placeholder"]["hasPlaceholder"], out)
        self.assertEqual(out["placeholder"]["presets"], ["low", "balanced", "hybrid", "cloud"], out)


if __name__ == "__main__":
    unittest.main()
