using ClassIsland.Core.Abstractions;
using ClassIsland.Core.Attributes;
using ClassIsland.Core.Extensions.Registry;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Hosting;

namespace ClassIsland.DashboardBridge;

[PluginEntrance]
public class Plugin : PluginBase
{
    public override void Initialize(HostBuilderContext context, IServiceCollection services)
    {
        // 提醒提供方：内置 5 秒状态推送 + 下课时拉取未确认通知；设置显示在「提醒」页。
        services.AddNotificationProvider<DashboardBridgeProvider, DashboardBridgeSettingsControl>();

        // 组件：有未确认通知时在主界面显示铃铛角标。
        services.AddComponent<UnreadBadgeComponent>();
    }
}
