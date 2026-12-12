# 账号名显示：有手机号就显示手机号

## 现象与诉求

账号页里一批号的昵称是 `150****9915` 这种形态，五个号长得一模一样，只能靠括号里的
uid 尾巴认人；另一批号是用户自己设的昵称（「皮娃子」「海绵宝宝的菠萝屋」），同样一眼
看不出是哪个号。

**2026-12-12 起统一口径：只要是大陆手机号，就显示完整号码** —— 打码值还原、自定义昵称
也换掉。用户的原话是「显示用户名昵称的账号也改成显示手机号」。

## 为什么昵称是打码的 / 为什么会有自定义昵称

都不是本机造成的。腾讯对**没设过昵称**的账号，返回的 `nickname` 本身就是打码手机号；
设过昵称的号则返回昵称原文。上游如实存进凭证文件（`auths/workbuddy-<uid>.json` 的
`account.nickname`），面板如实显示 —— 一路都没错。

上游 Go 代码里没有打码逻辑（全仓搜不到 `maskPhone` 之类的实现），可以确认这值是腾讯
给的原文。

## 完整号码在哪

在 `auth.accessToken` 的 JWT 载荷里：

```json
{"sub": "<uid>", "preferred_username": "19519750954",
 "iss": "https://www.codebuddy.cn/auth/realms/copilot", "exp": ..., "auth_time": ...}
```

本地 base64 解码即可，**不验签、不发请求**（`wb2api.jwt_claims`）。

## 改动的三处

| 位置 | 做什么 |
|---|---|
| `wb2api.display_nickname` | `list_auth_accounts` 返回昵称前替换：`phone_from_token(token) or nick` |
| `accountlog._normalize_account` | 解析上游日志时按 `(uid8)` 后缀查表替换，日志页 / 统计页跟着一致 |
| 历史数据 | 一次性 UPDATE：`request_logs.account`、`checkin_logs.nickname` |

`accountlog` 的映射表来自各分组 auths 目录（60 秒缓存，`_phone_map()`），**只收录 11 位
手机号**：邮箱、用户名不是「号」的身份，拿它覆盖用户填的昵称只会在日志页造出更认不出
的名字。用 `_phone_loaded` 布尔而不是「空表即未加载」，避免结果为空时每行都重扫盘。

## 不动凭证文件

`auths/*.json` 是腾讯签发的原件，改它会和上游的重载 / 刷新逻辑打架（上游会把自己内存
里的值写回去，两边来回覆盖）。面板每次渲染现算一个显示名，成本可以忽略。

## 边界

只认 11 位大陆手机号 `1[3-9]\d{9}`：

- **国际版账号**的 `preferred_username` 是邮箱（`xxx@gmail.com`）或用户名（`chenjianli1994`）
  → 原样显示，绝不能被当成手机号顶上去；账号页 22 个默认组号里有 7 个属于这种；
- 取不到号码（令牌里没有 / 解不开）→ 保留原值（打码值或自定义昵称），不猜；
- 查不到映射（号已删除等）→ 保留原值；
- **备注（remark）不受影响**：那是另一列（「姐姐1」之类），由用户自己填，不该被号码覆盖。

## 历史清洗

改库前备份 `data/manager.db`（连 `-wal` / `-shm`）到 `data/manager.db.bak-<时间戳>`。
替换是**精确匹配旧值**，不是模糊替换：

```sql
UPDATE request_logs SET account='15057369915(71fe70be)'
 WHERE account='150****9915(71fe70be)';
```

`checkin_logs` 只有打码昵称、没有 uid 尾巴，按 `uid` 列定位。2026-11-28 那次清洗后两表
剩余打码均为 0；自定义昵称的历史行**没有改库**——`_normalize_account` 在读取时替换，
库里的原文保留。

## 测试

- `server/tests/test_account_nickname_phone.py`（14 条）：号码提取 5 条 + 显示名 9 条
  （打码还原 / 自定义昵称换手机号 / 取不到号码时保留自定义昵称 / 完整号码与邮箱不动 /
  空昵称回落「未命名」/ 打码邮箱不动）；
- `test_accountlog.py` 的 `UnmaskAccountTest`（5 条）：打码还原 / 自定义昵称换手机号 /
  映射里没有该号时保留原值 / 无映射保留 / `uid=` 前缀容错。

## 一个只在脚本里会踩的坑

`config.AUTH_DIR` 是 import 时求值的（`server/config.py:48`），值来自环境变量。直接
`python -c` 跑脚本时不带 `.env`，拿到的就是 Linux 默认值 `/opt/workbuddy2api/auths`，
`_phone_map()` 只剩分组那几条。复现验证要先把 `WB_AUTH_DIR` / `WB_UPSTREAM_DIR` 设成
`.env` 里的值；面板进程本身带 `--env-file .env`，不受影响。