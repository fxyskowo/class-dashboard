using System.Net.Http;
using System.Text;
using System.Text.Json;

namespace ClassIsland.DashboardBridge;

/// <summary>看板 HTTP 客户端：状态推送、提醒拉取、未读计数。</summary>
internal static class DashboardClient
{
    private static readonly HttpClient Http = new() { Timeout = TimeSpan.FromSeconds(3) };

    public static bool PushState(BridgeSettings settings, string json)
    {
        return Post(settings, "/api/classisland/state", json);
    }

    public static PullResult? Pull(BridgeSettings settings)
    {
        var text = Get(settings, "/api/classisland/pull");
        if (text is null)
        {
            return null;
        }

        try
        {
            using var doc = JsonDocument.Parse(text);
            var root = doc.RootElement;
            if (!root.TryGetProperty("items", out var items) || items.ValueKind != JsonValueKind.Array)
            {
                return new PullResult(new List<PullItem>());
            }

            var list = new List<PullItem>(items.GetArrayLength());
            foreach (var item in items.EnumerateArray())
            {
                var attachments = new List<string>();
                if (item.TryGetProperty("attachments", out var atts) && atts.ValueKind == JsonValueKind.Array)
                {
                    foreach (var a in atts.EnumerateArray())
                    {
                        var name = a.GetString();
                        if (!string.IsNullOrWhiteSpace(name))
                        {
                            attachments.Add(name!);
                        }
                    }
                }

                list.Add(new PullItem(
                    item.TryGetProperty("id", out var id) ? id.ToString() : "",
                    GetString(item, "category"),
                    GetString(item, "subject"),
                    GetString(item, "sender"),
                    GetString(item, "text"),
                    attachments));
            }

            return new PullResult(list);
        }
        catch
        {
            return null;
        }
    }

    public static UnreadResult? Unread(BridgeSettings settings)
    {
        var text = Get(settings, "/api/classisland/unread");
        if (text is null)
        {
            return null;
        }

        try
        {
            using var doc = JsonDocument.Parse(text);
            var root = doc.RootElement;
            var count = root.TryGetProperty("unread_count", out var c) && c.TryGetInt32(out var n) ? n : 0;
            var has = root.TryGetProperty("has_unread", out var h) && h.ValueKind == JsonValueKind.True;
            return new UnreadResult(count, has);
        }
        catch
        {
            return null;
        }
    }

    /// <summary>轮询「立即通知」响铃请求：有 pending 时返回条目与 ring_id。</summary>
    public static RingResult? Ring(BridgeSettings settings)
    {
        var text = Get(settings, "/api/classisland/ring");
        if (text is null)
        {
            return null;
        }

        try
        {
            using var doc = JsonDocument.Parse(text);
            var root = doc.RootElement;
            var pending = root.TryGetProperty("has_ring", out var p) && p.ValueKind == JsonValueKind.True;
            var ringId = GetString(root, "ring_id");
            if (!pending || string.IsNullOrEmpty(ringId))
            {
                return null;
            }

            var list = new List<PullItem>();
            if (root.TryGetProperty("items", out var items) && items.ValueKind == JsonValueKind.Array)
            {
                foreach (var item in items.EnumerateArray())
                {
                    var attachments = new List<string>();
                    if (item.TryGetProperty("attachments", out var atts) && atts.ValueKind == JsonValueKind.Array)
                    {
                        foreach (var a in atts.EnumerateArray())
                        {
                            var name = a.GetString();
                            if (!string.IsNullOrWhiteSpace(name))
                            {
                                attachments.Add(name!);
                            }
                        }
                    }

                    list.Add(new PullItem(
                        item.TryGetProperty("id", out var id) ? id.ToString() : "",
                        GetString(item, "category"),
                        GetString(item, "subject"),
                        GetString(item, "sender"),
                        GetString(item, "text"),
                        attachments));
                }
            }

            return new RingResult(ringId, list);
        }
        catch
        {
            return null;
        }
    }

    /// <summary>确认已展示响铃通知。</summary>
    public static bool AckRing(BridgeSettings settings, string ringId)
    {
        var json = JsonSerializer.Serialize(new Dictionary<string, object?> { ["ring_id"] = ringId });
        return Post(settings, "/api/classisland/ring/ack", json);
    }

    /// <summary>轮询远程换课/调课指令：有 pending 时返回要执行的指令（互换两节或临时改学科）。</summary>
    public static SwapResult? SwapPending(BridgeSettings settings)
    {
        var text = Get(settings, "/api/classisland/swap/pending");
        if (text is null)
        {
            return null;
        }

        try
        {
            using var doc = JsonDocument.Parse(text);
            var root = doc.RootElement;
            if (!root.TryGetProperty("has_swap", out var h) || h.ValueKind != JsonValueKind.True)
            {
                return null;
            }

            var swapId = GetString(root, "swap_id");
            var type = GetString(root, "type");
            var i = root.TryGetProperty("i", out var a) && a.TryGetInt32(out var iv) ? iv : -1;
            if (i < 0 || string.IsNullOrEmpty(swapId))
            {
                return null;
            }

            if (type == "set_subject")
            {
                var subject = GetString(root, "subject");
                return string.IsNullOrEmpty(subject) ? null : new SwapResult(swapId, type, i, -1, subject);
            }

            var j = root.TryGetProperty("j", out var b) && b.TryGetInt32(out var jv) ? jv : -1;
            return j < 0 ? null : new SwapResult(swapId, type, i, j, "");
        }
        catch
        {
            return null;
        }
    }

    /// <summary>回报换课执行结果。</summary>
    public static bool AckSwap(BridgeSettings settings, string swapId, bool ok, string message)
    {
        var json = JsonSerializer.Serialize(new Dictionary<string, object?>
        {
            ["swap_id"] = swapId,
            ["ok"] = ok,
            ["message"] = message,
        });
        return Post(settings, "/api/classisland/swap/ack", json);
    }

    private static string GetString(JsonElement item, string name)
    {
        return item.TryGetProperty(name, out var v) && v.ValueKind == JsonValueKind.String
            ? v.GetString() ?? ""
            : "";
    }

    private static string? Get(BridgeSettings settings, string path)
    {
        try
        {
            using var response = Http.GetAsync(settings.BaseUrl + path).GetAwaiter().GetResult();
            if (!response.IsSuccessStatusCode)
            {
                return null;
            }

            return response.Content.ReadAsStringAsync().GetAwaiter().GetResult();
        }
        catch
        {
            return null;
        }
    }

    private static bool Post(BridgeSettings settings, string path, string json)
    {
        try
        {
            using var content = new StringContent(json, Encoding.UTF8, "application/json");
            using var response = Http.PostAsync(settings.BaseUrl + path, content).GetAwaiter().GetResult();
            return response.IsSuccessStatusCode;
        }
        catch
        {
            return false;
        }
    }
}

internal sealed record PullItem(
    string Id,
    string Category,
    string Subject,
    string Sender,
    string Text,
    List<string> Attachments);

internal sealed record PullResult(List<PullItem> Items);

internal sealed record RingResult(string RingId, List<PullItem> Items);

internal sealed record SwapResult(string SwapId, string Type, int I, int J, string Subject);

internal sealed record UnreadResult(int Count, bool HasUnread);
