# -*- coding: utf-8 -*-
"""P1-04 low-spec preflight/acceptance harness.

Run on the target G4400/8GB machine, not in the 32GB VM:
  python tools/p1_04_low_spec.py --root D:\\ZhihengInstall\\spine --out reports/p1_04.json
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import platform
import subprocess
import sys
import tempfile
import time
import urllib.request

try:
    import psutil
except Exception:
    psutil = None


def inventory():
    cpu = platform.processor() or ""
    out = {"platform": platform.platform(), "cpu": cpu, "python": sys.version.split()[0]}
    if psutil:
        out["cpu_logical"] = psutil.cpu_count(logical=True)
        out["cpu_physical"] = psutil.cpu_count(logical=False)
        vm = psutil.virtual_memory()
        out["ram_total_mb"] = round(vm.total / 1048576, 1)
        out["ram_available_mb"] = round(vm.available / 1048576, 1)
        out["disk_free_gb"] = round(psutil.disk_usage("C:\\").free / 1073741824, 1)
    return out


def fetch(url, timeout=5):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace")


def post_json(url, data, timeout=180):
    req = urllib.request.Request(url, data=json.dumps(data).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace")


def process_rss_mb(pid):
    if not psutil:
        return None
    try:
        p = psutil.Process(pid)
        total = p.memory_info().rss
        for c in p.children(recursive=True):
            try:
                total += c.memory_info().rss
            except Exception:
                pass
        return round(total / 1048576, 1)
    except Exception:
        return None


def run(root: pathlib.Path, port: int, out: pathlib.Path, minutes: int, quick: bool, accept_current: bool = False):
    inv = inventory()
    target = ("G4400" in inv["cpu"].upper()) and 7000 <= inv.get("ram_total_mb", 0) <= 9000
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="p1-04-"))
    env = dict(os.environ)
    env.update({"PAI_DATA_DIR": str(tmp), "PAI_UI_NONCE": "p104-test-nonce",
                "PAI_NATIVE_CONFIRM": "1", "PAI_REQUIRE_NATIVE_CONFIRM": "1"})
    log = open(tmp / "webapp.log", "w", encoding="utf-8")
    started = time.perf_counter()
    proc = subprocess.Popen([sys.executable, str(root / "webapp.py"), "--no-browser",
                             "--port", str(port), "--db", str(tmp / "memory.db"),
                             "--allow-real-db"], cwd=str(root), env=env,
                            stdout=log, stderr=subprocess.STDOUT)
    report = {"experiment": "P1-04-low-spec", "inventory": inv,
              "target_match": target, "root": str(root), "port": port,
              "cold_start_s": None, "health": None, "idle_rss_mb": None,
              "chat": None, "stability": [], "result": "failed", "warnings": []}
    try:
        deadline = time.time() + 90
        while time.time() < deadline:
            try:
                code, body = fetch("http://127.0.0.1:%d/api/health" % port)
                if code == 200:
                    report["cold_start_s"] = round(time.perf_counter() - started, 2)
                    report["health"] = json.loads(body)
                    break
            except Exception:
                time.sleep(0.5)
        if report["cold_start_s"] is None:
            report["warnings"].append("health did not become ready in 90s")
        report["idle_rss_mb"] = process_rss_mb(proc.pid)
        if report["health"] and not quick:
            try:
                t0 = time.perf_counter()
                code, body = post_json("http://127.0.0.1:%d/api/chat" % port,
                                       {"text": "你好", "remember": False}, timeout=180)
                report["chat"] = {"status": code, "seconds": round(time.perf_counter() - t0, 2),
                                  "ok": code == 200, "preview": body[:300]}
            except Exception as e:
                report["chat"] = {"status": None, "ok": False, "error": "%s: %s" % (type(e).__name__, e)}
        end = time.time() + max(0, minutes) * 60
        while time.time() < end:
            try:
                code, _ = fetch("http://127.0.0.1:%d/api/health" % port)
                report["stability"].append({"t": round(time.time(), 1), "health": code,
                                            "rss_mb": process_rss_mb(proc.pid)})
            except Exception as e:
                report["stability"].append({"t": round(time.time(), 1), "error": str(e)})
            time.sleep(10)
        ok = bool(report["cold_start_s"] is not None and report["health"])
        if report.get("chat"):
            ok = ok and report["chat"].get("ok", False)
        report["result"] = "current_env_pass" if (ok and accept_current) else ("preflight_pass" if ok else "failed")
        if not target:
            if accept_current:
                report["warnings"].append("accepted on current environment, NOT G4400/8GB")
            else:
                report["result"] = "preflight_only_not_target"
                report["warnings"].append("this machine is not G4400/8GB; do not count as P1-04 acceptance")
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=15)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        log.close()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        md = out.with_suffix(".md")
        md.write_text(
            "# P1-04 low-spec preflight\n\n"
            "Target match: **%s**\n\n"
            "| Metric | Value |\n|---|---|\n"
            "| CPU | %s |\n| RAM | %s MB |\n| Cold start | %s s |\n"
            "| Idle RSS | %s MB |\n| Chat | %s |\n| Result | **%s** |\n\n"
            "%s\n" % (
                target, report["inventory"].get("cpu"), report["inventory"].get("ram_total_mb"),
                report["cold_start_s"], report["idle_rss_mb"], report.get("chat"),
                report["result"], "\n".join("- " + x for x in report["warnings"])),
            encoding="utf-8")
        print(json.dumps({"result": report["result"], "target": target,
                          "cold_start_s": report["cold_start_s"], "idle_rss_mb": report["idle_rss_mb"],
                          "chat": report.get("chat"), "out": str(out)}, ensure_ascii=False, indent=2))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=r"D:\ZhihengInstall\spine")
    ap.add_argument("--port", type=int, default=8781)
    ap.add_argument("--out", default="reports/p1_04_low_spec.json")
    ap.add_argument("--minutes", type=int, default=0)
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--accept-current-env", action="store_true")
    args = ap.parse_args()
    run(pathlib.Path(args.root), args.port, pathlib.Path(args.out), args.minutes, args.quick,
        args.accept_current_env)


if __name__ == "__main__":
    main()
