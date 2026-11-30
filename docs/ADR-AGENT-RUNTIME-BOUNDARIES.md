# ADR: Agent Runtime 职责边界与渐进式拆分

状态：Proposed（边界设计已形成，尚未实施重构）
目标：保留 Windows 本地模块化单体，不引入微服务；逐步降低 orchestrator 对模型、记忆、工具、界面和调度模块的直接耦合。

## 1. 当前代码事实

- `pai/orchestrator.py` 直接导入模型网关/本地模型、记忆脑、Wiki、路由、反思、调度、文化与诗词知识、情感、自我模型/自审、语音、工具循环、工作区、trace、activity、persona、prompt layout、能力路由、代码路由、记忆层等多个模块。
- 编排模块同时包含模型调用/回退与用量记录、推理模式选择、prompt 构造，以及多类能力协调，存在中央耦合风险。
- `pai/router.py` 是可选只读检索路由，不是总任务执行器。
- `pai/tool_loop.py` 是模型发起工具调用的协议适配器，当前最多一次调用；不是完整工作流执行引擎。
- `pai/task_ledger.py` 已有独立任务状态、合法迁移、幂等键和审批记录，是未来 Execution Runtime 的重要基础，但它本身不是执行器。
- `pai/capability_registry.py` 负责能力登记/发现；登记表本身不是授权系统，工具执行入口仍须重新校验。

## 2. 决策

采用 **模块化单体 + 明确端口/接口 + 适配器**。不拆进程、不引入消息中间件、不要求所有模块立即重写。

Runtime 负责确定性编排与状态流转；模型只提出候选计划/内容，不能直接获得权限。每个副作用工具必须经过 policy/approval gate，结果必须验证并写入可追踪任务记录。

## 3. 目标职责

### Interface Layer
Web、Desktop、CLI、Local API、Voice。只做输入输出、会话展示和用户确认，不直接访问数据库或执行器内部实现。

### Agent Runtime
- **TaskPlanner**：把目标转为结构化步骤，不执行副作用。
- **ContextBuilder**：组合会话、记忆、文档和能力上下文，输出来源引用。
- **ExecutionEngine**：按有序步骤执行已批准动作，管理超时、取消、重试和幂等。
- **ResultVerifier**：按验收条件检查产物、状态和副作用；未验证不能标记成功。
- **TaskCoordinator**：连接 Planner、Policy、Execution、Verifier 和 TaskLedger，不直接实现具体工具。

### Model Runtime
通过 ModelGateway / ModelRouter 暴露统一接口：chat、embed、rerank、asr、tts、vision、judge。统一超时、token/成本统计、模型能力声明与回退策略。模型适配器不得直接写任务库或绕过 Policy。

### Tool Runtime
- 工具登记：名称、版本、输入/输出 schema、权限等级、风险级别、幂等策略、超时、网络需求。
- 唯一执行入口：执行前检查 capability enabled、policy、approval token、scope。
- 本地函数优先；高风险文件/命令操作使用隔离工作区和最小权限。
- 执行后返回结构化结果、文件清单/哈希和审计事件，不把敏感正文写入普通日志。

### Knowledge Runtime
通过统一接口访问 Memory、Conversation、Document Index、Wiki、World/Graph。数据库可以独立；统一接口不等于强制合库。返回 source IDs、profile scope、删除/保留策略和健康状态。

### Policy Runtime
集中提供 `authorize(action, principal, scope)`、`require_approval(action, scope)`、`network_decision(destination, purpose)`。默认拒绝未知动作；最终副作用点必须重新校验，不能只信 Planner 或 UI 的预检查。

### Storage & Recovery
SQLite stores、Task Ledger、purge outbox、backup/restore。区分业务数据、审计元数据和恢复元数据；恢复状态必须可观察。

## 4. 稳定接口草案

```python
class TaskPlanner:
    def plan(self, goal: str, context: dict) -> dict: ...

class PolicyEngine:
    def authorize(self, action: dict, principal: dict, scope: dict) -> dict: ...

class ToolExecutor:
    def execute(self, tool_name: str, args: dict, context: dict) -> dict: ...

class ResultVerifier:
    def verify(self, expected: dict, result: dict) -> dict: ...

class KnowledgeProvider:
    def search(self, query: str, profile: str, limit: int = 5) -> dict: ...

class TaskCoordinator:
    def submit(self, goal: str, profile: str, approvals: dict | None = None) -> dict: ...
```

这是接口草案，不要求立即创建空文件；先用契约测试固定接口，再由现有模块适配。

## 5. 模块映射（建议，不代表已经完成）

| 目标边界 | 现有模块/资产 | 迁移方向 |
|---|---|---|
| TaskCoordinator | orchestrator.py、task_ledger.py | 抽 facade，保持 handle() 兼容 |
| TaskPlanner | reasoning.py、orchestrator planning logic | 纯函数化，禁止副作用 |
| ExecutionEngine | tool_loop.py、job_runner.py、job_worker.py | 统一执行协议 |
| ResultVerifier | verifier.py | 作为任务成功的必要条件 |
| Model Runtime | model_gateway.py、model_router.py、providers | 统一 capability/timeout/fallback contracts |
| Tool Runtime | tools.py、file_tools.py、code_agent.py、browser/desktop | 统一注册 schema 与最终授权 |
| Knowledge Runtime | memory/conversation/doc_index/wiki/world | 统一 provider contract，保留独立存储 |
| Policy Runtime | exec_guard/approval_token/network_policy/privacy_mode | 集中策略接口，副作用点强制校验 |
| Storage & Recovery | SQLite modules、task_ledger、backup | 增加恢复/健康/清除作业状态 |

## 6. 非目标

- 不改写全部 pai 模块。
- 不把单机应用拆成微服务。
- 不要求用户电脑常驻多个后台服务。
- 不让模型自行授予权限。
- 不把所有数据库合并成一个数据库。
- 不把向量数据库、远程 Agent 或云 API 设为必需依赖。

## 7. 分阶段迁移与验收

### R0：基线与调用图
固定 orchestrator 公共入口和关键行为 golden tests；生成导入依赖图与副作用调用图；标注工具执行、数据库写入、网络访问入口。

### R1：Policy / Tool contract
定义结构化 tool manifest 和统一 authorize/execute contract；迁移一个低风险只读工具、一个有副作用工具。
验收：未知工具默认拒绝；UI/Planner 不能绕过执行器授权。

### R2：TaskCoordinator facade
从 orchestrator 抽任务协调 facade，旧 handle() 兼容转发；TaskLedger 是任务状态唯一权威来源，不复制第二套状态机。
验收：现有对话 golden tests 不变；任务失败/取消/重试可追踪。

### R3：Execution / Verifier
统一工具执行、超时、重试、取消、幂等与结果验证。
验收：未经验证的任务不能标记 succeeded；崩溃后不重复执行非幂等副作用。

### R4：Knowledge Provider
给 Memory / Conversation / Document / Wiki / World 建立统一只读检索协议。清除恢复由独立跨库协调器负责，不把知识接口误当成跨库事务。

### R5：逐步缩减 orchestrator
每次只迁移一条能力路径，旧接口兼容；调用者迁完、测试覆盖、性能不退化后才删除旧路径。

## 8. 总体验收门槛

- 现有 golden/regression suite 不退化。
- 依赖方向稳定：Interface -> Coordinator -> ports；adapters 不反向导入 UI。
- Policy 在最终副作用点生效。
- 任务状态与执行日志可追踪，重试有幂等保障。
- 记忆/文档查询返回来源；删除操作返回可恢复状态。
- 离线模式不因拆分增加网络依赖。
- 在目标低配机器上测量内存、启动时间和单任务延迟。

## 9. 回滚

每个阶段保留旧 facade 与兼容入口；通过路由切回旧路径。新接口达到契约覆盖前不得删除旧实现。
