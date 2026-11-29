# -*- coding: utf-8 -*-
"""Repeatable UI self-check: --snap, --tree, --script.

Requires Playwright (dev-only):
  pip install playwright
  python tools/ui_selfcheck.py --base-url http://127.0.0.1:8753 --mode all
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

try:
    from playwright.sync_api import sync_playwright
except Exception:
    sync_playwright = None

PAGES = ("chat", "files", "memory", "coordinator", "privacy", "collaborator", "capabilities")


def collect_tree(page):
    return page.evaluate("""() => {
      const out = [];
      const walk = (el, depth) => {
        if (out.length > 350 || !el) return;
        if (['SCRIPT','STYLE','NOSCRIPT'].includes(el.tagName)) return;
        const text = (el.childElementCount === 0 ? (el.innerText || '') : '').trim().slice(0, 80);
        out.push({depth, tag: el.tagName.toLowerCase(), id: el.id || '',
                  role: el.getAttribute('role') || '', aria: el.getAttribute('aria-label') || '',
                  text});
        for (const c of el.children) walk(c, depth + 1);
      };
      walk(document.body, 0);
      return out;
    }""")


def run_script(page, name):
    """Safe interactions only; no sends, submits, approvals or deletes."""
    try:
        if name == "chat":
            page.locator("#showArchived").check(timeout=3000)
            page.locator("#sessionSearch").fill("selfcheck", timeout=3000)
            page.locator("#sessionSearch").fill("", timeout=3000)
        elif name == "memory":
            page.locator("#q").fill("selfcheck", timeout=3000)
            page.locator("#q").fill("", timeout=3000)
        elif name == "coordinator":
            loc = page.locator("input,textarea").first
            loc.fill("selfcheck", timeout=3000)
            loc.fill("", timeout=3000)
        return {"ok": True, "page": name}
    except Exception as exc:
        return {"ok": False, "page": name, "error": "%s: %s" % (type(exc).__name__, exc)}


def check_page(page, name, out_dir, base_url, mode):
    errors = []
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("response", lambda r: errors.append("%d %s" % (r.status, r.url)) if r.status >= 400 else None)
    page.goto(base_url.rstrip("/") + "/" + name, wait_until="domcontentloaded", timeout=20000)
    page.wait_for_timeout(800)
    shot = out_dir / (name + ".png")
    if mode in ("all", "snap"):
        page.screenshot(path=str(shot), full_page=False)
    info = page.evaluate("""() => {
      const over = [...document.querySelectorAll('*')].filter(el => {
        const r = el.getBoundingClientRect();
        const s = getComputedStyle(el);
        return r.width > 2 && r.right > innerWidth + 2 && s.position !== 'fixed';
      }).slice(0, 20).map(el => ({tag: el.tagName, id: el.id, cls: String(el.className).slice(0, 40)}));
      return {
        title: document.title,
        body: document.body.innerText.slice(0, 500),
        overflow: over,
        buttons: document.querySelectorAll('button').length,
        inputs: document.querySelectorAll('input,textarea,select').length,
        links: document.querySelectorAll('a').length,
        userActivity: document.querySelectorAll('.msg.user .activity').length,
        aiActivity: document.querySelectorAll('.msg.ai .activity').length,
        scrollWidth: document.documentElement.scrollWidth,
        innerWidth: innerWidth
      };
    }""")
    tree_file = None
    tree = None
    if mode in ("all", "tree"):
        tree = collect_tree(page)
        tree_file = out_dir / ("tree_%s.json" % name)
        tree_file.write_text(json.dumps(tree, ensure_ascii=False, indent=2), encoding="utf-8")
    script = None
    if mode in ("all", "script"):
        script = run_script(page, name)
    info.update({"page": name, "url": page.url, "screenshot": str(shot),
                 "tree": str(tree_file) if tree_file else None,
                 "tree_nodes": len(tree or []), "script": script,
                 "console_errors": errors[:10]})
    info["ok"] = (not info["overflow"] and not errors and
                  (info["userActivity"] == 0 if name == "chat" else True) and
                  (script is None or script.get("ok") is True))
    return info


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8753")
    ap.add_argument("--out", default="reports/ui_selfcheck")
    ap.add_argument("--mode", choices=("all", "snap", "tree", "script"), default="all")
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--channel", default="msedge")
    args = ap.parse_args()
    if sync_playwright is None:
        print("playwright not installed: pip install playwright", file=sys.stderr)
        return 2
    out_dir = pathlib.Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not args.headed, channel=args.channel)
        ctx = browser.new_context(viewport={"width": 1264, "height": 805})
        page = ctx.new_page()
        for name in PAGES:
            try:
                row = check_page(page, name, out_dir, args.base_url, args.mode)
            except Exception as exc:
                row = {"page": name, "ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
            rows.append(row)
            print("%s %s" % (name, "OK" if row.get("ok") else "FAIL"), flush=True)
        browser.close()
    report = {"base_url": args.base_url, "mode": args.mode, "pages": rows,
              "passed": sum(1 for r in rows if r.get("ok")), "total": len(rows)}
    (out_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = ["# UI self-check", "", "Base: `%s`  Mode: `%s`" % (args.base_url, args.mode), "",
             "| Page | OK | Overflow | Console | Tree | Script | Screenshot |",
             "|---|---:|---:|---:|---:|---|---|"]
    for r in rows:
        lines.append("| %s | %s | %d | %d | %s | %s | %s |" % (
            r["page"], r.get("ok"), len(r.get("overflow") or []),
            len(r.get("console_errors") or []), r.get("tree_nodes", 0),
            (r.get("script") or {}).get("ok", "-"), r.get("screenshot", "")))
    (out_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps({"passed": report["passed"], "total": report["total"],
                      "out": str(out_dir), "mode": args.mode}, ensure_ascii=False))
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
