# S1 长任务可靠性（第一刀）

标注：S1 / L1 / 对应产品升级路线 P1  
状态：第一刀已实现并测试；不等于 S1 全量完成。

## 已做

```text
job_runner.sync_plan_state()
  plan 状态跟 jobs 真实状态收口：
  all done → succeeded
  any failed/expired → failed
  running/waiting/pending → 对应状态

finish / fail / fail_or_retry
  作业状态变化后同步 plan

coordinator_step / coordinator_status
  执行或读取后同步 plan
```

## 已有基础

```text
jobs / plans / job_events 持久化在 SQLite
run_once 原子领活（pending → running）
depends_on 依赖闸
attempts / fail_or_retry
resume_plan 将失败步骤恢复 pending
trajectory 轨迹
```

## 验收

```text
三步任务：读取 a / b / c
执行第一步
模拟进程中断，只保留 jobs.db 重新读取
从第二步继续
第一步不重复领活、结果不变
最终 plan = succeeded
```

测试：

```text
tests/test_s1_long_task.py
```

## 边界

```text
这是检查点/恢复第一刀，不是完整 S1
未做：崩溃点精确到 step 内部、幂等副作用去重、超时恢复、真机断电
未做：自动重试策略调参
```

## 判定

```text
S1 第一刀：通过
S1 完成：未完成
```
