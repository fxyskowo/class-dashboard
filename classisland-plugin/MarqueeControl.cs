using Avalonia;
using Avalonia.Controls;
using Avalonia.Threading;

namespace ClassIsland.DashboardBridge;

/// <summary>
/// 单行横向滚动容器：占满提醒层给的可用宽度。
/// 内容超出时从右侧进入、匀速向左滚动，整段滚完并停留片刻后回调结束提醒；
/// 内容放得下时水平居中显示，停留片刻后同样回调结束提醒。
/// </summary>
internal sealed class MarqueeControl : Control
{
    private const int TickMs = 33;
    private const double DefaultSpeed = 45;            // px/s
    private static readonly TimeSpan DefaultHoldTime = TimeSpan.FromSeconds(2.5);
    private static readonly TimeSpan DefaultFitsHoldTime = TimeSpan.FromSeconds(15);

    private readonly Control _child;
    private readonly DispatcherTimer _timer;
    private readonly Action? _finished;
    private readonly double _stepPerTick;              // 每 tick 位移（px）
    private readonly TimeSpan _holdTime;               // 滚完停留
    private readonly TimeSpan _fitsHoldTime;           // 放得下停留
    private double _offset;
    private double _childWidth;
    private bool _scrollStarted;
    private bool _completed;
    private bool _finishedRaised;
    private DateTime _completedAt;

    public MarqueeControl(
        Control child,
        Action? finished = null,
        double speedPerSecond = DefaultSpeed,
        double holdSeconds = 2.5,
        double fitsHoldSeconds = 15)
    {
        _child = child;
        _finished = finished;
        _stepPerTick = Math.Max(0.1, speedPerSecond) * TickMs / 1000.0;
        _holdTime = holdSeconds > 0 ? TimeSpan.FromSeconds(holdSeconds) : DefaultHoldTime;
        _fitsHoldTime = fitsHoldSeconds > 0 ? TimeSpan.FromSeconds(fitsHoldSeconds) : DefaultFitsHoldTime;
        ClipToBounds = true;
        VisualChildren.Add(child);
        LogicalChildren.Add(child);

        _timer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(TickMs) };
        _timer.Tick += (_, _) => Tick();
        AttachedToVisualTree += (_, _) => _timer.Start();
        DetachedFromVisualTree += (_, _) => _timer.Stop();
    }

    protected override Size MeasureOverride(Size availableSize)
    {
        _child.Measure(new Size(double.PositiveInfinity, availableSize.Height));
        _childWidth = _child.DesiredSize.Width;
        var width = double.IsInfinity(availableSize.Width) ? _childWidth : availableSize.Width;
        return new Size(width, _child.DesiredSize.Height);
    }

    protected override Size ArrangeOverride(Size finalSize)
    {
        var viewport = double.IsInfinity(finalSize.Width) || finalSize.Width <= 0 ? 0 : finalSize.Width;

        // 内容宽或视口宽还没就绪：先原位排列，等下一次真正布局再定位。
        if (_childWidth <= 0 || viewport <= 0)
        {
            _child.Arrange(new Rect(0, 0, _childWidth, finalSize.Height));
            return finalSize;
        }

        var overflow = Math.Max(0, _childWidth - viewport);

        if (overflow <= 1)
        {
            // 放得下：水平居中，不再滚动。
            _offset = (viewport - _childWidth) / 2;
            if (!_completed)
            {
                _completed = true;
                _completedAt = DateTime.UtcNow + _fitsHoldTime;
            }
        }
        else if (!_scrollStarted)
        {
            // 放不下：在真正开始滚动前，每次布局都贴右边缘外，保证从右侧进入。
            _offset = viewport;
        }

        _child.Arrange(new Rect(_offset, 0, _childWidth, finalSize.Height));
        return finalSize;
    }

    private void Tick()
    {
        if (_childWidth <= 0 || Bounds.Width <= 0)
        {
            return;
        }

        if (_completed)
        {
            if (DateTime.UtcNow >= _completedAt)
            {
                Finish();
            }

            return;
        }

        _scrollStarted = true;
        _offset -= _stepPerTick;
        if (_offset <= -_childWidth)
        {
            // 整段内容已完全滚出左边，停一下再结束提醒。
            _offset = -_childWidth;
            _completed = true;
            _completedAt = DateTime.UtcNow + _holdTime;
        }

        InvalidateArrange();
    }

    private void Finish()
    {
        if (_finishedRaised)
        {
            return;
        }

        _finishedRaised = true;
        _timer.Stop();
        _finished?.Invoke();
    }
}
