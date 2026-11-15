/**
 * `web/lib/account-list.ts` 的行为测试（Node 直接跑 .ts 源码）。
 *
 * 跑法（Node ≥ 22.6）：
 *     node --experimental-strip-types web/lib/account-list.test.mjs
 * 或走 Python 包装：`python -m unittest server.tests.test_account_list`
 * （没有 node 时那条会 skip，不会阻塞后端测试套件）。
 *
 * 为什么值得单独测：这几步全在客户端做（一次请求就把整个分组的账号拿回来了），
 * 所以它们错了**界面一声不响**，只是列表看起来不对：
 *   · 排序把「没有积分数据」的账号当成 0 分 → 排到最前面，看着像「这些号都没钱了」，
 *     而事实是我们根本不知道它们有多少积分；
 *   · 排序顺手改了入参数组 → React 拿到的还是同一个引用，列表不重渲染，
 *     点了排序没反应；
 *   · 分页页码越界不夹回 → 删掉一个账号后停在空页上，显示「第 3 / 2 页」+ 空表，
 *     看起来像数据丢了；
 *   · 搜索把 `uid` 当子串匹配到别的字段上 → 搜出一堆不相干的号。
 * 四条都不会报错。
 *
 * 另有「最近调用」排序：它把**没有调用记录**的账号排到最后（而不是当成 0
 * 排最前）。请求日志只留 90 天，所以「没有记录」是常态而不是异常，判错会让
 * 一整天没接过活的号排到刚被用过的号前面。
 */
import {
  groupCounts,
  lastCalledOf,
  matchesQuery,
  paginate,
  schedulingOn,
  selectAccounts,
} from './account-list.ts';

let failed = 0;

function check(name, got, want) {
  const g = JSON.stringify(got);
  const w = JSON.stringify(want);
  if (g === w) {
    console.log(`  ok  ${name}`);
  } else {
    console.log(`  FAIL ${name}\n       got  ${g}\n       want ${w}`);
    failed += 1;
  }
}

/** 造一个账号；只填这一批测试真正用到的字段 */
const acct = (file, extra = {}) => ({
  file,
  uid: `uid-${file}`,
  nickname: file,
  realm: 'cn',
  remain_seconds: 1000,
  ...extra,
});

/** 全部归到一组的分组函数（筛选/计数只关心「分到哪一组」，不关心怎么分的） */
const groupOf =
  (map) =>
  (a) =>
    map[a.file] ?? 'usable';

/* ── matchesQuery ─────────────────────────────────────────────── */

const q = (a, kw) => matchesQuery(a, kw);

check('空关键词命中一切（调用方不必在外面判空）', q(acct('a'), ''), true);
check('只有空格的关键词也命中一切', q(acct('a'), '   '), true);
check('命中昵称', q(acct('a', {nickname: '张叔叔'}), '张叔'), true);
check('命中 uid', q(acct('a', {uid: 'sh0001-abc'}), 'sh0001'), true);
check('命中账号文件名', q(acct('sub2api.json'), 'sub2api'), true);
check('命中备注', q(acct('a', {note: '备用号'}), '备用'), true);
check('大小写不敏感', q(acct('a', {nickname: 'Alice'}), 'alice'), true);
check('关键词前后空格忽略', q(acct('a', {nickname: 'Alice'}), '  alice  '), true);
check('都不命中就是 false', q(acct('a', {nickname: 'Alice'}), 'bob'), false);
// 刻意**不**搜的字段：它们在界面上不显示，搜出来用户也不知道命中了什么
check(
  '不搜 enterprise_id（界面上看不到，搜出来无从对照）',
  q(acct('a', {enterprise_id: 'ent-secret'}), 'ent-secret'),
  false,
);

/* ── selectAccounts：筛选 ─────────────────────────────────────── */

const pool = [
  acct('a', {remain_seconds: 300, credits: 500}),
  acct('b', {remain_seconds: 100, credits: null}),
  acct('c', {remain_seconds: 900, credits: 50}),
  acct('d', {remain_seconds: 200, credits: 900}),
];
const GROUPS = {a: 'usable', b: 'attention', c: 'cooling', d: 'stopped'};
const deps = {
  groupOf: groupOf(GROUPS),
  creditOf: (a) => (a.credits === undefined ? null : a.credits),
  creditExpiryOf: (a) => (typeof a.creditExpiry === 'number' ? a.creditExpiry : null),
};
const files = (rows) => rows.map((r) => r.file);

check(
  '状态筛选 all → 全留',
  files(selectAccounts(pool, {q: '', group: 'all', sort: 'default'}, deps)),
  ['a', 'b', 'c', 'd'],
);
check(
  '状态筛选 attention → 只留需处理的',
  files(selectAccounts(pool, {q: '', group: 'attention', sort: 'default'}, deps)),
  ['b'],
);
check(
  '状态筛选 + 搜索是「与」的关系',
  files(selectAccounts(pool, {q: 'a', group: 'attention', sort: 'default'}, deps)),
  [], // 'a' 命中账号 a，但它属于 usable，被状态筛掉
);
check(
  '搜索命中 uid 时也走同一套筛选',
  files(selectAccounts(pool, {q: 'uid-b', group: 'all', sort: 'default'}, deps)),
  ['b'],
);

/* ── selectAccounts：排序 ─────────────────────────────────────── */

check(
  '默认排序 = 后端给的顺序，原样不动',
  files(selectAccounts(pool, {q: '', group: 'all', sort: 'default'}, deps)),
  ['a', 'b', 'c', 'd'],
);
check(
  '按剩余有效期升序（有效期近的在前）',
  files(selectAccounts(pool, {q: '', group: 'all', sort: 'remain'}, deps)),
  ['b', 'd', 'a', 'c'],
);
check(
  '按积分升序，**没有积分数据的排最后**（不是当成 0 分排最前）',
  files(selectAccounts(pool, {q: '', group: 'all', sort: 'credits'}, deps)),
  ['c', 'a', 'd', 'b'],
);

/* ── selectAccounts：按「最近被调用」排序 ─────────────────────── */

// 时间戳用 epoch 秒（后端 `last_called` 就是这个单位），故意取真实量级，
// 免得写个 1/2/3 之后误以为换成毫秒也照样过
const T = 1_760_000_000;
const called = [
  acct('old', {last_called: T - 86400}), // 一天前
  acct('new', {last_called: T - 60}), // 一分钟前
  acct('never', {last_called: null}), // 查不到记录（90 天前的日志已清理）
  acct('mid', {last_called: T - 3600}), // 一小时前
];
const callOrder = (rows) =>
  files(selectAccounts(rows, {q: '', group: 'all', sort: 'recent'}, deps));

check(
  '按最近调用**降序**（最新的在最前）',
  callOrder(called),
  ['new', 'mid', 'old', 'never'],
);
check(
  '没有调用记录的排最后，不是排最前',
  callOrder([acct('never', {last_called: null}), acct('x', {last_called: T - 9999})]),
  ['x', 'never'],
);
// 后端给 null，但历史数据/别的调用方可能给 0 或 undefined —— 都算「没有记录」。
// 若把 0 当真值，它会因「数值最小」在升序里排最前、在降序里排最后，两种都错，
// 而症状是「列表说某账号 1970 年调用过」。
check(
  'last_called = 0 / undefined 都当没有记录（不显示 1970 年）',
  callOrder([
    acct('zero', {last_called: 0}),
    acct('undef', {}),
    acct('real', {last_called: T}),
  ]),
  ['real', 'zero', 'undef'],
);
check(
  '都是没有记录时保持原顺序（排序稳定）',
  callOrder([acct('n1', {}), acct('n2', {last_called: null})]),
  ['n1', 'n2'],
);
check(
  '最近调用排序也不改动入参数组',
  (() => {
    const src = [acct('a2', {last_called: T}), acct('b2', {last_called: T - 5})];
    const snapshot = files(src);
    selectAccounts(src, {q: '', group: 'all', sort: 'recent'}, deps);
    return files(src);
  })(),
  ['a2', 'b2'],
);
check('lastCalledOf：正常值原样返回', lastCalledOf({last_called: T}), T);
check('lastCalledOf：null/0/负值/NaN 一律 null', [
  lastCalledOf({last_called: null}),
  lastCalledOf({last_called: 0}),
  lastCalledOf({last_called: -1}),
  lastCalledOf({last_called: Number.NaN}),
], [null, null, null, null]);

check('默认顺序不受方向影响', files(selectAccounts(pool,
  {q: '', group: 'all', sort: 'default', direction: 'desc'}, deps)), ['a', 'b', 'c', 'd']);
check('有效期支持降序', files(selectAccounts(pool,
  {q: '', group: 'all', sort: 'remain', direction: 'desc'}, deps)), ['c', 'a', 'd', 'b']);
check('积分降序仍将未知余额放最后', files(selectAccounts(pool,
  {q: '', group: 'all', sort: 'credits', direction: 'desc'}, deps)), ['d', 'a', 'c', 'b']);
const additions = [acct('legacy'), acct('old', {added_at: 100}),
  acct('new', {added_at: 300}), acct('same', {added_at: 300}), acct('unknown', {added_at: null})];
check('添加时间默认最新在前，未知历史时间在后', files(selectAccounts(additions,
  {q: '', group: 'all', sort: 'added'}, deps)), ['new', 'same', 'old', 'legacy', 'unknown']);
check('添加时间支持升序，未知仍在后面', files(selectAccounts(additions,
  {q: '', group: 'all', sort: 'added', direction: 'asc'}, deps)), ['old', 'new', 'same', 'legacy', 'unknown']);
check('按添加时间排序仍与搜索结合', files(selectAccounts(additions,
  {q: 'new', group: 'all', sort: 'added', direction: 'desc'}, deps)), ['new']);
check('添加时间排序不改变源数组', files(additions), ['legacy', 'old', 'new', 'same', 'unknown']);

/* ── selectAccounts：自定义顺序（拖拽排序） ───────────────────── */

const manualDeps = {...deps, orderRank: (a) => ({c: 0, a: 1})[a.file] ?? null};
check('自定义顺序按名次排列，未登记的保持原顺序排在最后', files(selectAccounts(pool,
  {q: '', group: 'all', sort: 'manual'}, manualDeps)), ['c', 'a', 'b', 'd']);
check('没有顺序来源时退化成后端顺序（不是随机打乱）', files(selectAccounts(pool,
  {q: '', group: 'all', sort: 'manual'}, deps)), ['a', 'b', 'c', 'd']);
check('自定义顺序同样与搜索结合', files(selectAccounts(pool,
  {q: 'c', group: 'all', sort: 'manual'}, manualDeps)), ['c']);
check('自定义顺序不改动入参数组', files(pool), ['a', 'b', 'c', 'd']);
for (const direction of ['asc', 'desc']) {
  const invalid = [acct('nan', {credits: NaN}), acct('known', {credits: 1}), acct('inf', {credits: Infinity})];
  check(`非有限数值在 ${direction} 下也放最后`, files(selectAccounts(invalid,
    {q: '', group: 'all', sort: 'credits', direction}, deps)), ['known', 'nan', 'inf']);
  const expiry = [acct('unknown', {expires_at: 0, remain_seconds: 0}),
    acct('valid', {expires_at: 2000, remain_seconds: 20}), acct('expired', {expires_at: 1, remain_seconds: 0})];
  check(`未知有效期在 ${direction} 下放最后，过期账号仍按 0 排序`, files(selectAccounts(expiry,
    {q: '', group: 'all', sort: 'remain', direction}, deps)),
    direction === 'asc' ? ['expired', 'valid', 'unknown'] : ['valid', 'expired', 'unknown']);
}

// 稳定性：键值相同的保持后端给的顺序，否则「刷新一下顺序就变了」
const tie = [
  acct('x', {credits: 7}),
  acct('y', {credits: 7}),
  acct('z', {credits: 1}),
];
check(
  '键值相同的保持原顺序（排序稳定）',
  files(selectAccounts(tie, {q: '', group: 'all', sort: 'credits'}, deps)),
  ['z', 'x', 'y'],
);
check('降序时同值仍保持原顺序', files(selectAccounts(tie,
  {q: '', group: 'all', sort: 'credits', direction: 'desc'}, deps)), ['x', 'y', 'z']);

// 入参数组不能被改动：改了的话 React 拿到的还是同一个引用，列表不重渲染
const before = files(pool);
selectAccounts(pool, {q: '', group: 'all', sort: 'remain'}, deps);
check('排序不改动入参数组', files(pool), before);

/* ── selectAccounts：参与调度的永远排在前面（两层排序） ───────── */

// 一个停用了两个月、但令牌快过期的号不该占住第一行：那行点开也接不了活。
const mixed = [
  acct('off-soon', {remain_seconds: 10, manual_disabled: true}),
  acct('on-late', {remain_seconds: 900}),
  acct('off-late', {remain_seconds: 950, disabled: true}),
  acct('on-soon', {remain_seconds: 100}),
];
const orderBy = (rows, sort) =>
  files(selectAccounts(rows, {q: '', group: 'all', sort}, deps));

check(
  '启用调度的排在前面，停用的排后面（再各自按有效期升序）',
  orderBy(mixed, 'remain'),
  ['on-soon', 'on-late', 'off-soon', 'off-late'],
);
check(
  '默认顺序这一档也分区：启用在前，分区内保持后端顺序',
  orderBy(mixed, 'default'),
  ['on-late', 'on-soon', 'off-soon', 'off-late'],
);
check(
  '三种停用成因都算「没启用」：改名停用 / 上游状态位 / 系统自动禁用',
  orderBy(
    [
      acct('renamed', {disabled_by_panel: true, remain_seconds: 1}),
      acct('bit', {manual_disabled: true, remain_seconds: 2}),
      acct('auto', {disabled: true, remain_seconds: 3}),
      acct('live', {remain_seconds: 999}),
    ],
    'remain',
  ),
  ['live', 'renamed', 'bit', 'auto'],
);
check(
  '停用的号之间仍按选中的排序键排（不是固定顺序）',
  orderBy(
    [
      acct('off-a', {manual_disabled: true, remain_seconds: 50}),
      acct('off-b', {manual_disabled: true, remain_seconds: 5}),
    ],
    'remain',
  ),
  ['off-b', 'off-a'],
);
check(
  '全都没启用时不影响各自排序',
  orderBy(
    [acct('p', {disabled: true, remain_seconds: 30}), acct('q', {disabled: true, remain_seconds: 9})],
    'remain',
  ),
  ['q', 'p'],
);
check(
  'schedulingOn：只有三种停用信号都缺席才算启用',
  [
    schedulingOn(acct('a')),
    schedulingOn(acct('b', {disabled_by_panel: true})),
    schedulingOn(acct('c', {manual_disabled: true})),
    schedulingOn(acct('d', {disabled: true})),
    schedulingOn(acct('e', {disabled: false, manual_disabled: false})),
  ],
  [true, false, false, false, true],
);
check(
  '两层排序也不改动入参数组',
  (() => {
    const src = [acct('s1', {manual_disabled: true}), acct('s2', {})];
    const snapshot = files(src);
    selectAccounts(src, {q: '', group: 'all', sort: 'remain'}, deps);
    return files(src);
  })(),
  ['s1', 's2'],
);

/* ── selectAccounts：积分快到期的在前 ─────────────────────────── */

// 积分按套餐分批过期，与登录令牌的有效期（`remain_seconds`）是两套时间轴：
// 令牌每天保活会一直续，积分到点就作废。
const creditExp = [
  acct('far', {creditExpiry: T + 30 * 86400}),
  acct('none'), // 套餐永不过期 / 还没查到
  acct('soon', {creditExpiry: T + 2 * 86400}),
  acct('mid', {creditExpiry: T + 7 * 86400}),
];
check(
  '按积分作废时刻升序（最快的在前）',
  orderBy(creditExp, 'expiring'),
  ['soon', 'mid', 'far', 'none'],
);
check(
  '没有积分到期数据的排最后，不是排最前',
  orderBy([acct('none'), acct('x', {creditExpiry: T - 1})], 'expiring'),
  ['x', 'none'],
);
check(
  '积分到期排序同样受「参与调度」分区约束',
  orderBy(
    [
      acct('off-soon', {creditExpiry: T + 1, manual_disabled: true}),
      acct('on-far', {creditExpiry: T + 9 * 86400}),
    ],
    'expiring',
  ),
  ['on-far', 'off-soon'],
);
check(
  '积分到期与令牌有效期是两个独立的键（同一批数据两种顺序不同）',
  [
    orderBy([acct('a1', {remain_seconds: 10, creditExpiry: T + 99}), acct('a2', {remain_seconds: 99, creditExpiry: T + 10})], 'remain'),
    orderBy([acct('a1', {remain_seconds: 10, creditExpiry: T + 99}), acct('a2', {remain_seconds: 99, creditExpiry: T + 10})], 'expiring'),
  ],
  [['a1', 'a2'], ['a2', 'a1']],
);

/* ── groupCounts ─────────────────────────────────────────────── */

check(
  '各状态组的条数（含 all）',
  groupCounts(pool, groupOf(GROUPS)),
  {all: 4, usable: 1, attention: 1, cooling: 1, stopped: 1},
);
check(
  '空列表时每个组都是 0（不是缺键）',
  groupCounts([], groupOf(GROUPS)),
  {all: 0, usable: 0, attention: 0, cooling: 0, stopped: 0},
);

/* ── paginate ────────────────────────────────────────────────── */

const rows10 = Array.from({length: 10}, (_, i) => `r${i}`);

check('第 1 页取前 3 条', paginate(rows10, 1, 3).rows, ['r0', 'r1', 'r2']);
check('第 2 页', paginate(rows10, 2, 3).rows, ['r3', 'r4', 'r5']);
check('total 是**全部**条数而不是这一页的条数', paginate(rows10, 1, 3).total, 10);
check('pages 向上取整（10 / 3 → 4 页）', paginate(rows10, 1, 3).pages, 4);
check(
  '页码越界 → 夹回最后一页，而不是给一张空表',
  paginate(rows10, 9, 3),
  {rows: ['r9'], total: 10, pages: 4, page: 4},
);
check('页码小于 1 → 夹到第 1 页', paginate(rows10, 0, 3).page, 1);
check(
  '空列表 → 1 页、第 1 页、没有行（不是 0 页）',
  paginate([], 1, 3),
  {rows: [], total: 0, pages: 1, page: 1},
);
check('整除时不留空页', paginate(rows10, 5, 5), {rows: ['r5', 'r6', 'r7', 'r8', 'r9'], total: 10, pages: 2, page: 2});

console.log(failed ? `\n${failed} failed` : '\nall passed');
process.exit(failed ? 1 : 0);
