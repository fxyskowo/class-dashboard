# 远程访问：便宜域名 + Cloudflare Tunnel

> 新部署优先看 `docs/remote-cloudflare-silent.md`：域名 `example.com`，固定地址 `https://classdash.example.com`。脚本自动建隧道、DNS、Windows 服务和开机静默任务。本文保留作手动/排错参考。

手表走蜂窝网、桌面在内网 NAT 后，两者无法直连。本方案在电脑上跑一个出站隧道
（Cloudflare Tunnel），由 Cloudflare 分配固定公网 HTTPS 地址，再把请求转给本机
`http://127.0.0.1:8765`。手表侧只需把服务器地址改成该 HTTPS 域名，代码不用改。

- 免费（隧道和服务本身不收钱），只付域名年费。
- 不需要公网 IP、不需要路由器端口映射、不需要 VPS。
- 地址固定；不像 ngrok 免费版有浏览器拦截页。
- Cloudflare 终结 TLS，桌面只收本机明文 HTTP。

## 快速路径（推荐）

真正必须人工做的只有三件事：买域名、把 NS 指向 Cloudflare、开鉴权。其余由脚本完成。

前提：域名已在 Cloudflare 托管，站点状态 **Active**；看板正在本机运行。

以**管理员** PowerShell 在项目根目录运行：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup-cloudflare-tunnel.ps1 -Domain 你的域名
```

脚本自动完成：下载 cloudflared、浏览器登录、创建或复用隧道、写 `config.yml`、
创建 DNS 记录、连通性测试、安装并启动 Windows 服务。可重复运行，不会重复创建资源。

常用参数：

```powershell
-Domain example.xyz              # 必填
-Hostname classdash.example.xyz  # 默认 classdash.<Domain>
-TunnelName classdash            # 隧道名
-LocalPort 8765                  # 看板端口
-SkipTest                        # 跳过连通性测试
-SkipService                     # 只配置，不装 Windows 服务
```

浏览器登录那一步需要人工在页面上确认。看到 `[OK] 完成` 后，去开鉴权、填手表地址即可。

> 注意：DNS 记录必须在域名站点 Active 之后建，否则 `route dns` 会失败。
> 脚本失败时会打印回退命令，也可按下面第 3 节手动操作。

## 需要准备

1. 一台长期开机的电脑（跑看板 + cloudflared 服务）。
2. 一个可改 NS 的域名（自购，见下）。
3. 管理员权限（安装 Windows 服务一次）。
4. 手表已装好看板 App，且能改服务器地址。

## 1. 买域名

关键是看**续费价**，不是首年优惠价。

| 后缀 | 首年 | 续费 | 说明 |
| --- | --- | --- | --- |
| `.top` | 约 ¥1–8 | 约 ¥25–30/年 | 首选，便宜且续费低 |
| `.site` | 约 ¥10 | 约 ¥25–35/年 | 备选 |
| `.xyz` | 约 ¥8 | 约 ¥70–90/年 | 首年便宜，续费暴涨，不建议长期用 |
| `.com` | 约 ¥60–85 | 约 ¥85/年 | 无优惠但最省心 |

渠道：阿里云（万网）、腾讯云（DNSPod）等均可。任意能修改 NS 的域名都能托管
Cloudflare。国内注册商要求**实名认证**，按页面提示完成即可。

不要用免费域名（如 cc.cd）：Cloudflare 可能拒绝托管这类子域，且免费域名有回收风险，
地址一旦失效手表就连不上。

## 2. 把域名托管到 Cloudflare

1. 打开 <https://dash.cloudflare.com>，注册/登录。
2. 「添加站点」输入刚买的域名，选 **Free** 计划。
3. Cloudflare 给出两个 NS 地址，例如：
   ```
   ada.ns.cloudflare.com
   bob.ns.cloudflare.com
   ```
4. 回到域名注册商的控制台，把域名的 DNS 服务器（NS）改成这两个地址。
5. 等待生效（通常 10 分钟到几小时）。Cloudflare 站点状态变成 **Active** 后再继续。

## 3. 手动安装并配置 cloudflared

下面是一键脚本内部执行的操作，正常情况下不用手做；脚本失败或想理解细节时看这一节。

> 若复制脚本内容后运行报语法错误，用记事本「另存为」并把编码选为 **UTF-8 带 BOM**。

### 3.1 下载

从 <https://github.com/cloudflare/cloudflared/releases/latest> 下载 Windows 版
`cloudflared-windows-amd64.exe`，改名为 `cloudflared.exe`，放到固定目录，例如：

```
C:\Tools\cloudflared\cloudflared.exe
```

把该目录加入系统 PATH（也可以不加入，后面命令都写完整路径）。下文为简洁用
`cloudflared` 代指它。

### 3.2 登录

以**当前用户**身份在 PowerShell 中运行：

```powershell
cloudflared tunnel login
```

浏览器会弹出授权页，选中你的域名并确认。成功后本机生成
`%USERPROFILE%\.cloudflared\cert.pem`。

> 注意：`tunnel login` 用哪个 Windows 账号执行，后面安装服务、运行时也要一致，
> 否则读不到证书和隧道凭据。

### 3.3 创建隧道

```powershell
cloudflared tunnel create classdash
```

输出里会给出一个 Tunnel ID（UUID），并在
`%USERPROFILE%\.cloudflared\` 下生成 `<Tunnel-ID>.json` 凭据文件。记下这个 ID。

查看已有隧道：

```powershell
cloudflared tunnel list
```

### 3.4 写配置文件

新建 `%USERPROFILE%\.cloudflared\config.yml`，把 `<Tunnel-ID>` 和域名替换成实际值：

```yaml
tunnel: <Tunnel-ID>
credentials-file: C:\Users\你的用户名\.cloudflared\<Tunnel-ID>.json

ingress:
  - hostname: classdash.example.com
    service: http://127.0.0.1:8765
  - service: http_status:404
```

要点：

- `service` 指向看板本机端口 **8765**，用 `127.0.0.1`，不要写 `localhost`。
- 最后一条 `http_status:404` 是兜底规则，必须保留。
- 一个隧道可配多条 `hostname`，但看板只需要这一条。

### 3.5 建 DNS 记录

让 cloudflared 自动创建 CNAME：

```powershell
cloudflared tunnel route dns classdash classdash.example.com
```

也可以手动在 Cloudflare 后台加：

```
类型：CNAME
名称：classdash
目标：<Tunnel-ID>.cfargotunnel.com
代理状态：已代理（橙色云）
```

### 3.6 先手动试跑

安装服务前先手动跑一次，确认通路：

```powershell
cloudflared tunnel run classdash
```

窗口保持不关，用手机浏览器访问：

```
https://classdash.example.com/api/meta
```

返回 JSON（或开了鉴权时返回 401）即隧道正常。测试完按 `Ctrl+C` 停止。

### 3.7 注册为 Windows 服务

```powershell
cloudflared service install
```

服务默认开机自启，名称是 `Cloudflared`。常用命令（管理员 PowerShell）：

```powershell
Get-Service Cloudflared          # 查看状态
Start-Service Cloudflared        # 启动
Restart-Service Cloudflared      # 重启（改过 config.yml 后执行）
Stop-Service Cloudflared         # 停止
cloudflared service uninstall    # 卸载服务
```

服务日志在 `C:\Windows\System32\config\systemprofile\.cloudflared\` 或
`%USERPROFILE%\.cloudflared\` 下；排错时可临时改回手动 `tunnel run` 看前台输出。

## 4. 开启桌面鉴权（公网暴露后必做）

不开鉴权等于把班级通知和附件公开到互联网。

任选一种方式：

**方式 A：桌面设置页**

在桌面看板打开设置 →「远程访问验证」，填写用户名和强密码后启用。

**方式 B：直接改配置文件**

编辑数据目录下的 `config.json`（打包版在
`%APPDATA%\班级桌面看板\config.json`，源码运行在 `data/config.json`），加入：

```json
{
  "auth": {
    "enabled": true,
    "username": "classdash",
    "password": "换成足够长的随机密码"
  }
}
```

已有其它配置项时只合并 `auth` 段，不要覆盖整个文件。改完重启看板。

验证：

```powershell
curl.exe -i https://classdash.example.com/api/meta
```

未带 token 时应返回 401。

## 5. 手表端配置

1. 打开看板 App 的设置（⚙）。
2. 「服务器地址」填完整 HTTPS 地址，带 `https://`：
   ```
   https://classdash.example.com
   ```
3. 保存并测试。若开了鉴权，首次会要求输入用户名和密码。
4. 状态行显示出通知条数即成功；之后按 5 秒轮询自动刷新。

App 的地址规范化逻辑会保留 `https://`，网络请求统一带
`Authorization: Bearer <token>`，因此无需任何代码改动。

## 6. 验证清单

1. `Get-Service Cloudflared` 显示 Running。
2. 手机浏览器访问 `https://classdash.example.com/api/meta`，返回 JSON 或 401。
3. 手表「保存并测试」通过，列表能加载。
4. 开启鉴权后复测：登录、确认收到、置顶、打开附件图片。
5. 拔掉再插回网络，等待十几秒，手表下一轮轮询自动恢复。

## 7. 常见问题

**访问返回 502 / 1033**
隧道没连上本机服务。确认看板已启动、端口是 8765，并且 `config.yml` 的
`service` 指向 `http://127.0.0.1:8765`。改完配置后执行
`Restart-Service Cloudflared`。

**访问返回 530 / DNS 解析失败**
CNAME 或 NS 还没生效。等 DNS 生效，并在 Cloudflare 后台确认记录是「已代理」。

**手表连不上，浏览器能打开**
检查手表地址是否带 `https://`、是否多了结尾空格或 `/`；开了鉴权时确认密码正确。
token 存 SQLite（仅哈希），桌面看板重启后仍然有效；默认 30 天过期。

**Cloudflare 后台提示站点未激活**
NS 修改还没生效，或注册商处还锁着域名。等一会儿再查。

**想换端口**
改看板设置里的端口后，同步改 `config.yml` 的 `service` 端口并重启服务。

## 8. 安全建议

- 必须启用 `auth`，密码用随机长串，不要用生日、姓名、班级号。
- 固件/App 不需要额外开放端口；隧道只暴露 8765 这一条路径。
- 如需更强控制，可在 Cloudflare 加 WAF 规则限制来源国家/IP，或启用
  Zero Trust Access 做 SSO 登录（免费额度够班级用）。
- 不再需要远程访问时，执行 `cloudflared service uninstall` 并停用桌面鉴权即可。
- 登录 token 存 SQLite（仅哈希），重启不掉线；默认 30 天过期。服务端没有 IP 白名单。
