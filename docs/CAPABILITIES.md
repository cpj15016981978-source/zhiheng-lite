# Capability Registry

核心能力登记表，属于 `pai`，不是独立服务。

## 入口

```text
/capabilities
GET /api/capabilities
```

## 卡片来源

```text
pai/*.py 的 CAPABILITY（AST 读取，不 import）
skills/ 的 SKILL.json / SKILL.md
```

## 每张卡

```text
id / kind / name / description
switch_env / default_on
stores_user_text / network
approval
source
permissions
risk
```

## 当前规模

```text
114 cards
107 modules
7 skills
16 network
20 stores_user_text
```

## 边界

```text
只读，不执行能力
不自动打开模块
不把来源/命令/明文写进页面
```

## 下一步

把 router 从硬编码正则逐步接到 registry，但高风险的网络/写文件能力仍由现有审批控制。


## Router / composition / eval

- `capability_router._hits` now reads `ROUTE_RULES` from this registry.
- `capability_router.compose()` returns safe draft plans: `memory->office`, `files->office`; formal workspace writes are rejected with `needs_approval`.
- Draft plans carry `scope=draft` / `requires_approval=False`; only draft output is allowed.
- `tools/capability_eval.py`: 10 cases, route 90%, composition 100%, 0 approval plans (draft-only), cost 0.
