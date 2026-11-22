# CodeArts 接入方案：双厂商面板（腾讯 / 华为）— v2

> 按 2026-11-22 的四项拍板重评估：
> ① 签到由上游执行 + 面板触发；② **华为面板自己管账号（含 OAuth 登录），功能与腾讯面板一致**；
> ③ 不做跨厂商总览页；④ 华为上游实例数与腾讯现做法一致（一个默认上游 + 可选分组）。

## 一、结论：12–15 人日 / ≈5200 行

| 项 | v1（不自己管账号） | v2（本方案） |
|---|---|---|
| 后端 | 600 行 | **≈2550 行** |
| 前端 | 1100 行 | **≈1720 行** |
| 测试 | 700 行 | **≈900 行** |
| 合计 | 3200 行 / 6–8 人日 | **≈5170 行 / 12–15 人日** |

多出来的 2000 行全部来自「自己管华为账号」：签名层、OAuth 登录、token 轮转续期、模型能力学习、积分查询。
其中 350 行是**必须新增一个第三方依赖**才能写的（ES256 签名）。

## 二、决策 ④ 的落点：每厂商一个「默认上游」

现状：默认上游不是数据库里的一行，而是 `server/upstreamsvc.py:116` 的 `default_upstream()` 运行时合成：

```python
def default_upstream() -> dict:
    """默认上游（环境变量 / 上游 config.json），永远可用、不可编辑、不可删除。"""
    return {
        'id': DEFAULT_ID,                      # 固定 id
        'base_url': config.WB2API_BASE,        # config.py:40，默认 http://127.0.0.1:7863
        'api_key': config.upstream_api_key(),  # 读上游 config.json
        'auth_dir': str(config.AUTH_DIR),      # config.py:48，默认 /opt/workbuddy2api/auths
        'container': config.WB2API_CONTAINER,  # config.py:42，默认 workbuddy2api
        'log_out_file': str(config.WB2API_LOG_OUT_FILE),
        'is_default': True,
    }
```

`resolve_for_key()`（`upstreamsvc.py:272`）对**未绑定**的密钥回落到它——这是「默认上游不是兜底，而是未绑定时的正常去处」的设计。

要让华为也有「一个默认上游」，改成按厂商合成，**不动回落语义**：

| 改动 | 位置 | 内容 |
|---|---|---|
| 配置项双份 | `server/config.py:40-48` 附近 | `HUAWEI_BASE`（默认 `http://127.0.0.1:7866`）、`HUAWEI_CONTAINER`（默认 `codearts2api`）、`HUAWEI_AUTH_DIR`（默认 `/opt/codearts2api/auths`）、`HUAWEI_LOG_OUT_FILE` |
| 默认 id 两个 | `upstreamsvc.py` | `DEFAULT_ID_TENCENT` / `DEFAULT_ID_HUAWEI`（沿用现有 `DEFAULT_ID` 给腾讯，保证零回归） |
| 合成函数带参数 | `upstreamsvc.py:116` | `default_upstream(vendor: str = 'tencent')`，按 vendor 取对应 config |
| 回落按密钥 | `upstreamsvc.py:272` | 密钥 `upstream_id` 为空 → 按 `key.vendor` 回落（存量密钥 `vendor` 为空 ⇒ `tencent`，**升级后行为不变**） |
| 部署 | `docker-compose.yml:72` 附近 | 加 `HUAWEI_BASE` 等环境变量；`WB2API_BASE` 原样保留 |

一个厂商仍然可以再加若干**分组上游**（`upstreams` 表里的行），实例数与腾讯完全对称。

## 三、决策 ② 的真实成本：「功能一致」= 51 个路由逐条对齐

`server/routers/accounts.py` 共 **51 个路由**。华为侧逐条对照如下——这是验收「功能一致」的唯一可执行口径。

### A. 直接复用（面板本地逻辑，与厂商无关）× 4 组 / 19 路由

| 路由组 | 路由 | 华为侧 |
|---|---|---|
| 账号 CRUD 与元数据 | `/accounts`、`/accounts/export`、`/accounts/upload`、`/accounts/import`、`/accounts/order`(GET/PUT)、`/accounts/{f}/move`、`/accounts/{f}/note`、`/accounts/{f}/disabled`、`DELETE /accounts/{f}`、`/accounts/{f}/proxy`、`/accounts/{f}/weight` | 直接复用。只需把 `workbuddy*.json` 的 17 处硬编码改成 `auth_glob(vendor)`（3 文件） |
| 签到 | `/accounts/{f}/checkin`、`/accounts/checkin-all`、`/checkin-logs`(GET/POST clear) | 直接复用。华为分支把动作转发到上游 `/admin/api/checkin`，日志表复用（uid 加 `hw:` 前缀） |
| 调度与任务 | `/task-logs`(3)、`/task-run`(3)、`/task-claim-schedule`(2)、`/daily-plan`(3)、`/task-scheduler`(2)、`/restart` | 直接复用。调度器是面板本地逻辑，只需把「动作」换成 huawei 接口 |
| 冷却与状态 | `/accounts/{f}/clear-cooling`、`/accounts/{f}/force-cooling` | 直接复用。CodeArts 的 `TM.00001041`（并发超限）与 `InferHub.4004.200`（未领 benefit）要映射成对应的冷却原因 |

### B. 需新增实现（华为侧协议不同）× 5 组 / 31 路由

| 路由组 | 路由 | 华为侧需要什么 | 行数 |
|---|---|---|---|
| 登录流 | `/auth/start`、`/auth/poll` | PKCE 授权链接 + DPoP 私钥生成 + ticket 轮询 + STS 换临时 AK/SK/token + 落盘 `codearts-{uid}.json`。**形态与腾讯同构**（`tencent.start_login`:201 / `poll_login`:240 就是「返回 state → 轮询 → 落盘」），可以直接套同一套 pending 状态机（`is_pending`/`drop_state`） | 400 |
| 探活与模型 | `/accounts/{f}/test`、`/accounts/verify-credentials`、`/accounts/probe-models`、`/models` | 签名打上游 chat 做最小请求；模型清单从上游 `/v1/models`（含 `benefit: true` 标记）或直连拉；`InferHub.002002009.404`（未注册模型）学习并缓存 30 分钟 | 350 |
| 积分 | `/accounts/{f}/credits`、`/accounts/credits-snapshot`、`/accounts/refresh-credits` | 用账号凭据查 CREDIT 余额（凭据文件已存 `client_id` 与 `dpop_private_key`，可直接签名查询）；快照与曲线机制复用 `services/credits.py` | 200 |
| 续期 | `/accounts/{f}/refresh`、`/accounts/refresh-tokens`、`/accounts/refresh-plan`(3) | refresh_token 轮转写回 + **文件锁**（见 §5）。`services/renew.py` 的哲学可直接照搬：「只做上游没覆盖的那部分」，原子写回让上游热加载捡起 | 180 |
| 上游状态与日志 | `/upstream/status`、`/upstream/logs`、`/accounts/admin-api-status` | `/status`（workbuddy2api 账号池统计）**无对等物** → 用 `/healthz` + 本地账号文件汇总；标准输出日志格式不同 → 新解析器，或降级为「该上游未提供」 | 150 |

### C. 无对等物（明确不适用，界面隐藏并标注）× 1 路由

| 路由 | 原因 | 华为侧替代 |
|---|---|---|
| `/accounts/claim-compensation` | 腾讯的「试用/补偿领取」 | CodeArts 的新用户 4000 积分与每日签到积分由**上游自动领取**（幂等），面板只展示结果 |

### D. 面板自有功能（与厂商无关，两套面板都保留）

`/red-packets`（额度红包）、`/api/keys`（密钥）、`/api/stats`（统计）、`/api/tap`（抓包）、备份、IP 规则。
它们的归属靠 `upstream_id` / `key_id` 推导，加 `vendor` 列后自动按厂商隔离，**零改动**。

## 四、新增依赖：`cryptography`（必须）

`server/requirements.txt` 目前只有 16 行（fastapi / python-multipart / uvicorn / httpx / socksio / pydantic / psycopg），**没有任何加密库**；项目里解 JWT 载荷是自己手写 base64（不验签）。

CodeArts 的 DPoP proof 是 **ES256（ECDSA P-256）签名**，标准库做不到，必须加：

```
# CodeArts 的 DPoP proof 是 ES256（ECDSA P-256）签名，标准库做不了。
# 只在 vendor=huawei 的登录/签名路径导入，腾讯侧不加载（按需导入的既有约定）。
cryptography>=42.0.0
```

Alpine 侧已具备编译条件：`Dockerfile:142` 有 `apk add build-base libffi-dev openssl-dev`，且有 musllinux wheel 可用。
`SDK-HMAC-SHA256`（华为云签名）与 PKCE 都用标准库（`hmac` / `hashlib` / `base64`），不需要额外依赖。

## 五、头号风险：refresh_token 轮转的双写冲突

CodeArts 的 `refresh_token` **会轮转**——上游 README 明写：「刷新时原样复用 `client_id` 与 `dpop_private_key`，并写回轮转后的新 refresh_token」。

而 `services/renew.py` 的设计是**面板也写账号文件**：「把新 token 原子写回账号文件（上游热加载会自己捡起来）」。

两边都会刷新 ⇒ 某一边手里的 refresh_token 变成废票 ⇒ 账号被杀。三个策略：

| 策略 | 做法 | 代价 |
|---|---|---|
| **(a) 上游独占**（推荐） | 面板不刷 CodeArts token。上游 watchdog 按 `CA2A_WATCH_REFRESH_SKEW`（默认 30 分钟）提前刷。面板的「续期」按钮改为：调上游的管理接口，或仅在上游 `/healthz` 不可达时才本地刷 | 上游停摆时账号会自然过期；需在界面明确提示 |
| (b) 面板兜底 + 文件锁 | 面板刷新前读 `codearts-{uid}.json` 的 mtime/sha，抢 `codearts-{uid}.json.lock`，刷完比对未被他人改写再原子写回；冲突则丢弃本次结果重读 | 复杂，锁在 Windows/容器挂载卷上的语义要单独验 |
| (c) 面板独占 | 关掉上游 watchdog 的刷新（`CA2A_WATCH_ENABLED=0`），面板成为唯一刷新方 | 与「上游是独立服务」的定位冲突，且上游的数据面也要 token 新鲜 |

**建议 (a) + 手动兜底**：默认上游独占，面板侧只提供「上游不可达时的一次性救援续期」（带锁、只在用户点击时执行）。
这条必须写进实施说明，否则上线后账号会被两边刷死。

## 六、CodeArts OAuth 的三个硬约束（决定「功能一致」能做到什么程度）

1. **服务器无浏览器**：`login.sh -print-only` 打印链接，用户在任意机器打开，**ticket 轮询下发**。
   ⇒ 面板的 `/auth/start` 返回的是**可粘贴的 URL**（不是二维码），`/auth/poll` 轮询 ticket。
   这与腾讯的「二维码 + 扫码」在交互上不同，**但接口形状可以一致**（start 返回可展示的授权信息，poll 返回 pending/ok）。
2. **DPoP 私钥与 client_id、refresh_token 三者绑定**：换一个 client_id 或丢一把私钥，旧账号立刻失效。
   ⇒ 账号文件必须三者同存同搬（导出/搬迁功能要带上 `dpop_private_key`，界面上要警告「这是凭据本体」）。
3. **AK/SK 直填路线**：永久 AK/SK 可绕过 OAuth（不过期，但是账号最高权限）。
   ⇒ 华为面板的「添加账号」应给两个页签：**OAuth 授权**（推荐）与 **AK/SK 直填**（高级）。

## 七、分期（按「先能上线、再补齐」排序）

| 期 | 内容 | 行数 | 人日 | 可交付状态 |
|---|---|---|---|---|
| 1 | `vendor` 迁移 + 每厂商默认上游 + 切换器 + 上游/密钥/日志/统计按厂商隔离 | ≈820 | 3 | **腾讯侧零变化**，可上线；华为面板只有上游与密钥管理 |
| 2 | 签名层（DPoP + HMAC + STS）+ OAuth 登录 + 账号列表/导入/探活 | ≈1200 | 4 | 华为面板能管账号、能登录、能探活 |
| 3 | 模型清单与能力学习 + 积分查询 + 签到转发 + 续期（策略 a） | ≈1100 | 3 | 华为面板功能基本对齐 |
| 4 | 调度与任务复用 + 冷却原因映射 + 上游状态/日志降级 + 腾讯专有页隐藏 | ≈1050 | 2 | 51 路由对照表全部落地 |
| 5 | i18n（zh-CN/en）+ 测试 900 行 + 双厂商并行回归 | ≈1000 | 2–3 | 验收 |

**期 1 是关键**：它把「厂商维度」这个地基打完，且不改变任何腾讯侧行为（存量上游 `vendor` 一律回填 `tencent`，存量密钥回落腾讯默认上游）。做完期 1 可以先跑一段时间再投入期 2。

## 八、验收（按「功能一致」逐条，两套面板同一套脚本）

```powershell
# 期 1：隔离与零回归
GET  /api/stats/summary?vendor=huawei                 # 只含华为上游密钥产生的流量
GET  /api/upstreams                                    # 存量全部 vendor=tencent
POST /api/accounts/{workbuddy_xxx.json}/checkin        # 与升级前完全一致
GET  /api/accounts?upstream_id=<腾讯默认>              # 账号列表不变

# 期 2：登录与账号
POST /api/auth/start  {vendor: 'huawei'}               # 返回可粘贴的授权 URL
GET  /api/auth/poll?state=<s>                          # pending → ok → 落盘 codearts-<uid>.json
GET  /api/accounts?upstream_id=<华为默认>              # 出现刚登录的账号，able 显示 token 到期时间
POST /api/accounts/{codearts-xxx.json}/test            # 探活成功（签名 + 最小 chat 请求）

# 期 3：模型 / 积分 / 签到 / 续期
GET  /api/models?upstream_id=<华为默认>                # 不被腾讯模型目录裁剪；大小写精确如 GLM-5.2
GET  /api/accounts/{codearts-xxx.json}/credits         # CREDIT 余额 + 明细
POST /api/accounts/{codearts-xxx.json}/checkin         # 首次领取成功；立刻重复 → 上游幂等返回「已领取」
POST /api/accounts/refresh-tokens?upstream_id=<华为默认>
  # 策略 a：上游可达时**不改写**文件，只回「由上游负责续期」
  # 上游不可达时：加锁 → 刷新 → 比对 mtime → 写回，并在日志里留下救援记录

# 期 4：无对等物
POST /api/accounts/{codearts-xxx.json}/claim-compensation   # 期望 404/明确「该上游无此功能」
GET  /api/upstream/status?upstream_id=<华为默认>            # 返回 healthz 汇总而非 500
```

## 九、风险清单

1. **refresh_token 双写**（最高，见 §5）：上线前必须定策略，默认 (a)。
2. **ES256 依赖**：`cryptography` 进 Alpine 镜像要多装编译链（已有）或多等 wheel；容器体积 +20–40 MB。
3. **无浏览器登录**：面板部署在服务器时，授权链接必须能跨机器打开；`CA2A_OAUTH_CALLBACK_HOST` 的取值要写进部署文档。
4. **凭据等级**：AK/SK 是账号最高权限；OAuth 路线是临时 STS（票寿命约 2h）。面板落盘 `dpop_private_key` 后，**备份文件即凭据本体**，备份策略与 `account_credentials` 的既有约束要保持一致。
5. **并发硬限**：CodeArts 单账号并发受上游 `CA2A_MAX_CONCURRENT`（默认 5）约束，超限 `TM.00001041` 且服务端 session 残留约 60s。面板的探活/积分轮询/签到都会占 session ⇒ 必须串行 + 30 分钟缓存。
6. **realm × vendor 正交**：华为侧 `supports_realm()` 恒 False，前端隐藏 realm 切换器、后端跳过 `key.realm` 校验，否则会出现「华为国际版」这种无效组合。
7. **积分口径**：腾讯 credit 是账号余额（小数），华为 CREDIT 是计费单位；不做跨厂商合计（已按决策 ③ 取消总览页）。
8. **上游协议漂移**：签到活动 id、免费权益（2026-10 下线）都会变。面板不硬编码，一律以上游返回为准。
9. **i18n**：`web/lib/i18n/` 有 5 套语言（en 172 KB / ja 213 KB / ko 196 KB / zh-CN 135 KB / zh-TW 165 KB）。新增约 120 key 只维护 zh-CN + en，其余走回退。

## 十、实施前置（动手前必须先确认的三件事）

1. **`/admin/api/checkin` 之外，上游是否还有账号/积分查询接口**（README 只写了 checkin）。
   有 ⇒ 积分查询走上游（省 150 行）；没有 ⇒ 面板用凭据自己签名查（本方案已按「没有」估算）。
2. **上游 `auths/codearts-*.json` 的确切字段**（`uid` / `client_id` / `dpop_private_key` / `refresh_token` / `access_token` / `expires_at`）。
   面板要读它做续期与积分查询，字段名错一个就读不出来。
3. **是否允许面板与上游共用同一个 `auths` 目录**。共用 ⇒ 必须按 §5 策略 (a) 分工；不共用 ⇒ 面板要自己维护一份，账号要两边同步（更差，不推荐）。
