# App 窗口连续对话（core）

## 目标

分析进行中，用户仍可连续发消息；新消息得到回答，分析不中断。

## 实现

```text
webapp.py
  _GEN_LOCK：BoundedSemaphore（默认 3）
  PAI_CHAT_CONCURRENCY：可调，1–8

web/chat.html
  streaming 时输入框/发送按钮不再禁用
  新消息走独立 /api/chat（remember=false）
  主分析仍走 /api/events SSE
```

默认槽位：

```text
1 个长分析 SSE
+ 2 个连续对话请求
```

## 边界

```text
不是插件；属于 webapp/App 核心
分析期间暂不支持附件/联网搜索的并发消息
最多 3 个同时生成；超过会等前一个快速请求释放
停止按钮只停主 SSE，不会取消并行问题
```

## 验收

```text
1. 长分析进行中连续发 3 条 → 3 条都回答：通过（tests/test_zz_webapp_concurrency.py）
2. 分析不中断：SSE 继续完成：通过
3. 不新增付费调用：通过（同一模型/后端）
4. 审批/隐私边界不变：通过（/api/chat 原路径）
```

## 测试证据

```text
tests/test_zz_webapp_concurrency.py：1 test OK
全量：1488 tests OK（125 skipped）
UI selfcheck：6/6
```

## 未做

```text
真 App 窗口多气泡并发 UI 的截图验收
并发请求的取消/重试 UI
按会话排队与公平调度
真机 G4400/8GB 压测
```
