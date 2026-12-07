using Avalonia;
using Avalonia.Controls;
using Avalonia.Layout;
using ClassIsland.Core.Abstractions.Controls;

namespace ClassIsland.DashboardBridge;

/// <summary>「提醒」设置页里的班级看板桥接高级设置：开关、看板地址与端口。</summary>
public sealed class DashboardBridgeSettingsControl : NotificationProviderControlBase<BridgeSettings>
{
    private readonly CheckBox _enabled = new() { Content = "启用班级看板联动（状态推送 + 下课拉取提醒）" };
    private readonly TextBox _host = new() { Width = 220 };
    private readonly NumericUpDown _port = new() { Minimum = 1, Maximum = 65535, Increment = 1, Width = 140 };
    private readonly Button _testShort = new() { Content = "短通知" };
    private readonly Button _testLong = new() { Content = "长通知·滚动" };
    private readonly Button _testMultiple = new() { Content = "多条·滚动" };
    private readonly NumericUpDown _marqueeSpeed = new()
    {
        Minimum = 5, Maximum = 300, Increment = 5, FormatString = "0", Width = 100,
    };
    private readonly NumericUpDown _holdSeconds = new()
    {
        Minimum = 0.5m, Maximum = 30, Increment = 0.5m, FormatString = "0.0", Width = 100,
    };
    private readonly NumericUpDown _fitsHoldSeconds = new()
    {
        Minimum = 1, Maximum = 120, Increment = 1, FormatString = "0", Width = 100,
    };
    private bool _loading;

    public DashboardBridgeSettingsControl()
    {
        _port.FormatString = "0";

        var panel = new StackPanel
        {
            Spacing = 8,
            Children =
            {
                _enabled,
                new StackPanel
                {
                    Orientation = Orientation.Horizontal,
                    Spacing = 8,
                    Children =
                    {
                        new TextBlock { Text = "看板地址", VerticalAlignment = VerticalAlignment.Center },
                        _host,
                        new TextBlock { Text = "端口", VerticalAlignment = VerticalAlignment.Center },
                        _port,
                    },
                },
                new TextBlock
                {
                    Text = "留空地址则使用 127.0.0.1。看板需在本机运行；修改后立即生效。",
                    FontSize = 12,
                    Opacity = 0.7,
                    TextWrapping = Avalonia.Media.TextWrapping.Wrap,
                },
                new TextBlock
                {
                    Text = "下课通知滚动",
                    FontSize = 12,
                    Opacity = 0.7,
                },
                new StackPanel
                {
                    Orientation = Orientation.Horizontal,
                    Spacing = 8,
                    Children =
                    {
                        new TextBlock { Text = "流速(px/s)", VerticalAlignment = VerticalAlignment.Center },
                        _marqueeSpeed,
                        new TextBlock { Text = "滚完停留(秒)", VerticalAlignment = VerticalAlignment.Center },
                        _holdSeconds,
                        new TextBlock { Text = "放得下停留(秒)", VerticalAlignment = VerticalAlignment.Center },
                        _fitsHoldSeconds,
                    },
                },
                new TextBlock
                {
                    Text = "测试下课通知（短=居中，长/多条=从右滚动）",
                    FontSize = 12,
                    Opacity = 0.7,
                    TextWrapping = Avalonia.Media.TextWrapping.Wrap,
                },
                new StackPanel
                {
                    Orientation = Orientation.Horizontal,
                    Spacing = 8,
                    Children = { _testShort, _testLong, _testMultiple },
                },
            },
        };

        Content = panel;

        _enabled.IsCheckedChanged += (_, _) => Write(s => s.Enabled = _enabled.IsChecked == true);
        _testShort.Click += (_, _) => DashboardBridgeProvider.Current?.ShowTestNotification(BridgeTestKind.Short);
        _testLong.Click += (_, _) => DashboardBridgeProvider.Current?.ShowTestNotification(BridgeTestKind.Long);
        _testMultiple.Click += (_, _) => DashboardBridgeProvider.Current?.ShowTestNotification(BridgeTestKind.Multiple);
        _host.TextChanged += (_, _) => Write(s =>
        {
            var host = _host.Text?.Trim();
            s.Host = string.IsNullOrWhiteSpace(host) ? "127.0.0.1" : host!;
        });
        _port.ValueChanged += (_, e) => Write(s =>
        {
            if (e.NewValue is { } v && v >= 1 && v <= 65535)
            {
                s.Port = (int)v;
            }
        });
        _marqueeSpeed.ValueChanged += (_, e) => Write(s =>
        {
            if (e.NewValue is { } v && v >= 5)
            {
                s.MarqueeSpeed = (double)v;
            }
        });
        _holdSeconds.ValueChanged += (_, e) => Write(s =>
        {
            if (e.NewValue is { } v && v > 0)
            {
                s.MarqueeHoldSeconds = (double)v;
            }
        });
        _fitsHoldSeconds.ValueChanged += (_, e) => Write(s =>
        {
            if (e.NewValue is { } v && v >= 1)
            {
                s.MarqueeFitsHoldSeconds = (double)v;
            }
        });

        AttachedToVisualTree += (_, _) => Load();
    }

    private void Load()
    {
        var settings = Settings ?? new BridgeSettings();
        _loading = true;
        try
        {
            _enabled.IsChecked = settings.Enabled;
            _host.Text = settings.Host;
            _port.Value = settings.Port;
            _marqueeSpeed.Value = (decimal)Math.Clamp(settings.MarqueeSpeed, 5, 300);
            _holdSeconds.Value = (decimal)Math.Clamp(settings.MarqueeHoldSeconds, 0.5, 30);
            _fitsHoldSeconds.Value = (decimal)Math.Clamp(settings.MarqueeFitsHoldSeconds, 1, 120);
        }
        finally
        {
            _loading = false;
        }
    }

    private void Write(Action<BridgeSettings> apply)
    {
        if (_loading)
        {
            return;
        }

        var settings = Settings;
        if (settings is null)
        {
            return;
        }

        apply(settings);
    }
}
