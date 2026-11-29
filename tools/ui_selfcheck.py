# -*- coding: utf-8 -*-
"""Repeatable UI self-check for the Knowledge app.

Requires Playwright (dev-only; not an app runtime dependency):
  pip install playwright
  python tools/ui_selfcheck.py --base-url http://127.0.0.1:8753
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

PAGES = ("chat", "files", "memory", "coordinator", "privacy")


def check_page(page, name, out_dir, base_url):
    url = ""
    errors = []
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(base_url.rstrip("/") + "/" + name, wait_until="domcontentloaded", timeout=20000)
    page.wait_for_timeout(800)
    url = page.url
    shot = out_dir / (name + ".png")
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
    info.update({"page": name, "url": url, "screenshot": str(shot),
                 "console_errors": errors[:10]})
    info["ok"] = not info["overflow"] and not errors and (
        info["userActivity"] == 0 if name == "chat" else True)
    return info



def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8753")
    ap.add_argument("--out", default="reports/ui_selfcheck")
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
                row = check_page(page, name, out_dir, args.base_url)
            except Exception as exc:
                row = {"page": name, "ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
            rows.append(row)
            print("%s %s" % (name, "OK" if row.get("ok") else "FAIL"), flush=True)
        browser.close()
    report = {"base_url": args.base_url, "pages": rows,
              "passed": sum(1 for r in rows if r.get("ok")), "total": len(rows)}
    (out_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = ["# UI self-check", "", "Base: `%s`" % args.base_url, "",
             "| Page | OK | Overflow | Console | Screenshot |", "|---|---:|---:|---|---|"]
    for r in rows:
        lines.append("| %s | %s | %d | %d | %s |" % (
            r["page"], r.get("ok"), len(r.get("overflow") or []),
            len(r.get("console_errors") or []), r.get("screenshot", "")))
    (out_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps({"passed": report["passed"], "total": report["total"],
                      "out": str(out_dir)}, ensure_ascii=False))
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
