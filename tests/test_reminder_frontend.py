# -*- coding: utf-8 -*-
"""提醒前端提示的静态 + 受控 DOM 回归（WebView 不可用时用 node 执行 head 脚本）。

要求：
  - 提示只落在提醒/定时报表通道，且绑定正确提醒（trigger_id），不冒充主动推送；
  - 页面会话内按 outbox id 去重，不跨标签页串用；
  - 必须先真正显示，等服务器 ack 成功后才算已确认；ack 失败不重复弹、下轮只补回执。
"""
import json
import pathlib
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
HTML = ROOT / "web" / "chat.html"
NODE = shutil.which("node")


def _read():
    return HTML.read_text(encoding="utf-8")


def _head_script(text):
    start = text.index("<script>document.documentElement.dataset.theme")
    start = text.index(">", start) + 1
    end = text.index("</script>", start)
    return text[start:end]


def _main_hint_hook(text):
    start = text.index("window.__zhShowReminder = function")
    return text[start:text.index("\n  };", start) + len("\n  };")]


class ReminderHintContractTest(unittest.TestCase):
    def setUp(self):
        self.text = _read()
        self.head = _head_script(self.text)

    def test_poll_only_targets_reminder_channels(self):
        self.assertIn("REMINDER_CHANNEL_LABELS", self.head)
        self.assertIn("{ reminder: '提醒', report: '定时报表' }", self.head)
        self.assertIn("Object.prototype.hasOwnProperty.call(REMINDER_CHANNEL_LABELS",
                      self.head)
        self.assertIn("String(x.channel || '')", self.head)
        # 旧 bug：把所有 unread outbox（含主动推送）都当提醒弹，而且直接调用了
        # IIFE 内的 toast（head 里根本访问不到）。
        self.assertNotIn("items.forEach(x => toast('提醒：' + x.message, 12000))",
                         self.text)
        self.assertNotIn("toast(", self.head,
                         "head 脚本不能直接调用主界面 IIFE 内的 toast")
        self.assertIn("window.__zhShowReminder", self.head)

    def test_hint_is_shown_before_ack_and_ack_requires_success(self):
        show_at = self.head.index("window.__zhShowReminder(")
        save_at = self.head.index("reminderSaveShown(shown)")
        ack_at = self.head.index("/api/reminders/read")
        clear_at = self.head.index("reminderSaveShown(new Set())")
        self.assertLess(show_at, save_at, "先真正显示，再记入待回执")
        self.assertLess(save_at, ack_at, "显示之后才回执")
        self.assertLess(ack_at, clear_at, "服务器确认后才清待回执")
        self.assertIn("const ack = await fetch('/api/reminders/read'", self.head)
        self.assertIn("if (!ok) continue;", self.head,
                      "没有真正显示就不回执")
        self.assertIn("if (!ack || !ack.ok) return;", self.head,
                      "ack 失败必须保留待回执，不能算确认")
        # 只回执本会话显示过的 id，不能把整页 items 一把梭。
        self.assertNotIn("items.map(x => x.id)", self.text)
        self.assertIn("body: JSON.stringify({ ids: Array.from(shown) })", self.head)

    def test_hint_scope_is_per_tab_session_and_per_reminder(self):
        self.assertIn("REMINDER_SHOWN_KEY", self.head)
        self.assertIn("sessionStorage", self.head,
                      "已显示去重应按标签页会话语义，而不是全局/永久")
        self.assertNotIn("localStorage.setItem(REMINDER_SHOWN_KEY", self.head)
        self.assertIn("shown.has(id)", self.head)
        self.assertIn("trigger_id", self.head)
        self.assertIn("kind: String(x.channel) === 'report' ? 'report' : 'reminder'",
                      self.head)

    def test_main_ui_hook_renders_scoped_hint_and_refuses_hidden_page(self):
        hook = _main_hint_hook(self.text)
        self.assertIn("if (document.visibilityState === 'hidden') return false;", hook)
        self.assertIn("item.trigger_id", hook)
        self.assertIn("item.kind === 'report' ? '定时报表' : '提醒'", hook)
        self.assertIn("toast(label + tag + '：'", hook)
        self.assertIn("String(item.message).slice(0, 500)", hook)


@unittest.skipUnless(NODE, "node is required for controlled reminder hint checks")
class ReminderHintInteractiveTest(unittest.TestCase):
    """把 chat.html 的 head 轮询脚本放进受控 DOM/网络替身里执行。"""

    HARNESS = r'''
const vm = require('vm');
const HEAD = %s;
const scenario = %s;
(async () => {
  function newStorage() {
    const m = Object.create(null);
    return {getItem: k => (k in m ? m[k] : null),
            setItem: (k, v) => { m[k] = String(v); },
            removeItem: k => { delete m[k]; }};
  }
  const calls = {pending: 0, ack: []};
  const hints = [];
  const session = newStorage();
  const pendingQueue = (scenario.pending || []).slice();
  const ackResults = (scenario.ackResults || []).slice();
  const windowObj = {};
  const sandbox = {
    console: {log() {}, error() {}},
    document: {documentElement: {dataset: {}},
               visibilityState: scenario.hidden ? 'hidden' : 'visible'},
    localStorage: {getItem: () => null, setItem() {}},
    sessionStorage: session,
    setInterval: () => 0,
    setTimeout: () => 0,
    JSON, Map, Set, Number, String, Object, Array, Promise, Error, Date,
    fetch: async (url, init) => {
      if (url === '/api/reminders/pending') {
        calls.pending += 1;
        const items = pendingQueue.length ? pendingQueue.shift() : [];
        return {ok: true, status: 200, json: async () => ({items})};
      }
      if (url === '/api/reminders/read') {
        const body = JSON.parse((init && init.body) || '{}');
        calls.ack.push(body.ids || []);
        const ok = ackResults.length ? ackResults.shift() : true;
        return {ok: ok, status: ok ? 200 : 503, json: async () => ({ok: ok})};
      }
      throw new Error('unexpected ' + url);
    }
  };
  sandbox.window = windowObj;
  if (!scenario.hintMissing) {
    windowObj.__zhShowReminder = (item) => {
      if (scenario.hintReturns === false) return false;
      hints.push(item);
      return true;
    };
  }
  vm.createContext(sandbox);
  vm.runInContext(HEAD, sandbox);
  const rounds = scenario.rounds || 1;
  for (let i = 0; i < rounds; i++) { await sandbox.reminderPoll(); }
  console.log('@@REM@@' + JSON.stringify({
    pendingCalls: calls.pending,
    ackCalls: calls.ack,
    hints: hints,
    stored: session.getItem('chuixue.reminder.shown.v1')
  }));
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
'''

    def _run(self, scenario):
        text = _read()
        harness = self.HARNESS % (
            json.dumps(_head_script(text), ensure_ascii=True),
            json.dumps(scenario, ensure_ascii=True))
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False,
                                         encoding="utf-8") as f:
            f.write(harness)
            path = f.name
        try:
            proc = subprocess.run([NODE, path], capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=30)
        finally:
            pathlib.Path(path).unlink(missing_ok=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        lines = [x for x in proc.stdout.splitlines() if x.startswith("@@REM@@")]
        self.assertEqual(len(lines), 1, proc.stdout + proc.stderr)
        return json.loads(lines[0][len("@@REM@@"):])

    def _item(self, oid=1, channel="reminder", trigger_id=7, message="喝水"):
        return {"id": oid, "channel": channel, "trigger_id": trigger_id,
                "message": message, "is_read": 0}

    def test_foreign_channels_are_not_hints_and_ack_follows_display(self):
        out = self._run({
            "pending": [[self._item(), self._item(2, "cli", 9, "主动推送"),
                         self._item(3, "report", 8, "报表已生成")], []],
            "ackResults": [True],
            "rounds": 2,
        })
        ids = [h["id"] for h in out["hints"]]
        self.assertEqual(ids, [1, 3], "只有提醒/报表通道才是提醒提示")
        self.assertEqual([h["kind"] for h in out["hints"]], ["reminder", "report"])
        self.assertEqual([h["trigger_id"] for h in out["hints"]], [7, 8])
        self.assertEqual(out["ackCalls"], [[1, 3]], "只回执真正显示过的条目")
        self.assertEqual(out["stored"], "[]", "服务器确认成功后清空待回执")
        self.assertEqual(out["pendingCalls"], 2)

    def test_ack_failure_does_not_duplicate_hint_and_retries_ack(self):
        item = self._item()
        out = self._run({
            "pending": [[item], [item], []],
            "ackResults": [False, True],
            "rounds": 3,
        })
        self.assertEqual(len(out["hints"]), 1, "ack 未确认时不得重复弹同一条")
        self.assertEqual(out["ackCalls"], [[1], [1]], "下一轮只补回执")
        self.assertEqual(out["stored"], "[]", "确认成功后才清")

    def test_not_ready_or_hidden_page_never_acks(self):
        out = self._run({"pending": [[self._item()]], "hintMissing": True})
        self.assertEqual(out["hints"], [])
        self.assertEqual(out["ackCalls"], [], "界面没显示就不能回执")
        self.assertEqual(out["pendingCalls"], 1)
        hidden = self._run({"pending": [[self._item()]], "hidden": True})
        self.assertEqual(hidden["pendingCalls"], 0, "页面隐藏时连取都不取")
        self.assertEqual(hidden["ackCalls"], [])

    def test_display_false_never_acks_and_does_not_clear_pending(self):
        out = self._run({"pending": [[self._item()], [self._item()]],
                         "hintReturns": False, "rounds": 2})
        self.assertEqual(out["ackCalls"], [])
        self.assertEqual(out["stored"], None)


if __name__ == "__main__":
    unittest.main()
