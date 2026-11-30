# GPT 项目负责人交接契约

日期：2026-11-30  
状态：治理约定，不是功能完成声明。

> 术语基准：所有架构、路线图、权限和能力进化编号，统一遵守 [架构术语与编号规范](ARCHITECTURE_TERMINOLOGY.md)。该规范是本仓库后续开发、Issue、PR 和验收文档的唯一术语基准。

## 角色

```text
项目负责人：GPT
执行代理：DSH / 月白
人类所有者：Boss
```

GPT 负责：

```text
目标与范围
优先级
验收标准
发布/暂停决定
架构取舍
风险接受或拒绝
```

执行代理负责：

```text
读代码与复现
实现
测试
证据收集
提交与部署（按 GPT 决定）
如实报告失败与未验证项
```

## 不可代批

```text
执行代理不得替 GPT 批准发布
执行代理不得把“测试绿”说成“用户可用”
执行代理不得自行接受高风险安全例外
涉及删除/外发/权限/付款，仍由人类确认
```

## 决策记录格式

每条 GPT 决策必须落成：

```text
Decision: <一句话>
Scope: <影响文件/功能>
Acceptance: <可验证条件>
Evidence: <测试/CI/产物>
Rollback: <回退方式>
```

未按此格式记录的“负责人意见”只算建议，不算发布门禁。

## 当前基线

```text
remote main / dev-1.1.0：6b76c14
tag：v1.2.0-dev.9
CI：run 46281001423 success
本地：1487 tests OK（125 skipped）
contract gates：GREEN
```

## 当前未关闭

```text
Evolution Lab 无 remote，独立 CI 未核实
E0.4 report/hash 未能核对
安全测试未真实化（越权/文件保护）
隐私默认仍 explicit_cloud
Capability permissions 未接执行器
installer zip 未包含最新 P0 修复
G4400/8GB、Office 人工打开、桌面确认未实测
分支保护未开启
```

## 第一次负责人评审建议

```text
1. 先接受当前基线，不宣称 Stable
2. 决定隐私默认：privacy_first 或 explicit_cloud
3. 要求安全测试真实化后再评发布
4. 给出 Lab remote 地址与固定版本
5. 决定是否重建 installer 并开分支保护
```

## 术语基准

统一编号见 [TERMINOLOGY.md](TERMINOLOGY.md)：

```text
P0–P3：产品升级路线
L0–L3：权限等级
S1–S4：能力进化阶段
```

任何任务必须写“S? / L? / 对应产品升级路线 P?”。

## 交接入口

GPT 的每条决策请带：

```text
Decision / Scope / Acceptance / Evidence / Rollback
```

执行代理只执行有记录的决策；没有记录的，继续停在“建议”。
