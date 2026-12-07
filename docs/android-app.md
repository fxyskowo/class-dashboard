# 班级看板安卓 App —— 实现说明

面向 **Android 8.0（API 26）、410 × 512 分辨率手表** 的远程操作 App。
代码在 `android/`，当前为单 Activity + 若干弹窗，已可编译、安装、连接桌面看板使用。

---

## 1. 目标与约束

| 项 | 实现 |
| --- | --- |
| 系统 | minSdk 26，**targetSdk 26**（与用户手表的 Android 8 一致，避免新系统的运行时权限/后台限制） |
| 屏幕 | 按 410 × 512 竖屏全屏设计；Activity 锁定竖屏 |
| 交互 | 触摸；主要按钮高度 ≥ 40dp，弹窗操作区随内容滚动 |
| 实现方式 | **纯原生，不用 WebView、不用 AndroidX/Compose**；布局用 `LinearLayout` + `ScrollView`，卡片动态 inflate |
| 网络 | 与桌面看板同一局域网；桌面服务监听 `0.0.0.0:8765` |
| 地址 | Base URL 可在设置中修改，默认 `http://10.0.2.2:8765`（模拟器访问宿主机用） |
| 鉴权 | 支持桌面端「远程访问验证」：Bearer token 存 SharedPreferences；401 时提示登录 |
| HTTP | 明文 HTTP，`android:usesCleartextTraffic="true"` |

---

## 2. 技术选型

- **语言**：Kotlin（AGP 9 内置 Kotlin 支持，工程内不单独应用 Kotlin Android 插件）
- **界面**：原生 View；列表是 `ScrollView` 内的 `LinearLayout`，每 5 秒重新渲染卡片
- **网络**：OkHttp 4.12，异步 `enqueue`，回调切主线程；无协程
- **JSON**：`org.json`（`JSONObject` / `JSONArray`），无 Moshi/Gson
- **存储**：`SharedPreferences("classdash")` 存服务器地址、token、AI 会话 ID、用户名、DeepSeek Key
- **依赖**：仅 `com.squareup.okhttp3:okhttp:4.12.0`，APK 约 1.5 MB

> `org.json` 的 `optString` 遇到 JSON `null` 会返回字符串 `"null"`。`MainActivity` 统一用扩展函数 `JSONObject.text(key)` 处理，空值归一为空串。

---

## 3. 界面结构

单 Activity（`MainActivity`），其余均为 Dialog：

### 3.1 通知列表（主界面）

```
┌────────────────────────────┐
│ 班级看板           ↻   ⚙   │  顶栏：刷新、设置
├────────────────────────────┤
│ 192.168.1.20:8765 · 5 条 · 3 未确认 · 15:42 │  状态行（单行省略）
├────────────────────────────┤
│ ● 数学 · 作业          10:23 │
│   完成练习册 P32            │  摘要最多 6 行
│   [📌置顶][已修改][AI合并][含2份][📎1]  详情› │
├────────────────────────────┤
│ ● 语文 · 喊人通知      09:41 │
│   课代表来办公室             │
├────────────────────────────┤
│        （上下滑动列表）      │
├────────────────────────────┤
│ [＋添加] [AI 指令] [已清除] │  底栏
└────────────────────────────┘
```

- 未读卡片红色描边、置顶卡片更亮；未读卡片左上角有红点。
- 5 秒轮询（`onResume` 启动、`onPause` 停止）。响应体未变化时不重建列表，保留滚动位置。
- 已确认 / 已清除状态在卡片和详情里都有标记。
- 「已清除」切换为查看已清除列表，按钮文字变为「返回」。

### 3.2 通知详情弹窗

点击卡片打开。先显示摘要、原文、附件名与 AI 摘要，操作按钮在**内容下方、随滚动出现**（早期版本按钮占满高度导致正文被挤没，已修）。

操作（按状态显示）：

| 按钮 | 行为 |
| --- | --- |
| 收到 | `PATCH read_state=confirmed` |
| 收到并回复 | 仅 QQ 来源；`confirmed` + `auto_reply=true` |
| 标为未读 | `read_state=unread` |
| 置顶 / 取消置顶 | `PATCH pinned` |
| 编辑 | 打开编辑弹窗 |
| 主屏原文 | `POST /api/ui/show-original`，等效按桌面上的「显示原文」 |
| 单开窗口 | `POST /api/notices/{id}/popup`，在桌面主屏打开独立窗口 |
| 合并到… | 选择目标通知，`POST /api/notices/{src}/merge-into/{tgt}` |
| 清除 / 恢复 | `read_state=cleared` / `unread` |
| 拆分组 | `merged_group` 为真时显示，`POST /api/notices/{id}/split-group` |
| 撤销合并 | `merge_count > 0` 时显示，`POST /api/notices/{id}/unmerge` |

### 3.3 添加 / 编辑通知

字段：摘要（编辑时）、原文（多行，必填）、分类（下拉）、学科（下拉）。
添加走 `POST /api/notices`，新通知为 `unread`，需在任一端确认收到。
编辑走 `PATCH /api/notices/{id}`。请求进行中禁用提交按钮，避免重复提交。

### 3.4 AI 指令

一个多行输入框 + 「🎤 语音」「执行」「新对话」按钮，下方显示回复和动作列表。
直接调用 `POST /api/ai/command`（不经过公共 `request()`），错误显示在本弹窗里。
`session_id` 存入 SharedPreferences，下一轮自动接续上下文；「新对话」清空。
「🎤 语音」首次点击申请麦克风权限；再次点击停止并上传 WAV，识别文字追加到输入框，可修改后点「执行」。
设置里填了 DeepSeek Key 时手表本地直连 `https://api.deepseek.com/v1/tools/asr`；留空则上传到桌面端 `POST /api/ai/asr` 转发。

示例：`把数学作业置顶`、`确认收到第三条`、`把数学那条显示原文`。
上一条语义不清、模型反问时，直接接着回答即可；服务端同会话保留最近 6 轮。

### 3.5 设置

- 服务器地址输入（如 `192.168.1.20:8765`，可省略 `http://`）
- 「保存并测试」：`GET /api/meta` 验证连通性
- DeepSeek Key：保存后语音识别在手表本地直连；留空走桌面端转发
- 「清空 AI 对话」
- 登录区：`GET /api/auth/status` 判断桌面端是否开启验证；开启时填写用户名密码登录，或退出登录
- 401 时弹出登录框；取消后本轮不再反复弹，避免每 5 秒打断操作

---

## 4. API 契约

Base URL：`http://<桌面IP>:8765`，`Content-Type: application/json`。
鉴权开启时带 `Authorization: Bearer <token>`。

### 4.1 通用

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/meta` | 类别、颜色、主题（App 用于连通性测试和分类下拉） |
| GET | `/api/subjects` | 学科列表 |

### 4.2 鉴权

| 方法 | 路径 | Body | 返回 |
| --- | --- | --- | --- |
| GET | `/api/auth/status` | — | `{"enabled":bool,"authenticated":bool}` |
| POST | `/api/auth/login` | `{"username","password"}` | `{"ok":true,"token":"..."}`；失败 401 |
| POST | `/api/auth/logout` | — | `{"ok":true}` |

### 4.3 通知

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/notices` | 未清除通知（置顶在前） |
| GET | `/api/notices?state=cleared` | 已清除通知 |
| GET | `/api/notices/{id}` | 单条详情 |
| POST | `/api/notices` | 新建：`{"text":"原文","category"?,"subject_id"?}` |
| PATCH | `/api/notices/{id}` | 修改字段 |
| POST | `/api/notices/{src}/merge-into/{tgt}` | src 并入 tgt |
| POST | `/api/notices/{id}/unmerge` | 撤销最近一次手动合并 |
| POST | `/api/notices/{id}/split-group` | 拆分 AI 合并组（需桌面端已配 DeepSeek Key） |
| POST | `/api/notices/{id}/popup` | 桌面主屏打开独立窗口；无 GUI 时返回 `{"mode":"inline"}` |

`PATCH` 可提交字段（只传要改的）：

```json
{
  "read_state": "unread|confirmed|cleared",
  "category": "作业|情况反馈|课件笔记|喊人通知|班级公告|智慧校园通知|其他",
  "subject_id": 2,
  "summary": "摘要",
  "original_text": "原文",
  "priority": "高|中|低",
  "pinned": true,
  "auto_reply": true,
  "sort_order": -1700000000.0
}
```

`auto_reply: true` 附带把 QQ 发送者回复「收到」；`confirmed` 会触发合并组拆分等桌面端规则。

### 4.4 附件

App 目前只在详情中**展示附件文件名和 AI 摘要**，不提供下载/预览。
下载接口保留在服务端：`GET /api/attachments/{id}/file`（需鉴权头）。

### 4.5 远程操作主屏

| 方法 | 路径 | Body | 返回 |
| --- | --- | --- | --- |
| POST | `/api/ui/show-original` | `{"notice_id":12,"show":null}` | `{"ok":true,"event":{...}}` |

`show: null` 表示由桌面端切换，等同按一次电脑上的「显示原文」。事件由桌面端消费，App 不需要处理。

### 4.6 AI 指令

| 方法 | 路径 | Body | 返回 |
| --- | --- | --- | --- |
| POST | `/api/ai/command` | `{"text":"...","session_id":"<可选>"}` | `{"ok":bool,"reply":"...","actions":["..."],"session_id":"..."}` |
| POST | `/api/ai/asr` | `multipart/form-data`，字段 `file` | `{"ok":true,"text":"...","duration_ms":1234}` |

- ASR 支持 16-bit PCM WAV / Ogg Opus，≤120 秒、≤8 MiB；手表录音为 16 kHz 单声道 WAV。
- 设置里填 Key 后手表直连 DeepSeek ASR，不再需要桌面端；未填时走 `/api/ai/asr` 转发。Key 以明文存在手表 SharedPreferences。
- 新建通知的 `text` 原样转发，不概括；桌面端生成摘要，新通知为 `unread`。
- 追加内容走 `append_text`，原样追加后再由桌面端重新概括。
- 静默修改（`silent: true`）不显示「已修改」。
- 无 Key 时返回 `ok:false` 与提示文本，App 直接显示。

---

## 5. 关键行为

1. **轮询**：5 秒；失败时状态行变红显示错误，不清空已有列表。
2. **空值**：统一 `JSONObject.text()`，避免界面出现字符串 `null`。
3. **长文本**：摘要卡片最多 6 行；详情弹窗整体可滚动，原文不被按钮挤掉。
4. **401**：状态行提示需要登录并弹登录框；**所有请求（包括 401）都会回调**，保证 loading 和按钮状态复位。
5. **超时**：连接 8 秒、写入 30 秒、读取 120 秒（AI 指令较慢）。
6. **错误显示**：优先显示 HTTP 错误体里的 `detail`，否则显示 `HTTP <code>`。

---

## 6. 工程结构

```
android/
  settings.gradle.kts
  build.gradle.kts              # AGP 9.4.1
  gradle.properties             # overridePathCheck=true（路径含中文）
  gradle/wrapper/...            # Gradle 9.8.2，腾讯镜像
  local.properties              # sdk.dir
  app/
    build.gradle.kts            # compileSdk 37 / minSdk 26 / targetSdk 26 / Java 17
    src/main/
      AndroidManifest.xml
      java/com/classdash/
        Api.kt                  # OkHttp 封装、SharedPreferences、Bearer 头、录音上传
        WavRecorder.kt          # AudioRecord 16 kHz 单声道录音，输出 WAV
        MainActivity.kt         # 列表 + 详情 + 添加/编辑 + AI + 设置 + 登录
      res/layout/
        activity_main.xml
        item_notice.xml
        dialog_detail.xml       # 内容 + 操作按钮同一 ScrollView
        dialog_add.xml
        dialog_edit.xml
        dialog_ai.xml
        dialog_settings.xml
        spinner_item.xml
        spinner_dropdown.xml
      res/drawable/             # 卡片、按钮、面板、未读点、图标
      res/values/               # colors / strings / themes
```

`AndroidManifest.xml` 关键项：

```xml
<uses-permission android:name="android.permission.INTERNET" />
<uses-permission android:name="android.permission.RECORD_AUDIO" />
<application
    android:usesCleartextTraffic="true"
    android:theme="@style/AppTheme">
    <activity
        android:name=".MainActivity"
        android:screenOrientation="portrait"
        android:windowSoftInputMode="adjustResize"
        android:exported="true" />
</application>
```

---

## 7. 构建

环境：JDK 17 + Android SDK（platform 37、build-tools、platform-tools）。

```bash
cd android
./gradlew assembleDebug
# Windows cmd: gradlew.bat assembleDebug
# 产物：android/app/build/outputs/apk/debug/app-debug.apk
```

首次构建需联网下载 Gradle 与依赖。wrapper 已改成腾讯镜像（GitHub 直连不通时仍可构建）。
项目路径含中文时，`gradle.properties` 里的 `android.overridePathCheck=true` 必须保留，否则 AGP 9 会直接报错。

---

## 8. 安装到手表

手表未开启开发者选项 / adb，可用任一种方式安装：

1. **文件方式**：把 `app-debug.apk` 复制到手表（蓝牙传输、文件管理器、网盘等），在手表上点开安装。需要在系统设置中允许该来源安装未知应用。
2. **有 adb 时**：`adb install -r app-debug.apk`。

安装后首次启动进入右上角 ⚙：

- 服务器地址改成电脑的**局域网 IP + 端口**，例如 `http://192.168.1.20:8765`。
  **默认的 `10.0.2.2` 只对模拟器有效，真机必须改。**
- 点「保存并测试」，状态行出现条数即连接成功。
- 若桌面端开启了远程访问验证，在设置里登录。

排障：确认手表与电脑同一网络、电脑防火墙放行 TCP 8765、桌面看板正在运行。

> 注：targetSdk 为 26，在 Android 11+ 的新设备/模拟器上首次安装会弹「此应用是为旧版 Android 构建」的兼容提示，忽略即可；Android 8 手表不会出现。

---

## 9. 已在模拟器验证

测试环境：Android Studio 手表 AVD（410 × 512，API 37 x86_64），服务端为隔离测试实例（端口 8766，独立数据目录 D:/classdash_android_test），未触碰正式看板数据。

- [x] 列表加载、5 秒轮询、状态行计数（条数 / 未确认 / 时间）
- [x] 详情：摘要、原文、分类、来源、时间、附件名
- [x] 收到、标为未读、置顶 / 取消置顶、清除 / 恢复
- [x] 编辑摘要与原文；添加通知（新通知为未读，需确认）
- [x] 主屏原文：桌面端收到 `show_original` 事件
- [x] 单开窗口：桌面端收到 popup 指令（无 GUI 时回退 toast）
- [x] 手动合并、撤销合并、拆分组
- [x] AI 指令：执行置顶；追问「取消置顶它」能接续上文
- [x] 鉴权：开启后登录、退出、重新登录；401 提示与恢复
- [x] APK 打包成功
- [ ] 语音输入：模拟器有虚拟麦克风，可录 WAV 上传；但实际识别效果需真机验证（模拟器音频输入常为空）

尚未在真机（具体手表型号）验证；UI 按 410 × 512 设计，若手表为圆形屏或不同分辨率，布局会按系统裁剪/缩放，需要实机看效果。
