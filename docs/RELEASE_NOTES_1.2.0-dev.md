# 知衡 1.2.0-dev Release Notes

日期：2026-11-29  
提交：`f91433e`  
状态：development RC，不是 stable。

## 本版新增

```text
Capability Registry：115 张核心能力卡 + /capabilities
Virtual Collaborator：/collaborator，角色卡/任务板/交接笔记
Privacy 面板：/privacy，模式/L0-L3/加密导出/删除
UI self-check：7 页，--snap / --tree / --script
Capability Router：route metadata 移入 registry
组合计划：memory→office / files→office；router 只允许 draft，正式写入需 /files 审批
```

## 质量

```text
本地全量：1485 tests OK（126 skipped）
GitHub CI：run 46275208246 success
UI self-check：7/7 PASS
```

## 安装

```text
完整便携包内置 Python 3.13.5
install.bat → %LOCALAPPDATA%\Programs\Zhiheng
```

已验证：

```text
干净目录安装
内置 runtime 启动
health 200 / 1.2.0-dev
卸载后目录消失
```

## P0 修正（2026-11-29）

```text
Office 正文解析：body 初始化 bug 已修，DOCX/PPTX/XLSX 回读正文通过
Office 路由审批：router 正式写入返回 needs_approval，不再直接写
```

## 已知问题

```text
PDF 未验证：无 LibreOffice/Word COM
G4400/8GB 未验证：当前环境 Xeon/32GB
桌面 MessageBox 未人手确认
session-search 仍 disabled（161MB session 索引超时）
terminal/worktree installed-not-used
auto-review 只在 Auto preset 生效
代码签名未做
```

## 不要宣称

```text
stable
fully offline installer signed
Office/PDF 全通过
G4400/8GB 达标
```
