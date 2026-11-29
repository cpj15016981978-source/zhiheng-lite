# 知衡 当前环境验收报告

日期：2026-11-29  
模式：**current_env_pass**（不是 G4400/8GB 验收）

## 环境

| 项目 | 实测 |
|---|---|
| CPU | Intel Xeon E5-2670 v2，10C/20T |
| RAM | 32,692 MB |
| OS | Windows 10 19045 |
| Python | 3.13.5 |
| 磁盘空闲 | 6.2 GB（偏低） |
| App | D:\ZhihengInstall\spine，1.2.0-dev |

## 验收结果

| 项目 | 结果 |
|---|---:|
| 冷启动到 /api/health | **2.62 s** |
| idle RSS | **48.2 MB** |
| chat | **HTTP 200，9.02 s** |
| 30 分钟稳定性 | **172 个样本，0 错误，health 全 200** |
| 30 分钟 RSS | 48.3 MB 起，48.3 MB 终，**无增长** |
| 结论 | **current_env_pass** |

## 未覆盖

```text
G4400 / 8GB 目标机
真实 tokens/s（本次只测本机 qwen2.5:1.5b 级联）
Word / Excel / PDF 办公任务
并发操作
8GB OOM / 卡死
```

## 风险

```text
磁盘只剩 6.2GB，低配机可能更紧
Office 未验收，不能写三件套已通过
这台是 32GB Xeon，不能当 8GB 通过
```

## 产物

```text
D:\DSH\p1_04_current_env.json
D:\DSH\p1_04_current_env.md
D:\DSH\p1_04_current_env.log
```

## 结论

当前环境验收通过：冷启快、RSS 低且 30 分钟无增长、chat 可用。  
但不是 G4400/8GB 验收，也不是完整 P1-04（Office 未测）。
