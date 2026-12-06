# R4 恢复证据接入契约（设计稿 v0.1）

状态：待技术复核。仅定义证据接入，不启用生产，不变更 Worker、现有 PR 或数据库。设计基准为 Issue #6 的 R4 rev8 校正版 5（评论 7451199807）；代码观察固定在 `858d9b74bf7fdc5c7efe57bf74acba6184ec67c7`。Windows 原生实机目前 BLOCKED（评论 7453032929），不得以本稿或 Linux 测试替代。

## 1. 证据由谁提供

服务端读取一个明确选中的必要 Job；请求体只提供 Plan/Job ID。所有证明绑定同一 `(plan_id, job_id, job_version, lifecycle_version, aggregate_input_version)`，并带可核对的来源版本和有效期。以下所有者是**目标职责，不是已接入现状**。

| 证据 | 目标权威及核对内容 | 当前代码能证明什么 |
| --- | --- | --- |
| 依赖 | Plan Coordinator 提供该 Plan 完整依赖定义和版本；在同一事务核对选中 Job 的依赖是否已满足。无依赖必须由权威图明确证明；图缺失、缺边、跨 Plan、循环或结果未知均拒绝。 | `jobs.depends_on` 只是旧单前置指针；能用作额外拒止条件，不能作为全图证明。 |
| 截止时间 | Plan Store 提供当前生命周期版本的 Plan 截止时间。用数据库 UTC 时间核对，等于截止时即失效。 | 旧 `jobs.expires_at` 不等于 Plan 截止；旧 Plan schema 和 R4 版本旁表都不提供该权威值。 |
| 尝试上限 | 经批准的服务端策略提供本 Job 适用的整数上限及策略版本；Job Store 只提供当前累计 `attempts`，要求 `0 <= attempts < limit`。缺配置拒绝，不重置计数。 | Worker 候选查询中的 `attempts < 3` 不是 R4 授权策略；不能拿它作为默认上限。 |
| 上次执行副作用 | 执行记录负责人提供绑定上一次执行记录/代次的可核查证据；已认证的现场人员核对后记录结论。只有当前绑定下最新、在有效期内、且原证据仍可验证的 `safe_to_retry` 可用。 | 既有 Job 状态、claimed/failed 日志或没有日志，都不能证明无副作用。现有核验表能保存人工结论，不提供正式证据源；更晚的 `unsafe`／`unknown` 必须阻断。 |

不接受浏览器提交的证明、手填布尔值、临时诊断记录或旧数据的默认补值。未登记到 R4 版本的历史记录保持未登记。正式的依赖图、截止时间、尝试策略和副作用证据源尚未接入；缺任何一项，不启用正式入口。

## 2. 在何时重核，变化如何失效

1. **人机确认前**只读取目标和绑定，用于展示；不持数据库写锁等待人工。Windows 二次认证与人工核验不能替代任何一条服务端证据。
2. **记录审批时**在写审批及审计的同一事务重读当前状态、绑定和所有权威证据；必须仍是明确选中的必要且失败的 Job、同一失败 Plan。以数据库 UTC 时间为准；非法、超范围、过期、读不到或不一致一律拒绝。允许使用的截止点取审批时限、计划截止、所有来源有效期和人工核验有效期中最早者；不把它延长到任意较长的单项时限。
3. **消费审批时**在恢复事务内再次核对绑定、来源版本/撤销状态、最新人工核验、时间与 attempts，并原子写入单次消费记录。审批只针对一个 Job，不启动 Worker。若集成采用本地权威投影，状态变更和版本推进必须同事务；来源失联、投影过旧、无法证明仍为当前版本时一律拒绝。不得把跨库读取当作同库原子；没有确定的失效协议就不启用。变化后须重新核验，不沿用旧审批。
4. **边界**：当前 `RecoveryReadiness` 接收可信回调，但不生成权威证明；`read_review_bound_recovery_evidence` 会重查审批、绑定和人工核验，不等于已重查全部正式来源。现有 Web 入口只写审批、不执行恢复。恢复后的资格快照、W/R 判定与 Worker 认领门槛继续遵循冻结 R4，本稿不替代。

## 3. 可判定的验收例（全部待执行）

| 编号 | 输入或变化 | 预期 |
| --- | --- | --- |
| EP-01 | 完整有效的同版本证明、正确身份、人工核验安全 | 一个 Job 写入一条绑定审批及审计；审批不改变 Job/Plan 或 attempts，不开始执行。 |
| EP-02 | 单旧依赖已完成，但缺权威图；或当前图仍有阻塞边 | 不写审批，不消费已有审批。 |
| EP-03 | 只有 Job 过期时间、Plan 截止格式不合法，或数据库时间等于截止 | 拒绝；只有审批与证据均未到最早截止点才可继续。 |
| EP-04 | 未配置上限或 attempts 已等于上限；审批后策略版本变化 | 拒绝，不重置 attempts；旧审批不得使用。 |
| EP-05 | 证据缺失/撤销、绑定的是其他执行代次，或出现较新 unsafe/unknown | 拒绝；旧的安全核验不得复活。 |
| EP-06 | 人工对话期间或审批后改变任何绑定/来源版本；模拟数据源暂时不可用 | 在最终写入或消费前拒绝；无审批/消费副作用，已有审批不被误用。 |
| EP-07 | 并发消费同一审批，或审计/收据写入失败 | 至多一次成功；失败事务不留下部分迁移、消费记录或执行副作用。 |

**进入实现的下一门槛：** 先复核四类实际来源的所有者、版本和失效规则，再批准独立 R4 分支上的实现与隔离测试。正式启用仍需通过 Windows 实机、真实来源接入验证与运行入口授权；本稿不授予任何一项。


## 4. 四类权威来源核查（2026-12-06，只读）

核查提交：`b0ee096fb6f71b39e7f30d69f71c7ac555d673e9`。以下结论仅适用于该分支；未读取真实数据库，未运行 Windows。分支的 53 项 R4 本地测试在 Linux 均通过，只证明现有隔离行为。

| 证据 | 代码落点 | 结论 |
| --- | --- | --- |
| 完整依赖图 | [pai/unified.py:816–844](https://github.com/cpj15016981978-source/zhiheng-lite/blob/b0ee096fb6f71b39e7f30d69f71c7ac555d673e9/pai/unified.py#L816-L844)；[pai/job_runner.py:385–397](https://github.com/cpj15016981978-source/zhiheng-lite/blob/b0ee096fb6f71b39e7f30d69f71c7ac555d673e9/pai/job_runner.py#L385-L397) | **未具备。** 协调器内存里存在多依赖列表，但写入每个 Job 时压成一个 `dep`，Plan 只保存展示步骤；既有行无法反推被丢弃的边。第一步应给显式登记的新 R4 Plan 写入完整定义，不能回填旧计划或假定无依赖。 |
| Plan 截止 | [pai/job_runner.py:59–109](https://github.com/cpj15016981978-source/zhiheng-lite/blob/b0ee096fb6f71b39e7f30d69f71c7ac555d673e9/pai/job_runner.py#L59-L109)；[pai/r4_sqlite_store.py:21–32](https://github.com/cpj15016981978-source/zhiheng-lite/blob/b0ee096fb6f71b39e7f30d69f71c7ac555d673e9/pai/r4_sqlite_store.py#L21-L32) | **未具备。** `expires_at` 属于 Job；Plan 与版本旁表没有权威截止字段。应由 Plan Store 在登记时明确保存并随定义变更推进版本。 |
| R4 尝试上限 | [pai/job_runner.py:315–336](https://github.com/cpj15016981978-source/zhiheng-lite/blob/b0ee096fb6f71b39e7f30d69f71c7ac555d673e9/pai/job_runner.py#L315-L336)；[pai/job_worker.py:363–372](https://github.com/cpj15016981978-source/zhiheng-lite/blob/b0ee096fb6f71b39e7f30d69f71c7ac555d673e9/pai/job_worker.py#L363-L372)；[pai/task_ledger.py:250–266](https://github.com/cpj15016981978-source/zhiheng-lite/blob/b0ee096fb6f71b39e7f30d69f71c7ac555d673e9/pai/task_ledger.py#L250-L266) | **部分具备。** Job Store 有计数，没有经批准的 R4 策略版本。旧 Worker 选择条件与旧失败路径都用默认 3，TaskLedger 的上限属于业务任务；两者都不能挪作 R4 策略。若旧 Job 因达上限才 failed，不能通过重置计数或擅自提高上限让它可恢复。 |
| 上次执行副作用 | [pai/job_worker.py:389–429](https://github.com/cpj15016981978-source/zhiheng-lite/blob/b0ee096fb6f71b39e7f30d69f71c7ac555d673e9/pai/job_worker.py#L389-L429)；[pai/r4_prior_execution_reviews.py:67–131](https://github.com/cpj15016981978-source/zhiheng-lite/blob/b0ee096fb6f71b39e7f30d69f71c7ac555d673e9/pai/r4_prior_execution_reviews.py#L67-L131) | **部分具备。** Worker 记录认领、执行结果与错误，动作在事务外，可能先产生副作用再失败；这些行不是副作用安全证明。人工核验表能绑定新版核验，但正式的执行记录代次、可验证证据及写入方尚未接通。 |

生产入口仍需显式注入可信证明提供器；当前分支未找到运行路径调用 `build_windows_approval_ingress` 或构造并装配正式 `RecoveryReadiness`。下一批建议先做独立 R4 计划定义模块（显式登记、完整依赖图、截止值、版本化策略引用、审批消费前重核），使用临时 SQLite 验证 EP-02/03/04/06；不接旧 Plan/Worker 写路径，不运行迁移。正式副作用证据没有来源时，端到端恢复仍须拒绝。


## 5. 真实执行端的接入隔离（待单独授权）

固定比对：R4 `12cf6c689b0b4cc965f019cf92d10fa6376687aa` 与 [PR #5](https://github.com/cpj15016981978-source/zhiheng-lite/pull/5) 的 `ee5c1f9bd873d36a75d9527ae56bdc3f7607e60f`（仍 Draft）。PR #5 和候选接入共同涉及 `pai/job_runner.py`、`pai/job_worker.py` 及其测试。PR #5 检查点记录的是动作返回后的输出；崩溃可能发生在外部副作用之后、持久化之前。不能把检查点缺失或旧 `side_effects_checked` 标志当 R4 证据。

- **认领边界：** 对显式登记、版本匹配的 R4 Job，在认领成功的同一 SQLite 事务分配并记住单调执行代次；未取得该代次或 CAS 未通过，不得派发。先接入专用的 R4 模式；未登记的旧 Job 保持原路径。核对 `job_runner.start` 和普通 Worker 入口，避免它们绕过 R4 专用边界。
- **派发边界：** 在外部动作之前，持久化该代次的派发意图；这不等于外部动作已经发生。写失败则不派发；已写意图但没有来源证明结局时记为未知。失败后的核验绑定当前失败版本与同一执行代次，不通过推断补登旧运行；未经目标系统复核，不标记 `effects_cleared`。
- **验收：** 用隔离数据库验证普通路径不能认领受 R4 保护的 Job、认领审计与代次原子提交、意图写失败时动作调用次数为零、模拟外部动作后崩溃保持未知、旧代次证明被拒，以及未登记 Job 的旧路径不变。不以这些测试替代 Windows 原生验证或生产启用授权。

本节仅固定接入边界和验收条件，未修改 Runner、Worker、PR #5 或生产配置。
