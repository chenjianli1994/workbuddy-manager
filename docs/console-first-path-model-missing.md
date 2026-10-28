# /console 排到首位时，它的 11102 也不得升级成 (账号, 模型) 冷却

> **2026-10-28 后记：本机私有 `0031` 已被官方 `0031`（路径判据 + 回落 `/v2`，
> 超集实现）取代并删除，现随官方 `0031`–`0039` 一起发布。留档供回溯。**

issue #245 的补丁（`0018`）给回退路径加了保护，但判据是**索引** `i > 0`：

```go
if i > 0 && kind == ErrModelBlocked {
    kind = ErrFallbackModelMissing
}
```

`i > 0` 的隐含前提是「/console 永远排在 /v2 后面」。issue #296 的渠道校验记忆
（`0030`）打破了这个前提。

## 链条

1. 某账号在 `/v2/chat/completions` 上吃到渠道校验 400 `11128`；
2. `markChannelBlocked(uid)` 记下 10 分钟（`channelBlockTTL`）；
3. 该账号**后续**每个请求，`chatPaths()` 都返回 `{/console, /v2}` —— `/console` 排第一，
   于是 `/console` 的失败落在 `i == 0`；
4. `/console` 本来就不提供 `deepseek-v4.1-flash` → 400 `{"code":11102,...}`；
5. `i == 0` 让 `i > 0` 守卫失效 ⇒ 分类保留 `ErrModelBlocked` ⇒
   `handler` 的 `applyErrorPolicy` 走 `BlockModelBackoff`，写 6 小时 (账号, 模型) 负缓存
   （`modelBlockBaseTTL = 6h`，命中次数递增后封顶 24h）；
6. 后台 `cost_explore` / 面板「探测模型」把整池逐个轮一遍 ⇒ **每个号各吃一次 ⇒
   面板上一整片「模型受限 deepseek-v4.1-flash」，请求 503 `no_healthy_account`**。

## 修法

判据从**索引**改为**路径**：只要失败的是 `/console`，它的 11102 就归请求级。

```go
if kind == ErrModelBlocked && (i > 0 || path == chatConsolePath) {
    log.Printf("WARN: ... 回退路径 %s 报 %s，按请求级处理（不写模型冷却）", ...)
    kind = ErrFallbackModelMissing
}
```

- `/v2` 主路径上的 11102 **不变**：仍是真·「该后端没有这个模型」，照旧写负缓存 ——
  换模型 / 换账号才是正确处置。
- `/console` 的 11102 无论排第几都只说明「这条路径没有」，不代表账号缺模型；
  `ErrFallbackModelMissing` 在 handler 侧零动作（不冷却 / 不熔断 / 不 `NoteError`），
  **仍然轮转**到下一个账号。
- 没有降级成 `ErrClient`：连败计数是账号健康信号，这里失败的是路径不是账号。

## 为什么不能只靠「先修指纹」

`0017` 修的是触发源（DSH system 首句指纹），本补丁修的是**放大器**。指纹是黑名单，
永远补不完；只要哪天真出现一次 11128，没有这条守卫就又会把整池打满 6 小时冷却。

## 验证

- 新增回归 `TestConsoleFirstPathModelMissingStaysRequestLevel`
  （`internal/upstream/fallback_model_missing_test.go`）：`markChannelBlocked("u1")`
  后断言候选首位是 `/console/...`、且分类为 `ErrFallbackModelMissing`。
- 原有两条保持：`TestConsoleFallbackModelMissingIsRequestLevel`（/v2→/console 顺序
  仍归请求级）、`TestPrimaryPathModelMissingStaysModelBlocked`（两路都 11102 ⇒
  `ErrModelBlocked`，防降级写宽）。
- 现场复验（2026-10-28）：换入后连压 `cn:deepseek-v4.1-flash` / `cn:auto` 共 20+40 次
  全 200，`state.json` 里 `11102` 与 `model_cooldowns` 均为 0 条，日志里 11102 / 11128
  均为 0 条（另见手册 §12）。
