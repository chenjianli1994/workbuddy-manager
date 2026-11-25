/**
 * 账号列表的**检索 / 筛选 / 排序 / 分页**（纯函数）。
 *
 * 为什么单独一个模块：这几步全在**客户端**做（一次请求就把整个分组的账号都拿回来了，
 * `accountApi.list` 不分页），所以它们不需要动后端、也不该散在页面里——散着写的话
 * 「筛选之后页码没复位」「排序把没有积分的账号当成 0 分排到最前面」这类错**界面不报错**，
 * 只是列表看起来不对，没人会怀疑是排序写错了。抽成纯函数就能直接测。
 *
 * ⚠️ 本模块**不得引入任何运行时 import**（只有 `import type`，编译后被抹掉）。
 * 这是仓库给「可在 Node 里直接测的前端逻辑」定的规矩，详见 lib/account-status.ts
 * 开头的说明：`web/lib/*.test.mjs` 用 Node 的 type stripping 直接 import `.ts`，
 * 一旦这里 import 了别的模块的**值**，测试就会以「找不到模块」失败。
 * 所以「账号 → 4 组」的映射由调用方以 `groupOf` 传进来，而不是在这里 import
 * `availabilityGroup` —— 那份映射只此一份，仍在 lib/account-status.ts 里。
 */
import type {Account} from './types';
import type {AvailabilityGroup} from './account-status';

/** 排序键 */
export type SortKey =
  /** 后端返回的顺序（分组内的自然顺序），不动 */
  | 'default'
  /** 按剩余有效期排序 */
  | 'remain'
  /** 积分最快到期的在前 —— 找「这笔钱马上要作废、该先花掉」的账号。
   *  **没有积分到期数据的排最后**（积分套餐永不过期、或还没查到） */
  | 'expiring'
  /** 积分少的在前 —— 找「快没积分」的账号。**没有积分数据的排最后** */
  | 'credits'
  /** 最近被调用过的在前 —— 看「哪些号在扛流量、哪些号一整天没接过活」。
   *  **没有调用记录的排最后** */
  | 'recent'
  /** 按本面板记录的添加时间排序；未知历史时间的始终排最后 */
  | 'added'
  /** 按管理员拖拽保存的自定义顺序；顺序里没有的账号保持原顺序排在后面 */
  | 'manual';

export type SortDirection = 'asc' | 'desc';

/** 状态筛选值；`'all'` = 不按状态筛 */
export type GroupFilter = AvailabilityGroup | 'all';

/** 一次查询的三个条件 */
export interface ListQuery {
  /** 关键词（昵称 / uid / 文件名 / 备注） */
  q: string;
  /** 状态分组 */
  group: GroupFilter;
  /** 排序 */
  sort: SortKey;
  direction?: SortDirection;
}

/**
 * 关键词是否命中这个账号。
 *
 * 检索面刻意只覆盖**用户能对上号**的四样：昵称、uid、账号文件名、备注。
 * 不搜 token、不搜 enterprise_id —— 那些在界面上不显示，搜出来用户也不知道
 * 命中了什么。
 *
 * 空关键词命中一切（不是「什么都不命中」）：调用方因此不需要在外面判空。
 */
export function matchesQuery(a: Account, q: string): boolean {
  const kw = q.trim().toLowerCase();
  if (!kw) return true;
  return (
    (a.nickname || '').toLowerCase().includes(kw) ||
    a.uid.toLowerCase().includes(kw) ||
    a.file.toLowerCase().includes(kw) ||
    (a.note || '').toLowerCase().includes(kw)
  );
}

/**
 * `selectAccounts` 需要的三处外部数据（都从调用方注入，见模块注释）
 */
export interface SelectDeps {
  /** 账号 → 展示分组（4 组语义；映射表在 lib/account-status.ts） */
  groupOf: (a: Account) => AvailabilityGroup;
  /** 账号 → 当前积分（含刚查到的实时值）；**没有数据返回 null**，不要用 0 冒充 */
  creditOf: (a: Account) => number | null;
  /**
   * 账号 → **最近一笔积分作废时刻**（epoch 秒）；没有到期数据返回 `null`。
   *
   * 与 `Account.expires_at`（登录令牌到期）是两回事：积分按套餐分批过期，
   * 令牌每天保活会一直续下去。混用会让用户以为「令牌还有 30 天」就等于
   * 「积分还能放 30 天」，结果一整笔积分在中间作废。
   */
  creditExpiryOf: (a: Account) => number | null;
  /** 账号 → 自定义顺序里的名次；未登记返回 null（只有 sort='manual' 用得上） */
  orderRank?: (a: Account) => number | null;
}

/**
 * 账号的「最近被调用」时刻（epoch 秒），没有记录返回 `null`。
 *
 * 为什么不在这里直接读 `a.last_called` 了事：后端给的是 `null`，但历史数据 /
 * 别的调用方可能给 `0` 或 `undefined`，而这两者**都是「没有记录」**。统一收在
 * 一个函数里，排序与展示才不会各判一套（一处判 `null`、一处判真值，症状是
 * 「列表说最近调用是 1970 年」）。
 *
 * 零与负值一律当没有记录：epoch 0 不是这个账号的真实调用时刻。
 */
export function lastCalledOf(a: Account): number | null {
  const ts = a.last_called;
  return typeof ts === 'number' && Number.isFinite(ts) && ts > 0 ? ts : null;
}

/**
 * 这个账号是否「参与调度」（账号页那个开关是否处于开启态）。
 *
 * 三种「不接活」的成因必须都算进来，少算一种就会把停用的号排到在跑的号前面：
 *   · `disabled_by_panel`：改名停用（把文件改成 `.disabled`，回退路径）；
 *   · `manual_disabled`：上游状态位停用；
 *   · `disabled`：上游系统自动禁用（12153 连败 / 11140 被封，issue #115）。
 *
 * 放在这个模块是为了**只有一份实现**：`selectAccounts` 的排序与账号页那个开关
 * 都用它，否则「界面显示开着的号却被排到了停用区」这类错会重演。
 */
export function schedulingOn(a: Account): boolean {
  return !(a.disabled_by_panel === true || a.manual_disabled === true || a.disabled === true);
}

/**
 * 排序键 → 取比较用的数值；`null` 表示「没有数据」，始终排最后。
 *
 * 四种「没有数据」都不许用 0 冒充：`0` 在升序里排最前、在降序里排最后，两种
 * 都会把「不知道」伪装成「就是最小值」，症状是「列表说某账号 1970 年调用过」。
 */
function sortValueOf(
  sort: Exclude<SortKey, 'default' | 'manual'>,
  a: Account,
  deps: SelectDeps,
): number | null {
  // 令牌到期时间：`expires_at === 0` 表示后端没给到期信息，不是「刚过期」。
  if (sort === 'remain') return a.expires_at === 0 ? null : a.remain_seconds;
  // 积分最快到期的在前。同样**没有数据的排最后**——那不是「明天就作废」，
  // 而是「积分套餐永不过期」或「还没查到」，排到最前面会把用户赶去浪费积分。
  if (sort === 'expiring') return deps.creditExpiryOf(a);
  // 积分少的在前。**没有积分数据的排最后**——那不是 0 分，不能当成「余额耗尽」
  // 混进最前面（与模型中心按倍率排序同一口径）。
  if (sort === 'credits') return deps.creditOf(a);
  // 最近被调用过的在前（默认降序）。没有记录的排最后 —— 那不是「很久以前调用过」，
  // 而是我们不知道（日志只留 90 天）。
  if (sort === 'recent') return lastCalledOf(a);
  // 添加时间：`0`/负值/非数字都算「未知历史时间」（升级前的存量账号没有记录）。
  const added = a.added_at;
  return typeof added === 'number' && Number.isFinite(added) && added > 0 ? added : null;
}

/**
 * 排序键的**语义默认方向**：「最近调用」「最新添加」看降序（大的时间戳在前），
 * 其余看升序。
 *
 * 导出是因为页面要跟它对齐：默认排序键和它的默认方向**必须一起换**。只把
 * 默认键改成 `'recent'`、方向还停在 `'asc'`，列表会变成「最久没调用过的在前」——
 * 字面意思整个反过来，而这不报错、只是看起来"没生效"。
 */
export function defaultDirectionFor(sort: SortKey): SortDirection {
  return sort === 'added' || sort === 'recent' ? 'desc' : 'asc';
}

/**
 * 排序方向。显式传了 `direction` 就以调用方为准，否则按排序键的语义取默认。
 */
function directionOf(query: ListQuery): SortDirection {
  return query.direction ?? defaultDirectionFor(query.sort);
}

/**
 * 按排序键给出比较器；`default` 不走这里（保持后端顺序）。
 *
 * 未知值（`null`、`NaN`、`Infinity`）一律排最后，**与方向无关**：升序时「没有
 * 数据」不该排第一，降序时也不该因为翻向就跑到最前面。
 */
function comparatorFor(
  sort: Exclude<SortKey, 'default' | 'manual'>,
  deps: SelectDeps,
  direction: SortDirection = 'asc',
): (a: Account, b: Account) => number {
  const dir = direction === 'desc' ? -1 : 1;
  return (a, b) => {
    const va = sortValueOf(sort, a, deps);
    const vb = sortValueOf(sort, b, deps);
    const knownA = va !== null && Number.isFinite(va);
    const knownB = vb !== null && Number.isFinite(vb);
    if (!knownA && !knownB) return 0;
    if (!knownA) return 1;
    if (!knownB) return -1;
    return dir * (va - vb);
  };
}

/**
 * 筛选 + 排序。**不**分页（分页交给 `paginate`，两者的测试才好分开写）。
 *
 * 排序有两层，**先分「是否参与调度」再按排序键**：启用调度的账号永远排在前面，
 * 停用的排在后面，两层内部再各自按选中的排序键排。理由是不这么分的话，一个
 * 停用了两个月、但令牌恰好快过期的号会占住第一行——那行点开也接不了活。
 *
 * 实现上是**先稳定分区再在分区内排序**，而不是把两件事塞进同一个比较器：分区内
 * 保持后端给的原始顺序，「默认顺序」那一档的语义才没被改掉。
 *
 * 排序的稳定性依赖 `Array.prototype.sort` 的稳定实现（ES2019 起规范要求）：
 * 键值相同的账号保持后端给的顺序，所以同一批数据每次渲染的顺序都一样，
 * 不会「刷新一下顺序就变了」。
 */
export function selectAccounts(
  accounts: readonly Account[],
  query: ListQuery,
  deps: SelectDeps,
): Account[] {
  const rows = accounts.filter(
    (a) =>
      (query.group === 'all' || deps.groupOf(a) === query.group) && matchesQuery(a, query.q),
  );
  const on = rows.filter((a) => schedulingOn(a));
  const off = rows.filter((a) => !schedulingOn(a));
  if (query.sort === 'default') return [...on, ...off];
  if (query.sort === 'manual') {
    // 拖拽顺序是「管理员摆的展示顺序」，与「是否参与调度」无关；
    // 但仍然先分区再按名次排，停用号不会因为排得靠前就插进在跑的号中间。
    const rankOf = deps.orderRank;
    // 没有顺序来源时保持后端顺序（分区内的相对顺序也不动），最不意外。
    if (!rankOf) return [...on, ...off];
    const byManual = (a: Account, b: Account) => {
      const ra = rankOf(a);
      const rb = rankOf(b);
      if (ra === null && rb === null) return 0;
      if (ra === null) return 1;
      if (rb === null) return -1;
      return ra - rb;
    };
    return [...on.sort(byManual), ...off.sort(byManual)];
  }

  const cmp = comparatorFor(query.sort, deps, directionOf(query));
  return [...on.sort(cmp), ...off.sort(cmp)];
}

/** 各状态组（外加 `all`）的条数，给筛选按钮上的数字用 */
export function groupCounts(
  accounts: readonly Account[],
  groupOf: (a: Account) => AvailabilityGroup,
): Record<GroupFilter, number> {
  const out: Record<GroupFilter, number> = {
    all: accounts.length,
    usable: 0,
    attention: 0,
    cooling: 0,
    stopped: 0,
  };
  for (const a of accounts) out[groupOf(a)] += 1;
  return out;
}

/** 一页的结果 */
export interface Page<T> {
  rows: T[];
  total: number;
  pages: number;
  /** **夹回范围内**之后的页码，界面必须用这个而不是 state 里的值 */
  page: number;
}

/**
 * 切页。页码越界时**夹回**最后一页，而不是给一张空表。
 *
 * 越界不是异常情况：在最后一页删掉一个账号、或改筛选条件让条数变少，页码就会
 * 超出去。那时若照旧切页，用户看到的是空表 + 「第 3 / 2 页」这种自相矛盾的页码，
 * 看起来像数据丢了。
 */
export function paginate<T>(rows: readonly T[], page: number, size: number): Page<T> {
  const total = rows.length;
  const pages = Math.max(1, Math.ceil(total / size));
  const safe = Math.min(Math.max(1, page), pages);
  return {
    rows: rows.slice((safe - 1) * size, safe * size),
    total,
    pages,
    page: safe,
  };
}
