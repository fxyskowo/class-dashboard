using Avalonia;
using Avalonia.Controls;
using Avalonia.Layout;
using Avalonia.Media;
using Avalonia.Threading;
using ClassIsland.Core.Abstractions.Controls;
using ClassIsland.Core.Abstractions.Services;
using ClassIsland.Core.Attributes;
using ClassIsland.Shared;

namespace ClassIsland.DashboardBridge;

/// <summary>
/// 未确认通知角标：看板里有未确认通知时，在 ClassIsland 主界面显示铃铛图标和数量。
/// 轮询 /api/classisland/unread，只读计数，不推进插件的拉取游标。
/// </summary>
[ComponentInfo(
    "b6e2f0d1-3c4a-4f7b-8d92-1e5a6c8b9d02",
    "看板未读",
    "\uE7ED",
    "班级桌面看板有未确认通知时显示图标和数量。")]
public sealed class UnreadBadgeComponent : ComponentBase
{
    private readonly TextBlock _icon = new()
    {
        Text = "\uD83D\uDD14",
        FontFamily = new FontFamily("Segoe UI Emoji"), // Windows \u81EA\u5E26\u5F69\u8272 emoji \u5B57\u4F53
        FontSize = 18,
        VerticalAlignment = VerticalAlignment.Center,
    };

    private readonly TextBlock _count = new()
    {
        FontSize = 14,
        FontWeight = FontWeight.SemiBold,
        Foreground = new SolidColorBrush(Color.Parse("#E53935")),
        VerticalAlignment = VerticalAlignment.Center,
        Margin = new Thickness(4, 0, 0, 0),
    };

    private readonly StackPanel _panel;
    private readonly Timer _timer;
    private readonly object _gate = new();
    private bool _polling;

    public UnreadBadgeComponent()
    {
        _panel = new StackPanel
        {
            Orientation = Orientation.Horizontal,
            VerticalAlignment = VerticalAlignment.Center,
            IsVisible = false,
            Children = { _icon, _count },
        };

        Content = _panel;

        _timer = new Timer(_ => Poll(), null, Timeout.Infinite, Timeout.Infinite);
        AttachedToVisualTree += (_, _) => _timer.Change(TimeSpan.Zero, TimeSpan.FromSeconds(5));
        DetachedFromVisualTree += (_, _) => _timer.Change(Timeout.Infinite, Timeout.Infinite);
    }

    private static BridgeSettings? CurrentSettings()
    {
        try
        {
            var host = IAppHost.TryGetService<INotificationHostService>();
            return host?.GetNotificationProviderSettings<BridgeSettings>(Guid.Parse(BridgeSettings.ProviderGuid));
        }
        catch
        {
            return null;
        }
    }

    private void Poll()
    {
        lock (_gate)
        {
            if (_polling)
            {
                return;
            }

            _polling = true;
        }

        try
        {
            var settings = CurrentSettings();
            if (settings is null || !settings.Enabled)
            {
                Apply(0, false);
                return;
            }

            var result = DashboardClient.Unread(settings);
            if (result is null)
            {
                return; // 看板暂时不可达时保留上次显示
            }

            Apply(result.Count, result.HasUnread);
        }
        finally
        {
            lock (_gate)
            {
                _polling = false;
            }
        }
    }

    private void Apply(int count, bool hasUnread)
    {
        Dispatcher.UIThread.Post(() =>
        {
            var show = hasUnread && count > 0;
            _panel.IsVisible = show;
            _count.Text = count > 99 ? "99+" : count.ToString();
            _count.IsVisible = show;
        });
    }
}
