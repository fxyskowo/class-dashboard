using System;
using System.Text.Json.Serialization;

namespace ClassIsland.DashboardBridge;

/// <summary>
/// 插件配置，保存在 ClassIsland 提醒提供方设置里（提醒 → 班级看板桥接 → 高级设置）。
/// 状态推送与未读角标共用同一份配置。
/// </summary>
public sealed class BridgeSettings
{
    /// <summary>提醒提供方 GUID，与 <c>[NotificationProviderInfo]</c> 保持一致。</summary>
    public const string ProviderGuid = "7f3c1a9e-5d2b-4c8a-9e61-2b4d7c0a5f31";

    public bool Enabled { get; set; } = true;

    public string Host { get; set; } = "127.0.0.1";

    public int Port { get; set; } = 8765;

    /// <summary>下课通知滚动流速：像素/秒。默认约 45 px/s。</summary>
    public double MarqueeSpeed { get; set; } = 45;

    /// <summary>下课通知滚完后的停留时间（秒），到点提醒消失。</summary>
    public double MarqueeHoldSeconds { get; set; } = 2.5;

    /// <summary>内容放得下（不滚动）时的停留时间（秒），到点提醒消失。</summary>
    public double MarqueeFitsHoldSeconds { get; set; } = 15;

    [JsonIgnore]
    public string BaseUrl => $"http://{Host}:{Port}";
}
