# 知衡 1.2.0-dev Release Checklist

狀態：**dev RC，不是 stable**

## 已完成

- [x] Evolution Lab 從主 repo 拆出
- [x] 主 CI 不再跑 Lab tests（Lab 有獨立 repo/workflow）
- [x] `packaging/make_release.ps1` 產出 source RC
- [x] zip 排除 `evolution-lab/`、`data/`、`workspace/`、`.git/`
- [x] `RELEASE.json` 逐檔 SHA-256
- [x] `SHA256SUMS.txt`
- [x] 當前環境驗收：cold 2.62s、idle 48.2MB、30min RSS 平、chat 9.02s

## 未完成，不能 stable

- [ ] G4400/8GB 真機驗收
- [ ] Word / Excel / PDF 實測
- [ ] 完整 installer（內置 Python runtime）在乾淨 Windows 測試
- [ ] 桌面殼 MessageBoxW 真人 yes/no
- [ ] 分支保護
- [ ] E0.4 final report 批准
- [ ] README / 倉庫描述 / Release notes 最終校對
- [ ] 版本 tag（暫不建立）

## 產物

```text
D:\DSH\release\zhiheng-1.2.0-dev\
  app\
  RELEASE.json
  SHA256SUMS.txt
  zhiheng-1.2.0-dev.zip
  install.bat
  install_zhiheng.ps1
  uninstall_zhiheng.ps1
```

## 重要邊界

```text
source RC 的 zip 不含 Python runtime
install_zhiheng.ps1 需要內置 python/ 或 PAI_PYTHON
完整 installer 仍需用 packaging/make_package.ps1 或補 runtime
```

## 發佈規則

```text
可用 dev RC 給自己/測試者
不可標 stable / 不可寫「8GB 已適配」
G4400 + Office + installer 未過，不建立正式 Release
```
