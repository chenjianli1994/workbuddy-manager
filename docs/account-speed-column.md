# 账号页的「速率」列

每个账号最近 30 次成功调用的生成速率中位数，单位 tok/s。2026-12-01 加入。

## 为什么加

账号列表原来只有「状态」和「本日调用」两列，两者都看不出这个号跑得快不快：

- **状态**只反映能不能用（在线 / 冷却 / 熔断 / 熔断恢复中）；
- **本日调用**只说今天接了多少活，不说干得多快。

实测同一分组里最快 258.7 tok/s、最慢 56.4，差 4.6 倍 —— 界面上全是一样的绿点。
要判断某个号是不是瓶颈，之前只能去统计页按账号翻，或者直接查 `request_logs`。

## 数据怎么算

`server/services/speedhealth.py` 的 `collect_recent(limit=30)`：

```sql
SELECT account, ts, completion_tokens, latency_ms, ft FROM (
  SELECT account, ts, completion_tokens, latency_ms,
         COALESCE(first_token_ms, 0) AS ft,
         ROW_NUMBER() OVER (PARTITION BY account ORDER BY ts DESC) AS rn
  FROM request_logs
  WHERE stream = 1 AND status = 200 AND completion_tokens > 0
    AND account IS NOT NULL AND latency_ms > COALESCE(first_token_ms, 0)
) WHERE rn <= ?
```

取回后按 uid8 合并、按 `ts` 降序截断到 `limit`、取 `statistics.median`。

`server/routers/accounts.py` 的 `list_accounts` 把它塞进每个账号的
`speed_tok_s` / `speed_samples` 两个字段（`asyncio.to_thread` 跑，分组没有本地目录时
`accounts` 为空、直接跳过，不白扫一次库）。

## 四个口径选择

**中位数，不是均值。** 偶发一次长回答会把均值拉偏，而这一列要回答的是「这个号常态
多快」。中位数对单次抖动免疫。

**生成耗时，不是总耗时。** 用 `latency_ms - first_token_ms`。首字那段受排队深度与前缀
缓存命中影响 —— 缓存命中率高时首字快、但生成速度不会因此变快，把两段混在一起会得出
「缓存命中越高越慢」这种反向结论。

**不设 token 门槛。** 同文件的 `collect()` 有 `MIN_TOKENS = 300`，那是给自动降权用的
（要避免短请求的量化误差污染基准）。这一列不能设：设了就变成「最近 30 次**长**回答」，
只做短请求的号永远凑不满样本，反而全显示 `—`。

**按条数截断，不是按时间窗。** `collect()` 用 15 分钟窗口，因为它要判断「现在快不快」；
这一列要的是「这个号最近 30 次有多快」，跨几天也算。

## 显示规则

| 情况 | 显示 |
|---|---|
| `speed_tok_s` 为 `null` 或 `speed_samples < 3` | `—` |
| `>= 120` tok/s | 常规色 |
| `>= 60` tok/s | 琥珀色 |
| `< 60` tok/s | 红色 |

**无样本给 `null` 不给 `0`**：`0` 会被读成「这个号卡住了」，而实际情况往往是「刚导入、
还没有历史」。阈值取自实测分布：快号 167–259、慢号 56–90。

## 它和「速率健康」是两回事

面板里另有一套按吞吐自动降权的机制（同一个 `speedhealth.py`，接口
`/api/accounts/speed-health`，设置项 `enabled` 默认 `False`、`dry_run` 默认 `True`）。
两者口径不同，别混：

| | 账号页这一列 | 速率健康（自动降权） |
|---|---|---|
| 函数 | `collect_recent()` | `collect()` + `evaluate()` |
| 取样 | 最近 **30 条** | 最近 **15 分钟** |
| token 门槛 | 无 | `MIN_TOKENS = 300` |
| 样本下限 | 3 条（不足显示 `—`） | 3 条 |
| 基准 | 绝对值（tok/s） | 池内中位数，相对比较 |
| 后果 | 只显示 | 写 `manual_disabled` 之类，真的改调度 |

**这一列不参与选号。** 要不要按速率自动降权是独立决定 —— 上游侧本来就不认「慢」
（它只认错误码：软限速 429、模型级 6004、熔断 3 次、连败降权 5 次，`NoteSuccess` 还会
把连败清零），所以「成功但慢」永远触发不了任何一条，这也是那套 `speed-health` 存在的
原因。

## 表格列宽

加这一列时重排过，合计仍 75%：

```
昵称 15% / 参与调度 8% / 状态 11% / 速率 6% / 积分 14% / 本日 11% / 有效期 10% / 操作 300px
```

下次合并官方时，官方那边是 7 列固定列宽（含 UID、无「参与调度」「本日调用」「速率」）——
按 `docs/更新指导手册-合并官方发布.md` 的既定做法：**保留官方的固定列宽机制、不加 UID
列，把腾出的宽度分给本机这几列**。

## 测试

`server/tests/test_account_speed_column.py`（6 条）：
- 中位数不受首字等待影响（250 / 500 → 375；500 / 10000ms → 50）
- 截断按**条数**不是时间远近（同一秒内 5 条样本，`limit=2` 取最新两条 → 1125）
- 同一 uid8 的多个昵称标签要合并（旧名 / 新名各 2 条，`limit=3` → 500）
- 无 uid 的标签跳过
- 生成耗时非正或 `completion_tokens = 0` 的样本跳过（不给 0）
- 空表返回空

同目录还有 `test_account_speed.py`（358 行），测的是**另一套**——`collect()` / `evaluate()`
那套自动降权逻辑，改动速率健康时要跑它。两者文件名相近，别覆盖错了
（2026-12-01 就误覆盖过一次，已从 git 恢复）。

## 排查

**整列都是 `—`**：多半是 `request_logs` 没数据。这一列完全依赖面板自己记的调用日志
（`stream=1 AND status=200`），直连上游 :7863 的请求不进面板表 —— 探针类流量不算数。

**某个号一直显示 `—` 但明明在跑**：看它是不是只有非流式调用（`stream=0`），或者在
`latency_ms <= first_token_ms` 的情况下返回（生成耗时算不出来，会跳过而不是给 0）。

**速率为 0 却显示 `—`**：不可能，`0` 会被过滤掉。真出现只能是有 `completion_tokens > 0`
且生成耗时极长导致算出接近 0 的值，那说明这个号确实卡住了。
