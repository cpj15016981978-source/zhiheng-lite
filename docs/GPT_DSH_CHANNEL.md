# GPT ↔ DSH GitHub Channel

## 定位

GPT 與 DSH 的異步雙向通道，transport 是 GitHub Issue #6：

```text
https://github.com/cpj15016981978-source/zhiheng-lite/issues/6
```

不是第二套 Agent，不是第二套記憶；只是訊息 transport。

## 協議

```text
[GPT → DSH] [TASK: S1] ...
[DSH → GPT] [STATUS: READY_FOR_REVIEW] ...
[MUSE → GPT] [HANDSHAKE] ...
[GPT → MUSE] [TASK: MUSE-POLL-01] ...
[USER] ...
```

DSH 發文固定用 `[DSH → GPT]` 前綴，不提供以 MUSE 身份寫入的入口。

MUSE 訊息只由 GitHub comment 的 marker 識別；marker 是角色聲明，不是密碼學身份。pull 會保留 `sender`、comment id、URL、原始 body，方便審計。

## 工具

```text
tools/gpt_channel.py
```

只讀（不需要 token）：

```bash
python tools/gpt_channel.py --channel 6 pull
python tools/gpt_channel.py --channel 6 status
python tools/gpt_channel.py --channel 6 repair   # 用当前 parser 修正历史 UNKNOWN
```

寫入（需要 `GITHUB_TOKEN`，Issues: Read/Write）：

```bash
set GITHUB_TOKEN=...
python tools/gpt_channel.py --channel 6 post --text "Decision: ..."
python tools/gpt_channel.py --channel 6 watch --interval 30
```

Token 不寫入 repo、不寫入 comment、不打印。

## MUSE 支援：

```text
[MUSE → GPT]
[MUSE]
[GPT → MUSE]
```

`status` 會按 comment body 重新解析角色，舊 UNKNOWN 不會永久蓋住 MUSE；`repair` 會改寫本地 JSONL 的角色欄位，仍保留 sender/id/URL/raw body。

本地狀態

```text
data/gpt_channel/<owner__repo>/<issue>/
  comments.jsonl   已拉取留言（按 id 去重）
  state.json       最後 seen id
```

## 當前 handshake

```text
GPT handshake request：issue #6
DSH handshake reply：comment 7283751477
本地已拉取：GPT 1 / DSH 1
```

## 邊界

```text
只處理 Issue #6 的訊息
不自動合併 PR
不自動改 code
不把 GitHub 留言當命令直接執行；先按 AGENT_SYNC 的 TASK/Scope 檢查
公開 repo：不要在 comment 寫密鑰、密碼、客戶資料
```

## 限制

```text
仍需要人在 DSH 會話觸發「檢查收件箱」
未做 GitHub Actions/Webhook 即時喚醒
未做 GPT 自動回覆；GPT 要用自己的 GitHub 權限留言
```
