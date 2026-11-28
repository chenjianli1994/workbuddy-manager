# 账号昵称：把打码手机号显示成完整号码

## 现象

账号页里一批号的昵称是 `150****9915` 这种形态。五个号长得一模一样，只能靠后面
括号里的 uid 尾巴认人；日志页、统计页照抄同一个值。

## 为什么是打码的

**不是本机造成的**。腾讯对**没设过昵称**的账号，返回的 `nickname` 字段本身就是
打码手机号。上游如实存进凭证文件（`auths/workbuddy-<uid>.json` 的
`account.nickname`），面板如实显示 —— 一路都没错，只是源头就是打码的。

上游 Go 代码里没有打码逻辑（全仓搜不到 `maskPhone` 之类的实现），可以确认这值
是腾讯给的原文。

## 完整号码在哪

在 `auth.accessToken` 的 JWT 载荷里：

```json
{"sub": "<uid>", "preferred_username": "19519750954",
 "iss": "https://www.codebuddy.cn/auth/realms/copilot", "exp": ..., "auth_time": ...}
```

本地 base64 解码即可，**不验签、不发请求**（`wb2api.jwt_claims`）。

## 改了哪三处

| 位置 | 做什么 |
|---|---|
| `wb2api.display_nickname` | `list_auth_accounts` 返回昵称前还原，账号页直接用 |
| `accountlog._normalize_account` | 解析上游日志时按 `(uid8)` 后缀还原，日志页 / 统计页跟着一致 |
| 历史数据 | 一次性 UPDATE：`request_logs.account`、`checkin_logs.nickname` |

`accountlog` 的映射表来自各分组 auths 目录（60 秒缓存，`_phone_map()`），只收录
置换成功（不含 `****`）的项。用 `_phone_loaded` 布尔而不是「空表即未加载」，避免
结果为空时每行都重扫一遍盘。

## 不动凭证文件

`auths/*.json` 是腾讯签发的原件，改它会和上游的重载 / 刷新逻辑打架（上游会把
自己内存里的值写回去，两边来回覆盖）。面板每次渲染现算一个显示名，成本可以忽略。

## 边界

只认 11 位大陆手机号 `1[3-9]\d{9}`：

- **国际版账号**的 `preferred_username` 是邮箱（`xxx@gmail.com`）→ 原样显示邮箱，
  绝不能被当成手机号顶上去；
- 用户自己设过昵称的号没有 `****` → 一个字符都不动；
- 打码但取不到令牌里的号码 → 保留打码值（打码总比空着强，留空会让整行失去账号）；
- 查不到映射（号已删除等）→ 保留打码值，不猜。

## 历史清洗

改库前备份 `data/manager.db`（连 `-wal` / `-shm`）到 `data/manager.db.bak-<时间戳>`。
替换是**精确匹配旧值**，不是模糊替换：

```sql
UPDATE request_logs SET account='15057369915(71fe70be)'
 WHERE account='150****9915(71fe70be)';
```

`checkin_logs` 只有打码昵称、没有 uid 尾巴，按 `uid` 列定位。清理后两表剩余打码
均为 0。

## 测试

`server/tests/test_account_nickname_phone.py`（12 条，号码提取 + 显示名两条链路）、
`test_accountlog.py` 的 `UnmaskAccountTest`（4 条，打码还原 / 自定义昵称不动 /
无映射保留 / `uid=` 前缀容错）。