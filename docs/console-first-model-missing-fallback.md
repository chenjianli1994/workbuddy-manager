# /console 排到首位且报 11102 时，必须回落去试 /v2

`0031` 修好了「/console 的 11102 不许写冷却」，但**只改了分类、没改控制流**：
`/console` 一旦报 11102，函数就直接 `return`，`/v2`（唯一能 200 的路径）根本没被试。
结果换了个马甲：从「整池被写满 6 小时负缓存」变成「整池逐个账号 /console→11102→返回 → 503」。
本文是 `0032` 的修法。

> **2026-10-28 后记：本文所述补丁已被官方 `0031`（路径判据 + 回落 `/v2`）与
> `0032`（`/console` 优先只对 global 生效）完整覆盖，本地私有补丁已删除，
> 现随官方 `0031`–`0039` 一起发布。留档供回溯。**

## 链条

1. 某账号在 `/v2/chat/completions` 上吃到渠道校验 400 `11128`（灰度，账号级）；
2. `markChannelBlocked(uid)` 记 10 分钟；此后该账号的 `chatPaths()` 返回 **`{/console, /v2}`**，
   `/console` 排 `i == 0`、`/v2` 排 `i == 1`；
3. `/console` 对 `deepseek-v4.1-flash` 的支持是**账号级灰度**的 —— 一部分号在 `/console` 上
   直接 400 `{"code":11102,"msg":"model [deepseek-v4.1-flash] service info not found"}`，
   而同一账号在 `/v2` 上 200 完全正常；
4. `0031` 的守卫把这条 11102 正确降级成 `ErrFallbackModelMissing`（不写冷却了），
   **但紧接着的代码没有 `continue`，直接构造 `&Error{...}` 返回**；
5. `handler` 对 `ErrFallbackModelMissing` 是零动作，只换下一个账号；
6. 下一个账号若也被 `channelBlocked` 过，重复第 3–5 步 → 池子轮空 →
   503 `no_healthy_account`，且 `message` 里嵌着 11102 原文；
7. 10 分钟后 `channelBlocked` 过期、且暂无新 11128 ⇒ 自动恢复 ⇒ 表现为「一阵一阵的 503」。

关键证据（2026-10-28 现场）：逐账号直连两条路径，微信组 4 个号
`/v2 = 200` 而 `/console = 400/11102`（`d69d6800`、`d958bdc0`、`e9ec5936`、`f507c6d7`）；
默认组 `25fdf0d5`、`27ed55a8` 同样 `/v2` 好、`/console` 11102。
err.log 里「按请求级处理」127 条而「11128」只有 9 条 —— 说明绝大多数
`/console` 11102 **前面没有 11128**，正是账号早已被标、`/console` 已排首位。

## 修法

判据从「索引 + 路径」简化成**只看路径**，并且降级后**继续试下一条路径**：

```go
if kind == ErrModelBlocked && path == chatConsolePath {
    log.Printf("WARN: ... 回退路径 %s 报 %s，按请求级处理（不写模型冷却）", path, ...)
    kind = ErrFallbackModelMissing
    if i < len(paths)-1 {
        log.Printf("... %s 不支持该模型（%d），换路径 %s 重试", path, resp.StatusCode, paths[i+1])
        continue          // ← 0032 的核心：/console 说了不算，去试 /v2
    }
}
```

- `/console` 的 11102 无论排第几都只是「这条路径没有」，一律降级；
- 降级后若还有下一条路径（正常情况下就是 `/v2`），**必须继续走**，
  只有走到最后一条路径才把 `ErrFallbackModelMissing` 交回 handler；
- `/v2` 主路径上的 11102 **保持原语义**：那是真·「该后端没有这个模型」，
  仍然写 6h（封顶 24h）(账号, 模型) 负缓存 —— 换模型 / 换账号才是正确处置；
- 这样 `channelBlocked` 重排后仍能在 `/console` 失败时回落到 `/v2` 成功，
  而真正缺模型的账号照样会被冷却。

## 验证

- 新增回归 `TestConsoleFirstModelMissingFallsBackToV2`（`internal/upstream/fallback_model_missing_test.go`）：
  `markChannelBlocked("u1")` 后让 `/console` 返 11102、`/v2` 返 200，断言最终
  **成功**且确实打了 `/v2`。
- `TestConsoleFirstPathModelMissingStaysRequestLevel` 的期望同步调整：
  只有 `/console` 与 `/v2` **都**返 11102 时才归 `ErrModelBlocked`（两路都不支持才是真缺模型）。
- 原有 `TestConsoleFallbackModelMissingIsRequestLevel`、`TestPrimaryPathModelMissingStaysModelBlocked` 保持。
- 现场复验（2026-10-28 12:07）：两套上游换入 `C6E6E20E0196C15F` 后，
  直连默认组裸名 ×8 全 200、微信组裸名 ×10 + `cn:` ×6 全 200；
  面板网关 `:7864` 临时密钥 `deepseek-v4.1-flash`（developer 角色 + DSH 身份句）×10 全 200；
  `state.json` 里 `11102` / `model_cooldowns` 均 0 条；两套 err.log 里
  11128 / 11102 / 不支持该模型 / 换路径 全 0（另见手册 §12.7–12.8）。
