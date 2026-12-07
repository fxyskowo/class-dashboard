using System.Reflection;
using System.Text.Json;
using Avalonia;
using Avalonia.Controls;
using Avalonia.Layout;
using Avalonia.Media;
using Avalonia.Threading;
using ClassIsland.Core;
using ClassIsland.Core.Abstractions.Services;
using ClassIsland.Core.Abstractions.Services.NotificationProviders;
using ClassIsland.Core.Attributes;
using ClassIsland.Core.Models.Notification;
using ClassIsland.Shared;
using ClassIsland.Shared.Enums;
using ClassIsland.Shared.Models.Profile;

namespace ClassIsland.DashboardBridge;

/// <summary>「测试下课通知」的示例内容类型：短=居中，长/多条=从右滚动。</summary>
public enum BridgeTestKind
{
    Short,
    Long,
    Multiple,
}

/// <summary>
/// ClassIsland 提醒提供方，同时负责与班级桌面看板联动：
///   - 每 5 秒（状态变化立即）POST /api/classisland/state，供看板课堂专注使用；
///   - 「下课时」GET /api/classisland/pull，把上次获取以来的未确认通知用 ClassIsland 原生提醒显示。
/// Host/Port/开关在「提醒」设置页的提供方高级设置里编辑。
/// </summary>
[NotificationProviderInfo(
    BridgeSettings.ProviderGuid,
    "班级看板桥接",
    "\uE7ED",
    "下课时从班级桌面看板拉取未确认通知并在 ClassIsland 中提醒；同时向看板推送课表状态。")]
public sealed class DashboardBridgeProvider : NotificationProviderBase<BridgeSettings>
{
    private readonly Timer _timer;
    private ILessonsService? _lessons;
    private IProfileService? _profile;
    private EventHandler? _onBreaking;
    private EventHandler? _onStateChanged;
    private string? _lastPayload;
    private DateTime _lastSent = DateTime.MinValue;
    private int _pulling;

    /// <summary>当前提供方实例，供设置页的「测试下课通知」按钮调用。</summary>
    public static DashboardBridgeProvider? Current { get; private set; }

    public DashboardBridgeProvider()
    {
        Current = this;
        _timer = new Timer(_ => Tick(), null, Timeout.Infinite, Timeout.Infinite);

        // 提供方在宿主构建时创建，此时 ILessonsService 还没准备好，等应用启动完成再挂事件。
        var app = AppBase.Current;
        if (app is not null)
        {
            app.AppStarted += (_, _) => StartBridge();
        }
    }

    private void StartBridge()
    {
        _lessons ??= IAppHost.TryGetService<ILessonsService>();
        if (_lessons is not null && _onBreaking is null)
        {
            _onBreaking = (_, _) => _ = Task.Run(PullAndNotifyAsync);
            _onStateChanged = (_, _) => Task.Run(Tick);
            _lessons.OnBreakingTime += _onBreaking;
            _lessons.CurrentTimeStateChanged += _onStateChanged;
        }

        _timer.Change(TimeSpan.Zero, TimeSpan.FromSeconds(5));
    }

    /// <summary>优先取 ClassIsland 当前保存的设置实例，避免设置页保存后引用变旧。</summary>
    private BridgeSettings CurrentSettings
    {
        get
        {
            try
            {
                var host = IAppHost.TryGetService<INotificationHostService>();
                var latest = host?.GetNotificationProviderSettings<BridgeSettings>(ProviderGuid);
                if (latest is not null)
                {
                    return latest;
                }
            }
            catch
            {
                // 设置服务不可用时退回构造时注入的实例。
            }

            return Settings ?? new BridgeSettings();
        }
    }

    private void Tick()
    {
        try
        {
            var settings = CurrentSettings;
            _lessons ??= IAppHost.TryGetService<ILessonsService>();
            if (!settings.Enabled || _lessons is null)
            {
                return;
            }

            PushState(settings);
            PollRing(settings);
            PollSwap(settings);
        }
        catch
        {
            // 看板未启动、退出中等情况一律忽略，下一轮继续。
        }
    }

    /// <summary>远程换课/调课：轮询看板指令，互换两节或把某节临时改为指定学科，随后回报结果。</summary>
    private void PollSwap(BridgeSettings settings)
    {
        var cmd = DashboardClient.SwapPending(settings);
        if (cmd is null)
        {
            return;
        }

        var (ok, message) = (false, "换课失败");
        try
        {
            // 课表对象由 UI 线程持有，改动放回 UI 线程执行。
            (ok, message) = Dispatcher.UIThread
                .InvokeAsync(() => cmd.Type == "set_subject"
                    ? ApplySetSubject(cmd.I, cmd.Subject)
                    : ApplySwap(cmd.I, cmd.J))
                .GetAwaiter().GetResult();
        }
        catch (Exception ex)
        {
            message = "换课异常：" + ex.Message;
        }

        DashboardClient.AckSwap(settings, cmd.SwapId, ok, message);
        if (ok)
        {
            PushState(settings);
        }
    }

    private (bool Ok, string Message) ApplySwap(int i, int j)
    {
        var plan = _lessons?.CurrentClassPlan;
        if (plan is null)
        {
            return (false, "当前没有生效的课表");
        }

        var classes = plan.Classes;
        if (i < 0 || j < 0 || i >= classes.Count || j >= classes.Count)
        {
            return (false, $"节次超出范围（共 {classes.Count} 节）");
        }

        if (i == j)
        {
            return (false, "不能与自身互换");
        }

        var tmp = classes[i].SubjectId;
        classes[i].SubjectId = classes[j].SubjectId;
        classes[j].SubjectId = tmp;
        classes[i].IsChangedClass = true;
        classes[j].IsChangedClass = true;
        return (true, $"已互换第 {i + 1} 节与第 {j + 1} 节");
    }

    private (bool Ok, string Message) ApplySetSubject(int i, string subjectName)
    {
        var plan = _lessons?.CurrentClassPlan;
        if (plan is null)
        {
            return (false, "当前没有生效的课表");
        }

        var classes = plan.Classes;
        if (i < 0 || i >= classes.Count)
        {
            return (false, $"节次超出范围（共 {classes.Count} 节）");
        }

        var subjects = (_profile ??= IAppHost.TryGetService<IProfileService>())?.Profile?.Subjects;
        if (subjects is not null)
        {
            foreach (var kv in subjects)
            {
                if (string.Equals(kv.Value?.Name?.Trim(), subjectName.Trim(), StringComparison.OrdinalIgnoreCase))
                {
                    classes[i].SubjectId = kv.Key;
                    classes[i].IsChangedClass = true;
                    return (true, $"已把第 {i + 1} 节临时改为 {kv.Value?.Name}");
                }
            }
        }

        return (false, $"未找到学科「{subjectName}」");
    }

    /// <summary>当天课程列表（供看板远程换课选择）：序号、科目、教师、起止秒。</summary>
    private List<Dictionary<string, object?>> BuildClasses()
    {
        var list = new List<Dictionary<string, object?>>();
        var plan = _lessons?.CurrentClassPlan;
        if (plan is null)
        {
            return list;
        }

        var classItems = plan.TimeLayout?.Layouts?.Where(x => x.TimeType == 0).ToList()
                         ?? new List<TimeLayoutItem>();
        var subjects = (_profile ??= IAppHost.TryGetService<IProfileService>())?.Profile?.Subjects;
        for (var i = 0; i < plan.Classes.Count; i++)
        {
            var info = plan.Classes[i];
            Subject? subject = null;
            if (subjects is not null && subjects.ContainsKey(info.SubjectId))
            {
                subject = subjects[info.SubjectId];
            }

            var item = i < classItems.Count ? classItems[i] : null;
            list.Add(new Dictionary<string, object?>
            {
                ["index"] = i,
                ["subject"] = subject?.Name,
                ["teacher"] = subject?.TeacherName,
                ["start"] = item is null ? null : (int)item.StartTime.TotalSeconds,
                ["end"] = item is null ? null : (int)item.EndTime.TotalSeconds,
            });
        }

        return list;
    }

    /// <summary>完整学科名列表（供看板远程「临时调课」选择，与 ApplySetSubject 匹配的同一份名单）。</summary>
    private List<string> BuildSubjects()
    {
        var subjects = (_profile ??= IAppHost.TryGetService<IProfileService>())?.Profile?.Subjects;
        if (subjects is null)
        {
            return new List<string>();
        }

        return subjects.Values
            .Select(s => s?.Name?.Trim())
            .Where(n => !string.IsNullOrEmpty(n))
            .Distinct()
            .ToList()!;
    }

    /// <summary>「立即通知」响铃：有 pending 就用跑马灯覆盖显示，随后确认消费。</summary>
    private void PollRing(BridgeSettings settings)
    {
        var ring = DashboardClient.Ring(settings);
        if (ring is null)
        {
            return;
        }

        if (ring.Items.Count > 0)
        {
            var items = ring.Items;
            Dispatcher.UIThread.Post(() => ShowPullNotifications(items, "立即提醒"));
        }

        DashboardClient.AckRing(settings, ring.RingId);
    }

    private void PushState(BridgeSettings settings)
    {
        var lessons = _lessons!;
        var item = lessons.CurrentTimeLayoutItem;

        // 没有课表/课表停用时也推一条空闲状态：看板能区分「插件在线但今天没课」。
        var onClass = lessons.IsClassPlanLoaded
                      && lessons.IsClassPlanEnabled
                      && lessons.CurrentState == TimeState.OnClass;
        var subject = onClass ? lessons.CurrentSubject : null;
        item ??= TimeLayoutItem.Empty;
        var subjectName = subject?.Name?.Trim();
        if (string.IsNullOrEmpty(subjectName) || subjectName == Subject.Fallback.Name)
        {
            subject = null; // 未配置科目的上课点不参与专注过滤
        }

        var start = (int)item.StartTime.TotalSeconds;
        var end = (int)item.EndTime.TotalSeconds;

        var payload = new Dictionary<string, object?>
        {
            ["on_class"] = onClass,
            ["time_type"] = item.TimeType,
            ["subject_name"] = subject?.Name,
            ["teacher_name"] = subject?.TeacherName,
            ["time_point_start"] = start,
            ["time_point_end"] = end,
            ["time_point_key"] = start > 0 ? $"{DateTime.Now:yyyy-MM-dd}:{start}" : null,
            ["plan_name"] = lessons.CurrentClassPlan?.Name,
            ["break_name"] = item.BreakName,
            ["classes"] = BuildClasses(),
            ["subjects"] = BuildSubjects(),
        };

        var json = JsonSerializer.Serialize(payload);
        if (json == _lastPayload && (DateTime.UtcNow - _lastSent).TotalSeconds < 30)
        {
            return; // 状态没变，30 秒一次心跳即可
        }

        if (DashboardClient.PushState(settings, json))
        {
            _lastPayload = json;
            _lastSent = DateTime.UtcNow;
        }
    }

    /// <summary>「下课时」向看板申请：返回上次申请之后累积的所有未确认通知。</summary>
    private Task PullAndNotifyAsync()
    {
        if (Interlocked.Exchange(ref _pulling, 1) == 1)
        {
            return Task.CompletedTask;
        }

        try
        {
            var settings = CurrentSettings;
            if (!settings.Enabled)
            {
                return Task.CompletedTask;
            }

            var result = DashboardClient.Pull(settings);
            if (result is null || result.Items.Count == 0)
            {
                return Task.CompletedTask;
            }

            var items = result.Items;
            Dispatcher.UIThread.Post(() => ShowPullNotifications(items, "未读通知"));
        }
        catch
        {
            // 拉取失败不影响下一节课。
        }
        finally
        {
            Interlocked.Exchange(ref _pulling, 0);
        }

        return Task.CompletedTask;
    }

    /// <summary>一次提醒里最多横向排列的未确认通知条数。</summary>
    private const int MaxNotices = 8;

    /// <summary>
    /// 单个原生提醒：所有未确认通知排成一行横向滚动，整体垂直居中。
    /// 每条通知内「类型 · 发出人 · 学科」用强调色，正文用大号字。
    /// 只设置 OverlayContent，避免遮罩层和浮层重复显示同一段文字。
    /// 提醒时长按实际滚动进度结束，保证整段内容都显示过。
    /// </summary>
    private void ShowPullNotifications(IReadOnlyList<PullItem> items, string label)
    {
        try
        {
            var theme = NotificationTheme.Capture();
            var settings = CurrentSettings;
            NotificationRequest? request = null;
            var content = BuildMarquee(
                items.Take(MaxNotices).ToList(),
                theme,
                () => Dispatcher.UIThread.Post(() => request?.Cancel()),
                settings.MarqueeSpeed,
                settings.MarqueeHoldSeconds,
                settings.MarqueeFitsHoldSeconds);
            request = new NotificationRequest
            {
                // 跑马灯之前先单独显示一页来源提示（类似天气预报的「天气预报」页）
                MaskContent = NotificationContent.CreateSimpleTextContent(label, factory: x =>
                {
                    x.Duration = TimeSpan.FromSeconds(4);
                    x.IsSpeechEnabled = false;
                }),
                OverlayContent = new NotificationContent(content)
                {
                    Duration = TimeSpan.FromMinutes(10),
                    IsSpeechEnabled = false,
                },
            };
            ShowNotification(request);
        }
        catch
        {
            // 提醒队列异常时忽略。
        }
    }

    /// <summary>设置页「测试下课通知」：一键用示例数据展示通知样式。</summary>
    public void ShowTestNotification(BridgeTestKind kind)
    {
        var items = kind switch
        {
            BridgeTestKind.Long => new List<PullItem>
            {
                new("1", "作业", "数学", "王老师",
                    "请各位同学注意，明天数学课需要交作业，内容为课本第52页到第55页的练习题，请课代表在明天上课前收齐放到老师办公室，没有交的同学请尽快补交。",
                    new List<string>()),
            },
            BridgeTestKind.Multiple => new List<PullItem>
            {
                new("1", "作业", "数学", "王老师", "明天交数学作业，课本第52页练习题。", new List<string>()),
                new("2", "情况反馈", "语文", "李老师", "今天默写：优秀10人、合格20人、需重默5人，重默名单见群通知。", new List<string>()),
                new("3", "课件笔记", "英语", "张老师", "请预习第三单元单词，明天上课前听写前20个。", new List<string>()),
                new("4", "班级公告", "", "班主任", "本周五下午开班会，请全体同学准时参加。", new List<string>()),
            },
            _ => new List<PullItem>
            {
                new("1", "作业", "数学", "王老师", "明天交数学作业。", new List<string>()),
            },
        };
        Dispatcher.UIThread.Post(() => ShowPullNotifications(items, "未读通知"));
    }

    private static Control BuildMarquee(
        IReadOnlyList<PullItem> items,
        NotificationTheme theme,
        Action finished,
        double speed,
        double holdSeconds,
        double fitsHoldSeconds)
    {
        var row = new StackPanel
        {
            Orientation = Orientation.Horizontal,
            Spacing = 32,
            VerticalAlignment = VerticalAlignment.Center,
        };

        foreach (var item in items)
        {
            var cell = new StackPanel
            {
                Orientation = Orientation.Horizontal,
                Spacing = 8,
                VerticalAlignment = VerticalAlignment.Center,
            };

            var meta = new List<string>(3);
            if (!string.IsNullOrWhiteSpace(item.Category)) meta.Add(item.Category.Trim());
            if (!string.IsNullOrWhiteSpace(item.Sender)) meta.Add(item.Sender.Trim());
            if (!string.IsNullOrWhiteSpace(item.Subject)) meta.Add(item.Subject.Trim());
            if (meta.Count > 0)
            {
                var metaBlock = new TextBlock
                {
                    Text = string.Join(" · ", meta),
                    FontSize = theme.EmphasizedSize,
                    FontWeight = FontWeight.SemiBold,
                    Foreground = theme.AccentBrush,
                    TextWrapping = TextWrapping.NoWrap,
                    VerticalAlignment = VerticalAlignment.Center,
                };
                if (theme.FontFamily is not null)
                {
                    metaBlock.FontFamily = theme.FontFamily;
                }

                cell.Children.Add(metaBlock);
            }

            var bodyBlock = new TextBlock
            {
                Text = BuildBody(item),
                FontSize = theme.LargeSize,
                TextWrapping = TextWrapping.NoWrap,
                VerticalAlignment = VerticalAlignment.Center,
            };
            if (theme.FontFamily is not null)
            {
                bodyBlock.FontFamily = theme.FontFamily;
            }

            cell.Children.Add(bodyBlock);
            row.Children.Add(cell);
        }

        return new MarqueeControl(row, finished, speed, holdSeconds, fitsHoldSeconds)
        {
            VerticalAlignment = VerticalAlignment.Center,
        };
    }

    private static string BuildBody(PullItem item)
    {
        var body = (item.Text ?? "").Replace('\r', ' ').Replace('\n', ' ');
        while (body.Contains("  ", StringComparison.Ordinal))
        {
            body = body.Replace("  ", " ", StringComparison.Ordinal);
        }

        body = body.Trim();
        if (body.Length > 80)
        {
            body = body[..80] + "…";
        }

        if (item.Attachments.Count > 0)
        {
            body += "（附件：" + string.Join("、", item.Attachments) + "）";
        }

        return body.Length == 0 ? "（无文字内容）" : body;
    }

    /// <summary>
    /// 从 ClassIsland 当前设置读取字号与强调色（首次读取后缓存反射信息）。
    /// 拿不到设置时回退到插件内的默认值。
    /// </summary>
    private sealed class NotificationTheme
    {
        private static Type? _settingsServiceType;
        private static PropertyInfo? _settingsProperty;

        public double LargeSize { get; private init; } = 20;
        public double EmphasizedSize { get; private init; } = 18;
        public IBrush AccentBrush { get; private init; } = new SolidColorBrush(Color.Parse("#1976D2"));
        public FontFamily? FontFamily { get; private init; }

        public static NotificationTheme Capture()
        {
            try
            {
                var settings = ResolveSettings();
                if (settings is null)
                {
                    return new NotificationTheme();
                }

                var type = settings.GetType();
                var large = ReadDouble(type, settings, "MainWindowLargeFontSize", 20);
                var emphasized = ReadDouble(type, settings, "MainWindowEmphasizedFontSize", Math.Max(18, large - 2));

                var primary = type.GetProperty("PrimaryColor")?.GetValue(settings);
                var brush = new SolidColorBrush(ResolveAccentColor(primary is Color color ? color : null));

                var fontName = type.GetProperty("MainWindowFont")?.GetValue(settings) as string;

                return new NotificationTheme
                {
                    LargeSize = large,
                    EmphasizedSize = emphasized,
                    AccentBrush = brush,
                    FontFamily = string.IsNullOrWhiteSpace(fontName) ? null : new FontFamily(fontName),
                };
            }
            catch
            {
                return new NotificationTheme();
            }
        }

        private static double ReadDouble(Type type, object settings, string name, double fallback)
        {
            var value = type.GetProperty(name)?.GetValue(settings);
            return value is double d && d > 0 ? d : fallback;
        }

        /// <summary>优先生效主题资源里的强调色，其次设置里的自选主色，最后插件默认蓝。</summary>
        private static Color ResolveAccentColor(Color? primary)
        {
            foreach (var key in new object[] { "SystemAccentColor", "SystemAccentColorPrimary", "AccentColor" })
            {
                if (Application.Current?.TryFindResource(key, out var resource) == true
                    && resource is Color color
                    && color.A > 0)
                {
                    return color;
                }
            }

            if (primary is { A: > 0 } chosen)
            {
                return chosen;
            }

            return Color.Parse("#1976D2");
        }

        private static object? ResolveSettings()
        {
            _settingsServiceType ??= AppDomain.CurrentDomain.GetAssemblies()
                .Select(assembly => assembly.GetType("ClassIsland.Services.SettingsService", throwOnError: false))
                .FirstOrDefault(t => t is not null);
            if (_settingsServiceType is null)
            {
                return null;
            }

            _settingsProperty ??= _settingsServiceType.GetProperty("Settings");
            var tryGet = typeof(IAppHost).GetMethod("TryGetService", BindingFlags.Public | BindingFlags.Static);
            var service = tryGet?.MakeGenericMethod(_settingsServiceType).Invoke(null, null);
            return service is null ? null : _settingsProperty?.GetValue(service);
        }
    }
}
