# UI Self-check v0.1

目标：用瀏覽器自動化做「渲染 → 截圖 → 讀樹 → 模擬操作 → 修復 → 再驗」，不是只看代碼。

## 路由

```text
/chat
/files
/memory
/coordinator
```

## 每次檢查

```text
1. 打開頁面
2. 截圖
3. 讀語義樹
4. 檢查文字溢出 / 控件遮擋 / 右側超出
5. 模擬核心操作
6. 出報告
7. 修復後重跑
```

## 本次結果（2026-11-29）

### 發現

```text
/chat 用戶訊息也被渲染「想 / 做 / 得」
原因：activityHtml(m) 冇檢查 role
```

### 已修

```text
activityHtml 只對 role === 'ai' 返回活動卡
部署到 D:\ZhihengInstall\spine\web\chat.html
```

### 修復後

```text
userActivity = 0
aiActivity = 48
頁面右側超出 = 0
```

### 頁面

- `/chat`：可渲染、輸入框/按鈕正常，修復後用戶氣泡不再有活動卡。
- `/files`：文件審批頁正常，暫無待審批文件。
- `/memory`：記憶健康頁正常，圖譜可渲染。
- `/coordinator`：表單/按鈕存在，無右側溢出。

## 限制

```text
尚未自動模擬所有審批/拒絕對話
尚未覆蓋 8GB 與 Office
截圖只在當前 Xeon/32GB 環境
```

## 下一步

```text
把此流程接成可重跑腳本
加 UI 回歸：用戶訊息不得有 activity
加 mobile/narrow viewport
加 approval 卡片 approve/reject 模擬
```
