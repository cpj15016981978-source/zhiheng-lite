# Virtual Collaborator（已并入核心）

协作者不再是独立模块/独立页。

## 位置

```text
pai/unified.py :: CollaboratorStore
/coordinator
GET/POST /api/collaborator/*
```

`/collaborator` 只做 302 → `/coordinator`。

## 核心内容

```text
协调者：目标 → 步骤 → 执行/并行只读/恢复
协作者：角色卡 / 任务板 / 交接笔记
文件审批：/api/approvals/local + execute/deny
```

## 边界

```text
不自动执行
不自动批准
不写文件
不共享私人记忆
高风险仍走 approval token
```

## 存储

```text
collaborators / collab_tasks / collab_handoffs
同一个 memory DB，不另开记忆系统
```

## 测试

```text
tests/test_collaborator.py 4 OK
UI selfcheck 6/6（coordinator 包含协作者/审批）
contract gates GREEN
```

## 已删除

```text
pai/collaborator.py
web/collaborator.html
```

## 未做

```text
没有多协作者调度
没有任务依赖图
没有自动交接给 agent-team
```
