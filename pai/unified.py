# -*- coding: utf-8 -*-
"""统一入口：主应用接管 /task、/tasks、/search 与代码块落盘。"""
from __future__ import annotations

from pai import paths

import datetime
import hashlib
import json
import os
import pathlib
import re
import sqlite3
import threading
import time
import uuid

from pai import atomic as AT

ROOT = pathlib.Path(__file__).resolve().parent.parent
DB = paths.DATA_DIR / "tasks.db"
SCRIPTS = paths.WORKSPACE / "scripts"
_LOCK = threading.Lock()

CAPABILITY = {
    "name": "统一命令入口",
    "switch_env": "PAI_UNIFIED",
    "default_on": True,
    "stores_user_text": False,
    "network": False,
    "degrade": "未知命令=返回用法；任务失败=记录错误；代码只存不执行",
    "approval": "ADR-046：本地命令入口，不新增开关",
}


def _conn():
    DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(DB), timeout=10)
    c.execute("""CREATE TABLE IF NOT EXISTS reminders(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        time_str TEXT NOT NULL,
        prompt TEXT NOT NULL,
        last_run TEXT,
        enabled INTEGER NOT NULL DEFAULT 1,
        action TEXT NOT NULL DEFAULT 'reminder',
        payload TEXT NOT NULL DEFAULT ''
    )""")
    cols = {r[1] for r in c.execute("PRAGMA table_info(reminders)")}
    if "action" not in cols:
        c.execute("ALTER TABLE reminders ADD COLUMN action TEXT NOT NULL DEFAULT 'reminder'")
    if "payload" not in cols:
        c.execute("ALTER TABLE reminders ADD COLUMN payload TEXT NOT NULL DEFAULT ''")
    # core batch item3：提醒的领取/投递状态（按 提醒 id + 当天 唯一）。
    # 只新增不存在的表，reminders 旧列与 last_run 语义原样保留，旧库直接可用。
    c.execute("""CREATE TABLE IF NOT EXISTS reminder_runs(
        rid INTEGER NOT NULL,
        day TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'claimed',
        token TEXT NOT NULL DEFAULT '',
        owner TEXT NOT NULL DEFAULT '',
        attempts INTEGER NOT NULL DEFAULT 0,
        outbox_hwm INTEGER NOT NULL DEFAULT -1,
        outbox_id INTEGER NOT NULL DEFAULT 0,
        channel TEXT NOT NULL DEFAULT '',
        message TEXT NOT NULL DEFAULT '',
        result TEXT NOT NULL DEFAULT '',
        last_error TEXT NOT NULL DEFAULT '',
        next_retry_at TEXT NOT NULL DEFAULT '',
        claimed_at TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL DEFAULT '',
        delivered_at TEXT NOT NULL DEFAULT '',
        PRIMARY KEY(rid, day)
    )""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_reminder_runs_state "
              "ON reminder_runs(state, updated_at)")
    c.row_factory = sqlite3.Row
    c.commit()
    return c


def add_task(time_str, prompt, name="手动任务", action="reminder", payload=""):
    try:
        datetime.datetime.strptime(time_str, "%H:%M")
    except ValueError:
        return "时间格式不对，用 HH:MM，例如 21:30。"
    prompt = str(prompt or "").strip()
    if not prompt:
        return "任务内容为空。"
    c = _conn()
    try:
        c.execute("INSERT INTO reminders(name,time_str,prompt,action,payload) VALUES(?,?,?,?,?)",
                  (str(name or "手动任务"), time_str, prompt, str(action or "reminder"), str(payload or "")))
        c.commit()
    finally:
        c.close()
    return "已加%s「%s」，每天 %s：%s" % ("定时报表" if action == "report" else "提醒",
                                     name or "手动任务", time_str, prompt)


def list_tasks():
    c = _conn()
    try:
        rows = c.execute("SELECT id,name,time_str,prompt,last_run,action FROM reminders WHERE enabled=1 ORDER BY id").fetchall()
    finally:
        c.close()
    if not rows:
        return "暂无提醒。用“提醒：21:30 喝水”加一个。"
    return "\n".join("- #%s%s「%s」每天 %s：%s（上次 %s）" % (
        i, "[报表]" if a == "report" else "", n, t, p, r or "还没跑过") for i, n, t, p, r, a in rows)


def update_task(rid, time_str=None, prompt=None, name=None):
    c = _conn()
    try:
        row = c.execute("SELECT id,time_str,prompt,name FROM reminders WHERE id=?", (rid,)).fetchone()
        if not row:
            return "没有这条提醒：%s" % rid
        t = str(time_str or row[1])
        p = str(prompt or row[2])
        n = str(name or row[3])
        try:
            datetime.datetime.strptime(t, "%H:%M")
        except ValueError:
            return "时间格式不对，用 HH:MM"
        c.execute("UPDATE reminders SET time_str=?,prompt=?,name=? WHERE id=?", (t, p, n, rid))
        c.commit()
        return "已更新提醒 #%s：每天 %s %s" % (rid, t, p)
    finally:
        c.close()


def delete_task(rid):
    c = _conn()
    try:
        cur = c.execute("DELETE FROM reminders WHERE id=?", (rid,))
        c.commit()
        return "已删除提醒 #%s" % rid if cur.rowcount else "没有这条提醒：%s" % rid
    finally:
        c.close()


def _search(mem, q):
    rows = mem.recall(q, k=5) if mem is not None else []
    if not rows:
        return "记忆里没找到「%s」。" % q
    out = ["记忆里找到 %d 条：" % len(rows)]
    for r in rows:
        it = r.get("item") or {}
        if it.get("type") == "episode":
            out.append("- [%s] %s" % (it.get("ts", ""), str(it.get("content") or "")[:180]))
        else:
            out.append("- %s %s = %s" % (it.get("subject"), it.get("predicate"), it.get("object")))
    return "\n".join(out)


def save_code_blocks(text):
    blocks = re.findall(r"```(?:python|py)?\n(.*?)```", str(text or ""), re.S)
    if not blocks:
        return []
    SCRIPTS.mkdir(parents=True, exist_ok=True)
    saved = []
    for i, code in enumerate(blocks, 1):
        name = datetime.datetime.now().strftime("%Y%m%d-%H%M%S") + "-%d.py" % i
        p = SCRIPTS / name
        if p.exists():
            continue
        AT.write_text(p, code.strip() + "\n", encoding="utf-8")
        saved.append(str(p))
    return saved


def _jobs(text):
    from pai import job_runner as JR
    if not JR.enabled():
        return "长任务未开启（PAI_JOB_RUNNER）"
    if text in ("长任务", "任务队列"):
        rows = JR.list_jobs()
        if not rows:
            return "还没有长任务。用“长任务：标题”创建。"
        return "长任务：\n" + "\n".join(
            "- [%s] %s%s" % (x.get("status") or "", x.get("title") or "", " · 已批准" if x.get("approved") else " · 未批准")
            for x in rows[:20])
    m = re.match(r"^长任务[:：]\s*(.+)$", text)
    if m:
        row = JR.create(m.group(1).strip())
        return "已创建长任务：%s（%s）" % (row.get("title"), row.get("id"))
    return None


def _mcp(text="MCP"):
    from pai import mcp_client as MC
    import json
    if text.upper() in ("MCP市场", "MCP：市场", "MCP:市场"):
        return "MCP 市场：http://127.0.0.1:8753/mcp"
    rows = MC.servers()
    if text.upper() == "MCP":
        return "MCP 服务：\n" + ("\n".join("- " + str(x.get("name")) for x in rows) if rows else "没有配置 MCP 服务。") + \
               "\n\n调用：MCP：调用 <服务> <工具> {json参数}"
    m = re.match(r"^MCP[:：]\s*调用\s+(\S+)\s+(\S+)\s*(.*)$", text, re.I)
    if not m:
        return "MCP 调用格式：MCP：调用 demo echo {\"text\":\"hi\"}"
    server, tool, raw = m.group(1), m.group(2), (m.group(3) or "{}").strip()
    try:
        args = json.loads(raw or "{}")
        if not isinstance(args, dict):
            raise ValueError("参数必须是 JSON 对象")
    except Exception as e:
        return "MCP 参数不是合法 JSON：%s" % e
    from pai import approval_token as TOK
    TOK.issue("mcp", "MCP %s/%s" % (server, tool),
              action={"type": "mcp", "server": server, "tool": tool, "args": args})
    return "已提交待审批（MCP %s/%s），去 http://127.0.0.1:8753/approvals" % (server, tool)


def _continuity():
    from pai import continuity as CT
    from pai import profile as PF
    d = CT.all_threads(PF.current())
    due = CT.due(PF.current())
    lines = []
    for x in (d or [])[:10]:
        lines.append("- " + str(x.get("title") or x.get("id") or ""))
    for x in (due or [])[:10]:
        lines.append("- [到期] " + str(x.get("title") or x.get("id") or ""))
    return "续线：\n" + ("\n".join(lines) if lines else "没有续线。")


def _agents():
    from pai import agent_registry as AR
    rows = AR.list_agents()
    return "代理：\n" + ("\n".join("- " + str(x.get("name") or x.get("id")) for x in rows) if rows else "没有代理。")


def _models():
    from pai import model_packs as MP
    rows = MP.installed()
    return "模型包：\n" + ("\n".join("- " + str(x.get("name") or x.get("id") or x) for x in rows) if rows else "没有模型包。")


def _code(text, mem=None):
    from pai import code_agent as CODE
    from pai import paths
    root = str(paths.WORKSPACE)
    if text == "代码":
        return "代码命令：\n- 代码：搜 关键词\n- 代码：读 相对路径\n（写文件仍走 /api/code/apply 审批）"
    m = re.match(r"^代码[:：]\s*搜\s+(.+)$", text)
    if m:
        rows = CODE.search(root, m.group(1), 20)
        return "代码搜索：\n" + ("\n".join("- %s:%s %s" % (x.get("path"), x.get("line"), x.get("text")) for x in rows) if rows else "没有结果")
    m = re.match(r"^代码[:：]\s*运行\s+(.+)$", text)
    if m:
        try:
            return str(CODE.run_snippet(m.group(1)))
        except Exception as e:
            return "代码运行失败：%s" % e
    m = re.match(r"^代码[:：]\s*读\s+(.+)$", text)
    if m:
        out = CODE.read_file(root, m.group(1).strip())
        return "文件：%s\nsha：%s\n\n%s" % (out.get("path"), (out.get("sha256") or "")[:12], out.get("content") or "")
    return None


def _writing(text):
    m = re.match(r"^写作[:：]\s*(.+)$", text)
    if not m:
        return "写作命令：写作：主题"
    from pai import model_gateway as M10
    out = M10.complete("请写一段关于“%s”的文字。直接给正文。" % m.group(1).strip())
    return str(out[0].get("output") or "") if out else "模型没有返回"


def _misc(text, mem=None):
    if text.startswith("代理：") or text.startswith("代理:"):
        text = "规划：" + text[3:].lstrip()
    if text.upper() == "ROI":
        from pai import roi as ROI
        import json
        return "ROI：\n" + json.dumps(ROI.dashboard(), ensure_ascii=False)[:1500]
    if text == "贾维斯":
        from pai import jarvis as JV
        from pai import profile as PF
        return "贾维斯：\n" + str(JV.brief(PF.current(), None))
    if text in ("白名单", "出网白名单"):
        from pai import network_policy as NP
        return "出网白名单：\n" + "\n".join("- " + h for h in NP.allowed_hosts())
    m = re.match(r"^白名单[:：]\s*加\s+(\S+)$", text)
    if m:
        from pai import network_policy as NP
        try:
            NP.allow_host(m.group(1))
            return "已加入出网白名单：%s" % m.group(1)
        except Exception as e:
            return "加入失败：%s" % e
    if text in ("记忆整理", "记忆去重"):
        if mem is None:
            return "记忆未连接"
        return "记忆整理：%s" % mem.dedupe()
    if text in ("语音", "声音"):
        from pai import voice as V
        return "语音：%s（后端 %s）" % ("开" if V.speaking_enabled() else "关", V.backend())
    if text in ("语音：开", "语音:开"):
        from pai import voice as V
        V.set_enabled(True)
        return "语音已开"
    if text in ("语音：关", "语音:关", "停止", "别念了"):
        from pai import voice as V
        V.set_enabled(False); V.stop()
        return "语音已关"
    m = re.match(r"^念[:：]\s*(.+)$", text)
    if m:
        from pai import voice as V
        if not V.speaking_enabled():
            return "语音是关的，先说 语音：开"
        V.speak(m.group(1)); return "开始念"
    if text in ("屏幕", "屏幕：看", "屏幕:看"):
        from pai import desktop_control as DC
        d = DC.windows()
        if not d.get("ok"):
            return "屏幕窗口：%s" % d.get("reason")
        return "屏幕窗口：\n" + "\n".join("- " + str(x.get("title")) for x in d.get("windows", [])[:30])
    if text in ("屏幕：读", "屏幕:读", "看屏幕"):
        import tempfile, pathlib as _p
        from PIL import ImageGrab
        from pai import image_ocr as OCR
        try:
            img = ImageGrab.grab()
            tmp = _p.Path(tempfile.mkdtemp(prefix="zhiheng-screen-")) / "screen.png"
            img.save(tmp)
            text = OCR.extract(tmp.read_bytes(), ".png")
            return "屏幕文字：\n" + str(text)[:4000]
        except Exception as e:
            return "读屏失败：%s" % e
    if text in ("知识：扫描", "知识:扫描", "知识：入库", "知识:入库") or text.startswith("知识：入库 ") or text.startswith("知识:入库 "):
        import pathlib as _p
        from pai import doc_index as DI, file_extract as FE, profile as PF, paths as _paths
        raw = re.sub(r"^知识[:：]\s*(?:入库|扫描)\s*", "", text).strip()
        targets = [_p.Path(raw)] if raw else [_paths.DATA_DIR / "notes", _paths.APP_ROOT / "wiki"]
        roots = [_paths.DATA_DIR.resolve(), _paths.WORKSPACE.resolve(), _paths.APP_ROOT.resolve()]
        files, ok, skipped, errors = [], 0, 0, []
        for target in targets:
            try:
                p = target.expanduser().resolve()
                if not any(p == r or r in p.parents for r in roots):
                    errors.append("%s：不在允许目录" % target); continue
                if p.is_dir():
                    for f in p.rglob("*"):
                        if f.is_file() and f.suffix.lower() in (".txt", ".md", ".pdf", ".docx", ".xlsx", ".xlsm", ".pptx", ".csv", ".json", ".log", ".html", ".htm", ".epub"):
                            files.append(f)
                            if len(files) >= 200: break
                elif p.is_file():
                    files.append(p)
                else:
                    errors.append("%s：不存在" % target)
            except Exception as e:
                errors.append("%s：%s" % (target, e))
        for f in files:
            try:
                data = f.read_bytes()
                out = DI.index(PF.current(), f.name, FE.extract(f.name, data))
                if out.get("skipped"): skipped += 1
                else: ok += 1
            except Exception as e:
                errors.append("%s：%s" % (f.name, e))
        return "知识入库：新增 %d，跳过重复 %d，失败 %d\n%s" % (
            ok, skipped, len(errors), "\n".join("- " + x for x in errors[:10])) if errors else "知识入库：新增 %d，跳过重复 %d" % (ok, skipped)
    if text == "图谱":
        return "记忆图谱：http://127.0.0.1:8753/graph"
    if text in ("安全", "安全中心", "凭据"):
        return "安全中心：http://127.0.0.1:8753/security（只看 Key 是否配置，不显示 Key）"
    if text in ("会议", "会议：列表", "会议:列表"):
        from pai import paths
        d = paths.DATA_DIR / "meetings"
        rows = sorted(d.glob("meeting-*.md"), reverse=True) if d.exists() else []
        return "会议：\n- 聊天页按“会议”开始/结束\n- 纪要目录：%s\n- 最近：%s" % (
            d, ("\n  " + "\n  ".join(x.name for x in rows[:5])) if rows else "暂无纪要")
    if text in ("会议：开始", "会议:开始"):
        return "会议开始需要麦克风，请在聊天页点“会议”按钮；命令行不能直接采音。"
    if text in ("视觉", "看图"):
        from pai import vision as VIS
        return "视觉：%s\n模型：%s\nKey 入口：http://127.0.0.1:8753/security" % (
            "已配置" if VIS.configured() else "未配置",
            os.environ.get("PAI_VISION_MODEL") or "Qwen/Qwen3-VL-32B-Instruct")
    m = re.match(r"^看图[:：]\s*(.+)$", text)
    if m:
        import pathlib as _p
        from pai import vision as VIS, image_ocr as OCR
        path = _p.Path(m.group(1).strip())
        try:
            data = path.read_bytes()
        except Exception as e:
            return "读图失败：%s" % e
        try:
            return str(VIS.describe(data, "image/%s" % path.suffix.lstrip("."), "提取图片中的文字并描述画面。"))
        except Exception as e:
            try:
                return "视觉失败，OCR：\n" + OCR.extract(data, path.suffix)
            except Exception:
                return "视觉/OCR 都失败：%s" % e
    if text in ("文件审批", "待批文件"):
        return "文件审批：http://127.0.0.1:8753/files"
    if text in ("文档导入", "收件箱"):
        from pai import file_extract as FE
        rows = FE.list_inbox()
        if not rows:
            return "收件箱为空：把文件放到 %s" % __import__("pai.paths", fromlist=["INBOX"]).INBOX
        return "收件箱：\n" + "\n".join("- %s（%dKB）" % (x["name"], x["size"] // 1024) for x in rows[:20])
    m = re.match(r"^导入文档[:：]\s*(.+)$", text)
    if m:
        from pai import file_extract as FE, job_runner as JR
        try:
            name, content, chars = FE.ingest_inbox(m.group(1).strip())
            out = JR.create_file_proposal(name, content)
            return "已转成待审批：%s（%d 字）\nhttp://127.0.0.1:8753/files" % (out["filename"], chars)
        except Exception as e:
            return "导入失败：%s" % e
    m = re.match(r"^写文件[:：]\s*(\S+)\s+(.+)$", text)
    if m:
        from pai import job_runner as JR
        try:
            out = JR.create_file_proposal(m.group(1), m.group(2))
            return "已提交文件审批：%s（#%s）\nhttp://127.0.0.1:8753/files" % (out["filename"], out["id"])
        except Exception as e:
            return "提交文件失败：%s" % e
    if text == "模板市场":
        return "模板市场：http://127.0.0.1:8753/templates"
    if text in ("模板库", "模板"):
        return "模板库：\n- 模板：周报 标题\n- 模板：会议 标题\n- 模板：预算 标题\n- 模板：项目计划 标题\n- 模板：报价单 标题\n- 模板：合同 标题\n- 模板：发票 标题\n- 模板：复盘 标题\n- 模板：OKR 标题"
    if text == "知识库":
        from pai import doc_index as DI, wiki as WK, profile as PF
        docs = DI.list_docs(PF.current())
        pages = WK.Wiki().list() if WK.enabled() else []
        mem_count = 0
        if mem is not None:
            try:
                mem_count = int((mem.health().get("memory") or {}).get("memory_item") or 0)
            except Exception:
                mem_count = 0
        return "知识库：\n- 文档：%d 份\n- Wiki：%d 页（%s）\n- 记忆档案：%d 条\n用“知识：关键词”检索" % (
            len(docs), len(pages), "开" if WK.enabled() else "关", mem_count)
    if text in ("知识：开", "知识:开"):
        from pai import wiki as WK
        WK.set_enabled(True)
        return "Wiki 已开"
    if text in ("知识：关", "知识:关"):
        from pai import wiki as WK
        WK.set_enabled(False)
        return "Wiki 已关"
    m = re.match(r"^知识[:：]\s*(.+)$", text)
    if m:
        q = m.group(1).strip()
        from pai import doc_index as DI, wiki as WK, profile as PF
        hits = []
        try:
            for x in DI.search_all(PF.current(), q, 5):
                hits.append(("文档:%s#%s" % (x.get("name"), x.get("seq")), x.get("text", "")[:300],
                             float(x.get("score") or 0)))
        except Exception:
            pass
        if WK.enabled():
            try:
                for p_ in WK.Wiki().search(q, 5):
                    hits.append(("wiki:%s" % p_.get("slug"), str(p_.get("_body") or "")[:300], 1.0))
            except Exception:
                pass
        try:
            for x in (mem.recall(q, k=5) if mem is not None else []):
                it = x.get("item") or {}
                if it.get("type") == "episode":
                    label = "记忆:对话"
                    text = str(it.get("content") or "")
                else:
                    label = "记忆:%s/%s" % (it.get("subject") or "", it.get("predicate") or "")
                    text = str(it.get("object") or "")
                if text.strip():
                    hits.append((label, text[:300], float(x.get("relevance") or 0)))
        except Exception:
            pass
        seen, uniq = set(), []
        for n, t, sc in sorted(hits, key=lambda x: -float(x[2] or 0)):
            key = t.replace("\n", " ").strip()[:120]
            if key in seen:
                continue
            seen.add(key); uniq.append((n, t, sc))
        if not uniq:
            return "知识库里没找到「%s」。" % q
        return "知识：「%s」\n" % q + "\n".join(
            "- %s（%.2f）%s" % (n, float(sc or 0), t.replace("\n", " ")) for n, t, sc in uniq[:10])
    if text in ("用量", "成本", "成本面板"):
        from pai import usage as US, model_usage as MU
        t = US.today(); m = MU.summary()
        return ("成本/延迟：\n今日请求 %s，成本 %.4f\n近 200 次成本 %.4f，平均延迟 %ss\n面板：http://127.0.0.1:8753/usage" %
                (t.get("requests", 0), float(t.get("cost") or 0), float(m.get("cost") or 0),
                 m.get("avg_latency", 0)))
    if text in ("规划页面", "计划"):
        return "规划页面：http://127.0.0.1:8753/plans"
    if text in ("协调者", "协调"):
        return ("协调者已就绪。固定入口：\n"
                "/coordinator <目标> | 步骤1 | 步骤2\n"
                "/coordinator step <id> / parallel <id> / status <id> / resume <id>\n"
                "页面：http://127.0.0.1:8753/coordinator")
    if text.startswith("/coordinator") or text.startswith("#协调者"):
        raw = re.sub(r"^(/coordinator|#协调者)\s*", "", text).strip()
        if not raw:
            return ("协调者用法：\n/coordinator <目标> | 步骤1 | 步骤2\n"
                    "/coordinator step <id> / parallel <id> / status <id> / resume <id>")
        m = re.match(r"^(step|parallel|status|resume)\s+(\S+)$", raw)
        try:
            if m:
                op, pid = m.group(1), m.group(2)
                if op == "status":
                    d = coordinator_status(pid)
                    if not d.get("ok"):
                        return "没有这个协调计划：%s" % pid
                    return "协调 %s [%s]\n%s" % (
                        pid, (d.get("plan") or {}).get("status"),
                        "\n".join("- [%s] %s" % (j.get("status"), j.get("title"))
                                   for j in (d.get("jobs") or [])))
                if op == "resume":
                    d = coordinator_resume(pid)
                    return "恢复 %d 步：%s" % (int(d.get("resumed") or 0), pid)
                d = coordinator_step(pid, parallel=(op == "parallel"))
                return "协调执行 %d 步：\n%s" % (
                    int(d.get("parallel") or 0),
                    "\n".join("- %s" % str((x.get("out") or {}).get("result") or x.get("out"))[:800]
                               for x in (d.get("results") or [])))
            if "|" in raw:
                goal, *steps = [x.strip() for x in raw.split("|") if x.strip()]
                d = coordinator_start(goal, steps)
            else:
                d = coordinator_start(raw)
            return "已激活协调 %s：\n%s" % (d["id"], "\n".join("- " + x for x in d["steps"]))
        except Exception as e:
            return "协调失败：%s: %s" % (type(e).__name__, e)
    if text.startswith("协调：") or text.startswith("协调:"):
        raw = re.sub(r"^协调[:：]\s*", "", text).strip()
        m = re.match(r"^(状态|下一步|并行|恢复)\s*(\S*)$", raw)
        try:
            if m:
                op, pid = m.group(1), m.group(2)
                if op == "状态":
                    d = coordinator_status(pid)
                    if not d.get("ok"):
                        return "没有这个协调计划：%s" % pid
                    return "协调 %s [%s]\n%s" % (
                        pid, (d.get("plan") or {}).get("status"),
                        "\n".join("- [%s] %s" % (j.get("status"), j.get("title"))
                                   for j in (d.get("jobs") or [])))
                if op == "恢复":
                    d = coordinator_resume(pid)
                    return "恢复 %d 步：%s" % (int(d.get("resumed") or 0), pid)
                if op == "并行":
                    d = coordinator_step(pid, parallel=True)
                else:
                    d = coordinator_step(pid, parallel=False)
                return "协调执行 %d 步：\n%s" % (
                    int(d.get("parallel") or 0),
                    "\n".join("- %s" % str((x.get("out") or {}).get("result") or x.get("out"))[:800]
                               for x in (d.get("results") or [])))
            explicit = raw.startswith(("read:", "list:", "summary:"))
            d = coordinator_start(raw, [raw] if explicit else None)
            return "已建协调 %s：\n%s" % (d["id"], "\n".join("- " + x for x in d["steps"]))
        except Exception as e:
            return "协调失败：%s: %s" % (type(e).__name__, e)
    if text == "规划":
        from pai import job_runner as JR
        rows = JR.list_plans(10)
        if not rows:
            return "还没有规划。用“规划：目标”生成。"
        return "规划：\n" + "\n".join("- %s [%s] %s（%d 步）" % (
            x.get("id"), x.get("status"), x.get("goal"), len(x.get("steps") or [])) for x in rows)
    m = re.match(r"^规划[:：]\s*(?:生成\s*)?(?!执行|下一步)(.+)$", text)
    if m:
        goal = m.group(1).strip()
        try:
            from pai import model_gateway as M10
            out = M10.complete("把目标拆成 3-7 个可执行步骤，只输出编号列表，不要解释：%s" % goal)
            raw = str(out[0].get("output") or "") if out else ""
            steps = re.findall(r"(?:^|\n)\s*\d+[.、)]\s*(.+)", raw)
            if not steps:
                steps = [x.strip() for x in raw.splitlines() if x.strip()][:7]
        except Exception as e:
            return "规划生成失败：%s" % e
        from pai import job_runner as JR
        plan = JR.create_plan(goal, steps)
        return "已生成规划 %s：\n%s" % (plan["id"], "\n".join("- " + x for x in steps))
    m = re.match(r"^规划[:：]\s*下一步\s*(\S+)$", text)
    if m:
        from pai import job_runner as JR, job_worker as JW
        jobs = [x for x in JR.plan_jobs(m.group(1)) if x.get("status") == "pending"]
        if not jobs:
            return "没有待执行步骤：%s" % m.group(1)
        job = jobs[0]
        dep = job.get("depends_on") or ""
        if dep and (JR.get(dep) or {}).get("status") != "done":
            return "上一步还没完成：%s" % dep
        JR.approve(job["id"], "Boss")
        out = JW.run_once(dry_run=False)
        return "执行下一步：%s\n%s" % (job.get("title"), str(out.get("result") or out)[:1500])
    m = re.match(r"^规划[:：]\s*执行\s*(\S+)$", text)
    if m:
        from pai import job_runner as JR
        plan = JR.get_plan(m.group(1))
        if not plan:
            return "没有这个规划：%s" % m.group(1)
        ids = []
        prev = ""
        for i, step in enumerate(plan.get("steps") or []):
            action_type, action_payload = _plan_action(step)
            action_payload = dict(action_payload or {})
            action_payload.update({"goal": plan.get("goal") or "", "step": step})
            job = JR.create("规划：" + step[:80], prompt=step, agent="planner",
                            action_type=action_type, action_payload=action_payload,
                            depends_on=prev, plan_id=plan["id"], step_index=i)
            ids.append(job["id"])
            prev = job["id"]
        JR.update_plan(plan["id"], "created")
        try:
            from pai import exec_guard as EG
            EG.audit("plan_execute", "medium", "allow", plan["id"], ",".join(ids))
        except Exception:
            pass
        return "已为规划 %s 建 %d 个串行待批准作业：%s" % (plan["id"], len(ids), ", ".join(ids))
    if text in ("依赖", "依赖检查") or text.startswith("依赖：检查") or text.startswith("依赖:检查"):
        from pai import code_agent as CODE, paths
        raw = re.sub(r"^依赖[:：]?\s*检查?\s*", "", text).strip()
        root = raw or str(paths.WORKSPACE)
        try:
            d = CODE.check_deps(root)
        except Exception as e:
            return "依赖检查失败：%s" % e
        if not d.get("ok"):
            return "依赖检查：%s" % d.get("reason")
        return "依赖检查（%s）：\n缺少：%s\n已安装：%d 个" % (
            d.get("root"), ", ".join(d.get("missing") or []) or "无", len(d.get("present") or []))
    if text == "代码隔离":
        from pai import code_agent as CODE
        s_ = CODE.isolation_status()
        return "代码隔离：\n- 测试临时副本：%s\n- 任意片段执行：%s" % (
            "开" if s_["tests"] else "关", "开" if s_["snippet"] else "关（PAI_CODE_EXEC=on 才开）")
    if text in ("主动", "主动提案"):
        from pai import proactive as PA
        rows = PA.proposals()
        return "主动提案：\n" + ("\n".join("- %s %s → %s" % (x.get("id"), x.get("title"), x.get("next_step")) for x in rows) if rows else "暂无到期提案。")
    m = re.match(r"^主动[:：]\s*(批准|拒绝)\s*(\S+)$", text)
    if m:
        from pai import proactive as PA
        try:
            out = PA.approve(m.group(2)) if m.group(1) == "批准" else PA.reject(m.group(2))
            return "主动%s：%s" % (m.group(1), out)
        except Exception as e:
            return "主动%s失败：%s" % (m.group(1), e)
    if text in ("待审批", "审批队列"):
        from pai import approval_token as TOK
        rows = TOK.pending()
        return "待审批：\n" + ("\n".join("- %s %s %s" % (x.get("id"), x.get("kind"), x.get("detail")) for x in rows) if rows else "没有待审批。")
    if text in ("待审批页面",):
        return "待审批页面：http://127.0.0.1:8753/approvals"
    if text == "桌面":
        from pai import desktop_control as DC
        d = DC.windows()
        if not d.get("ok"):
            return "桌面：%s" % d.get("reason")
        return "桌面窗口：\n" + "\n".join("- " + str(x.get("title")) for x in d.get("windows", [])[:30])
    m = re.match(r"^桌面[:：]\s*控件\s+(.+)$", text)
    if m:
        from pai import desktop_control as DC
        d = DC.controls(m.group(1).strip())
        if not d.get("ok"):
            return "读控件失败：%s" % d.get("reason")
        return "控件（%s）：\n" % d.get("title") + "\n".join(
            "- [%s] %s %s" % (x.get("control_type"), x.get("name"), x.get("automation_id") or "")
            for x in d.get("controls", [])[:40])
    m = re.match(r"^桌面[:：]\s*点击\s+(\S+)\s+(.+)$", text)
    if m:
        from pai import approval_token as TOK
        TOK.issue("desktop", "点击 %s/%s" % (m.group(1), m.group(2)),
                  action={"type": "desktop", "kind": "click", "title": m.group(1), "control": m.group(2)})
        return "已提交待审批（桌面点击 %s/%s），去 http://127.0.0.1:8753/approvals" % (m.group(1), m.group(2))
    m = re.match(r"^桌面[:：]\s*输入\s+(\S+)\s+(\S+)\s+(.+)$", text)
    if m:
        from pai import approval_token as TOK
        TOK.issue("desktop", "输入 %s/%s" % (m.group(1), m.group(2)),
                  action={"type": "desktop", "kind": "type_control", "title": m.group(1),
                          "control": m.group(2), "text": m.group(3)})
        return "已提交待审批（桌面输入），去 http://127.0.0.1:8753/approvals"
    m = re.match(r"^桌面[:：]\s*聚焦\s+(.+)$", text)
    if m:
        from pai import approval_token as TOK
        TOK.issue("desktop", "聚焦 " + m.group(1).strip(),
                  action={"type": "desktop", "kind": "focus", "title": m.group(1).strip()})
        return "已提交待审批（桌面聚焦），去 http://127.0.0.1:8753/approvals"
    if text == "浏览器":
        return "浏览器命令：浏览器：任务 URL（高风险会进待审批）\n待审批：http://127.0.0.1:8753/approvals"
    m = re.match(r"^浏览器[:：]\s*点击\s+(\S+)\s+(\S+)$", text)
    if m:
        from pai import approval_token as TOK
        TOK.issue("browser", "点击 " + m.group(2),
                  action={"type": "browser", "url": m.group(1),
                          "actions": [{"action": "click", "selector": m.group(2)}]})
        return "已提交待审批（浏览器点击），去 http://127.0.0.1:8753/approvals"
    m = re.match(r"^浏览器[:：]\s*输入\s+(\S+)\s+(\S+)\s+(.+)$", text)
    if m:
        from pai import approval_token as TOK
        TOK.issue("browser", "输入 " + m.group(2),
                  action={"type": "browser", "url": m.group(1),
                          "actions": [{"action": "fill", "selector": m.group(2), "text": m.group(3)}]})
        return "已提交待审批（浏览器输入），去 http://127.0.0.1:8753/approvals"
    m = re.match(r"^浏览器[:：]\s*等待\s+(\S+)\s+(\d+)$", text)
    if m:
        from pai import approval_token as TOK
        TOK.issue("browser", "等待 %sms" % m.group(2),
                  action={"type": "browser", "url": m.group(1),
                          "actions": [{"action": "wait", "ms": int(m.group(2))}]})
        return "已提交待审批（浏览器等待），去 http://127.0.0.1:8753/approvals"
    m = re.match(r"^浏览器[:：]\s*(?:任务|打开)\s+(\S+)(?:\s+(.+))?$", text)
    if m:
        import json as _json
        from pai import approval_token as TOK
        url = m.group(1).strip()
        actions = []
        if m.group(2):
            try:
                actions = _json.loads(m.group(2))
                if not isinstance(actions, list):
                    raise ValueError
            except Exception:
                return "浏览器动作必须是 JSON 数组"
        TOK.issue("browser", "任务 " + url,
                  action={"type": "browser", "url": url, "actions": actions})
        return "已提交待审批（浏览器 %s，%d 步），去 http://127.0.0.1:8753/approvals" % (url, len(actions))
    if text == "人设":
        from pai import persona_distill as PD
        return "人设：\n" + "\n".join("- " + str(x) for x in PD.list_personas())
    return None


def _reminder_cmd(q):
    if q in ("提醒", "提醒列表"):
        return list_tasks()
    m = re.match(r"^提醒[:：]\s*删\s*(\d+)$", q)
    if m:
        return delete_task(int(m.group(1)))
    m = re.match(r"^提醒[:：]\s*改\s*(\d+)\s+(\d{1,2}:\d{2})\s+(.+)$", q)
    if m:
        return update_task(int(m.group(1)), m.group(2), m.group(3))
    m = re.match(r"^提醒[:：]\s*(\d{1,2}:\d{2})\s+(.+)$", q)
    if m:
        return add_task(m.group(1), m.group(2))
    return None


COORD_READ_ONLY = ("read_text", "list_dir", "summarize_file")


def coord_step(step):
    """协调者步骤分类；只有显式只读前缀能并行。"""
    if isinstance(step, dict):
        text = str(step.get("text") or step.get("prompt") or "").strip()
        action = str(step.get("action") or "agent_step")
        payload = dict(step.get("payload") or {})
        if action in COORD_READ_ONLY and step.get("path"):
            path = str(step.get("path"))
            if path and not os.path.isabs(path):
                path = str(paths.WORKSPACE / path)
            payload.setdefault("path", path)
        if isinstance(step.get("verify"), dict):
            payload["verify"] = dict(step["verify"])
        return action, payload, text or action
    text = str(step or "").strip()
    for prefix, action in (("read:", "read_text"), ("list:", "list_dir"),
                           ("summary:", "summarize_file")):
        if text.lower().startswith(prefix):
            path = text[len(prefix):].strip()
            if path and not os.path.isabs(path):
                path = str(paths.WORKSPACE / path)
            return action, {"path": path}, "%s %s" % (action, path)
    return "agent_step", {}, text


GEN_MARKERS = ("生成", "写一份", "写成", "保存", "输出", "改写成", "整理成", "做一份", "报告文件", "周报文件")


def normalize_steps(steps, goal=""):
    """把模型计划修成可执行：id 连续、deps 只指前面、生成类补最后一步。"""
    out = []
    old_to_new = {}
    for raw in list(steps or []):
        if isinstance(raw, str):
            action, payload, title = coord_step(raw)
            d = {"text": title, "action": action}
            d.update(payload or {})
            old_id = ""
            deps = []
        elif isinstance(raw, dict):
            action, payload, title = coord_step(raw)
            d = dict(raw)
            d["text"] = title
            d["action"] = action
            d["path"] = payload.get("path", d.get("path") or "")
            if payload.get("verify"):
                d["verify"] = payload["verify"]
            old_id = str(raw.get("id") or "")
            deps = raw.get("depends_on") or []
        else:
            continue
        new_id = "s%d" % (len(out) + 1)
        if old_id:
            old_to_new[old_id] = new_id
        d["id"] = new_id
        d["depends_on"] = [old_to_new[x] for x in deps if x in old_to_new]
        out.append(d)
    if any(k in str(goal or "") for k in GEN_MARKERS) and not any(
            x.get("action") == "agent_step" for x in out):
        out.append({"id": "s%d" % (len(out) + 1), "action": "agent_step",
                    "text": "生成/保存最终结果", "description": "根据前序内容生成最终文件",
                    "depends_on": [out[-1]["id"]] if out else []})
    return out


def coordinator_start(goal, steps=None):
    from pai import model_gateway as M10
    from pai import job_runner as JR
    goal = str(goal or "").strip()
    if not goal:
        raise ValueError("目标不能为空")
    if isinstance(steps, str):
        steps = [x.strip() for x in steps.splitlines() if x.strip()]
    steps = [x for x in (steps or []) if str(x).strip()]
    if not steps:
        coord_model = os.environ.get("PAI_COORD_MODEL", "ollama:qwen3-4b-instruct:latest").strip()
        prompt = "把目标拆成 3-6 个可执行步骤，只输出编号列表：%s" % goal
        try:
            out = M10.complete(prompt, models=(coord_model,)) if coord_model else M10.complete(prompt)
        except Exception:
            out = M10.complete(prompt)
        raw = str((out[0] or {}).get("output") or "") if out else ""
        steps = [re.sub(r"^\s*\d+[.、)]\s*", "", x).strip()
                 for x in raw.splitlines() if x.strip()][:6]
    if not steps:
        raise ValueError("没有拆出步骤")
    steps = normalize_steps(steps, goal)
    display = [str(x.get("text") or x.get("action")) for x in steps]
    plan = JR.create_plan(goal, display)
    prev_write = ""
    ids = []
    by_step = {}
    for i, step in enumerate(steps):
        action = step.get("action") or "agent_step"
        title = str(step.get("text") or action)
        payload = {k: v for k, v in step.items() if k not in ("id", "action", "text", "depends_on")}
        if action == "agent_step":
            payload = {"goal": goal, "step": title}
        elif step.get("path"):
            payload["path"] = step["path"]
        if step.get("verify"):
            payload["verify"] = step["verify"]
        dep = ""
        for d in (step.get("depends_on") or []):
            if d in by_step:
                dep = by_step[d]
        if not dep:
            dep = prev_write
        job = JR.create("协调：" + title[:80], prompt=title, agent="coordinator",
                        action_type=action, action_payload=payload,
                        depends_on=dep, plan_id=plan["id"], step_index=i)
        ids.append(job["id"]); by_step[step["id"]] = job["id"]
        if action not in COORD_READ_ONLY:
            prev_write = job["id"]
    JR.update_plan(plan["id"], "created")
    return {"ok": True, "id": plan["id"], "steps": display, "jobs": ids}


def coordinator_status(pid):
    from pai import job_runner as JR
    pid = str(pid or "")
    plan = JR.sync_plan_state(pid) if pid and JR.get_plan(pid) else None
    return {"ok": bool(plan), "plan": plan,
            "jobs": JR.plan_jobs(pid) if plan else [],
            "trajectory": JR.trajectory(pid) if plan else None}


def coordinator_step(pid, parallel=False):
    import concurrent.futures
    from pai import job_runner as JR, job_worker as JW
    pid = str(pid or "")
    plan = JR.get_plan(pid)
    if not plan:
        raise ValueError("没有这个协调计划")
    jobs = []
    for x in JR.plan_jobs(pid):
        if x.get("status") != "pending":
            continue
        dep = x.get("depends_on") or ""
        if dep and (JR.get(dep) or {}).get("status") != "done":
            continue
        if parallel and x.get("action_type") not in COORD_READ_ONLY:
            continue
        jobs.append(x)
    if not jobs:
        raise ValueError("没有可执行的步骤")
    if not parallel:
        jobs = jobs[:1]
    for x in jobs:
        JR.approve(x["id"], "Boss")
    def one(j):
        return {"id": j["id"], "out": JW.run_once(dry_run=False, job_id=j["id"])}
    if len(jobs) == 1:
        results = [one(jobs[0])]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(3, len(jobs))) as ex:
            results = list(ex.map(one, jobs))
    plan = JR.sync_plan_state(pid)
    return {"ok": True, "parallel": len(jobs), "results": results,
            "plan": plan, "jobs": JR.plan_jobs(pid),
            "trajectory": JR.trajectory(pid)}


def coordinator_resume(pid):
    from pai import job_runner as JR
    return JR.resume_plan(str(pid or ""))


def _plan_action(step):
    """把自然语言步骤映射到 job_worker 白名单动作；映射不了就 noop。"""
    text = str(step or "").strip()
    m = re.match(r"^(?:读取|读|查看)\s+(.+)$", text)
    if m:
        return "read_text", {"path": m.group(1).strip()}
    m = re.match(r"^(?:列出|列目录|扫描目录)\s+(.+)$", text)
    if m:
        return "list_dir", {"path": m.group(1).strip()}
    m = re.match(r"^(?:总结|摘要|归纳)\s+(.+)$", text)
    if m:
        return "summarize_file", {"path": m.group(1).strip()}
    return "agent_step", {}


def _office_cmd(q, mem):
    from pai.orchestrator import Orchestrator
    o = Orchestrator(mem)
    m = re.match(r"^表格[:：]\s*转\s*CSV\s+(.+)$", q, re.I)
    if m: return str(o.office_excel_convert(m.group(1).strip()))
    m = re.match(r"^表格[:：]\s*清洗\s+(.+)$", q)
    if m: return str(o.office_excel_clean(m.group(1).strip()))
    m = re.match(r"^图表[:：]\s*生成\s+(\S+)(?:\s+(.+))?$", q)
    if m: return str(o.office_chart(m.group(1), (m.group(2) or "").strip()))
    m = re.match(r"^图表[:：]\s*分析\s+(\S+)\s+(\S+)\s+(\S+)$", q)
    if m: return str(o.office_chart_analysis(m.group(1), m.group(2), m.group(3)))
    m = re.match(r"^备份[:：]\s*压缩\s+(.+)$", q)
    if m: return str(o.office_backup(m.group(1).strip()))
    m = re.match(r"^报表[:：]\s*生成\s+(.+)$", q)
    if m: return str(o.office_report(m.group(1).strip()))
    m = re.match(r"^对比[:：]\s*(\S+)\s+(\S+)$", q)
    if m: return str(o.office_compare(m.group(1), m.group(2)))
    m = re.match(r"^表格[:：]\s*公式\s+(\S+)\s+(\S+)(?:\s+(SUM|AVERAGE|COUNT|MAX|MIN))?$", q, re.I)
    if m: return str(o.office_excel_formula(m.group(1), m.group(2), (m.group(3) or "SUM").upper()))
    m = re.match(r"^模板[:：]\s*(周报|会议|预算|项目计划|报价单|合同|发票|复盘|OKR)(?:\s+(.+))?$", q, re.I)
    if m: return str(o.office_template(m.group(1), (m.group(2) or "").strip()))
    m = re.match(r"^文件[:：]\s*批量重命名\s+(\S+)\s+(\S+)\s+(\S+)$", q)
    if m: return str(o.office_batch_rename(m.group(1), m.group(2), m.group(3)))
    m = re.match(r"^回滚[:：]\s*(.+)$", q)
    if m: return str(o.office_rollback(m.group(1).strip()))
    return None


def handle(text, mem=None):
    q = str(text or "").strip()
    if q.startswith("提醒"):
        out = _reminder_cmd(q)
        if out is not None:
            return out
    if q in ("验证DeepSeek", "验证 DeepSeek", "DeepSeek验证"):
        try:
            from pai import custom_select as CUS
            from pai import model_registry as MR
            if not CUS.status().get("name"):
                cand = next((x for x in MR.list_models() if x.get("provider") == "deepseek"), None)
                if cand:
                    CUS.select(cand.get("name"))
            CUS.apply()
            from pai.orchestrator import Orchestrator
            old = os.environ.get("PAI_QWEN_AGENT_PROVIDER")
            os.environ["PAI_QWEN_AGENT_PROVIDER"] = "deepseek"
            try:
                msg = Orchestrator(mem).qwen_agent("只回复：DeepSeek 验证通过")
            finally:
                if old is None: os.environ.pop("PAI_QWEN_AGENT_PROVIDER", None)
                else: os.environ["PAI_QWEN_AGENT_PROVIDER"] = old
            return "DeepSeek 验证：\n" + str(msg)
        except Exception as e:
            return "DeepSeek 验证失败：%s" % e
    if q.startswith("/task "):
        parts = q.split(" ", 2)
        if len(parts) < 3:
            return "格式：/task 21:30 提醒我喝水"
        return add_task(parts[1], parts[2])
    if q == "/tasks":
        return list_tasks()
    if q.startswith("/search "):
        return _search(mem, q[len("/search "):].strip())
    m = re.match(r"^报表[:：]\s*每天\s*(\d{1,2}:\d{2})\s+(.+)$", q)
    if m:
        return add_task(m.group(1), "报表 " + m.group(2).strip(), name="定时报表",
                        action="report", payload=m.group(2).strip())
    if q.startswith(("对比：", "对比:", "表格：", "表格:", "图表：", "图表:", "文件：", "文件:", "备份：", "备份:", "报表：", "报表:", "模板：", "模板:", "回滚：", "回滚:")):
        out = _office_cmd(q, mem)
        if out is not None:
            return out
    if q in ("长任务", "任务队列") or q.startswith("长任务：") or q.startswith("长任务:"):
        return _jobs(q)
    if q.upper().startswith("MCP"):
        return _mcp(q)
    if q in ("审计", "审计账"):
        from pai import exec_guard as EG
        rows = EG.audit_recent(20)
        if not rows:
            return "审计账：暂无记录。"
        return "审计账（最近 20 条）：\n" + "\n".join(
            "- %s [%s/%s] %s %s" % (x.get("ts"), x.get("risk"), x.get("decision"),
                                    x.get("action"), x.get("target") or "")
            for x in rows)
    if q in ("审计页面", "审计界面"):
        return "审计页面：http://127.0.0.1:8753/audit"
    if q == "续线":
        return _continuity()
    if q == "代理":
        return _agents()
    if q == "模型包":
        return _models()
    if q == "代码" or q.startswith("代码：") or q.startswith("代码:"):
        return _code(q, mem)
    if q == "写作" or q.startswith("写作：") or q.startswith("写作:"):
        return _writing(q)
    out = _misc(q, mem)
    if out is not None:
        return out
    return None


def due(now=None):
    now = now or datetime.datetime.now()
    c = _conn()
    try:
        rows = c.execute("SELECT id,name,time_str,prompt,last_run,action,payload FROM reminders WHERE enabled=1").fetchall()
    finally:
        c.close()
    out = []
    for rid, name, t, prompt, last, action, payload in rows:
        if t > now.strftime("%H:%M"):
            continue
        if last and str(last).startswith(now.strftime("%Y-%m-%d")):
            continue
        out.append((rid, name, prompt, action, payload))
    return out


# ---------------------------------------------------------------------------
# 提醒领取 / 投递：唯一执行路径（core batch item3）
# ---------------------------------------------------------------------------
# 旧实现有两个后台执行器各自扫 reminders 表：
#   1) Web 线程 -> run_reminder_loop -> fire_due：先 due() 再写 outbox，异常分支
#      也 mark_done —— 失败被当成已发，且失败提示混进 report 通道；
#   2) job_worker 的 APScheduler -> run_due_reminders：另一套 Orchestrator 执行，
#      与 (1) 互不知情。
# 两边都没有原子领取：并行轮询、领取后进程退出、投递后状态未落库，都会重复投递或丢提醒。
#
# 现在统一为一次带令牌的状态迁移，两个入口都只调 run_due_once()：
#   claimed  --原子领取（同一 提醒id+当天 唯一）-->
#   delivering --先把投递内容/报表收据/outbox 水位落库-->
#   delivered --同事务写 reminders.last_run（旧读者兼容）-->
# 投递抛错的明确「没投出去」记 failed（退避后可重试），无法确认是否投出去的记
# uncertain（不自动重试，必须显式对账 reconcile_reminder）。旧 reminders 列、action/
# payload 默认值、last_run=当天即视为已发，全部原样保留，旧库打开即可用。
REMINDER_CHANNEL_REMINDER = "reminder"
REMINDER_CHANNEL_REPORT = "report"
RUN_CLAIMED = "claimed"
RUN_DELIVERING = "delivering"
RUN_DELIVERED = "delivered"
RUN_FAILED = "failed"
RUN_UNCERTAIN = "uncertain"

CLAIM_LEASE_SECONDS = 900   # 单次领取租约；超时才认为执行器已死，允许接管
RETRY_BASE_SECONDS = 60     # 失败重试退避基数（首次失败下一轮即重试）
RETRY_MAX_SECONDS = 900
_LOOP_ACTIVE = 0            # 本进程内正在跑的 run_reminder_loop 数量（cron 兜底判断用）


def reminder_loop_active():
    return _LOOP_ACTIVE > 0


def _now_local(now=None):
    """把固定时钟/字符串时钟统一成本地 naive datetime，测试可完全确定。"""
    if now is None:
        return datetime.datetime.now()
    if isinstance(now, datetime.datetime):
        if now.tzinfo is not None:
            return now.astimezone().replace(tzinfo=None)
        return now
    if isinstance(now, str):
        raw = now.strip().replace("T", " ")
        for fmt, size in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16)):
            try:
                return datetime.datetime.strptime(raw[:size], fmt)
            except ValueError:
                pass
    raise TypeError("now 必须是 datetime 或 ISO 时间字符串")


def _fmt_ts(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _parse_ts(raw):
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        return datetime.datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        try:
            return datetime.datetime.fromisoformat(s).replace(tzinfo=None)
        except ValueError:
            return None


def _owner():
    return "pid:%d:thread:%s" % (os.getpid(), threading.get_ident())


def _lease_seconds():
    raw = os.environ.get("PAI_REMINDER_LEASE_SECONDS")
    if raw not in (None, ""):
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            pass
    return max(0, int(CLAIM_LEASE_SECONDS))


def _retry_delay(attempts):
    try:
        n = int(attempts)
    except (TypeError, ValueError):
        n = 1
    if n <= 1:
        return 0
    return min(RETRY_MAX_SECONDS, RETRY_BASE_SECONDS * (2 ** (min(n, 10) - 2)))


def _run_row(c, rid, day):
    return c.execute("SELECT * FROM reminder_runs WHERE rid=? AND day=?",
                     (int(rid), str(day))).fetchone()


def _read_run(rid, day):
    c = _conn()
    try:
        return _run_row(c, rid, day)
    finally:
        c.close()


def _run_channel(run):
    ch = str(run["channel"] or "") if run is not None else ""
    if ch:
        return ch
    return REMINDER_CHANNEL_REPORT if _load_result(run) else REMINDER_CHANNEL_REMINDER


def _run_message(run):
    msg = str(run["message"] or "") if run is not None else ""
    if msg:
        return msg
    stored = _load_result(run)
    if stored:
        out = stored.get("out") or {}
        if isinstance(out, dict):
            return "定时报表已生成：%s" % out.get("excel")
    return ""


def _run_hwm(run):
    try:
        return int(run["outbox_hwm"])
    except (TypeError, ValueError):
        return -1


def _load_result(run):
    if run is None:
        return None
    try:
        data = json.loads(str(run["result"] or ""))
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _is_stale(run, now):
    ts = _parse_ts(run["updated_at"] if run is not None else "")
    if ts is None:
        ts = _parse_ts(run["claimed_at"] if run is not None else "")
    if ts is None:
        return True
    return (now - ts).total_seconds() >= _lease_seconds()


def _audit_delivery(ok, action, rid, detail):
    """只追加审计事实，不改审批/授权语义；失败也不影响投递状态机收口。"""
    try:
        from pai import exec_guard as EG
        detail = str(detail or "")[:500]
        if str(action or "") == "report":
            EG.audit("report_schedule", "medium", "allow" if ok else "deny", str(rid), detail)
        else:
            EG.audit("reminder", "low", "allow" if ok else "deny", str(rid), detail)
    except Exception:
        pass


def _outbox_hwm(mem):
    """记录投递前的 outbox 最大 id：崩溃恢复只认这个水位之后的行，避免把旧提醒当成本次投递。"""
    if mem is None:
        return -1
    reader = getattr(mem, "read_outbox", None)
    if not callable(reader):
        return -1
    try:
        rows = reader()
    except Exception:
        return -1
    high = 0
    for row in rows or []:
        try:
            high = max(high, int((row or {}).get("id") or 0))
        except (TypeError, ValueError):
            continue
    return high


def _reconcile_with_outbox(mem, rid, channel, message, hwm):
    """显式对账：本次投递是否已经写进 outbox。返回 delivered/not_delivered/unknown。"""
    if mem is None:
        return {"status": "unknown", "outbox_id": 0}
    reader = getattr(mem, "read_outbox", None)
    if not callable(reader):
        return {"status": "unknown", "outbox_id": 0}
    try:
        rows = reader()
    except Exception:
        return {"status": "unknown", "outbox_id": 0}
    for row in rows or []:
        row = row or {}
        if str(row.get("trigger_id") or "") != str(rid):
            continue
        if str(row.get("channel") or "") != str(channel):
            continue
        if str(row.get("message") or "") != str(message):
            continue
        try:
            oid = int(row.get("id") or 0)
        except (TypeError, ValueError):
            oid = 0
        if hwm is not None and hwm >= 0 and oid <= hwm:
            continue
        return {"status": "delivered", "outbox_id": oid}
    return {"status": "not_delivered", "outbox_id": 0}


def _claim_from(reminder, run, day):
    return {
        "rid": int(reminder["id"]),
        "name": str(reminder["name"] or ""),
        "prompt": str(reminder["prompt"] or ""),
        "action": str(reminder["action"] or "reminder"),
        "payload": str(reminder["payload"] or ""),
        "day": str(day),
        "token": str(run["token"] or ""),
        "attempts": int(run["attempts"] or 0),
        "owner": str(run["owner"] or ""),
        "channel": str(run["channel"] or ""),
        "message": str(run["message"] or ""),
        "result": str(run["result"] or ""),
    }


def _finish_delivered_conn(c, rid, day, token, now, outbox_id=0,
                           from_states=(RUN_DELIVERING,)):
    states = tuple(from_states)
    placeholders = ",".join("?" for _ in states)
    cur = c.execute(
        "UPDATE reminder_runs SET state=?, delivered_at=?, updated_at=?, outbox_id=?, "
        "last_error='', next_retry_at='', token='' "
        "WHERE rid=? AND day=? AND token=? AND state IN (%s)" % placeholders,
        tuple([RUN_DELIVERED, _fmt_ts(now), _fmt_ts(now), int(outbox_id or 0),
               int(rid), str(day), str(token)] + list(states)))
    if cur.rowcount != 1:
        return False
    c.execute("UPDATE reminders SET last_run=? WHERE id=?",
              (now.strftime("%Y-%m-%d %H:%M"), int(rid)))
    return True


def _finish_delivered(rid, day, token, now, outbox_id=0,
                      from_states=(RUN_DELIVERING,)):
    c = _conn()
    try:
        with c:
            return _finish_delivered_conn(c, rid, day, token, now, outbox_id, from_states)
    finally:
        c.close()


def _mark_failed_conn(c, rid, day, token, now, error, from_state=RUN_DELIVERING):
    run = _run_row(c, rid, day)
    if run is None or str(run["token"] or "") != str(token) \
            or str(run["state"] or "") != str(from_state):
        return False
    attempts = int(run["attempts"] or 1)
    retry_at = now + datetime.timedelta(seconds=_retry_delay(attempts))
    cur = c.execute(
        "UPDATE reminder_runs SET state=?, updated_at=?, last_error=?, next_retry_at=? "
        "WHERE rid=? AND day=? AND token=? AND state=?",
        (RUN_FAILED, _fmt_ts(now), str(error or "")[:1000], _fmt_ts(retry_at),
         int(rid), str(day), str(token), str(from_state)))
    return cur.rowcount == 1


def _mark_failed(rid, day, token, now, error, from_state=RUN_DELIVERING):
    c = _conn()
    try:
        with c:
            return _mark_failed_conn(c, rid, day, token, now, error, from_state)
    finally:
        c.close()


def _mark_uncertain_conn(c, rid, day, token, now, error, from_state=RUN_DELIVERING):
    if from_state == RUN_CLAIMED:
        states = (RUN_CLAIMED, RUN_DELIVERING)
    else:
        states = (RUN_DELIVERING, RUN_UNCERTAIN)
    placeholders = ",".join("?" for _ in states)
    cur = c.execute(
        "UPDATE reminder_runs SET state=?, updated_at=?, last_error=?, next_retry_at='' "
        "WHERE rid=? AND day=? AND token=? AND state IN (%s)" % placeholders,
        tuple([RUN_UNCERTAIN, _fmt_ts(now), str(error or "")[:1000],
               int(rid), str(day), str(token)] + list(states)))
    return cur.rowcount == 1


def _mark_uncertain(rid, day, token, now, error, from_state=RUN_DELIVERING):
    c = _conn()
    try:
        with c:
            return _mark_uncertain_conn(c, rid, day, token, now, error, from_state)
    finally:
        c.close()


def _reclaim_run(c, reminder, run, day, now, owner):
    """用 CAS 接管一条陈年/失败记录；抢不到返回 None，绝不重复领。"""
    expected = str(run["state"] or "")
    token = uuid.uuid4().hex
    now_ts = _fmt_ts(now)
    cur = c.execute(
        "UPDATE reminder_runs SET state=?, token=?, owner=?, attempts=attempts+1, "
        "claimed_at=?, updated_at=?, last_error='', next_retry_at='' "
        "WHERE rid=? AND day=? AND token=? AND state=?",
        (RUN_CLAIMED, token, str(owner), now_ts, now_ts,
         int(reminder["id"]), str(day), str(run["token"] or ""), expected))
    if cur.rowcount != 1:
        return None
    fresh = _run_row(c, reminder["id"], day)
    return _claim_from(reminder, fresh, day) if fresh is not None else None


def _claim_one(c, mem, reminder, day, now, owner):
    rid = int(reminder["id"])
    token = uuid.uuid4().hex
    now_ts = _fmt_ts(now)
    c.execute(
        "INSERT OR IGNORE INTO reminder_runs(rid, day, state, token, owner, attempts, "
        "claimed_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
        (rid, str(day), RUN_CLAIMED, token, str(owner), 1, now_ts, now_ts))
    run = _run_row(c, rid, day)
    if run is None:
        return None
    if str(run["state"] or "") == RUN_CLAIMED and str(run["token"] or "") == token:
        return _claim_from(reminder, run, day)
    state = str(run["state"] or "")
    if state in (RUN_DELIVERED, RUN_UNCERTAIN):
        return None
    if state in (RUN_CLAIMED, RUN_DELIVERING):
        if not _is_stale(run, now):
            return None  # 另一个轮询者还在租约内，不能抢
        if state == RUN_CLAIMED:
            return _reclaim_run(c, reminder, run, day, now, owner)
        # delivering 且租约已过：先显式对账；确认没投出去才允许接管，否则置为不明。
        channel = _run_channel(run)
        message = _run_message(run)
        outcome = _reconcile_with_outbox(mem, rid, channel, message, _run_hwm(run))
        if outcome["status"] == "delivered":
            if _finish_delivered_conn(c, rid, day, str(run["token"] or ""), now,
                                      outcome.get("outbox_id"), from_states=(RUN_DELIVERING,)):
                _audit_delivery(True, "report" if channel == REMINDER_CHANNEL_REPORT else "reminder",
                                rid, message)
            return None
        if outcome["status"] == "not_delivered":
            return _reclaim_run(c, reminder, run, day, now, owner)
        _mark_uncertain_conn(c, rid, day, str(run["token"] or ""), now,
                             "租约过期且无法核对 outbox；不自动重试", RUN_DELIVERING)
        return None
    if state == RUN_FAILED:
        retry_at = _parse_ts(run["next_retry_at"])
        if retry_at is not None and now < retry_at:
            return None
        return _reclaim_run(c, reminder, run, day, now, owner)
    return None


def claim_due(mem=None, now=None, owner=None):
    """原子领取今天到点的提醒；返回只属于本执行器的 claim（含一次性令牌）。

    同一 提醒id+当天 只有一条 reminder_runs 记录；并发/重启的另一个执行器只能看到
    claimed/delivering/delivered 并跳过，或在租约过期后走显式对账接管。
    """
    now = _now_local(now)
    day = now.strftime("%Y-%m-%d")
    minute = now.strftime("%H:%M")
    owner = str(owner or _owner())
    candidates = due(now)
    claims = []
    c = _conn()
    try:
        with c:
            if candidates:
                # SQLite 的延迟事务不会因 SELECT 持有写锁；在读取当前配置前
                # 先锁定写事务，防止改期/停用插入到复核与领取之间。
                c.execute("BEGIN IMMEDIATE")
            for rid, _name, _prompt, _action, _payload in candidates:
                reminder = c.execute(
                    "SELECT id,name,time_str,prompt,last_run,enabled,action,payload "
                    "FROM reminders WHERE id=?", (int(rid),)).fetchone()
                if reminder is None or not int(reminder["enabled"] or 0):
                    continue
                # 外层候选只作提示；按当前行复核改期及其它执行器的投递状态。
                if reminder["time_str"] > minute or str(reminder["last_run"] or "").startswith(day):
                    continue
                claim = _claim_one(c, mem, reminder, day, now, owner)
                if claim is not None:
                    claims.append(claim)
    finally:
        c.close()
    return claims


def _office_report(mem, payload):
    """定时报表生成出口；独立函数便于测试替换，不改变 Office 模块行为。"""
    from pai.orchestrator import Orchestrator
    return Orchestrator(mem).office_report(str(payload))


def _prepare_delivery(mem, claim, run):
    """准备投递内容；报表只在没有可复用收据时生成一次，生成结果随后落库。"""
    action = str(claim.get("action") or "reminder")
    if action != "report":
        message = str(claim.get("prompt") or "")
        if not message.strip():
            raise ValueError("提醒内容为空，拒绝投递")
        return {"channel": REMINDER_CHANNEL_REMINDER, "message": message, "result": ""}
    payload = str(claim.get("payload") or "")
    if not payload.strip():
        raise ValueError("定时报表缺少来源文件")
    stored = _load_result(run)
    out = None
    if stored is not None and str(stored.get("payload") or "") == payload \
            and isinstance(stored.get("out"), dict):
        out = stored.get("out")  # 上次已生成、只是没投出去：复用收据，不重复跑报表
    if out is None:
        out = _office_report(mem, payload)
        if not isinstance(out, dict) or out.get("ok") is not True:
            raise ValueError("定时报表生成未返回 ok=true：%r" % (out,))
    message = "定时报表已生成：%s" % (out.get("excel") or out.get("markdown") or "")
    return {"channel": REMINDER_CHANNEL_REPORT, "message": message,
            "result": json.dumps({"payload": payload, "out": out}, ensure_ascii=False),
            "report": out}


def deliver_claim(mem, claim, now=None):
    """投递一条已领取的提醒；只以落库的 delivered 状态为准，失败绝不返回成功。"""
    now = _now_local(now)
    rid = int(claim["rid"])
    day = str(claim["day"])
    token = str(claim["token"])
    action = str(claim.get("action") or "reminder")
    run = _read_run(rid, day)
    lost = {"ok": False, "status": "claim_lost", "rid": rid, "day": day,
            "name": claim.get("name"), "action": action,
            "prompt": claim.get("prompt"), "error": "领取已不属于本次执行"}
    if run is None or str(run["token"] or "") != token \
            or str(run["state"] or "") != RUN_CLAIMED:
        return lost
    try:
        prepared = _prepare_delivery(mem, claim, run)
    except Exception as e:
        error = "%s: %s" % (type(e).__name__, e)
        _mark_failed(rid, day, token, now, error, from_state=RUN_CLAIMED)
        _audit_delivery(False, action, rid, error)
        return {"ok": False, "status": "failed", "rid": rid, "day": day,
                "name": claim.get("name"), "action": action,
                "prompt": claim.get("prompt"), "error": error}
    channel = prepared["channel"]
    message = prepared["message"]
    result_json = prepared.get("result") or ""
    hwm = _outbox_hwm(mem)
    c = _conn()
    try:
        with c:
            cur = c.execute(
                "UPDATE reminder_runs SET state=?, updated_at=?, channel=?, message=?, "
                "result=?, outbox_hwm=?, last_error='' "
                "WHERE rid=? AND day=? AND token=? AND state=?",
                (RUN_DELIVERING, _fmt_ts(now), channel, message, result_json, hwm,
                 rid, day, token, RUN_CLAIMED))
            if cur.rowcount != 1:
                return lost
    finally:
        c.close()
    # 投递前先对账：上次其实已写入 outbox、只是没来得及回写状态，就不能再投一遍。
    outcome = _reconcile_with_outbox(mem, rid, channel, message, hwm)
    if outcome["status"] == "delivered":
        if _finish_delivered(rid, day, token, now, outcome.get("outbox_id")):
            _audit_delivery(True, action, rid, message)
            return {"ok": True, "status": "delivered", "recovered": True,
                    "rid": rid, "day": day, "name": claim.get("name"), "action": action,
                    "prompt": claim.get("prompt"), "message": message, "channel": channel,
                    "outbox_id": outcome.get("outbox_id"), "result": prepared.get("report")}
        _mark_uncertain(rid, day, token, now, "投递已存在但状态提交失败")
        return {"ok": False, "status": "uncertain", "rid": rid, "day": day,
                "name": claim.get("name"), "action": action,
                "prompt": claim.get("prompt"), "error": "投递已存在但状态提交失败"}
    if outcome["status"] == "unknown":
        error = "无法读取 outbox，投递状态不明；不自动重试"
        _mark_uncertain(rid, day, token, now, error)
        _audit_delivery(False, action, rid, error)
        return {"ok": False, "status": "uncertain", "rid": rid, "day": day,
                "name": claim.get("name"), "action": action,
                "prompt": claim.get("prompt"), "error": error}
    dedupe_key = "%s:%d:%s:%s" % (channel, rid, day,
                                  "report" if channel == REMINDER_CHANNEL_REPORT else "reminder")
    try:
        once = getattr(mem, "push_outbox_once", None)
        if callable(once):
            outbox_id, created = once(message, trigger_id=rid, channel=channel,
                                      dedupe_key=dedupe_key)
        else:  # 兼容旧 Memory 替身/旧库测试；正式 Memory 总有 once
            outbox_id, created = mem.push_outbox(
                message, trigger_id=rid, channel=channel), True
    except Exception as e:
        error = "%s: %s" % (type(e).__name__, e)
        outcome = _reconcile_with_outbox(mem, rid, channel, message, hwm)
        if outcome["status"] == "delivered":
            if _finish_delivered(rid, day, token, now, outcome.get("outbox_id")):
                _audit_delivery(True, action, rid, message)
                return {"ok": True, "status": "delivered", "recovered": True,
                        "rid": rid, "day": day, "name": claim.get("name"),
                        "action": action, "prompt": claim.get("prompt"),
                        "message": message, "channel": channel,
                        "outbox_id": outcome.get("outbox_id"),
                        "result": prepared.get("report")}
            _mark_uncertain(rid, day, token, now, "投递异常且状态提交失败：" + error)
            return {"ok": False, "status": "uncertain", "rid": rid, "day": day,
                    "name": claim.get("name"), "action": action,
                    "prompt": claim.get("prompt"), "error": error}
        if outcome["status"] == "unknown":
            _mark_uncertain(rid, day, token, now, error + "；outbox 不可读，结果不明")
            _audit_delivery(False, action, rid, error)
            return {"ok": False, "status": "uncertain", "rid": rid, "day": day,
                    "name": claim.get("name"), "action": action,
                    "prompt": claim.get("prompt"), "error": error}
        _mark_failed(rid, day, token, now, error)
        _audit_delivery(False, action, rid, error)
        return {"ok": False, "status": "failed", "rid": rid, "day": day,
                "name": claim.get("name"), "action": action,
                "prompt": claim.get("prompt"), "error": error}
    if not _finish_delivered(rid, day, token, now, outbox_id):
        # outbox 已写入（created=False 表示另一个执行器先写了同一 dedupe 行），
        # 但状态没提交成功：不报成功，交下一次恢复对账，不重复投。
        _mark_uncertain(rid, day, token, now, "投递已写入 outbox 但状态提交失败")
        return {"ok": False, "status": "uncertain", "rid": rid, "day": day,
                "name": claim.get("name"), "action": action,
                "prompt": claim.get("prompt"), "error": "投递已写入 outbox 但状态提交失败"}
    _audit_delivery(True, action, rid, message)
    return {"ok": True, "status": "delivered", "rid": rid, "day": day,
            "name": claim.get("name"), "action": action, "prompt": claim.get("prompt"),
            "message": message, "channel": channel, "outbox_id": outbox_id,
            "result": prepared.get("report")}


def run_due_once(mem=None, now=None, owner=None):
    """唯一执行入口：claim_due -> deliver_claim。Web 线程与 job_worker 都只调这里。"""
    now = _now_local(now)
    if mem is None:
        return {"ok": True, "mode": "claim-deliver", "claimed": 0, "delivered": 0,
                "failed": 0, "uncertain": 0, "claim_lost": 0, "items": [],
                "skipped": "no_outbox", "at": _fmt_ts(now)}
    owner = str(owner or _owner())
    claims = claim_due(mem, now=now, owner=owner)
    items = []
    counts = {"delivered": 0, "failed": 0, "uncertain": 0, "claim_lost": 0}
    for claim in claims:
        try:
            item = deliver_claim(mem, claim, now=now)
        except Exception as e:
            # 兜底：任何意外都只能落到「不明」，绝不把异常吞成功。
            error = "%s: %s" % (type(e).__name__, e)
            try:
                _mark_uncertain(int(claim["rid"]), str(claim["day"]),
                                str(claim["token"]), now, error, from_state=RUN_CLAIMED)
            except Exception:
                pass
            item = {"ok": False, "status": "uncertain", "rid": claim.get("rid"),
                    "day": claim.get("day"), "name": claim.get("name"),
                    "action": claim.get("action"), "prompt": claim.get("prompt"),
                    "error": error}
        for key in ("rid", "day", "name", "action", "prompt"):
            item.setdefault(key, claim.get(key))
        status = str(item.get("status") or "")
        if status in counts:
            counts[status] += 1
        items.append(item)
    if counts["delivered"]:
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONASTERISK)
        except Exception:
            pass
    return {"ok": counts["failed"] == 0 and counts["uncertain"] == 0
            and counts["claim_lost"] == 0,
            "mode": "claim-deliver", "owner": owner,
            "claimed": len(claims), "delivered": counts["delivered"],
            "failed": counts["failed"], "uncertain": counts["uncertain"],
            "claim_lost": counts["claim_lost"], "items": items, "at": _fmt_ts(now)}


def fire_due(mem=None, now=None):
    """兼容旧调用：走唯一 claim/deliver 路径；只返回真正 delivered 的条目。"""
    scan = run_due_once(mem, now=now)
    fired = []
    for item in scan.get("items") or []:
        if item.get("status") != "delivered":
            continue
        if str(item.get("action") or "") == "report":
            fired.append({"id": item["rid"], "name": item.get("name"),
                          "action": "report", "result": item.get("result")})
        else:
            fired.append({"id": item["rid"], "name": item.get("name"),
                          "prompt": item.get("prompt")})
    return fired


def reconcile_reminder(mem=None, rid=None, day=None, now=None):
    """显式对账：处理租约过期的 delivering 与 uncertain，先查 outbox 再决定。

    outbox 里已有本次投递 -> delivered（不重复投）；
    能确认没有投出去 -> failed（下一轮按退避重试）；
    outbox 读不了 -> 保持 uncertain（不自动重试，等待人工/下次对账）。
    """
    now = _now_local(now)
    day = str(day or now.strftime("%Y-%m-%d"))
    summary = {"day": day, "delivered": 0, "retryable": 0, "uncertain": 0, "skipped": 0}
    c = _conn()
    try:
        with c:
            q = ("SELECT * FROM reminder_runs WHERE day=? AND state IN (?,?)")
            args = [day, RUN_DELIVERING, RUN_UNCERTAIN]
            if rid is not None:
                q += " AND rid=?"
                args.append(int(rid))
            runs = c.execute(q, args).fetchall()
            for run in runs:
                rid_i = int(run["rid"])
                if str(run["state"] or "") == RUN_DELIVERING and not _is_stale(run, now):
                    summary["skipped"] += 1
                    continue
                channel = _run_channel(run)
                message = _run_message(run)
                outcome = _reconcile_with_outbox(mem, rid_i, channel, message, _run_hwm(run))
                if outcome["status"] == "delivered":
                    if _finish_delivered_conn(c, rid_i, day, str(run["token"] or ""), now,
                                              outcome.get("outbox_id"),
                                              from_states=(RUN_DELIVERING, RUN_UNCERTAIN)):
                        _audit_delivery(
                            True,
                            "report" if channel == REMINDER_CHANNEL_REPORT else "reminder",
                            rid_i, message)
                        summary["delivered"] += 1
                    else:
                        summary["skipped"] += 1
                elif outcome["status"] == "not_delivered":
                    cur = c.execute(
                        "UPDATE reminder_runs SET state=?, updated_at=?, last_error=?, "
                        "next_retry_at=? WHERE rid=? AND day=? AND token=? "
                        "AND state IN (?,?)",
                        (RUN_FAILED, _fmt_ts(now), "对账确认上次未投递；可重试",
                         _fmt_ts(now), rid_i, day, str(run["token"] or ""),
                         RUN_DELIVERING, RUN_UNCERTAIN))
                    summary["retryable"] += int(cur.rowcount == 1)
                else:
                    cur = c.execute(
                        "UPDATE reminder_runs SET state=?, updated_at=?, last_error=? "
                        "WHERE rid=? AND day=? AND token=? AND state IN (?,?)",
                        (RUN_UNCERTAIN, _fmt_ts(now),
                         "对账无法读取 outbox；保持不明，不自动重试",
                         rid_i, day, str(run["token"] or ""),
                         RUN_DELIVERING, RUN_UNCERTAIN))
                    summary["uncertain"] += int(cur.rowcount == 1)
    finally:
        c.close()
    return summary


def run_reminder_loop(mem, stop=None, interval=20):
    """后台线程：只调唯一入口 run_due_once；同一条提醒当天只会真正投递一次。"""
    global _LOOP_ACTIVE
    _LOOP_ACTIVE += 1
    try:
        while stop is None or not stop.is_set():
            try:
                run_due_once(mem)
            except Exception:
                pass
            if stop is None:
                time.sleep(interval)
            else:
                stop.wait(interval)
    finally:
        _LOOP_ACTIVE = max(0, _LOOP_ACTIVE - 1)


def run_state(rid, day=None, now=None):
    """读某条提醒当天的投递状态（供界面/测试/人工核对）；没领过返回 None。"""
    day = str(day or _now_local(now).strftime("%Y-%m-%d"))
    run = _read_run(rid, day)
    if run is None:
        return None
    data = dict(run)
    data["attempts"] = int(data.get("attempts") or 0)
    return data


def mark_done(rid, when=None):
    c = _conn()
    try:
        c.execute("UPDATE reminders SET last_run=? WHERE id=?",
                  ((when or datetime.datetime.now()).strftime("%Y-%m-%d %H:%M"), rid))
        c.commit()
    finally:
        c.close()


# ---------------------------------------------------------------------------
# Collaborator store: part of the core coordinator, not a separate module.
# ---------------------------------------------------------------------------
DEFAULT_COLLABORATOR = {
    "name": "月白",
    "role": "本地工作协作者",
    "scopes": ["任务拆解", "记忆检索", "交接整理"],
    "boundaries": ["不自动执行", "不自动批准", "不写文件", "不共享私人记忆"],
}


class CollaboratorError(ValueError):
    pass


class CollaboratorStore:
    def __init__(self, db_path=None):
        self.path = str(db_path or paths.DATA_DIR / "memory.db")
        pathlib.Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._collab_lock = threading.RLock()
        self.conn.executescript("""
        CREATE TABLE IF NOT EXISTS collaborators (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          name TEXT NOT NULL UNIQUE, role TEXT NOT NULL,
          scopes TEXT NOT NULL, boundaries TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS collab_tasks (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          title TEXT NOT NULL, owner TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'todo',
          priority TEXT NOT NULL DEFAULT 'normal', notes TEXT NOT NULL DEFAULT '',
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS collab_handoffs (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          task_id INTEGER, summary TEXT NOT NULL, done TEXT NOT NULL DEFAULT '',
          next_step TEXT NOT NULL DEFAULT '', evidence TEXT NOT NULL DEFAULT '',
          content_sha256 TEXT NOT NULL, created_at TEXT NOT NULL
        );
        """)
        self.conn.commit()
        self._ensure_default()

    def _now(self):
        return time.strftime("%Y-%m-%dT%H:%M:%S%z")

    def _ensure_default(self):
        if not self.conn.execute("SELECT 1 FROM collaborators LIMIT 1").fetchone():
            self.conn.execute(
                "INSERT INTO collaborators(name,role,scopes,boundaries,created_at) VALUES(?,?,?,?,?)",
                (DEFAULT_COLLABORATOR["name"], DEFAULT_COLLABORATOR["role"],
                 json.dumps(DEFAULT_COLLABORATOR["scopes"], ensure_ascii=False),
                 json.dumps(DEFAULT_COLLABORATOR["boundaries"], ensure_ascii=False), self._now()))
            self.conn.commit()

    def list(self):
        with self._collab_lock:
            collabs = [dict(r) for r in self.conn.execute("SELECT * FROM collaborators ORDER BY id")]
            for c in collabs:
                c["scopes"] = json.loads(c["scopes"] or "[]")
                c["boundaries"] = json.loads(c["boundaries"] or "[]")
            tasks = [dict(r) for r in self.conn.execute("SELECT * FROM collab_tasks ORDER BY id DESC LIMIT 100")]
            handoffs = [dict(r) for r in self.conn.execute("SELECT * FROM collab_handoffs ORDER BY id DESC LIMIT 30")]
            return {"collaborators": collabs, "tasks": tasks, "handoffs": handoffs}

    def create_task(self, title, owner="月白", priority="normal", notes=""):
        with self._collab_lock:
            title = str(title or "").strip()
            if not title:
                raise CollaboratorError("任务标题为空")
            if len(title) > 120:
                raise CollaboratorError("任务标题过长")
            now = self._now()
            cur = self.conn.execute(
                "INSERT INTO collab_tasks(title,owner,status,priority,notes,created_at,updated_at) "
                "VALUES(?,?,'todo',?,?,?,?)",
                (title, str(owner or "月白"), str(priority or "normal"), str(notes or "")[:2000], now, now))
            self.conn.commit()
            return {"ok": True, "id": cur.lastrowid}

    def update_task(self, task_id, status=None, priority=None, notes=None):
        with self._collab_lock:
            row = self.conn.execute("SELECT * FROM collab_tasks WHERE id=?", (int(task_id),)).fetchone()
            if not row:
                raise CollaboratorError("任务不存在")
            if status is not None and status not in ("todo", "doing", "blocked", "done"):
                raise CollaboratorError("非法状态")
            self.conn.execute(
                "UPDATE collab_tasks SET status=?,priority=?,notes=?,updated_at=? WHERE id=?",
                (status or row["status"], priority or row["priority"],
                 row["notes"] if notes is None else str(notes)[:2000], self._now(), int(task_id)))
            self.conn.commit()
            return {"ok": True, "id": int(task_id)}

    def add_handoff(self, summary, done="", next_step="", evidence="", task_id=None):
        with self._collab_lock:
            summary = str(summary or "").strip()
            if not summary:
                raise CollaboratorError("交接摘要为空")
            payload = json.dumps({"summary": summary, "done": done, "next": next_step,
                                  "evidence": evidence}, ensure_ascii=False, sort_keys=True)
            sha = hashlib.sha256(payload.encode("utf-8")).hexdigest()
            cur = self.conn.execute(
                "INSERT INTO collab_handoffs(task_id,summary,done,next_step,evidence,content_sha256,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (int(task_id) if task_id else None, summary, str(done or ""), str(next_step or ""),
                 str(evidence or ""), sha, self._now()))
            self.conn.commit()
            return {"ok": True, "id": cur.lastrowid, "sha256": sha}

    def close(self):
        with self._collab_lock:
            self.conn.close()
