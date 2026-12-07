# 班级桌面看板

聚合班级通知的 Windows 桌面看板：置底显示在屏幕一侧，按学科分类展示作业、公告、课件与提醒，支持 QQ 群消息自动采集、手动粘贴/拖入文件、AI 摘要与分类、图片 OCR，以及文件一键打开。

> 仅供班级自用。使用中存在问题请反馈，不稳定处请谅解。

## 功能概览

- **桌面看板**：右半屏或右 1/4 屏置底显示，半透明桌面壁纸背景，可全屏。
- **通知来源**：QQ 群（LLOneBot / NapCat）、官方 QQ 机器人（备选）、智慧校园（智慧一中）、手动添加。
- **AI 处理**：DeepSeek 生成摘要、判断学科与类别；未配置 Key 时按规则分类，原文展示。
- **文件处理**：自动下载 QQ 文件、图片 OCR、按学科归档、一键打开、转发到指定 QQ 群。
- **课表联动**：ClassIsland 插件推送上课状态，支持下课提醒、上课自动静音 QQ、课堂专注过滤。
- **远程访问**：局域网或 Cloudflare 隧道访问，可选登录验证。
- **每日清空**：定时清空看板通知，智慧校园长期通知除外。

## 发行版使用

### 系统要求

- Windows 10 / 11（64 位）
- Microsoft Edge WebView2 Runtime（Win10/11 一般已自带）
- 如需 QQ 采集：另装 LLOneBot 或 NapCat，并登录 QQ

### 安装与启动

1. 解压发行包到**可写目录**，例如 `D:\班级桌面看板\`，不要放 `C:\Program Files\`。
2. 双击 `班级桌面看板.exe`。
3. 首次启动会自动在 exe 同目录创建 `data\`，配置、数据库、附件、日志都在这里。

发行包目录结构：

```text
班级桌面看板\
├─ 班级桌面看板.exe
├─ README.md
├─ 看板操作说明.md
├─ 插件\
│  └─ ClassIsland.DashboardBridge-1.3.2.0.cipx
└─ data\                 首次启动自动创建
   ├─ config.json        设置与配置
   ├─ dashboard.db       通知数据库
   ├─ attachments\       附件
   ├─ backups\           备份
   └─ app.log            运行日志
```

> 整个文件夹可以整体拷贝到另一台电脑，配置和数据会一起带走。
> 如果从旧版升级：旧版数据在 `%APPDATA%\班级桌面看板`，把其中内容复制到新目录的 `data\` 即可。

### 自动更新

「设置 → 关于 → 检查更新」从 GitHub Releases 获取最新版本，显示更新说明。确认后下载 `ClassDashboard-win-x64.exe`，校验 SHA256，退出程序，由 `update.bat` 替换 exe 并重新启动。`data\` 不受影响。

- 源码运行时不支持自动替换，请手动打包。
- 无法访问 GitHub 时，可在 `data\config.json` 设置 `update_mirror`（如 `https://gh-proxy.com/`）或 `update_api` 使用镜像。
- 仓库地址在构建时写入；本地构建可用 `update_repo` 覆盖，格式 `owner/repo`。

## 设置页

点击看板底部「⚙️ 设置」，或点击右上角连接状态图标。设置分 6 个选项卡：

| 选项卡 | 内容 |
| --- | --- |
| 常规 | 看板布局、开机自启动、远程访问登录验证 |
| QQ 接入 | 自动重连、群聊读取白名单、文件转发、官方机器人、发送账号身份 |
| AI 与通知 | DeepSeek API Key、文件保存路径、每日清空时间 |
| 外部接入 | 智慧校园、ClassIsland 推送、上课自动静音 |
| 外观 | 壁纸背景、预设配色、字号缩放、类别色与学科色 |
| 关于 | 开发者与使用说明 |

大部分设置保存后立即生效。外观颜色的调整会先即时预览，点击「保存」后持久化。

完整的看板操作说明（通知确认、置顶、拖拽合并、全屏画布、AI 指令等）见 `docs/看板操作说明.md`；发行包内为根目录 `看板操作说明.md`。

## 配置说明

### 配置文件位置

打包版：`exe 同目录\data\config.json`
源码运行：项目根目录 `data\config.json`

配置由程序自动读写，一般不需要手工编辑。删除该文件会恢复默认设置（数据库和附件不会删除）。

可用环境变量 `CLASSDASH_DATA_DIR` 指定其他数据目录。

### DeepSeek API Key（AI 摘要 / 分类 / 语音转写）

在「设置 → AI 与通知」中填写，密钥保存到 Windows 凭据管理器，不写入 `config.json` 明文。

未配置 Key 时：

- 通知仍可正常接收、展示和打开文件；
- 学科与类别使用规则判断；
- AI 摘要、AI 指令、语音转写不可用。

获取 Key：<https://platform.deepseek.com/>

### QQ 接入（LLOneBot / NapCat）

1. 安装 LLOneBot（推荐 LuckyLillia 版本）或 NapCat，登录 QQ。
2. 在 LLOneBot / NapCat 中开启 OneBot v11：
   - 正向 WebSocket：`ws://127.0.0.1:3001`
   - HTTP API：`http://127.0.0.1:3000`
3. 如有 access_token，在「设置 → QQ 接入 → OneBot access_token」填写；留空表示不使用。
4. 看板「设置 → QQ 接入 → QQ 群聊读取」填写群号，或点「获取群列表」勾选。
5. 「发送账号身份识别」给老师 QQ 绑定学科 / 班主任身份，方便自动归类与课堂专注。

说明：

- 群白名单留空 = 不读取任何群；填写后只读取指定群。
- 只有消息 @ 本账号时才自动回复 / 响铃。
- 建议使用非主力账号，低频读取，避免风控。
- 官方 QQ 机器人只能收到群内 @ 消息与私聊文字，不能替代 OneBot。

### 文件保存与每日清空

- 「文件保存路径」默认当前用户桌面，收到的文件按学科保存到该目录下的学科文件夹。
- 「每日清空」只清空看板通知，不移动文件；文件归档由外部归类工具负责。
- 智慧校园通知属于长期通知，不受每日清空影响。

### ClassIsland 课表接入

两种方式，插件优先、读档案兜底：

1. **插件（推荐）**：安装 `ClassIsland.DashboardBridge` 插件，实时推送当前课程和上课状态。发行包「插件」目录内的 `.cipx` 可在 ClassIsland 中导入安装；安装后重启 ClassIsland。
2. **读档案兜底**：直接读取 ClassIsland 的 `data/Profiles/Default.json`。

在「设置 → 外部接入」启用后，可配置：

- 上课 / 午休自动把 QQ 切到「请勿打扰」；
- 静音期间自动回复提示文字；
- 对方回复触发词后在 ClassIsland 响铃；
- 自定义响铃 WAV 文件。

课堂专注会按「发送账号身份识别」中的学科过滤通知：非当前课程老师的通知隐藏，无学科、系统、智慧校园通知保留。

### 智慧校园

在「设置 → 外部接入 → 智慧校园」填写接口基址和设备 MAC。MAC 用于 SSO 登录，填错会登录失败。启用后按轮询间隔拉取教师端通知公告。

> 该接入模块含学校接口签名密钥，不随公开源码仓库提供；公开版本缺少此功能。

### 外观

支持深色 / 浅色 / 高对比预设，也可逐项调整背景、卡片、文字、强调色、未读/置顶/喊人/智慧校园背景色，以及类别色和学科色。字号缩放 90% 至 130%。

### 开机自启动

「设置 → 常规」可开启或关闭。开启后程序随 Windows 登录启动。

### 远程访问

默认监听 `0.0.0.0:8765`，同一局域网设备可访问 `http://电脑IP:8765`。可在「常规」中启用用户名密码验证。外网访问需要自建 Cloudflare 隧道；配置说明在源码仓库 `docs/remote-cloudflare-silent.md`，其中含本机专用域名与证书路径，不随发行包提供。

## 隐私说明

发行版**不包含任何 API Key、账号密码或个人信息**：

- DeepSeek Key 由使用者自行填写，保存在本机 Windows 凭据管理器。
- QQ 机器人 Secret、access_token 同样保存在凭据管理器。
- `config.json` 只保存普通设置，请勿把含有个人信息的 `data\` 目录发给别人。
- 日志 `data\app.log` 可能包含群号、发送者等运行信息，反馈问题前请先检查并删除敏感内容。

## 常见问题

**双击没反应 / 窗口不出现**
查看 `data\app.log`。首次启动若目录不可写（如 Program Files），请把整个文件夹移到 D 盘等可写位置。

**QQ 状态一直显示未连接**
确认 LLOneBot / NapCat 已登录，OneBot 正向 WebSocket 端口为 3001，HTTP 端口为 3000；如有 token 需配置 `qq_access_token`。

**AI 摘要不可用**
检查「设置 → AI 与通知」中的 DeepSeek API Key 是否已填写，网络能否访问 `api.deepseek.com`。

**文件没有自动分类**
确认「文件保存路径」正确且有写入权限；点击「手动分类（按学科）」可重新分类。

**升级后数据不见了**
新版数据在 exe 同目录 `data\`。旧版在 `%APPDATA%\班级桌面看板`，复制过来即可。

## 从源码运行 / 构建

需要 Python 3.10（推荐 uv）。

```powershell
uv sync --extra files --extra ai --extra ocr --extra qq --extra ops
.\run.bat
```

打包单文件 exe：

```powershell
.\build.bat
# 输出 dist\班级桌面看板.exe
```

或使用 spec：

```powershell
.venv\Scripts\pyinstaller.exe --noconfirm --clean 班级桌面看板.spec
```

打包版数据目录为 exe 同目录 `data\`，源码运行数据目录为项目 `data\`。

### 发布新版本

推送 `v` 开头的 tag 后，GitHub Actions 在 `windows-latest` 上构建并创建 Release：

```powershell
git tag v1.3.3
git push origin v1.3.3
```

Release 附件固定为：

```text
ClassDashboard-win-x64.exe
ClassDashboard-win-x64.exe.sha256
```

本地构建时版本号优先取环境变量 `BUILD_VERSION`，否则取最近 tag：

```powershell
$env:BUILD_VERSION = "v1.3.3"
.\build.bat
```

## 目录结构

```text
app/                 Python 后端（API、数据模型、QQ、处理管线、窗口控制）
web/                 前端页面（看板、设置、移动端）
classisland-plugin/  ClassIsland 桥接插件（.NET 8）
data/                源码运行时数据（数据库、附件、日志）
dist/                构建产物
docs/                远程访问等文档
scripts/             运维与打包脚本
tests/               测试
```

## 关于

- 开发者：fxysk/于轼轩
- 开发工具：Claude Code/Deepseek
- 使用中存在问题请反馈，不稳定处请谅解。
- 仅供班级自用！
