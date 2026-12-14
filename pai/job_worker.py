# -*- coding: utf-8 -*-
"""后台作业 worker（dry-run 优先）：只领 pending，不执行外部动作。"""
from __future__ import annotations

from pai import paths

import datetime
import hashlib
import json
import re
import os
import pathlib
import threading
from contextlib import closing

from pai import agent_registry as AR
from pai import roi as ROI
from pai import roi as ROI
from pai import job_runner as JR
from pai import verifier as VF
from pai import model_usage as MU
from pai import model_gateway as M10
from pai import ai_provider as AIP

STATE = JR.ROOT / "data" / "job_worker_state.json"
_STOP = threading.Event()
_THREAD = None
_SCHED = None

CAPABILITY = {
    "name": "后台作业 worker",
    "switch_env": "PAI_JOB_WORKER",
    "default_on": False,
    "stores_user_text": False,
    "network": True,
    "degrade": "开关关闭=不领活；dry-run=只写计划；summarize_file 只在批准后调模型",
    "approval": "ADR-046：默认关；dry-run 只改 jobs.db 状态",
}


def enabled():
    return os.environ.get("PAI_JOB_WORKER", "").strip().lower() in ("1", "on", "true", "yes")


def _now():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _roots():
    raw = os.environ.get("PAI_JOB_ROOTS") or (str(paths.DATA_DIR) + ";" + str(JR.ROOT))
    out = []
    for x in raw.split(";"):
        x = x.strip()
        if x:
            out.append(pathlib.Path(x).resolve())
    return out


def _under(path, root):
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except Exception:
        return False


def _safe_path(raw):
    p = pathlib.Path(str(raw or "")).expanduser()
    if not p.is_absolute():
        raise ValueError("路径必须是绝对路径")
    if any(x in p.name.lower() for x in ("cloud.env", ".env", "credential", "secret", "id_rsa")):
        raise ValueError("敏感文件不在读取白名单")
    if not any(_under(p, r) for r in _roots()):
        raise ValueError("路径不在允许根目录")
    return p


def _execute(job):
    typ = job.get("action_type") or "noop"
    payload = job.get("action_payload") or {}
    if typ == "noop":
        return {"ok": True, "action": "noop", "message": "无外部动作"}
    if typ == "read_text":
        p = _safe_path(payload.get("path"))
        if not p.is_file():
            raise ValueError("不是文件：%s" % p)
        data = p.read_text(encoding="utf-8", errors="replace")[:20000]
        return {"ok": True, "action": "read_text", "path": str(p), "chars": len(data),
                "preview": data[:800]}
    if typ == "list_dir":
        p = _safe_path(payload.get("path"))
        if not p.is_dir():
            raise ValueError("不是目录：%s" % p)
        names = sorted(x.name for x in p.iterdir())[:200]
        return {"ok": True, "action": "list_dir", "path": str(p), "items": names}
    if typ == "agent_step":
        goal = str(payload.get("goal") or job.get("title") or "")
        step = str(payload.get("step") or job.get("prompt") or "")
        prior = str(payload.get("context") or "")
        if not prior and job.get("depends_on"):
            prev = JR.get(job.get("depends_on")) or {}
            prior = str(prev.get("result") or "")[:6000]
        extra_instructions = job.get("_supplementary_instructions") or []
        extra_block = ""
        if extra_instructions:
            extra_block = "\n补充要求（用户在本步骤开始前追加；与当前任务目标一并考虑）：\n" + "\n".join(
                "- " + JR.untrusted_text("用户补充要求", item.get("instruction", ""))
                for item in extra_instructions)
        prompt = (
            "你是知衡里的执行代理。按目标完成当前这一步，只输出结果，不要解释你是什么模型。\n"
            "目标：%s\n已完成上下文：%s\n当前步骤：%s%s\n"
            "如果需要写文件，必须只输出下面这种格式，不要输出额外正文：\n"
            "[写文件: report.md]\n文件内容\n[/写文件]\n"
            "文件名只能是英文/数字/下划线/横线，后缀限 txt/md/csv/json/html/py，不要带路径。"
            % (JR.untrusted_text("目标", goal), JR.untrusted_text("上下文", prior[-6000:]),
               JR.untrusted_text("步骤", step), extra_block)
        )
        outs = AIP.complete(prompt)
        try:
            MU.record(outs)
        except Exception:
            pass
        usage = {"tokens": sum(int(x.get("tokens") or 0) for x in (outs or []) if isinstance(x, dict)),
                 "cost": sum(float(x.get("cost") or 0) for x in (outs or []) if isinstance(x, dict))}
        text = str(outs[0].get("output") or "") if outs else ""
        proposals = []
        for m in re.finditer(r"\[写文件:\s*([^\]]+)\]\s*\n(.*?)\[/写文件\]", text, re.S):
            try:
                proposal_name = m.group(1).strip()
                proposals.append(JR.create_file_proposal(
                    proposal_name, m.group(2).strip("\n"),
                    plan_id=str(job.get("plan_id") or ""),
                    step_index=int(job.get("step_index") or 0),
                    job_id=str(job.get("id") or ""),
                    idempotency_key="job:%s:file:%s" % (
                        str(job.get("id") or ""), proposal_name.lower()),
                    token=job.get("_execution_token")))
            except Exception as e:
                proposals.append({"error": "%s: %s" % (type(e).__name__, e)})
        if not proposals and re.search(r"(写|保存|生成|输出|整理).*(文件|报告|周报|文档|表格)|"
                                       r"(文件|报告|周报|文档|表格).*(写|保存|生成|输出|整理)", step):
            try:
                name = "plan-step-%s.md" % (int(job.get("step_index") or 0) + 1)
                proposals.append(JR.create_file_proposal(
                    name, text, plan_id=str(job.get("plan_id") or ""),
                    step_index=int(job.get("step_index") or 0),
                    job_id=str(job.get("id") or ""),
                    idempotency_key="job:%s:file:%s" % (
                        str(job.get("id") or ""), name.lower()),
                    token=job.get("_execution_token")))
            except Exception as e:
                proposals.append({"error": "%s: %s" % (type(e).__name__, e)})
        return {"ok": bool(text), "action": "agent_step", "step": step,
                "result": text[:8000], "file_proposals": proposals,
                "usage": usage, "cost": usage["cost"]}
    if typ == "summarize_file":
        p = _safe_path(payload.get("path"))
        if not p.is_file():
            raise ValueError("不是文件：%s" % p)
        text = p.read_text(encoding="utf-8", errors="replace")[:20000]
        prompt = ("你是知衡里的月白。只读下面这份发布记录，生成给 Boss 的简报。"
                  "只依据资料，不编造已发布/未发布状态。输出三段：\n"
                  "1. 最近一条记录\n2. 今天该做什么\n3. 有没有卡住/风险\n"
                  "不超过 220 字。\n" + JR.untrusted_text("发布记录", text))
        outs = AIP.complete(prompt)
        try:
            MU.record(outs)
        except Exception:
            pass
        usage = {"tokens": sum(int(x.get("tokens") or 0) for x in (outs or []) if isinstance(x, dict)),
                 "cost": sum(float(x.get("cost") or 0) for x in (outs or []) if isinstance(x, dict))}
        summary = str(outs[0].get("output") or "") if outs else ""
        return {"ok": bool(summary), "action": "summarize_file", "path": str(p),
                "chars": len(text), "summary": summary[:4000], "usage": usage, "cost": usage["cost"]}
    raise ValueError("动作不在白名单：%s" % typ)


def plan(job):
    """不调用模型、不执行任何外部动作的确定性计划。"""
    title = str(job.get("title") or "")
    agent = str(job.get("agent") or "unset")
    cwd = str(job.get("cwd") or "")
    access = str(job.get("access") or "read")
    return {
        "job_id": job.get("id"),
        "title": title,
        "mode": "dry-run",
        "action": job.get("action_type") or "noop",
        "approved": bool(job.get("approved")),
        "would": [
            "读取作业标题和指令（只读）",
            "确认 agent=%s、cwd=%s、access=%s" % (agent, cwd, access),
            "动作=%s；批准后才执行白名单动作" % (job.get("action_type") or "noop"),
        ],
        "would_not": [
            "不打开浏览器",
            "不写工作目录",
            "不执行 shell",
            "不调用外部 API",
        ],
        "note": "dry-run 只写 jobs.db，不产生外部副作用",
    }






def _daily_path():
    from pai import paths
    return os.environ.get("PAI_DAILY_SUMMARY_PATH") or str(paths.DATA_DIR / "daily_summary.md")


def ensure_daily_job(now=None):
    """每天 >=08:00 建一条 pending 摘要作业；只建一次，必须人工批准。"""
    if os.environ.get("PAI_DAILY_SUMMARY", "").strip().lower() not in ("1", "on", "true", "yes"):
        return None
    now = now or datetime.datetime.now().astimezone()
    # 只补 08:00-09:59 这一档；晚上启动不再补当天的
    if not (8 <= now.hour < 10):
        return None
    day = now.strftime("%Y-%m-%d")
    title = "每日发布记录摘要 " + day
    for j in JR.list_jobs():
        if j.get("title") == title:
            return None
    return JR.create(title, "只读发布记录并生成摘要", ttl_hours=24,
                     agent="daily", cwd="", access="read",
                     action_type="summarize_file",
                     action_payload={"path": _daily_path()}, agent_id="daily")


def run_daily_brief():
    """08:00 生成工厂只读简报；不调模型、不改 ERP。"""
    from pai import daily_brief as DB
    return DB.run()


def ensure_daily_brief(now=None):
    if os.environ.get("PAI_FACTORY_BRIEF", "").strip().lower() not in ("1", "on", "true", "yes"):
        return None
    now = now or datetime.datetime.now().astimezone()
    if not (8 <= now.hour < 10):
        return None
    from pai import daily_brief as DB
    p = DB.OUT / ("brief-%s.md" % now.date().isoformat())
    if p.is_file():
        return None
    return DB.run(now.date())


def run_backup():
    """每日 03:00 备份 data；保留最近 7 份。"""
    from pai import backup_task as BT
    return BT.run()


def run_due_reminders(mem=None, now=None):
    """兼容/手动入口：不再自带第二套提醒执行器，和 Web 线程共用 unified.run_due_once。

    core batch item3：旧实现这里自己 due() -> Orchestrator.handle() -> mark_done，
    Web 线程的 run_reminder_loop 也有一套；两边并行就会重复投递，且 5 元组被当
    3 元组解包会直接抛错。现在后台唯一执行器是 Web 线程，本函数只保留为兼容/手动
    入口：打开/复用收件箱后调用同一条 claim -> deliver 路径；提醒/定时报表的投递、
    失败重试、不确定对账都在 unified 里统一收口。
    """
    from pai import unified as U
    try:
        if not U.due(now):
            return {"ok": True, "mode": "claim-deliver", "claimed": 0, "delivered": 0,
                    "failed": 0, "uncertain": 0, "items": [], "skipped": "no_due"}
    except Exception:
        pass  # 读不到到点表时继续走下面统一入口：它会给出明确失败而不是假成功
    if mem is None and U.reminder_loop_active():
        # 进程内 Web 轮询已经持有权威收件箱；这里的 cron 不另开 Memory，避免两个
        # 执行器投到不同库，也避免无谓地每分钟建库。
        return {"ok": True, "mode": "claim-deliver", "claimed": 0, "delivered": 0,
                "failed": 0, "uncertain": 0, "items": [], "skipped": "web_loop_active"}
    own = False
    if mem is None:
        try:
            from pai.memory import Memory
            from pai.profile import db_path
            mem = Memory(str(db_path()))
            own = True
        except Exception as e:
            print("[提醒] 打不开收件箱：%s: %s" % (type(e).__name__, e))
            return {"ok": False, "mode": "claim-deliver", "claimed": 0, "delivered": 0,
                    "failed": 0, "uncertain": 0, "items": [],
                    "error": "%s: %s" % (type(e).__name__, e)}
    try:
        out = U.run_due_once(mem, now=now, owner="job-worker")
        for item in out.get("items") or []:
            status = item.get("status")
            if status == "delivered":
                print("[提醒 %s] %s" % (item.get("name"),
                                         str(item.get("message") or "")[:120]))
            elif status in ("failed", "uncertain"):
                print("[提醒 %s] %s：%s" % (item.get("name"), status,
                                            str(item.get("error") or "")[:200]))
        return out
    finally:
        if own:
            try:
                mem.close()
            except Exception:
                pass


def start_scheduler(*, schedule_reminders=True):
    """启动定时作业；独立模式保留提醒兜底，Web 模式由自己的线程处理。"""
    global _SCHED
    if _SCHED and getattr(_SCHED, "running", False):
        return _SCHED
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        tz = datetime.datetime.now().astimezone().tzinfo
        sched = BackgroundScheduler(timezone=tz)
        sched.add_job(ensure_daily_job, "cron", hour=8, minute=0,
                      id="daily-summary", replace_existing=True,
                      coalesce=True, max_instances=1, misfire_grace_time=7200)
        sched.add_job(run_daily_brief, "cron", hour=8, minute=0,
                      id="daily-factory-brief", replace_existing=True,
                      coalesce=True, max_instances=1, misfire_grace_time=7200)
        sched.add_job(run_backup, "cron", hour=3, minute=0,
                      id="daily-backup", replace_existing=True,
                      coalesce=True, max_instances=1, misfire_grace_time=7200)
        if schedule_reminders:
            # 独立调度保留提醒兜底。Web 实例已有自带关停机制的提醒线程，
            # 不再启动一个会在 HTTP 关闭后继续接触数据库的定时任务。
            sched.add_job(run_due_reminders, "cron", minute="*",
                          id="user-reminders", replace_existing=True,
                          coalesce=True, max_instances=1, misfire_grace_time=120)
        sched.start()
        _SCHED = sched
        return sched
    except Exception:
        return None


def scheduler_status():
    try:
        jobs = _SCHED.get_jobs() if _SCHED else []
        return {"running": bool(_SCHED and _SCHED.running),
                "next": [j.next_run_time.isoformat() if j.next_run_time else "" for j in jobs]}
    except Exception:
        return {"running": False, "next": []}


def _write_state(**kw):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    d = {"at": _now(), "pid": os.getpid(), "alive": _THREAD.is_alive() if _THREAD else False}
    d.update(kw)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE)


def status():
    try:
        d = json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        d = {}
    d["thread_alive"] = bool(_THREAD and _THREAD.is_alive())
    d["enabled"] = enabled()
    d["scheduler"] = scheduler_status()
    return d


def run_forever(interval=60, dry_run=False):
    _STOP.clear()
    scans = claims = failures = 0
    _write_state(running=True, scans=0, claims=0, failures=0, interval=interval, dry_run=dry_run)
    while not _STOP.is_set():
        try:
            out = run_once(dry_run=dry_run)
            scans += 1
            claims += int(out.get("claimed") or 0)
            if not out.get("ok"):
                failures += 1
            _write_state(running=True, scans=scans, claims=claims, failures=failures,
                         last=out, interval=interval, dry_run=dry_run)
        except Exception as e:
            failures += 1
            _write_state(running=True, scans=scans, claims=claims, failures=failures,
                         error="%s: %s" % (type(e).__name__, e), interval=interval, dry_run=dry_run)
        if _STOP.wait(max(5, int(interval))):
            break
    _write_state(running=False, scans=scans, claims=claims, failures=failures,
                 interval=interval, dry_run=dry_run)


def start_background(interval=60, dry_run=False, *, schedule_reminders=True):
    global _THREAD
    if not enabled() or not JR.enabled():
        return False
    if _THREAD and _THREAD.is_alive():
        return True
    start_scheduler(schedule_reminders=schedule_reminders)
    try:
        ensure_daily_job()
    except Exception:
        pass
    try:
        ensure_daily_brief()
    except Exception:
        pass
    _THREAD = threading.Thread(target=run_forever, kwargs={"interval": interval, "dry_run": dry_run},
                               daemon=True, name="job-worker")
    _THREAD.start()
    return True


def stop_background():
    _STOP.set()


def _validate_action_output(action_type, output):
    """完成动作后先验证结果信封；不允许 ok:false 或不可持久化输出进入 done。"""
    if not isinstance(output, dict):
        raise ValueError("动作结果必须是对象")
    if output.get("ok") is not True:
        raise ValueError("动作未返回明确的 ok=true 结果")
    for proposal in output.get("file_proposals") or []:
        if isinstance(proposal, dict) and proposal.get("error"):
            raise ValueError("文件提案未能可靠持久化：" + str(proposal.get("error"))[:300])
    try:
        encoded = json.dumps(output, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("动作结果不可序列化：%s" % exc)
    if len(encoded.encode("utf-8")) > 128 * 1024:
        raise ValueError("动作结果超过 128KB，不能安全持久化")
    return encoded


def _record_completion_metrics(job, out, elapsed_seconds):
    """计时/成本属于旁路观测：任一步写失败都不得改变已完成的业务状态。"""
    try:
        JR.add_event(job["id"], "metrics", {"duration_ms": int(elapsed_seconds * 1000),
                                            "cost": float((out or {}).get("cost") or 0)})
    except Exception:
        pass
    try:
        ROI.record(job_id=job["id"], workspace_id=job.get("workspace_id") or "",
                   agent_id=job.get("agent_id") or "",
                   estimated_minutes=job.get("roi_estimate_minutes") or 0,
                   actual_seconds=elapsed_seconds, success=True, note="done")
    except Exception:
        pass


def _superseded(job, error):
    return {"ok": False, "claimed": 1, "mode": "execute", "job_id": job["id"],
            "superseded": True, "error": str(error)}


def run_once(dry_run=True, job_id=None):
    if not JR.enabled():
        raise RuntimeError("PAI_JOB_RUNNER 未开启")
    if not enabled():
        raise RuntimeError("PAI_JOB_WORKER 未开启")
    token = ""
    with closing(JR._conn()) as c, c:
        if not dry_run:
            c.execute("BEGIN IMMEDIATE")
            JR._expire_in_conn(c, JR._now(), job_id=job_id)
        where = ("status='pending'" if dry_run else
                 "status='pending' AND approved=1 AND attempts < 3 "
                 "AND (depends_on='' OR EXISTS(SELECT 1 FROM jobs p WHERE p.id=jobs.depends_on AND p.status='done'))")
        if job_id:
            pool = "id=? AND " + where
            row = c.execute("SELECT * FROM jobs WHERE " + pool + " ORDER BY created_at LIMIT 1",
                            (str(job_id),)).fetchone()
        else:
            row = c.execute("SELECT * FROM jobs WHERE " + where + " ORDER BY created_at LIMIT 1").fetchone()
        if not row:
            return {"ok": True, "claimed": 0, "mode": "dry-run" if dry_run else "execute",
                    "message": "没有 pending 作业"}
        job = JR._row(row)
        p = plan(job)
        if dry_run:
            # 试运行只看计划，不改作业状态、不消耗批准
            JR._add(c, job["id"], "dry_run", p)
            return {"ok": True, "claimed": 1, "mode": "dry-run", "job_id": job["id"], "plan": p}
        # 原子领活并签发本次执行令牌：既避免两个 worker 同抢一条，也避免旧执行回调改状态
        token = JR._claim_running(c, job["id"])
        if not token:
            return {"ok": True, "claimed": 0, "message": "作业已过期、被领走或未批准"}
        job["_execution_token"] = token
        JR._add(c, job["id"], "claimed", {"mode": "execute", "execution_token": token})
        JR._add(c, job["id"], "planned", p)
        plan_id = str(job.get("plan_id") or "").strip()
        if plan_id:
            # 认领已成功；在同一事务内用 Runner 规则收口 Plan，异常则整体回滚。
            JR.sync_plan_state(plan_id, c)
    aid = str(job.get("agent_id") or "")
    if aid and not AR.allowed(aid, "job:claim"):
        try:
            JR.fail(job["id"], "agent 无 job:claim 权限或已停用：%s" % aid,
                    token=token, require_lease=True)
        except JR.ExecutionSuperseded as exc:
            return _superseded(job, exc)
        return {"ok": False, "claimed": 1, "mode": "execute", "job_id": job["id"],
                "error": "agent revoked or missing scope"}
    import time
    t0 = time.time()
    out = None
    try:
        # 若上次动作已写入持久化检查点，恢复时只继续验证/收尾，不重复调用模型或动作。
        checkpoint = JR.action_checkpoint(job["id"])
        if checkpoint:
            out = checkpoint.get("output")
            JR.add_execution_event(job["id"], "action_checkpoint_reused", {
                "output_sha256": checkpoint.get("output_sha256", "")}, token=token)
        else:
            instruction_batch = []
            # 读取指令不等于消费；只有动作输出和消费标记同事务落库后才确认送达。
            if (job.get("action_type") or "noop") == "agent_step":
                instruction_batch = JR.begin_action(job["id"], token=token)
                job["_supplementary_instructions"] = instruction_batch
            out = _execute(job)
            _validate_action_output(job.get("action_type") or "noop", out)
            JR.save_action_checkpoint(
                job["id"], out,
                instruction_seqs=[item.get("seq") for item in instruction_batch], token=token)
        _validate_action_output(job.get("action_type") or "noop", out)

        # 所有成功动作都写入结果信封验证；显式 verify 规则再追加业务验收。
        checks = [
            {"check": "action_result_ok", "ok": out.get("ok") is True,
             "detail": "动作必须明确返回 ok=true"},
            {"check": "result_serializable", "ok": True,
             "detail": "动作结果已通过 JSON 持久化检查"},
        ]
        verify_spec = (job.get("action_payload") or {}).get("verify")
        if verify_spec:
            business_verification = VF.verify(verify_spec, out)
            checks.append({
                "check": "custom_verify",
                "ok": business_verification.get("ok") is True,
                "detail": "显式 verify 必须整体通过；空 checks 不得放行",
            })
            checks.extend(business_verification.get("checks") or [])
        ver = {"ok": all(item.get("ok") is True for item in checks), "checks": checks}
        out = dict(out)
        out["verification"] = ver
        JR.add_execution_event(job["id"], "verified", ver, token=token)
        if not ver.get("ok"):
            raise ValueError("验收未通过：" + str(ver.get("checks"))[:500])

        dep = job.get("depends_on") or ""
        if dep:
            prev = JR.get(dep) or {}
            out["upstream"] = {"id": dep, "status": prev.get("status"),
                               "result": str(prev.get("result") or "")[:2000]}
        result_json = json.dumps(out, ensure_ascii=False, allow_nan=False)
        result_bytes = result_json.encode("utf-8")
        if len(result_bytes) > 32 * 1024:
            raise ValueError("最终结果超过 32KB，拒绝截断后标记完成")
        JR.add_execution_event(job["id"], "final_result_verified", {
            "sha256": hashlib.sha256(result_bytes).hexdigest(),
            "bytes": len(result_bytes), "verification_ok": True}, token=token)
        # 业务完成只此一次；令牌保证只有当前这次执行能完成。
        JR.finish(job["id"], result_json, token=token, require_lease=True)
    except JR.ExecutionSuperseded as exc:
        return _superseded(job, exc)
    except Exception as e:
        error = "%s: %s" % (type(e).__name__, e)
        try:
            result = JR.fail_or_retry(job["id"], error, token=token, require_lease=True)
        except JR.ExecutionSuperseded as exc:
            return _superseded(job, exc)
        try:
            if (result or {}).get("status") == "failed":
                fail_dependents(job["id"], str(e))
        except Exception:
            pass
        try:
            ROI.record(job_id=job["id"], workspace_id=job.get("workspace_id") or "",
                       agent_id=job.get("agent_id") or "",
                       estimated_minutes=job.get("roi_estimate_minutes") or 0,
                       actual_seconds=time.time() - t0, success=False, note=str(e)[:200])
        except Exception:
            pass
        return {"ok": False, "claimed": 1, "mode": "execute", "job_id": job["id"],
                "error": str(e)}
    # 业务已完成：指标/成本是计时旁路，写失败只降级为缺指标，不改状态、不报失败。
    _record_completion_metrics(job, out, time.time() - t0)
    return {"ok": True, "claimed": 1, "mode": "execute", "job_id": job["id"], "result": out}


def fail_dependents(job_id, reason=""):
    """上游失败：把直接/间接下游 pending 作业标失败，避免永远等。"""
    seen = set()
    cur = [str(job_id)]
    while cur:
        nxt = []
        for parent in cur:
            with closing(JR._conn()) as c, c:
                rows = c.execute("SELECT id FROM jobs WHERE depends_on=? AND status='pending'", (parent,)).fetchall()
            for r in rows:
                jid = r["id"]
                if jid in seen:
                    continue
                seen.add(jid)
                try:
                    JR.fail(jid, "上游失败，停止：%s" % (reason or parent))
                except Exception:
                    pass
                nxt.append(jid)
        cur = nxt
    return sorted(seen)
