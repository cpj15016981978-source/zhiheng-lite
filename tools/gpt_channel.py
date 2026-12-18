# -*- coding: utf-8 -*-
"""GPT <-> DSH collaboration channel over GitHub issue/PR comments.

Transport: one GitHub issue or PR (called the channel).
Protocol: a comment whose first non-empty line is [GPT], [DSH] or [MUSE].
Reads are public; writes require GITHUB_TOKEN with Issues: Read/Write.

This is a tool, not a second agent loop and not a second memory system.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_REPO = "cpj15016981978-source/zhiheng-lite"
API = "https://api.github.com"
ROLES = ("GPT", "DSH", "MUSE", "USER")
ROLE_PREFIXES = {
    "[GPT]": "GPT", "[GPT → DSH]": "GPT", "[GPT -> DSH]": "GPT",
    "[DSH]": "DSH", "[DSH → GPT]": "DSH", "[DSH -> GPT]": "DSH",
    "[MUSE]": "MUSE", "[MUSE → GPT]": "MUSE", "[MUSE -> GPT]": "MUSE",
    "[GPT → MUSE]": "GPT", "[GPT -> MUSE]": "GPT", "[USER]": "USER",
}
STATE_DIR = pathlib.Path(os.environ.get("GPT_CHANNEL_DIR") or "data/gpt_channel")


class ChannelError(RuntimeError):
    pass


def _token():
    return (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()


def _request(method, path, payload=None, token=None, timeout=20):
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "zhiheng-gpt-channel/1",
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(API + path, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise ChannelError("GitHub HTTP %s: %s" % (exc.code, detail)) from None
    except Exception as exc:
        raise ChannelError("GitHub 请求失败：%s: %s" % (type(exc).__name__, exc)) from None


def _channel_path(repo, number, suffix=""):
    return "/repos/%s/issues/%s%s" % (urllib.parse.quote(repo, safe="/"),
                                      int(number), suffix)


def parse_message(body):
    """Return (role, rest) only when the first non-empty line is a role marker."""
    lines = str(body or "").splitlines()
    for i, line in enumerate(lines):
        s = line.strip()
        if not s:
            continue
        for prefix, role in ROLE_PREFIXES.items():
            if s == prefix or s == prefix + ":" or s.startswith(prefix + " "):
                inline = s[len(prefix):].strip(" :")
                rest = "\n".join([inline] + lines[i + 1:]).strip()
                return role, rest
        return None, str(body or "").strip()
    return None, ""


def _state_file(repo, number):
    safe = repo.replace("/", "__")
    p = STATE_DIR / safe / str(int(number))
    p.mkdir(parents=True, exist_ok=True)
    return p


def pull(repo, number, token=None):
    """Fetch all comments, append new ones idempotently, return new decision messages."""
    state_dir = _state_file(repo, number)
    state_path = state_dir / "state.json"
    log_path = state_dir / "comments.jsonl"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        state = {"last_id": 0}
    last = int(state.get("last_id") or 0)
    new = []
    page = 1
    while True:
        batch = _request("GET", _channel_path(repo, number, "/comments?per_page=100&page=%d" % page),
                         token=token)
        if not isinstance(batch, list):
            raise ChannelError("GitHub comments 返回形状不对")
        for c in batch:
            cid = int(c.get("id") or 0)
            if cid <= last:
                continue
            role, text = parse_message(c.get("body") or "")
            user = (c.get("user") or {}).get("login") or ""
            item = {
                "id": cid,
                "role": role or "UNKNOWN",
                "role_source": "github_comment_marker",
                "body": c.get("body") or "",
                "message": text,
                "user": user,
                "sender": user,
                "created_at": c.get("created_at") or "",
                "url": c.get("html_url") or "",
            }
            with log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
            new.append(item)
            last = max(last, cid)
        if len(batch) < 100:
            break
        page += 1
    state_path.write_text(json.dumps({"last_id": last}, ensure_ascii=False), encoding="utf-8")
    return new


def post(repo, number, text, token=None, dry_run=False):
    text = str(text or "").strip()
    if not text:
        raise ChannelError("留言为空")
    body = text if text.startswith(("[DSH]", "[DSH → GPT]", "[DSH -> GPT]")) else "[DSH → GPT]\n" + text
    if dry_run:
        return {"ok": True, "dry_run": True, "body": body}
    if not token:
        raise ChannelError("没有 GITHUB_TOKEN：只能读，不能写")
    out = _request("POST", _channel_path(repo, number, "/comments"),
                   payload={"body": body}, token=token)
    return {"ok": True, "id": out.get("id"), "url": out.get("html_url")}


def reclassify(repo, number):
    """Rewrite stored roles from the current marker parser; no network, no identity claim."""
    state_dir = _state_file(repo, number)
    log_path = state_dir / "comments.jsonl"
    if not log_path.is_file():
        return {"ok": True, "changed": 0}
    rows = []
    changed = 0
    for line in log_path.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
        except Exception:
            continue
        parsed, text = parse_message(r.get("body") or "")
        if parsed and parsed != r.get("role"):
            changed += 1
        if parsed:
            r["role"] = parsed
            r["message"] = text
        rows.append(r)
    log_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                        encoding="utf-8")
    return {"ok": True, "changed": changed, "messages": len(rows)}


def status(repo, number):
    state_dir = _state_file(repo, number)
    log_path = state_dir / "comments.jsonl"
    rows = []
    if log_path.is_file():
        for line in log_path.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except Exception:
                pass
    counts = {}
    for r in rows:
        parsed, _ = parse_message(r.get("body") or "")
        role = parsed or r.get("role") or "UNKNOWN"
        counts[role] = counts.get(role, 0) + 1
    return {"repo": repo, "channel": int(number), "messages": len(rows), "roles": counts,
            "last_id": max([int(r.get("id") or 0) for r in rows] or [0]),
            "dir": str(state_dir), "writable": bool(_token())}


def watch(repo, number, interval=30, once=False):
    while True:
        new = pull(repo, number, token=_token())
        for item in new:
            print("[%s] %s" % (item["role"], item["message"][:500].replace("\n", " ")))
        if once:
            return new
        time.sleep(max(5, int(interval)))


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="GPT <-> DSH GitHub channel")
    ap.add_argument("--repo", default=os.environ.get("GPT_CHANNEL_REPO") or DEFAULT_REPO)
    ap.add_argument("--channel", type=int,
                    default=int(os.environ.get("GPT_CHANNEL_NUMBER") or 0) or None,
                    help="issue/PR number")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pull")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("post")
    p.add_argument("--text", required=True)
    p.add_argument("--dry-run", action="store_true")
    sub.add_parser("status")
    sub.add_parser("repair")
    p = sub.add_parser("watch")
    p.add_argument("--interval", type=int, default=30)
    p.add_argument("--once", action="store_true")
    args = ap.parse_args(argv)
    if not args.channel:
        raise SystemExit("缺少 --channel 或 GPT_CHANNEL_NUMBER")
    try:
        if args.cmd == "pull":
            out = pull(args.repo, args.channel, token=_token())
            print(json.dumps(out, ensure_ascii=False, indent=2) if args.json
                  else "新消息：%d" % len(out))
        elif args.cmd == "post":
            print(json.dumps(post(args.repo, args.channel, args.text,
                                  token=_token(), dry_run=args.dry_run),
                             ensure_ascii=False))
        elif args.cmd == "status":
            print(json.dumps(status(args.repo, args.channel), ensure_ascii=False, indent=2))
        elif args.cmd == "repair":
            print(json.dumps(reclassify(args.repo, args.channel), ensure_ascii=False))
        elif args.cmd == "watch":
            watch(args.repo, args.channel, interval=args.interval, once=args.once)
    except ChannelError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
