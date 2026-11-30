# ADR: 跨数据库隐私清除与崩溃恢复

状态：Proposed（设计已形成，尚未实现）
范围：Memory SQLite 与 Document Index SQLite 的正则清除。
目标：任何崩溃、锁冲突或进程退出，都不能把“部分清除”报告成“清除成功”。

## 1. 当前问题（代码事实）

- `pai/memory.py::Memory.purge(pattern)` 在记忆库连接上扫描并删除/置空内容。
- 文档清除调用 `pai.doc_index.purge_text(pattern)`；后者在独立 SQLite 连接中删除 documents、chunks、chunks_fts 并单独 commit。
- Memory.purge 后续还调用 `set_affect()`、`set_principles()`；这些公开方法各自 commit。
- 两库没有共同原子事务；文档库已提交而记忆库失败时会部分清除。原则历史、情绪复位也可能在最终提交前先行提交。
- `doc_index.index()` 没有持久化清除写屏障，扫描期间新写入的文档可能漏出清除清单。

## 2. 决策

采用 **SQLite 本地事务 + 持久化清除计划 + 幂等执行 + 启动恢复** 的轻量 Saga / transactional-outbox 模式。不引入服务端、消息队列或分布式事务。

恢复日志不保存用户正则、命中文本、文档内容或文本摘要。跨库计划只保存随机 job_id、文档 ID、状态、时间与安全错误码。

## 3. 数据结构

### Memory DB：purge_jobs

- `job_id TEXT PRIMARY KEY`
- `status TEXT NOT NULL`：`documents_pending | completed`
- `created_at TEXT NOT NULL`
- `updated_at TEXT NOT NULL`
- `attempts INTEGER NOT NULL DEFAULT 0`
- `last_error_code TEXT NOT NULL DEFAULT ''`

不保存 pattern、用户文本、命中内容、文件名或错误原文。

### Document DB

`purge_gate`：单行写屏障（id=1、job_id、created_at），同一时间最多一个清除任务持有。

`purge_plans`：
- `job_id TEXT PRIMARY KEY`
- `doc_ids_json TEXT NOT NULL`（仅不可变 document ID 列表）
- `state TEXT NOT NULL`：`prepared | completed`
- `created_at TEXT NOT NULL`

## 4. 协议与事务边界

1. **准备文档计划**：Document DB 使用 `BEGIN IMMEDIATE`。若已有 gate，拒绝并返回 busy；否则建立 gate，在同一事务中扫描文档名和 chunks，按当前正则选出 doc_id，写入 purge_plans，提交。正则只驻留调用进程内存。
2. **提交本地记忆清除**：Memory DB 使用单一 `BEGIN IMMEDIATE`。把当前 purge 中所有本地删除、置空、原则历史、情绪复位及 FTS 同步改为不自行 commit 的内部 helper；同一事务写入 `purge_jobs(status='documents_pending')`。异常时整体 rollback。
3. **执行文档清除**：Document DB 用 `BEGIN IMMEDIATE`，按计划 doc_id 删除 FTS、chunks、documents；更新计划为 completed，删除 gate，在同一事务 commit。重复执行必须安全：已删除 ID 视为成功。
4. **完成协调记录**：Memory DB 把 job 状态更新为 completed。只有步骤 3、4 成功后，调用方才返回 `completed`。
5. **报告语义**：步骤 2 已提交但步骤 3/4 未完成时，返回 `pending_recovery`，明确告知清除尚未全部完成；不得返回成功。
6. **启动恢复**：启动时扫描 Memory DB 中 `documents_pending` jobs，按 job_id 重放步骤 3、4；采用有上限指数退避。恢复期间保留 gate。
7. **孤儿计划处理**：若 Document DB 有 gate/plan，但 Memory DB 可确认正常打开且没有对应 job，则作为步骤 1 后崩溃的孤儿计划安全清理。Memory DB 不可访问时不得推断为孤儿，保留 gate 并报告待恢复。

## 5. 并发与写入屏障

- `doc_index.index()` 必须在同一个 `BEGIN IMMEDIATE` 事务内检查 gate 并写入文档、分块和 FTS。
- gate 存在时拒绝或短暂排队新索引写入；不可静默绕过。
- `delete_doc()` 与索引替换路径也必须遵守 gate 策略。
- 屏障检查和写入必须同一 SQLite 事务，不能先查 gate 再另开连接写入。
- 搜索可继续读，但 UI 不得在 pending 时把清除描述为已完成。

## 6. 状态机

```text
Document: no_plan -> prepared + gate_held -> completed + gate_released
Memory:   no_job  -> documents_pending -> completed

Recovery:
- prepared + no Memory job（且 Memory DB 已确认健康） -> 清理孤儿 plan/gate
- documents_pending + prepared plan -> 幂等删除 -> completed
- documents_pending + completed plan -> 标记 Memory completed
- completed + no gate -> terminal success
- 任何未知组合 -> recovery_required；不得擅自释放屏障或声称成功
```

## 7. 验收标准

- 两个 SQLite 文件独立，在每个事务边界注入崩溃；重启后最终收敛且命中文本无残留。
- 文档删除覆盖 documents、chunks、chunks_fts。
- 同一 job 重放 1、2、10 次结果一致。
- 扫描/执行期间并发 index，不得出现清除清单遗漏的命中文档。
- Memory DB 写入失败时不留下永久 gate；崩溃后的 orphan recovery 可清理。
- Memory DB 不可访问时不释放 gate。
- FTS 不可用时主表清除仍正确，FTS 可重建。
- 错误、审计和计划中不出现原始 pattern、用户文本、chunk 内容或文件名。
- 只有两库完成后才返回 completed；pending 必须明确可见。
- VACUUM 仅为 best-effort，不作为逻辑清除成功条件，也不宣称能消除 SSD/OS 快照残留。

## 8. 回滚策略

- 新表可保留，不影响旧版本；新协调器通过单一 feature boundary 接管 purge。
- 实现故障时停用新入口并保留未完成 job 与 gate，不删除恢复证据。
- 只有确认无 pending jobs 后才允许回退旧入口；旧入口不得宣称跨库原子清除。
- schema migration 使用可重复执行的 `CREATE TABLE IF NOT EXISTS`，不破坏现有数据库。

## 9. 实施顺序

P0：无 commit helper、Memory 单事务、jobs outbox。
P0：Document gate / plan / 幂等执行器。
P0：启动恢复与 pending UI 状态。
P1：崩溃注入、并发索引、FTS/锁冲突测试。
P1：数据迁移与旧版本回滚演练。
