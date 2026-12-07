# 外网安卓控制：Cloudflare Tunnel 静默版

域名：`example.com`  
固定地址：`https://classdash.example.com`

不用 VPN。一次配置后，每天开机登录 Windows，隧道和看板自动静默运行。

## 架构

```
安卓 App
  -> https://classdash.example.com
  -> Cloudflare 边缘（TLS / WAF）
  -> Cloudflared Windows 服务（开机自启）
  -> http://127.0.0.1:8765（看板）
```

- 看板只监听 `127.0.0.1`，公网只能经 Cloudflare 进入。
- `Cloudflared` 是 Windows 服务，开机自启，断线自动重连。
- 看板由计划任务 `ClassDashboard` 在登录后隐藏启动，崩溃自动重启。
- 登录 token 存 SQLite，桌面重启后安卓不用重新登录。

## 前置检查

1. 域名 `example.com` 已添加到 Cloudflare。
2. Cloudflare 站点状态是 **Active**，不是 Pending。
3. 看板当前能正常启动。
4. 学校电脑用管理员 PowerShell 操作；家里脚本不用管理员。

Cloudflare Tunnel 不要求 Zero Trust。没有银行卡时用本地证书模式。

## 两台电脑：今天在家 / 明天学校

工具拆成两个脚本：

- `scripts/cloudflare-home-prepare.ps1`：家里创建隧道，导出文件。
- `scripts/cloudflare-school-setup.ps1`：学校导入文件，装服务和静默启动。

学校脚本不会打开 Cloudflare 登录页。

### 今天在家

普通 PowerShell，项目根目录：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\cloudflare-home-prepare.ps1
```

脚本会：

1. 下载 `cloudflared.exe` 到 `C:\Tools\cloudflared\`（已有则跳过）。
2. 打开浏览器登录 Cloudflare，选择 `example.com`。
3. 找到或创建隧道 `classdash`。
4. 创建 `classdash.example.com` 的 DNS。
5. 导出到桌面 `classdash-cloudflare-export`：
   ```
   cloudflared.exe
   cert.pem
   <Tunnel-ID>.json
   tunnel-id.txt
   README.txt
   ```

把整个 `classdash-cloudflare-export` 文件夹拷到 U 盘。不要在家里运行旧的 `setup-cloudflare-silent.ps1`。

下载 `cloudflared.exe` 时脚本先走 `ghproxy.net`、`gh-proxy.com`，最后才试 GitHub；镜像也失败时会提示手动放到 `C:\Tools\cloudflared\cloudflared.exe` 后重跑。学校一键包内置 `cloudflared.exe`，不需要联网下载。

### 明天在学校

1. 把 U 盘里的 `classdash-cloudflare-export` 放到项目根目录；也可以插着 U 盘让脚本自动找。
2. 管理员 PowerShell，项目根目录：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\cloudflare-school-setup.ps1
```

没自动找到就指定路径：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\cloudflare-school-setup.ps1 -SourceDir "E:\classdash-cloudflare-export"
```

脚本会：

- 导入 `cert.pem`、`<Tunnel-ID>.json`、`cloudflared.exe` 到当前 Windows 账号的 `%USERPROFILE%\.cloudflared` 和 `C:\Tools\cloudflared`。
- 不打开浏览器登录。
- 复用 `classdash` 隧道，重写 `config.yml`，使用 `protocol: http2`，避免学校网络封 UDP 7844。
- 安装 `Cloudflared` 服务，设为自动启动，失败自动重启。
- 把看板改为 `127.0.0.1:8765`。
- 创建计划任务 `ClassDashboard`：登录后延迟 30 秒隐藏启动，失败重试 3 次。
- 重启看板。

DNS 记录已存在时脚本只提示，不中断。脚本可重复运行，`config.yml` 会先备份为 `config.yml.bak`。

UAC 提权必须用你每天登录的 Windows 账号；如果弹出另一个管理员账号，把导出文件夹交给那个账号运行，或改用它登录后再运行。

### 一键包

把 `dist\ClassDashboard-OneClick.zip` 传到学校电脑，解压后双击 `一键安装.cmd`。包内已含：

```
班级桌面看板.exe
cloudflared.exe
cert.pem
<Tunnel-ID>.json
install-school.ps1
一键安装.cmd
```

安装器会复制看板到 `C:\Program Files\ClassDashboard`，导入 Cloudflare 凭据，安装 `Cloudflared` 服务和 `ClassDashboard` 计划任务。学校不需要 GitHub、不需要 Cloudflare 登录。

### 开启鉴权

看板设置 →「远程访问验证」：

- 用户名：任意。
- 密码：长随机串。不要用生日、姓名、班级号。
- 勾选「启用验证」。

保存后旧 token 作废一次，重新登录即可。

### 安卓 App

服务器地址填：

```
https://classdash.example.com
```

首次登录后 token 保存 30 天。桌面重启、看板重启都不需要重登。

### 安全

`cert.pem` 等同 Cloudflare 账号级钥匙，`<Tunnel-ID>.json` 等同该隧道钥匙。用 U 盘拷贝，不要发微信、邮件或聊天工具；学校电脑配置成功后删除 U 盘副本。学校电脑上的 `cert.pem` 也可以删除，`Cloudflared` 服务只用 `<Tunnel-ID>.json` 运行。

## 日常运行

开机 → 登录 Windows → 自动完成：

1. `Cloudflared` 服务启动并连上 Cloudflare。
2. `ClassDashboard` 计划任务启动看板，无控制台窗口。
3. 安卓 App 按 5 秒轮询，自动恢复。

不需要每天手动开隧道、开看板、重新登录。

## 验证

```powershell
Get-Service Cloudflared
Get-ScheduledTask ClassDashboard
curl.exe -i https://classdash.example.com/api/meta
```

预期：

- `Cloudflared` 状态 `Running`。
- `ClassDashboard` 状态 `Ready` 或 `Running`。
- 未带 token 访问 `/api/meta` 返回 `401`。

浏览器打开 `https://classdash.example.com` 能看到登录页；登录后能加载通知列表。

## 常见问题

**502 / 1033**

隧道没连到本机看板。检查：

```powershell
Get-Service Cloudflared
curl.exe -i http://127.0.0.1:8765/api/meta
```

看板没启动就先启动看板；端口不是 8765 就改脚本 `-Port` 后重跑。

**530 / DNS 解析失败**

CNAME 或 NS 还没生效。等几分钟，在 Cloudflare DNS 页面确认：

```
类型：CNAME
名称：classdash
目标：<Tunnel-ID>.cfargotunnel.com
代理：橙色云
```

**浏览器登录后脚本仍说缺少 cert.pem**

`cloudflared tunnel login` 必须选择 `example.com`。重新运行脚本，选择正确域名。

**安卓连不上，但浏览器能开**

检查 App 地址是否带 `https://`、是否有结尾空格或 `/`。登录过期后重新登录一次。

**看板没有随开机启动**

```powershell
Get-ScheduledTask ClassDashboard | Get-ScheduledTaskInfo
Start-ScheduledTask ClassDashboard
```

看板是 GUI 程序，必须先登录 Windows。未登录的会话不会显示看板。

## 注意

- 看板绑定 `127.0.0.1` 后，局域网直接访问 `http://192.168.x.x:8765` 会失效，统一走 `https://classdash.example.com`。
- 不要再看板设置里点「开机自启动」；脚本已关闭旧 Run 键，交给计划任务。
- 经 Cloudflare 进来的 `/api/classisland/*` 请求返回 `403`，本地 ClassIsland 插件不受影响。
- token 默认 30 天过期，过期后安卓重新登录一次。需要更长可改 `app/api/server.py` 的 `TOKEN_DAYS`。
- 密码以 PBKDF2 哈希保存，设置接口不再回传明文密码。
- 如需换用 Cloudflare 后台 token 模式：

  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts\setup-cloudflare-silent.ps1 -TunnelToken "<TOKEN>"
  ```

  此模式不会自动建 DNS，需要在 Cloudflare 后台手动添加 Public Hostname：
  `classdash.example.com -> http://127.0.0.1:8765`。
