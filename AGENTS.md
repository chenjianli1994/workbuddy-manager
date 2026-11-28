# workbuddy-manager（反代管理面板 + 上游反代）

## 先读这几份

| 要干什么 | 读哪份 |
|---|---|
| 合并官方更新 / 换装 / 排障 | `docs/更新指导手册-合并官方发布.md`（**唯一依据**，按节执行） |
| 有别的会话同时在改 | `docs/多会话协作约定.md`（分支即锁、换装互斥、禁止清单） |
| 上游自研改了什么、为什么 | `docs/上游自研改动清单.md` |
| 线上跑的是哪版 | `docs/上游部署记录.md`（tag ↔ exe 哈希 ↔ 时间 ↔ healthz） |

## 硬规则（违反会出事）

1. **`main` 只做 `--ff-only` 落地**，不在 main 上直接 commit；开工先建分支（`merge/v<补丁号>` / `feat/<主题>`）。
2. **开工先四查**：`git status --porcelain`（有别人的改动就停，不 stash 不 reset）、
   `git branch --show-current`、`git log -5` + `git tag --sort=-creatordate`、
   `Test-Path E:\codex_pro\chajian_hub\.deploy.lock`。
3. **后落 main 的一方用 `git merge main`，不许 `git rebase`** —— 分支里含 merge commit 时，
   rebase 会跳过它把官方提交重放一遍，CHANGELOG 立刻二次冲突。
4. **换装是独占操作**：先抢 `chajian_hub\.deploy.lock`；抢不到就只提交源码 + 打 tag，
   把换装留给持锁方。「代码已合但没换装」是安全状态。
5. **禁止**：`git stash` 别人的改动、`git checkout -- .`、`git reset --hard`、`git clean -fdx`
   （`-x` 会删掉 `.dsh-home` 全部本地状态）、`git worktree remove` 别人在用的树。
6. 跑测试：`PYTHONUTF8=1`（否则 GBK 解码 node 输出、成片假红）；后端**逐模块驱动**不要 `unittest discover`；
   并行度用 4，8 会抢端口假超时。

## 三个目录

| 目录 | 是什么 |
|---|---|
| `E:\codex_pro\chajian_hub\workbuddy-manager` | 本仓：面板 + 上游补丁 `dev/upstream-patches/` |
| `E:\codex_pro\chajian_hub\workbuddy2api-src` | **上游自研仓，同时是 `:7863` 运行目录** |
| `E:\codex_pro\chajian_hub\workbuddy2api-wx` | 微信组 `:7873` 运行目录（只放 exe + config + auths） |
