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

    def test_task_rail_items_are_keyboard_accessible_native_buttons(self):
        self.assertIn('<button type="button" class="task-item', self.text)
        self.assertNotIn('<div class="task-item', self.text)
        self.assertIn("focusWasInRail", self.text)
        self.assertIn("if (collapsed && focusWasInRail && b)", self.text)
        self.assertIn("b.focus();", self.text)
        self.assertIn(".task-item:focus-visible", self.text)
        # 原生 button 由浏览器处理 Enter/Space，不能再有重复 keydown 触发。
        self.assertNotIn("task-item\" +", self.text)


if __name__ == "__main__":
    unittest.main()
