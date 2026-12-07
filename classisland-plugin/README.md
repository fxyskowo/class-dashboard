# 班级看板桥接（ClassIsland 插件）

ClassIsland 提醒提供方 + 组件，与「班级桌面看板」双向联动：

- 每 5 秒（状态变化立即）向 `POST /api/classisland/state` 推送课表状态，供看板课堂专注使用；
- 每次进入「课间休息」时向 `GET /api/classisland/pull` 发「获取申请」，看板返回**当前全部**未确认通知；插件用一个 ClassIsland 原生提醒把各条通知横向排成一行滚动显示，每条通知前用强调色标出「类型 · 发出人 · 学科」，正文用大号字；
- 组件「看板未读」轮询 `GET /api/classisland/unread`，有未确认通知时在主界面显示铃铛图标和数量。

看板前端的滚动提醒已移除，下课提醒统一走 ClassIsland。

## 配置

在 ClassIsland「提醒」设置页选中「班级看板桥接」，打开高级设置即可编辑：

- **启用班级看板联动**：关闭后既不推状态也不拉提醒；
- **看板地址 / 端口**：默认 `127.0.0.1:8765`，改完立即生效，无需重启 ClassIsland。

设置由 ClassIsland 保存到提醒提供方设置中。

## 使用

1. 重启 ClassIsland 后，设置 →「提醒」→「班级看板桥接」出现开关与地址；
2. 主界面编辑组件时添加「看板未读」，有未确认通知时显示图标；
3. 看板有未确认 QQ 通知时，下课会收到 ClassIsland 原生滚动提醒。

## 编译

需要 .NET 8 SDK：

```powershell
dotnet build -c Release
```

## 安装

把 `bin/Release/net8.0/` 里的以下文件复制到
`D:\ClassIsland_app_windows_x64_selfContained_folder\data\Plugins\ClassIsland.DashboardBridge\`：

- `ClassIsland.DashboardBridge.dll`
- `ClassIsland.DashboardBridge.deps.json`
- `manifest.yml`

重启 ClassIsland。看板「设置 → ClassIsland 课表联动」的状态接口会显示 `source: "plugin"`。
