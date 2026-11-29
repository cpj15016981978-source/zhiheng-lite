# Virtual Collaborator v0.1

落在知衡 app 的本地协作者 MVP。

## 位置

```text
/collaborator
```

## 功能

```text
角色卡：月白 / 本地工作协作者 / 能力 / 边界
任务板：todo / doing / blocked / done
交接笔记：摘要 / 已完成 / 下一步 / 证据 / SHA-256
记忆搜索：只读复用 /api/memory/search
```

## 边界

```text
不自动执行
不自动批准
不写文件
不共享私人记忆
不替代 /files 审批
```

任务板和交接写入 local memory DB；文件/外部动作仍走现有审批。

## API

```text
GET  /api/collaborator
POST /api/collaborator/task
POST /api/collaborator/task/update
POST /api/collaborator/handoff
```

POST 受 UI nonce 门禁；没有新增审批权。

## 测试

```text
tests/test_collaborator.py 4 OK
UI selfcheck 6/6（含 /collaborator）
```

## 已知边界

```text
没有多协作者调度
没有任务依赖图
没有自动交接给另一个 agent
```

下一步才考虑 agent-team 接入，不在 v0.1。
