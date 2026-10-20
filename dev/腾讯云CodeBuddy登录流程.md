# 腾讯云 CodeBuddy 登录链路（copilot.tencent.com realm）操作手册

> 配套脚本：`dev/wb_copilot_login.py`（`--help` 看全部子命令）
> 写于 2026-10-18，全部结论来自当天实测。上游若改域/改版，先跑 `probe` 复核。

## 一、这条链路是什么

面板和 `workbuddy2api/login.sh` 都走插件设备授权，链路是：

```
POST https://copilot.tencent.com/v2/plugin/auth/state?platform=CLI
  └─ authUrl = https://copilot.tencent.com/login?platform=CLI
                 301 → /login/?platform=CLI
                 302 → https://www.codebuddy.cn/login/?platform=CLI   ← 落到 OneID 页
```

那个 302 是硬跳转（`platform` 传 `CLI`/`desktop`/`web` 一样），落到 `www.codebuddy.cn` 之后签发的 token 恒为：

| 字段 | 值 |
|---|---|
| `iss` | `https://www.codebuddy.cn/auth/realms/copilot` |
| `acr` | `0` |
| `scope` | `openid profile offline_access email` |
| `token_source` | `oneid_login` |

账号池里 401 全灭的 7 个号，全部是这个指纹。而 10 个从未出事的号是另一套：

| 字段 | 值 |
|---|---|
| `iss` | `https://copilot.tencent.com/auth/realms/copilot` |
| `acr` | `1` |
| `scope` | `profile offline_access email`（**无 openid**） |
| `token_source` | 无 |

所以目标是：**在 `copilot.tencent.com` 自己的 realm 里完成认证**，不要被 302 带去 codebuddy.cn。

## 二、关键前提：手机号验证码就够了

登录页的内联 Vue 脚本里有一行：

```js
phoneActivated: isStandard,   // 公域使用手机号登录
```

`isStandard` 的判定列表包含 `copilot.tencent.com` 和 `www.codebuddy.cn`。也就是说**公域版的登录页默认就是「手机号 + 短信验证码」**，账号密码那套只对私有化/专属版生效。手机验证码注册的号走这条路完全没问题。

页面上实际存在的字段（实测抓取）：

```
phoneActivated(hidden) username password phoneNumber code credentialId login rememberMe
```

短信发送端点（页面 JS 里 `sendVerificationCode()` 的真实调用）：

```
GET https://copilot.tencent.com/auth/realms/copilot/sms/authentication-code?phoneNumber=%2B8613868517644
    → 成功 {"expires_in": N}；失败 400（无正文）
```

提交端点就是 `#kc-form-login` 的 action（带 `session_code` / `execution` / `tab_id`）。

## 三、一键流程（推荐）

```powershell
cd E:\codex_pro\chajian_hub\workbuddy-manager

# 一条命令走完：建会话 → 发短信 → 你回填验证码 → 换 token → 校验 realm
python dev\wb_copilot_login.py sms --phone 13868517644

# 之后
python dev\wb_copilot_login.py account     # 查 uid / 昵称
python dev\wb_copilot_login.py write       # 落盘到 auths/（同名旧文件先备份）
```

`--code 123456` 可以跳过交互式输入（脚本化时用）。`--remember` 会勾「30 天内自动登录」，一般不用。

## 四、手工流程（想自己在浏览器里点）

```powershell
python dev\wb_copilot_login.py url            # 生成授权链接
# 浏览器打开，输手机号 → 获取验证码 → 填码登录
# 登录后会跳到 https://copilot.tencent.com/?state=...&code=...
python dev\wb_copilot_login.py token --from-url "<粘贴整条回调 URL>"
python dev\wb_copilot_login.py account
python dev\wb_copilot_login.py write
```

手工时的两个坑：

1. **只能走手机号通道。** 页面上还有 `微信` / `qq` / `华为账号` / `华硕账号` / `OneID 统一账号平台` 五个联邦入口，点任何一个都会退化成 `acr=0 + oneid_login`，等于白跑。
2. **code 可能被页面 JS 抢先消费。** `copilot.tencent.com` 首页实测不消费，但仍建议用「禁用 JavaScript 的窗口」打开，或提前开 DevTools → Network → `Preserve log` 从请求 URL 里复制。

## 五、怎么判断走对了

`token` / `sms` 子命令自动判，三条同时成立才算通过：

```python
iss == "https://copilot.tencent.com/auth/realms/copilot"
acr == 1
"openid" not in scope.split()
```

任何一条不成立，脚本列出具体哪条错了并返回退出码 2（token 仍暂存，方便排查，但别 `write`）。

## 六、实测记录（2026-10-18）

| 验证项 | 结果 |
|---|---|
| `GET auth`（client_id=console，redirect_uri=copilot.tencent.com/） | 200，页面标题「Tencent Cloud CodeBuddy」 |
| 表单解析 session_code / execution / tab_id / client_id | 全部拿到，cookie 含 `AUTH_SESSION_ID`、`KC_RESTART` |
| `sms/authentication-code?phoneNumber=+861`（非法号） | 400，空正文 → 端点存在、参数名正确，且不发短信 |
| `POST authenticate` 提交错误验证码 | 200 + 回显登录页，页面出现「验证码错误，请重新输入.」→ **字段契约正确**，服务端确实读到 `phoneNumber` + `code` |
| 同一页面 GET 时是否有该错误串 | 无 → 可作「本次提交失败」的判据 |

即：除了「收到真实验证码」这一步，链路其余环节都已实测跑通。

## 七、落盘格式

与 `workbuddy2api/internal/auth/auth.go:284 SaveAtomic` 完全一致（嵌套、2 空格缩进、键按字典序），文件名 `workbuddy-<uid>.json`（`auth.go:328` 的 `AuthFileGlob = "workbuddy*.json"`）：

```json
{
  "account": { "enterpriseId": "", "nickname": "13868517644", "uid": "504a6e0b-..." },
  "auth": {
    "accessToken": "...",
    "domain": "",
    "expiresAt": 1794673160,
    "realm": "cn",
    "refreshToken": "..."
  }
}
```

`expiresAt` 取 JWT 的 `exp`（Unix 秒）。备份目录是 `auths.backup/` 而不是 `auths/`：上游按 `workbuddy*.json` 扫描，目录里留 `.json` 会被当成账号加载。

## 八、落盘之后

- **需要重启 workbuddy2api**（或等下次全量扫描）才会加载新账号。
- `verify --uid <uid片段>` 确认接口可用（请求 `GET /v2/plugin/login/account`，只读）。
- `refresh --uid <uid片段>` 测 refreshToken（默认 dry-run，`--save` 才写回）。两个刷新端点都已实现对照：

| 方式 | 端点 | 响应形态 |
|---|---|---|
| A（生产口径） | `POST {chat_base}/v2/plugin/auth/token/refresh` + `X-Refresh-Token` 头 | 驼峰 `accessToken` |
| B（OIDC 标准） | `POST /auth/realms/copilot/protocol/openid-connect/token` + `grant_type=refresh_token` | 下划线 `access_token` |

## 九、风险说明

- **这条路不保证免风控。** 10 个 copilot 号存活，但样本小；社区里「8 个号同 IP 稳定一个月」和「批量封号」两种反馈都有。它的真实差别是「客户端原生账号登录 + acr=1」，不是「免疫」。
- **redirect_uri 白名单只放行 `copilot.tencent.com` 与 `www.codebuddy.cn` 两个域**，`127.0.0.1` / `localhost` / `vscode://` 全部 400，所以没法本地回调自动收 code，必须人工复制（或走 `sms` 子命令自动提交）。
- **token 有效期 30 天**，到期前 refresh 必须成功，否则和现在这批坏号一样。
- **同号码有发码冷却**，连续测试会被限流；正式登录一个号只需发一次。
