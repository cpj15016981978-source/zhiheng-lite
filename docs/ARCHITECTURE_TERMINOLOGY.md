# Architecture Terminology and Numbering
# 架构术语与编号规范

Status: normative repository convention  
Effective: 2026-11-30  
Applies to: architecture docs, roadmap items, issues, pull requests, implementation plans, test plans, and acceptance reports.

本文件是智衡仓库中三套编号体系的唯一术语基准。出现冲突时，以本文件为准；其他文档应链接本规范，不得自行重新定义编号含义。

## 1. Three independent axes / 三套独立体系

P、L、S 是三个不同维度，不是同一条优先级序列：

| Prefix | Formal name | Meaning | Answers |
|---|---|---|---|
| P0–P3 | Product Upgrade Roadmap / 产品升级路线 | 安全、稳定、Agent Core、竞争力四个产品建设方向 | 为什么做、产品建设属于哪个方向？ |
| L0–L3 | Permission Level / 权限等级 | 只读、受限写入、状态修改、不可逆操作四级权限边界 | Agent 获准做什么？ |
| S1–S4 | Capability Evolution Stage / 能力进化阶段 | 长任务可靠性、Skill 生命周期、记忆与策略进化、受控自我改进 | 能力进化建设推进到哪一阶段？ |

Never use P0–P3 to name capability evolution stages. Never use L0–L3 as roadmap priority or maturity labels. Never use S1–S4 as permission levels.

## 2. P0–P3: Product Upgrade Roadmap / 产品升级路线

P 编号只用于产品路线图的四个建设方向：

| ID | Direction | 中文定义 |
|---|---|---|
| P0 | Security | 安全：权限边界、隐私保护、审批、隔离、审计与回滚 |
| P1 | Stability | 稳定：可靠性、兼容性、异常处理、恢复能力与质量门禁 |
| P2 | Agent Core | Agent Core：对话编排、任务执行、工具调用、记忆和模型调度等核心能力 |
| P3 | Competitiveness | 竞争力：差异化能力、效率、体验、生态与产品价值 |

P 编号描述产品建设方向，不表示某个任务的权限，不表示 S 阶段的先后。若项目路线图另有经负责人批准的细化定义，应更新本节并同步引用文档，不得悄悄改变编号含义。

## 3. L0–L3: Permission Levels / 权限等级

L 编号只用于 Agent 对资源和外部世界的操作权限：

| ID | Level | 中文定义 | Typical boundary |
|---|---|---|---|
| L0 | Read-only | 只读 | 读取、检索、分析，不改变外部状态 |
| L1 | Restricted write | 受限写入 | 在明确范围内创建或修改可恢复内容，例如受控目录或沙箱文件 |
| L2 | State change | 改变状态 | 执行会影响应用、账户、服务或其他系统状态的操作；按具体风险要求审批 |
| L3 | Irreversible / high-impact | 不可逆或高影响操作 | 删除、付款、对外发送、发布、权限变更等可能造成难以撤销后果的操作，必须有明确的人类确认 |

权限按操作实际影响判定，不按 Skill 名称、模型判断或任务阶段判定。低等级权限不自动包含高等级权限；Skill、工具或模型不得自行提升权限。具体执行仍须遵循仓库现有安全策略和审批机制。

## 4. S1–S4: Capability Evolution Stages / 能力进化阶段

S 编号是本项目能力进化路线的唯一阶段名称：

| ID | Stage | Scope | Core acceptance |
|---|---|---|---|
| S1 | Long-task Reliability / 长任务可靠性 | 持久化检查点、进度与事件、进程重启恢复、失败重试、步骤幂等/去重、最终结果验证 | 中断并重启后从正确检查点继续；已完成步骤不重复执行；最终状态和结果可核验 |
| S2 | Skill Lifecycle / Skill 生命周期 | Skill 候选生成、隔离测试、版本管理、审批发布、回滚 | 任务经验先成为候选；测试通过并经授权后才能发布；可追溯和回滚 |
| S3 | Memory and Strategy Evolution / 记忆与策略进化 | 分层记忆、经验提取、失败分析、技能匹配、新旧策略对照评估 | 记忆可追溯、可评估；新策略以固定基准和未见任务集证明不劣或改善 |
| S4 | Controlled Self-improvement / 受控自我改进 | 发现能力缺口、生成代码/工具/策略候选、隔离验证、人工批准、受控发布 | 系统可以提出并验证改进，但未经授权不得修改正式运行环境或提升自身权限 |

S1–S4 表示能力建设阶段，不代表所有任务必须串行执行，也不代表权限逐级提高。任何阶段的实现都必须遵守 L0–L3 权限规则及现有审批门禁。

## 5. Required labels / 工作项标注规则

涉及跨体系的 Issue、PR、设计方案或验收报告，应分别标注适用维度：

```text
Roadmap: P0 | P1 | P2 | P3 | N/A
Permission: L0 | L1 | L2 | L3 | N/A
Evolution: S1 | S2 | S3 | S4 | N/A
```

Example:

```text
Title: Persist long-task checkpoints and resume after restart
Roadmap: P1
Permission: L1 (checkpoint files/database writes are constrained to the task store)
Evolution: S1
```

标注规则：

1. 每个维度独立判断；不适用时写 N/A，不要为了填满标签而强行归类。
2. 一项工作可以同时属于一个或多个 P 方向，但权限等级必须按其实际最高操作风险标注。
3. S 标签表示该工作主要推进的能力进化阶段；跨阶段工作可列多个 S 标签，并说明主阶段。
4. 不得写成含义不明的“P0 阶段”“L2 优先级”或“S3 权限”。
5. 任务范围或权限发生变化时，必须同步更新标签、审批要求和验收标准。
6. P、L、S 标签不能替代 Decision / Scope / Acceptance / Evidence / Rollback 决策记录。

## 6. Governance / 规范维护

- 新增或调整 P、L、S 定义，必须由项目负责人明确决策，并同步更新本文件及引用文档。
- 旧文档若将能力进化阶段写作 P0–P3，应在修改时迁移为 S1–S4；不得把产品升级路线 P0–P3 的历史记录重解释为 S 阶段。
- PR review 应检查编号是否使用正确、权限是否被低估、验收是否可验证。
- 本规范只统一术语，不代表任何功能已经实现，也不代表某项能力已通过测试或获得生产授权。

## 7. Related architecture documents / 相关架构文档

- [GPT Project Lead Handover Contract](PROJECT_LEAD.md)
- [Continuous Conversation in the Existing Zhiheng Architecture](app-window-dual-channel-design.md)
- [S1 Long-task Recovery Contract](S1_LONG_TASK_RECOVERY.md)
