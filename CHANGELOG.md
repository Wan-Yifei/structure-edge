# Changelog

## v0.108.1 - 期权采集僵死了，调度器会重启它 (2026-12-02)

12-02 SPY 期权采集 13:05:53 断线（ReadFail 10053），13:06:19 重连失败，
之后**进程活着、一行不写**，一直到 16:25 窗口关闭。三小时十九分钟的 tape
没了，这期间调度器对它 0 条日志，16:50 的 reconcile 报全天覆盖 66.4%。
**有记录的只有这一次。**（12-01 15:03–15:11 单看期权那几行很像，但那天下午
四个采集进程是一起丢的 OpenD，几分钟后整台电脑非正常重启（系统日志 Kernel-Power 41，
15:16:54 有电源键记录），是机器的问题，不是这个毛病。初版写成「OpenD 整体故障」是没核实的。）

原因是监督只问 `proc.poll()`：进程活着就 `continue`。tick 和 order book
采集器早就有「N 分钟没写库就重启」，期权这条路径没有。采集器自己的
`check_not_blind` 只在 `ticks == 0` 时触发、且只触发一次，所以盘中僵死它
永远不会管；`last_tick_time` 写了没人读。

### 改了什么

- **`_check_opt_zombie`**，挂在 `_check_option_window` 的「进程活着」分支上，
  每 15 个调度器 tick 看一次。RTH 内 5 分钟没有新成交入库 → 记一行
  `[opt US.QQQ] collector zombie (no new prints for N min) — restarting`，
  走 `_kill_opt` 再 `_launch_opt`。按 12-02 SPY 最后一笔 12:59:45 推算，
  它会在 13:05 前后触发，丢的是五分多钟而不是三个多小时（推算，没有实盘发生过）。
- **尺子是「最新一笔动没动」，不是「最新一笔多老」。** `option_ticks.ts` 是
  交易所时间，采集只要落后（活着、在写、在消化积压），最新一行就会显得很旧，
  按年龄判会把它杀掉、把积压丢掉。12-02 order book 采集就落后过 34 分钟。
  所以比的是两次查看之间最新成交时间有没有变，用调度器自己的单调钟计时。
- **只在该有成交的时候判**：交易日的 09:30 到实际收盘（半日市是 13:00）。
  盘前那段本来就稀，09:25 之后是空的。
- **看不见就不动。**「不知道」永远不会触发重启，它包括：库不存在、库读不了、
  查询超过上限，以及**按 session 键一条订阅都没查到**。最后一条是「我们没
  看见」而不是「采集没写」：键一旦和采集器写的对不上，把它当成「没成交」会让
  健康的采集整场每 5 分钟被重启一次。
- **「不知道」持续 5 分钟会报一行**（每段盲区一次，读得出之后重新计）：
  `zombie check has been unable to read the tape for N min (原因) — this
  collector is NOT being watched`。否则列改名、键写错、库被锁，都只表现为
  「什么都没发生」，检查等于悄悄关了。
- **连续 3 次重启之间一笔新成交都没有，就停手并报一行**，直到 tape 动了或
  换了一天。行情源全断、或者这把尺子看不见的原因，第四次重启也修不好，而每次
  重启都要重新选合约。
- 查询按「本 session 订阅的合约」逐个走 `(code, ts)` 索引，成本只跟订阅数有关，
  跟别的标的写了多少无关。实盘库上查询本身热态 0.2–1.5 ms（100–150 个合约）；
  连开库关库的整次调用，盘后量到 4–14 ms。

### 5 分钟是怎么来的——是判断，不是推导

两个测量从下面托住它，量的不是一回事：

**行情不会静这么久。** 三天 RTH 内最长的成交间隔（交易所时间）：

| | QQQ | SPY |
|---|---|---|
| 11-30 | 2.5 s | 2.2 s |
| 12-01 | 4.8 s | 5.5 s |
| 12-02 | 2.4 s | —（13:00 后已死）|

**但这把检查计的是「落库」停没停，上表说明不了。** 落库侧只有粗证据：
采集器自己的遥测行在 11-30 和 12-02 的 RTH 里每次采样行数都在涨（QQQ 采集那条线，各 150 个
采样，间隔最长 201 秒，0 次持平），而且是全库口径、分不到单个标的。也就是
这两天没见过 3.5 分钟以上的落库停顿，更细的不知道。

5 分钟在两者之上。没有测量说它不能更低；5 分钟漏判的代价是五分钟 tape，
误判的代价是界面卡 15 秒加重选一次合约。**行情那张表只对两只指数 ETF 成立**，
换成成交稀的标的要重新量。

### 审核里查出来、已经改掉的

- **0.25 秒查询上限原来是死代码。** 它靠 SQLite 的 progress handler 每 N 条
  VM 指令检查一次，N 写的是 5000，而这条查询总共只跑 3,300–4,900 条，一次都
  不会被调用。现在 N=100，并且有测试（上限已过 → 「不知道」），在实盘库上
  也验过会触发。它仍然**只管 CPU 侧**：卡在一次磁盘读里的查询它打断不了。
- 初版注释和这一节里有四句不成立的话（「采集器 3 分钟会自己重新订阅、该让它
  先试」「12-01 QQQ 出过同样的事」「超过 0.25 秒一律当不知道」「五十多倍」
  把行情间隔当成了落库间隔），都已改成上面的说法。

### 没解决的

- **重启会让调度器界面卡 15 秒，这是常态不是例外。** 日志里到 12-02 为止
  期权采集有 13 次停止是等满 CTRL_BREAK 超时后被 terminate 的，健康的也一样。
  两个标的同时僵死会各卡一次。
- **「停手」是当天终局。** 3 次重启后即使行情恢复、最后那个进程却没接回来，
  当天剩下的时间也只有那一行日志，不会再试。复审里指出的，打算改成停手后
  每 30 分钟再试一次。
- **调度器进程 CPU 被别的 Python 线程占满时，查询会被拖过 0.25 秒上限**
  而读成「不知道」（复审在 scratch 里量的：同进程一个死循环线程，60 次里 56 次）。
  方向是安全的——只会不判，满 5 分钟会报那一行；调度器自己的线程是间歇读日志的，
  同样条件下 150 次里 0 次，但调度器本身没量过。
- 复审另打了 17 个变异，有 3 个真的没被测试钉住：盲区计时不看是不是同一个进程、
  「不知道」的那次查看顺手清掉进度、重启计数所有标的共用。代码现在是对的，
  缺的是测试。
- **采集器启动后卡在订阅之前**（当天一条订阅都没记）现在读作「不知道」：
  会报那一行，但不会被重启。
- session 键在采集器那一侧是写死在测试里的字面量；采集器改了格式，测试不会
  红，只会在实盘上变成「不知道」然后报那一行。
- 冷缓存下这条查询在 Tk 线程上的最坏耗时没测过。
- 单个标的（而不是全库）的落库停顿上界不知道。
- kill 之后立刻 launch（0 秒间隔）没有先例；被单实例锁拒绝或夭折的话会走已有的
  退避重试路径，但没有实际发生过。
- 部分订阅掉线（最新一笔还在动）查不出来，靠 16:50 的 reconcile。
- SPY 那个进程**为什么**先卡住没查清：它最后一笔入库是 12:59:45，比断线早六分钟。

### 测试

`tests/analysis/test_option_zombie.py`，35 个。读库那部分用采集器自己的
`OptionTickStore` 建库，schema 改了会先打破测试；查询上限的测试按生产规模
（100 个订阅合约）建库，因为三个合约的查询在第一次检查之前就跑完了。

做了 24 个变异，22 个被杀：不调用检查、忽略「动没动」、任何时段都判、
读不出当成空、两道速率刹车全拆、读库不分标的、无视阈值、半日市判到 16:00、
上限检查间隔改回 5000、没查到订阅当成没成交、session 键换格式、去掉只读、
去掉重启次数上限、新成交不清计数、计数跨天、看不见的那次查看清了计数、
停手的话每次都说、盲区从不报 / 每次都报 / 第一次就报、读得出之后盲区计时
不清零、重启不计数。剩下 2 个按预期存活：两道速率刹车（按进程计时、进程年龄）
各拆一道时测试仍过，这是冗余不是漏测，写在测试的 docstring 里了。

初版里「不能写库」那条测试是在源码里找字符串，换成了行为测试：把查询换成
一条 DELETE 递给读库函数，必须被 SQLite 拒绝、行必须还在。

## v0.108.0 - 热力图回放的加载提示会跳秒 (2026-12-02)

提示本来就有,`_load_history` 一直在写 `loading 1d ...`。问题是**它不动**。

12-01 深夜一次 1d 回放被当成窗口死了,最后是拿 py-spy 才分出来的:

```
Thread 21448 (idle): "MainThread"        ← Qt 事件循环,窗口是活的
Thread 28116 (idle)
    _snapshots          (feeds/order_book_store.py)
    bucketed_snapshots
    run                 (analysis/liq_hm_window.py)     ← _HistoryWorker
```

`idle` 是 py-spy 说「不持 GIL」,不是「没在干活」——它在 C 层的
`sqlite3_step` 里。10 秒 901 次读、3.5 MB(≈90 IOPS、350 KB/s),
就是机械盘随机读的速度。

`_HistoryWorker` 的 docstring 里早就写着 **1d 冷启动回来用了 69 分钟**。
对这种长度的查询,一行不动的静态文字和一个死掉的窗口长得一模一样。
而且它写进的是 `_legend_lbl` —— **8pt、还跟颜色图例共用一个标签**,
所以它「在」但没人看见。

### 改了什么

- **`_hist_tick`,1 秒一跳的 QTimer**,显示 `loading 1d ... 3:47`。
  关键不在好看:**这个 timer 跑在 GUI 线程上,所以数字在动本身就是
  「GUI 线程没被堵」的证据** —— 这正是当时想知道的事,静态文字答不了。
- **图上一块居中的横幅**(`pg.TextItem`,`ignoreBounds`)。加载期间图上
  显示的还是**上一次的旧网格**,也就是说眼睛盯着的那块地方恰恰什么都不说。
  每跳一次重新居中一次,这样加载期间平移缩放它不会跑出屏幕。
- **超过 20 秒才追加解释**:`cold cache, reading GB off disk. Changing
  range abandons the result, but cannot stop the scan.`
  后半句是必须的 —— `_retire_worker` 只断信号、**停不掉 sqlite**。
  换个范围界面马上能用,但盘不会还给你。热查询(1d 热态 3.06 秒)
  碰不到这个门槛。
- **tick 不打印到 console**(`_set_hist_status(log=False)`)。
  一秒一行 × 69 分钟 = 4,140 行,会把采集器和行情的输出全埋了。
- 结果到了、报错了、切回 Live、关窗口 —— **四条路都停表清横幅**。

### 顺带

`_query_latest_snapshot` 的 docstring 里那句「uses a plain sqlite3
connection (no URI mode) to avoid Windows path issues」已经成假 ——
`read_only` 现在就是走 URI 的 `mode=ro`(见 v0.107.12)。当时记下的
Windows 路径担心没有发生:`Path.as_uri()` 处理盘符和空格都正常,
带 `#`、带中文的路径也测过。

### 测试

`tests/analysis/test_liq_hm_history_async.py` 加 11 条。
变异 **10/10**:秒数不动、横幅不显示、只定位一次不跟视图、结果回来不停表、
切 Live 不停表、tick 每秒打印……每一个都红在它该红的那条测试上。

中途翻过一次车:在 `__init__` 里写了 `self._hist_overlay = None`,
但 `_build_chart()` 在那之前就跑完了,那句直接把建好的 TextItem 抹成 None。
5 条测试红,已修,原因写进注释了。

**这个改动不会让 1d 变快一点。**它只是让等待变得可读。真正的慢在读路径:
`idx_obsnap_code_ts` 只有 `(code, ts)`,而 `bucketed_snapshots` 的子查询
要 `svr_bid_ts`/`svr_ask_ts`,`EXPLAIN` 里是 `USING INDEX` 不是
`USING COVERING INDEX` —— 385,010 行逐行回表,最后只留 3,878 个 rowid。
候选解是覆盖索引 `(code, ts, svr_bid_ts, svr_ask_ts)`,**只有结构证据,
没有实测**,单独开票。

## v0.107.12 - 一条连接两个线程的事务损坏,read_only 不只读,prune 换 cutoff+分块 (2026-12-02)

### 这不是 12-01 发现的新 bug,是跑了半年的老洞

`analysis/order_book_collector.py` 用**一个** `OrderBookStore`(一条 sqlite3
连接,`check_same_thread=False`)跑**两个**线程:SDK 推送线程调
`insert_snapshot`,watchdog 线程调 `prune` 和 checkpoint。两个文件里 grep
`Lock()` 都是空的。

最初是按「12-01 打印了四次」记的。**数错了两个数量级**:

```
那个 15 分钟窗口     5 行(漏了 19:57:40),不是 4
12-01 当天           101 次
有至少一次的日子      138 天,最早 2026-06-02
```

六个月、每天几十次,之所以读起来像偶发抖动,是因为**没人给它放分母**。

### 两层都坏了,不只是事务层

无锁代码两线程跑 30 次**全部抛异常**,其中 16 次是
`SystemError: error return without exception set` —— 那是 pysqlite 的对象
状态,不是事务结果。C 层的互斥量确实让每条 `sqlite3_step` 串行,但没有任何
东西让 Python 对象在**语句之间**串行。

事务层那一半好说:`execute` 和 `commit` 是两步(CPython 的 `commit()` 自己
还是两步:读 `sqlite3_get_autocommit`,再发 COMMIT),所以一个线程的 commit
能落在另一个线程的语句和它的 commit 中间。

其中 `WAL checkpoint failed: database table is locked` 还有一个**单线程**成因,
比任何交错故事都硬:旧 `prune()` 只在 `if deleted` 时提交,**删 0 行的周期
就带着打开的写事务返回**,下一次 checkpoint 一头撞上去。对着 git HEAD 复现:

```
旧:prune deleted=0 → in_transaction True  → database table is locked
新:prune deleted=0 → in_transaction False → (0, 12, 12)
```

### 改了什么

- `OrderBookStore._lock = threading.RLock()`(可重入:`prune` 的枚举和删除嵌套)
- 新增 `_write()` 上下文管理器:**持锁 → yield → commit,全在一个 `try` 里**。
  `commit()` 在全类只出现这一处。
  **commit 一开始写在 `try` 外面** —— 那样 commit 自己失败时会跳过 rollback、
  把打开的事务交给下一个写方,正是这个守卫要消灭的形状。审计查出来的,
  当时没有任何测试钉它。
- 新增公开的 `checkpoint(mode)`,带 mode 白名单,返回 SQLite 的三元组
- `analysis/order_book_collector.py` 改调 `store.checkpoint("PASSIVE")`,
  不再伸手进 `store._con`
- **`read_only=True` 现在真的只读**:`sqlite3.connect("<uri>?mode=ro", uri=True)`。
  旧代码两个分支调同一个 `connect`,`read_only` 只是跳过建表 —— 通过这样一个
  store 执行 `CREATE TABLE` 会**成功**。
  (`PRAGMA query_only` 在新旧两边都读 0,**没有区分力**,别拿它当证据。)
  行为变更:文件不存在时抛异常,不再静默建空库。8 种真实启动顺序都测过,
  包括孤儿热 WAL 和 `-shm` 被删。

### prune:cutoff + 分块

旧写法让 SQLite 走完该 code 的每一条索引项,逐条去探一个 137 万 rowid 的
名单(两个 code 合计 2.75 秒,每 60 秒一次,全程持锁)。

现在先定 cutoff 再按区间分块删:

```sql
SELECT ts, rowid ... ORDER BY ts DESC, rowid DESC LIMIT 1 OFFSET ?   -- cutoff
DELETE ... WHERE rowid IN (SELECT rowid ... WHERE code=? AND (ts,rowid) <= (?,?)
                           ORDER BY ts LIMIT ?)                       -- 每块
```

**`<=` 不是 `<`。**`LIMIT 1 OFFSET keep` 落在**第一条该删的**行上,不是最后
一条该留的;用 `<` 会多留一行。拿旧 SQL 原文当参照实现逐 rowid 对比:
`<` 在 60 组里错 45 组,`<=` 零错。(审查独立跑了 1068 组,378 vs 0。)

**外层锁去掉了。**它横跨整个循环,留着的话分块纯属摆设。现在枚举取一次锁,
每个 chunk 在 `_write()` 里各取一次。

**这不会让 prune 变快。**删一行必须摸到那一行自己的表页,那些页是 6.7 天前
写的、散在 7 GB 文件里的机械盘上(实测 3.3 ms/行),5 秒里有 2.6 秒是这个,
**任何 SQL 写法都省不掉**。变的是谁在等:推送线程的最坏单次等待,不是总时长。

还有一个不只是卡顿的损害:handler 在调 `insert_snapshot` 前一行取 `ts`,
所以 prune 期间被 SDK 排队的推送是在**回调真正跑起来**时才打戳。队列爆发式
泄流,相隔数秒的 book 就被压进几十毫秒。拿不受本机阻塞影响的服务器钟当尺子:

```
                  n     中位    p90     max
prune 后 0-6 s  1301   0.17s  3.92s  11.50s
+30 s 对照       770  -0.01s  0.12s   0.32s
```

两个 code 差 0.01 秒(11.50 / 11.49),正是共享一把锁该有的样子。
`ts` 是索引列、是热力图区间查询的键、也是 prune 自己的排序键。

### 实盘证据,带分母

补丁版从 2026-12-01 23:56 起跑。一个 watchdog 周期算一次曝光:

```
12-01 23:00 .. 12-02 02:00          105 周期,  0 次错误
基线 11-15..11-30 的 23/00/01 点   1,637 周期, 128 次 = 7.8%/周期
```

P(105 个周期全干净 | 基线) = **2e-4**。过去两周每个同样的夜窗都有错
(11-15 的 11 次、11-26 的 17 次、11-29 的 13 次……),只有 12-01 是 0。
窗内写入量(每周期删 415-421 个快照)和出错的 19-20 点同量级,
**「夜里安静」解释不掉**。

**checkpoint 那半句不算证据**:窗内只有 10 次 checkpoint,历史失败率 6.4%,
P(全干净) ≈ 0.52。n=1 个窗口,代码变更和进程重启仍然绑在一起(弱绑定:
这个 bug 不累积,而那 138 天里天天重启天天复发)。样本外要等下一个完整 RTH。

### 测试

`tests/feeds/test_order_book_store_threading.py`(32 条)把不变量钉在**连接**
这一层:`_LockWatch` 代理默认拒绝,只放行 `select`/`explain`,其余一律要求
持锁。它曾经按动词开头判断,结果 7 条探针语句漏掉 6 条
(`DELETE\n FROM`、`INSERT\tINTO`、`VACUUM`、`PRAGMA`、CTE-DELETE……)。

`tests/feeds/test_order_book_prune_cutoff.py`(26 条)拿旧 SQL 原文当参照
实现,7 类表形状 × keep 0..n+2 逐 rowid 比;并发那条量的是**最大单次插入
等待 < 0.6 × prune 时长**,带一条反向对照。

**花名册那条测试挡住的是「悄悄加」,不是「不加锁」** —— 把新方法填进
`_READERS` 一行就绿。这一点写进了模块 docstring,因为它的第一版承诺过头了。

变异:prune 8/10、store 13/17,存活的全部在文档里写明理由。
其中一条曾经是**假击杀**:P3 的变异文本是语法错误,模块根本没导入,
全部测试在收集阶段 error,脚本数到 0 条 FAILED 却报 KILLED。
两个脚本现在都带守卫:`rc != 0 且 0 条 FAILED 且无 HUNG` → 报 NOT RUN。

## v0.107.11 - 热力图吸收气泡的默认 MinΔ 从 6000 降到 2000 (2026-12-02)

两处同步,和 v0.89.3 把它从 500 提到 6000 时改的是同样两处:

```
config/viewer_qt.toml:118      absorb_min_vol = 2000
analysis/viewer_config.py:136  "absorb_min_vol": 2000
```

**这个旋钮不按标的分。**QQQ 和 SOXL 共用一个值,所以这次改动 SOXL 也跟着变。
12 月起主做 QQQ、SOXL tape 已归档,所以接受这个副作用;真要分开得新加一张
按 code 查的表,并决定「手调过的值在切标的时要不要被覆盖回默认」。

和 v0.89.3 一样,**没有测量支撑「2000 比 6000 更准」** ——
`project_absorption_inverted` 记的结论仍然成立:吸收标记单独用没有边缘。
这只是把门槛调到 QQQ 的量级上,不是一个关于准确度的主张。

注意 MinΔ 是**按列**算的:1 秒列宽下 2000 已经偏松,1d 回放(列宽 22 秒)
同一个数字会宽得多。状态栏那句 `raise it for wide buckets` 说的就是这个。

## v0.107.10 - 热力图底轴也装上 tick 守卫,守卫搬进 analysis/qt_axis.py (2026-12-01)

v0.107.4 给主图装的那条守卫生效了,**而它把画图的活推给了另一个窗口**。
2026-12-01 上午整场探针(`scripts/viewer_probe_20261201_am_complete.log`)
的收尾读数:

```
LiqHmWindow/PlotWidget#1   frames 36,678   invalidating 27,271 (74.4%)
TradeViewerQt/chart        frames 17,601   invalidating    301 ( 1.7%)
```

主图从改前的 92.5% 掉到 1.7%,**v0.107.4 那条可证伪预言兑现了**。
同一次读数的逐轴明细把 27,271 次里的 **27,269 次**单独记在
`LiqHmWindow/PlotWidget#1/plot1/bottom` 一条轴上 —— 现在画得最多的是
热力图,而它的 `setTicks` 没有守卫。

### 主图能跳过的理由在这里不成立

主图跳 98% 是因为 tick 列表几乎不动(`len(klines)` 整场 2701/2702)。
热力图完全相反:`_add_column` 一满就 `pop(0)`,**固定下标上的 datetime
每帧都不同** —— 比时间戳的守卫一次都不会触发。

能重复的是**标签**(`strftime("%H:%M")`),只有列跨过整分钟才变;
而 `_render_timer` 按 `_RENDER_COALESCE_MS = 100` 每 100 ms 烧一次,
**和有没有新列到达无关**。两个速率互相独立,这就是全部的机制。

真窗口实测(History 720、Col(s) 1,600 次 render):

| | 真实 setTicks | 失效率 |
|---|---|---|
| 无守卫 | 600 / 600 | 100.0% |
| 有守卫 | 5 / 600 | 0.8% |

### 两处收回

1. **「91.9%,而且 Col(s) 不影响这个数」收回。** 它来自一份**每列算一次
   render** 的仿真,分母从一开始就是错的 —— 窗口的 render 由 100 ms
   的 timer 驱动,和列无关。在那个错口径下把 Col(s) 扫全程,
   12 和 60 给的是 **0.0%**;1 和 5 相等只是 `max_cols=720` 下的算术
   巧合,不是原注释写的「十个标签同时翻、两个效应抵消」。
   真正不随 render 速率变的是**推送的绝对次数**:同一段里
   1 / 5 / 10 / 20 renders-per-column 都是 106 次,变的只有分母。

2. **v0.107.4 里引用的那个 null bench 不存在。** 当时写的是「同样的冗余
   `setTicks` 从热力图窗口拿掉过一次,实测差异不超过 bench 自身噪声」,
   引 `test_axis_cache.py::test_the_time_axis_under_real_renders` 为据。
   复核发现它用的 fixture `_code=""`、`_col_ts` 为空、`_bin_size=0.0`,
   `_render` 第一行就 return —— 10 次调用产生 **0 次 setTicks**,
   断言是 `0 <= 12`,恒真。它从来没测过它 docstring 说的那件事,
   **既不能当「测过了」,也不能当反对这次改动的证据**。
   本次把它的 fixture 补齐,断言改成守卫生效后的行为。

### 不声称的事

- **省多少毫秒没测。** 分子是实测的(600 次 render 去掉 595 次冗余失效,
  且这条路径上没有别的失效源),但单价未知,唯一的标定
  `+3.88 ms`、区间 `[-2.04, +7.12]` **跨零**。正确说法是
  「**没有被证实有收益**」,不是「变快了」。失败模式是退回改前的行为,
  不是出错。
- **和当天盘中报的热力图卡顿没有建立因果。** 卡顿期的主导信号是渲染率
  从 120/min 塌到 34/min;90 秒 651 样本的 py-spy 里主线程占 77.1%,
  最大一块 `_draw_heatmap_overlay` 含子树 18.9%,**没有单一凶手**,
  轴守卫不在那张表的前列。这次改的不是那件事。

### 事先写死的验收条件

下一场探针跑完,`LiqHmWindow/PlotWidget#1` 这一行的 invalidating share
**必须从 74.4% 掉到个位数**。掉不下去就说明 74.4% 另有主因,
上面整段推理**成段回收**,不是打补丁。

### 改动

1. 新文件 `analysis/qt_axis.py`,`set_ticks_if_changed(axis, levels)`。
   本体从 `TradeViewerQt._set_ticks_if_changed` 整段搬过来。单独成模块
   是因为两个调用方不在同一层:`trade_viewer_qt` import `liq_hm_window`,
   反过来不行,谁拥有它都会逼另一边向上 import。复制一份三行守卫
   等于埋一个必然漂移的分叉。
2. `trade_viewer_qt.py`:`_set_ticks_if_changed = staticmethod(...)`,
   类属性这个名字保留,7 个调用点和既有测试一行没动。
3. `liq_hm_window.py:~2489`:唯一那处 `setTicks` 改走守卫。
4. `tests/analysis/test_liqhm_tick_guard.py` 新增(12 条)。
5. `tests/analysis/test_xaxis_tick_guard.py` 补 2 条,见下。
6. `tests/analysis/test_axis_cache.py` 的空测试补齐 fixture。

### 补的两条测试,和它们堵的洞

审查翻出一个**之前没人瞄过的变异活着**:把守卫从「比整个 levels 列表」
改成「只比标签」,**44 条测试全绿**。它不是等价变异 ——
`_set_xaxis_ticks` 往六个子图推的是
`pos_only = [(i, "") for i, _ in ticks]`,**标签全是空串,信息只在位置上**。
而在热力图窗口里两种比法行为恰好相同,所以这个洞只能从主图那侧堵:

- `test_positions_moving_under_identical_labels_still_pushes` —— 直接形式。
- `test_a_restep_that_moves_every_tick_pushes_all_seven` —— 端到端形式:
  `step = max(1, n // 10)`,100 根 bar 的 tick 落在 0,10…90,
  110 根落在 0,11…99,**十个 tick 一个都不在原位,而十个标签一字不差**。
  只比标签的守卫会把七条轴全部跳过,主图的可见时间标签会钉在错的 bar 上。

另外 `test_the_tick_count_stays_near_ten` 收回了一半说法:原 docstring 说它
守着 step 公式,但 fixture 里 `n == max_cols == 120`,`max(n, max_cols)`
的三种写法读出同一个数,**根本不可区分**(三个变异都活着)。
补了 `n < max_cols` 和 `n > max_cols` 两条,期望值**全部手写**,
不复用被测代码自己的表达式。

变异 **9/9 全杀**(守卫 4 条、两个调用点各 1 条、step 公式 3 条)。

## v0.107.9 - option_ticks.db 的保留策略逐表写明,默认永不删 (2026-12-01)

Convexity ladder(`TODO.md` 1230 行)动工前先补的一条机制。要防的失败是
**将来有人往 `_SETUP_SQL` 加一张表(`ladder_flow` 就是下一张),忘了决定它的
行留多久**。今天这件事结局是好的,但**是巧合**:旧的 `prune_before` 把
`option_ticks` / `option_greeks` 两个表名写死在 SQL 里,够不到第三张表。

### 默认往哪边错

**没分类的表 = 一直长大**,不是「跟着一起删」。前者在文件大小上看得见、
随时可补救;后者已经把行丢了,而**期权 tape 不可重采**(`get_rt_ticker`
每合约最多回 1000 笔,没录到的那一场就是没了)。

`prune()` 只遍历 `_RETENTION` 这张映射,**不遍历 `sqlite_master`** ——
所以没登记的表不是「被放过」,是从这个循环里**根本够不到**,
没有哪种写法能误删它。

### `Retention` 是个 dataclass,不是 `int | None`

```python
@dataclasses.dataclass(frozen=True)
class Retention:
    days: int | None        # None = 永不删
    column: str | None      # 按哪一列判龄
```

两个理由:

1. **`column` 不是装饰。**`option_ticks` 带**三个**时间戳(`ts` / `recv_ts` /
   `feed_ts`),而八张表里有六张一个都没有,用的是 `session` / `recorded` /
   `checked_at` / `first_seen`。按错的列剪,删掉的是错的行,而所有行数看起来
   都还合理。
2. **ladder_flow 根本不按天剪。**TODO 要的是「按**场**算、且只剪有 PASS 记录的
   session」。`int | None` 里唯一写得出来的是 `"ladder_flow": 14` —— 测试全绿、
   策略完全不是一回事。往 dataclass 上加字段不会掀翻枚举测试,把
   `int | None` 加宽会。

### 行为一个字没改

`option_ticks` / `option_greeks` 都是 60 天按 `ts`,和改之前
(`prune_before(_RETENTION_DAYS)`,`_RETENTION_DAYS = 60`)完全一致;
另外六张表本来就没被删过,写成 `Retention(None)` 也是原样。
**60 → 14 是策略决定,不是「把策略显式化」的一部分**,没有搭车。

`TestNothingDeletedTodayChanged` 把这句话变成可检验的:拿本地写的 60 天 cutoff
对照,不是拿被测代码自己算的期望值。

### 顺手修掉的一个真 bug

`prune` 的调用点在 `option_tick_collector.py` 的 **`finally:` 块里**,
后面紧跟着 `checkpoint()` / `store.close()` / `lock.close()`,**中间没有 try**。
那里抛异常的后果不是「表长大」,是 **WAL 不合并、库不关、锁文件泄漏**,
而且会**把送它进 finally 的那个原始异常顶掉**。现在包了 try。

### 测试(26 条)

`tests/feeds/test_option_retention.py`。关键的一条是
`TestAnUnregisteredTableIsLeftAlone` —— 它是**唯一真正碰到「没登记的表」**的测试。
另外几条全都只在 `_RETENTION` 的八个键上跑,没有一条能发现「循环改成遍历
`sqlite_master` 并 `.get(t, 60)`」这种把默认翻过来的写法。

`TestTheWindowIsPerTable` **对测试自己注入的映射跑,不对生产值跑**。
生产里只有一个非 None 的窗口(两张表都是 60),所以「把 A 表的窗口用在 B 表上」
这个 bug 和正确实现**逐字节相同**,拿真实值怎么断言都看不见。
为此 `prune()` 多了两个只给测试用的参数:`retention`(注入映射)和
`now`(把一行精确放在 cutoff 上,否则 `<` 和 `<=` 不可证伪)。

`TestTheArchiveScriptKnowsTheSameTables` 断言
`set(_BY_CODE) | set(_BY_UNDERLYING)` 等于全部表。今天就是绿的,成本一行,
但它抓的后果**比 prune 漏登记严重一个量级**:一张表登记成可剪、却没进归档脚本
= 先剪后无备份 = 真正的静默丢数据。

`TestGreeksOutliveTheTicksTheySign` 把 TODO 那句「greeks 必须比 ticks 活得久」
从待决项变成被守住的空位:今天 60/60 直接绿,有人把 greeks 调到 14 立刻红。

**变异 9/9 全杀**,包括把默认翻成「遍历 sqlite_master 并 `.get(t, 60)`」、
一表的窗口套到另一表、按错列、`<` 改 `<=`、以及**丢掉 `commit()`**
—— 最后这条原本抓不住,因为每条测试都从做 DELETE 的那同一个连接读回去,
未提交的改动在那里是可见的;补了一条关掉再开的测试才抓住。

变异表里原本有一条 M6「删掉 `NOT LIKE 'sqlite_%'`」**已删除**:新建库里
一张 `sqlite_%` 表都没有(没 AUTOINCREMENT、没跑过 ANALYZE),
那个变异体和原实现返回同一个集合,**不是难抓,是不存在差异可抓**。

### 还没做的

- **ticks 的 60 天要不要降到 14** —— 纯策略,会真删掉 46 天**无法重采**的
  期权 tape,归档脚本是唯一退路。待定。
- **prune 没有标的维度**,对「剪掉了一个已停采、但还没归档的标的」零判别力。
  `scripts/archive_option_symbol.py` 存在就是为了这个洞,本次没动它。
- **线上库的漂移**(有人手工建表、迁移留下的中间表)这条测试覆盖不到 ——
  它量的是 `_SETUP_SQL` 建出来的表集合。兜底靠的是「没登记的表够不到」这条性质
  本身,不是靠扫线上库。

## v0.107.8 - Opt Δ-Flow 悬停测试不再被落地的拉取抹掉 (2026-12-01)

`test_opt_flow_view.py::TestTheOptionRowHasAHoverReadout` 长期有一条红的,
而且**挂的那条会随运行顺序换人**:单跑它过,整文件跑挂 `Cumulative` 那条,
和别的类配对跑挂 `covered bar` 那条。产品代码没问题,是测试自己的时序。

### 谁抹掉了它

`_hover` 原来的顺序是「塞 `_oflow_arr` → `show()` → `processEvents()` → 移鼠标」。

勾 Cumulative 会走 `_on_indicator_toggle`,没有缓存帧时顺手发一次期权拉取。
**那次拉取就在 `processEvents()` 里返回**并触发 `_render`,而 `_render` 先
`_clear_opt_flow_items()` 把 `_oflow_arr` 清成 None、`_draw_opt_flow` 只从
`_opt_flow_data` 回填 —— 测试手工塞的 400 个数没了。

于是 `_on_mouse_move` 走 else 分支,label **保留上一次 hover 的文字**。
两个 arm 都用 3000.0,文字一模一样,所以只有缺的 `Σ` 露了馅。

用一个 pytest 插件把每次 `_render` 前后的 `_oflow_arr` 打出来坐实的,
那条测试里三次重绘,第二次就是落地的拉取干的:

```
[test_the_cumulative_toggle...] _trigger_opt_flow_fetch  before = len 400
[test_the_cumulative_toggle...] _render  before = len 400  <- _redraw:4863
[test_the_cumulative_toggle...] _render  after  = None
```

### 改法

手工塞的数组挪到**最后一步** —— `processEvents()` 之后、`_on_mouse_move`
之前,中间不留事件循环。只动 `_hover` 这一个 helper,产品代码一行没碰。
不能靠 fixture 里停 timer:这次的拉取是勾选框触发的,不是 timer。

### 测试

之前失败的五种跑法全过(整文件、单独这个类、四种两两配对)。

变异 4/4 全杀 —— 怕的是「挪完之后它为新的错误理由变绿」,所以专门确认它还能抓:
`tag` 写死空、读数块不跑、NaN 守卫永真、正号不加,四条都让这个类红。

`tests/analysis` 全套 **2013 passed, 0 failed**,第一次全绿。

## v0.107.7 - 热力图切历史区间不再冻住窗口 (2026-12-01)

热力图的 History 下拉框切到任何非 Live 的区间,`_load_history` 都把那次
sqlite 查询**同步跑在 Qt 主线程**上,整个窗口死掉 —— 不重绘、不能平移、
也点不回 Live。查询搬进 `_HistoryWorker(QThread)`,查完之后的全部绘制
原样搬到 `_on_history_ready` 回调。

### 代价有多大

几乎全在页缓存上。30m 冷查 78–139 秒、热查 0.4 秒 —— 这两个数是**上一轮
会话测的,这次没重测**。

长区间**没有干净的冷查数**:1d 跑了 69 分钟、All 跑了 98 分钟才回来,
但两次都有另一条扫描在压同一个文件。**那是「有争用的机器上的上界」,
不是预设的代价,别照着引用**(78–139 秒当初出问题就是这么出的)。

### 线程化只有在阻塞那段放 GIL 时才有意义

它放。sqlite3 在自己 step 的时候放开,后面 `_snapshots()` 那段纯 Python
的 `json.loads` + 建 dict 只在解释器 switch interval 之间拿着。
(QQQ 实测中位:近窗口 **120 个/快照**,往回走到更旧的数据是 **约 172**。)

量的是 GUI 线程上 20 ms QTimer **两次 tick 之间的间隔** —— 「卡死」说的是
最长那一次停顿,平均率会把它藏起来。加了 idle 对照臂,因为 Windows 上
20 ms 定时器本身就跑不满:

| 预设 | bucket | 列数 | 查询 | idle MAX | worker 线程 MAX | 主线程 |
|------|--------|------|------|----------|-----------------|--------|
| 30m  | 1      | 1,808 | 0.25 s | 21.5 ms | 26.1 ms | 0 tick |
| 6h   | 6      | 3,602 | 1.03 s | 21.7 ms | 40.4 ms | 0 tick |
| 1d   | 22     | 3,878 | 3.06 s | 21.4 ms | 54.7 ms | 0 tick |
| All  | 142    | 2,139 | 9.05 s | 21.7 ms | 29.4 ms | 0 tick |

worker 臂**四档都没有一次超过 100 ms 的停顿**。「0 tick」不是简写:
主线程臂那**一个**空洞就是整条查询 —— All 上是 **8.8 秒**,这正是被拿掉的东西。

真正封住 Python 那半段的不是冷热,是 **`MAX_HIST_COLS = 4000`**:因为
`bucket > span / 4000`,任何区间、任何 Col(s),列数都严格小于 4000。
**最宽的预设是 1d(3,878 列)而不是 All** —— All 自己粗化到 142 秒一桶、
只回来一半的列 —— 所以这个上界是在 1d 上被真正撑到的。

### 并发与过期结果

- 查询在飞时**不禁用下拉框**。那是用户唯一的逃生口,而且现在窗口不卡了,
  随时能点回 Live(走 `_reset_grid`,会退休 worker)。
- 同一段 replay 内用 `_hist_reload_pending` 串行化,不会三条扫描一起压
  同一个 7.6 GB 文件。
- 过期结果由 `_retire_worker` 里的 disconnect 丢掉,没有别的机制。

### 顺带更正(五条都是我自己写错的)

1. **我先写了一个 generation 计数器,是死代码,已删。** 变异测试里「删掉
   generation 检查」活了下来 —— 说明那两条「过期结果被丢掉」的测试证明的
   是 disconnect,不是计数器。去测了真问题:worker 线程 emit → 主线程在跑
   事件循环前 disconnect → 再跑循环,对照 **200/200 送达、disconnect 后
   0/200**。每条推进路径要么退休 worker、要么置 `_hist_reload_pending`,
   计数器永远触发不了。
2. **第一版 GIL 探针测错了引擎** —— 拿 DuckDB 测的,而
   `feeds/order_book_store.py` 是 sqlite3。
3. **「6h 预设冷查 171 秒 / 21,606 列」口径错了。** 探针写死 `BUCKET = 1`,
   而 worker 自己算的是 `max(col_secs, span // MAX_HIST_COLS + 1)`,6h 是
   bucket=6、约 3,602 列。171 秒那次是比预设重 6 倍的压力配置,不能当成
   「6h 预设的代价」引用。93.1% 和那一次约 200 ms 的停顿同属这个配置,
   真实预设下都不出现(四档实测 rate 都在 99% 以上)。
   探针现在从 `max(col_secs, span // MAX_HIST_COLS + 1)` 推导 bucket,不再写死。
4. **「~290 dicts a snapshot」是错的**,QQQ 实测中位近窗口 120、更旧的约 172。
5. **「列数最大的是 All」也是错的**,是 1d。

### 已知未修(不是这次引入的)

- **`One scan at a time` 跨 Live 往返不成立。** `_retire_worker` 只
  disconnect,**停不了 sqlite**,所以「30m(冷)→ Live → 1h」会留着第一条
  扫描再起第二条。要真取消得从退休路径调
  `sqlite3.Connection.interrupt()`,但它和 worker 自己的 close 有竞态
  (SQLite 官方文档原话是 "bad things will likely happen"),要加锁才安全。
  这次没做;注释已改成说实话。
- **`TODO.md:572` 那个 `latest_ts` bug 原样搬进了 worker**:取的是库里最新
  一行,所以非交易时段任何区间回放都落到隔夜段。这次改动让这个坏行为**更
  好用了**(窗口不再冻住),显示的东西还是错的。

### 测试

`tests/analysis/test_liq_hm_history_async.py`,22 个。
`test_liq_hm_snap_buffer.py::test_a_replay` 改成等回调。

变异 **14 个全部被抓**。其中 5 个是审出来补的:
第一版的 `_Store.bucketed_snapshots` 只记 `(线程, bucket)`,把
**code / start / end 整个扔掉**,于是「每个预设都查全部历史」「写死标的」
「两边的 clock pad 都丢掉」「不停 live feed」四个变异全部活着走过去 ——
和之前抓到过一次的「bucket 下限忽略 Col(s)」是同一个形状:没有一条测试在
看 worker 到底问了什么。

## v0.107.6 - Range 足迹被 11 笔印子撑爆,以及一条没拆干净的同步 (2026-12-01)

选区切到 Range 之后,逐笔足迹面板的 Y 轴跨 610–670,而选区里六根 4H
蜡烛只跨约 13 个点,真实分布被压成顶上一条。

### 病根一:Range 路径从来没传过边界

`_fit_profile_y` 取 `min(prices)` 到 `max(prices)`,**没有任何离群保护**。
保护在上一层 `_draw_tick_profile`,而且只在调用方传了 K 线上下沿时才跑:

```python
if y_lo is not None and y_hi is not None and prices:
    eps = max((y_hi - y_lo) * 0.01, 0.001)
    prices = [p for p in prices if y_lo - eps <= p <= y_hi + eps]
```

单根 K 线那条路径一直传;`_show_range_tick_profile` 什么都没传。

实测 2026-11-30 QQQ:当天 **516,073 笔**成交,落在 640–668 之外的只有
**11 笔** —— 6 到 60 股的 `ODD_LOT` 和 `AVERAGE_PRICE`,最低 612.82、
最高 671.19。万分之零点二的成交定了整条轴。

**按价格挡而不是按成交类型挡**:当天区间内的成交里 **367,323 笔也是
`ODD_LOT`**(QQQ 零股本来就是多数),类型说明不了一笔成交该不该算进来,
成交位置才说明得了。

### 病根二:`7a868a1` 没拆干净

`7a868a1`(2026-10-24,「逐笔 profile 按自己的柱子缩放,不再同步主图 Y」)
只拆掉了两条**绘制**路径里的同步,`sigRangeChanged` → `_on_main_range_changed`
这个连接留了下来,里面照样每次平移/缩放都
`self._tick_profile_widget.setYRange(ylo, yhi)`。

于是两套机制同时在,**谁最后跑谁说了算**:刚重建完是面板自己的拟合,
一动主图就被主图的 Y 盖掉。病根一的修法如果不连这条一起,
下一次平移就被抹掉。已移除;该槽位保留它真正在做的事
(`_autorange_cumulative_subplots`,CVD 曲线会走出自己的窗口)。

### 顺带更正

我第一次回答这个现象时说「足迹没和主图同步,而且是故意的」。**前半句错**:
同步还在,只是在另一条路径上。拆得不彻底和「故意不做」看起来一样,
直到你去数连接。

### 走过的两个死胡同

- 「混进一笔脏成交」—— 查 20:00 ET 之后的 5,223 笔,全在 657.13–663.75,
  **不成立**。
- 「选区拖太宽盖到低价 K 线」—— 最左那根 4H 的 L 是 653.39,**也不成立**。

是全天任意时点的离群印子被 4H 桶一起捞了进来。

### 测试

`tests/analysis/test_range_profile_bounds.py`,9 个。第一版里
`_y_span` **自己重写了一遍 eps 过滤**,所以把生产代码里的过滤删掉它照样全绿 ——
审出来的,已改成走真正的 `_draw_tick_profile`。三个变异都验过:
去掉 `y_lo/y_hi` 挂 2 个,关掉 eps 过滤挂 2 个,把主图 Y 同步加回来挂 1 个。

另外写了个守卫又自己删掉:`max(0, i0)` 看着该有,但 `_rebuild_range_profile`
已经夹过、`_on_tick_size_toggle` 用 `i0 >= 0` 挡过,而且负数在上面
`keys[idx]` 就先 KeyError 了 —— 够不着的代码,配一条描述不存在场景的注释。
留了一个测试记这件事,而不是留那段代码。

## v0.107.5 - 探针打出平均数背后的原始计数 (2026-11-30)

周期读数里有两个量是**在不断增长的分母上取的平均**,而且只打到 0.1 精度:

```
per invalidating frame  3.9 axes;  mean exposed  95.0% of the viewport
```

读数本身是累计的,所以要还原某一段 300 秒的值就得拿两个**四舍五入过的**
平均数相减,再按分母放大。11-30 那场里一段就这样算出了 **20.48 轴/帧** ——
一个探针从未见过的数。

两份都打 `3.9` 的读数(分母 26,220 和 26,745),对那 525 帧区间的约束是
**[−1.14, 8.94]**:比这个量的全部取值范围还宽,下界还是负的。

### 改动

每个视图多打一行:

```
raw: dirty_axes 101,212  area_sum 26935.41  area_n 28,340
```

`frames` 和 `invalidating` 本来就是精确整数,补上这三个之后,
分段相减就是精确的。运行时没有任何东西读它。

### 测试这一节是审出来的

第一版新测试有两个断言**什么都没证明**,两个变异都活了下来:

- `dirty_axes` 在拿 **0 比 0** —— 用的 `_plot()` 从不调 `cache_grid_axes`,
  没有轴处在 `DeviceCoordinateCache`,计数器全程为 0。
  把生产代码里那个值写成字面量 `0`,42 个测试照样全绿。
- `area_sum` 和 `area_n` **分不开** —— 离屏 `repaint()` 暴露整个视口,
  每帧的 `_exposed_fraction` 恰好 1.0,两个数永远相等。
  把 `a_sum` 换成 `float(a_n)`,也全绿。

改成用真正缓存过的 plot(`assert cache_grid_axes(...)`)加一次部分重绘
`repaint(QRect(0, 0, 120, 90))`,并且**在断言计数器之前先断言这两个前提
成立**(`_dirty_axes > 0`、`area_sum < area_n`)——
fixture 将来再退化成恒等,会直接报错而不是假装通过。

同一个坑的第四次(见记忆 `feedback_control_without_power`):
**拿一个量证明「A 和 B 一样」之前,先确认它在不同的时候真的会不同。**

## v0.107.4 - X 轴刻度:内容没变就别重设 (2026-11-30)

pyqtgraph 的 `AxisItem.setTicks` 是**无条件**的(`AxisItem.py:1066`):
`_tickLevels = ticks; picture = None; update()`。推一份和轴上现有内容
完全相同的列表,照样把缓存的绘制丢掉、照样排一次重绘。

而 `_set_xaxis_ticks` 每次 `_render` 都对每根可见的 bottom 轴推一遍。

### 11-30 那场探针量到的

```
Chart rendered            26,431 次
chart 视图 invalidating   26,220 帧   (99.2%,一一对应)
四根 bottom 轴的绘制      100,499 / 101,212 = 99.3%
```

同期 `len(klines)` 全程在 2701/2702 之间跳、`step` 恒为 270 ——
**98% 以上的推送传的是同一份列表**。

### 改动

新增 `_set_ticks_if_changed(axis, levels)`,内容相同就不调 `setTicks`。

比较的是**轴自己的 `_tickLevels`,不是窗口上存一份影子**。影子会在任何
其他地方设过 ticks、或者某个子图中途被打开(错过了一次推送)之后脱节,
而脱节的失效模式正是 `_set_xaxis_ticks` docstring 里记的那个
v0.44.0–v0.45.2 DCVD bug:轴悄悄回落到 pyqtgraph 的自动刻度,
在该显示时间的地方标原始 bar 序号。

`_tickLevels` 是 pyqtgraph 的私有属性,用 `getattr(..., None)` 兜底 ——
将来若被改名,行为退化成「每次都推」,也就是改之前的样子。

### 省多少,**还没测**

同样的冗余 `setTicks` 曾经从热力图窗口里拿掉过一次,
**实测差异不超过 bench 自身噪声**(记在
`tests/analysis/test_axis_cache.py::test_the_time_axis_under_real_renders`,
当时是记录而不是修)。可能有差别的是数量不是性质:热力图只有一根时间轴,
这个窗口有四根,而带网格的轴 boundingRect 会和视图并起来、
整片图区重放一次 picture。**这是「有理由期待更多」,不是「已经测到」。**
下一场探针跑完才能写收益。

### 顺带更正

探针收尾读数出来后我先报过「主图 92.5% 的失效帧说明轴缓存不划算」,
并拿 `~27%` 当第二把尺子。两处都要收回:

- 我把 **7.5% 的干净帧**去比 **87.9% 的失效帧阈值** —— 两个不同的量。
  正确比法是 92.5% > 87.3%(按本场轴构成重算)。
- `qt_axis_probe.py` docstring 里的 `~27.0%` **复现不出来**:
  按它自己写的 0.93 ms / +3.88 ms 算是 19.3%。
- loss 项 **+3.88 ms,区间 [−2.04, +7.12] 跨零**,全场净效应
  **−82 秒 到 +51 秒**,符号未定。**不能说缓存在亏。**
- 探针 docstring 「a crosshair move exposes a sliver」这条理由在本应用
  **是错的**:实测 `mean exposed` **95.0%**,Qt 在交付 paintEvent 前把
  update region 并成 bounding rect,十字线两条线一交叉就是整个视口。
  模块拒绝给 verdict 仍然对,但理由该换成 loss 项本身跨零。

## v0.107.3 - Zero Gamma 不见了的时候,说清楚是哪一种 (2026-11-30)

`zero_gamma()` 有三个 `None` 出口,返回的都是同一个裸 `None`;
`trade_viewer_qt.py:6419` 是个没有 `else` 的 `if zero_gamma is not None`。
于是三种**完全不同的世界状态**在屏幕上长得一模一样 —— 而且和「链还没拉到」
也长得一模一样。这一条就是因此被误诊过两次。

### 真正会每天发生的那一种

到期日收盘之后,`_t_years` 按设计返回 NaN,`dropna` 把整个 frame 清空,
`zero_gamma` 返回 None。**而墙和 `net_gex` 用的是券商自己的 gamma,
根本不碰 T**,照常返回数字。

结果:fetch 报成功,状态栏写 `options: updated HH:MM:SS`,墙照画,
**只有 Zero Gamma 那条线自己消失**。半日市(13:00 收盘,如 11-27)
提前三小时发生同样的事。

### 改动

`zero_gamma_detail(df) -> tuple[float|None, str]` 承载原来的函数体并多给一个
原因;`zero_gamma(df)` 变成薄包装,所有旧调用方不动。四个出口实测:

```
真实链          (650.60, '')
无 IV           (None, 'no contract carries an IV')
到期已收盘      (None, 'expiry already closed')
只有 call       (None, 'no crossing in $633-$900')
```

`build_gex_stats` 多一个 `zero_gamma_note` 字段,**只调一次** detail
(调 `zero_gamma()` 再调一次 detail 会把整遍 BS 网格搜索重跑一次)。

CLI 原来那句 `none in range` 替三种状态背了锅,现在打真实原因。顺带把
`if stats["zero_gamma"]` 改成 `is not None` —— 旧写法会把 ZG 恰好等于 0
当成「没有」。

### 状态栏现在带 ZG 数值

`options: updated 10:25:30  ZG 651.63`,没有时写 `ZG: expiry already closed`。

**不是为了好看。**那条线是 `ignoreBounds=True` 加的,而 Y 轴只按**可见 K 线**
的高低定。落在带外的水平线会被画出来但看不见,没有标签、没有状态文字 ——
**和 None 长得一模一样**。2026-11-30 实测 QQQ:只看 RTH 的 57 根 1 分钟时
可见带是 653.22–658.69,而 ZG 在 651.63,**离屏 $1.59**;把盘前算进去
(窗口回溯到 643.93)又可见了。所以「看不看得见」取决于当时的 TF 和加载
范围,而旧代码在这两种情况下给的反馈完全一样:什么都不说。

状态栏跑不出屏幕,所以答案放在那里。

### 一个没动的问题

根搜索是「从 `K.min()` 往上找第一个过零点」。在人为构造的 pin 结构(OI 集中
在两个行权价)上,production 函数返回 **410.03 / 430.10** —— 标的在 $657。
那是翼部 gamma 下溢后的浮点尘埃被从 $400 往上数的循环抓到了。**这比 None
更糟:是个自信的错数,画出来还在屏外,看起来仍然是「没线」。**
满链实测只有 1 个过零点,所以现在不咬人。不在这次改动范围内。

### 测试

新增 11 个。变异测试(把三个原因塌成一句 / 把「到期收盘」误标成「没有过零
点」/ 状态栏退回旧写法)分别杀掉 5、3、4 个。

最要紧的是 `test_the_walls_still_come_back` —— 它守住上面那个**不对称**:
如果有一天墙也跟着停了,这个静默问题就是因为别的原因消失的,状态栏那句话
也就不再是承重的了。

### 顺带更正

上一轮口头报过的 `zero_gamma = 652.45 (spot 650.99)` 是错的:650.983 是
`dte<=1` 那次的 **zero_gamma**,被当成现货抄了。QQQ 当天 RTH 区间是
653.60–658.31,现货 656.87。按错的数会把 gamma régime **读反**
(以为现货在 ZG 下方 = 放大区,实际在上方 = 稳定区)。
正确的一组:590 张合约、467 张 iv>0、3/3 batches、ZG ≈ 651.6–651.7(随 T 漂)、
spot 656.87。


## v0.107.2 - 墙标的 pulled/eaten 是跟着可视范围走的 (2026-11-30)

**没有代码改动。**这一条记的是现有行为里一件 docstring 和图例都没说的事,
以及一次下错的判断。

### 发现

`_wall_fate_suffix` 判断一面墙缩水是被撤单还是被吃掉。它的三个输入
—— `peak`、`now`、`t0` —— **全部来自当前可视 x 范围**,不是 History:

```python
# _draw_wall_labels, liq_hm_window.py:2925
xlo, xhi = self._plot_widget.getPlotItem().vb.viewRange()[0]
lo = max(0, int(np.floor(xlo)))
hi = min(n_cols, int(np.ceil(xhi)))
```

于是 `now = grid[hi-1, bi]` 是**最后一个可见列**而不是最新列,`peak` 是
**可见范围内**的峰值,`t0` 是**可见范围内**峰值所在的那一列。

**同一面墙,缩放一下,pulled/eaten 会变。**`cur/peak` 这一对在
CHANGELOG v0.104.x 里已经记过「比例取决于窗口」,但 fate 后缀没记,而且
fate 更敏感 —— 因为计数窗口的**起点** `t0` 也跟着动。

不改。固定窗口还是跟随视图,是个产品决定,不是 bug 修复;先把它写下来,
免得下一个人(包括我)再拿一个自己选的窗口去核这个标签。

### 顺带记下的两条

**`_WALL_INTACT_FRAC = 0.9` 的提前返回。**`now >= peak * 0.9` 时函数在碰
tick 之前就返回空串,所以一面接近完好的墙**根本没有 fate 后缀** —— 标签上
只有一个孤零零的数字,没有 `/ peak`、没有百分比。读截图时这两种情况长得像。

**标签上印的带中心是 `.2f` 四舍五入过的。**真中心是
`price_min + (bi+0.5)*bin_size`,和印出来的最多差 0.005。在 1 分钱的价格
栅格上,这足以把一整档成交移进或移出带内 —— 事后复核要从网格取真中心,
不能照着标签读。

### 一次下错的判断,以及它错在哪

2026-11-30 00:53 的 QQQ 夜盘截图上三个墙标都是 `100% pulled / 0% eaten`。
第一轮判断说其中 B 658.21 那个「是算法口径不是事实」,理由是 12 分钟窗口内
它带内有 1,081 股成交(615 BUY + 466 NEUTRAL + 0 SELL),而代码只数 SELL。

**这个判断是错的。**重建那一刻的网格之后:

| 墙 | t0 距锚定列 | [t0, now] 成交 | 带内 | 算进 traded |
|---|---|---|---|---|
| A 658.89 | 27 s | 3 笔 | 0 笔 | 0 |
| A 658.33 | 67 s | 10 笔 | 2 笔(11 股 NEUTRAL) | 0 |
| B 658.21 | 53 s | 7 笔 | 0 笔 | 0 |

三个标签全部精确复现。**那 1,081 股全部发生在墙达到峰值之前**,也就是这面墙
还在长大的时候,根本不在计数窗口里。

错因不是算错,是**拿了一把和被测对象不同的尺子**:代码从峰值列往后数,我从
12 分钟前往后数,宽了十几倍。

同一轮里另外两条也要降级:

- **NEUTRAL 占全时段成交量 42–50%**(RTH 43.5% / 盘前 42.3% / 夜盘 49.8% /
  盘后 50.6%),这个比例本身是实测的。但**它不是这张截图的原因** —— 带内
  总共只有 11 股 NEUTRAL。偏差方向成立,幅度不能用 tape 的总比例代理。
- 「夜盘 direction 字段坏了」这个猜测被收回时,用的理由是 BUY:SELL 拉长到
  0.9:1 和 RTH 的 0.7:1 同量级。**这把尺子对那个假设没有分辨力** —— 方向反
  了会把 0.9:1 变成 1.1:1,两个都正常。结论(没坏)另有依据:把每笔成交对上
  2 秒内的在手盘口,夜盘 80% 的 BUY 在卖一及以上、75% 的 SELL 在买一及以下。
  这是被证实,不是没被证伪。

### 一个没能确定的量

可视窗口到底是多少列,**从 peak/now 反演不出来**。扫 (锚定列 × 窗口长度)
之后,平均相对误差从 60 列到 240 列是平的(0.0672 vs 0.0674)—— 因为这几面
墙的峰值都落在锚定列前 30 秒内,窗口再拉长也不改变 peak。能排除的只有 720
列(那时 658.33 的 t0 退到 00:45:13,带内就有 961 股 BUY,标签不会是 0%),
而这个证据来自正要解释的那个标签本身。

不影响结论:30 到 240 列的每一个候选都给出 traded = 0。

## v0.107.1 - scheduler 启动卡死:一次 62 秒的查询跑在 Tk 主线程上 (2026-11-29)

patch 级。两个 bug,都在采集器看门狗里,都是「两个时间原点混在一起」的形状。

### 1. UI 卡死 —— 全局 MAX(ts) 跑在画界面的线程上

py-spy 打在冻住的进程上,主线程在:

```
latest_ts            (feeds/order_book_store.py)
_ob_db_stale_minutes (analysis/scheduler.py)
_watchdog_collectors (analysis/scheduler.py)
mainloop             (tkinter)
```

`SELECT MAX(ts) FROM ob_snapshots`,**谓词里没有 code**,274 万行 / 7.6 GB,
每 15 个 scheduler tick 一次。实测:

| 查询 | 冷缓存 | 热缓存 |
|---|---|---|
| `SELECT MAX(ts)` | **约 60 秒** | 320–347 ms |
| `MAX(ts) WHERE code=?` | — | 0.01–0.5 ms |
| 开连接 + 两次 seek + 关 | — | 0.6–6.6 ms |

索引是 `(code, ts)`,不给 code 就没法 seek。`EXPLAIN QUERY PLAN` 两种写法都印
`SEARCH ... USING COVERING INDEX`,看着像能 seek,其实不能 —— 证据是单独一句
`SELECT DISTINCT code` 就要 299 ms。`GROUP BY code` 428–500 ms,也没有便宜的
全局最大值。

冷缓存不是罕见情况,**正是启动时的状态**,也正是报「未响应」的时刻。那个 60 秒
是**单次观测**:E: 是 7200 rpm 机械盘,机器 31.8 GB 内存,所以 7.6 GB 的文件
一旦暖起来就整个待在 page cache 里 —— 这也解释了为什么这个 bug 存在这么久没人
碰到。当成「大约一分钟」,别当成五位有效数字。

**第一版修法被审核打回。**当时跟着 tick 那一侧走,改读 WAL 文件的 mtime
(0.0069 ms)。mtime 扛得住几种显而易见的假阳性 —— 只读连接进出不会动它,空
DELETE + commit 也不会。它死在一个**不是假设的假阴性**上:
`order_book_collector` 每个看门狗 tick 都 prune 一次,**和有没有新快照无关**,
而删掉行的 prune 会 commit、会脏 WAL。11-29 的日志里 OB 采集器报了 38 次
`NO DATA ... reconnecting`,同时连续十小时每小时 prune 约 5 次 —— 大约每 12
分钟写一次,而阈值是 15 分钟。**mtime 口径会在它唯一该起作用的场景里把 OB
僵尸检测关掉。**

所以两边都改成**按 code 问数据**:`MAX(ts) WHERE code = ?`,code 取自
`cfg["targets"]`。一个函数、一把尺子,而不是 OB 降级到 tick 的口径。

### 2. 看门狗把文件的年龄算到了进程头上

11-29 一天 **1,481 次** tick 采集器重启,10:26:56 到 19:58:08,约每 15 秒一次。

10:26:42 scheduler 启动,`session_status` 在**周日上午**答 `[REGULAR] Session
ACTIVE`,采集器被拉起;周日上午美股不成交,`ticks.db` 里最新一行还是周五的,
看门狗读出 877 分钟(傍晚涨到 1,448)→ 重启 → 新进程读到同一个数 → 15 秒后再来。

**调阈值没用,那个数涨到了 1,448。**加的是一个条件:进程自身 uptime 必须也
≥ 阈值。15 秒前刚起来的采集器,不可能是「30 分钟没写」的那个。

这同时是刹车:重启后进程计时归零,下一次最快要等满一个阈值。用真实的
`_watchdog_collectors` 驱动 10 小时,**重启从每 15 秒一次降到每 30 分钟一次**。
**不是归零** —— 要真正终结它,得让 session 机制别在周日上午报 REGULAR。

### 更正两条先前写错的说法

- 先前把这场风暴归给「20:00 隔夜盘开盘」。日志说反了:风暴**结束**于 19:58,
  正好是真隔夜盘开盘的时刻;触发它的是 10:26 周日上午的 REGULAR。
- 先前说「每两分钟一次」。实测每 15 秒一次(日志里每小时 231 条)。

因此**「日历闸门已被证据排除」这个说法作废**。全量日志里 400 次以上的风暴有 51
天,46 天是周五/周六/周日,余下 5 个工作日里两个是美股假日(06-18 Juneteenth、
09-07 劳动节);`session_status` 里没有任何星期或假日判断。本次不加日历闸门 ——
那是 session 机制的行为改动,不是看门狗的修复 —— 但它没有被排除。

### 测试

新增 `tests/analysis/test_collector_watchdog_cost.py`,35 条。21 个变异体全部被
咬住,其中 6 个是**调用点**变异(两个 `% 15` 分支各自退回原条件、传错 key、传错
阈值、launcher 不记 `_launched_at`、看门狗每 tick 刷新 `_launched_at`)——
这 6 个在只测纯函数的上一版测试下**全部存活**,而最后两个会静默关掉整个僵尸检测。

同时删掉一条**恒真**的结构断言:`"_ob_db_stale_minutes("` 这个字符串本身就包含
`"_db_stale_minutes("`,所以「两个 wrapper 都委托给同一个实现」的检查对修复前的
源码也返回 True。改成比较两个 wrapper 的字节码。

全量套件 2905 过 / 1 挂。挂的是
`test_opt_flow_view.py::TestTheOptionRowHasAHoverReadout` 里既有的顺序依赖:该
文件不 import 本次改动的任何模块,单独跑那条通过,单独跑那个 class 挂的是**另一
条**。与本次无关,另记 TODO。

### 已知、本次有意不修

- `OrderBookStore(read_only=True)` 其实不只读 —— 两个分支调同样的 `connect()`
- `_db_stale_minutes` 把一切异常吞成 `None`,而 `None` = 不重启,且完全静默
- 看门狗写死库文件名,采集器收 `--db`;路径一改看门狗就静默失明
- `session_status` 周日 19:50 报 `afterhours` ACTIVE

## v0.107.0 - 期权配额的单位一直是「链」不是「合约」;SPY 顶掉 SOXL (2026-11-29)

minor 级。一个被当成事实用了一个月的常数是错的,而且它**自己造出了它要解决的
稀缺**。顺带把采集的标的从 SOXL+QQQ 换成 QQQ+SPY。

### 错在哪

```python
_QUOTA = 200   # option_remain_quota, account-wide    ← 注释和用法是两个东西
```

`option_remain_quota` 确实是 200,但**它的单位是期权链**,而这个常数被
`pick_contracts` 和 `_split_quota` 当**合约数**在标的之间切分。

厂商原文:「每条期权链(同一到期日多只期权,包含组合期权)**订阅一个类型即占用
1 个期权订阅额度**,取消订阅会释放占用的额度。」一条链 = 一个标的 + 一个到期日的
**全部**行权价和双边。QQQ 11-27 那条链本身就有 187 个行权价 ×2 = 374 个合约,
**全部算 1 个额度**。

**但裁决它的不是文档,是本机的 52 条遥测读数** —— 这个顺序很重要,因为厂商两份
文档互相矛盾(`api-authority.md` 说按链,云端 `push/rate-limit.md` 说期权不按链
分组、和正股同池),拿其中一份的免责声明去否掉另一份是在挑裁判。

`logs/analysis/scheduler.log`,三场(11-24 订了 200 合约但**一条遥测都没记**,
所以不在其中):

```
2026-11-23  12 条读数   200 合约 /  6 条链  →  used=6   remain=194
2026-11-25  24 条读数   200 合约 / 11 条链  →  used=11  remain=189
2026-11-25   2 条读数   16:12 后一条链到期  →  used=10
2026-11-27  14 条读数   200 合约 / 12 条链  →  used=12  remain=188
```

**合约数三场恒为 200,读数跟着链数走。**合约口径要求 used=200。两个预指定的竞争
解释也死了:裸到期日并集给 10(实测 12,所以单位是「标的×到期日」对),
`get_option_chain` range 调用数给 5。

### 后果不是「数字错了」,是**自己造出来的稀缺**

旧代码下 `{SOXL 60, QQQ 140, SPY 140}` 合计 340 > 200,**三个全被按比例缩减** ——
加一个标的会**悄悄砍掉**正在交易的那个标的的份额。现在映射按原值生效,不再缩减。

而且这个虚构天花板是有代价的:CHANGELOG v0.100.0 记着 11-24 SOXL 真实 band 覆盖
只有 62.4%,**当天成交量最大的合约从头到尾没被订阅**(按 `|delta|×OI` 排 230/780),
被 200 的名额挡在外面。

### 拆成两个常数,名字说出单位

```python
_CHAIN_QUOTA        = 200   # 账户真实额度,单位:链。两标的 ×8 到期日 = 16
_CONTRACTS_PER_CODE = 200   # 我们自己的。API 不管。管 tape 速率/greeks/磁盘
```

新增 `SchedulerApp._warn_chain_budget(codes)`,按**真实**约束告警
(`len(codes) × _MAX_CHAINS > 200`)。`_QUOTA` 别名**删掉**而不是保留 ——
它只剩一个读者(同文件的默认参数),而我给它写的「several callers and tests
import it」是假的,一个用已死模型命名的常数正好是让错模型爬回来的载体。

### 五处还在印旧模型的地方,其中两处直接印给操作者

- **`verify_subscription` 的短缺警告**和 **`calibration_advice`** 开的药方都是
  「砍掉另一个标的的 --quota」。这是加 SPY 之后**最可能触发**的那条日志,而处方
  出自已被推翻的模型。两处都改成「UNEXPLAINED,不是配额,别去砍份额」。
  `calibration_advice` 那条**还被整个 `test_calibration_advice.py` 钉着**。
- `_DEFAULT_OPTION` 的注释在描述一个已经不存在的行为;
  `option_tick_store.py` 的建表注释是最后一处旧模型;
  reconcile docstring 里「配额切分导致两边选择都变小」这条理由失效(现象本身还在)。

### 三个无法复现的旧读数,标成 hearsay

`option_used_quota` 那条注释引的「50 合约读 1、400 读 2、加 120 个已订阅的从 4
**降到** 3」**没有原始日志留存**。前两个支持链口径;第三个有机制解释(11-25 16:12
实测 11→10,是当天到期的链被释放)。保留原文,但标明不可复现、不是证据。

那次 **210→60 的挤出同样标成 UNEXPLAINED**,并明确写「**不是**合约上限的证据」,
以及 2026-11-29 决定不去探。

### 标的换成 QQQ + SPY,各 100 个合约

```
codes  [SOXL, QQQ]        →  [QQQ, SPY]
pct    {SOXL 80, QQQ 15}  →  {QQQ 15, SPY 15}
quota  {SOXL 60, QQQ 140} →  {QQQ 100, SPY 100}
```

**`pct` 实测根本不咬合**:11-27 QQQ ±15% 产生 **4,660 个候选喂 200 个名额**
(11-25 是 2,212 喂 60)。决定结果的是**排序器 + 名额上限**,pct 只决定 reconcile
覆盖率的分母。

**100/100 是对称,不是测量** —— 和它替换掉的 140/60 一样是判断。两件事支持它:

1. **200 个合约是这个账户同时持有过的最大值**(140+60 asked/listed,四场)。
   280 会是第一次越过,而 210→60 那次异常正发生在合约数维度上。停在已验证线上。
2. **QQQ 140→100 的代价量过了**:两个干净轮次里 rank 101-140 占 band
   delta 加权成交的 **3.51%** 和 **5.58%**(相对损失 7.2% / 14.8%)。
   对比排序器自己的漏洞:**top140 总共才抓住 37.7-48.8%**,11-27 那轮
   **rank 274 一只合约就占全天流量的 17.9%**。在 50 分的洞面前纠结 4 分。

**下次定这两个数不用再猜**:`option_band_volume` 给**每一个**候选都写了成交量
(11-27 QQQ 2,298 个候选里 2,293 个有量),所以跑一场之后可以**完全离线**算出
150/200/300 分别会捕获多少。该相等的不变量是**各自 band 的捕获份额**,不是合约数 ——
合约数相等只有在两个标的流量集中度相同时才等价,而那是未知数。

### 新增 `scripts/archive_option_symbol.py`,SOXL 的 tape 已归档

**`prune_before` 只按时间戳删,不看标的:**

```sql
DELETE FROM option_ticks  WHERE ts < ?
DELETE FROM option_greeks WHERE ts < ?
```

所以把 SOXL 移出配置**保不住它已有的数据** —— 还在跑的 QQQ/SPY 采集器会替它删,
`_RETENTION_DAYS=60`,11-23 那场约 **2027-01-22** 消失。而 v0.105.3 给 SOXL 留名额
的理由正是「断掉的 tape 补不回来」,同一条理由现在指向**已经收到的那些**。

已导出到 `db/option_ticks_soxl_archive.db`(72.2 MB,396,266 行,八张表逐表核对
一致)。源库**只读打开、一行未改**。脚本带 dry-run,核对用的是**对归档文件新开的
连接**,不是 INSERT 自己报的 rowcount —— 那是被测对象回答自己。

### 归档脚本第一版漏了 60%,而且漏的正是有用的那一半

**已经跑过一次、核对「全部通过」的归档,少了 776 行。**审核查出来的。

`option_band_volume` 给**每一个被打分的候选**写一行(约 2,300/轮),而
`option_contracts` 只收**被选中并订阅**的(全库 477 行)。拿后者当钥匙过滤前者:

```
option_band_volume 里 86% 的行(5,105/5,960)在 option_contracts 里没有对应
SOXL:  应有 1,296 行,归档只拿到 520 行

被丢掉的候选里   picked = 0 行
                未选中 = 1,163 行
```

**归档只留下了我们自己挑中的那些。**拿它算覆盖率,分母又变成自己订过的合约 ——
正是 2026-11-24 那场真实 62.4% 却报 100.0% 的同一个坑,也正是
`option_candidates` / `option_band_volume` 这对表被造出来要消灭的东西。
脚本的 docstring 还写着「打分表跟着走,是为了回答『这只合约为什么不在』」,
而当时的归档**恰恰回答不了这个问题**。

**为什么核对发现不了:期望值和 INSERT 用的是同一个过滤器。**
过滤器错了的时候,核对一定通过。它证明的是「我要的都到了」,不是「我要的就是
该有的」。八张表全部 "verified equal",其中一张少了六成。

三处修改:

- **过滤器**改成 `option_contracts ∪ option_candidates`
- **第二把尺子**:期望值另从合约码前缀解析一遍(`code LIKE 'US.SOXL2%'`),
  两者不符就**拒绝写入**,不是警告
- **关系检查**:归档里「候选带成交量行」的命中率必须和源库一致。
  原来那个 bug 在这里是 **100.0% vs 39.6%**,一眼炸

另外建表连接改成 ATTACH 之前关闭(当时能跑只是因为没有未提交语句挂着),
已存在文件的报错里点明「失败的运行和打错的 `--out` 都会留下残骸」。

重做后:`option_band_volume` 1,296/1,296,八表全等,源 100.0% / 归档 100.0%。
**源库全程 `mode=ro`,一行未改**,所以删档重做零风险。

### 配额单位的护栏,以及谁持有哪些链

两件都是为周一准备的 —— 换标的那天恰好是这些最该工作的一天。

**一、`own_option_used_quota` 进遥测。**它是唯一把链数归因到**具体连接**的字段。
在它之前,「账户值 = 各采集器自己的链数之和」只是两场观测得出的推断;现在每轮都能
自检,残差 `other_chains = option_used − own_option_used` 直接打在同一行。

链数取自 **API 自己报的到期日**(选取时记进 `state["chains"]`),不是从合约码解析。
解析版 `_chains_in` 降为兜底,因为它有一个具体的静默失效:**OCC 调整过的 root**
(拆股或特别分红后的 `SOXL1`、`QQQ1`)给出 `US.SOXL1261127C36000`,`[A-Z]+` 在
`SOXL` 停下,六位数字吃掉 `126112`,下一位要 `C/P` 却遇到 `7` → 不匹配 →
**整场的单位守卫静默关闭**,日志只留一个 `our_chains=?`。

**二、单位护栏,两种判据。**所有合约上限都建立在「额度按链计」上,而那是服务端的
计费规则 —— 会随版本和账户等级变。它不该在几个月后从一次莫名的订阅短缺里被倒推
出来。

| 判据 | 条件 | 为什么 |
|---|---|---|
| **准的**:本连接自己的链数 | `own_option_used ≥ 合约数` | 别的采集器污染不了 |
| **退一步**:整个账户的链数 | `option_used ≥ 合约数` 且 `合约数 ≥ 4 × 链数` | 仅当上面没上报;含别人的链,所以要更大的差距 |

两条都要求 `合约数 > 链数`:一个合约一条链时两种假设预测同一个数,**在那里报警
就是一个没有功效的警报** —— 而那种警报会被静音,然后错过真事。

第一版只有一种判据,在既有夹具上误报 —— 那是**真的误报模式**,不是测试问题:
账户值包含其他采集器的链,合约数小时必然成立。

还加了一行**只打一次**的声明,说清这一场实际在用哪种判据(原文写的是
`sharp arm` / `WEAK ARM ONLY` —— 黑话,会打进操作者要读的日志,已改成人话):
SDK 把 `own_option_used_quota` 初始化为 0、只在 `is_own_conn` 时赋值
(`open_quote_context.py:1206,1214`),**如果 OpenD 从不填它,准的那条一次都不会跑**,
而代码、注释和这份 CHANGELOG 都会继续描述一个并不存在的保护。

**变异测试查出一个存活的:`4 × 链数` 那一项被删掉,24 条测试全绿。**
而它正是用来挡误报的那一项 —— 唯一走到它的测试用的是 100 合约 / 2 链(余量 12 倍),
而期待沉默的那条在共用前置条件就返回了,**从未撬动过这一项**。
补了一条贴着边界的测试(10 合约 / 4 链 / 账户 12),并把那个 `4` 变成带名字和理由
的常数 —— 变异证明了「化简掉它」没人会发现。

测试 `test_option_telemetry.py` 20 → **35**。

### 两份文档

`doc/option_first_session.md` 是「第一场怎么跑」的手册,而**周一又是一个第一场**。
顶部加了更新说明,并改掉三处会骗人的:`of 200` 现在是 `of <你的 quota>`;
**`DATA RECEIVED` 不是活性信号**(回补走同一个 handler,会在订阅后几秒必然出现),
给出当场 `MIN(ts)` 的正确查法;210→60 从「订阅被踢的证据」降级为 UNEXPLAINED,
并明确写**不要去降 `--quota`**。

CHANGELOG **v0.100.0 的「配额是账户级的」一节加了原地撤回标记** —— grep
`账户级` 第一个撞上的就是它,而新条目在两千行之外。原文保留(静态切分这个实现
确实跑了一个月,读历史的人需要看到当时的理由),但那三个不可复现的数在标记里
点名了。

### 顺带发现:`check_not_blind` 已经废了

它靠 `state["ticks"] > 0` 判断「开市了却没有逐笔」,而**回补走同一个 push
handler**。实测 11-27 07:30:04,订阅后四秒,一条 **11-25 16:10** 的陈年成交把计数
顶成非零,**报警从此永久关闭** —— 全日志 `NO PRINTS` 出现 **0 次**。

后果:**SPY 第一场如果一笔都没有,不会有任何东西提醒。**而且判断「SPY 有没有盘前
腿」**绝不能看 `DATA RECEIVED`**,那报的是回补;正确的尺子是当场 `option_ticks`
的 `MIN(ts)`(QQQ 实测 07:30:01/07:30:02,SOXL 恒为 09:30:00)。

两个 `.bat` 运行手册改成接受标的参数,并把这件事写进了观察清单。
**`check_not_blind` 本身没修** —— 既有缺陷,与本次无关,但换标的那天恰好是它最该
工作的一天。

### 一句被引用过的错注释

`pick_contracts` 的 docstring 写着「$1 on SOXL at $31,**$5 on QQQ at $608**」。
**QQQ 在实际使用的带内就是 $1 网格**(11-27 前月到期 186 个间隔里 180 个是 $1.00,
$5 只出现在远翼),SOXL 是 $1、部分到期日 $0.50。$5 那个数描述的是老的月度网格。

它要紧,是因为我拿它论证过「再加一个 ~$600 的标的会多出五倍候选、两个副图不可比」——
实际约 **1.1 倍**,那个顾虑不成立。

### 测试

全量 **2846 passed / 1 failed / 6 skipped**。失败的是
`TestTheOptionRowHasAHoverReadout`,**不是本次引入** —— 干净树上同样失败。
更正一条:它**不是**无条件失败,单独跑这个类挂的是**另一个** test
(`test_hovering_a_covered_bar_shows_a_number`),全量跑挂的是
`test_the_cumulative_toggle_marks_the_reading`。每次恰好挂一个,但**挂哪个随上下文变**。

变异测试查出 **5 个存活**,全部堵上:

| 变异 | 之前 | 现在 |
|---|---|---|
| `_warn_chain_budget` 不被调用 | **存活,30 条全绿** | 咬住 |
| 只传 `[code]` 而不是 `codes` | **存活** | 咬住 |
| clamp 静默失效 / 两条警告被删 | **存活 ×3** | 分支删除 |

第一个值得记:stub 里那行 `_warn_chain_budget=SchedulerApp._warn_chain_budget`
配的注释写着「调用被删掉的话,这一行没人用就是唯一会发现的东西」——
**`SimpleNamespace` 上一个没人读的属性什么都不会报。**改成记录调用并断言参数。

clamp 那条分支是**死代码**:数字写法下 `explicit` 必为空,每个 code 拿
`max(1, budget//n)`,`n·(budget//n) ≤ budget` 恒成立;唯一触发的
`budget < n` 又被 scaled 压回 1,总和不变。穷举 1..6 个 code × 59 个预算:
**触发 15 次,改变结果 0 次。**而我给它写了 docstring 和一个叫
`TestOnlyANumberIsClampedAndSaid` 的类,**承诺了代码做不到的事**。

### 还不知道的

- **SPY 的行权价网格、到期日数量、有没有盘前腿** —— 仓库里零数据,只能第一场测。
- **SPY 的 band 捕获曲线(100 个名额够不够)** —— 一场之后可以完全离线算。
- **加 SPY 之后的真实磁盘斜率** —— 150-190 MB/场 是按 QQQ 每合约 2,775 笔外推的。
- **合约数到底有没有上限** —— 已知 ≥200,SPY 这一步不越过它。厂商未记载,决定不探。
- **「每数据类型各占 1 份」** —— 只订过 TICKER。将来给期权加 ORDER_BOOK 可能
  让每条链的成本翻倍。文档有,未实测。
- **「取消订阅即释放」** —— 文档有,本机**没观测到**;11-25 的唯一一次自然实验
  更像「当天累计减去已到期」。按「当天碰过且未到期的链」读预算更安全。

### 第 2 步没做

副图(SPY 的 opt flow 单独一行)**刻意推到周一之后**。理由不是「加一行会污染周一
的测量」—— 逐轴明细表不会作废;而是**基线必须和将来要比的配置同构**:per-view 的
失效帧占比分母会从 7 个 plot 变成 8 个,拿 8 行的读数去比 7 行的基线从构造上就无效。
这正是 v0.106.0 记的那个 régime 坑。

边际成本估计:主窗口 7 plot × (left+bottom) = 14 根轴,加一行 = **+14% 轴工作量**,
AxisItem 占 app CPU 13.4% → **上界约 +1.9 个百分点**。实际会低不少。
而且**周一的逐轴表会直接给出 opt-flow 那一行的真实重绘频率**,那就是第 8 行成本的
最佳估计量 —— 前提是**正常关窗口**,逐轴明细只在收尾报告里打。

## v0.106.0 - 轴重绘计数器:周一要用的那把尺子,以及它为什么不下判定 (2026-11-27)

minor 级。新增 `analysis/qt_axis_probe.py`,**默认完全惰性** —— 不设环境变量就
不包任何方法、不起定时器。周一开盘这样启动:

```bash
MOOMOO_AXIS_PROBE=1 uv run main.py trade_viewer_qt
```

每 **300** 秒往 `scripts/viewer.log` 打一行汇总,关窗口时打一份带逐轴明细的收尾报告。

### 它要回答什么

`analysis/qt_axis_cache.py`(v0.105.0)在不碰轴的帧上省很多、在失效帧上亏一点。
**"失效帧占多大比例"是一个关于「这个 app 实际怎么被用」的事实**,离线台给不出来。

**为什么用计数器而不是剖面**:缓存命中时 Qt 直接 blit、**根本不调 `AxisItem.paint`**,
所以数 paint 调用**就是**数失效次数 —— 精确,不是采样。剖面反而会把情况读反:
它在带缓存那一臂会显示 `AxisItem.paint ≈ 0`,**那不是省了 CPU 的证据**,
而是开销被搬到了任何 Python 帧之外。

### 做的过程里改掉的三个设计错误

**一、按窗口分行会把答案藏起来。**主图窗口有**三个** GraphicsView:7 个叠放 plot
在一个 `GraphicsLayoutWidget`,两个 profile 面板各占一个 `PlotWidget`。两个面板每次
重建都 `setXRange`,**每帧自己让自己失效**。按窗口合并,总数被钉死在 100%,
而 7 个 plot 的真实命中率永远看不见 —— 那才是要读的数。

**二、未缓存的轴被算成了失效 —— 这个单元测试全绿时还在,是在真 `TradeViewerQt`
上 smoke 才发现的。**两个 profile 面板是 `showGrid(x=True, y=False)`,它们的 left 轴
**按设计就不缓存**(43×512 的细条,0.138 ms,不是缓存要解决的 13.7 ms 整区重放)。
它们重绘一次就记一次失效 → 读出 100%,还打上「the cache is costing this view」。
**那是一个自信的错误答案,不是一个缺失的答案。**

**三、100% 命中率长得和「这根轴不存在」一模一样。**命中时轴不出现在明细表里。
现在缓存轴即使 0 次重绘也列出来。

### 审核推翻的那一条:**不打印判定**

**87.9% 这个盈亏平衡点的算术是对的,但它的适用范围不对。**

那三类帧是在**强制整屏重绘**下标定的(台架每帧 `viewport().update()`)。而
pyqtgraph 的 `GraphicsView` 构造函数里设的是 **`MinimalViewportUpdate`**
(`GraphicsView.py:89`),**本项目没有任何地方改过它**。最小更新下十字线移动只暴露
一条细缝,未缓存时**只有 2.26/14 根轴会画**;而缓存**未命中**没有这个折扣 ——
Qt 会把整个 item 的 `boundingRect` 渲进位图,跟暴露多少无关。

同一台替身上各 12 对配对重测:

```
                       干净帧省          盈亏平衡
forced  (台架régime)   −48.13 ms         ~92.5%
natural (app régime)    −0.93 ms         ~27.0%
```

**干净帧的价值差 52 倍。**而且失效帧的**亏损项两个 régime 都跨零**
(+3.88 ms,[−2.04, +7.12]),所以这两个平衡点本身也是软的。

**后果**:周一读出来的占比如果落在 27%–88% 之间,旧版会打印「under break-even
—— paying」,**而真相是在赔**。这是最危险的方向。所以这版**只报占比,不下判定**,
并附上把占比折算回毫秒所需的两个量(见下)。

### 我自己推错的那一步,一并记下

我审方案时用 `x·9.3 = (1−x)·93` 推出盈亏平衡是 **90.9%**,**这是错的** ——
那三个百分比的**分母不是同一个**(50.90 / 49.68 / **70.12** ms)。按毫秒算:

```
save = 50.90 − 3.57 = 47.33     loss = 76.62 − 70.12 = 6.50
47.33 / (47.33 + 6.50) = 87.925%
```

`BREAK_EVEN` 现在**由这几个毫秒常量算出来**,并有测试把它钉在推导上。
原因:审核时实测 `BREAK_EVEN` 改成 0.50 和 0.05 **两个变异都活着** ——
唯一提到它的测试写的是 `f"{P.BREAK_EVEN:.1%}" in out`,**拿被测对象回答自己**,
它持有任何值都能过。整个工具唯一存在意义的那个常数当时无人看守。

### 为了让周一这一跑能被折算回毫秒,多记两个量

光有占比**折不回毫秒**:干净帧省多少随**暴露面积**缩放,失效帧亏多少随**真正重绘了
几根轴**缩放。所以每个 view 还记:

- `per invalidating frame N axes` —— 失效帧平均重绘几根缓存轴
- `mean exposed X% of the viewport` —— 每帧平均暴露了多大面积

**没有这两个,周一这一天的数换算不回去,得再跑一天。**

### 另外三处

**帧外重绘计数器。**`QWidget.render()` 和 `QGraphicsScene.render()` 都会在**没有任何
paintEvent** 的情况下画轴(实测 14 次 paint / 0 帧)。app 里目前没用到,但**漏掉的帧
会压低占比**,方向正好是让这个优化显得更划算 —— 所以**数出来**而不是假设掉。
有帧外重绘时报告会打 WARNING。

**关掉的窗口保留「曾被缓存」标记。**热力图是 `WA_DeleteOnClose`,现场遍历看不到已关的
窗口,收尾报告里它会被降级成「no cached axes」—— 而收尾报告正是读这个数的时候,
那一整个窗口的读数就废了。而 13.7 ms 那个故事就是从热力图来的。

**周期报告不打逐轴明细。**主图有 36 根轴,一整天一分钟一份会把三行答案埋掉。
明细只跟收尾那一份走。

### 探针自身的开销

实测(真 `AxisItem`):`_axis_paint` 记账 **0.922 µs/次**,`_paint_event`
**0.366 µs/帧**。最坏的现实场景(natural 十字线帧)= **0.26% 一帧**。
**所以带探针那一跑并不会污染 CPU 对照** —— 真正不能比 CPU 的理由是另一个:
那把离线尺子跨批次漂 19%,8% 的差分辨不出来。

### 测试

39 个,**21 个变异全部被抓**,包括上面三个设计错误各自的变异、两个
`BREAK_EVEN` 取值变异、以及「帧外重绘不计数」。帧外那条测的是**真机制**
(`scene.render()`),不是手工设个计数器。

另有在真 `TradeViewerQt` 上的 smoke(offscreen),逐轴名字能读
(`chart/CVD/left`、`chart/A/D/bottom`)。

全量 **2808 passed / 6 skipped**。`TestTheOptionRowHasAHoverReadout` 有 1 个失败,
**不是这次引入的** —— 把改动 stash 掉在干净树上 3/3 同样失败,是已有的顺序相关 flaky。

### 还不知道的

- **真窗口在 natural régime 下干净帧到底省多少。**0.93 ms 来自只有曲线的替身;
  真图一次十字线移动还会动十字线标签、hover 会重建 tick-profile、
  `_pin_option_wall_labels` 挂在 `sigRangeChanged` 上,暴露面积更大。
  真值在 **0.93 ms 和 48 ms 之间**。能确定的只有一句:**87.9% 取的是这个区间的上端**,
  也就是对缓存最有利的那一端。
- **失效帧的亏损项**四次独立测量给出 +3.43 / +8.34 / +3.95 / −0.86,12 对配对
  +3.88 [−2.04, +7.12]。**在它跨零之前,「超过 X% 就亏」这句话本身没有功效。**
- offscreen 软件光栅 vs 真窗口原生光栅、DPR≠1 —— 全部没测。
- 周一的占比大概率很高(`_set_xaxis_ticks` 每次 `_on_data_ready` 都无条件调用,
  TODO 里记过 1,106/1,137 次冗余),**但占比高不等于在赔** —— 得先有 régime 正确的
  save/loss 才能下这个判断。

## v0.105.3 - 主标的切到 QQQ,配额翻转 (2026-11-27)

patch 级,只改 `config/schedule.json`,没有代码改动。

原计划 2026-12-01 翻,**提前到今天 13:00 ET 半日收盘之后做** —— 这样切换
落在两个 session 之间,而不是盘中。

```
default_code            US.SOXL  →  US.QQQ
option_window.quota     SOXL 140 / QQQ 60  →  SOXL 60 / QQQ 140
```

**`pct` 不动。**SOXL 仍然是 ±80%,因为选合约还是以「上一个常规收盘」为中心,
这是**选合约代码的性质,跟哪个标的在交易无关**。

**SOXL 留 60 个而不是 0** —— 它不再交易了,但它是唯一有历史的那条期权 tape,
**断掉的 tape 事后补不回来**。

### 顺手改掉 `_window_note` 里两句错的

(scheduler 保存时会把整个 `option_window` 块重写一遍,所以这几处必须一起进。)

**第一句**:原文说两个标的都有 07:30–09:25 的盘前腿。**这是查资料查来的,不是
实测,而且对 SOXL 是错的。**

```
QQQ  最早一笔   11-25 07:30:01   11-27 07:30:02
SOXL 最早一笔   11-23 09:30:00   11-24 09:30:00   11-25 09:30:00   11-27 09:30:00.083
```

**11-25 是干净对照** —— 那天窗口已经是 07:30,`option_subscription_check` 记着
SOXL 要了 140 个、列出 140 个,**整个盘前零成交**。

**起点 07:30 不改**:配额按天占、进程本来就得起着,所以对 SOXL 零成本,
而它正是收 QQQ 盘前腿的那段。

**第二句**:原文说旧的 09:15 起点「只接到最后十分钟(约每分钟 10 笔)」,
**没说是谁的腿**。重查 `option_ticks.db`:

```
11-23  只有 SOXL(212 个合约)
11-24  只有 SOXL(225 个合约)
11-25  SOXL 175 + QQQ 73      ← QQQ 是这天才加进来的
11-27  SOXL 140 + QQQ 60
```

**真正跑过 09:15 窗口的那两天根本没有 QQQ 数据。**「每分钟 10 笔」这个数本身
对得上,但它是 **QQQ 11-25 的**:09:15–09:25 有 105 笔,而那天 QQQ 盘前共
2,337 笔 —— 也就是说 09:15 起点只能接到这条腿的 **4.5%**。现在这句点名了 QQQ,
并写明哪几天才有它的数据。

`_quota_note` 原本把翻转写成「2026-12-01」,这次提前做了就成了假话,一并改掉。

### 要重启才生效

scheduler 启动时读这个文件、保存时回写它,**不重启不会生效**。

### 没进 git 的

`remote_backup.enabled` 继续是工作区 `false` / 仓库 `true`,和之前一样,没动。

## v0.105.2 - 墙标亮度只算有料的格子,并且不再算两遍 (2026-11-27)

patch 级。输出**逐字节不变**,这是纯粹的算术重排。新增 `_bright_norm`,
`_draw_wall_labels` 改走它。

### 两件事,风险等级不同

**(a) combined 模式下不再算两遍。**Bid/Ask 合并显示时,循环的两次迭代拿到的是
**同一个数组**(`bid[:n] + ask[:n]`),于是同一条管线跑了两遍、扔掉一个结果。
不是从代码推的 —— 在真窗口里插哈希探针实测:**179 次 combined 重绘,两次迭代的
源数组全部同哈希,179/179**。

**(b) 稀疏化。**`_percentile_norm(log1p(src)) ** gamma` 原本在整张 720×240
网格上跑,而实测真网格的占用率只有 **bid 10.8% / ask 11.9% / combined 22.4%**
—— 绝大部分时间花在零上。改成只算 `src > 0` 的格子再散回稠密数组,就是
`_single_rgba` 在 v0.104.5 已经用过的那套。

### 为什么必须散回稠密数组

这是和 `_single_rgba` **唯一的实质差别**:调用方取的是 `norm[lo:hi].mean(axis=0)`,
**空格子在分母里**。`_single_rgba` 的空格子只会变成 alpha 0,所以它可以不管。

### 逐字节等价的论证

1. `log1p(0)` 恰好是 0,且 `log1p(x) > 0` 当且仅当 `x > 0`,所以
   `log_g[log_g > 0]` 和 `log1p(src[src > 0])` 选出的是**同一批值、同一个 C 序**
   —— percentile 看到的数组逐元素相同,`ref` 相同。
   (次正规数也堵过:200 万个 1e-300…1e10 的随机量 + `5e-324` / `1e-320`,
   `src>0` 与 `log1p(src)>0` 的掩码始终相同,不存在正值被 log1p 压成 0
   而多塞一个零进 percentile 的情况。)
2. `0/ref` 裁剪到 0.0,`0 ** gamma` 对任何 **gamma > 0** 都是 0。
3. 全空时 `_percentile_norm` 原样返回输入(**float64**,不是 float32),
   所以这里返回 `np.log1p(src)` 而不是自己造一个零数组。

**验证:1,402 次无容差比对,0 失败** —— 16 个网格(两张真网格 + combined +
空 + 单格 + 全等值 + 5 档占用 + 质数边长)× 11 个 gamma(0.2…10.0)× 5 个视窗,
比的是 `tobytes()` + dtype + shape。

### 两个前提,靠调用方而不是靠算术

- **`src >= 0`** —— 它是累加的成交量,`_paint_column` 只做加法。NaN 或小于 −1
  的值会让稠密版出 NaN、稀疏版当成空,两边分叉。
- **`gamma > 0`** —— `np.power(0, 0)` 是 **1**。gamma 为 0 时稠密版会把**所有空
  格子变成满亮度**(实测整张均值 1.0000 对 0.1077),稀疏版留 0;gamma 为负
  稠密版出 inf。

**守卫钉在控件上,不是在代码里加分支。**`gamma <= 0` 从 UI 不可达
(`setRange(0.2, 10.0)`),加运行时检查就是不可达代码,跟 `_single_rgba` 里
「`ref<=0` 照抄不改进」的既定风格冲突;真正会发生的变更是**有人去放宽
`setRange`**,所以测试钉在那里。那条测试同时护住 `_single_rgba` —— 它已上线、
依赖同一条性质。

### 为什么这次的测试不能照抄 v0.104.5 那一套

`_single_rgba` 的等价测试比的是 `(norm * 180).astype(uint8)` 且 `norm < 0.02`
清零 —— **它把最后 1 个 ulp 量化掉了**。而这里出来的值要先沿列求均值、再和
`_WALL_MIN_BRIGHT` 比、再排序,**1 个 ulp 就能翻掉某个档位有没有标签**。
所以「v0.104.5 已经钉死过同一套算术」**不是一个能迁移过来的理由**,测试必须
同时断言返回数组**和**调用方取的那个 `mean(axis=0)`。

### 实测(同场次交替,4 对,分离模式 = 默认配置)

```
_draw_wall_labels 含子   base 5.191   −2.090 s (−40.25%)  CI [−2.256, −1.924]
CPU 总量                 base 45.34   −2.565 s ( −5.66%)  CI [−4.443, −0.687]
_percentile_norm 调用    604 → 0
ImageItem.paint          2881 两臂全同
addItem/removeItem       2,162 / 2,155 全同
[SAME]                   18/302 全同
RSS 末值                 325–327 MB 两臂全同
```

combined 模式(2 对):含子 `5.470 → 2.850`,**−2.620 s(−47.91%)**;
CPU −2.300 s(−4.18%,n=2 区间跨零);`_percentile_norm` **1741 → 1137**
—— 少掉的正好是墙标那 604 次。

### 口径订正:主量必须用「含子 s」,不是「自身 s」

`scripts/bench/bench_liq_hm.py:402` 单独包了 `_percentile_norm`,而「自身」会
扣掉被追踪的子调用。所以 **HEAD 上 `_draw_wall_labels` 的自身时间不含那 1.1 秒
归一化**,而分支的 `_bright_norm` 没被包、把那部分留在自身里 —— **拿两个自身时间
相比是拿两把不同的尺子**。实测差别:自身 3.21→2.21 是 −31%,含子 5.19→3.13 是
**−40%**。

**`_bright_norm` 故意不加进 bench 的 wrap 列表**,否则同一个洞从另一侧再开一次。

`_percentile_norm` 的**调用计数**当证据而不是当计时:分离模式下 604 → **0**,
这才是「稀疏路径真的接管了、不是和稠密版并行跑」的直接证据。

### 做它的理由是成本,不是收益 —— 这一条要写清楚

`TODO.md` 自己定的门槛是「CPU 总量 ≥8%」,而这个改动是 **−5.66%**。
**按同一把尺子,它和被毙掉的池化 spike 一样不达标。**

**差的是分母不是分子**:池化要新建一套对象池机制(半天 + 长期维护面)换
**1.4%**;这个是**一个 helper + 三行编辑**换 **5.7%**,而且算术逐字节恒等、
被 1,402 次无容差比对和两种模式的行为测试钉死,**风险近似为零**。

**所以别把它写成「达标」。**它是低成本改动,不是跨过了门槛。

### 测试

- `test_liq_hm_grid_fidelity.py` +7(稠密 oracle 留在测试文件里;5 档占用 ×
  5 档 gamma;空网格**断言 dtype 是 float64**;单格;combined;裁剪被真正触发
  这一条先断言前提再比对;每个用例额外比 5 个视窗的 `mean(axis=0)`,含
  `[0:1]`、`[n-1:n]` 退化窗)
- `test_liq_hm_wall_labels.py` +8(调用计数:combined **恰好 1 次**、分离**恰好
  2 次且两次数组不同**、分离模式**不构造 combined 网格**;标签文本与稠密 oracle
  **完全相同**,两种模式各一遍,并先断言夹具里真的有一个档位**贴着亮度地板**;
  gamma 控件下界;以及 gamma=0 真的会分叉的实测)

**11 个变异全部被抓。**其中 **M9/M10/M11 只有计数测试和控件测试能抓** ——
它们要是活着,就说明这套测试只测了算术、没测到这次真正做的两件事。

全量套件 **2770 passed / 6 skipped**。

### 顺手发现、不做的

combined 显示模式下 `_hot_rgba` 仍然跑**稠密**的 `_percentile_norm`,而且是
**1,137 次 / 300 秒**,比墙标那 604 次多得多,同一套稀疏化直接适用。
**但默认是分离模式,对实际使用零收益**,不做。

### 还不知道的

- **app 里的符号未知。**全部数来自 offscreen + 软件光栅 + `antialias=False`
  (app 是 True)+ 单窗口。收益在 Python/numpy 侧:app 里 Qt 更贵会稀释它,
  GPU 合成会放大它。
- **收益对占用率敏感。**10.8% / 11.9% / 22.4% 是这一个窗口(QQQ 2026-11-24
  14:50)的数。开盘高波动时网格更满,收益会缩 —— `_single_rgba` 的曲线是
  91% 占用时只剩 1.1 倍。没有第二个时段或标的的数据。
- **CPU 总量 −5.66% 的区间这次没跨零,但这是 n=4。**预先的功效估算说 4 对
  认不出 4-6% 的效应;这次落在显著侧是本场次噪声偏小,**不要当成这个口径
  以后都够用**。

## v0.105.1 - `option_window` 进仓库,订正 v0.104.7 的措辞 (2026-11-27)

patch 级。只动配置和文档,没有代码改动。

### v0.104.7 描述了一个没有被提交的改动

那一版的正文和 commit message 都写了期权时段的调整,但 `git show v0.104.7 --stat`
只有四个文件(`CHANGELOG.md` / `VERSION` / `analysis/liq_hm_window.py` /
`tests/analysis/test_axis_cache.py`)—— **`config/schedule.json` 不在里面**,
到今天仍是工作区的 ` M`。运行时一直是对的(scheduler 于 2026-11-27 01:58 重启,
从磁盘读到 07:30),缺口只在版本控制那一侧。本版把 `option_window` 这一块提进来。

### 订正:「`start` 从 09:15 改到 07:30」这个说法不准,而且后果说轻了

`git log -S'09:15' -- config/schedule.json` 是**空的** —— 这个值从来没出现在这个
文件的任何历史版本里。diff 是**整块新增**;`09:15` 是 `analysis/scheduler.py:725`
的 `_DEFAULT_OPTION` 代码默认值。正确说法是「配置里原本没有 `option_window`,
走的是代码默认」。

**而且「回到代码默认的 09:15」本身也是错的。**`_DEFAULT_OPTION["enabled"]` 是
**`False`**,`scheduler.py:1783` 的 `_launch_opt` 第一件事就是
`if not cfg.get("enabled", False): return`。所以这一块缺失不是「从 09:15 开始收」,
是**期权 tape 根本不会启动**。这就是它必须进仓库的理由。

### `remote_backup.enabled` 刻意留在工作区,不提交

同一个未提交的 diff 里还有 `remote_backup.enabled` 从 `true` 翻成 `false`
(S3 周备份,`cron: 0 20 * * 1`)。**这不是本次会话改的**,会话开始时就已经在那里。
按决定它**保持 false 但不进 git**,所以 `config/schedule.json` 在工作区会**长期
显示为 ` M`**。代价要记一笔:这个常驻的 ` M` 会掩盖以后对这个文件的误改 ——
这次 `option_window` 失踪两周没被发现,正是同一个机制。

## v0.105.0 - 主图的网格轴也走缓存,预算改成按窗口、进程级 (2026-11-27)

minor。v0.104.7/.8 只给热力图开的 `DeviceCoordinateCache` 现在也给主图开了,
同时预算模型从「按 plot 估、不累计」改成「**按窗口估、现场遍历进程**」。新增
`analysis/qt_axis_cache.py`,两个窗口共用。

### 为什么这次是按窗口而不是按 plot

主图**不是一个 PlotItem**,是一个 `GraphicsLayoutWidget` 里纵向堆的 **7 个**
(candle / volume / KD / CVD / ADI / DCVD / oflow),外加 splitter 右边两个独立的
`PlotWidget`(tick profile / session profile)—— 一共 **32 根**网格轴。

v0.104.8 的公式是 `本 plot 的网格轴数 x 整屏面积`,而且**不累计**:
`want = max(32MB, need*1.3)` 之后 `if cacheLimit() < want: setCacheLimit(want)`。
对它调 7 次,7 次算出同一个数,**只有第一次真的抬了上限** —— 七个 plot 拿到一个
plot 的预留。实测(模拟热力图 + 7 次主图调用,2560x1440):

```
热力图之后    cacheLimit = 73.1 MB
主图 plot0..6 cacheLimit = 73.1 MB   (7 次调用,上限纹丝不动)
```

**那个公式之所以从来没出事,只是因为它从来没有被求和过。**

正确的模型是:**一个窗口的多个 plot 是瓜分窗口面积的**,所以总需求 ≈
`单个 plot 上的网格轴数 x 窗口面积`,而不是 `plot 数 x 轴数 x 面积`。
用逐出法(先插一个 2 MiB 哨兵,对 `cacheLimit` 二分,看哨兵在哪个上限下活下来)
实测:

```
1500x950    1 plot : 10.27 MB   = 1.89 x 窗口面积
1500x950    7 plot :  9.28 MB   = 1.71 x
1500x950   11 plot :  8.53 MB   = 1.57 x
1920x1080   7 plot : 13.76 MB
真 TradeViewerQt @1733x1000 : 实测 8.59 MB,按可见轴 brect 预测 8.48 MB(差 1.3%)
```

**折叠行不改变总量**(1600x1000 下七行全开 8.78 MB,折叠三行 8.90 MB —— 剩下的行
长高了)。所以「两根轴的窗口面积」在所有量过的配置上都是上界,富余 6%-35%。

### 订正一:隐藏的网格轴占 0 字节,四根的计数是实际胃口的两倍

`PlotItem.updateGrid` 对 **top/bottom/left/right 四根都**调 `setGrid`,所以
`grid is not False` 筛出来是 4 根 —— 但 top/right 在本项目的每个 plot 上都是
**隐藏**的。两种独立方法证实它们不分配位图:

- **paint 计数**:强制 15 帧,`left/bottom` 各 33 次,`right/top` **全是 0**;
  设了 cacheMode 之后仍然是 0。隐藏项不进 `drawItemHelper`,而位图是在那里惰性
  分配的。
- **逐出法按字节读**:同一个 7-plot 窗口,只给 2 根设缓存 **9.28 MB**,给全部
  4 根设缓存 **9.28 MB** —— 一个字节都没多。

**后果是一个活着的假阴性。**v0.104.8 的代码在 3840x2160 上算出 **126.6 MB**、
超过 96 MB 硬顶,于是**连热力图自己都一根都不缓存**;真实需求只有 63 MB,本来
装得下。125%/150% 缩放下同理。这台机器是 2560x1440 DPR 1.0,暂时没被咬到。

### 订正二:那张尺寸表是对的,是代码和它对不上账

上一版我说「如果隐藏轴不占预算,CHANGELOG 那张表会系统性高一倍」。**方向反了。**
精确复算 v0.104.7 实测的两根 brect `1498x836` 与 `1445x838`:
`(1498*836 + 1445*838) * 4 B = 9.397 MiB` —— **正是表里的 9.40 MB**。
**那张表描述的一直是 2 根可见轴,它是对的;对不上的是代码的判定规则,它按 4 根
算、是表格的两倍。两者从来没有对过账。**

### 订正三:那个「约 7 倍」不能外推

v0.104.8 写的「两窗都缓存 6.47/8.36 ms/帧,比只缓存热力图快约 7 倍」来自一个
**合成替身** —— 那个 7-plot widget 只有曲线和轴,没有 K 线、十字线、两个 profile
面板、任何叠加层,而且每帧强制 `viewport().update()`。**方向可信,倍数不可外推。**

真正的机制是**按帧的种类分化**的(1600x1000,四轮交替,弃首轮取中位):

```
只移动十字线(不碰轴)                   50.90 ms -> 3.57 ms   -93.0%
setData(不碰轴)                        49.68 ms -> 3.67 ms   -92.6%
setTicks + setXRange + setYRange(碰轴)  70.12 ms -> 76.62 ms   +9.3%
```

**盈亏平衡点:失效帧占比 < 87.9% 就赚。**裕度非常大,这才是这个改动值得做的理由。

### 本版的三个设计决定

**1. 预算现场遍历,不用累加器。**热力图窗口是 `WA_DeleteOnClose`,每次打开都
新建、关闭即销毁。模块级单调累加的算术是:主图 28.13 MB → 开热力图#1 committed
56.25 → **关掉再开 #2:(56.25+28.13)*1.3 = 109.7 MB > 96 MB → 拒绝**。
一场里开关两次热力图就把优化静默关掉了。现在每次调用遍历 `topLevelWidgets()`
数「已经持有缓存轴的窗口」,无状态,窗口关了自动消失,也不依赖调用顺序。

**2. 上界取「屏幕与窗口的较大者」。**窗口是可以比一块屏幕大的 —— 桌面上是横跨
双屏,测试里则是常态:offscreen 的屏幕报 800x800,而真 TradeViewerQt 建在
1733x1000、实打实占 8.48 MB,对着一个 4.9 MB 的屏幕预留。取 max 永远不比取屏幕差。
(**之后**被拖到第二块屏上仍然在上界之外;2560x1440 DPR 1 下硬顶还剩 70 MB 余量。)

**3. 硬顶 96 → 128 MB,余量从 `x1.3` 改成 `+8 MB` 固定值。**
`x1.3` 乘的是累计和,第二个窗口要替两个窗口各付一遍 30% 的虚头。
抬高上限**本身不花内存**(Qt 按需插入),所以 128 这个数是**内存政策,不是测量**。
它放行什么:

```
2560x1440 DPR 1.00  两窗    56.3 MB   ok
2560x1440 DPR 1.25  两窗    92.2 MB   ok     <- 96 MB 会拒绝,而这是常见设置
2560x1440 DPR 1.50  两窗   132.7 MB   拒绝
3840x2160 DPR 1.00  单窗    66.4 MB   ok
3840x2160 DPR 1.00  两窗   132.7 MB   拒绝
```

### 像素不再是零容差 —— 这是本次唯一一条不如热力图的

热力图在 DPR=1 下是逐字节相同的,**主图不是**。先做 A/A 对照确认是确定性的
(不缓存两次 = 0 px,缓存两次 = 0 px),然后:

```
真 TradeViewerQt 1733x1000  : 53 px 不同(0.0031%),最大通道差 124
   resize 到 1280x820       :  1 px
7-plot 复制品 1600x1000     :  3 px
```

差异是两类:网格线低一个色阶(27,27,47 → 26,26,46),以及偶发单个轴线像素掉到
背景色(150,150,150 → 背景)。全部落在轴项矩形边界上。**疑似 device rect 对齐
取整,机制未证实。**DPR=1.5 时主图 **2.81%-7.08%**,比热力图当初的 4-5% 更糟。

**测试里的零容差只对热力图断言,没有让它跨窗口继承。**

### 一把比 CPU 剖面好用的尺子

缓存命中时 Qt 直接 blit、**根本不调 `paint`**,所以 `AxisItem.paint` 的计数就是
失效次数。实测:20 个十字线帧,不缓存 280 次 paint、缓存 **0** 次(命中率 100%);
20 个 redraw 帧,280 对 **140**(50%)。
**在真 app 里挂这个计数器跑一场就能直接读出失效帧占比**,比拿 py-spy 去跟 19%
的跨批次漂移搏斗又便宜又准。这是下一步唯一还需要在 app 里做的事。

### 测试

`test_axis_cache.py` 从 16 个增到 **25 个**。新增覆盖:一次调用覆盖 7 个 plot、
两窗相加后第二窗被拒、关窗后重新放行(反单调累加)、真实计数器看得见第二个窗口、
窗口不把自己算进去、隐藏网格轴也设缓存、**真 TradeViewerQt 的 32 根轴全部被缓存**
(删掉 viewer 里那一行调用会红)、窗口大于屏幕时按窗口算。

**12 个变异全部被抓**:四根计数、不累计、把自己算进去、静默拒绝、不抬上限、
忽略 DPR、不分网格轴、按 plot 收费、跳过隐藏轴、忽略窗口大于屏幕、viewer 不调用、
viewer 漏掉两个 profile。

其中两个是补测试补出来的 —— 它们在第一轮**活了下来**:`exclude` 参数当时是没有
任何测试能到达的死代码;而我为它写的第一版测试**本身是假的**,它 patch 了
`QGuiApplication.primaryScreen`,但**已显示的窗口读的是自己的屏幕**,那个 patch
从来没被查询过。

全量套件 **2756 passed / 6 skipped**。

### 还不知道的

1. **真实会话里失效帧的占比** —— 唯一真正决定净收益的数,离线量不了,但上面那个
   paint 计数器一场就能给出。
2. DPR=1 那 53 个像素的根因。
3. 真 app(原生光栅)下 -93% / +9.3% 的**幅度**能保留多少 —— offscreen 软件光栅
   给出的是符号和量级,不是数值。
4. 窗口横跨双屏是否真的会被用到(「屏幕是上界」唯一已知的反例)。

## v0.104.8 - 轴缓存的尺寸守卫,以及 v0.104.7 的三处订正 (2026-11-27)

patch 级。v0.104.7 的性能收益**复核通过而且比它自己报的更大**(配对重测
106.23 → 48.06 s,**−54.8%**,区间不重叠),但它的三条支撑性陈述是错的,
而且有一个没守卫的悬崖。**v0.104.7 的正文不改**(tag 已打,后面的会话会照着
引用),订正写在这里。

### 订正一:「`generateDrawSpecs` 调用 0 次」是假的

v0.104.7 写着「300 秒里 `generateDrawSpecs` 调用 **0 次**,刻度从来没重算过
(这也证伪了 `setTicks` 优化)」。**实测**:

```
AxisItem.setTicks           1,137 次
AxisItem.generateDrawSpecs  1,142 次
AxisItem.paint  bottom      1,139 次
AxisItem.paint  left            3 次
```

`_render` 每次渲染都对底轴调 `setTicks`,而 pyqtgraph 的 `setTicks` 就是
`picture = None; update()`。**我把折叠 profile 里的「0 个采样」读成了「0 次调用」**
—— 这正是 `TODO.md:466` 记过的那个坑的又一次发作。

**那个结论本身仍然成立,但理由要换。**直接测了:加上「tick 列表没变就不调
`setTicks`」之后,1,137 次里 **1,106 次是冗余的**,底轴 paint 从 1,139 掉到 **33**、
`generateDrawSpecs` 从 1,142 掉到 36 —— 而 **CPU 中位 41.22 对 40.80,区间重叠,
没有收益**。所以正确的说法是「**测过,去掉 97% 的冗余 `setTicks` 对 CPU 的影响
小于尺子噪声**」。

### 订正二:那条「预算不变式」测试不做它宣称的事

v0.104.7 写着「以后谁给主图也加缓存,测试会红」。**假的** —— 它只对热力图自己
的四根轴求和。复核实际建了第二个窗口、给它 28 根网格轴都设了缓存、占 9 MB,
**那条断言照样 PASS**。

本版改成**进程级**:遍历 `topLevelWidgets()` 的所有场景,把每一根**可见且已缓存**
的轴按 `boundingRect × devicePixelRatioF²` 加起来。外加一条对照测试,证明它
**确实**看得见第二个窗口 —— 而不是再次断言它看得见。

(顺带:第一版漏掉了 `findChildren` 不包含控件自身这件事,而独立的 `PlotWidget`
**本身就是** `GraphicsView` —— 那正是这类求和变成空话的方式。)

### 订正三:方向反了,给主图加缓存是收益不是风险

那个 45% 倒退是 **10 MB 默认上限下**的现象,而 **v0.104.7 自己把上限抬到了
32 MB**。两窗需求 9.5 + 7.9 = 17.4 MB,**装得下**。复核在 32 MB 上限下实测:

```
两窗都不缓存                      62.04 / 63.60 ms/帧
只热力图缓存(= v0.104.7)          55.74 / 51.65
两窗都缓存,32 MB                   6.47 /  8.36   ← 比 v0.104.7 快约 7 倍
两窗都缓存,10 MB(那个倒退)        86.78 / 85.47
```

**所以「给主图也加缓存」是下一个最大的收益,不是要防的事。**已记入 `TODO.md`,
但**它的验收必须在 app 里做** —— 这把尺子只有一个窗口,看不见两窗交互,而那
正是第一版形状的 45% 倒退逃过去的原因。

### 本版真正改的:尺寸/DPR 守卫

位图需求是**屏幕尺寸**的函数,而第一版没有任何检查:

| 尺寸 | 需求 | 对 32 MB |
|---|---|---|
| 1500x950 | 9.40 MB | ok |
| 1920x1080 | 13.96 MB | ok |
| 2560x1440 | 25.64 MB | 已过半 |
| **3840x2160** | **59.45 MB** | **超了** |

DPR=1.5 时每行再 ×2.25。**也就是说 4K 屏上把热力图最大化,v0.104.7 会静默进入
那个「每次 paint 都未命中 = 渲染进位图再 blit」的状态,比不缓存还慢。**

现在按**窗口所在屏幕**(不是当前窗口尺寸 —— 窗口可以被拖大,而这段代码只跑一次)
在当前 DPR 下算需求,必要时把上限抬到 `_PIXMAP_CACHE_MAX_KB = 96 MB` 为止;
**装不下就一个都不缓存,并打一行日志**(`flush=True`,因为 Qt/uv 进程的 stdout
是块缓冲)。

尺子上没有变化:1500×950 下仍然缓存,单次 47.16 s,`ImageItem.paint` 2881。

### 测试

`test_axis_cache.py` 从 10 个增到 **16 个**。新增:进程级预算不变式 + 证明它
看得见第二窗口的对照、三条拒绝路径(超大屏关闭 / 普通屏仍开启 / 2560×1440 抬
上限)、一条**由 DPR 决定成败**的用例(同一块 2560×1440 的屏,100% 装得下、
200% 必须拒绝),以及把命中率测试扩到**底轴**并驱动真的 `_render`。

**命中率测试第一版看不见真正的失效**:它只查左轴,而且 fixture 里停了列定时器,
`_render` 从不触发、`setTicks` 从不被调 —— 底轴的缓存其实几乎从不命中,
而那正是这个测试类自己点名要防的那一种。现在记录下来了(不修:去掉冗余
`setTicks` 已测过,无收益)。

5 个变异全部被抓:没有尺寸守卫、静默拒绝、不抬上限、忽略 DPR、不分网格轴。

全量套件 2747 passed / 6 skipped。

### 另外两条口径订正

- **「基线 56.47 s」这个说法撤回。**同一批次内三次的离散是 **±4%**,跨批次(相隔
  一两小时)中位漂 **19%** —— 而 113.78 → 104.56 → 112.11 这条链里有一段
  **没有任何代码改动却涨了 7.2%**。**只能用同场次的配对基线,绝对值跨场次不可比。**
  顺带把叠加层 spike 的门槛从「收回 ≥ 3.6 s」改成「**≥8% 且区间不重叠**」——
  3.6 s 在今天的基线上已经掉到尺子自己的分辨率以下了。
- **`_single_rgba` 占 CPU 的 6.7%,不是 76%。**那个 76% 的分母是「离线 numpy
  下界」,不是整进程。在 HEAD 上重测的归因:叠加层 26.7%(绝对量 13.5 s)、
  Python/numpy 合计约 22%、**其余 78% 是 Qt**。

## v0.104.7 - 网格轴画一次就够了:112 → 56 s (2026-11-27)

patch 级。DPR=1 下输出**逐像素不变**。

### 为什么坐标轴会是最大的单项

实盘剖面里 `AxisItem.paint` 是最大的单项叶子,而且 **95.5% 的采样在
`AxisItem.py:999 self.picture.play(p)`** —— 重放一个**已经缓存好的** QPicture,
`generateDrawSpecs` 调用 **0 次**,刻度从来没重算过。所以「少算点刻度」这个方向
不存在(早前我提过的 `setTicks` 优化**就是被这条证伪的**)。

离屏构造真窗口,逐轴量:

| 轴 | grid | boundingRect | ms/paint | 图元字节 |
|---|---|---|---|---|
| 热力图 左轴 | 38 | **1498x836** | **13.662** | 3,931 |
| 热力图 时间轴 | 38 | 1445x838 | 7.728 | 2,640 |
| 主图 左轴 | False | 43x512 | **0.138** | 3,376 |

**图元字节数几乎一样,耗时差 99 倍。**pyqtgraph 的 `AxisItem.boundingRect` 在
`grid` 非 False 时**与联动视图求并集**,所以一个开了网格的轴,它的重绘区域是
整个绘图区而不是那条 43 像素宽的窄条。**贵的是面积,不是画的东西。**
可见轴面积合计:热力图 1.73 个整窗、主图 1.48 个整窗。

### 改法

`DeviceCoordinateCache`,把重放变成位图 blit。

| | 三次 | 中位 |
|---|---|---|
| 改前 | 117.72 / 112.11 / 109.83 s | 112.11 |
| 改后 | 62.19 / 56.47 / 53.64 s | **56.47** |

**−49.6%,区间完全不重叠**(`bench_liq_hm.py` warm US.QQQ,`MOOMOO_AA=1`,
交替三轮 —— 同一台机器两组之间会漂 7.7%,不交替就会得出错的结论)。
`ImageItem.paint` 六次全是 **2881**,RSS **+11 MB**。

### 第一版的形状是 45% 的倒退,这条最该记住

最初的做法是 patch `pg.AxisItem.__init__`,**全局生效**。在单窗口的尺子上它看着
更好(−51.7%),但 **app 条件下是倒退**:

```
两窗都不缓存                 66.81 ms/帧
只热力图缓存(10 MB 上限)     54.49 ms/帧
两窗都缓存(10 MB 上限)       96.55 ms/帧   ← 比完全不缓存还慢 45%
两窗都缓存(64 MB 上限)       10.34 ms/帧
```

Qt 把 `DeviceCoordinateCache` 的位图放在**进程全局**的 `QPixmapCache` 里,默认
上限 **10 MB**,而热力图 9.5 MB + 主图 7.9 MB = **17.4 MB**。
**超订不会退化成「没有缓存」,它会颠簸** —— 每次 paint 都是未命中 = 渲染进位图
**再**blit,严格比直接画更多活,而且从外面完全看不出来。

所以最终形状是:**只给热力图自己的网格轴设**(写在 `_build_chart` 里,不是
patch 类),外加显式 `QPixmapCache.setCacheLimit(32 MB)`。非网格轴不设 ——
那是 0.138 ms 的东西,加个位图只是白占共享预算。

### 代价,写出来免得以后当白捡的

- **内存 +11 MB**(位图在主存,全额计入 RSS,不在显存 —— 实测过)。
- **两根轴同时失效的帧会慢 2–17%**,也就是**斜着拖动或缩放**的时候
  (45 ms 的帧上 +2…+7 ms)。其余全是大幅净赚,**十字光标移动快 61–70%** ——
  现在每动一次光标要整幅重放两根轴。
- **只在 DPR=1 下逐像素相同。**实测 DPR=1.5 有 4–5% 的像素不同、单通道最大差 22。
  这台机器注册表和真实平台插件双重确认是 100%,但换一块 150% 的屏就不成立。
  pyqtgraph 上游 `AxisItem.py:148` 把这同一行注释掉了,旁边写着 Qt 4.6 的一个
  缓存显示错误的 bug —— 那是 2010 年、我们在 Qt 6.11,但那正是像素测试存在的理由。

### 一个必须说清楚的口径

实盘剖面里 `AxisItem.paint` 是 7.01% 单核,但:**同一周另一份剖面给的是 3.97%
(两次差 1.8 倍)**,而且**折叠栈里没有窗口身份** —— 那 7% 是热力图 + 主图 +
MultiVP 的合计,**热力图在里面占多少没有量过**。所以上面那个 −49.6% 是
**尺子上的数**,不能换算成「实盘省了多少」。

### 测试

新增 `tests/analysis/test_axis_cache.py`(10 个),四组各守一种无声失效:
缓存没应用、应用到所有轴(那个 45% 的倒退)、设成全局、以及缓存每帧都失效。
含**逐像素零容差**比对(默认视图 / 缩放 / 半像素平移 / resize 后)和一条
**预算不变式** —— 以后谁给主图也加缓存,测试会红,而不是悄悄慢 45%。

4 个变异全部被抓。其中「只缓存网格轴」那条的测试第一版是**空的**(热力图四根
轴 grid 全是 38,循环里没有负例),改成在一个现建的无网格 PlotWidget 上断言
才抓得住。

全量套件 2741 passed / 6 skipped。

### 顺带:期权收集窗口 09:15 → 07:30

`config/schedule.json` 的 `option_window.start` 改到 07:30。SOXL/QQQ 都是 ETF
期权,tape 跑 **07:30–09:25** 和 **09:30–16:15**;`db/option_ticks.db` 三天实测:
每天最后一笔都是 `16:14:5x`、之后为零,而 `09:25–09:29` 三天全空 —— 两个边界
精确落在这上面。旧的 09:15 把盘前那段整个错过了,只赶上最后十分钟的零头
(约 10 笔/分钟)。

有效的原因是**这个窗口控制进程生命周期**:收集器自己的 `_SESSION_OPEN_ET=09:20`
只管 greeks 采样,注释写明 **TICKER 订阅在整个进程期间都在**。

两个口径:07:30 选合约时 `last_price` 是昨天的常规收盘,选择带(SOXL ±80%、
QQQ ±15%)足够覆盖隔夜移动,但**跳空超过带宽就会围着错的中心选**,直到下一次
重选。另外 **scheduler 只在启动时读一次配置**,而且它的保存路径
`merged = {**on_disk, **self.cfg}` 只保护 `scanner` 一个键 —— **不重启就点保存,
这个改动会被内存里的旧值覆盖回去。**

## v0.104.6 - MultiVP 每 30 秒的那次刷新:518 → 164 ms (2026-11-27)

patch 级。来自一份 300 秒的**实盘** py-spy 剖面(夜盘,主图 + 热力图 + MultiVP
三窗同开)。

### 归因一开始是错的,这条值得先写

剖面说 `kline_store.close` 占 MultiVP 刷新成本的 **56%**。照着这个去优化 close
是打错靶子 —— 离线分相位消融:

```
照搬出厂设置            总 486 ms   其中 close 344 ms
去掉 clear_coverage     总 103 ms   其中 close  11 ms
只开+关,什么都不写      总  19 ms   其中 close 2.5 ms
```

**`close()` 本身是 2.5 ms。**它变成 344 ms,是因为 `clear_coverage` 的那条
`DELETE` 让关闭时的 checkpoint 必须重写整个 1 GB 的库。**真正的靶子是 DELETE。**

而且那条 DELETE 在这条路上**是空转**:`force_refresh` 本来就跳过 `missing_days`
检查,所以这条路根本不读 coverage;`clear_coverage(昨天..明天)` 删掉的行,
`mark_covered` 几行之后又原样写回去。**viewer 每 30 秒付一次全库 checkpoint,
只为了删掉它马上要写回的行。**

### 改了什么

`fetch_klines` 加一个 `live_refresh` 参数,只由 `multi_vp_window._sessions` 的
定时器分支传。两件事绑在一个开关上,因为**单独设任何一个都是错的**:

- **跳过 coverage 的 DELETE**(上面那条)
- **DuckDB buffer pool 上限 256MB**。不设时 DuckDB 按系统内存的 80% 开,
  这台 32 GB 的机器上是 25 GiB 上限 —— 打开并 checkpoint 一个 1 GB 的库就能
  把进程的常驻集抬上去几百 MB。**不能做默认值:回测要大内存池。**

`live_refresh` 不带 `force_refresh` 会抛 `ValueError` —— 没有 `force_refresh` 时,
coverage 行正是决定要不要调 API 的东西,留一行陈旧的会把缓存**无声地焊死**。

### 量到了什么

驱动**真的 `KlineStore`**(不是裸 DuckDB),1.03 GB 真库的副本,8 轮取中位
(丢掉第一轮的冷文件缓存):

| | 旧 | 新 |
|---|---|---|
| 总墙钟 | 518 ms | **164 ms** |
| CPU | 547 ms | **172 ms** |
| 其中 close | 394 ms | **68 ms** |
| 峰值 RSS | 776 MB | **377 MB** |

这条路**每 30 秒跑一次,而且在 GUI 线程上**(`refresh_live` 的 docstring 自己
写着 "The fetch blocks the GUI thread, which the main chart shares")。剖面里
它是 **1.49% 单核 = 进程 CPU 的 3.5%**,但它真正的份量在内存:实盘观测到进程
私有提交每约 30 秒摆动 **580 MB**,离线把这个现象完整复现出来(690/700 MB)。

**没有验证的**:这个库在 viewer 开着时以约 256 KB / 30 秒 的节奏增长
(约 360 MB/天,而 DuckDB 不回收文件空间)。跳过 DELETE 应该会减少写入 churn,
**但我没量过改动后的增长率**。

### 一个本来就存在的风险,记下来但没修

DuckDB 1.5.2 在 Windows 上对库文件加**排他 OS 锁,只读也一样** —— 实测第二个
进程连只读都开不了,0.4 秒抛 `IOException`,不重试不等待。而 `fetch_klines`
没有任何重试。

viewer 开着 MultiVP 时每 30 秒持锁约 0.5 秒**加一次网络往返**(连接在发请求
之前就打开了)。撞上这个窗口的有:`backtest/run.py`、`audit.py`、`fvg_inspect.py`、
`compare_versions.py`、`screener.py`,以及 scheduler 以子进程拉起的 6 个 watcher。

**这不是本次改动引入的**,本次也没修 —— 只是把窗口从「0.5 秒 + 网络」缩短了
一点。详见 `TODO.md`。

### 顺带:尺子的一处失真,以及抗锯齿

`scripts/bench/bench_liq_hm.py` 只 import `liq_hm_window`,而
`pg.setConfigOptions(antialias=True)` 在 `trade_viewer_qt.py` 里 —— 所以
**这把尺子一直在抗锯齿关闭下跑,而 app 是开着的**。加了 `MOOMOO_AA` 开关并
写明;**默认不动**,因为 v0.104.5 起的数都绑在现在这个设置上。

A/B(交替三轮,区间不重叠):AA 开 106.31/109.53/111.47,AA 关 98.33/98.92/97.22,
中位差 **11.2 s / 300 模拟秒**,相对 10.2%。

**这是关于那把 harness 的陈述,不是关于 app 的。**而且它**不能外推到主图**,
理由是机制不是样本量:`AxisItem` 源码里 `setRenderHint(Antialiasing, False)` 是
**无条件**的,`ImageItem` 根本不读这个选项 —— 只有 `PlotCurveItem` 读。实盘剖面
里主图全部 `PlotCurveItem.paint` 是 **2.65% 单核**,那是关 AA 在主图上的全部上界。

全量套件 2731 passed / 6 skipped。

## v0.104.5 - 热力图只给有东西的格子上色;回放台进仓库 (2026-11-26)

patch 级。输出**逐字节**不变 —— 不是近似,是算术。

### 一直在给 90% 的空格子算颜色

`_single_rgba` 把 `log1p → 分位归一化 → gamma → uint8` 整条管线跑在整张
720×240 网格上。但那张网格**只有约 9.7% 非零**,而且这是结构性的:画出来的
价带宽度是 `(hi-lo) + max(hi-lo, mid*2%)`,近触深度只占其中一小块。

改成只在非零格上算。**输出逐字节相同**,理由是算术不是容差:

- `log1p(0)` **精确等于 0**,而 `_percentile_norm` 本来就按 `log_g > 0` 选样本
  —— `log1p(x) > 0` 当且仅当 `x > 0`,所以空格对分位数没有贡献,两边一样。
- `0 / ref` 裁剪后是 `0.0`,`0 ** gamma` 对任何正 gamma 都是 0。
- 空格的 alpha 是 0 两次:`int(0 * 180)` 是 0,而 `norm < 0.02` 那一刀本来也会
  把它打成 0。

RGB 三个通道两边都是整张常数填充。所以空格在新旧两条路下都是 alpha 0。

### 量到了什么

验收尺子:`scripts/bench/bench_liq_hm.py warm US.QQQ "2026-11-24 14:50:00" 300`,
`BENCH_PROC=1`。**各跑三次,比区间不比单次**:

| | 三次 | 中位 |
|---|---|---|
| 改前 | 113.78 / 107.98 / 116.16 s | 113.78 |
| 改后 | 104.56 / 105.83 / 103.14 s | **104.56** |

**两个区间完全不重叠**([103.14, 105.83] 对 [107.98, 116.16]),中位降
**9.22 s = 8.1%**。`ImageItem.paint` 六次全是 **2881** —— 没有顺手改掉重绘频率,
那会是另一个需要单独论证的改动。

微基准上单次是 7.085 → 1.549 ms/边(4.57x),密度敏感性:10% 占用 5.4x、
33% 2.1x、55% 1.6x、91% 1.1x —— **任何密度都不倒退**。

### 一个实现陷阱,写在代码里也写在这

`rgba[..., 3]` 是**跨步视图**,对它 `.ravel()` 返回的是**拷贝** —— 往里写 alpha
会落进临时对象然后被丢掉,整张图全透明。必须 `rgba.reshape(-1, 4)[mask, 3]`,
在连续的 base 上 reshape 才是真视图。

### 测试

`test_liq_hm_grid_fidelity.py` 加 11 个(unittest 风格,跟该文件一致),旧实现
留在测试文件里当 oracle,断言 `np.array_equal`、**零容差**。覆盖四个 gamma、
五档密度(2%–95%)、空网格、单格、全等值、以及专门拖高 ref 让 `norm < 0.02`
生效的用例;另有一条专门抓上面那个 ravel 陷阱(只检查 alpha 到底写进去没有,
因为等价性测试在 oracle 也有同样 bug 时抓不到它)。

5 个变异全部被抓,其中 ravel 那个连文件里原有的 `TestEqualBrightnessPerDoubling`
都一起炸了。

全量套件 2728 passed / 6 skipped。

### 回放台进仓库:`scripts/bench/bench_liq_hm.py`

它此前只活在临时目录里,而后面每一步的验收都要它 —— 这正是这个项目反复栽的地方
(「改前改后没法比」)。进仓库时清掉四处:

- 两处硬编码的绝对路径,改成从 `__file__` 推
- **里面带着的 `_single_rgba` 实验副本** —— 那东西现在进模块了,留着就是第二份
  实现。这个文件上一次坏掉就是因为它还引用着 v0.104.2 改名掉的 `_raw_snaps`
- 头部 docstring 写的是旧用途
- `_SnapshotWorker` 的打桩**是承重的**,但没写明:不打桩的话,回放旧交易日时
  `store.latest_ts()` 返回的是**数据库里最新的那行**(`_load_history` 的
  `latest_ts` bug,仍未修),那个时间戳落到 fill 列上,absorb 查询的 `end`
  往前跳,**一次拉回 877,105 条 tick**(真实 12 分钟窗口只有 8,272 条)。

docstring 里现在写明了它**不是什么**:offscreen 软件光栅不是你显示器上的 GPU
合成、没有 OpenD、只有一个窗口而实盘里主图和它共用 GUI 线程。以及
**`BENCH_PROC=1` 不加就什么都不画** —— 不加时报 ~21 s、paint 从 2,881 掉到 7,
因为 Qt 绘制占这个窗口 CPU 的约 79%,不加这个开关量的是另外那 21%。

## v0.104.4 - 近触裁剪:两处纯逻辑化简,39 倍 (2026-11-26)

patch 级。输出逐位不变 —— 120,032 次真实单边调用 0 分歧。

### 它一直在每次推送上跑,而 docstring 说它不是

`_near_touch_cutoff` 的 docstring 写着:

> `O(n) on <=60 levels, called only when the price band is first set or
> rebuilt (not on every tick) -- negligible cost either way.`

**四句话全错**,而这正是它一直没被看过的原因:

- **每次推送都跑。**`_maybe_init_price_range` 在它自己的任何条件判断**之前**
  就买卖各调一次,而 `_on_push` 无条件调它 —— QQQ 约 6.5 次/秒。
- **不是 ≤60 档。**120,032 次单边调用里 **88.5%** 超过 60 档,中位 80,最大 116;
  QQQ 单边中位 96。
- **渐进上是 O(n²)**,不是 O(n)。但实测到 n=320 都接近线性,二次项在工作区间
  里根本没抬头 —— 所以这条是四条里最不要紧的。
- **不 negligible。**实测 **2.3–3.9 ms/推送**,QQQ 推送率下是**单核 1.5–2.3%**。

### 两处化简,都是纯逻辑

- **`threshold >= med` 恒成立**(gaps 取绝对值所以 `med >= 0`;`mad > 0` 时加一个
  非负项,`mad == 0` 时是 `max(med*5, 0.05)`)。所以**不大于中位数的 gap 不可能
  break,第二次 median(MAD)根本不用算** —— 跳过 74% 的迭代。
- **`keep` 摸到 `max_keep` 就定了**:`keep` 单调不减,返回值两边都被它夹住。
  真实数据里 71.2% 的调用会走到。

再把 gaps 保持有序(`bisect.insort`),中位数从 partition 变成下标查。

**38.9 倍**(2.342 → 0.060 ms/推送)。内存不变 —— 这个函数不驻留任何东西。

**绝对值的口径更正(2026-11-26 复核)**:上面那两个毫秒数来自一个 98.5% 落在
盘后的样本,**不要当盘中的数引用**。同一对实现在 **QQQ RTH** 上是
**4.589 → 0.0975 ms/推送**,推送率实测 6.75–6.97/s。**比例 38.9x 成立**,
两个绝对值只在那个混样本上成立。

### 被纠正的一个口径

早前把这块排成第一优先,依据是一个「14–16%」。**那是 cProfile 的 cumtime 占比,
不是 CPU 占用** —— 确定性 profiler 对这个函数的放大倍率实测 1.92x,而它周围的
numpy/Qt 都是 C 级工作、几乎不被加权(一次单边调用被记 6,095 次 Python 层调用)。
墙钟口径只有单核 1.5–2.3%。仓库里也**不存在任何 profile 产物**,
`TODO.md:487` 自己写着「没有任何测量」。**这个 14–16% 不可复现,不该再被引用。**

这跟 `TODO.md:466-470` 记过的是同一个坑的另一种穿法:用 profile 占比当成本。

### 真正在跑的规则不是 MAD

一分钱的 tick 网格让 gap 多重集被 0.01 主导,`mad` 在 **93.3%** 的迭代上是 0,
**64.7% 的 break 由回退分支 `gap > max(5 x 中位gap, $0.05)` 决定**。
调 `_NEAR_TOUCH_MAD_MULT` 在九成以上的时候什么都不会发生 —— 以后要调先知道这个。

`_NEAR_TOUCH_MAX_LEVELS = 60` 的注释也改了:它原来说 60 是「一个完整 L2 快照的
单边深度」,实际 88.5% 的调用超过它,所以它几乎总在夹。

### 测试

新增 `tests/analysis/test_near_touch_cutoff.py`(105 个)。这个函数此前**零测试
覆盖**。文件里保留旧实现作为 oracle,所有断言都是「两者逐元素相同」,所以模块里
删掉 numpy 版之后它仍然有效。

取样不是随机的 —— 真实分支率极度不均(`n <= min_keep` 只占 0.01%,空列表 0%),
随机 40 次单边调用命中早返回的概率约 0.4%。改成**按分层各取一本真实盘口**
(13 个分层,从 11,983 次调用里走出来),三个真实数据里不出现的分层
(6–10 档、11–59 档、恰好 59)用合成用例,再加 seeded 差分 fuzz 约 8,000 本。

另外用 `db/order_book.db` 做了一次大规模回放:**7 天 x 2 标的 x 4 时段 =
120,032 次单边调用,0 分歧**。没有跑全库 —— 274 万本 x 两个实现约 5 小时,
分层抽样给的证据强度没有实质差别。

### 下一步的锚点 —— **本节原文已撤回(2026-11-26 当天复核)**

这里原本写着「真正的大头不是让这个函数更快,而是别每次推送都调
`_maybe_init_price_range`,频率从 ~6.5/s 降到每列一次就是 7 倍,**和本次改动
是相乘关系**」。**两句都错。**

- **节流只值单核 0.061%**(RTH 实测:真方法 0.121 ms/推送,拆分后只查 touch
  0.013 ms/推送)。它**不是**大头。
- **两者在这个区间里是替代品,不是互补品。**它们打的是同一个乘积
  `单次成本 x 频率` 的两个因子,可用总量约 25 ms/s —— cutoff 优化单独拿走
  24.2,节流单独拿走 24.8。先做 cutoff 是**更优**的顺序:拿到的量差不多,
  却完全不碰行为。
- **真正的大头是 `_single_rgba`** —— 两边各一次,真实网格 720x240
  (`n_price` 是 spin 的下限,`_bins_for_window` 会抬到 220–260,不是 toml 的
  100),**11.57 ms/渲染**,渲染率实测 3.6–4.0/s → **单核约 4.2%**,占 LiqHm
  Python/numpy CPU 的 76%。`_draw_wall_labels` 把
  `log1p → percentile → gamma` 这条和渲染器一样的管线又跑两遍
  (7.58 ms/重绘,0.8–1.5%)。以上是离线 numpy 的**下界**,不含 Qt paint。

决定、完整数字、以及顺带量到的一条正确性问题(两个交易日 321,078 次推送里
`out_lo`/`out_hi`/`too_wide` **一次都没触发过**,价带全靠 `touch_outside` 撑着)
记在 `TODO.md` 的「不做:`_maybe_init_price_range` 的每推送节流」一节。

两层拆分本身是**可行**的,这点没被推翻:`:1908` 取的 `bids[0]`/`asks[0]` 来自
`:1842` 的全量排序列表而非 cutoff 后的前缀,所以一趟 min/max 与它逐位等价,
`touch_outside` 那个报过案的行为不会回来。不做的理由是量太小,不是有风险。

全量套件 2721 passed / 6 skipped。

## v0.104.3 - 删掉从未接上过的档位归因 (2026-11-26)

patch 级。纯删除,没有行为变化 —— 这段代码在生产路径上一个调用者都没有,
而且**从来没有过**。

### 删了什么

`analysis/orderflow_detect.py` 的 `── Level-change attribution ──` 整段:
`_PRICE_DECIMALS`、`LevelEpisode`、`FlowAudit`、`attribute_level_flow`,
共 394 行(文件 1222 → 828)。连带 `tests/analysis/test_level_flow.py`
整文件 306 行 / 25 个测试,以及只在被删函数里用到的 `timedelta` import。

### 凭什么确定它是死的

- **生产侧 0 引用。**`liq_hm_window.py` 和 `dom_window.py` 确实 lazy-import
  `orderflow_detect`,但进口的是五个 `detect_*`,没有一处碰这三样。
- **从来没接上过,不是后来被摘掉的。**`git log --all -S 'attribute_level_flow'`
  在所有分支上只有引入它的那一个 commit(`eb62574`, 2026-11-04),
  commit message 自己写着「暂无生产调用方」;`git log -L` 显示引入之后
  这段代码一次都没被改过。
- 没有 `__all__`、没有字符串形式的动态分发、没有模块级副作用,
  `LevelEpisode` / `FlowAudit` 只被 `attribute_level_flow` 使用。

### 它本来是干什么的,以及怎么拿回来

对每一对相邻快照,把每个价位显示量的变化按 `dv = added - cancelled - traded`
拆成三份,并把整条 tape 的成交量分进六个互斥桶做配平审计。它处理了三件现有
`detect_*` 都不处理的事:本机钟相对 tape 的滞后、feed 停顿不归因、次毫分价
成交排除而非四舍五入到最近档。

它是 `detect_icebergs` / `detect_spoofs` 那条路线的下一步 —— 没有它,
「撤单后重挂」和「被吃掉后补单」分不开。

**要拿回来:`git show eb62574`**,包括那段注释里几组只有重跑才能得到的实测数
(错位对齐后带成交的档位 2414 → 约 500;20 分钟窗口未解释项 115M 对 5.5M tape;
stride 32 把 (added+cancelled)/traded 从 127 压到 34;`traded > max_displayed`
判据在 8 个窗口全部 p ≥ 0.18)。

### 接回去的前置条件现在差多少

v0.84.0 的条目写着需要「一个能过零假设的判据,以及约 12 个交易日的盘口数据」。
`db/order_book.db` 现在 QQQ 只有 **3 个完整交易日**(2026-11-23 ~ 11-25),
还差九个,约两周。所以这不是「马上要用却删早了」。

全量套件 2616 passed / 6 skipped(正好少了那 25 个)。

## v0.104.2 - 盘口缓冲按列持有:每秒省下的 172 毫秒 (2026-11-26)

patch 级。检测器输出不变;裁剪边界有一处变化,而且新的是修正(见下)。

### 问题

`LiqHmWindow._raw_snaps` 是一条扁平的「每档一个 dict」列表。QQQ 稳态下
720 列 × 约 1,467 行 = **106 万个 dict**,而它有两个每秒都要走一遍全表的读者:

- **裁剪**:每滚一列一次 `[s for s in self._raw_snaps if s["ts"] >= cutoff]`。
  `col_secs=1` 就是每秒一次,为了丢掉最老的 0.1% 而把整条列表拷一遍。
- **`detect_stacked_imbalance`**:虽然 59c1370 已经加了按列 zone 缓存,它仍然
  `for s in snaps` 扫全窗,只为找出那几行还没进缓存的。

### 改法

`_raw_snaps` → `_snap_cols: deque[list[dict]]`,一列一个列表,**包括不记录任何
行的 fill 列**(空列表占位)。于是 `_snap_cols[i]` 恒等于 `_col_ts[i]`,裁剪变成
一次 `popleft()`。行数由 `_snap_rows: int` 增量维护。

`detect_stacked_imbalance` 多一条 `snap_cols=` 入口:已在 zone 缓存里的列**整列
跳过,一行不碰**。

### 量到了什么

真实 RTH 盘口(US.QQQ 2026-11-25 收盘前 720 秒,**按书到达的那一秒分列**,
720 列 / 893,651 行 / 其中 135 列是空的)。**五次重跑的区间,不是单次点估计** ——
同一脚本同一台机器,裁剪的中位数在 68–84 ms 之间跳。

| | 旧 | 新 |
|---|---|---|
| 裁剪(每秒一次) | 68–84 ms | 0.006 ms |
| simb 热缓存(每遍) | 44–52 ms | 0.2 ms |

合计取决于 marker 重绘的频率,**而那个频率没有实测**。机制是:一次 Col(s) tick
触发两次(`_on_tick` 一次,`_on_absorb_ready` 回来再一次),250 ms 合并窗吃掉第二次,
所以落在 **1–2 遍/秒**之间 → **每秒省 120–190 ms GUI 线程 ≈ 单核 12–19 点**。
要收紧成一个数,得量 `_load_absorb_ticks` 的 worker 回来得多快,那只能在 app 里量。

**这是离线的,不是 app 里的。** 没有 Qt、没有绘制、没有 feed,只是两个被改的函数
单独计时。仓库里现有唯一的 app 内测量是 `_MARKER_COALESCE_MS` 注释里那条:
2026-11-24 的 3001 个样本,经由 `_redraw_orderflow_markers` 的全部检测器占整进程
**14.2%**,是最大的单块 —— 本次改动动的是其中一块。改动前后各打一次 py-spy
之前,上面那个区间仍然只是「两个函数单独计时的和」。

**一个被纠正的口径**:第一版 bench 用 `ORDER BY ts DESC` 取书,落到了盘后
(每本 209.5 档,RTH 是 177.3 档),缓冲被撑到 105.6 万行,比真实 RTH 稳态高 18%。
当时报的 172 ms / 17 点由此而来,复现不出。

内存**这一步没动**:每行仍然是一个 dict。真实 RTH 894k 行的缓冲实测 RSS
**192.5 MB**(dict 头 157 + 列表指针 7 + float 约 41,对得上)。把每列的 list
换成三个 ndarray 能再拿约 **175 MB**,留作下一步。

### 审查里被证伪的两处设计(记下来,因为两处都是"看着对")

1. **「列内下标等价于 `seq`」—— 错。** 排序键是 `(ts, seq, ...)`,我以为同列内
   按到达顺序追加就能用下标代替 `seq`。但 `_on_snap_ready` 的 DB 轮询回退路径在
   书没变时推出的 fill 列**复用上一列的 ts**,于是两列共享一个 ts,下标排序与
   `seq` 排序结果不同。启动窗口(push feed 起来之前)必然经过这条路径。
   → 本次保留 dict 里真正的 `seq`,风险整条消失。
2. **`_load_history` 绕过 `_push_column` 直接 `_col_ts.append()`**(`:3266`),
   我的写入点清单漏了它。漏掉的后果是回放期间 deque 与 `_col_ts` 长度静默失配
   —— 当场不崩(`_on_push` 被 `_hist_secs` 挡住、列定时器停着),但那正是以后
   `popleft` 弹错列的来源。

另外 `has_book` 必须用 `_snap_rows > 0` 而不是 `bool(_snap_cols)`:回放会把
deque 填满 n 个空列表,用容器真值会把三个 detector 在它们本该跳过的列上全部打开。

### 测试

新增 `tests/analysis/test_liq_hm_snap_buffer.py`(10 个),其中等价性一组直接
对比 `detect_stacked_imbalance` 的两条入口 —— 同一串推送,逐元素比对,**序列里
含 `is_fill=True` 且与上一列重复 ts 的那段**,否则按列下标键和按 ts 键测不出区别。

全部经过变异测试:7 个变异(裁剪边界 `>=`→`>`、裁剪整条删除、fill 列记录行、
iceberg 排序退化成按量、zone 按行键、zone 按列键而非按 ts 键、空列守卫问容器)
各被对应的那个测试抓到。第一版的 iceberg 测试用的是单调序列,**按量排和按到达
排结果相同,变异活了下来** —— 换成先跌后补的形状才抓得住。

第二轮变异打在**新缓冲自己的记账**上(第一轮的变异锚在已经删掉的代码上,
一个都没打到新结构):8 个变异 —— fill 列不占槽位、`_load_history` 不占槽位、
裁剪不弹、弹了不减计数、`has_book` 问容器、`_on_push` 写错列、行数算两遍、
`_clear_columns` 不清零 —— **8 个全部被抓**。其中「`_load_history` 不占槽位」
正是评审靠读代码发现的那个 bug,在补测试之前把它改回去,226 个测试一个都不红。

全量套件 2632 passed / 6 skipped。

### 行为变化:裁剪边界(新的是修正)

旧裁剪按**时间戳**截(`s["ts"] >= cutoff`),新裁剪按**列**弹。两者在 fill 列
复用上一列 ts 时不等价:旧规则把**已经滚出去那一列**的行留着,而 `bucket_to_idx`
会把它们画到后面那个同 ts 的 fill 列的下标上。新规则丢掉它们。

只在 DB 轮询回退模式下可达(推送模式的 fill 列用 `datetime.now()`,ts 不重复)。

## v0.104.1 - 两个 abort,同一个上游:窗口被 GC 而不是被 Qt 销毁 (2026-11-25)

patch 级。全量套件的非确定性 `Fatal Python error: Aborted`,以及实盘侧同一条路径。

### 真因,一条命令就看见了

```
InfiniteLine.py:336 boundingRect
InfiniteLine.py:322 _computeBoundingRect
    vs = self.getViewBox().size()
AttributeError: 'NoneType' object has no attribute 'size'
Fatal Python error: Aborted
```

一个 `close()` 了但**等 GC 回收**的窗口,回收环内 ViewBox 先于它的十字光标线被
终结。`GraphicsItem.viewRect():158` **先返 `_cachedView` 再问 `getViewBox()`**,
所以 `_computeBoundingRect` 顶部那个 `if vr is None` 守卫打不着;第 322 行无守卫
就炸。`boundingRect` 是 C++ 虚函数,异常出不去 → PyQt6 `qFatal` → abort。
**回收环内终结顺序任意,这就是非确定性的全部来源。**

上游不会修:PyPI 最新就是 0.14.0(2025-11-16),master 上仍然没有 None 检查,
也没搜到已报 issue。

### 我上一条结论整条撤回,而且是我自己没做那一步造成的

TODO 里原来写着「不是代码问题,是套件总规模」「规模继续长,概率跟着长」。**撤回。**

`--capture=no` 我**写进了「下一步该怎么查」,然后没查就把结论发出去了** ——
Qt 一直在说话,是 pytest 默认的 `--capture=fd` 把 traceback 吃掉的。

连带错的还有三条:
- **「GDI 没耗尽」量错了对象。** 全套件跑在 `QT_QPA_PLATFORM=offscreen` 下
  (69 个测试文件设了它),根本不创建原生窗口。
- **「整个套件里唯一 `show()` 一个 MultiVPWindow 的地方」是错的** —— 实测
  29 处 `.show()` / 18 个文件,光这两个 multi_vp 文件里就有 4 处。
- **那张「台阶」表是在跨时段比漂移的基线。** 那个「0/6 干净」的配置重测是
  8/8 全崩。台阶不存在。

### 第二个故障,这个仓库早就记过

第一版只上了产品侧补丁,结果**进程照样崩,但不再有任何 Python traceback**。
对照(`MOOMOO_NO_PG_PATCH=1`)→ `AttributeError` 回来。所以有第二个故障,
之前被第一个抢先杀掉。

它就写在 `tests/analysis/test_absorption_marker.py:88`:窗口已被 GC 而 Qt
还握着它们的 deleteLater 事件,投递时回调到**没有 Python 线程状态**的 wrapper,
`PyEval_SaveThread ... the GIL is released`,实测 3/3。
**我那次 `--capture=no` 的输出里就有这一条,我看到了没读进去。**

两个故障**上游是同一件事**:窗口被 GC 回收,而不是被 Qt 销毁。

### 修法两条,各修各的

**`analysis/pg_patches.py`(新)** —— 补 `pg.InfiniteLine._computeBoundingRect`。

- 补**内层**不补外层 `boundingRect`:后者有 `if self._boundingRect is None`
  快路径,包在外面会给每次绘制加一次 `getViewBox()`。
- **打库类而不是子类**:`LinearRegionItem.py:108` 内部自己构造 `InfiniteLine`,
  本项目有 5 个 LinearRegionItem —— 子类方案会整个漏掉那批,还是 ~50 个调用点的
  更大改动。五个窗口模块各加一行 import。
- 失败时返回**上一次算出的矩形**而不是空矩形。
- 两个 except 分支加 `SWALLOWED` 计数器 + 每类一次的 warning。实测:**viewbox
  活着时,一个无关的 AttributeError 会返回一个看起来完全健康的矩形,没人会发现**。

**`tests/analysis/qt_window_teardown.py`(新)** —— `destroy_window()`:
`WA_DeleteOnClose` + `close()` + `processEvents()`,给两个 multi_vp 文件的
12 处 `close()`。外加目录级 `conftest.py` 管 `QT_QPA_PLATFORM`(覆盖 18 个文件,
不再每个文件各写一份;那两个缺它的文件单独跑从 `1 failed, 23 passed` 变成
`24 passed`)。

### 归因:别把功劳记错地方

2×2 交叉(同一时间窗、ABCD 交替,各 4 次):

| 臂 | 护栏 | `destroy_window` | abort |
|---|---|---|---|
| A | 开 | 开 | 0/4 |
| B | **关** | 开 | 0/4 |
| C | 开 | **关** | 3/4 |
| D | 关 | 关 | 1/4 |

- `destroy_window` 开 **0/8** vs 关 **4/8**,Fisher 双侧 **p = 0.077**
- 护栏 开 3/8 vs 关 1/8,**p = 0.57 —— 套件里测不出护栏有保护作用**

**把套件救出来的是 `destroy_window`,不是 pyqtgraph 护栏。** 护栏的依据是
机制 + 它自己的单元测试 + 「实盘确实把窗口留给 GC」(实测:不加
`WA_DeleteOnClose` 的 `close()` 之后 `sip.isdeleted(w)` 是 False)。
那是**有机制支持**,不是**被实测证实**。

### 不能写的数字

**「修前 ~100% 崩 → 修后 0%」不成立。** 最接近修前的那一臂只崩 1/4;
11/11 vs 1/4 的 Fisher p = 0.0088 —— 那个 ~100% 绑在一棵已经不存在的树上。

能写的:**24 次全量零 abort(含 7 种打乱的模块顺序),残留崩溃率 95% 上界约 12%**。
要声称 <5% 需要 59 次。

### 两条推理都没能复现,所以注释里一条都没写

`_last_known` 返回旧矩形,我原来的理由是「静默改 boundingRect 会在 BSP 索引里
留下陈旧条目」。**我自己用 `NoIndex` 当真值对照实测:放大和缩小两个方向都不说谎。**
复核时给出的替代理由(「放大才是危险方向」)**我同样复现不出来**。

所以注释改成诚实的:返回 `_bounds` 让上报的几何**根本没变过**,理由是「绕开这个
问题」,不是「修了一个已证实的损坏」—— 并把两次失败的推理都写进去,免得第三个人
再推一遍。

### 变异测试:第一轮 6 个活 3 个

活下来的 P2 **又是我写的测试结构上不可能失败**:
`healthy = ln.boundingRect()` 返回的是 `_bounds` **本体**,我改返回值时 `healthy`
跟着变,断言永远成立。这是这一天里第三次栽在同一个坑上。

另外两个:RuntimeError 分支没人断计数器;去掉 `getViewBox()` 预检也全绿(因为
`except AttributeError` 会兜住)—— 但预检有真实作用,**它让已知的那个 bug 走静默
路径,而不是被当成意外故障记进计数器**,补测试钉住了这一点。

补完后 **6 个全杀**。

### 测试

2615 → **2622 passed / 6 skipped**(`test_pg_patches.py` 19 条)。


## v0.104.0 - 对账把两个不同的集合当成了一个比值 (2026-11-25)

minor 级。表结构变了(候选表按选取轮次存),带级覆盖率的旧序列作废。

### 那个不可能的数

16:50 的对账打出来:

```
band coverage US.QQQ: 14.4% of the CANDIDATE BAND's volume
  of which: the selection reached 7.0% of the band,
            and the subscriptions delivered 205.0% of that      <- 不可能
```

分子是**全天订阅过的 73 个**代码的成交量(`option_subscriptions` 是
`INSERT OR IGNORE`,只增不改);分母是**最后一轮选取的 60 个**的 feed 量
(`option_candidates` 曾是 `INSERT OR REPLACE`)。今天 OpenD 打嗝让 QQQ 采集器
15:40 挂、15:41:46 重起,两轮各自选取,**重叠 47、第一轮独有 13、第二轮新增 13**。
那 13 个只在第一轮的合约订了一整天、带 73 万张量,被算进分子、排除在分母外。

SOXL 同形状但轻:157 对 150 → **101.7%**。两个数都从库里分毫不差复现了。

### 三个比值,各自命名

一个数回答不了三个问题。现在:

| | 量什么 | 今天 QQQ |
|---|---|---|
| `ranking_ratio` | 最后一轮 picks 的 feed 量 / 带 —— **唯一能给排序器打分的数** | 7.0% |
| `taken_ratio` | 订阅集的 feed 量 / 带 —— 我们实际持有多少 | 14.6% |
| `delivered` | 我们存下的 / 订阅集的 feed 量 —— 采集打分 | 98.0% |

恒等式恢复:`band = taken × delivered`(14.6% × 98.0% = 14.4%,实测精确)。

**两个都保留,不让 picked 口径消失。** 单轮日两者相等;重启日订阅集是两轮的并集,
比配额允许的任何一轮都宽 —— 只用订阅集口径,等于在最乱的那天把排序读成瞄得更准。
`calibration_advice` 因此用 `ranking_ratio`,不用 `taken_ratio`。

### `delivered ≤ 100%` 这条守卫买不到

我方案里写了「构造上 ≤100%」。**被证伪**:按采集窗口切,今天全程订阅的 47 只 QQQ 是

```
全程订阅(09:15 订、15:41 又选上)  47 只   104.2%
15:40 被丢掉的                     13 只   100.3%
15:41 新订的                       13 只    51.9%
全部                               73 只    98.0%
```

**98.0% 是两个反号偏差相消的产物。** 而且 6 只合约单只就 `ours > feed`,毛超额
50,075 张,最高 177.5%,集中在 11-30 一条到期日上。我们这侧排除了:`seq` 严格递增、
无重放、忽略 seq 后的重复组在干净对照上占比**更高**(P605000 6.5% vs P580000 1.5%),
所以那些重复是真的拆单。**超额在 feed 侧 —— 快照的 `volume` 和同一家 broker 自己的
tape 对不上**,机制未知。

所以不夹断:口径修对以后再出现 >100%,那就是数据问题,而这条 WARNING 是测量它
频率的唯一手段。只有 1 场,说不出多久发生一次 —— 需要再攒 3–5 场。

`delivered` 另外按「采集窗口是否覆盖整场」分报:feed 的数字是**全天结算总量**,
对一只 15:41 才订上的合约,比值量的是「当天有多少量落在最后 45 分钟」,那是市场的
事实,不是我们的。

### `missed` 今天就已经误报了

「passed over」原本用 `not picked` 挑合约。今天点名 10 只,其中:

```
passed over US.SOXL261127C45000: 8,623 contracts, ranked 168 of 546
```

这只 **09:15 就订阅了**,tape 09:30:00–15:39:57,我们抓到 **8,579 / 8,623 = 99.5%**
—— 被当成「排序从没要过的合约」点名。假阳性池子:QQQ 13 只、SOXL 7 只。

这是**掉订阅唯一的事后检测器**,它的假阳性比比值错更贵,所以改键和改比值同级,
不是附带项。

### 两处同根的撒谎

- **日志格式串**:「over the **%d** we subscribed to」传的是 `band["picked"]`。
  今天 SOXL 打印「**150** we subscribed to」—— 配额 140、实际订阅 157,**150
  不对应任何真实集合**(= 第二轮 140 + 第一轮 10 只没被第二轮带覆盖的)。
- **`calibration_advice` 的 slots**:用 `sum(picked)`,今天打印「546 candidates for
  **150** slots (4x)」而同一屏上写着「asked **140**」。现在用 `chk["asked"]`。
  今天两种读法都没触发建议,但虚报的是**余量**而不是不足 —— 下次真的咬到 2x 以下,
  并集口径会把它掩盖过去。这是「没被证伪」,不是「安全」。

### 候选表按轮次存

`UNIQUE(session, code)` → **`UNIQUE(session, code, recorded)`**。
`candidates_on()` 只返最后一轮(对账必须除以**一个**带),新增 `all_candidates_on()`
返全部轮次 —— `record_band_volume` 必须走它,否则只在早先轮次出现过的合约
(今天 QQQ 74 只、SOXL 166 只)**再也拿不到已实现成交量行**,而那正是离线打分数据集。

**我原先给的理由是错的。** 我写「09:15 那轮的选取已不可复原」—— 夸大了:
`option_subscriptions.subscribed` 时间戳把 pick 集合完整留着(`09:15:11.409497` 下
恰好 60 个 QQQ、`09:15:04.793368` 下恰好 140 个 SOXL,正好两个配额)。
**永久丢掉的是 score 和 rank** —— 链快照不可重取,而那是这张表存在的唯一理由。

`record_candidates` 原注释写的「第二次选取才是产出这个 session 数据的那次」
**被数字否掉**:第一轮产出 95.5% / 93.4%,第二轮 4.5% / 6.6%。
`test_a_restart_replaces_rather_than_keeps_the_first_list` 把这个错误前提钉成了守卫,
已改写。

### `recorded` 必须由调用方给 —— 时钟不够用

实测:**连续五次 `datetime.now()` 返回同一个微秒**。靠时钟分轮次,两次写入会在键上
塌成一个。生产里两轮差几小时所以默认安全,但测试不能靠计时器分辨率通过 ——
`record_candidates` 现在收 `recorded` 参数。

### 旧序列作废

带级分母从「两轮候选带的并集」变成「最后一轮的带」,SOXL **68.7% → 72.0%**
(分母 605,395 → 571,387,同时 10 只订阅合约落到带外、带走 4,434 张,这 10 只
现在被**点名计数**,不再静默除掉)。11-24 的 62.4% 本身还是离线重建、CHANGELOG
自己写过「两次重建差约 8% 相对量」。**三把尺子,新序列从 11-26 重新起算。**

### 迁移

SQLite 改不了约束,重建表。**刻意现在跑**,不留给明天 09:15:重建持写锁约 14 ms 的
真实 DROP/CREATE,远长于 `_SETUP_SQL` 那些 IF NOT EXISTS 空操作,而两个采集器在
同一秒启动。实测 live 库 53 ms,2,758 行一行不少、幂等;备份在
`db/option_ticks.db.bak-20261125-prerekey`(sha256 前 16 位与迁移前一致)。

**顺带一个负面结果**:我写了条测试想验「锁住时 guard 不崩」,它发现崩点在
**更早** —— 另一个连接持 `BEGIN EXCLUSIVE` 时,`__init__` 在 `_SETUP_SQL` 就抛
`database is locked`,根本到不了我的 guard。所以那个 guard 的价值比我注释里写的窄,
注释已改成实话:它只保护重建本身那个真实的碰撞窗口。

### 提交前自审又抓到两处

**1. `missed` 的盲区。** 它只看被打分的那个带,好让 `rank`只有一个含义 ——
但**更早一轮的带可能更宽**:今天 09:15 的 SOXL 链够到 2027-01-08,15:41 的没有。
只在早先那轮出现过、又从没订阅的合约,现在任何一条「passed over」都够不到。

实测今天的盲区:QQQ **74 个 / 955 张**,SOXL **156 个 / 29,419 张**。
QQQ 里最大的 440 张,对上被点名的最小一个 192,657 —— 差三个数量级;
SOXL 最大 2,462 对 6,813,**同一量级,今天只是没挤进前五**。

按同一条纪律处理(被踢出分母的要被数出来,和 `outside`、链修复的 `rows_outside`
一样):数出来并打一行,**不**让它们混进 `missed` —— 它们的 rank 属于另一次评分。

**2. `approximate` 标志数错了东西。** 原来数的是不同的订阅时间戳个数。
**失败方向正好是最坏的那个**:一轮选取如果挑中的全是已订阅的合约,
`record_subscriptions` 是 `INSERT OR IGNORE`,**不会新增时间戳** —— 于是一个三轮的
日子会把自己报成「精确」。假的「精确」比真的「近似」更糟。现在数的是**选取轮数**。

两条各补了测试,3 个变异全杀。

### 审核与测试

`analyzer` 否掉我方案里两条断言(`delivered ≤ 100%`、「09:15 选取不可复原」),
找出三处我漏掉的同根错误,并指出**测试覆盖的盲区就是这个 bug 能上线的原因**:
`test_option_band_coverage.py` 里**每一个**用例都让 `codes == picked`,
`test_a_perfect_subscription_on_a_bad_selection` 还显式断言
`s["our_vol"] == band["picked_feed_vol"]` —— 把 `delivered == 100%` 钉死在单轮世界里。

变异测试 10 个,第一轮 9 杀 1 活:活下来的正是 `slots` 回退到 `sum(picked)`,
因为所有 calibration 用例都让 `asked == sum(picked)`。补了 4 条(含一条让
290/140=2.07x 与 290/150=1.93x **跨过 `<2` 那道门**的,证明错的 slots 数会
**触发一条虚假建议**),第二轮 10 个全杀。

**我自己写的一条测试当场作废**:`test_the_ratio_follows_the_asked_figure` 里我写了
`assert ... is False or True` —— 永真,结构上不可能失败。和之前那个
`[ref]$null` 的 ParseFile「验证」同一科,已重写。

2583 → **2605 passed / 6 skipped**。


## v0.103.1 - 单段标的没有「只丢一点」的能力了 (2026-11-25)

patch 级。今天 15:41 一次 OpenD 打嗝暴露出来的,按区间拉的代价。

### 同一秒,SOXL 活、QQQ 死

```
15:41:03  [QQQ]   chain fetch failed for 2026-11-25..2026-12-07: PacketErr.Timeout
          → RuntimeError → 进程死 → 三轮退避 → 15:41:46 才回来(约 1 分钟 tape)
15:41:05  [SOXL]  chain fetch failed for 2026-12-31..2027-01-08: PacketErr.Timeout
          → "covered 5 of 7 expiries; MISSING [...]" → 活着
```

区别只有**段数**:SOXL 的 7 个到期日分 2 段,丢一段还剩一段;**QQQ 的 8 个只有 1 段**,
一次超时就是零行。而 `pick_contracts` 一个进程只跑一次 —— 对它来说那不是降级,是整场。

**这是按区间拉的那笔交易**:`a287452` 用「少调用」换来了额度余量,代价是**单段标的
失去了部分降级的能力**。而分段是按**日期跨度**切的(`CHAIN_SPAN_DAYS = 28`),所以
爆炸半径是**每个标的到期密度的涌现属性,没有人选过它** —— QQQ 有每日 0DTE 所以密集,
落进 1 段;SOXL 的到期分散,落成 2 段。

### 每段重试一次,但只重试传输故障

瞬时 `PacketErr.Timeout` 值得再来一次,**配额被拒不值得**:重试恰恰在额度最紧的时刻
触发,此时再问一次就是**让重试制造下一次失败**。最坏情况是两个采集器同时重启:
2 次到期日调用 + 4 次区间请求,对 **10 次/30 秒**,而失败路径正是三轮退避约一分钟 ——
**不加区分的重试会把区间省下来的余量原样还回去**。

OpenD 自己把两者分开了:超时写 `PacketErr.Timeout`,拒绝则把限额说出来
(「获取期权链频率太高,请求失败,每30秒最多10次。」,见 `scripts/viewer.log`)。
`_is_rate_limited()` 按这个判,中英双语都认。

### 那条指错方向的异常

每一段都超时了,它说的却是:

```
RuntimeError: no strikes inside +/-15.0% of 629.83 (0 rows dropped ...)
```

真因在**上一行的 WARNING 里**。只看 traceback 的人会去调 `--pct`,而那什么用都没有。
更糟的是它**制造了一个假事实** —— 三个月后会被当成「±15% 太窄」的证据引用,和吸收
−0.257% 是同一科。现在是:

```
RuntimeError: the chain returned nothing: 1 of 1 range requests failed
              even after a retry. NOT a --pct problem
```

**该进检查单的那句话**:错误消息必须能把**管道故障**和**数据条件**分开,否则它就是
未来一个错误引用的源头。

### 一个守卫抓到的 bug

`_is_rate_limited(None)` 抛 `TypeError` —— 只守住了小写副本,前两个检查读的是原始
参数。这个函数**在失败路径上**,它崩了就是采集器在最糟的时刻崩。参数现在先归一化。

### 附:这件事对优先级判据的影响

排序判据按「什么正在被损坏」分层,**没有一层是「什么让损坏成为可能」** ——
可用性回归在评审时不长得像数据损坏,所以永远排不进第一层,而它的后果恰恰落在第一层
(一次进程死 = 一段不可回补的 tape)。

补法不是加层级,是加一道筛查问题:**这个调用点有没有「部分结果」路径?没有的话,
批大小是可用性参数,不是额度参数。**

但泛化到此为止:同一个文件里 `_score_contracts` 也是 200 一批,失败时却是
`continue` + 分数沉底。**同样的批大小,相反的爆炸半径** —— 爆炸半径读不出批大小,
只能读调用点的降级路径。

### 测试

2573 → **2583 passed / 6 skipped**。


## v0.103.0 - 期权墙的链请求改按区间拉,PARTIAL 徽标的根因 (2026-11-25)

minor 级。新增一个共享模块,修掉一个默认配置下必然发生的限流。

### 徽标为什么时有时无

`⚠ PARTIAL: 2/5 expiries` —— 根因不是推出来的,`scripts/viewer.log`(GBK)里有
OpenD 的原话:

```
Warning: chain fetch failed for 2026-11-30: 获取期权链频率太高,请求失败,每30秒最多10次。
```

**「每 30 秒最多 10 次」是服务器自己说的**,不再靠 CHANGELOG 互相引用。按时间排:

```
14:08:18  拒 11-30, 12-01, 12-02            → 2/5
14:09:02  拒 11-30, 12-01, 12-02            → 2/5   ← 用户截图那一帧
14:09:17  拒 12-02                          → 4/5
14:10:02  拒 11-27, 11-30, 12-01, 12-02     → 1/5
中间 14:08:33 / 14:08:48 两轮一行都没有     → 徽标消失
```

`fetch_option_data` 原本**一个到期日一次 `get_option_chain`**。QQQ 列的是**日线**,
所以 DTE=7 是 5 个到期日;viewer 每 15 秒 poll 一次 = **每 30 秒 10 次**,正好等于
限流,而账户里任何别的东西碰链就溢出。今早起账户里还多了一个 QQQ 期权采集器。

**出事的那组设置是出厂默认**(`viewer_config.py`:`option_dte=7`、
`option_poll_secs=15`、`option_wall_count=4`、`option_net_walls=True`),不是偏门配置。

「某些到期日本来就没有行权价」这个替代解释**可以被代码排除**:改之前只要
`ret == RET_OK` 就记功、没有空帧检查,也没传任何行权价过滤 —— 旧的 PARTIAL **只能**
由 `RET_ERROR` 产生。

`a287452` 当初在 `pick_contracts` 修过同一个形状,**没修到这里**。

### 改成按区间拉

```
QQQ viewer DTE=7 : 5 个到期日 → 1 次调用
SOXL collector   : 7 个 → 2 次(第一段 27 天,在 28 的上限之内)
15 秒 poll 下每 30 秒的链调用:10 → 2
```

成本**没有转移到快照**:区间和逐个返回的 code 集合相同(请求集永远是阶梯的连续
前缀),区间外的行被过滤、而且现在**被计数**(`coverage["rows_outside"]`)。

覆盖率**从返回行的 `strike_time` 统计**,不给整段记功 —— 一个区间会答它里面的每个
到期日,包括没人请求的,给整段记功就会把链根本没提过的到期日报成覆盖,那正好把
这个徽标变回沉默。

### 新模块,以及为什么不是放进 gex

`strategy/option/chain_range.py`,**纯 stdlib**(连 pandas 都没有)。本来打算把
`chunk_by_span` 下沉进 `gex.py`,写完才核出 `gex.py` 模块级导入了 `moomoo`
**和 `matplotlib`** —— 而 `option_tick_collector` 刻意把 moomoo 导入全推迟到函数里,
`scheduler` 模块级导入它靠的就是这一点。放 gex 等于**把一个绘图库拖进监督进程**。
实测新接线后采集器和 scheduler 的导入图里 moomoo / matplotlib / pandas 都没有。

### 审核抓到的四件事

- **我新增的一条测试是靠错误的理由通过的。**
  `test_an_expiry_outside_the_request_is_not_credited` 名字说「rows are dropped」,
  却只断言了 coverage —— 而 coverage 另有一道 `& want` 保护,所以**把行过滤整个删掉
  它照样全绿**(实测 8 行 vs 10 行,两个没人请求的合约进了 GEX 求和)。
- **一个主要失败模式没测**:QQQ 现在只有 1 段,被拒就是全有全无 → `RuntimeError` →
  墙在约 45 秒后消失。这是对的(诚实,比「幅度静默出错」好),但没人钉。
- **span 不变量住错了地方**:一个共享模块的核心契约,只通过采集器的私有别名被测到。
  新建 `tests/strategy/test_chain_range.py`,12 条。
- **三处收尾残留** + **一处文案错**:注释说 SDK 给缺失 strikeTime 填空格并指到
  `quote_query.py:3576` —— 行号对、**接口不对**,那是到期日接口;期权链接口给的是
  `""`(`quote_query.py:2138`)。

`chunk_by_span` 现在自己守住前提(内部 `sorted()`):实测乱序输入会静默给出
`start='2027-01-15', end='2026-12-04'`,整条阶梯丢光。

### 两个变异没有为它们编测试

`coverage` 和 `want` 求交、以及空帧守卫,这两个变异都活了下来 —— 查下来**都是构造上
冗余**的代码,不是没被看住的行为:`got` 只从已经过了 `isin(want)` 的行填,所以交集
是死代码;空帧往下走也会被 `rows.empty` 在 append 之前拦住。

**为死代码造一条测试、只为了让变异变红,是给自己演戏。** 交集直接删掉,空帧守卫留着
但写明它不可达以及为什么还留。

### 测试

2558 → **2570 passed / 6 skipped**。


## v0.102.1 - 残差修对了,以及一条我自己编出来的测试 (2026-11-25)

patch 级。全是对 v0.102.0 的订正,外加今天两组实盘读数带来的口径更正。

### 残差恒为 +1,不是 0

`_drop_residual` 从 `dropped`(SQLite 拒掉的行)里减分类计数,但 `_classify_drops`
是对**每一行 offered** 分类的 —— 两个集合不同。一个被判为重放、却被 SQLite **存
下来**的行,减它就多减了。而 `max(0, ...)` 把结果夹成 0,于是它读起来像「分类完整
解释了 dropped」。

表里直接定案:`push_type IS NOT NULL`(= 被存下来的重放)今天共 **5 行**,全是
`CACHE`;而计数器也记了 **5 次**重放。所以 `replayed_dropped = 0`、
`replayed_stored = 5`,13:42 的读数是

```
189,270 − 0 − 167,905 − 21,364 = +1
```

**+1 才是真相**:唯一一条真正没归因的丢弃行。旧式子算出来是 −4,被夹成了 0。

修法不是把夹子去掉就算,而是**只减真正被拒的类别**:一个重放只有在键已经在桶里时
才真被拒。那两行 23:52 的 `CACHE` 键不在桶里(进程刚重启,上一个进程 **23:22 就
死了**,两个标的各缺半小时),所以被存下来了。夹子一并去掉 —— 负数本身就是这个
缺陷的读数,不是一个该被取下限的量。

### 一条我自己编出来的测试

`test_the_real_session_arithmetic_closes` 拿了 12:22 的真实读数,却填进
`replayed_dropped=1, replayed_stored=2` —— 一个**从来没有被观测过的拆分** ——
然后断言残差为 0。而它自己的 docstring 写着「closes to the one genuine older
repeat」。**文字和断言互相打架**,而这条测试本来就是为了防这种事写的。

已换成对着表核过的 13:42 读数,断言 **+1**,并在 docstring 里写明是查行查出来的。
这是 `feedback_verify_before_asserting` 的又一个形状:把一个没观测的中间量写成事实。

### 计数按标的分桶

一个采集器服务多个标的,而拿来对照的离线数字是**按标的**报的 —— 混合值没法跟它比。
`_bump` 现在同时记总数和 per-code,日志每个标的多一行,**只打当前 `codes` 里的标的**
(换掉的标的否则会永远每十分钟多占一行,而 `scheduler.log` 已经 400 MB)。

### 口径更正三处

- **`8.43%` 不该用。** 它是整个进程生命周期的混合值。按时段拆开:夜盘 14.31%、
  盘前 9.42%、**RTH 7.09%** —— 只有最后一个能跟 RTH-only 的离线数比。
- **而我自己把时段切得不一致**:RTH 剔掉了跨开盘那一格,盘前却把 04:00 开盘簇整格
  算了进去。同规矩之后盘前是 **7.14%**,跟 RTH 基本一样 —— 「盘前比 RTH 差」这条
  **完全建立在开盘簇上**。时段排序本身没有机制:夜盘成交最稀却撞得最狠,而夜盘
  (≤9.3k/10min)与 RTH(≥22.8k/10min)速率完全不重叠,这组数据**分不开「时段」
  和「突发密度」**。
- **「离线那四个数找不到出处」不成立**:方法就在 `TODO.md` 上面那一节,缺的是脚本;
  `seq` 自 2026-11-03 起入库,**可以重跑**。状态改成「尚未重跑」。

同尺检验做了,差距不是分母造成的:`max(counter)+1` 给出 feed 编号数,09:32–12:32
窗口里编号 1,305,191 对 offered 1,296,298,**上游真正没送的只有 0.68%**,换算到
编号分母在线仍是 **7.05%**。这一步还独立验证了在线的丢弃计数:
`offered − stored = 109,929` 对看门狗的 110,232,差 0.3%。

### 碎股那条加了聚类限定

`0.033%` 这个上界**过紧**:9,059 笔 ODD_LOT 是**一个 240 秒窗口**,不是 9,059 个
独立样本;按秒当单位重算是 **1.24%**。真正扛事的不是上界是**比例** —— 1.24% 最多
约 5,000 笔,而 QQQ 一个上午存了 **182,431** 行零量,所以**至少 97% 是这里造的,
不是送来的**。

另外两次探针都落在 11% 附近的**低区制**:QQQ 零量率按 30 分钟块是 16.4 / 33.6 /
49.0 / 52.7 / 55.2 / 10.7%,**区制跨度 5 倍**,50% 那一档没有任何实时探针覆盖过。

### 变异测试发现这次修复的核心情形没人看着

「把每个重放都算成被拒、不看键在不在」这个变异**存活了**。原因:那几条 CACHE 测试
里重放的键**都**已经在桶里,所以全部落进 `_dropped`,而「键不在桶里 →
`replayed_stored`」这条路一条测试都没覆盖 —— 恰好就是 23:52 那两行的形状,
**也就是整个 split 存在的全部理由**。

补了四条(新桶上的 CACHE 算 stored、已见键上的算 refused、一批 BYDISCONN 里两条
路径同时出现、只有被拒的那条才从残差里减),四个变异现在全部被咬。

教训是:守卫覆盖了「改动改了什么」,却漏了「改动是为了什么」。

### 还没验的

**新代码一次都没跑过。** 采集器从 2026-11-24 23:52 起没重启,日志里全是旧格式。
per-code 行、负残差、新的四格计数**只有 27 条单测,没有实机验证**。收盘后重启,
明天第一场回头核三件事:残差是不是还恒为 +1、`replayed_stored` 是不是真等于表里
`push_type IS NOT NULL` 的行数、per-code 各行加起来等不等于总计数。


## v0.102.0 - 「没存下来」终于分得开了,以及 feed 一直在贴的那个标签 (2026-11-24)

minor 级。`ticks` 多一列,在线计数从一个混合量变成一个切分。

### 一个数,两件相反的事

`db/ticks.db` 的 `UNIQUE(code, ts, price, volume)` 不含 `seq`。一个订单在同一毫秒
同一价格拆成两腿,第二腿只差 `seq`,被键吃掉 —— 那是一笔**市场上发生过、而我们
任何地方都没有记录**的成交。而断线补推、订阅首推送来的重复 print 也撞同一把键,
那种丢弃**什么都没损失**。SQLite 对两者报同一个数。

`session_dropped`(offered 减 inserted)**早就算好了**,但全仓库只有一处引用 ——
就是给它加数的那一行,从不打印、不落库。

### feed 自己在每一行上贴了标签

```python
# moomoo/quote/quote_response_handler.py:194
col_list = ['code','name','time','price','volume','turnover',
            'ticker_direction','sequence','type','push_data_type']
```

`push_data_type` 取值 `REALTIME` / `CACHE`(订阅重放的那一行)/ `BYDISCONN`(后台
行情连接断开期间的补拉,proto 写明最多 50 条)。**它一直在 handler 交给我们的
DataFrame 里,collector 把它扔了** —— 这就是为什么「分开」一度需要靠 `seq` 记账去
推断,而不是直接读。

现在它是主判据,存进 `ticks.push_type`,**而且只存例外**:REALTIME 占 99.9% 以上,
存那个字符串要在 233 万笔/天上花约 9 字节/行 —— 一个已经 16.6 GB 的表上**一年约
5.8 GB**,只为记录「一切正常」。存 NULL 约 1 字节,要回答的问题一个字没少。
`ALTER TABLE ADD COLUMN` 在 SQLite 里是元数据操作,16.6 GB 上也是瞬时,不重建任何
数据;它需要写锁,所以由采集器下次启动时自己加(`_ensure_columns` 的既有路径)。

### seq 优先于标签

`seq` 是按**成交时刻**派生的雪花号(实测 `dseq/dt_ms ≈ 2^22`),不是推送计数器,
所以重推同一笔不可能换号 —— 2026-11-20 整个 RTH 日,QQQ 1,010,217 行 /
1,010,217 个不同 seq,SOXL 1,318,092 / 1,318,092,零重复。股票侧「重放带相同 seq」
也在实盘上直接观测到一次(一行 CACHE 与此前的 REALTIME 带完全相同的 seq)。

所以两者冲突时 **seq 赢**:同号就是同一笔到了两次,标着 REALTIME 只说明标签不对,
不说明丢了一笔成交。反过来判(标签优先)会让 `key_victim` **多算** —— 而那个数是
要拿去论证换键的,它必须宁可少算。这条判序由两条守卫钉着。

### 零量行单列

`volume` 来自 SDK 的 `hpVolume`(`quote_query.py:1375`),**是 float**,所以
`analysis/tick_collector.py:81` 的 `int()` 是真截断。零量 print 全部是 `ODD_LOT`,
占 QQQ 一个 RTH 日的 23.7%(5 个 session 区间 23.7–40.8%)。**损失在 cast 那一步
就已经发生了,不是键造成的**;而且全仓库 8 个读 `ticks` 的地方逐个查过,每一处都是
`SUM(volume)` 或 Python 里加 volume,零量行贡献恰好 0,`ttype` 这一列更是没有任何
读取方。把它们混进「真实成交被吃掉」会把那个数抬成一个没人会据此行动的数,QQQ 尤甚。

日志现在是四格加一个残差:

```
Since this process started: N ticks (M offered, K not stored = X%
  -- R re-pushed, V REAL prints the key ate, Z zero-volume odd lots,
     W older repeats)
```

残差**是归因过的,不是未知量**:一行被丢当且仅当表里已有同一毫秒、同价、同量的行,
而真正的第二腿不可能在共享那一毫秒之后还迟到三秒 —— 所以与三秒以上的旧行相撞,
只可能是重复投递(主通道是 BYDISCONN,而首推实测只有 1 行)。

### 不改 `is_first_push`

`_try_subscribe` 是在 no-data 超时时触发的,那一行 CACHE 是「订阅真的回来了」的
唯一证据,关掉会让恢复看起来像失败。实测一次真正生效的重订阅恰好多 1 行。

### 订正了三处我自己写错的

- 一段注释说「nothing here separates them … Until that exists this number is a
  ceiling」,而实现就在它上面。骗的恰好是下一个来查这件事的人。
- 另一段说「不会被重放污染:这个采集器没有补拉路径,`insert_ticks` 只有一处调用点」
  —— 调用点是对的,结论是错的:**重放正是从那同一个调用点进来的**。
  `is_first_push` 默认 True,项目里从未显式传过。
- 测试里「seq 每秒按 code 从 0 重新开始」—— 它是 7.7e18 的雪花号,从不归零,而且
  **跨标的会撞**(实测 15 分钟内 QQQ 与 SOXL 共享 33,699 个值)。断言对,理由假。
- 「碰撞不可能被修剪掉 / by construction」过强:第二腿在 3 个更新的 print-秒之后
  才到就会漏。实测这个洞接近零(乱序最坏 8 ms、无一超过 3 秒),措辞改成实测边界,
  反例本身写成了一条测试。

### 测试

2517 → **2545 passed / 6 skipped**。


## v0.101.1 - 净墙改为默认,以及对 v0.100.0 里三个捕获率的更正 (2026-11-24)

patch 级。一个默认值,一个更正,没有新能力。

### 期权墙默认按净 gamma 排

`option_net_walls` 从 False 改成 True。原来那条注释是**反对**这个默认值的 ——
每个 GEX 工具都显示分开的视图,悄悄跟它们不一致比给个开关更糟 —— 所以这次的
分歧是刻意的:画在 K 线旁边要读的是价格到底被钉在哪,而一个既有大 call 墙又有
同等大小 put 墙的执行价根本没被钉住。分开的视图仍然一键可回,图上的标签会说
当前是哪种(`Net Wall +/-` 对 `Call Wall`/`Put Wall`)。

`config/viewer_qt.toml` 里没有这个键,所以默认值直接生效,不会被已保存的值盖掉。

### 更正:v0.100.0 里的三个捕获率

那条记的是 `13.1% / 45.1% / 81.0%`。第二次独立重建在同一条生产带上给出
`14.2% / 48.8% / 87.7%`,差约 8% 相对量。原因不是谁算错:**这些数依赖用哪一刻的
greeks 打分**,而生产 09:15 用的那份链快照没有存下来 —— `option_candidates` 正是
为此加的,但第一批行要等下一场采集。同一个 top-120 在 09:20 / 10:00 / 12:00 /
15:55 四个时点分别保住 75.6% / 66.9% / 57.4% / 58.5% 的原始量。

已把那一条的点估计改成两位有效数字并写明原因。定性结论(放开上限在 K=140 下反号、
瓶颈在分数不在上限)不受影响。

### 附带结论:Opt Δ-Flow 不做归一化

这条序列 `Σ side_sign × delta × volume × 100` 只对**订阅过的合约**求和,所以它的
水平里混着我们自己的订阅规模 —— 配额一变就跳台阶。真实 SOXL tape 实测:订阅集按
生产排序从 140 截到 60,整条线只剩 **38.2%**(11-24)/ 66.6%(11-23)。

但归一化治不了它。**任何独立于订阅集的分母,都原封不动地保留分子里的乘性台阶**
(÷ 标的同 bar 成交股数:逐 bar 精确抵消,实测最大差 1.78e-15);唯一能消台阶的
分母本身就是配置的函数,而且收盘才知道。滚动 z-score 被实测证伪 —— 两场都把全场
读数的符号翻了(+1,529,040 → Σz −15.0;−1,110,849 → +12.1),因为滚动均值减掉的
漂移正是 `Cumulative` 存在的理由。

默认配置下台阶几乎读不出来:`opt_flow_cum = False`(逐 bar 净额)、`range = "1d"`、
Y 轴按可见窗口重拟合(`_autorange_cumulative_subplots`)。台阶中位只有 bar 波动
sd 的 0.011–0.29 倍。只有 `range` 开到 2d 以上(Y 轴跨场共用)时才上屏。

**台阶的大部分是排序器的,不是配额的**:完美排序下 140→60 只让 level 掉 10%
(×0.898),生产排序掉到 ×0.475。

**两个副图不要并排比**,这一条从建议升级为已证实:同一组数据换个单位差 20 倍 ——
等效股数 2.09x、delta 名义金额 40.95x、占自身股票 tape 14.6x,12-01 翻转后分别是
15.12x / 295.89x / 105.8x。机制是市场结构事实:QQQ 的期权 delta 流量是它自己股票
tape 的 7.3 倍,SOXL 只有 12.8%,两者相差 57 倍。归一化不掉。


## v0.101.0 - 落地订阅数存进库,以及每场一段只提议的参数建议 (2026-11-24)

minor 级。为「第二天自动调参」铺的第一块,而它先被砍掉了一半。

### 砍掉的那一半

原计划是让**测量带比订阅带宽**:16:50 快照一个比 ±pct 更宽的范围,这样
`option_band_volume` 就不再只能说「带太宽」。它确实有这个盲区 —— 带外的合约
从没被订阅、没被快照、在表里压根不存在。

实测之后撤销。QQQ 2026-11-24,同样那 8 个到期日:

```
订阅带 ±15% ($542-734)  2,288 个合约   原始量 7,522,501   delta 加权 1,770,379
带外的环 ±40% ($383-893)   886 个合约   原始量    55,718   delta 加权       243
                          环里占 0.74% 的原始量、0.01% 的 delta 加权流量
```

盲区是理论上的,不是真的。而且有个**已有的免费信号**覆盖了带真会变窄的那种情形:
`selected 60 of 2,288 candidates` —— 候选数远多于名额时,带不可能窄到有影响;
只有候选数逼近名额时,带宽才成为约束。一次快照都不用花。

### 落地订阅数必须真的存下来

`verify_subscription` 的结果原来只在日志里。第二天要用它,就得入库,而且
**没有任何代理量能替它**:

```
2026-11-23   订阅 261   有 greeks 261
2026-11-24   订阅 200   有 greeks 200
```

这两列相等是**构造上必然**。`sample_greeks` 对**请求的**列表取快照,而快照不需要
订阅 —— 上面那 886 个从没订阅过的环内合约照样快照到了。拿 greeks 数当健康信号,
是让被测对象回答自己。

`option_subscription_check(session, underlying, asked, listed)`,`listed` 为 NULL
是「读失败」、0 是「读成功但一个都没列出来」。它买到的区分是:

| 现象 | 诊断 | 对策 |
|---|---|---|
| asked 60, listed 48 | 账户配额被超额认领 | 降这个 code 的份额 |
| asked 60, listed 60 + caught_nothing | 订阅停止投递 | 降配额**什么都改变不了** |

两者在覆盖率数字上长得一模一样,而对策相反。

### 每场一段建议,只提议不写回

`calibration_advice()` 是纯函数,返回文本行,什么都不写。一场定不了参数 ——
2026-11-24 一只合约就占当天 delta 加权流量的 19.5%,按一场拟合就是按那天的意外
拟合。排序器、单一到期日名额上限、标的之间的配额分配,都等那 8–10 场。

一场能读出来的只有**事实**,不是估计:asked 对 listed、候选数对名额、以及上面
那张表里的两种短缺之别。

### 两个在实现审查里抓到的毛病

- 候选数除以名额数时,`or 1` 把零选中顶成一个**编造的**分母:2,288 个候选除以
  一个不存在的名额,印成「2288x,带很宽松」—— 把最响的故障印成最健康的读数。
  跟「把读失败报成零」是同一个形状,而配额那一支恰恰小心地把它分开了。
- 标题行先于正文打印,异常时日志里留一个空标题。

### 测试

2503 → **2517 passed / 6 skipped**。新增 14 条,4 个变异全被咬:读失败当成零、
掉订阅被建议降配额、预筛无论候选多少都报警、没有记录被读成一切正常。


## v0.100.0 - 两个标的同时采集期权,以及选取第一次被记录下来 (2026-11-24)

minor 级。主线是让 SOXL 和 QQQ 的期权都走 scheduler,而为了这件事能被验证,
顺带把「我们到底漏了多少」这个问题的分母修对了。

### 配额是账户级的,两个采集器是对同一笔预算的两次索取 —— **本节已撤回(2026-11-29)**

> **这一整节的前提是错的,见 v0.107.0。**`option_remain_quota` 的 200 单位是
> **期权链**(同标的同到期日,全行权价+双边算一条),不是合约。两个标的 ×8 个
> 到期日只花 **16/200**,所以「两个采集器抢同一笔预算」这件事**从来没有发生过**,
> 按比例缩减的切分机制解决的是一个不存在的稀缺 —— 而它真实的代价是:加一个标的
> 会**悄悄砍掉**已有标的的份额。
>
> 本节引的三个数(**50 合约读 1、400 读 2、加 120 个已订阅的从 4 降到 3**)
> **没有原始日志留存,不可复现**,不要再当证据引用。前两个其实支持链口径;
> 第三个有机制解释(到期的链被释放)。
>
> 下面的原文保留,因为「静态切分」这个**实现**在 v0.106 之前一直在跑,
> 读历史的人需要看到它当时的理由。

`_QUOTA = 200` 是**账户级**,不是每个采集器。一个标的时这个区别从不显形:
要 200、给 200、对账 100%。加第二个标的,同一段代码就会向一笔 200 的预算
索取 400,而运行时没有任何东西替它们切分 —— `option_used_quota` 不是合约数
(50 个合约读作 1、400 个读作 2、再加 120 个已订阅的从 4 **降到** 3),所以
它读不出来也分不了。静态切分是唯一诚实的机制。

`option_window.quota` 两种写法,**写不出那个会错的读法**:

```
数字  →  账户总额,拿去分        {"quota": 180}            → SOXL 90, QQQ 90
映射  →  各自份额,没列的均分     {"US.QQQ": 140}           → QQQ 140, SOXL 60
超额  →  按比例缩减 + 两条 WARNING,打出「要了多少 / 给了多少」
单标的 → 仍然独占 200(原行为不变)
```

`pct` 同样改成 per-code。右边那个旋钮比配额更吃劲:QQQ 的流量挤在钱附近,
而 SOXL 不能收窄 —— 选取中心是 `last_price`,上一个 RTH 收盘,2026-11-24
那天它是 40.48 对真实 32.60,差 24%。

采集器拿到 `--quota`,并在 **subscribe 当时**回读订阅表(`verify_subscription`),
不再等 `_TELEMETRY_EVERY` 的约 30 分钟。配额不够的那一刻是开盘,不是半小时后。

### 覆盖率在选取变差时会上升

`reconcile` 的分母是**我们自己订阅的那些合约**,也就是选取给自己打分。它不只是
不完整,它**朝错误的方向动**:订阅得少,留下的都是活跃的,比值走向 100%,而真实
覆盖在掉。2026-11-24 的 SOXL 报 100.0%,按完整候选带重算是 **62.4%**;当天成交量
最大的一只合约从头到尾没被订阅(OI 203、成交 88,221,按 `|delta|×OI` 排 230/780)。

两张新表把这件事变成可测的:

| 表 | 何时写 | 语义 |
|---|---|---|
| `option_candidates` | 09:15 选取时 | **意图** —— 完整评分候选列表:分数、排名、是否入选 |
| `option_band_volume` | 16:50 对账时 | **结果** —— 每只候选真实成交了多少,外加收盘 delta/OI |

分数只能在这一刻记:它来自 09:15 的链快照,链不可重取,而排序结束两行之后
`_score` 就被 pop 掉了。没记下来的选取,**永远没人能给它打分**。

`option_band_volume` 不加在 `option_candidates` 上,因为后者是 `INSERT OR REPLACE`:
采集器在收盘后被重跑一次就会把成交量整列抹掉(11-23 就在盘中重选过一次)。

对账多一行带级覆盖,以及一个免费的分解 —— 单一比值分不开「选得差」和「订阅掉了」,
而这两件事要相反的对策:

```
band coverage US.QQQ: X% of the CANDIDATE BAND's volume
  of which: the selection reached Y% of the band, and the subscriptions
            delivered Z% of that
```

逐 code 的 feed 成交量落盘**不花一次额外调用** —— 那次快照本来就付过钱,
只是以前求完和就扔了。配上 `option_candidates`,每天自动攒一份
「分数 vs 已实现成交量」的数据集,任何替代排序器都能离线打分。

### `_MAX_CHAINS` 查了,决定不动

它限制的是到期日**个数**:SOXL 在 45 天内只有 6 个,所以**从未咬过它**;QQQ 有
14 个,被砍掉 6 个,包括 12-18 的月度,视野只到 +10 天而不是 +37 天。

放开它不是补充,是替换。实测(真实 OpenD,monkeypatch,未改生产代码):

| 上限 | K=60 与现状相同 | K=140 名额落点 |
|---|---|---|
| 8 | — | 近 8 个到期日,带外 0 |
| 10 | 60/60(**毫无变化**) | — |
| 14 | 14/60 | **12-18 拿走 68/140**,带外 95/140 |

一个**排序无关**的上界决定了这件事:QQQ ±15% 带内 delta 加权成交量的 **92.4%**
已经住在保留的 8 个到期日里,所以放开上限的全部上行空间 ≤ 7.6 个百分点;而在
12-01 起的真实配额 140 下,放开它把捕获率从约 **49%** 打到约 **17%** —— 反号。
机制可测:换手率(成交量/OI)随 DTE 崩塌,0DTE 53.4 → 月度 0.23,而 ATM 的
平均 |delta| 各到期日都是 0.500–0.501,所以这个分数在到期日维度上本质就是纯 OI,
OI 又是昨日存量。

另外它的保质期只剩 5 场:上限数的是个数,视野随日期自己往前滑,**12-01 起
12-18 自动进前 8**。

**瓶颈是分数,不是上限**:同一天 K=60,生产排序捕获约 **14%**,事后最优约 **88%**。

上面这几个捕获率只给到两位有效数字,是因为它们**依赖用哪一刻的 greeks 打分**。
生产在 09:15 用的那份链快照没有存下来(`option_candidates` 就是为此加的,
但第一批行要等下一场),所以只能重建。两次独立重建给出 13.1%/45.1%/81.0% 和
14.2%/48.8%/87.7%,差约 8% 相对量;而换打分时点的敏感性更大 —— 同一个
top-120 在 09:20 / 10:00 / 12:00 / 15:55 四个时点分别保住 75.6% / 66.9% /
57.4% / 58.5% 的原始量。**定性结论(反号、瓶颈在分数)不受影响,点估计不要引用。**
附带存疑一条 —— `pick_contracts` 注释里「`|delta|×OI` 对已实现 delta 加权流量
Spearman 0.785」复现不出来(SOXL 两场真实 tape:0.479 / 0.223,**两场都输给
OI 单独**,而注释里 0.613 那个数几乎原样复现为 0.610)。单一来源,待复核。

### 基础设施

- **`core/sdk_patches.py`** —— `OpenQuoteContext` 和 `OpenTradeContextBase` 都
  重写了 `close()` 却没带 `reason` 参数,于是 keepalive 看门狗调
  `close(reason=KeepAliveFail)` 时参数被吞掉,`close` 按「显式关闭」处理并把
  `_auto_reconnect` 置 False —— **自愈从此不发生**。六个入口统一打补丁。
- **`core/market_calendar.py`** —— 全休市与半日,规则是**算出来**的不是列表,
  所以不会到某一年悄悄过期。在此之前整条采集链只看 `weekday() >= 5`:假日里
  期权采集器照常 09:15 启动、花掉账户级的链与快照调用、对一个没开市的市场发
  「3 分钟没有成交」警报,最后 16:50 的对账把每一只合约都记进 `caught_nothing`
  —— 把唯一一个掉订阅探测器的可信度花在一个交易所关门的日子上。
- **测试套件不再连真实 OpenD**。`viewer_config` 的 `option_walls` 默认开,
  `__init__` 无条件调 `_on_option_indicator_toggle()`,于是每构造一次
  `TradeViewerQt` 就真开一个行情连接、真拉一条期权链 —— 约 25 次。

### 热力图:一次推送洪峰只付一次渲染

`_on_push` 原来每次推送都渲染,而 feed 是成簇到达的(两次之间中位 14 ms、
p95 304 ms)。`_redraw_orderflow_markers` 则把 iceberg / spoof / stacked-imbalance /
absorption 在整个 `_raw_snaps` 窗口上**从头重算**,而一次 Col(s) tick 会要求它
两遍 —— 先 `_on_tick`,再 `_on_absorb_ready`。py-spy 实测(3001 个样本 / 25 秒)
这条路径上的检测器占整个进程的 **14.2%**,是最大的一块。

合并之后实测:标记重算 **100% 来自定时器**,内联调用为零,重复的那一对消失了。
但一次仍要 590 ms,其中 495 ms 在 `detect_stacked_imbalance`,而它 73% 的时间
花在按 ts 重建 `defaultdict` —— 窗口是 240 列 × 约 1,170 条 ≈ 28 万条。

所以加了按列缓存。每个快照独立求值是**算法的性质**而不是优化,这正是缓存成立
的前提:一列的最后一档到齐之后,它的区间就定死了。缓存只存
`(price_lo, price_hi, direction, ratio)` —— **不存 `bar_idx`**,那个数来自
`bucket_to_idx`,每滚一列整体左移一位,缓存它就等于把标记钉在列已经离开的位置上。
最新那一列**必须**逐次重算:列内每次推送都带同一个列时间戳,它的行集要等下一列
开了才定型。

```
SOXL 28 万条:  140 ms → 21 ms
QQQ  33 万条:  161 ms → 28 ms
```

等价性在 **3,881 次「列中途重检」**上逐次比对,全等。

### 两个窗口终于能并排

主窗把宽度地板设成最宽的那一行工具栏,而 `Opt Δ-Flow` 和 `Cumulative` 两个
勾选框(各 93 px)被加在了**本来就最宽**的 Indicators 行上,把地板顶到 1473,
配热力图的 1140 是 2613 —— 一块 2560 的屏上**任何尺寸都放不下**,实测重叠
193 px 且两个窗口都已经在最小宽度。

两个框挪到 Options 行(它们本来就是子图开关),地板回到 1289 + 1124 = **2413**,
正好是 `4f57a58` 当初修到的那个不动点。

而本该拦住这件事的那条守卫**早就存在、也早就是死的**:它的 skip 条件读
`QT_QPA_PLATFORM`,而字母序在前的 `test_opt_flow_view.py` 在**导入时**就
`setdefault` 成了 offscreen —— 于是每次全量跑都 skip;强行排到最前,env 照样
已经是 offscreen(pytest 在跑任何测试前先导入所有模块),它就在无字体的离屏
样式下量出 3221 并**为错误的理由失败**。兄弟模块在模块级设的环境变量,不是一个
skip 条件能绕开的。测量改到**子进程**里做并强制平台,两种收集顺序下都真跑了。

### 测试

2441 → **2503 passed / 6 skipped**。新增的守卫都做了变异测试:配额切分 3 个、
候选与带级 4 个、带级落盘 5 个、窗口并排 1 个,**全部被咬**。


## v0.99.2 - 期权链改按日期区间拉取,以及 pick_contracts 的第一份测试 (2026-11-23)

patch 级。为加第二个标的做的准备,而它顺带修掉一个一直存在的静默降级。

### 一次调用一个到期日,是账户级预算的浪费

`get_option_chain` 的限流是 **10 次 / 30 秒,账户级**。`pick_contracts` 原来是
每个到期日打一次:

```
SOXL  6 个到期日(--days 45 内)  → 6 次
QQQ   8 个(_MAX_CHAINS 封顶)    → 8 次
两个标的同时 09:15 启动          → 14 次,超限 4 次
```

超限的后果不是"慢",是**静默降级**:`pick_contracts` 记一行 warning、`continue`,
剩下的候选在 `|delta|×OI` 排序里重排,**照样填满 200 个名额**。于是
`subscribed 200 of 200` 绿、对账覆盖率绿、tick 计数绿,而被丢掉的永远是**最远的
几个到期日**(`expiries` 是升序)—— 包括月度那条,而本函数自己的注释写着它
「carried another 22%」的 delta 加权流量。

### 改成区间

`get_option_chain` 的 `start`/`end` 支持区间(文档上限 30 天),响应逐行带
`strike_time`。所以到期日从**行里**读,不从循环变量。

```
SOXL  6 个到期日 → 2 次   (按跨度分组:5 个 + 1 个)
QQQ   8 个       → 1 次   (全部落在 11 天内)
两个标的合计      → 3 次   (余量 7 次)
```

**按跨度分组,不按个数** —— `_chunk_by_span()`。八个 SOXL 周度到期跨 84 天,八个
QQQ 日度跨约 11 天,固定切片会对前者请求一个 API 拒绝的区间、对后者浪费调用。
(我第一版正是按个数切的,注释写"天数"而代码切个数,写盘前的断言没拦住它,
是自己复算跨度时发现的。)

**等价性是被证实的,不是推的。** 3 次真实调用对比区间与逐到期日:
`2026-11-27..2026-12-04` 返回 **568 行**,两次单日查询返回 326 + 242 = 568,
**逐字段集合完全相等**(code / strike_price / option_type / strike_time),
按到期日切片后逐行相同。

**"为不要的行付代价"实测是 0。** `want` 是排序梯子的连续前缀
(`get_near_expiry_dates` 返回 `sorted(set(...))` 再取前 `_MAX_CHAINS` 个),
所以区间 `[min, max]` 内不可能夹着没请求的到期日。568 行里 568 行在请求集合内。
`if expiry not in want: continue` 在生产里基本是死代码,保留是因为它便宜,而且
两个端点的梯子万一互相矛盾时它是唯一的拦截。

### 修掉一条我自己引入的行为退化

SDK 在 `strikeTime` 字段缺失时填一个**空格**(`quote_query.py:3576` —— proto 里
`strikeTime` 是 `optional` 而旁边的距离字段是 `required`),而
`gex.get_near_expiry_dates` 走 `dist` 分支时**不校验就 append**。

```
改前  per-expiry 循环问 OpenD start=' '  → 空 → warning + continue → 少一个到期日
改后  date.fromisoformat(' ')            → ValueError → 整场选股没了
```

实测对比:新代码 0 次 chain 调用、0 个合约;旧代码 7 次调用、36 行、无异常。
**合约一场只选一次,所以这是"少一个到期日"和"没有这一场"的区别。**
`_chunk_by_span` 现在跳过并报警。

### MISSING 原来量的不止它声称的东西

新加的 `chain covered N of M; MISSING [...]` 本来是拿**过滤后的行**比的,所以
一个链答得好好的、只是该到期日没有落在 ±pct 带内的行权价时,也会被报成 MISSING。
已复现(合成梯子):`covered 5 of 6, MISSING ['2026-12-11']` 而链确实答了。

改成单独记一套「链答过的到期日」,**在带宽过滤之前**记录 —— 第一版把 `answered.add`
放在带宽过滤之后,等于又成了"带内行数"的计数,新测试当场抓到。

另外 `no strikes inside +/-pct%` 那条 RuntimeError 现在带上「因到期日不在请求集合
而丢弃的行数」:全部行的到期日都在集合外时,带宽是无辜的,而原来的消息会把下一个
读的人指向错误的子系统。

### pick_contracts 的第一份测试

`tests/analysis/test_option_chain_ranges.py`,15 条。**这个函数在 `tests/` 里原本
一处覆盖都没有** —— 而它的失败模式是对每一个现有检查都不可见的。

5 个变异全杀:退回每到期日一次调用(2 红)、分组失效(3 红)、用 chunk 起点当
到期日(4 红)、不记 answered(1 红)、MISSING 不点名(1 红)、畸形日期改回抛
异常(2 红)。

### 审查抓到的三条空断言,以及我第四、第五次犯同一个毛病

**三条测试在变异下是空的:**

1. **MISSING 的点名断言被邻居日志行救了。** `caplog.text` 里同时有
   `chain fetch failed for X..Y`,它也含那几个日期 —— 把 MISSING 改成不点名,
   **15 条全绿**。改成只对 MISSING 那条记录断言。
2. **`test_contracts_carry_their_own_expiry` 的注释声称了它没有的区分力。**
   原文写「More than one,否则就和给每个合约盖 chunk 起点没区别」—— 实测盖
   chunk 起点会得到**每个 chunk 一个**不同的值,`len(got) > 1` 照样满足,该测试
   在那个变异下**绿着通过**。改成 `got == set(所有请求的到期日)`。
3. **预算那条测试在"完全坏掉"时也通过。** `try/except: pass` 加
   `assert len(calls) < 8` —— **0 次调用也满足**。实测:在循环前抛异常,它仍绿。
   加了下界 `1 <= len(calls) <= 3`。

**第二条是今天第四次「用被测对象回答自己」或「注释声称了断言没有的力量」**
(前三次:key-join 的字典用自己的键建再查自己、十字光标只断言线存在、bins 的招牌
断言拿 `_bins_for_window` 当自己的尺子)。

**还有第五次报了一个没核的数:** 我写「SOXL 8 个到期日 → 3 次」,那是 **fixture**
的数字。真实梯子 `--days 45` 内只有 **6 个**到期日(2027-01-15 是 +53 天,取不到),
所以是 **6 → 2 次**,两标的合计 **3 次**不是 4 次。同一个量在这次改动里一度有三个
互相矛盾的数:源码注释说"八个周度跨 49 天"、fixture 实际跨 84 天、测试 docstring
说 six。已统一。

### 范围与剩余

这是多标的方案 9 条结论里的**第 1 条**。它让原方案里「错开 90 秒启动」整个不需要
了(崩溃重启也只花 1–2 次)。剩下 7 条未做:

- 配置读写共用归一化函数 + `code`→`codes` 一次性迁移(**现在的朴素双读法会在
  用户只按一下 Start 时静默切换标的**,审查已复现)
- `_check_option_window` 里 `EXIT_ALREADY_RUNNING` 分支的裸 `return` 要改 `continue`
- `_tail_opt_reconcile` 必须传 proc(同一 tick 起 N 个对账进程,两个 tail 线程
  **必定**都读到第二个,第一个标的的对账输出整段消失)
- `"opt"` 接进 `_collector_backoff_ok`(期权路径现在没有退避,崩溃后每秒重启)
- `_kill_opt` 批量化 + 共享截止 15 秒(现在最坏 N × 20 秒 UI 冻结)
- `_quit_app` 补 `_kill_opt()`(现在靠 job object 强杀,跳过退订)
- telemetry 补打 `total_used` / `remain`(双标的首场区分"被踢"和"脏读"的关键)

### 还不知道的

- **5 个到期日 / 27 天的区间是不是也等于并集** —— 等价性只在 2 到期日 / 7 天上
  被证实,明天生产要发的正是前者。限流预算不够验。
- **超过 30 天的区间 OpenD 是报错还是静默截断。** 如果是静默截断,MISSING 是唯一
  的发现手段。SDK 不做客户端跨度校验(`normalize_start_end_date` 两端都给就原样
  透传),端点是闭区间,SDK 自己的默认窗口是 29 天 —— 28 至少留 1 天余量。
- 港股 / A 股的 `strike_time` 格式(只验了美股,两个端点都是裸 ISO 日期)。

## v0.99.1 - 热力图的 bin 数改为从窗口导出,QQQ 的 pulled/eaten 终于能说话 (2026-11-23)

patch 级。一个被报过两次的问题,以及三轮审查里我自己写的三条假测试。

### 问题:bin 的「个数」固定,意味着分辨率由标的价格决定

墙标签的 `pulled / eaten` 后缀被 `_wall_fate` 的闸门挡着:半带必须 ≤ $0.03。
而价格窗口跟着近触盘口走、下有 ±1% 的地板,所以同一个「100 个 bin」的设置:

```
SOXL  窗口 2.42   →  带宽 $0.0242  半带 $0.0121   闸门余量 2.5 倍
QQQ   窗口 14.56  →  带宽 $0.1456  半带 $0.0728   超闸门 2.4 倍
```

**这个功能在高价标的上默认就是死的**,而唯一的提示是图例里一行 `_MUTED` 灰字,
被报过两次「QQQ never shows it」都没送达。

### 做法:spin box 变成下限,实际 bin 数每次 rebuild 重算

```python
_bins_needed_for_gate(width)   # 唯一一处算术
_bins_for_window(width)        # max(下限, 过闸所需);够不着封顶就回落到下限
```

**控件永不被写。** 每个调用方从下限重算,所以数字跟着窗口下来也跟着上去:切回
SOXL 就是 100。早先的草案是抬控件本身、而且只抬不降,那需要额外的封顶、切标的
复位和 `blockSignals` —— 三样在这个版本里都不存在。

够不着封顶时**回落到下限而不是最大值**:花 500 个 bin 的网格和渲染时间仍然拿不到
后缀,图例的「too wide at any Bins」才是那里该说的话。

实测(真实盘口,三个交易日):QQQ 盘中落在 `{240:377, 260:223}`,盘前
`{220:436, 240:102, 260:55, 280:5, 300:2}`,闸门通过率从 **0% 变成 100%**;
SOXL 四个时段全部钉在 100,一点没动。

### 一处浮点:ceil 在精确算术里答对,闸门在浮点里问

`16.8 / 280 / 2 = 0.030000000000000002`,比闸门大一个 ULP —— **会付 280 个 bin
的代价然后依然不显示后缀**。加了步进循环直到闸门实际执行的那次除法判过
(实测最多走 1 轮,60 万个宽度里只有 3 个需要)。

加完之后建议函数(`_wall_fate_min_bins`)说 280 而执行函数说 300 —— **两份同样的
算术漂开了**,而它自己的 docstring 早就写着「必须从 bin_size 推导,两者不能漂开」。
抽成一个 `_bins_needed_for_gate`,它们不可能再分家。

### 一处会黑屏的:首建分支设 bin_size 但不重分配网格

实时首建那条路径只设 `_price_min/_price_max/_bin_size`,**不碰网格** —— 在 bin 数
等于 `_reset_grid` 分配时用的那个数的前提下是对的。一旦 bin 数从窗口导出,两者
就能不一致,而 `_paint_column` 用一句静默的 `continue` 丢掉越界的 bin。

实测 50 条真实 QQQ 快照:近档落在 derived 网格的 **bin 117–122**,在 100 宽的
网格里存活率 **0%** —— 你盯的那条近档带整条消失,下面剩一片深档买盘,**不报错、
不自愈**(窗口本身完全合法,四个 rebuild 触发条件一个都不会响)。

同时 `max_cols` 必须取自控件而不是 `MAX_COLS_DEF`:存盘设置是 **720**,常数是
240,而 `_push_column` 按控件决定何时 roll —— 用常数会在**开盘后第 241 秒**
IndexError。

### 三轮审查,三条我自己写的假测试

**一、20 条测试全绿,三个变异全存活。** 第一批测试全写在纯算术上,而**纯算术从来
不是危险的那部分**。删掉首建的 `np.zeros`、改用 `MAX_COLS_DEF`、删掉
`_clear_columns` —— 三个变异在全部 1317 条 `tests/analysis` 下**无一被抓**。
补了 `test_liq_hm_first_build.py`。

**二、补的那条招牌断言用被测函数当自己的尺子。**

```python
want = win._bins_for_window(...)         # 问生产函数答案是什么
assert win._bid_grid.shape[1] == want    # 再拿它当尺子
```

钉的是「网格 == 计数函数说的数」,而会黑屏的不变量是「网格 == `bin_size` 蕴含的
数」。把 `bin_size` 改成按 `n+20` 算、网格仍按 `n` 分配,**1324 条全绿** —— 价格
窗口顶部 8.3% 静默失效,而书固定在正中,行为测试天然看不见。改成几何恒等式
`round(width / bin_size) == shape[1]`,不经过任何生产函数。

**这是同一天里第三次用被测对象回答自己** —— 前两次是 key-join 的字典用自己的键
建再查自己,和十字光标只断言线存在。

**三、max_cols 那条是被配置文件救的。** 它能分辨控件和常数**只因为**
`config/viewer_qt.toml` 恰好是 720;改回 DEFAULTS 的 240 就等于 `MAX_COLS_DEF`,
测试瞎掉且无声。补了对称的守卫(bins 那一半本来就有)。

### 两处测试副作用

滚动那条测试里 `_max_cols_spin.setValue(60)` 触发 `_on_max_cols_changed` →
`set_live(True)` → `_start_push` → **真的 `OpenQuoteContext(...)`**,还起了一个
没被回收的 prefill QThread(`project_qt_test_pitfalls` 记的那个 abort 模式)。
现在 `blockSignals` + `_live = False`,那条 `setDaemon` 警告也随之消失。

它原本只断言「不抛异常」。加了内容断言之后一次收掉三个变异,其中
`np.roll(axis=1)`(滚价格轴而非时间轴)第一版抓不到 —— **「最新列有东西」在两种轴
下都成立**,因为 `_paint_column` 是在滚动之后写最新行的。正确的检验是老列:书是
恒定的,每一列应该完全一样,滚错轴会让老列按年龄逐格偏移。

### 更正:我量错的四个数,以及一句方向反了的机制

```
            原先写的      实测(重量)
SOXL 带宽   $0.029   →   $0.0242
SOXL 半带   $0.0145  →   $0.0121
闸门余量    2.1x     →   2.5x
QQQ  带宽   $0.13    →   $0.1456
```

`$0.029` 是从别人报告里的半带值乘 2 得来的,没有自己量过;而 `$0.004 / 八倍余量`
那一版更糟 —— 它把**半带当成带宽**(正是 `_WALL_FATE_MAX_BAND` 的注释专门立下来
要防的坑),而且假设近触深度为零、窗口纯由 2% 地板决定。

**机制那句话是反的。**「窗口至少 ±1% of price,**所以**便宜股票带细」对 QQQ 成立
(地板在 100% 的快照里都在起作用),对 SOXL **0%**:它的近触跨度是价格的 2.8–3.3%,
地板从来没碰到过,窗口在 mid 33 / 36 / 43 / 50 四个价位上**都是 2.40**,带宽完全
不随价格变。**举的那个便宜例子恰好是要说明的规则的反例。**

### 顺带量到的

**渲染代价**(`max_cols=720`,缓冲画满):100 bins 7.5ms → 300 bins 23.1ms,
按代码自己注释的 ~3.3 pushes/s 是 2.5% → 7.6% 一个核。**QQQ 上 GUI 线程约 3 倍**,
23ms 远小于 300ms 间隔,可以接受 —— 但这是个之前没人量过的 3 倍。

**视觉层**:328px 绘图区下 220 bins = 1.49 px/行、300 bins = 1.10 px/行,
**没有掉到 1px 以下**,不丢行;但 300 bins 只剩 10% 余量。

**盘前不会反复重建**:`n_price` 虽然在 `if` 之前算,但**只在 rebuild 分支里被消费**,
所以 bin 数跳格零成本。

### 一个正确的存活变异

删掉 `if self._col_ts: self._clear_columns()` 在 1324 条下存活 —— **这是对的**。
写 `_bin_size = 0.0` 的只有 `_reset_grid`,而它在更早几行就清空了 `_col_ts`,
所以那个状态在生产里构造不出来。**给虚构状态写测试是在钉虚构**,注释里已经写明
「A no-op today」。

### 待办

- `scripts/classify_ticks.py` 之外,`feeds/order_book_store.py` 也是单连接 +
  `check_same_thread=False` + 零个锁,和今天修掉的期权 store 一样。今天日志里
  `Push callback use too much time` 出现 **643 次**(p50 3.36s,p90 7.38s),
  根因是 `_watchdog` 的 prune 和推送回调抢同一个写锁。SDK 的回调队列无上限所以
  不丢数据,但今天有 **5 次** 队列超过 1000 的警告
- SDK 的 `OpenQuoteContext.close()` 覆盖了基类但**不接受 `reason` 参数**,所以
  `open_context_base.on_tick` 的 keepalive 自愈路径每次都 `TypeError` ——
  **今天 132 次**。需要确认上游版本有没有修

## v0.99.0 - Opt Δ-Flow 副图、净期权墙，以及第一场采集暴露的五个洞 (2026-11-23)

minor 级。第一场真实期权逐笔采集跑完，收盘后把它暴露的问题连同视图层一起修。

### 新增：Opt Δ-Flow 副图（row 6）

`strategy/option/delta_flow.py`（v0.98.0 加的数据层）接进 viewer，第 7 个共享
X 轴的副图，默认关。一行两种读法，工具栏 `Cumulative` 勾选框切换，**默认逐根柱**。

标题写明三件会被读错的事：

```
US.SOXL  Opt Δ-Flow · bar · aggressor · sh-eq
         (option tape; 33,488 prints, 2,664 undirected — NOT the CVD scale)
                                 ^^^^^^^^^           ^^^^^^^^^^^^^^^^^^^^
```

- **aggressor** —— 这是**主动成交方**的 delta，不是「买方」。客户砸买价卖出一个
  call 时，他同时是期权卖方和主动方，本序列记为看跌。做市商视角是整条取负，而
  那个等式只在「做市商是唯一对手盘」下成立 —— 那是假设不是事实，库里没存期权
  盘口，分不出谁挂谁吃。
- **NOT the CVD scale** —— 正股 tape 只有 40–50% 的成交量带方向标记，期权 tape
  有 92%。两条线并排会被当成同一把尺子量的。

### 新增：净期权墙

`top_gex_walls(by_strike, n, net=True)` 按 `net_gex = call_gex + put_gex` 排，
Option 工具栏一个 `Net` 勾选框（默认关）。

现在的 Call Wall 是「`call_gex` 最强的行权价」，而同一行权价上的 put 会抵消它。
测试里那个 fixture 就是实例：

```
K=40   call +1000   put −950    净  +50    ← 分列模式选它
K=45   call  +600   put  −50    净 +550    ← 净模式选它
```

**K=40 的 call gamma 是全场最大，95% 被同一行权价的 put 抵掉。** 做市商对冲残差，
所以画在 40 的那条线高估了实际要交易的量。

默认关，因为别的 GEX 工具都显示分列视图，**静默地和它们不一致比加个开关更糟**。
标签从 payload 取而不是从勾选框取，所以勾上之后、新帧落地之前那 0.3–1.4 秒，
屏幕上是旧的分边墙配 "Call Wall" 标签，一致。

### 第一场采集：83.5% 不是数据丢失，是两把尺子

```
feed 成交量  334,294 张      我们采到 279,295 张 = 83.5%
```

按首笔时间 09:40 切开：

```
开盘就在交易的 170 个合约   ratio 0.8336   缺口 54,999   ← 全部缺口在这里
整条 tape 在干净窗口内的 28 个   ratio 1.0000   缺口 0     ← 逐个精确相等
```

**`feed_vol` 是 09:30→收盘整场，我们的分子从 09:39:29 开始。** 83.5% 量的是
「我们上线了多久」，不是「我们在线时漏了多少」。28 个全程在线的合约逐个精确相等，
**所以 snapshot 的 `volume` 和 TICKER 推送是同一个口径，没有任何过滤。**

机制证据：按「这个合约的生意有多靠近开盘」分组，覆盖率 0.951 / 0.892 / 0.818 /
0.718 单调走；按成交量分组几乎没有梯度（0.914/0.843/0.832/0.836）。**吞吐丢包会
给出后者的形状，空窗只会给出前者的。**

### 更正：订阅不回补历史（v0.97.2 / v0.98.0 那句话是错的）

那两版都写着「开盘那 9 分钟没丢，订阅会把当天已累积的逐笔补发回来」。**实测重启
前的行是 141 个合约每个正好 1 笔**（直方图 `{1: 141}`）—— OpenD 在订阅时只推该
合约的最后一笔成交。那个「逐分钟 5/2/6/3/6/1/13/19/41 笔」不是回补的残片，是 141
个「最后一笔」按各自时间散开的样子。

两处 CHANGELOG 已划掉原文并更正（错版本已提交，会被引用，所以保留而不是删除）。

### 四处修复

**1. store 的跨线程连接没有锁。** `check_same_thread=False` 的单连接，push 线程
和 greeks 采样线程同时 `executemany + commit`，全文件零个锁。当天两次
`cannot commit`，每次代价是**整个 push batch**（最坏 74 笔 / 2,136 张）。
`@_locked` 装饰 13 个方法 —— 锁必须按**方法**不是按**调用**，要保护的不变量是
语句和关掉它的 commit 是一个单元。去掉 13 个装饰器后并发测试立刻
`InterfaceError: bad parameter or other API misuse` 加 `SystemError`。

**2. 订阅后补抓。** `backfill_after_subscribe()`，订阅完立刻 `get_rt_ticker`
一轮。当天本来就够用：空窗内单合约最多约 470 笔，200 个全在 1000 笔上限内。
SDK 查不到这个接口（proto 3010）的限频记录，所以写成自限的：分批 20、批间停
1 秒、**第一次被拒就整个停掉**，配 `--no-backfill` 逃生口。

**3. 开盘自检。** `state["last_tick_time"]` 写了但**全文件没有一处读取**，
telemetry 30 分钟一行，当天是人在第 9 分钟发现的。开市后 3 分钟没有任何成交 →
`log.error` + 重订阅 + 补抓，**只触发一次**（对着坏掉的 OpenD 反复重订阅比大声
报错更糟，仓库里有先例）。

**4. 对账话术 + `live_from`。** 日志改成 `of the feed's WHOLE-SESSION volume ...
our tape starts <时间>`，`option_coverage` 加 `first_ts` 列。旧话术隐含「我们全场
在线」，而**库里任何下游都查不出我们几点上线**。

### `TickerDirect` 有四个值，不是三个

```python
BUY = 'BUY'   SELL = 'SELL'   NEUTRAL = 'NEUTRAL'   NONE = 'N/A'
```

`NEUTRAL` = 成交落在买卖价之间（真实分类），`N/A` = feed 给不出。两个采集器都把
后者压成前者。期权采集器已改；**但当天这条修复没生效**（进程 09:39:29 起、文件
11:55 改），所以整场仍是折叠的，`unknown == 0` 的含义是「采集器说不出来」。

正股采集器没改。下游读 `direction` 的地方过了一遍，唯一会被四值**静默打破**的是
`scripts/classify_ticks.py:133` 的 `== "NEUTRAL"`（会跳过每一笔 `N/A`，不报错不
计数），那一行已改成 `not in ("BUY","SELL")` —— 正股切四值的前置条件现在满足了。

### 测试：全套 10+ 分钟 → 65 秒

卡的从来不是测试（62 秒跑完），是**进程不退出**：25 个测试文件构造
`TradeViewerQt`，每个 OpenD context 带一条 `CallbackExecutor` 线程，**不是
daemon**。Python 关闭时等每一个非 daemon 线程。

修法是 SDK 自己的开关：`conftest.py` 顶部 `SysConfig.set_all_thread_daemon(True)`，
在任何 context 建立之前。强退 hook 保留作**兜底，从此不该再响** —— 响了就是新泄漏，
而它会打出线程的 target 和栈。

**第一版的归因是错的**：怪到了 "OpenD network threads"，还调了
`NetManager.close()`。实测 `NetManager` 那条本来就是 daemon（套件里那条
`setDaemon() is deprecated` 警告就是它），真凶是 `open_context_base` 在
`_auto_reconnect` 下**先新建一个 CallbackExecutor 再关旧的**，所以每次
`ctx.close()` 都留下一条新的。

### 新增 69 条测试，全部做过变异

| 文件 | 条数 | 变异 |
|---|---|---|
| `test_opt_flow_view.py` | 15 | 7 个全杀 |
| `test_delta_flow.py` | +6 | 分桶偏移一根 → 5 个参数化全红 |
| `test_gex_net_walls.py` | 7 | 去掉 net 分流 → 5 条红 |
| `test_option_tick_store_threads.py` | 3 | 去掉 13 个锁 → `InterfaceError` |
| `test_subplot_xaxis.py` | +1 行 | **第一版存活**，见下 |

### 写测试时自己栽的三次，照实记

**一、`test_subplot_xaxis.py` 的第一版变异存活了。** `viewer` fixture 是 module
级共享、参数化按字母序跑，`_plot_dcvd` 排在 `_plot_oflow` 前面，**带着 bug 把
oflow 的刻度也设上了**，轮到 oflow 时读到残留就过了。测的是「轴上有没有刻度」而
不是「这次调用设没设」。加 `setTicks(None)` 才真。

**二、十字光标那 6 条参数化只覆盖四个登记点里的一个。** 它们只断言线存在且在
plot.items 里，从不调 `_on_mouse_move` —— **删掉 `setPos/setVisible` 那行照样
全绿**，而报的那个现象「线停在上一排」正活在那里。压成 1 条结构 + 2 条 hover，
覆盖 1/4 → 4/4。

**三、key-join 那条测试的「决定性那半」什么都没测。** 字典是用 `chart_keys` 自己
建的再拿 `chart_keys` 去查，**没有一个 `by_bar()` 产出的 key 参与** —— 它测的是
pandas 的哈希相等。而且单条 greeks 样本盖不住 40 根 bar，15 分钟以上只有 1/40 根
进入断言。改成从 `by_bar` 的输出建字典、每根一个 greeks 样本之后，分桶偏移一根的
变异让 5 个参数化全红。

还有一条顺带发现：我原本写的 `test_a_naive_join_on_time_key_would_match_nothing`
**跑出来是红的**。`bar_start_keys` 对 1 分钟只是减一分钟，ends 和 starts 重叠
(N−1)/N —— 一个交易日是 99.7%。所以真实情况是**会对上但整体错开一根**：每根 K 线
拿到的是它收盘之后那一分钟的期权流量，**一分钟前瞻，10 根里 9 根不报错**，和
2026-11-14 作废 drill 红绿灯的失败形状一样。比「一根都对不上」危险得多。

### 视图层：五个只有打开窗口才会发现的 bug

数据层 28 条测试、8 个变异全杀，然后一下午出了五个 bug，**没有一个是算错了数**：

| | 现象 |
|---|---|
| `setYRange` 永久关掉自动缩放 | 数据按 ±1e6 画上去，视野锁在 ±1，**标题正常、面板全空** |
| note 画在 `x=0` | 图表开在第 4000 根，说明文字在屏幕外 4000 根的地方 |
| Y 按整条序列缩放 | 可见段 10% 的变化被压进 100% 的量程 |
| x 轴印 bar 序号 | 刻度嵌在 `if self._ind("dcvd")` 里，**DCVD 默认开所以看不出来** |
| 十字光标不延伸 | 四个登记点一个没做 |

**加一行副图要登记的地方有 15 处，分散在文件四处，没有任何东西强制它们同步。**
`_set_xaxis_ticks` 的 docstring 里早就记着 v0.44.0–v0.45.2 的 DCVD 旧病，这次
原样复发了一次。

### 其余

- `_opt_flow_range` 改从 payload 取，和 `code`/`minutes` 同源 —— 否则「关行→改
  Range→开行」会让身份校验**放行**一帧错窗口的数据
- `_trigger_opt_flow_fetch(stale=)`：轮询撞车时 skip，身份变了才 latch
- `_on_indicator_toggle` 的 fetch 加条件 —— 之前**点任何一个指标勾选框都白跑一次
  0.5–2.8 秒的三表 join**
- `_opt_flow_resync()` 给 Range / 时间框架 / 标的三处共用（时间框架那条本来漏了）
- `closeEvent` 的 wait 3s → 8s 并去掉 `terminate()`（最坏查询 2.75s）
- `candle_start` 向量化：`by_bar` 208ms → 91ms
- `analysis/liq_hm_window.py` 首建分支加了隐患注释：那里设 `bin_size` 但**不重新
  分配网格**，任何以后改 `n_price` 来源的人都会踩

### 待办

- 热力图 QQQ 的 `pulled/eaten`：bin 的**个数**固定意味着分辨率由标的价格决定
  （SOXL $40 半带 $0.004，QQQ $650 是 $0.07，闸门要 ≤$0.03）。方案已审两轮，
  未实现
- `CONTRACT_MULTIPLIER = 100` 换成 snapshot 里已有的 `option_contract_size`
- 正股采集器切四值词汇表
- `_oflow_label` 悬停数值标签（CVD/A-D/DCVD 都有，这行没有）

## v0.98.0 - 期权 delta 流量数据层，以及一个被引用了一个多月的覆盖率 (2026-11-23)

minor 级。新子系统 `strategy/option/delta_flow.py`，外加审查翻出来的三处更正
——其中一处是我自己当天写进文档的假事实。

### 新增：期权 delta 流量

```
aggressor_delta_shares = side_sign × delta × volume × 100
```

`delta` 的符号自带 call/put 信息（call 为正、put 为负），所以**不需要分支**：
`side_sign × delta` 的符号就是主动方的标的方向。四个角用当天真实成交各验一笔，
并做了一个和存储 delta **无关**的独立检验：按分钟取每个合约自己的成交价、和
正股同分钟做一阶差分相关——期权定价理论要求 call 为正、put 为负，这条链不共享
greeks 字段。119 个合约（CALL 66 个 r 均值 +0.588、PUT 53 个 r 均值 −0.576），
`sign(存储 delta) == sign(经验 r)` 命中 **119 / 119**。

### 「这是谁的 delta」——三个口径，只有一个是对的

| 口径 | 含义 | 是不是本模块 |
|---|---|---|
| **主动成交方** | 谁跨价差谁拿 | ✅ |
| 做市商 | 库存 delta | 取负 * |
| 期权卖方 | 空头期权那一边 | 都不是 |

第三行是陷阱：「期权卖方」既不等于「被动方」也不等于「做市商」。客户砸买价卖出
一个 call，他**同时**是期权卖方和主动方，本序列记为看跌（对客户正确），而做市商
接走了多头 call。所以「卖方视角」在一笔上和「主动方视角」重合、下一笔上相反，
它不是一个稳定口径，不提供。

`*` 取负只在「做市商是唯一对手盘」下成立，**那是假设不是事实**：做市商也主动吃
单、客户也挂被动单，而库里没存期权盘口，分辨不了。所以变量叫 `aggressor`，不叫
`customer`——名字里不写进一个验证不了的假设。另外做市商**持有**的 delta 不是他
**要交易**的量：对冲多头 delta 是卖出标的。

### 三道闸，每一道都来自审查

1. **feed 时钟超前** —— 当天有 260 行 greeks 的 `upd` 比我们自己的采样时刻还晚，
   最多晚 218 秒。今天一笔都没配上，但配上一次就是货真价实的前瞻（报价晚于它
   定价的那笔成交）。「今天没发生」不是一道闸。
2. **delta 符号违例** —— CALL 带负 delta / PUT 带正 delta 一律丢弃并计数。当天
   15,848 行 greeks 零违例，但那是一个标的、一场、一个券商，所以这是断言不是注释。
3. **报价新鲜度与采样新鲜度是两件事** —— `MAX_GREEKS_AGE_S` 管的是**我们什么时候
   采的**，`upd` 管的是**数据本身多老**。当天 21.8% 的 greeks 行上两者差 15 分钟
   以上，`quote_age_s` 最大 **9686 秒（2.7 小时）**。超过 300 秒的**照用但计数**，
   不丢——丢掉会让全天净值动 **−11.1%**（+1,174,149 → +1,044,268 股），这个幅度
   的取舍属于调用方，不属于本文件里的一个常数。

### `TickerDirect` 有四个值，不是三个

```python
BUY = 'BUY'   SELL = 'SELL'   NEUTRAL = 'NEUTRAL'   NONE = 'N/A'
```

按官方文档 `NEUTRAL` = 成交落在买卖价之间（**一个真实的分类**），`N/A` = feed
给不出（字段缺失 / 非 int / 枚举未知三种情况的并集）。两个采集器都把后者压成
前者。期权采集器已改。

**但这条修复当天没有生效，而我在模块文档里写了它生效了。** 进程 PID 28896 起于
`09:39:29`，文件改于 `11:55:56` —— 整场都是折叠的，`unknown == 0` 当天的含义是
「采集器说不出来」而不是「一笔都没有」。那句话已经改掉：这是会被下一个会话当
事实引用的句子，也是本次审查抓到的最要紧的一条。

**正股采集器没改。** 下游读 `direction` 的地方过了一遍，`feeds/delta_bars.py`、
`analysis/orderflow_detect.py`、`analysis/liq_hm_window.py` 全部写成
`not in ("BUY","SELL")`，第四个值进来不破。**唯一会破的是
`scripts/classify_ticks.py:133` 的 `== "NEUTRAL"`** —— 它会**静默跳过**每一笔
`N/A`，不报错不计数。那一行已改成 `not in ("BUY","SELL")`，正股切四值的前置条件
现在满足了。

### 更正：覆盖率不是 13%，是 40–50%

`doc/ORDER_FLOW_GUIDE.md` A.5 一个多月来写着「Delta / CVD 只覆盖约 13% 的流量」。
那个数是：

```
交易所标记 |delta|  5,064 股/分   ← 净值：|BUY − SELL|
NEUTRAL 成交量     33,698 股/分   ← 毛值：成交量总和
                                   ← 相除得 13%
```

**一个净值除以一个毛值。** 分子是买卖相抵后的差额，分母是没相抵的总量。极端
情况买卖完全平衡时分子为 0，按这个算法「覆盖率 0%」，而实际每笔都带标记。

同口径（signed 成交量 ÷ 总成交量，2026-10-07 当天）是 **40.0%**。而且**同一个
附录的 A.3 表一直就给着正确的比较**：BUY 678,102 + SELL 640,449 对 NEUTRAL
1,565,360 → **45.7%**。两个数矛盾了一个多月没人发现。

近几日同口径：11-17 46.0% / 11-18 45.9% / 11-19 50.2% / 11-20 45.4% / 11-23 50.0%。

**定性结论不变**（NEUTRAL 是个大的、带真实方向、被系统性漏掉的桶），变的是幅度
——不是「瞎掉八分之七」，是**漏掉一半左右**。A.4 的三个相关系数没动，待复核。

**期权 tape 完全不同**：NEUTRAL 只占 7.8% 笔数 / 5.9% 成交量。机制可查：当天
正股 NEUTRAL 有 68.4% 是亚分价成交，期权 tape 30,504 笔里**亚分价 0 笔**——期权
没有那个档位制度。所以「丢掉 NEUTRAL」在两个场子里的代价差一个数量级。

### 被审查推翻的一条：相关性不是正确性自检

我原先写「符号配对正确的流量序列按构造就会和同一分钟的价格同向，所以 +0.566
是正确性自检」。**后半句不成立。** 同一批 bar 上换构造：

| 构造 | diff r |
|---|---|
| 正确（side × delta × vol） | +0.532 |
| delta 换成常数 0.5 | +0.404 |
| **错误：用 \|delta\|，put 不翻号** | **+0.430** |

一个**已知错误**的符号规则给 +0.430，正确的给 +0.532，N=30。按 Fisher-z 要把这
两个分开需要约 **300 根 5 分钟 bar（≈4 个交易日）**。所以这个相关系数对「符号对
不对」的分辨力≈0——站住符号的是上面那个 119/119 的合约级检验。

成立的部分：同期方向关系**是真的**（符号洗牌零分布 p<0.0005，不是成交量聚集的
伪相关）；而「N=19 说明不了什么」比我说的还狠——两条随机游走在 n=19 时 |r|>0.851
的概率是 4.4%，全窗 31 根 level r 掉到 +0.687，**后 19 根掉到 +0.091**。
**level 相关整个不再报告。**

还查了两件事，都不是：前瞻（把 merge 改成 `forward` 故意用未来 greeks，diff r
仍是 +0.532——这个相关系数对 greeks 的时间完全瞎，排除前瞻靠的是 `greeks_ts > ts`
的 0/28,084）；同源伪相关（`spot` 取自 `option_greeks`，换成正股独立价格后反而
升到 +0.652；盘中两者 level r +0.954、价差中位 $0.105）。

**一个请别带走的数**：`corr(net_t, ret_{t+1}) = +0.343`（N=30）。看着像预测力，
CI 大致 [−0.02, +0.63]。在有留出段之前这个数不存在。

### 测试

`tests/strategy/test_delta_flow.py` 22 条。模块原本**一个测试都没有**。变异测试
八个全被抓到：

```
merge_asof 改 forward              12 failed
用 |delta|、put 不翻号              2 failed
去掉 feed 时钟超前闸                1 failed
去掉 delta 符号闸                   2 failed
NEUTRAL 和 N/A 合回去               1 failed
放 all-NA 帧进 by_bar               1 failed
cum 无视交易日边界                   1 failed
陈旧报价改成丢弃                     1 failed
```

最后一条解释一下：`attach_delta` 的 no-greeks 路径返回 `signed_delta = NA`，求和
后 NA 变 0——那个帧喂进 `by_bar` 会画出「一整天成交、净流量恰好为零」的图，不报错。
现在拒绝它。

### 这一场数据的三个坑

- **09:30–09:39 的 9 分钟是残片**：逐分钟 5/2/6/3/6/1/13/19/41 笔，09:40 起每分钟
  400–650 笔。~~那段只是重启后 backfill 捞回来的、每合约封顶 1000 笔的残余。~~
  **更正（2026-11-23 收盘后）：没有 backfill。** 重启前的行是 141 个合约
  **每个正好 1 笔**（直方图 `{1: 141}`）—— 订阅时 OpenD 只推该合约的最后一笔
  成交。那段逐分钟计数是 141 个「最后一笔」按各自时间散开的样子，不是回补。
  **`cum` 的起点基数是残缺的，今天任何关于开盘推动的说法都不能用。**
- **261 行订阅不是两套选择**：`record_subscriptions` 是 `INSERT OR IGNORE`，
  09:39 那次只给 61 个新 code 盖了新戳。但**配额是账户级 200 而订了 261 个**，
  261 个都有 greeks、只有 **197 个出过成交**——分不清「本来不活跃」还是「被静默
  挤掉」。收盘后 `option_coverage` 能回答。
- **09:15 的 spot 30.88 是周五真实收盘**（正股 tape 核过），今天开 44.8，跳空
  **+45%**。run1 的行权价窗口围着一个低 30% 的 spot 画，池子偏向虚值 put / 实值
  call（163 put vs 98 call）。任何关于「流量结构」的汇总要记这个构成偏差。
- 另：**任何用 `option_greeks.spot` 搭的价格序列必须掐掉 09:30 之前的行**——盘前
  那几根 spot 冻结在 30.88，和正股的 44.5 差 13.88，一个离群点能把 Pearson 整个
  拽翻（审查自己先栽了一次，−0.61 变 +0.779）。

### 待办

- `CONTRACT_MULTIPLIER = 100` 是硬编码断言，而 `option_contract_size` 就在采样器
  **已经在拉的那个 snapshot 里**（`quote_query.py:656`）。零额外 API 代价就能把
  假设换成字段。
- 正股采集器切四值（前置的 `classify_ticks.py` 已改）。
- `ORDER_FLOW_GUIDE` A.4 的三个相关系数复核——同一节的 A.5 已经翻车。
- 全套测试：09:15–16:25 不能跑（GUI 测试会订阅），收盘后补。

## v0.97.2 - 第一场开盘 22 分钟一笔没存，而三个计数器都是 0 (2026-11-23)

patch 级。一行。`_make_handler` 返回的是**类**，不是实例。

### 症状

2026-11-23 09:15 采集器按时启动，订阅报 `RET_OK`，greeks 采样每 15 秒一轮正常
写入，`session:` 行一路健康 —— 而 `option_ticks` 到 09:37 为止 **0 行**。

```
09:32:26  session: 0 ticks (0 dropped dup), 1007 greeks rows over 50 sweeps
09:34:58  session: 0 ticks (0 dropped dup), 1207 greeks rows over 60 sweeps
09:37:30  session: 0 ticks (0 dropped dup), 1407 greeks rows over 70 sweeps
```

**三个计数器同时为零**是唯一的线索：`ticks=0` 加 `dropped=0` 加
`handler_errors=0`。handler 要是跑过而数据有问题，`dropped` 或 `handler_errors`
里总得有一个动；三个都不动，说明 handler **一次都没被调用**。

### 定位

排除顺序（每一步都是可证伪的，不是推测）：

1. **合约在不在成交** —— 快照 `US.SOXL261127C36000` 今天 `vol=2385`、
   `update_time=09:32:14`。在成交。
2. **订阅在不在** —— `query_subscription` 返回 200 个期权合约全在 `TICKER`
   列表里，`option_used_quota=6 / remain=194`。在。
3. **是不是账户没有期权逐笔推送权限** —— 从一个独立 context 订阅同一个合约，
   45 秒收到 7 笔推送（7.55 → 8.55，全 BUY），`get_rt_ticker` 也正常返回。
   **推送本身完全正常，配额前后都是 6，这次探测一分钱没花。**

   （顺带记一条：`get_rt_ticker` 的「请先订阅 Ticker」是 **per-context** 的。
   配额是账户级的、任何 context 都看得见，但**读取权限跟着订阅它的那个
   context 走**。所以从外部 context 拉取来判断采集器的死活是无效实验。）
4. 于是只剩代码。差别就一个字符：探测里写的是 `set_handler(H())`，采集器写的是
   `set_handler(_make_handler(store, state))`，而 `_make_handler` 结尾是
   `return _Handler`。

### 真因

```python
# moomoo/common/handler_context.py
for protoc in self._handler_table:
    if isinstance(handler, self._handler_table[protoc]["type"]):
        self._handler_table[protoc]["obj"] = handler
        return RET_OK
return RET_ERROR
```

`isinstance(类, TickerHandlerBase)` 是 `False` —— **类不是自己的实例**。所以
`set_handler` 落到 `return RET_ERROR`，**而调用方把返回值丢掉了**。

handler 从头到尾没装上。OpenD 照常推送，SDK 在 `_handler_table` 里找不到这个
proto 的处理器，每一笔都在进入本文件任何一行代码之前就被丢弃了。订阅是真的、
greeks 是真的、日志是真的 —— 只有逐笔是空的。

### 修复

两处：

- `_make_handler` 返回 `_Handler()`
- **检查 `set_handler` 的返回值**，`RET_ERROR` 直接退出码 6 拒绝运行

第二条才是真正的修复。第一条是这次的具体错误，第二条让下一次同类错误在启动的
第一秒就喊出来，而不是跑一整天再从空表里发现。

### 测试为什么十条全过却没拦住

`tests/analysis/test_option_tick_handler.py` 的 fixture 是
`cls = _make_handler(...)` 然后 `cls()` —— **它自己实例化，再直接调
`on_recv_rsp`**。十条测试测的全是 handler 的逻辑（计数、去重、方向归一、异常
不外逃），**没有一条碰过 `ctx.set_handler`**，也就是 bug 所在的那一步。

新增 `TestTheHandlerIsActuallyInstallable` 两条，钉的是接线不是逻辑：

- `isinstance(_make_handler(...), TickerHandlerBase)` —— 用**真的** SDK 基类，
  因为那正是 `set_handler` 用的谓词
- `HandlerContext().set_handler(_make_handler(...)) == RET_OK` —— 再往下一层，
  让 SDK 自己的派发表来判

变异测试：把 `return _Handler()` 改回 `return _Handler`，两条新测试都红。

### 这一场的数据：开盘没丢，但有一道缝

09:39:29 强杀采集器、scheduler 一秒内用新代码拉起，`DATA RECEIVED` 在订阅的
**同一秒**就打出来了。而且**开盘那 9 分钟没有丢**：库里最早一笔是
`09:30:05.962`，早于重启。

**这句话是错的，2026-11-23 收盘后更正。** ~~订阅会把当天已累积的逐笔补发回来
（受每合约 1000 笔上限约束）~~ —— **订阅不回补任何历史**。重启前库里的行是
141 个合约**每个正好 1 笔**，OpenD 在订阅时只推该合约的最后一笔成交。那个
`09:30:05.962` 是某个合约在空窗期间的最后一笔，不是空窗被捞回来了。

**代价是 09:30–09:39:29 整段丢失**，而收盘对账的 83.5% 把这段也算进了分母：
按首笔时间 09:40 切开，开盘就在交易的 170 个合约扛下全部 54,999 张缺口，而
整条 tape 都落在干净窗口内的 28 个合约**逐个精确相等、缺口为 0**。所以
snapshot 的 `volume` 和 TICKER 推送是同一个口径，83.5% 量的是「我们上线了多久」
而不是「我们在线时漏了多少」。

**但这一场的 `option_subscriptions` 有 261 行，不是 200。** 两次选合约用的 spot
不同（09:15 的 `$30.88` 是周五收盘，09:39 的 `$41.89` 是盘中实时），选出的集合
只有 139 个重叠。所以：

> **16:50 的对账会把只出现在第一次选择里的 61 个合约报成 `caught NOTHING`。
> 那是今天这次重启的产物，不是订阅掉线。** 判断订阅有没有被踢，要看
> `telemetry: subscribed N of 200` 那一行，不是看 `caught_nothing` 的个数。

第二次选择明显更好：764 个候选（第一次 468），只有 27 个没有 greeks 可打分
（第一次 120）—— 因为窗口这次是围着真实价算的。

### 附带记录：盘前快照不刷新

`get_market_snapshot('US.SOXL')` 在 09:15 返回的是 **周五 16:00 的冻结记录**
（`update_time=2026-11-20 16:00:00`，`pre_price/pre_high/pre_low` 全是周五盘前的
44.26 / 44.89 / 35.08）。而同一时刻 ob_collector 看得到今天实时的 35.74/35.73
—— 因为它订阅时带了 `extended_time=True, session=Session.ALL`。

**期权合约的快照是活的**（`update_time` 是当天、秒级），只有标的的不是。
`pick_contracts` 用标的快照取 spot，所以盘前启动时拿到的必然是上一个 RTH 收盘价。

今天这个偏差有 16%（30.88 vs 35.75），但 ±80% 的窗口是 $6.18–$55.58，没有漏掉
任何会成交的行权价；而且排序也没有被带偏 —— 实测选出的 200 个里，落在真实价
±10% 内的有 49 个，落在陈旧价 ±10% 内的只有 31 个。原因是打分用的
`|delta|×OI` 里 **OI 是真实的**，持仓反映市场实际押在哪。

### 待办

- `_launch_opt` 加 `--days`，让盘前启动时能用更稳的 spot 口径（或者干脆在
  `pick_contracts` 里优先用 `overnight_price` / `pre_price`，需要先确认这两个
  字段在盘前是不是也冻结）
- 全套测试今天没跑 —— 09:15–16:25 之间跑全套会构造 `TradeViewerQt` 并订阅，
  污染 `subscribed N of 200` 的读数。收盘后补。

## v0.97.1 - 一个会在停止时跳过全部清理的等待，以及 23 个测试文件的析构 (2026-11-23)

patch 级。三处修复加一处测试卫生，都是上一版留下的。

### CTRL_BREAK 停止在默认配置下必定超时

`_kill_opt` 用 `CTRL_BREAK_EVENT` 而不是 `terminate()`，为的是让采集器的
`finally` 跑到。但**采集器当时在等什么，决定了它多久才能听见**。

驱动 scheduler 自己的 `_check_option_window` → `_launch_opt` / `_kill_opt`
（之前那次验证用的是**手搓的 Popen**，只复制了参数，没调 scheduler 的方法）：

```
采集器在 stop.wait(5)    CTRL_BREAK 0.02 秒响应，清理跑到      ← 之前"验通"的那次
采集器在 stop.wait(60)   10 秒超时 → 回退 terminate → 清理跳过
```

**而默认采样间隔是 15 秒 > `_kill_opt` 给的 10 秒,所以每天 16:25 的自动停止
都会跳过清理。** 上一次之所以通过，纯粹因为随手用了 `--greeks-secs 5`。那是
一次运气，不是一次验证。

新增 `wait_interruptible()`，把等待切成 1 秒片。审查独立复现了 bug 和修复
（真实 console event，不依赖本地 harness）：`wait60` 10.00 秒超时回退，
`sliced60` 0.02 秒干净退出。

**机制的解释改过一次。** 原先写的是「信号处理器只在字节码之间跑，
`Event.wait()` 阻塞在 C 层所以跑不了」—— 审查用 `time.sleep` + SIGINT
证伪了（处理器 0.00 秒就跑了，PEP 475）。成立的说法更简单：**SIGBREAK 下
所有被测的阻塞构件都把处理器压到各自超时为止，所以规则是「任何单次阻塞
不能超过监管者的耐心」。** 修复不变，理由换了。

**一个够不到的阻塞点，记录在案：** SDK 每个同步查询底下都是
`Event.wait(timeout=20)`，所以清理块本身最坏能跑 60 秒以上、超过 10 秒预算。
不改，因为跳过清理不丢任何补不回来的东西 —— 16:50 的对账是独立进程。

### 后台线程直接写 Tk 控件

`_tail_opt_proc`（以及 `_tail_opt_reconcile`）从采集器的 stdout 读行，然后
**直接调 `self._log()`，而 `_log` 操作 Tk 文本控件**。另外两个 tail 线程都走
`self.after(0, ...)` —— 它们是故意绕的，新写的这两个没绕。

后果是静默的：`except Exception: pass` 会吞掉
`RuntimeError: main thread is not in main loop`，于是 **`[opt]` 日志行中途
停止**。而那些行是第一场观测的全部产出 —— `DATA RECEIVED`、
`telemetry: subscribed N of 200`、greeks lag。跑了一整场却不知道它跑得好不好。

本地 harness **结构上看不见这个** —— 它把 `_log` 换成了 list append，
替换掉的正是出问题的那个东西。

### Start 按钮现在也管期权

`_check_option_window` 原来在 `_collector_running` 守卫之外，所以不按 Start
它也会跑。那不是深思熟虑的决定，只是和几个 cron 检查放在了一起。改成
`active = self._collector_running and ...`：按 Stop 必须意味着全停，否则会
留下一个屏幕上没有任何东西交代的采集器。

### 23 个测试文件 teardown 里的 processEvents

`tests/analysis/test_multi_vp_live.py` 在原位连跑 10 次崩 **9 次**，每次都在
21 条测试全过之后、module-scoped `qapp` fixture 的析构里。`-s` 下的真因：

```
Fatal Python error: PyEval_SaveThread: the function must be called with the
GIL held ... but the GIL is released (the current Python thread state is NULL)
```

删掉那一行之后，同位置同命令 **10 次 0 崩**。

```
旧 teardown   9 / 10
加上修复      0 / 10
```

全仓 23 个文件是同一个写法，全部改掉。改动可证明无害：module-scoped
fixture 的 `yield` 之后运行在该模块最后一个测试结束之后，**没有任何断言能
观察到它**；`git diff` 确认 23 个删除行全部紧跟 `yield app`，没有一个在测试
体内。

**没有被证实的部分，照实写：**

- **机制未定位。** 「widget 已 GC + 积压 deleteLater + processEvents 执行
  它们」是推断。审查把文件逐字节复制到别处，跑五种 pytest 形态、成分矩阵
  （强制 GC / 保住包装器 / 只跑 DeferredDelete / 停掉 QTimer / 注入必失败的
  测试），**39 次一次都没复现**。唯一未排除的差异是运行位置 —— 而在原位
  是 9/10。位置本身是个变量，原因不明。
- **套件级的间歇崩溃是否因此消除，尚未证实。** 改动后只有 1 次干净的全套。
  在「什么都没变」的零假说下，连续 k 次干净的概率是 (1/3)^k，1 次说明不了
  任何事。下次真崩的时候要用 `faulthandler` 抓全栈，并记下**是哪条测试
  失败了**，而不只是记下它 abort 了。
- `CHANGELOG:4587` 早就记过这个 abort，触发条件写的是「**这个文件里有测试
  失败时**」。那个条件审查也复现不了。

**一个在那之后才发现的代价。** 后续审查找到了这个调用**能**造成 abort 的
一条真实路径:某个测试留下一个尚未派发、而且会抛 Python 异常的回调
(`QTimer.singleShot(0, ...)` 或队列连接的信号),teardown 的 `processEvents()`
把它派发出来,异常逃出槽,PyQt 自 5.5 起对此调 `qFatal()`。实测 2/2 复现。

**但那条路径的签名是「退出码 `0xC0000409`、不打印任何文本」,和本文记录的
`PyEval_SaveThread` 不是同一种失败** —— 所以本文这条的机制仍然没有定位。
下次崩的时候先记退出码,它直接分流这两种。

它说明的是:teardown 的 `processEvents()` **不是空操作,它同时是一个探测器**
—— 唯一会暴露「某个测试留下了会抛异常的排队回调」的东西。23 个文件一起删,
等于全仓关掉它。更好的修法是把排空事件挪到 function-scoped autouse fixture:
同样能探测,而且 abort 会落在制造它的那个测试里,pytest 的最后一行就点名凶手。
**删掉是把「很糟的诊断」换成「没有诊断」。** 记为待办。

**真正买到的东西不是消掉 abort。** 按 `CHANGELOG:4587` 的记载，这个 abort
会**把失败信息盖掉一半** —— 所以这次改动买到的是：以后失败的那一跑会告诉
你什么失败了。这比消掉 abort 值钱。

**不是生产 bug 的回声。** 一度担心测试里绕开它等于藏起一个真实缺陷。排除了：
`processEvents` 在 `tests/` 之外**全仓零处**，生产永远不会执行那个构件。
审查另外用生产形状（`WA_DeleteOnClose` + `destroyed` 接 Python 槽，放在真实
`app.exec()` 里开关窗 36 次）跑过，零 abort。

### 其余

- `--dry-run` 不再加锁（锁前置的副作用：它什么都不写，而它存在的意义正是
  在采集器运行时查看选择结果）
- `db/option_ticks.db` 删掉重来：验证用的 harness 隔离从未生效（它在自己
  进程里改默认路径，而采集器是子进程、`_launch_opt` 不传 `--db`），库里已经
  攒下 200 行周日的 `option_subscriptions`，正好是对账的 day-0 污染
- `doc/option_first_session.md` 改写：Windows 计划任务已取消，全部走
  scheduler；补了开盘前必须做的三件事和它没起来时的兜底命令

### 待办

`_launch_opt` 加 `--db`（需要新配置键，不在开盘前加表面）。

## v0.97.0 - 期权采集接进 scheduler，以及一个会打死 scheduler 的停止方式 (2026-11-22)

给期权一套**独立的时段配置和面板**，而不是挂在现有那四个股票时段上。
默认**关**，周一用 Windows 计划任务先跑一场有人盯着的，周二再切换。

### 为什么不能挂现有时段

逐分钟扫三天（周三 / 周六 / 周日），**「没有任何会话活跃」的分钟数都是 0**。
四个时段 20:00→04:00→09:30→16:00→20:00 首尾相接，而 `session_status` 里
没有任何 weekday 判断。`_kill_collector` 的触发条件「本时段结束**且**无其他
时段活跃」**永远不成立**。

挂上去的后果不是「夜盘空转」，是：**起来之后永不被停 → 永不重选合约。**
周一起的进程到周五还握着周一的合约集，而它选的近月（11-27）周五已经到期，
对账会报一堆「券商说有成交我们一张没采」的假警报。

独立窗口 09:15–16:25 之外是**真空档**，所以每晚真的停、第二天真的起、
**真的重选**。

### `CREATE_NEW_PROCESS_GROUP` 是硬前提，漏了会打死 scheduler

`_kill_opt` 用 `CTRL_BREAK_EVENT` 而不是 `terminate()`，因为 Windows 上
`terminate()` 是 `TerminateProcess` —— 不走 handler 也不走 `finally`，
采集器的退订、对账、prune、WAL checkpoint **全是死代码**。

但控制台控制事件是发给整个进程**组**的。漏掉 flag 的实测结果：

```
send_signal 不报错，目标子进程纹丝不动
发信号的那个进程自己退出码 3221225786 = 0xC000013A = STATUS_CONTROL_C_EXIT
```

在 scheduler 身上就是：**scheduler 自己被打死 → `_kill_with_me` 的 job
object 关闭 → 两个正股采集器一起陪葬，而期权采集器毫发无损。**

不需要 `AttachConsole`：scheduler 走 vbs 起的是隐藏但存在的控制台，
`proc.send_signal` 直接可用（可见控制台和隐藏控制台两种形态都实测过）。
端到端验证用真采集器跑通：`child rc=0`、父进程存活、`finally` 里三行全部
打印、`option_subscriptions` 落了 200 行。

保留了超时回退（`wait(10)` 之后 terminate → kill）：**挂死比跳过清理更糟**，
而且 16:50 的对账是独立进程，走不走清理都会跑。

### 对账留两份，cron 那份不依赖采集器

用户指出 cron 比「采集器退出时自己对账」更好：**采集器崩了、被杀了、压根
没启动，cron 照样跑** —— 而「崩了」恰恰是最需要对账的情形。把唯一的完整性
检查挂在「被检查对象优雅退出」这个前提上，等于在最需要它的时候它不在。

所以两个都留（`INSERT OR REPLACE` 幂等）。cron 那份两条约束：
**显式传 `--session`**（默认「今天 ET」在任务积压跨午夜时会给出
「NOT COMPARABLE」——一个看起来像结论的假结论），**不检查 `_opt_proc`**。

### 对账的合约集：一周内就会开始叫狼来了

`--reconcile-only` 原来取 `contracts_for(code)` —— **该标的曾经记录过的
全部合约，没有按 session 过滤**，而 `option_contracts` 按设计永不 prune。

第 7 天表里累积了七天各自的选择（到期日在滚，重叠不是 100%），对账会把
**今天根本没订阅的合约**拿去比：它们今天在券商那边有成交、`update_time`
是今天 → `feed_vol` 有值、`our_vol` = 0 → **全部落进 `caught_nothing`**。

而 `caught_nothing` 是唯一的掉订阅探测器。天天报几百个假阳性，就不会再有人
读它 —— 代价比它要找的那个 bug 更大。新增 `option_subscriptions(session, code)`，
订阅成功时写，对账只比当天真订阅过的。

### scheduler 侧的三个坑（审查指出，都已避开）

- **期权面板的控件不进 `self._row_widgets`** —— `_save_config` 遍历它并直接
  写 `self.cfg["sessions"][name][...]`，没有任何守卫，多一个键就是 KeyError，
  整个保存失败。
- **配置一律 `.get(key, DEFAULT)` 取** —— `_load_config` 的两个分支不对称，
  文件存在时只 setdefault 了四个键。
- **期权要自己的活跃判断** —— `_watchdog_collectors` 开头 `if not any_active:
  return`，而 `any_active` 算的是四个股票时段。用户把它们全关掉只留期权窗口的话，
  期权采集器就永远不会被看门狗照顾。

另外 `prestart_minutes` 是全局的，**故意不套用到期权窗口**：面板上写的开始
时间就该是真正的开始时间，不该随一个全局旋钮漂移。

### 又一个自己写出来的 bug，和它教的事

为了时段门控加的 `from datetime import ... time` **把 `time` 模块盖掉了**，
而 handler 里有 `time.time()` → `AttributeError` → 被 try/except 接住。

**我最初的诊断是错的**：以为「每批逐笔静默丢弃」。用真实推送对照跑过之后 ——
落库发生在抛异常**之前**，两个版本都是 4 行，**一条逐笔都没丢**。坏掉的是
`state["ticks"]` 永远 0、`last_tick_time` 永远 None、**`DATA RECEIVED`
永远不打印**。

这个差别不是措辞问题：runbook 第一条写的是「开盘一分钟没有 DATA RECEIVED →
推送没通 → 重起」，照那条处理会**去重启一个完全健康的采集器**，甚至得出
「200 路订阅根本不工作」的结论。runbook 已改成「先查库再下判断」。

**而且行数断言抓不到它**（4/4 两边一样）。原有 18 条测试没有一条进入
`_make_handler` —— 这正是它能发出去的原因。新增 6 条 handler 级测试，
断言的是**计数器**不是行数。

### 其余

- `--dry-run` 不再加锁（挪锁的副作用：它什么都不写，而它存在的意义正是
  在采集器运行时查看选择结果）
- `started` 统一成 ET，删掉遮蔽导入留下的未使用 `date`
- telemetry 的 greeks lag 标注**高估最多一个心跳**，且偏差落在活跃合约那端；
  无偏的数用 `option_greeks.ts - upd`（排除心跳行）在收盘后算，查询写进文档
- `doc/option_first_session.md`：周一的时间表、盯什么、收盘后记哪六个数、
  出事怎么办

### 测试

新增 27 条（handler 6 + 窗口 21），测试总数 2002。变异 10 个全抓到，
包括把去重键改回出厂 bug、把遮蔽 bug 原样还原、拿掉对账的跨日守卫。

### 已知未验

200 路期权 TICKER 的实时推送吞吐，周一才有。真·无控制台的父进程
（pythonw）下 CTRL_BREAK 走不走得通也没测到 —— scheduler 还走 vbs/bat
就无所谓，改了要重测。

## v0.96.0 - 期权逐笔采集器，以及三个会让整场数据作废的设计错误 (2026-11-22)

新子系统:`feeds/option_tick_store.py` + `analysis/option_tick_collector.py`。
为「期权版 CVD」准备原料 —— 每笔成交 `方向 × 张数 × 成交当时的 delta × 100`。
先只跟 SOXL。不动 `smc_v` / `svp_v`,不发 trade ID。

### 为什么必须采,不能查

`get_rt_ticker` 每个合约上限 1000 笔。QQQ 最活跃的 0DTE 合约,1000 笔只覆盖
**25 分钟**。期权逐笔事后补不回来 —— 要么盘中采,要么它不存在。

这也是它和现有期权工具的区别:GEX / wall / Zero Gamma 是**快照量**,一次
`get_market_snapshot` 就算得出来,不需要也不会入库。delta 流是**累积量**,
定义上就是开盘至今每一笔成交的和。

### 三个会让数据作废的错误,上线前改掉

审查在还没采任何数据的时候做的。三条都不可逆 —— 采坏了只能重来一天。

**去重键每天吃掉 8–15% 的笔。** 原键 `UNIQUE(code, ts, price, volume)` 会把
**拆单成交**当重复:一笔 42 张拆成 21+21,同毫秒同价格,只差 `sequence`。
实测三条真实 SOXL tape(2026-11-20):

```
          笔数丢失   张数丢失   净有向张数误差
C40000      7.9%       4.0%        +4.7%
C55000     15.0%       5.8%        +1.8%
P25000      9.7%       4.6%        -4.4%
```

**符号不固定,不会互相抵消,而且污染的正是指标要累加的那个量。** 我原来的
注释说「seq 不进键是为了重连重放时去重」—— 实测 `sequence` 每合约
1000/1000 唯一递增,两次独立拉取 200/200 完全一致,**进键之后重连照样去重**。
那条理由不成立。缺失时存 `-1` 而非 `NULL`:NULL 在 SQLite 唯一索引里从不
冲突,存 NULL 等于把去重整个关掉。

**选合约只拿到 delta 加权流量的 35–43%,而 200 额度空着 81%。** 原来只取最近
一个到期日、spot ±30%。按**流**的口径(成交量 × |delta|)重算 11-20 那天:

| 到期日 | 成交量占比 | **\|delta\|×成交量占比** |
|---|---|---|
| 当日到期 | 53.4% | **15.8%** |
| 次周五 | 25.7% | **47.5%** |
| 月期 | 11.5% | **22.1%** |

当日到期占一半的张数却只占 16% 的 delta 流量(极度虚值的彩票合约 delta 极小)。
改成**跨到期日**、±80% 预筛、按 `|delta|×OI` 排序填满 200 —— 覆盖率
**39% → 74%**。`|delta|×OI` 对实际 delta 加权流量的 Spearman 是 0.785,
纯 OI 只有 0.613。

注意**不能沿用 GEX 那条「远月是近月 7.3 倍」** —— 那是 OI/gamma 口径,不是流。

**希腊字母是零填充不是 NULL。** 11-27 链 326 个合约里 19 个 delta=gamma=iv=0
且 `upd` 卡在 09:30:00,其中三个当天有成交:`P70000` 成交 213 张、真实 delta
约 −0.97,券商报 0.0。原样存下来,指标会把真实成交乘以零而且完全静默。
现在写 `None` + `nogreeks` 标志位,「真的是 0」和「没有数据」是两种行。

### 完整性对账 —— 内建,不是事后补

**这是唯一能在还来得及的时候发现「漏采了」的办法。** 失效模式(订阅静默
停止、吞吐撞顶)不会让进程看起来有问题,它照常运行、照常写日志、就是不写数据。

收盘后拿券商的当日 `volume` 和库里 `sum(volume)` 逐合约对账,结果**写进
`option_coverage` 表**而不只是打日志 —— 某一天只采到 60%,事后用那天数据
算出来的指标必须能查到这件事。

过程里自己写出一个会报假数的版本:快照的 `volume` 是**上一场**的总量,而
我拿它去比今天的库存。周日跑出来「Friday 251,263 张 vs 0 张 = 覆盖率 0%」——
一个关于不存在的事情的惊悚数字,正是这个检查本身要防的那类错误。现在用
合约自己的 `update_time` 卡日期,对不上就报「无法比较」而不是报一个比例。

### 其余

- **时区写死 ET。** greeks 原来用 `datetime.now()`、ticks 用交易所时间,
  **这台机器恰好是 ET 所以侥幸对上** —— 换台机器两张表静默错开几小时,
  而且从数据里看不出来。
- **时段门控 09:20–16:20 ET。** 原来 7×24 跑,光 300 秒心跳每晚就写约
  41,000 行垃圾(约 9 MB),而且那些行的 `spot` 是过期的收盘价。
- **`on_recv_rsp` 包 try/except。** SDK 会吞掉里面抛的异常 —— 一个坏推送
  能让整场逐笔静默停摆。
- 默认值按实测改:`--pct 30→80`、`--greeks-secs 5→15`。docstring 里写的
  「ATM gamma 约 0.4」在这条链上实测是 **0.0305**,差 13 倍;5 秒的记账误差
  0.0025,而 delta 自身的噪声地板是 0.027(券商 delta 与用它自己报价重拟的
  BS delta 中位差 0.015,成交量加权 0.026)。
- 启动时也 prune 一次,不只在退出时 —— 进程被 kill 的话退出路径永远不跑。
  注意 `DELETE` 不会让文件变小,SQLite 复用空闲页。

### 设计决定(用户定的)

- **NEUTRAL 丢掉,只算能确定方向的** —— 和订单 delta 同口径,两个指标读数可比。
  代价是 6.5%–10.5% 的笔数。
- **按交易时段累计,20:00 ET 日界** —— 和项目现有 CVD 同一条线
  (`_trading_day_of_bucket`)。两个副图画在同一张 K 线下,必须在同一个 x
  上清零。期权只在 09:30–16:15 成交,整场落在一个窗口内,这条边界零代价。

### 开销(实测)

`ticks` 264 B/行、`greeks` 225 B/行(含索引)。按建议参数(15 秒 + 时段门控)
估 **7–14 MB/日**,60 天保留约 **0.8–1.9 GB**。相比 `ticks.db` 的 15.9 GB
是零头。另开文件而不是并入 `ticks.db`,是因为那个文件的写锁被正股采集器
整场占着。

### 测试

新增 18 条(`tests/feeds/test_option_tick_store.py` 10 条、
`tests/analysis/test_option_reconcile.py` 8 条),9 个变异全部被抓到,
包括把去重键改回出厂那个 bug、以及把对账的跨日守卫拿掉。

### 已知未验

**200 路期权 TICKER 的实时推送吞吐周日测不了**,尤其是和现有正股 tick /
order_book 采集器共用同一个 OpenD 时。这是最大的残余风险,靠对账兜底。
另:选合约规则是在同一天的流量上评的,真正的 T−1 选 / T 评还没做。

## v0.95.0 - 期权面板上四个会骗人的数字 (2026-11-22)

全部集中在期权 GEX 这条链路：CLI 的 `gex.py` 和 viewer 的 wall/Zero Gamma
叠加层。不动 `smc_v` / `svp_v`，不入库，不发 trade ID。

归为 minor 而不是 patch，是因为里面有新行为：`fetch_option_data` 的签名变了，
图上多了一条覆盖率横幅，以及一张半日收盘表。

### 取数掉了一半，屏幕照样写 updated

OpenD 对 `get_option_chain` 限流 **10 次 / 30 秒**。每个到期日失败只往
**stderr** 打一行然后 `continue`，而 viewer 里 stderr 不显示在任何地方。
实测让 QQQ 4 个到期日里被拒 2 个，真打爆限流复现：

```
            完整          2/4 覆盖率
净敞口      -96,936,113   -53,833,837     少了 44.5%
Zero Gamma  652.21        657.47
Call/Put    660 / 600     660 / 600       ← 第 1 道墙纹丝不动
```

**第 1 道墙两侧都不动**，所以几何通道报不了警 —— 坏掉的是幅度，而幅度在
viewer 上根本不显示。降级信号**必须携带「缺了多少」这个标量**，只能是文字。
`fetch_option_data` 现在返回 `(df, coverage)`，CLI 在数字之前打一行、图上加
一条横幅，viewer 状态栏和图上各一处。

顺带修掉一个相邻缺陷：`build_gex_stats` 过去拿**请求的**到期日列表做标题，
部分失败时标题会**主动声称**那两个缺的在求和里。现在传 `coverage["expiries_ok"]`。

横幅是单独一个 TextItem，进 `_option_wall_items`（否则永不清除）、
**不进 `_option_wall_labels`**（那些共享一个由最宽者决定的列宽，
横幅会把最左一列推出视野）。

### 取数失败后，旧的 wall 永远留在图上

`_on_option_fetch_error` 只 `_log` + 改一个 8pt 标签，**不清
`_option_wall_data`**，而 `_render` 每次刷新都无条件从那个 cache 重画。
OpenD 掉线、撞限流、标的没期权、勾了 0DTE 而今天不是到期日 —— 四条路都到这里。

改成有界的宽限期：连续失败超过 `_OPTION_STALE_POLLS = 2` 才清。按默认 15 秒
poll 约 30 秒，正好一个限流窗口，**一次手动刷新造成的偶发超限被吸收，
结构性超限如实清掉**。换代码时同样清 cache 并重置计数。

### 「sh」这个单位错 100 倍，而且就印在 %ADV 旁边

`γ·OI·100·S` 的单位是「spot 变动 **100%** 时要对冲的股数」。代码自己知道
（hedge 那行老实乘了 0.01），但头条数字没乘，而隔壁第 3/4 列印着
「% 20d Avg Vol」—— 任何人做那个除法都得到 100 倍的值。

```
-1.82M sh   →   -18.2K sh/1%
```

只改展示层，`df["gex"]` 和 `by_strike` 保持 100% 口径。改完 Net GEX 和页脚的
hedge 行**第一次可以互相印证**（-18.2K vs 48.3K，带符号和必然小于绝对值和）。
两个 tick formatter 最容易漏，它们恰恰是读者真正用来读幅度的东西。

### GEX 恰好为 0 的档位被画成 Wall

`nlargest`/`nsmallest` 不过滤零也没阈值。零 GEX 的档位排在后面、拿到低
alpha，**和一道真的弱 wall 长得完全一样** —— 而 alpha 已经被用来表达排名了，
没有剩下的视觉通道能说「这里我们看过，什么都没有」。

所以是过滤，不是「画得更淡」。`top_gex_walls` 现在返回**至多** n 道，不足就少画。

**诚实标注**：今天的真实数据上这条什么都没改掉（SOXL 非零档还剩 63 个、
QQQ 123 个，Walls 滑块最大 10）。能触发的是临期的薄链 —— 已到期的 SOXL
11-20 链只剩 7 个活 put 档位，Walls=10 时旧码会画 **3 道假 wall**。
**潜在缺陷，不是正在发生的。**

### Zero Gamma 用的是「今天」，不是交易所的钟

`_t_years` 数的是**整数本地日历日**。实测 `dZG/dT ≈ -$1.80 / 天`，所以这条线
**整个交易日冻住、本地午夜跳一次**，市场关着也照跳。

拿 moomoo 自己的 Gamma 敞口图做对照（同一条链、同一个到期日）：

```
                                    T        zero_gamma   vs moomoo
整数日历日（原状）                  5.000 d    40.80        -0.52
连续时间，16:00 收盘                4.800 d    41.14        -0.18
连续时间，13:00 收盘（真实）        4.675 d    41.38        +0.06
moomoo                                         41.32
```

**2026-11-27 是感恩节次日，美股与股票期权 13:00 ET 收盘。** 九个到期日里有
两个是半日（另一个是 12-24 平安夜），每次成为近月就错 0.22。加了一张
`_market_close_et` 表：感恩节次日 / 平安夜 / 7月3日。

剩下的 0.06 **没有继续追**。先前的怀疑是股息率（`gex.py` 写死 `q = 0`，而
SOXL 的 `trust_dividend_yield = 0.3`），但那个字段**单位未核实**，而这个项目
在单位上栽过（accinfo_query 默认按港币报，差 7.8 倍）。半日这个发现之后
不需要它了。

**过期链现在拒绝回答。** 原先的一小时地板会把它钳住，给出一个自信、
看起来合理的价位 —— 服务端确实会供应过期链（实测 distance = -2），
而 `zero_gamma()` 是公开函数、过滤闸在另一个函数里。地板保留给**快到期**的
合约（它对 zero_gamma 几乎无影响，15 分钟到 4 小时只跨 0.20，但对**量级**
是承重的：最后一小时数字约为平时 13 倍）。

### 标题上的日期是本机时钟，不是数据时间

周日生成的图，标题写「Data: 2026-11-22」，而里面全是周五的希腊字母。
`as_of` 改成 `max(update_time)`（`update_time` 为此进了 `needed` 列表），
列缺失时回退并在字符串里标 `(clock)`。现在读 `2026-11-20 16:14`。

**已知偏乐观约 6 分钟**：只有 6.3% 的 GEX 权重真带着那个最新戳
（按 OI 权重，5 分位是 09:30:00）。相对「错两天」仍是大幅净改善，
标注成「最新」而非「截至」留待下一轮。

### 顺带：热力图图例的阈值差 2 倍

图例印「band > $0.03」，而闸门判的是 `half_band > 0.03`，即 **band > $0.06**。
旁边的「needs Bins ≥ N」用的是对的 $0.06，**同一句话的两半互相矛盾**。
根因是同一个阈值用两种口径写了两遍；改成派生常量 `_WALL_FATE_MAX_BAND`，
Bins 工具提示里同样的错一并改掉。

### 顺带：`core/sdk_log.py` 的 docstring 说了句不成立的话

它声称「console handler 留着，所以 SDK 警告仍到 stdout」。实测 SDK 的
`warning()` 走 `warning2(ONLY_FILE, ...)`，**`ONLY_CONSOLE` 那一位这些便捷
方法从来不设**，console handler 接不到任何东西。那些日志是被**丢掉**的，
不是改道。改成如实写出这个取舍。

### 测试

新增 5 个文件、56 条。每条修复都做了变异测试 —— **把修复改坏，指定的那条
测试必须红**：S6 四个变异、S5 五个、S1 六个、时钟七个、阈值两个，全部抓到，
包括把代码还原成出厂那个 bug。

过程中写出三条**自己不会失败的测试**，都是变异测试抓到的，不是看出来的：

- `test_an_expired_contract_floors...` 断言 `zg is None or zg == zg` —— 恒真，
  把地板整个删掉照样全绿。
- 一条用「今天到期」做输入，**而跑的时候已是晚上 21 点，今天的 16:00 早过了**，
  对错取决于运行时辰。改成冻结时钟。
- 一条断言「相邻到期日间隔正好一天」，而它扫的 5 天里正好含 11-27 这个半日 ——
  它红得有道理。拆成两条。

GUI 侧的 10 条一律走 `w._render()` 这个真实入口而非私有画图方法，并在断言前
确认 `_ind("option_walls")` 是**出厂默认**：一个只在测试打开时才工作的
overlay，正是这里要防的那类失败。

过程中踩到三个 Qt 测试坑，已记入记忆：丢弃运行中的 QThread 会 abort 进程、
窗口开的 OpenD 线程让进程不退出、每条测试建一个 TradeViewerQt 会把全套
从 53.7 秒拖到 129.8 秒。

### 开销

每次 option poll 新增 **0.52–0.55 ms**，占整轮的 **0.04%–0.17%**。
量的过程里顺带发现 **QQQ 一次 poll 要 1.24 秒**（4 个到期日、1740 个合约），
默认 15 秒一轮 —— 那条后台线程 8% 占空比，且 5 个到期日时正好顶满限流。

## v0.94.1 - 修一个坏掉的箭头，代价是两个窗口排不下了 (2026-11-17 … 11-20)

一组互不相关的 patch 级改动：没有新行为，不动任何 `smc_v` / `svp_v` 标签。
其中一处是 **v0.93.2 自己留下的回归**，另有一条**保留策略**的改动，
它不改任何行为，但决定了以后还能不能问某一类问题。

### 修复：v0.93.2 的 padding 比需要的宽 28 px

v0.93.2 给 spin box 加 `padding-right` 把 lineEdit 从上箭头上推开，
那条记的代价是「**每个框宽 22 px**」。**这个数是错的，实际加的是 50。**
代码按**按钮的宽度**算 padding，而缺陷是**重叠**，两者不是一回事：

```
无 padding          edit 右沿 174   最左按钮 152   重叠 22 px
v0.93.2 实际加的    up.w + down.w + 2             = 50 px
扫描出的最小值      22 px 清掉，20 px 不行         → 每框白白多 28 px
```

28 px 乘以应用里每一个 spin box。热力图有一行坐了 6 个，那一行因此长了 168 px，
**于是两个窗口在 2560 的屏幕上排不下了** —— 这就是这次报的「边界互相遮挡、
又压不小」。修一个点不中的箭头，不值一个放不下的窗口。

改成**按实测重叠算**，并在加完之后**复测一次**：padding 会挪动 edit 矩形，
某些样式会让按钮跟着挪，残留的重叠就是原缺陷回来了。

### 热力图工具栏拆成三行

窗口的最小宽度 = **最宽的那一行**，所以往最长的行上加控件就是在抬整窗的地板。
`row2` 背了 5 个控件组，`row1` 背 10 个更小的。把 Imbalance 和 Aggressor
一起挪到新的 `row3` —— 挑这两个是因为**它们是仅有的两个自带 spin box 的组**，
从别处拆 row2 一样宽。

```
                  改前    改后
trade viewer      1337 →  1289      （padding 修正）
liq heatmap       1289 →  1124      （拆行；row1 1108 / row2 594 / row3 677）
合计              2626 →  2413      屏幕 2560 → 富余 147
```

### 修复：SDK 的日志文件把推送线程拖住 6.6 秒，K 线因此缺分钟

报的现象是**我们的图上有跳空，moomoo 同一时间没有**，而且过一会儿自己好了。

moomoo SDK 的 `FTLog` 是**进程内单例，日志路径写死**，所以
ob_collector / tick_collector / scheduler / signal_scanner 四个进程
各自挂一个 `TimedRotatingFileHandler` 到**同一个文件**上。跨日轮转时
每个都去改名，Windows 上别人还开着 →

```
PermissionError: [WinError 32] 另一个程序正在使用此文件
```

logging 默认把这个 traceback **打出来**，而它打在 SDK 的 `callback_executor`
线程上 —— **所有推送都跑在这一条线程上**。实测
`Push callback use too much time: 6.632s`。这 6.6 秒里 K 线推送被丢掉，
viewer 的 bar 序列就缺了几分钟；**蜡烛是按下标画的、不是按时间画的**，
缺一分钟就渲染成一个**假的跳空**。下一次全量 fetch 把分钟补回来，图就自己好了。

`core/sdk_log.py` 的 `quiet_sdk_file_log()`：摘掉 `FTLog().fileHandler`，
但**保留这个属性**（否则 `FTLog()` 会再建一个），`file_logger` 调到 CRITICAL，
并设 `logging.raiseExceptions = False`。四个入口都接上了。

### 修复：CVD 副图的场外数字停在太下方

场外 CVD 的数字停在场内那个的正下方很远，不缩小根本看不到。改成**停在场内数字右边**，
横向偏移 = 场内标签的**实际渲染宽度** + 8 px，再用 `viewPixelSize()` 换成视图坐标。

**过程里我说错两次，记一笔**：(1) 说「按视图范围的比例给偏移会随缩放漂」——
不对，它本来就是**像素不变**的；(2) 说「11% 的范围盖不住 `+123.45M`」——
也不对，157 px 对 96 px，够。**横向间距从来不是这个 bug，只有 Y 是。**
代码注释和测试 docstring 都按这个改了。

### 一条不改代码的现场记录

同一晚 ob_collector 反复 `Subscribe failed: 拉取美股夜盘状态失败` 并崩溃重连。
**不是我们的代码，也不是行情权限**：OpenD 已经连开两天，它自己上游的会话过期了。
重启 scheduler **没用**，重启 OpenD 才好。下次先看 OpenD 开了多久。

### 修复：墙上没有 pulled / eaten，而它不说为什么

报的是「QQQ 的热力图 wall 上看不到 pull / eaten」。

`_wall_fate()` 在半带宽超过 `_WALL_FATE_MAX_HALF`（3 美分）时拒绝输出。
而热力图的价格窗口**至少是 mid 的 ±1%**，所以**带宽正比于标的价格**：

```
 标的价    默认 100 格、近触点宽 ~$1 时的 half    过闸?
    45                 0.010                      是
   130                 0.019                      是
   250                 0.030                      临界   ← 天花板
   615                 0.067                      否     ← QQQ
```

用 `sys.settrace` 确认了是**第一道**闸触发的，不是别的原因（Aggressor 开着、
tick 已加载、墙确实缩水了）。

**没有放宽这道闸，而且不应该放宽。** 它不是一个可调的阈值，是一道有效性门槛：
bin 把带内所有价位聚合在一起，匹配用的成交也是带内的，带一宽就会把邻居的量
算到这堵墙头上。实测（QQQ，一个交易日）：

| | QQQ @100 格 | SOXL @100 格 |
|---|---|---|
| 一个标注 bin 里的价位数 | 中位 **11** | 中位 3 |
| 最大单档占该 bin 挂单量 | **22%** | 53% |
| 带内匹配成交算到邻居头上的 | **85%** | 56% |

同标的把格数提到 500，QQQ 复现 SOXL@100 几乎分毫不差（3 档、51%、56%）——
**差异来自带宽，不来自标的**。放宽闸门不会让归因变对，只会把它发表出来。

**真正改的是那条静默。** 用户唯一能得到的信息是「QQQ 上没有」，
而闸门和常数**都不在屏幕上**；带宽在，就在图例里。所以解释挂在它旁边：

```
$0.134/band   no pulled/eaten: band > $0.03 — needs Bins ≥ 240
```

数字向上取到 spin 自己的步长（**设不进去的值不叫建议**），
超出 spin 上限时说 `too wide at any Bins` —— 盘口铺开超过价格 2% 时
窗口会超出上限，这是真实情形不是防御分支。

**过程里自己写出一个 bug，渲染时抓到的**：helper 读 `_price_max - _price_min`，
闸门读 `_bin_size`，而 `setValue()` 会触发 `_reset_grid()`，两者清零时机不同 ——
一个需要 240 格的窗口被报成「任何设置都不行」。改成 `width = bin_size × bins`，
**建议和被判断的量从此是同一个数**。

测试当时**也是靠巧合过的**：fixture 的 spin 恰好已是 100，`setValue(100)` 不发信号。
现在顺序钉死并写明理由，另加一条不变性测试（同一窗口，100 格和 200 格必须给同一个答案）。

### 测试：两处**过度宣称**

`tests/analysis/test_liq_hm_wall_fate.py` 自称钉住了可达性，其实没有：

| 原文 | 实测 |
|---|---|
| `_half()`：*"the narrowest band on offer"* | **两个方向都不对** —— QQQ 高估 1.9×、SOXL 低估 1.3×。它既不是下界也不是上界，是两个区间的交界点 |
| 类 docstring：*"pin the arithmetic rather than the constant"* | 没有。四个写死的 mid 钉的是「常数别再调小」 |

parametrize 最高只到 $130，而 QQQ 是它的 4.7 倍 —— 所以「功能发出去却不可能出现」
第二次发生时，**一条测试都没抓到**。注释里自承第一次是 1 美分版本。

`_half_band(mid, near_width, n_price)` 照搬 `_rebuild_grid` 的真实算术，
并用**一个真从屏幕上读到的数**钉住：QQQ 2026-11-20、mid 615.6、近触点宽 1.09
→ `$0.134/band`，与图例逐字一致。价格天花板从四个魔数里拿出来写成事实：**$250**。

类 docstring 里加了警告：**不要靠调大 `_WALL_FATE_MAX_HALF` 来修这里的失败。**

六个变异全部被**指定的那一条**测试抓到（删提示 / 条件写反 / 建议向下取整 /
建议多加一步 / 报超上限的值 / band 公式退回旧捷径）。

### 数据保留：QQQ 的 order book 从一个 session 提到五个

`_RETENTION_HOURS_OVERRIDE` 原本只有 SOXL 有 61.5h 豁免，其余一律 6.5h。
QQQ 因此**只剩当天一个 session**，上面那张污染表只能在一天上做，没法跨期复核。

```
             上限行数      = 小时    ≈ 磁盘
US.SOXL     1,372,680      61.5h     2.87 GB
US.QQQ      1,372,680      61.5h     2.87 GB   ← 新增（原 145,080 / 6.5h）
其余标的      145,080        6.5h     0.30 GB
```

**这条不能事后补。** order book 是这里唯一只向前累积的表，裁掉的 session
取不回来 —— 问完再提保留买不到任何东西，因为想要的那些天已经没了。
这张表上任何需要超过一个 session 的问题，**必须提前预判，否则根本问不了**。
提的那天 QQQ 09:47–10:22 已经永久丢失。

磁盘：两个标的活行约 5.7 GB；文件当时 5.57 GB 而活行只有 3.18 GB，
**SQLite 不 VACUUM 不还页**，所以多半复用空闲页而不是真长。第三个标的就没有这个缓冲了。

### 测试

| 文件 | 条数 | 钉住什么 |
|------|------|---------|
| `tests/core/test_sdk_log.py` | 5 | 第一条**先复现** WinError 32：两个 handler 压同一个老文件 |
| `tests/analysis/test_cvd_offex_label.py` | 9 | 标签的落点，以及 offscreen 不传播 resize 这个平台限制 |
| `tests/analysis/test_window_tiling.py` | 2 | **两个窗口之和必须放得下** —— 单窗口的测试看不见，这是一对窗口的性质 |
| `tests/analysis/test_liq_hm_wall_fate.py` | +11 | 提示的内容，以及**它报的 Bins 必须真的管用** |

拼窗那两条只在原生平台跑：offscreen 没有字体目录，Qt 回退到宽约 30% 的字面，
那里的每个像素数都是错的，所以**明确 skip 而不是假装通过**。

wall-fate 那 11 条里最吃重的不是「有没有提示」，而是
**照它说的 Bins 设过去，闸门必须真的过** —— 不管用的建议比沉默更坏，
因为它多花用户一个来回才发现。配套还钉了「少一个步长必须不够」，
否则它会悄悄多要分辨率。

全量 **1907 通过，8 skip**。

**`qt_widgets.py` 和 `liq_hm_window.py` 的改动都要重启 Qt 窗口才生效；
`order_book_collector.py` 的保留改动要重启 ob_collector（已重启并验证）。**

## v0.94.0 - 日内研究三件套，以及四条会改变读数的方法事实 (2026-11-16)

三个预注册的日内研究工具，外加一个共享的面板层。**本条只记代码与方法/数据事实；
三轮的策略结论都在各自的 `backtest/results/*/REVIEW.md`，按各 PLAN 的纪律不进本文件。**

### 新增

| 落点 | 做什么 |
|------|--------|
| `strategy/intraday_bias/` | 日×小时面板、session 标注、四条审计、α 分解、符号翻转零分布、Roll、收缩 |
| `strategy/intraday_momentum/` | Gao et al. 的 `L = U + (1−p)·D` 分解、信号置换零分布、逐年刀切 |
| `strategy/initial_balance/` | 开盘区间、滚动分位分类、两条腿与对照、max-of-k 临界值 |
| `backtest/{intraday_bias,intraday_momentum,initial_balance}.py` | 各自的循环、判定、报告 |
| `tests/strategy/test_intraday_bias_panel.py` | 11 条，钉住下面那个 bar-END 性质 |

面板层按**块长参数化**（`prepare/build_panel/reconcile` 接受 `block_min`，
跨度断言 = 块长 + 10 分钟，`min_bars()` 随块长），60 分钟与 30 分钟三个研究共用一套。
全部是分析工具：不入库、不发 trade ID、不动 `smc_v` / `svp_v` 标签。

### 修复：bar-END，本项目第三次

`assign_session()` 用**原始**戳判断要不要滚到下一个交易日（`hour >= 20`），
而小时块用**减一分钟后**的戳。两把尺子只在 `20:00` 这一个戳上不一致：

```
戳 2019-01-02 20:00:00 → 块小时 19，但 session 被判给 2019-01-03
后果：session D+1 的 h19 = {D 的 19:59 那根} + {D+1 的 19:01–19:59}
     一个 24 小时收益顶着「一小时」的标签
     h19 均值 +7.78 bps（错） vs +0.26 bps（对），差 30 倍
```

修法：滚日判断与块切分**用同一把尺子**。并加了一条断言 ——
**每个块的墙钟跨度必须 ≤ 块长 + 10 分钟**。
这条断言一秒钟抓到上面这个，**而且立刻又抓到第二个**：节假日长周末下
「下一个交易日」会把周四夜和周日夜同时并进周一的同一格，跨度 5819 分钟。
隔夜归属改成「下一个**自然日**的 session，该日不开市就丢弃」——
99.17% 的隔夜 bar 两种规则结果相同，剩下 0.83% 本来就不是任何 session 的隔夜腿。

CHANGELOG v0.92.0 是同一个坑的第一次（前瞻泄漏），这轮研究自己的小时覆盖表是第二次。

### 修复：一个**不会失败**的对账函数

初版 `reconcile()` 比较的 buy-and-hold 是**从面板自己算出来的**，纯代数恒等式。
三个破坏测试全部通过且总数一字不差：

```
随机删掉 500 个块     → 通过    把所有 h11 复制一份 → 通过
session 标签整体错位  → 通过
```

**一个不会失败的检查比没有检查更坏，因为它会被引用。** 重写成四条各自能失败的检查
（bar 账目 / session 标签自洽 / 时钟序 / 与**原始 bar** 的外部比对），
同样三个变异现在全部被抓。修好后 QQQ 的 buy-and-hold 是 **+372.7%**，
与 `doc/orb_research.md` 一致；初版输出的 +382.2% 是上面那个 bar-END bug 的产物。

### 四条方法/数据事实（会改变别处的读数）

**1. `db/order_book.db` 的 `ts` 是 ET 墙钟，不是 UTC。** 和 `time_key` 同一把尺子。
用 QQQ 盘口中价对 1 分钟 K 线做偏移扫描：

```
+0 分钟 → 中位 |差| 2.342 bps
+1 分钟 → 0.452 bps   ← 唯一对上的（bar-END 导致的 1 分钟）
+2 分钟 → 2.564 bps
```

**按 UTC 切会把盘后价差当成盘中价差读，而且数字看着很像回事。**

**2. Roll(1984) 在本项目数据上高估得很厉害 —— 只能当上界，不能当价差数值引用。**

```
                15:30–16:00 实测盘口（2026-11-16）      Roll
QQQ    中位 0.303 bps = 2 个 tick（$661.41）            2.42  ← 高估 8.0 倍
SOXL   中位 2.046 bps = 1 个 tick（$48.91）             3.11  ← 高估 1.5 倍
```

原因是它把均值回复读成了价差。**这件事本可以决定成败**：QQQ 日内动量那条腿的
80% 功效幅度是 2.93 bps，用 Roll 的 2.42 成本占掉 83%、几乎自动出局，
用实测的 0.30 只占 10%。`strategy/intraday_bias/PLAN.md` §13.3 的待办可以关掉。

**3. 格子高度重叠**买不到多少多重比较折扣。实测 27 格（开盘区间的三个旋钮）：

```
格间平均两两相关  +0.787      （小时研究的 24 个小时只有 +0.01）
实测 max-t 95 分位 2.641
Bonferroni-27 上界 2.782      → 折扣只占缺口的 12.4%
```

**这推翻了「重叠格子可以不校正」这个在 ORB 那轮被默许过的直觉。**
能省临界值的只有**跑前锁旋钮**（2.641 → 1.980），不是指望折扣。

**4. 开盘区间的机械恒等式。** 出场同为收盘价时：

```
突破腿  log(C/E)  = log(C/O10) − dist_up     QQQ 窄 20.1 / 宽 31.3 bps
回归腿  log(C/Lo) = log(C/O10) + dist_dn     QQQ 窄 18.4 / 宽 37.0 bps
```

**突破腿天生落后、回归腿天生领先，两条腿的起跑线差 38–68 bps。
任何「突破 vs 回踩/回归」的对比，不做对照调整就是在比这两个常数。**
而且成本的保守方向因此是**反的**：规则有约 30% 的类内日不在市、对照天天在市，
所以 `dA/d成本 = +(1 − 触发率)`（实测 +0.313），**提高成本假设会让差值变好看**。

全量测试通过。需重启 viewer 才会用到新的 `qt_widgets` 行为（本条未改 viewer）。

## v0.93.2 - 所有工具栏里 spin box 的上箭头都点不中 (2026-11-16)

下箭头正常，上箭头看着在、按不动。四个窗口都是。

### 根因：lineEdit 盖住了上箭头

QSpinBox 内部的 QLineEdit 是个**真实子控件**，画在按钮上面。带样式表时
QStyleSheetStyle 给它的矩形**侵入上箭头 24 像素里的 21 个**，鼠标事件先被它吃掉；
下箭头在 lineEdit 右边界之外，所以照常工作——正是报告的症状。

```
            lineEdit 跨度   UP 按钮      重叠
修复前      x=5..50         x=30..53     21/24 px   ← 只剩 3px 可点
修复后      x=5..26         x=52..75     0
无样式表    x=2..23         x=24..47     0（本来就没问题）
```

**早就存在的问题，不是 v0.93.1 那次改动带来的**——把那次新加的 checkbox 规则删掉
再测，几何完全一致。而且 `qt_widgets.py` 的 docstring 里**早就记着这个几何**
（"hands back a rect that runs 21 px into the up button"），当时拿它修**宽度**，
没意识到同一个偏差会让上箭头失效。

### 修法

修在 `fit_spin` 里，所以 viewer / DOM / 热力图 / multi-VP **一次全修好**——
这正是 `analysis/qt_widgets.py` 存在的理由。检测到重叠时给控件加 `padding-right`，
**宽度从实测的按钮尺寸算出来，不是写死常数**，换个样式会得到不同的数或者根本不加。
代价是每个框宽 22 px。

**试过并否掉的两条**（都渲染出来看了，不是推的）：

- 给 `::up-button` / `::down-button` 写样式能让框**窄 29 px**，但 **Qt 会停止绘制
  箭头**，变成两个空方块——和 v0.93.1 那个 checkbox 陷阱同源。
- 改用 CSS 边框画三角，在 Qt 里渲染成两条**横杠**不是三角。Qt 自带的
  `arrow-up-16.png` 存在但是黑色的，深色栏上看不见，而样式表没法给图片染色。

### 测试

`tests/analysis/test_spin_fit.py` 新增 5 条，钉的性质是
**「样式画按钮的地方」和「点击真正落到的地方」不是一回事**——原有的测试只检查了前者。

变异验证（拿掉 padding 修复）：

```
offscreen / Fusion         → 存活   该缺陷在 Fusion 上不存在
QT_QPA_PLATFORM=windows    → 抓到   viewer 和 dom 两个窗口
```

与文件开头原有的平台警告一致，同样的话写进了新测试的 docstring。

**第一版测试写错了，记一笔**：读的是**活的 lineEdit 几何**，而没显示过的窗口里那个
还是默认值（90 px 的框里读出 x=622）。改成读**样式算出的 edit 矩形**——那才是 Qt
将来会赋给 lineEdit 的那个，而且在窗口布局之前就有定义。

需重启 viewer 生效。全量 1871 通过。

## v0.93.1 - 关着的选项在工具栏上看不见 (2026-11-15)

Windows 11 原生样式画的未选中复选框，边框亮度和工具栏背景几乎一样，于是
「关着的选项」读起来就是一块空白——整条栏看上去只剩勾上的那些。

### 修法上有个坑，先撞了一次

给 `::indicator` 写**无状态**的样式会让 Qt 接管这个子控件在**所有状态**下的绘制，
**选中态的原生对勾随之消失**，变成一个纯蓝方块。这一条是渲染出来看到的，不是推的。

所以规则**只写 `:unchecked`**，选中态完全交还原生样式：

```
QCheckBox::indicator:unchecked, QRadioButton::indicator:unchecked {
    width: 13px; height: 13px; border: 1px solid #7d9aa8; background: #1a1a2e;
}
QCheckBox::indicator:unchecked    { border-radius: 3px; }
QRadioButton::indicator:unchecked { border-radius: 7px; }
...:hover    { border-color: #e0e0e0; }
...:disabled { border-color: #263238; }
```

新常量 `_GREY_HI = "#7d9aa8"`，比 `_GREY` 亮一档，专给「关着的控件」描边。

**`disabled` 那条是必须的**：`:unchecked` 会连 `:unchecked:disabled` 一起命中，
不单独压暗的话，**禁用的控件会看起来是可用的**——那比暗更糟。

**单选钮一起修**（Range 那排 1D/2D/3D/1W 是同一个毛病）。

### 验证方式

**Qt 对无效 QSS 是静默忽略的**：选择器写错不报错、不警告，只是什么都不变。
所以「我改了样式表」不构成「它生效了」的证据。验证是把**文件里实际的那段文本**
抽出来（不是另抄一份）、用模块自己的颜色常量格式化、在真实的 `windows11` 样式下
离屏渲染成图再看——`widget.grab()` 不需要显示窗口，所以不会往桌面上弹东西。

### 范围

`analysis/trade_viewer_qt.py`（主工具栏）与 `analysis/dom_window.py`（同一行样式、
同一个毛病，是从那条工具栏打开的窗口）。`liq_hm_window` / `multi_vp_window` /
`replay_trainer` 没有自己的样式表，未改。

**需重启 viewer 生效**（样式表在 `__init__` 里应用）。全量 1866 通过。

## v0.93.0 - 开盘区间突破:三套规则、两个标的、两个方法陷阱 (2026-11-15)

`backtest/orb.py` 与 `backtest/orb_zarattini.py` 入库,研究笔记在 `doc/orb_research.md`。
两者都**不入库、不发 trade ID、不动 `smc_v` / `svp_v` 标签**,与 `open_bias.py` 同级,
是分析工具不是回测路径。

完整预注册与表格在 `backtest/results/` 的三个目录下(在 `.gitignore` 内,不进 git):
`20261115_orb_soxl_5min/`、`20261115_orb_qqq_5min/`、`20261115_zarattini_qqq/`,
每个目录各有 `PREREG.md`(**跑任何 PnL 之前落盘**)与 `REVIEW.md`。

### 测了什么

| 族 | 来源 | 主配置 | 每笔净 R(含价差) | 判定 |
|---|---|---|---|---|
| ORB 1:1 (5min) | 视频简介的二手 AI 摘要 | 5min / 14:00 | −0.0059 | PF ≥ 1.2 被排除 |
| ORB 1:1 (30min) | 原始字幕 | 30min / 15:00 | +0.0527 | 正但低于可操作门槛,B′ 跨零 |
| Zarattini ORB | SSRN 4416622 论文原文 | Table 1 原样 | +0.0912 | 毛收益复现,但不是方向信号 |

SOXL 466 个交易日、QQQ 1,965 个交易日(2019-01 起,新拉 236 万根 1m)。

### 结论

**不要实盘这三套中的任何一套。**

- **1:1 版本在 SOXL 上几何就不成立**:30 分钟区间下 74% 的交易在 14:00 前止损和目标
  一条都碰不到,所谓 1:1 是时间出场穿了止损的外衣。12 格全负,**PF ≥ 1.2 被排除**。
- **QQQ 上几何成立**(85% 真正结算),所以「标的不合适」这条退路关掉了 ——
  13 格无一通过,最大点估计 +0.054,远低于 +0.09 的可操作门槛。
- **论文版本的毛收益复现得好**(胜率 24.1% vs 24%、多空 50.4% vs 51%、上限咬住
  53.5% vs 60%,A = +0.1087 [+0.0034, +0.2155],区间含论文的 +0.13),
  **但它不是方向信号**:同尺对照下「第一根 K 的符号」只值 +0.0600 [−0.0110, +0.1294],
  剔除平局后挑中率 52.7%(se 1.5pp)。
- **规则整体下界刚过零,而其两个组成部分(方向 +0.0600、收益形状 +0.0395)各自跨零。**
  本样本能说「这个组合赚了钱」,**不能归因到其中任何一个**。

**「等突破」这个动作本身,在两个标的上各被一个独立构造测成零**
(SOXL B′ = −0.0365 跨零;QQQ B′ = +0.0089 跨零)。

QQQ 八年 +38%,同期**买入持有 +374%**。

### 两个方法陷阱,都是同一个结构,本项目各栽一次

**对照腿的分母可以趋近于零。**

- SOXL 轮:对照固定 09:40 入场、止损仍放区间低点 → R 最小 0.010% 的价格,
  `cost_R` 达 25 个 R,仓位要 4863% 权益。决定性统计量 B **正比于填进去的手续费常数**
  (1/3/5 分 → +0.055/+0.163/+0.271,外推零成本 ≈ 0),**作废**。
- Zarattini 轮:随机方向对照沿用论文的非对称止损 → 逆势腿 R 窄 4.0 倍、44% 低于 0.05%
  价格、被扫损 91%、`cost_R` 5.2%。混淆版 `规则−对照 = +0.1732` 显著、挑中率 80.6%;
  **同尺修复后 +0.0600 跨零、52.7%**。

第二个缺陷**可以从规则定义直接推出,与数据无关**(入场价 ≈ 第一根 K 的收盘,
顺势做止损在远端、逆势做在近端)。**一个能从定义推导出来的缺陷,
其修正与结果的先后顺序不构成问题。**

**由此一条通用教训:**

> 对照必须用**「什么被保持相等」**来指定,不能用**「共享哪个计算过程」**来指定。
> 共享过程在两腿不对称时会**放大**差异,而不是消除差异。

**还有一条:筛选标准可能把钱筛掉。** 第一轮按「几何可达性(超时最少)」选 5 分钟为主配置,
而本样本的正期望来自吃漂移、**漂移全在超时桶里** —— 这个标准恰好把钱所在的桶筛掉,
L=5 成了 15 格曲面里唯一一块死区(+0.003 vs 其余 +0.037~+0.060)。

### 数据

**「每日 390 根」这条断言挡不住半日市。** 拉取用了 `extended_time=True, session="ALL"`,
提前收市日 13:00 之后的 180 根是**盘后**而非 RTH,所以所有日子都是 390 根
(2019-12-24 那 180 根里 118 根零成交)。改按**下午/上午成交量比值 < 0.20** 剔除;
阈值不是调出来的 —— 第 14 低 0.186、第 15 低 0.378,中间无一日。QQQ 1979→1965,
SOXL 469→466(SOXL 重跑后结论不变)。

**`feeds/fetcher.py:150-157` 有一个未修的分页 bug**:续页调用不传 `start`/`end`,
一个 3 天窗口的请求会一路拉到标的全历史(实测一个 3 天请求拉了 14.4 万根)。
**有数据完整性含义**(缓存可能混入请求区间之外的 K 线),不只是 API 额度。本次未修。

### 方法上留作样板的

三轮全部**预注册在跑之前落盘**,通过标准、切片、分组、成本口径事先指定;
Zarattini 那轮**没有任何扫描**。全部结论经 analyzer 独立复算。
抛硬币对照用**解析期望**而非模拟(`coin = (顺势 + 逆势)/2` 是恒等式),
省掉一小时运算和一份带噪声的估计。

## v0.92.1 - 开机自启留下一个黑窗口，关掉它 scheduler 就没了 (2026-11-15)

v0.90.0 把 `start_stack.py` 挂到登录上之后，重启确实不用人记得了，但留下一个
黑色终端窗口赖在桌面上；关掉它，scheduler 跟着一起没。从桌面快捷方式起就没有
这个问题 —— 那条路径走的是 `launch_scheduler.vbs`，窗口样式 0。

### 一个原因，两个症状

`subprocess.Popen` 在 Windows 上默认让子进程**继承父进程的控制台**。这一次继承
同时产生两件事：

- 只要还有进程挂在那个控制台上，窗口就关不掉 —— 所以计划任务跑完了窗口还在；
- 关掉那个窗口会给**所有挂在上面的进程**发 CTRL_CLOSE_EVENT —— 所以 scheduler
  死了。

OpenD 活下来不是因为做对了什么，是因为它是 GUI 子系统程序，根本不往控制台上挂。
今天 12:53 自启日志写着 `scheduler up (pid 18800)`，而现在跑着的是 pid 3276 ——
从快捷方式重新起的那个。两个症状在这台机器上都复现了：

| | 窗口在启动器退出后还在 | 关掉窗口后子进程还活着 |
|---|---|---|
| 继承（改之前） | 是 | 否 |
| `CREATE_NO_WINDOW`（改之后） | 否 | 是 |

### 第一版修法是错的，差点就提交了

先用的是 `DETACHED_PROCESS`——教科书答案，也确实让子进程脱离了父控制台。
但在这台机器上实测：**控制台子系统的子进程会因此拿到一个自己的控制台**，而且
父控制台可见时它也可见。第一次测出 `visible=False` 是因为测试里的父窗口是隐藏
的 —— 换成可见的父窗口再测，`child hwnd=197592 visible=True`。那等于把一个黑
窗口换成另一个黑窗口，而且新那个活得和 scheduler 一样久。

`CREATE_NO_WINDOW` 在同样的可见父窗口下量出 `child hwnd=0`：根本没有控制台窗口。
这条弯路钉在 `test_detached_process_is_not_what_gets_used` 里 —— 它是唯一一条
「换回去会让症状看起来像修好了」的改法。

### 另外

脱离控制台的子进程没地方写 stdout。scheduler 自己的日志照旧在
`logs/analysis/scheduler.log`，但**起不来时的 traceback 不走那条路**，所以
新开 `logs/analysis/scheduler_stdout.log` 接着。日志路径写不进去时只打一行、
照常启动 —— 起东西是正事，日志是方便。

### 验收

`tests/scripts/test_start_stack.py` 从 15 条到 23 条。变异 5/5 全抓到：
拿掉 flags、继承 stdout/stderr、不关文件句柄、把输出扔 DEVNULL、换回
`DETACHED_PROCESS`。全量 1866 通过。

计划任务**不用重新注册** —— 它跑的就是仓库里这个脚本，下次登录自动生效。

## v0.92.0 - K 线和订单流错开了一分钟，而那一分钟在前瞻窗口里面 (2026-11-14)

`feeds/delta_bars.py:69` 按 `tick时间.floor("min")` 建索引 —— 那是**分钟的开始**。
moomoo kline 的 `time_key` 是**分钟的结束**。仓库里有 14 处把两者 join 起来，
**12 处漏了移位**：于是戳在 10:01 的那根 K（覆盖 10:00–10:01）配上的是
10:01–10:02 的订单流。

**这不是噪声，是直接的前视。** 下一分钟就在 30 根前瞻窗口里面，所以
「`dr1 ≥ 0.4` 就做多」实际读的是「下一分钟会是强买」。

### 怎么发现的

不是从代码看出来的。研究一个无关的问题（把一套鲸鱼单方法搬到 SOXL）时，
顺手复现仓库现成的 delta 指标，发现自己算的和 `drill_gen` 给的对不上。
追下去才看到两个源对「一分钟」的戳法不一致。

### 三条独立证据

```
① K 线成交量 vs 逐笔桶成交量（74,607 分钟）
     delta_bars[T]        相关 0.7055   ← 旧 join
     delta_bars[T-1min]   相关 0.8975   ← 真正该配的
     delta_bars[T-2min]   相关 0.7186

② 不用成交量的旁证：dr 与「同一根自己的涨跌」
     lag 0（旧 join）  +0.1335
     lag 1（新对齐）   +0.3164   ← 最高
     lag 2            +0.0097

③ 泄漏直接可见：Spearman(dr1, 下一根涨跌) 修前 +0.1720，修后 +0.0036
```

两个不同构造的统计量在同一个移位上取到最大值。

### 接口修了，不只是补那 12 处

```python
feeds.delta_bars.load_bar_end(code, start, end)        # 替代 load()
feeds.delta_bars.load_cached_bar_end(code, start, end) # 替代 load_cached()
```

返回已经移到 K 线戳上的 frame。**14 处全部改走这两个函数，没有第二条写法了。**

改之前是 12 错 / 2 对 —— 而对的那两处（`analysis/outputs/_gen_1m.py`、
`_gen_5m.py`）写着注释 `# bar start -> bar end`。**正确的约定一直是知道的，
只是没有传播到 `backtest/` 和 `strategy/`。** 更能说明问题的是
`backtest/book_ofi_rule.py`：它第 77 行把 `delta_bars` 直接 join 了，而同一个
文件第 114–116 行写着「盘口桶按分钟开始、`time_key` 是结束，直接 join 会让每根
K 配错分钟」—— **正确的理解就在同一个文件里，离那个 bug 四十行。**

所以这被当成**接口问题**处理，不是粗心。

`strategy/drill_gen.load_range()` 的修法是把 flow 索引前移，**不动 `k["t"]`**：
`build_day` 的 RTH 窗口（`hh > 9.5 & hh <= 16.0`）和 `bubbles()`
（`tk.ts <= t_end`）都是按 bar 结束写的，把 kline 往回移会连带错开 session
边界 —— 换一个更难发现的 bug。

### 测试

`TestLoadBarEnd`（4 条）、`TestTheFlowBelongsToTheBarItIsOn`（3 条）、
`load_cached_bar_end`（2 条）。钉的是性质不是偏移量：每根 K 带自己那一分钟的
流量；自己那分钟没有流量行时给 0 **而不是拿邻居的**；frame 保持 bar-END 戳；
不改调用方的 frame（缓存是共享的）。

**变异测试 4/4 全抓到**（删掉移位 / 移反方向 / 不向前多要一分钟 / 就地改 frame）。
全量 **1847 → 1856**。

### 撤回了什么

**修复之前的 55 条 drill 测试全部通过，1847 条全量也全部通过。** 这个 bug 活了
下来不是因为没测，是因为**没有一条测试在问这件事** —— 失败的样子是一个完整的
frame，只是答得太早。

口径锁死之后重测（同一批题、同一个 `lab`，只换 dr 从哪一分钟读）：

| | 旧 join | 修正后 |
|---|---|---|
| drill `dr1≥0` 命中率优势 CONFIRM=0 | +16.7pp | **−5.8pp** |
| 同上 CONFIRM=1 | +13.4pp | **+0.2pp** |
| 附录 B：无条件（按 dr1 定方向） | +0.181 R | **−0.044 R** |
| 附录 B：`\|dr1\| ≥ 0.4` | +0.309 R | **−0.054 R** |
| 附录 B：高流量 `\|x\| ≥ G` | +0.419 R | **−0.056 R** |
| `serial_sim.py` 每笔 | +0.258 R | **−0.085 R**（最大回撤 21.1 R → 262.2 R） |
| `approach_split.py` 真被拒绝 | +0.337 R | **+0.011 [−0.120,+0.136]** |
| `level_states.py` 登记候选 | 5 格 | **1 格，而且是另一格** |

**一个可证伪、而且被证实了的机制旁证：泄漏把 c0 变成了 c1。**

`c0` 是 `confirm=0`（在标记那一根决策），`c1` 是 `confirm=1`（往后等一根）。
旧 join 让 c0 的第 *i* 根读到第 *i+1* 根的流量 —— **而第 i+1 根正是 c1 的决策根。**
所以「c0 带泄漏」在构造上就约等于「c1 不带泄漏」。实测 `dr1 ≥ 0` 的题数：

| | `dr1 ≥ 0` |
|---|---|
| **c0 旧对齐（泄漏）** | **406** |
| **c1 新对齐（正确）** | **403** |
| c0 新对齐（正确） | 211 |
| c1 旧对齐（泄漏） | 463 |

**406 对 403。** 如果泄漏只是噪声，这两个数没有理由撞在一起。

它同时解释了为什么 c1 掉得少（463 → 403）：c1 的决策根本来就在反弹上，泄漏对它
的改动小得多。

配套的量化证据：c0 的平均 `dr1` 从 **−0.0895 掉到 −0.2838**（局部低点那一根确实
是净卖），**41% 的题符号翻转**（398/965）。所以「`dr1 ≥ 0` 命中率高」几乎就是
「下一根反弹了」的同义反复。

（早先一版写的是「406 掉到 **210**」，复算后是 **211** —— 差 1 是因为新对齐下有
一道题的 signed volume 掉到 `MIN_SIGNED` 以下，非空数从 968 变成 967。结论不变，
数字以 211 为准。）

**连基线都在泄漏**：「按 `dr1` 定方向」在旧对齐下等于「按你要进场的那一根的
流量定方向」，所以附录 B 里所有相对它算的「增益」，分母也是污染的。

撤回清单写在各自的位置，都是**新旧两列并排保留，不是删掉** —— 删掉之后下一个
会话会把旧数字当成「丢失的发现」重新捡回来：

- `doc/ORDER_FLOW_GUIDE.md` 附录 B（开头告示 + 末尾重测节）
- `strategy/drill_gen.py` 的**模块 docstring** 和 **`flow_mag_series` docstring**
- `backtest/serial_sim.py`、`run_length.py` 的 docstring
- `analysis/trade_viewer_qt.py` 五处：`DCVD_LOOKBACK` 注释、**`DCVD_FLOW_WIN/PCT`
  注释**、**`ABS_THRESHOLD` 注释**、**`DCVD_DECISION` 注释**、绿灯规则注释
- `analysis/trade_viewer_qt.py` 两个 tooltip：**DCVD 面板的**和 **absorb 复选框的**
  （后者是另一个控件，第一版的测试只扫了前者，所以漏了四个数）
- `strategy/drill/index.html` 的 `DR_DECISION` 注释和两处面板注释
- **`TODO.md` 顶部**（第 3 条和「原条目」的 2×2 三个数、第 2 条的 +0.12 R）
- **三个测试文件**：`tests/analysis/test_dcvd.py`、`test_absorption_marker.py`、
  `test_dcvd_flow_gate.py`
- 本文件 v0.45.0 的六模块表与「为什么不做 GRU」、v0.44.0 的 serial_sim 段
- `backtest/results/20261017_0303_delta_atr_matrix/REVIEW.md`
- 记忆 `project_drill_light_rule`、`project_drill_light_findings`、
  `project_flow_gate_by_kind`、`project_three_channel_badge`、
  `project_measurement_floor`（只撤第 1 条）

### 一个出现了六次的测试坏习惯

三个测试文件里，都有断言或 docstring **要求一个被撤回的数字必须在场**：

```python
assert "+0.352" in tip, "the alternative that does pay is not stated"
assert "-0.361" in tip and "-0.566" in tip, "the measured loss is not stated"
```

写的时候意图是好的 —— 「tooltip 引用了研究的数字 ⟹ viewer 必然在跑研究的门槛」。
**但这条推理本来就不成立：散文证明不了行为。** 而一旦那个数字被撤回，这类断言就
从「出处检查」变成了「强制把一个作废的数字留在用户眼前的规则」——`test_dcvd.py`
那条确实做到了这一点，它在四个被撤回的数字就坐在隔壁控件上的时候，照样是绿的。

**真正承重的是拿代码比代码那条**，它一直都在：

```python
assert v.DCVD_FLOW_WIN == study.WIN
assert v.ABS_THRESHOLD == study.A_MAIN
```

三处都已反转成「禁止出现 + 必须有撤回日期」。**教训是通用的：用「数字在不在」当
「代码对不对」的代理，等于把文档的正确性写成了测试。**

**同一天又在 `strategy/drill/smoke.mjs` 里撞见三次**，换了个形状：不是「某个数字
必须在场」，而是「题库里必须有这种东西」「页面必须说出这个结论」。三条都在重生成
之后崩掉，三条都不是重生成弄坏的 —— 一条已经自己挂了一整天。详见下面
「那个坏习惯在 drill 的冒烟测试里又出现了三次」。

六次的共同形状是同一个：**把一次测量的结果写成了断言。** 代码没动，数据动了，
测试就红 —— 而它红的时候，指的并不是代码出了问题。

### 没有被撤的

- **实盘 viewer 的红绿灯数值是对的。** 它走 `bar_start_keys()`（`time_key −
  cm` 分钟），而且 delta 是**直接从 tick 算的**，根本不经过 `delta_bars`。
  `tests/analysis/test_bar_start_keys.py` 18 条钉着。
  **但「绿灯 = 过流量门槛」这条规则的依据没了** —— 数值可信，据此下单这一步
  没有支撑。灯的行为**一行未改**，那是交易决定。
- `run_length.py` 的「符号序列是一阶马尔可夫、游程不含额外信息」—— 条件概率
  在两种对齐下两位小数内相同、最大差 0.003（delta 对 delta，两边同步移位）。
- `delta_atr_matrix.py` 的 ATR 侧（胜率贴着鞅线 49.4/44.3/40.0/36.7/33.7%）
  —— 一位不差，纯价格量。
- `price_location.py` 的 VAL：**受控回归里的 `at_val` 系数 +0.3444 → +0.3447**，
  三位小数不动。位置是纯价格量，漏的那一分钟根本没进去。
  **但它是「在一段连续下跌里买在当日价值区下沿」，单一 regime、无样本外**，
  别写成「VAL 有效」。表里那两个绝对 R 值（+0.432 / +0.227）仍然作废。
- **记忆 `project_absorption_inverted` 本来就是干净的，不在撤回之列。** 单独写
  一句是因为 `absorption.py` 被撤了一大片，下一个人一定会问它为什么没动：它的
  测量走的是 viewer 自己的 `_absorption_flags`（直接从 tick 算），从头到尾不碰
  `delta_bars`，也没有引用任何被撤回的数字。

### 留出集：一次有记录的例外，以及它不再全盲了

`db/cache/bottom_holdout/{US_SOXL,US_QQQ}_events.parquet` 是 append-only 的，
模块 docstring 明令「改规则要起新文件，不是刷新这一个」。这次**就地重算了五个
流量列**（`delta_r/flip/sell_drop/signed/neutral`），理由和边界如下。

**为什么这不是那条禁令要防的事。** 那条禁令防的是「数据悄悄向当前代码靠拢」。
三点说明这次不是：

1. **选择端和标签端一个字节没动**，按键逐条验过。流量进入「哪些事件被写下来」
   的唯一通道是 `MIN_SIGNED >= 300`，而它**实际上是惰性的**——SOXL 的 9,352 个
   RTH 分钟里只有 1 个低于 300（p1 = 5,996，中位是门槛的约 180 倍），QQQ 的
   5,602 个里也只有 1 个。移一分钟不可能让它翻转。
2. **这是订正一处客观错误，不是在候选里挑一个好看的**：两个互不相干的统计量
   各自独立指向同一个移位（成交量相关 0.83 对 0.55；dr 与本根涨跌 +0.316 对 +0.134）。
3. 它把这个留出集**自己的结果改得更难看了**（见下）。

**怎么做的**：按磁盘文件的 `(day, tm)` 左连接回填，**不是「重跑 build_day 然后
覆盖」**。后者实测会挪动 **3/162** 个事件（同一批事件错 1–4 分钟），因为
`build_day` 用 `force_refresh=True` 拉 K 线，而今天拉到的和当初写入那天的不逐位
相同——那恰好就是 append-only 要防的动作。两个文件都先备份成
`*.pre_barend_20261114.parquet`，**什么都没销毁**。`append_day` 全程没参与，
`TestAppendOnly` 一个字未改，守卫保持绝对。

新增 `feat_ver` 列（1 = 旧 join，2 = 修正后），并进了 `COLUMNS`，所以以后追加的
行自带口径标记。**它文档不了过去**——迁移之后全表都是 2。

**⚠️ 这个留出集不再全盲了。** 为了判断污染严不严重，前 24 场被打过一次分：

```
delta_r >= 0 的命中率优势    旧对齐 +10.6pp (65 事件 35.4% vs 97 事件 24.7%)
                             新对齐  -3.7pp (27 事件 25.9% vs 135 事件 29.6%)
```

**这不是一个结果,是一次污染敏感度检查。** n=162 远低于模块自己算的 174/边,
新对齐下正样本只剩 27 个,什么都定不了。**以后正式读这个留出集时必须报两行**:
全部场次、以及 **2026-11-14 之后**的场次——后者仍然全盲,而且每天在变大。

**顺带修正了 sizing 段**：旧文写「约三分之一带 `delta_r >= 0`，约 80 场」。那个
三分之一是用泄漏的 `delta_r` 算的；修正后是 **27/162 = 17%**，要凑够 174 个正
样本需要约 **150 个交易日**，不是 80。不改这一段，就会有人在第 80 场停下来读一个
功效只有一半的留出集，而且是以「我们等够了」的形式。

**`US_QQQ_events.parquet` 同样迁移了，但它不是一个留出集。** `HOLDOUT_START`
是为 SOXL 那个 526 事件研究定的；QQQ 从来没有过一个被打过分的样本让它去「留出」，
它的逐笔也只从 2026-10-26 开始——正好是它第一场。它是**前瞻性采集**，不要当
「样本外验证」引用。

### 题库重新生成了（同日，接在上面之后）

两套题库 + 两个 rates 全部用修好的 join 重跑，126 个交易日
2026-05-18..2026-11-13，17 分钟。

```
uv run python -m strategy.drill_gen --confirm 0 --keep 1200 --out strategy/drill/questions_c0.js
uv run python -m strategy.drill_gen --confirm 1 --keep 1200 --out strategy/drill/questions_c1.js
uv run python -m strategy.drill_rates --all
```

**`--keep 1200` 不是可选的。** 默认值是 600，而 `drill_gen` 的裁剪是
**整天整天地从最老的丢**（`:785-791`）。c0 现在 1024 题 / 126 个交易日，用默认值
跑会砍掉约 50 个最老的交易日、400 多道题，`drill_records.json` 里对应的答题记录
当场变孤儿。`config/schedule.json:117` 的夜间 append 任务用的就是 1200，两边必须
一致，否则下一次 append 又会把它修剪回去。

#### 题目集合没有动 —— 这是证实的，不是假设的

选题和打标完全不碰流量：`build_day` 的 marks 循环只用 ATR、`L/H`、dk 通道，
`label()` 只用 H/L/C，`buy`/`sell` 一次都没出现，也没有 `bottom_holdout` 那种
`MIN_SIGNED >= 300` 过滤（MIN_SIGNED 在这里只决定某点填 `None` 还是填数）。
把同一批 K 线分别与新旧 join 拼起来跑全程：

```
        新 join   旧 join   id 列表
c0      1024 题   1024 题   完全一致
c1      1021 题   1021 题   完全一致
```

重生成后实测同样是 1024 / 1021，`drill_records.json` 里 c0 已答 189 题、
c1 已答 82 题，**零孤儿**。

#### 数字

```
       旧对齐                      新对齐
c0  dr1|≥0  406 @ 40.4%        →   211 @ 26.1%  [20.6, 32.4]
    dr1|<0  562 @ 23.7%        →   756 @ 32.0%  [28.8, 35.4]
    绿灯    127 @ 46.5%        →    46 @ 21.7%  [12.3, 35.6]
c1  dr1|≥0  463 @ 40.0%        →   403 @ 33.3%  [28.8, 38.0]
    dr1|<0  500 @ 26.6%        →   562 @ 33.1%  [29.3, 37.1]
    绿灯    113 @ 39.8%        →   125 @ 33.6%  [25.9, 42.3]
```

这一整张表在跑之前就被**预先登记**过 —— 用另一条代码路径（直接读 delta 缓存
parquet 再 ±1 分钟造出两个 join）算出来，生成器跑完逐值命中，一个没差。
`406 → 211` 也由文件本身坐实（`drill_gen` docstring 里原来写的 210 已改）。

两个免费的硬校验，都过了：

- **`_all` 必须一字未动** —— `lab` 不经过 flow，题目集合又没动。实测两套的
  `_all` 与旧文件逐值相等（c0 `[1024, 0.3105, 0.283, 0.3396]`）。
- **`light.red ≡ dr1|<0`** —— 这是 `light_of()` 的恒等式（`drs1[mark] == dr1`）。
  不等就说明 `mark` 或 `drs1` 错位了。两套都成立。

#### 绿灯现在量出来的样子

拿「绿灯」对「其余」做差值区间（Newcombe 混合记分），比拿桶的区间去套基准信息量大：

```
c0  绿灯 n= 46  21.7%   其余 n=978  31.5%    差 −9.8pp  [−19.7, +4.4]
c1  绿灯 n=125  33.6%   其余 n=896  33.4%    差 +0.2pp  [ −8.1, +9.4]
```

c0 那条可以说得比「包含基准」更强：**区间上界 +4.4pp，所以「绿灯比其余好 5pp
以上」这件事被排除了**；同时区间含 0，所以也没被证伪。c1 的 [−8.1, +9.4] 是真的
什么都说不了。

功效（80%、α=0.05、把基准当已知常数）：

```
桶内要 n ≈ 692 (c0) / 711 (c1) 才谈得上分辨 ±5pp
绿灯现在占 4.5% (c0) / 12.2% (c1)
→ 题库要到 ≈ 15,400 道 / 5,800 道，按每日 8.1 道 ≈ 1,900 / 717 个交易日
```

**在这个群体上，这个比较做不出来。** （上一版这里写的是「每个灯约需 n≈1500」——
那是审查时递过来的毛估，我没验就抄了；两种口径下都不对。）

`DR_DECISION = 0.4` 这条规则是否还该留在页面上，是单独的决定，没有在这里做。

#### `ab` 字段没有了

题库里还有第 7 个带前瞻的字段 `ab`（吸收标记的 ▲▼），我第一轮漏了它。
它**没有生成器** —— 全仓库没有任何代码产出它，是 2026-10-27 一次性迁移脚本写
进去的，那个脚本已经不在树里。它调的是 `_abs_day(h, l, c, buy, sell)`，喂进去的
就是旧 join。而且它早就半残：只覆盖到 2026-10-26，之后 14 个交易日一道题都没有。

**选择让它消失**，而不是保留。教学图上留一个带前瞻、又修不回来的标记比不画更坏。
`strategy/drill/index.html:602` 是 `if (q.ab)` 守着的，字段没了就不画，不报错；
那段注释已换成这段原委（它原本还声称「112 个交易日、1.86% 的 bar」，同样是旧口径）。
要找回来得把 `_abs_day` 搬进 `build_day`、用修好的 `buy`/`sell` 当场算 —— 那是
另一个改动。值得先知道：按 `project_absorption_inverted`，这个标记**单独本来就
没有测出方向性优势**。

#### 顺带挖出一个早就在的小 bug：气泡的价格没有定义

`bubbles()` 取「这一列的最后一笔」的价格，而 `day_ticks` 只 `ORDER BY ts`，
**同一毫秒的多笔没有第二排序键**，DuckDB 的排序也不保证稳定。净量是求和，与
顺序无关，所以它一分不差；价格却跟着顺序走。三处从逐笔里翻出来坐实了：

```
2026-11-10 12:49:59.910   3 笔   53.14(BUY) / 53.1299(SELL) ×2
2026-11-04 14:03:29.811   4 笔   65.73(BUY) / 65.70(SELL) ×3
2026-11-05 11:23:19.998   2 笔   49.17(BUY) / 49.15(SELL)
```

每一处并列里的价格，**正是**该气泡在两次生成之间跳的那两个值。两套各 22 道题、
共 58 个气泡受影响，`(列号, 净量, 方向)` 三元组**全部相等**。

#### 由此带出一条方法上的教训：别给没有上界的东西定容差

验收脚本一开始拿 `|价差| ≤ 0.02` 当 `bub` 的检查，挂了 4 处；查清是并列之后，我把它
放宽到 0.05 —— **而这是在看到数据之后放的，0.02 是我拍的，0.03 只是这一次 2045 道题
里恰好出现的最大值。** 复核时这条被挑出来了，去量了一天的逐笔：

```
2026-11-04 RTH   247,060 个不同时间戳，22.2% 带不止一笔
   并列价差 > 0.02 的: 2,907     > 0.05 的: 815     最宽 1.15 元
2026-11-05 RTH   602,102 个不同时间戳，28.6% 带不止一笔
   并列价差 > 0.02 的: 8,282     > 0.05 的: 2,230   最宽 1.88 元
```

**0.05 挡不住。** 下次重生成大概率再挂，然后下一个人放到 0.10 —— 这是棘轮，不是检查。
更坏的一种：`bubbles()` 会把落在图框 `[lo,hi]` 之外的气泡**整个丢掉**，所以一次并列
翻转可能让气泡消失，连「精确」的三元组都会不等。

所以容差整个拿掉了，换成**代码真正保证的不变量**：

> 气泡的价格必须是**该 10 秒列里真实打印过的 BUY/SELL 价格之一**。

这条对并列免疫，不需要任何拍出来的数。在 58 个有变化的气泡上逐个验过（新旧两边共
116 个价格，落在 9 个交易日）：**全部命中。** 需要逐笔数据，所以它在
`bub_member.py` 里，而 `verify_bank.py` 只保留那个精确的三元组检查。

**排序键没有顺手修。** 加第二排序键会把所有题的气泡价格一次性挪动，不该夹在一次为
别的原因做的重生成里。机制写进了 `bubbles()` 的 docstring。

#### 验收检查

`verify_bank.py`（旧文件 vs 新文件 vs `drill_records.json`）查四件事，每件单独能
失败：① id 没增没减 ② 已答题零孤儿 ③ 白名单外没有字段变化**或消失**
④ **反向检查** —— flow 字段必须有变化，一道题都没变说明重生成根本没生效。
拿旧文件和它自己比会在 ④ 上判 FAIL，证明反向检查会响。两套最终 **PASS**。

`bub` 的价格不在 `verify_bank.py` 里比 —— 它没有上界，任何容差都是拍的。
见上面「别给没有上界的东西定容差」。留在这里的 `(列号, 净量, 方向)` 相等检查
是精确的；价格的那条不变量由 `bub_member.py` 对着逐笔验，也是精确的。

#### 那个坏习惯在 drill 的冒烟测试里又出现了三次

`strategy/drill/smoke.mjs` 跑崩了三处，三处都是断言了一个**测量结果**而不是代码的
性质 —— 和同日退掉的那三个 viewer 测试是同一个毛病。

**①② 与这次无关，③ 是这次的决定直接造成的。** 这一条是复核时纠正的：我原本写的是
「三处都不是重生成弄坏的」。把 `git show HEAD` 的冒烟分别打在新旧两份题库上：打在
**新**库上死在 `题库里一道带 ab 的题都没有`，打在**旧**库上那一段是过的（792/999 道）。
③ 是删掉 `ab` 的必然结果，不是旧账。

**① 「三档并没有分开」的提示**（已挂了一整天，与本次无关）

页面在 `看涨 − 看跌 ≤ 0.05` 时打一行「三档并没有分开」，冒烟断言这行必须出现。
`pa` 在重生成前后**逐值相同**，所以不是这次弄的：

```
HEAD（已提交，914 题）   c1 看涨−看跌 = +0.0445  →  提示出现  →  过
11-13 夜里 append 之后   c1 看涨−看跌 = +0.0534  →  提示消失  →  挂
```

11-13 那次 append 把 c1 涨到 1021 题，差值越过 0.05，测试就挂了，**页面一行没动**。
改成两边都喂：差 2pp 必须有提示，差 20pp 必须没有。实测值改为打印，不再断言。

**② 结构止损的容差比滑块自己的分辨率还紧**

断言 `|实得 − 结构价| ≤ 0.02 ATR`，而 `#s-stop` 的 `step` 是 **0.05 ATR**，
`min` 是 **0.25 ATR**。这次挑到 `2026-08-13_1149_深回落_c1`，它的 10 根最低点
只在入场下方 **0.115 ATR** —— 被夹到 0.25，于是差了 0.089。
**夹断是对的**，紧挨着的下一段注释自己写着「越界价格夹断，滑块的边界就是记录的边界」。
测试算期望值时没算这个夹断，一年来全靠随机题序没挑到近止损的题。

**为什么偏偏这次挑到 —— 我第一次写的原因是错的。** 我写的是「`noFlow(q)` 过滤
`drs1`，流量字段变了 → 可用题集变 → 洗牌变」。实测：

```
c0  noFlow 旧 22 / 新 22   翻转 0
c1  noFlow 旧 22 / 新 22   翻转 0
```

`drs1` 的值确实变了，但**没有一道题从「整条全 null」跨到「有非 null」或反过来** ——
可用题集、题数（999 = 1021−22）、洗牌输入全部未变。那条因果链我没测就写了下去。

真正的触发器和 ① 是**同一个**：11-13 那次 append 把 c1 从 914 涨到 1021 题，
种子写死的洗牌（`drill:seed:1` = `20261025`）重排，第 0 位换成了一道夹断题，而
`fresh = findIndex(未作答)` 取的就是第 0 位。证据是把 HEAD 的冒烟打在**重生成之前
的备份**题库上，同一道题、同一条错误。

顺带把另一处表述也改了：原文写「一年来全靠随机题序没挑到近止损的题」。题序**不是
随机的，种子是写死的**，所以那是一次确定的抽签；而且结构止损落在 0.25 ATR 地板
之下的题，c1 有 **161/1021 = 15.8%**、c0 有 **295/1024 = 28.8%**。不是稀有角落，
是一次抽签正好没抽到。

改成两支都驱动：范围内的题验公式（`2026-06-17_1251_深回落_c1`，0.70 ATR），
范围外的题验夹断（就是那道 0.115 ATR 的），容差放到半个 step。

**③ `ab` 那一整段**

它以 `if (!withAb.length) throw` 开头 —— 又一个「题库里必须有这东西」。
画图代码还在 `index.html` 里，所以**没有删这一段**，改成现场种标记：决策根前两
▲一▼、决策根后一▼。它真正在查的四件事全部保留（三点路径、不画决策根之后的、
分色、空心），另加一条反向检查：**没有 `ab` 字段时一个标记都不画** —— 也就是题库
现在的状态。`ab` 要是哪天被正确地重建出来，这段不用改还能继续用。

顺带撤回了同一个文件里的一条结论：「c1 池里每一个绿灯，结构止损 +0.417 R 对固定
2.37 ATR 的 +0.100，配对后 +0.317 R [+0.173, +0.463]」。两种止损是在同一批交易上
比的，泄漏不直接进到比较里；但**池子是「每一个绿灯」，而绿灯是用读了下一分钟的
dr1 定的**。修好之后 c1 绿灯是另外 125 道题，不是那 113 道，所以这组数不再描述它
自己说的那个东西。止损规则本身可能站得住，但没有人重测过。

冒烟全量 **exit 0，103 条 ok，18 段全过**。

#### 还要注意的一件事

老日子上的 `xs` 本来就不是当前公式算的 —— 2026-06-15..17 的 26 题里，用**旧
join** 重建都有 19 题对不上。`flow_mag_series` 自引入后没改过，所以那些 `xs` 也是
一次性迁移脚本补的。重生成把这部分漂移一起抹平了，**别把它读成 join 修复的效果**。

### 还没做

- `questions_mine.js`（3.5MB，10-27 后未更新）没有过同一遍检查。它不经
  `rates_c*`，但 `drill_records.json` 里有一批 `drill:mine_*` 键指向它。
- **`delta_bars` 的全范围调用每次都整段重建。** `db/cache/delta_bars/US_SOXL_1m.parquet`
  最早一行是 2026-05-18 10:18，`load_bar_end` 把 start 往前挪一分钟到 05-17 23:59，
  于是两个缓存分支都不成立 —— 每次调用都从 ticks.db 重建 6 个月，重建完 min 还是
  10:18，所以下次还会重建。一次约 7–8 分钟。
- `CHANGELOG` 里「规则定型为三变量」那一段的翻转增量没有单独重测。
- **`+0.1720 → +0.0036` 那对 Spearman 没有独立复算过**（上面「三条独立证据」的
  第 ③ 条）。另外三组数都复核了：`968/968`、`963/963` 是逐个 `atol=1e-9` 精确，
  连 null 落在哪 1024/1024 一致；`406 → 211` 见上。
- **ATR 四维单调性未重测**，需要跑那个 18,990 格的 sweep。`REVIEW.md` 已按污染
  处理，可以就这样留着。

## v0.91.0 - 开盘窗口能不能定当天方向:backtest/open_bias.py 入库 (2026-11-13)

这个脚本 **2026-10-23 02:44 就写好了**,在工作区躺了三周没进 git。本次只是把它
提交入库,**没有重跑、没有结论**。

`backtest/open_bias.py` 回答的问题是:**开盘头 15 分钟(或 30 分钟)能不能定当天
方向。** 取完整交易日的 1 分钟 K(≥380 根,半日休市剔除),对 5/15/30/60/90 五个
开盘窗口各算一组数。

**它防的是一个会给出假答案的坑:**

> 拿开盘窗口去和**全天**收益做相关,大部分是在和自己做相关——窗口本身就是全天的
> 一部分。30 分钟窗口占的比例比 15 分钟大,所以这么比,**永远是窗口长的那个赢**,
> 跟市场怎么走没有关系。

所以「→ 全天」那一组照样印出来,但**标成「机械相关,不可用」**,只用来对照;下
结论的是「窗口结束 → 收盘」那一组,因为那才是窗口说完话之后**还能交易**的部分。

另外两个刻意的选择:

- **相关系数旁边并排给同向率。**「日内方向偏见」问的是符号,不是幅度;一个相关
  系数可以被几根大阳线扛起来,而符号其实是五五开。
- **95% 区间用按天 bootstrap(4000 次重采样),不用 t 区间。** 对 r 做 t 检验要假设
  正态,日收益不是;重采样交易日保留它们本来的形状。

最后一段按开盘幅度分三档(小/中/大),看「开盘动得大是不是更可信」。

### 现在还欠着的

- `--end` 硬编码在 `2026-10-22`,是那天的快照
- **当时跑出来的数字没有任何地方留着**——不在 CHANGELOG,不在记忆,不在仓库
- 所以这是一个**还没结案的问题**,不是一个已有的结论。重跑之后如果开盘窗口对剩下
  的一天没有信息,这个脚本应该删掉而不是留着

纯分析工具,不进回测路径,**不动 `smc_v` 标签**。

## v0.90.1 - 重启之后真的会有人把它们叫起来了 (2026-11-13)

v0.90.0 写了**顺序**,但那个脚本还得有人手动跑。这一版把它挂到登录上。

`scripts/install_autostart.ps1` —— 注册 / 查看 / 删除那个计划任务:

```
powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1
                                                       ... -Status
                                                       ... -Remove
```

**为什么是「登录时」而不是「开机时」:** OpenD 和 scheduler 都画窗口。计划任务选
「不管用户是否登录都运行」会把它们扔进 session 0 —— 没有桌面,两个都起不来。
真正的开机自启还需要配自动登录,那是另一个决定,这里不做。

控制台窗口**故意留着可见**。OpenD 如果在等密码,窗口会写出来;藏起来就会把一次
五分钟的等待变成一次无声的失败。

登录后延迟 45 秒再跑——winlogon 交出控制权的那一刻,桌面、网络栈和托盘都还没就位。
不设执行时限(`ExecutionTimeLimit = 0`):脚本最多等五分钟让人登录 OpenD,中途被
任务计划杀掉会留下「OpenD 起来了但 scheduler 没有」,三种状态里最差的那个。

### 实测与没测到的

手动触发了一次,`LastTaskResult = 0`,日志写出
`scheduler already running (pid 24544); leaving it alone` —— **活着的那套没被碰。**

但这只走通了「一切都已经在跑」那条分支。**真正重要的那条——什么都没跑、启动 OpenD、
等端口、再启动 scheduler——在这台机器上没法演练**,除非先把正在采集的那套杀掉。
所以改成用测试钉住(`tests/scripts/test_start_stack.py`,15 条)。

要守住的性质不是「它会启动东西」,而是 **绝不把 scheduler 交给一个没在应答的
OpenD**:那样采集器会连上一个死端口空转,从外面看一切正常、实际什么都没录。
失败并且什么都不启动才是对的结果,也是事后唯一看得出来的那个。

变异测试 5/5 全抓到,其中「`--check` 永远返回 0」是先存活、补测试之后才被抓住的
——那是唯一一个打算不看输出就信的开关,一个说不出「不行」的 `--check` 比没有更糟。

全量 1847 通过。

### 顺带改掉的一个系统设置

`NoAutoRebootWithLoggedOnUsers` 0 → 1。Windows Update 不再在有人登录时自动重启
(11-13 的 01:19 / 05:44 / 05:49 就是这么来的)。代价是更新会挂着等人手动重启。

**没有证据表明这条在 Win11 上一定管用**——它是 Win7/Win10 时代的老键,微软文档里
和 `AUOptions = 4` 配套说明,而这台机器上 `AUOptions` 没设。值写进去了也读回确认了,
但要等下一轮真更新才知道拦不拦得住。活动时段仍是 8–17,没动。

顺带查清:这台机器**从来没有休眠过**(睡眠 AC = NEVER、休眠根本没启用、整个日志
里零条睡眠/唤醒事件、唤醒历史计数 0)。之前「休眠导致 scheduler 退出」那个说法
是错的,真正的原因一直是重启。

## v0.90.0 - 开机之后谁先起来：scripts/start_stack.py (2026-11-13)

采集器启动时要连 OpenD 的 API 端口，所以 **OpenD 必须先于 scheduler**。这个顺序
以前只存在于记忆里，重启一次就要重新想起来一次——而这台机器十三小时里重启了七次，
每次都从那一刻起到有人发现为止没有任何 tape。

```
启动 OpenD
  → 轮询 127.0.0.1:11111 直到它接受连接     ← 这才叫「就绪」
  → 就绪之后才启动 scheduler
```

**就绪的判据是端口能连上，不是进程存在。** OpenD 坐在登录界面上的时候进程是在的，
端口没开。按进程判断就会在这时候放 scheduler 出去，它的采集器对着一个死端口空转。
端口一直不开就**不启动 scheduler**，并在日志里写明原因——而不是让人三小时后才发现。

`--check` 只报告、不动任何东西。实测对着跑着的那一套：OpenD 15292 / API answering /
scheduler 24544，exit 0。

`scheduler_pid()` 跳过 uv 的 trampoline（`.venv\Scripts\python.exe` 会 exec 真正的
解释器，直接搜会搜到外壳那个）。

### 它不做的两件事

- **不替 OpenD 登录。** 除非 OpenD 自己的配置里带着凭据，它会交互式地问——那是
  「交易密码放在哪」的决定，不该由一个启动脚本替人做。
- **不等于开机自启。** 两个程序都画窗口，计划任务选「不管用户是否登录都运行」会把
  它们扔进 session 0（没有桌面），两个都起不来。所以要么是「登录后自动」，要么配
  自动登录。这一步还没做。

## v0.89.11 - 一个采集进程卡在锁上，scheduler 就每 8 秒造一个新的 (2026-11-13)

昨晚日志里 scheduler 从头到尾在重启 tick 采集器。不是偶尔，是**一秒一次地试、
八秒一次地成功造出一个进程**，直到有人去看。

### 为什么会这样

旧 scheduler 挂掉（或者被杀掉）时不会带走它的采集器。采集器还活着、还占着
single-instance 锁，但已经没人在读它的输出了。新 scheduler 起来，造一个新采集器，
新采集器发现锁被占、退出，watchdog 看见「子进程没了」→ 再造一个。节奏完全由锁自己
的 8 秒重试窗口决定。

**三种「采集器没了」要分开，分界不是「崩溃 vs 被拒」，而是「重启有没有可能管用」:**

| 形态 | 退出码 | 处理 |
|---|---|---|
| 被锁拒绝 | `EXIT_ALREADY_RUNNING = 3` | 报出**占锁那个进程的 PID**，退避；再试只会再被拒 |
| 启动期就死（< 30s） | 其他 | 退避；立刻重启只是把同一个失败再跑一遍 |
| 跑了一阵才崩 | 其他 | **立刻重启**——watchdog 就是为这个写的，不能被前两种拖慢 |

退出码读得到这一点是实测的：Popen 手里其实是 uv 的 trampoline，不是采集器本身，
但 trampoline 把子进程的退出码原样透传（测了 0/1/2/3/42）。

### 四个我自己踩进去的坑

**① 退避只写了一半。** 设了等待时间、清了 `self._proc`，而 watchdog 的守卫是
`if self._proc is not None` —— 于是那个采集器**再也不会被看一眼**。清掉占锁的进程
也救不回来，只能等下一个交易时段。变异测试发现的：把退避改成空操作，测试全绿。

**② 退避上限测错了地方。** 存的等待值每 tick 减一，跑完再读就是倒计时剩下的零头，
有没有上限都是个小数。改成在**设置**它的地方取样（spy 在 `_collector_failed` 上），
峰值才是有意义的那个量。

**③ 测试桩每 tick 把 `_proc` 填回去**，于是重试那条路径一次都没被走到；另一个桩把
`_launch_ob` 做成空操作，于是「一个采集器死了会把另一个也启动」这个缺陷被藏住了。

**④ 最要命的一个是生产日志抓到的，不是测试。** 修完之后日志**还在**循环，只是从
1 秒变成 17 秒，而且永远写着「(attempt 1)」——因为 `_launch_tick` 在 Popen 返回时
就调了 `_collector_started()`。**进程被造出来不等于它活下来**：被锁拒绝的采集器要
大约八秒才发现这件事并退出，于是每一轮计数都被清零，退避永远长不起来。慢一点的
循环还是循环。现在是**活过 30 秒**才清除退避，不是启动成功就清。

### 顺带

- **采集器不再能比 scheduler 活得久**：用 Windows job object 的
  `KILL_ON_JOB_CLOSE`，scheduler 一退，整棵子树跟着走。实测在真实三层树上
  （scheduler → uv trampoline → collector）`taskkill /F` 顶层之后什么都没剩下。
  `CREATE_NEW_PROCESS_GROUP` 做不到这件事。
- `_launch_collector` 拆成 `_launch_tick` / `_launch_ob`。原来两边的分支都调那个
  「两个都启动」的函数，一个采集器死了会造出两个进程。
- `single_instance.holder()` 加了文档说明它返回的是**采集器自己的 PID**，不是
  Popen 手里那个。拿它和 `proc.pid` 比对来判断「这是不是我的」，答案永远是「不是」
  ——包括对一秒前自己启动的那个。

### 这个改动**没有**修的东西

scheduler 为什么会先卡住、再被杀掉，还不知道。事件日志里 hang type 是 `Unknown`，
python 一条 WER 记录都没有，间隔是 41/73/116 秒而不是 Windows 认定无响应的 5 秒。
**Windows 不会因为一个进程不抽消息就杀它**——这一条我原先的因果链里是错的。探针
挂着，下次卡住会把栈抓下来。这一版修的只是「卡住之后会发生什么」。

### 测试

`tests/analysis/test_collector_watchdog.py`，23 条。变异测试 4/4 全被抓到，其中
「OB 侧活下来不清退避」那条是先存活、补测试之后才被抓住的。全量 1832 通过。

## v0.89.10 - 剩下三个窗口的 spinbox；DOM 的 catch-all 选择器没有 QDialog 可以退让 (2026-11-13)

v0.89.8 修了主窗口，v0.89.9 修了热力图。这一轮是 `dom_window` / `multi_vp_window` /
`replay_trainer`，Win11 的同一个 bug 在它们身上的最后一块。

### DOM：类名选择器

它和主窗口一样带 `QWidget {{ background }}` catch-all，**但它自己就是 `QWidget`** ——
没有 `QDialog` 可以退让。改成按类名选：

```
QWidget           {{ background: ... }}   ->   DomWindow         {{ background: ... }}
```

可行是因为 PyQt 把 Python 类名放进 meta-object（实测 `className() == 'DomWindow'`）。
两条实测要记住：

- **QSS 类型选择器匹配派生类**，所以子类不会失色（造了个 `SubDom(DomWindow)` 验过）。
- **它和类名的拼写绑死。** 改类名 / 加别名 → 规则静默不再匹配，窗口掉回浅色
  `#f3f3f3`，而且守它的测试读的是样式表文本、不是渲染结果，不会报警。

改动是必要的，不是猜的。勾上 Absorb 之后量指示器：

| | 指示器 ink | 平均亮度 |
|---|---|---|
| 类名选择器 | **244** | 99.0 |
| 旧 catch-all | **2** | 29.2 |

整个实心方块没了，只剩一个勾。

**整窗 A/B 对照**（同一个窗口换两张样式表、整窗渲染作差）：378400 px 里只有 **241 px**
不同，bbox 正好是那个 16×16 的指示器；差异处 **没有一个像素比旧版更亮**；22 个可见控件
里 21 个两张表完全一致。**没有任何子容器因此变浅。**

和主窗口同一个坑：catch-all 也是唯一给下拉列表上色的规则，去掉后变 `#ffffff` 底
`#000000` 字，所以 `QComboBox QAbstractItemView` 要一起补上。

`_depth_combo` 的 `setFixedWidth(60)` 没动 —— 实测箭头右沿 59 < 60，最宽条目余量 22px。

### multi_vp / replay_trainer：只有宽度

两个窗口都没有样式表，所以只是 `fit_all_spins`。

**replay_trainer 被钉死的是 11 个框，不是我原先说的 3 个。** `fit_all_spins(self)` 作用于
窗口里全部 spinbox，右侧下单面板那 7 个从「随布局拉伸」变成「钉死且更窄」：

```
_starting_capital_spin 156 -> 137 (-19)    _fvg_min_pct     72 ->  93 (+21)
_shares_spin           156 -> 104 (-52)    _ob_max_count    50 ->  74 (+24)
_risk_pct_spin         156 -> 105 (-51)    _rsi_period_spin 50 ->  80 (+30)
_limit_price_spin      156 -> 131 (-25)    _rr_spin         92 ->  89  (-3)
_sl_spin / _tp_spin    156 -> 131 (-25)    _speed_spin      95 ->  92  (-3)
```

11 个全部渲染核对过，没有一个丢字，`up.x` 全为正，`room` 一律 = 10。

**multi_vp 补了一条宽度地板。** fit 把它那条 docked 工具栏从 661px 撑到 725px，而它
**原来没有地板** —— docked 工具栏低于自身宽度时 Qt 会把尾部的 ↻ 和状态标签折进溢出菜单，
看着像控件没了。门槛是这次改动抬高的，所以地板也这次补。主窗口和热力图本来就有。

DOM 不需要：它的行在 QVBoxLayout 里，靠 `minimumSizeHint = 727`（改动前 629）挡着，
窗口 `resize(860, 440)` 余 133px。replay 的最宽行 1254，比改动前的 1257 还小 3px。

### 复核拦下的两处

**一、`sibling` fixture 的 docstring 写的理由是假的。** 我写「构造 replay_trainer 需要
磁盘上的回放数据」—— **不需要**。真正的障碍是它的 `__init__` 以**写模式**打开
`db/sim_trades.duckdb`，`monkeypatch` 指到临时文件就能构造。和上一轮「只在并排布局下
咬人」同一类：写进代码就会被后人当事实的假理由。改掉之后 replay 也进了 fixture。

**二、这一轮唯一的新手法零防御。** 把类名选择器改回 `QWidget` catch-all，新加的 10 条
断言**全绿** —— 而它的失效形态（勾选框只剩一个勾）正是花了一整轮去修的那个。补了
`test_the_other_windows_have_none_either`，把「没有规则用 QWidget 选择器画背景」
参数化到三个窗口上。

另外两处措辞：注释原来警告「子类会怎样」（子类实测没事），改成警告**改类名会静默失效**；
`test_any_combo_popup_stays_readable` 原来要求「必须深色」，对**没有样式表**的
replay_trainer 不成立（它的下拉本来就是系统原生白底），拆成「对比度」和
「有样式表才要求深色」两条。

### 测试

`tests/analysis/test_spin_fit.py` 28 -> 42 个（36 passed + 6 skipped，skip 的是
无样式表窗口上那两条与样式表有关的）。变异 **6 点 6 中，零存活**：类名选择器回退、
去掉下拉规则、三个窗口各自 fit 空转、multi_vp 丢掉新地板。

全仓 **1801 -> 1809 passed**。两个平台（offscreen + `QT_QPA_PLATFORM=windows`）都绿。

### 还不知道的

- **tooltip。** `QTipLabel` 是 QLabel 子类，而 DOM 的样式表里 `QLabel {{ background:
  transparent; color: ... }}` 够得着它 —— 旧的 catch-all 提供背景色，这次删掉的正是
  那一半，理论上可能浅底浅字。v0.89.8 对主窗口做的是**同样的结构**，所以这不是这一轮
  引入的。前一轮审计实测过主窗口的真 `QTipLabel`：Qt6 给它挂了哨兵样式表，父窗口的
  QSS 进不去，两种选择器下逐像素一致。但 DOM 的 `QLabel` 规则和主窗口的不同（多了
  `background: transparent`），**没有单独验过**，需要真实上屏才能测。
- 所有像素数绑在这台机器的 96 DPI / Segoe UI 9pt 上。`SPIN_TEXT_GAP = 10` 是精确下界，
  replay 的 11 个框 `room` 恰好全是 10，没有富余。
- `tests/analysis/test_multi_vp_window.py` 不设 `QT_QPA_PLATFORM` 那个旧账还在
  （见 v0.89.9），这一轮没让它更坏：没有新增 `show()`、没有新增窗口。

## v0.89.9 - 热力图窗口的 12 个数字框也被 Win11 画坏了；修的过程里量错了三次 (2026-11-12)

v0.89.8 只修了主窗口。热力图窗口是**独立顶层窗口**（`LiqHmWindow(QWidget)`，建的时候
没有父窗口），Qt 的样式表只往子控件传，所以它从来没吃到主窗口那份样式表——它的毛病是
纯粹的宽度问题，12 个框一个数字都看不见。

`_fit_spin` 从 `trade_viewer_qt.py` 提到新模块 `analysis/qt_widgets.py`，改名 `fit_spin`，
加了 `fit_all_spins(root)`。

### 量错的三次，和各自的破绽

**一、`fit_all_spins(self)` 是空转的。** 调用点在 `_build_toolbar` 里，那时两行工具栏
刚成为 `self._toolbar` 的子控件，而 `self._toolbar` 还没挂到窗口上——`self.findChildren()`
一个 spinbox 都找不到。**而且屏幕上看着是好的**：删掉硬编码宽度之后 Qt 自己的 `sizeHint`
接管，它虚报 chrome 28px，刚好够用。

破绽是净空 **13px**，而 `fit_spin` 的设定值是 6——根本没跑。改成 `fit_all_spins(self._toolbar)`，
并加了 `assert fitted`，因为这个失败模式在屏幕上是看不出来的。

**二、「并排就补一个按钮」这个判据在无样式表时多补了。**

| | `up.x() != down.x()`（旧） | `edit.right() > min(up.x(), down.x())`（新） | 实测 |
|---|---|---|---|
| windows11 + 样式表 | 58 | **58** | 58 |
| windows11 **无样式表** | **76** | **52** | — |
| windowsvista + 样式表 | 27 | 27 | 28 |
| Fusion + 样式表 | 24 | 24 | 26 |

无样式表时 `editR=349 / arrowL=350`，编辑区**本来就避开了两个按钮**，再补一个是重复计算。
问「编辑区有没有撞上箭头」比问「箭头是不是并排」更直接：前者是症状，后者是成因。

**三、`gap = 6` 不够，而且我的测试在切字的时候是通过的。**

`horizontalAdvance` 不是 QLineEdit 实际渲染需要的宽度——它要留光标位，字形的墨迹也会
超出自身的 advance。gap=6 时**12 个框全部切掉最后一个字符**（`10.(`、`100000(`、`144(`…）。

像素扫描定出真值：从宽往窄走，找第一个渲染文字和宽渲染不再一致的宽度。结果是**与文字
长短无关的恒定 10px**，而且 `advance + chrome + 10` 精确复现四个 case（**它是精确下界，不是安全余量**：把 12 个框按不同 gap 重新 fit 再渲染，
gap=6 切 12/12，gap=8 切 12/12，gap=9 切 **11/12**，gap=10 切 **0/12**。降一个像素就塌，
换字体 / DPI / 主题必须重测）：

| 文字 | 公式 | 像素实测 |
|---|---|---|
| `10`（12px） | 74 | **74** |
| `500`（18px） | 80 | **80** |
| `10.0`（27px） | 89 | **89** |
| `1000000`（42px） | 104 | **104** |

有样式表时同一个扫描说 chrome 已经比需要的多 14px，所以那些框会比最小值宽约 24px。
**胖是安全方向，瘦才是这次要修的病。**

这一路上我自己的扫描也错了两版：第一版比较固定 60px 像素带，而框一窄箭头就移进带里，
**量到的是箭头在动**（所有 case 都给出 ~103 的「最小宽度」，与文字长短无关，这就是破绽）；
第二版截到箭头左缘，有样式表时编辑区会压到箭头上，漏掉文字尾巴（给出 minW 51 < chrome 58，
不可能）。最终改成只抓里面那个 QLineEdit，它的几何永远不含箭头。

### 测试

`tests/analysis/test_spin_fit.py` 11 -> 18 个，加了热力图窗口的一组，外加一条渲染判据。

**两处判据换了，因为旧的在真出事时是通过的：**

1. 「文字让开箭头」原来拿 `SC_SpinBoxEditField` 的左缘当文字起点——它不是。改成量里面
   那个 QLineEdit 的真实可用宽度。旧判据在 12 个框全在切字时照样通过。
2. 新增 `MEASURED_MIN_GAP = 10` **写死在测试里，不从实现 import**。原来的断言用的是
   `SPIN_TEXT_GAP` 本身，改实现等于同时改尺子，变异测试里 gap 改回 6 是**存活**的。
   这是全文件唯一一个像素数值，而且只对这台显示配置成立。

**新增一条渲染判据，因为上面那些几何断言看不见这次的 bug。** 它们都拿编辑区比，
而有样式表时 QLineEdit **伸到箭头按钮底下** —— 箭头正压在数字上的框照样量出「有富余」。
渲染判据改成同宽度画两次（带值 / 清空文字）做差分，被盖住的字和被切掉的字都会掉出来。

变异测试 9 点 7 中，但**跑哪个平台决定抓得到什么**：

| 变异 | offscreen | 原生 windows11 |
|---|---|---|
| 去掉重叠补偿 | **存活** | **被抓** |
| 按字符数挑最宽 | 存活 | 存活 |

offscreen 下 windows11 style 的箭头按钮是 18px，原生是 24px —— 同一个缺陷在 offscreen
下本来就轻。所以 `QT_QPA_PLATFORM=windows` 跑一遍才算验过 Win11 这条路。

「按字符数挑最宽」两个平台都活，**不是平台问题**：现有 26 个框里没有一对 min/max
的字符数和渲染宽度结论相反，没有东西可抓。

全仓 **1784 -> 1790**。

### 顺带记一笔

`tests/analysis/test_multi_vp_window.py:304 test_crowded_labels_are_pushed_apart`
会**偶发** `Fatal Python error: Aborted`（三次跑里一次）。我原本的理由是「`multi_vp_window.py` 一行没碰」——**这个理由不成立**：
`multi_vp_window.py:396-399` 在 `reload()` 里惰性 import `trade_viewer_qt`，而
`trade_viewer_qt` 的 import 列表这次变了，所以 import 图确实变了。

实测 40 次（10 次 × {HEAD, 当前} × {offscreen, 原生}），**改动前后完全一致，零 Fatal**，
一次都没复现到。正确说法是「**没有观察到差异**」，不是「证实无关」：0/20 排除得了
1/3 的崩溃率，排除不了更低的。

真正的可疑点在别处：`tests/analysis/test_multi_vp_window.py` **自己不设
`QT_QPA_PLATFORM`**，跑哪个平台取决于哪个测试文件先被 import。单独跑时它的阳性对照
`test_the_probe_can_see_a_line_where_there_is_one` **10/10 失败**（HEAD 也一样，旧账，
来自 cee4975）——阳性对照挂掉意味着它要守的那条在原生平台上是空过的。另开一轮处理。

### 还没做的

| 文件 | 情况 |
|---|---|
| `dom_window.py:342` | 仍带 `QWidget { background }` catch-all，**指示器问题原样存在**；3 个 spinbox 没 fit |
| `multi_vp_window.py` | 3 个 spinbox 没 fit |
| `replay_trainer.py` | 3 个疑似（推算，没构造那个窗口验证） |

另：全部验证在 96 DPI / dpr 1.0 单一配置下做的。`gap = 10` 和 `MEASURED_MIN_GAP`
都绑在这个配置上，换缩放比例要重新量。

## v0.89.8 - Win11 把工具栏画坏了：单选钮看不出选中，14 个数字框和箭头糊在一起 (2026-11-12)

这台机器今天从 Win10 升到 Win11 26H2。升级后工具栏两个毛病，**都不是这边的代码写错了，
是 Qt 在 Win11 上换了画法**：

- **Range 的 1D/2D/3D/1W 选中了看不出来** —— 选中的那个什么都不画，没选中的反而有圈
- **14 个数字输入框的数字和上下箭头糊在一起**，一个都读不出来

### 第一个：样式表的 catch-all 选择器把指示器盖掉了

```
QMainWindow, QWidget {{ background: ...; color: ...; }}
          ->
QMainWindow, QDialog {{ background: ...; color: ...; }}
```

`QWidget` 匹配**所有**控件，QRadioButton 和 QCheckBox 也在内。Win11 的 style 先把圆点画好，
这条规则的背景再盖上去，于是选中态整个消失。勾选框也被盖了，只是白勾的字形恰好露在外面，
所以「看起来正常」——Win10 下它是蓝底白勾。

换成 `QDialog` 覆盖同样那些窗口（子控件照样继承 palette），但不再碰指示器。

**代价：那条 catch-all 顺带还是唯一给另外两类控件上色的规则。** 删掉之后下拉列表变成
深底近黑字（亮度差 183 -> 26），两个 QDoubleSpinBox 变白底。补两条：

- `QDoubleSpinBox` 加进输入控件那条规则（**它不是 QSpinBox 的子类**，所以原来就没被匹配，
  只是被 catch-all 兜住了）
- `QComboBox QAbstractItemView` —— 下拉列表是独立的顶层控件，上面两条都够不着它

### 第二个：spinbox 的箭头从一列变成并排，chrome 从 28px 涨到 58px

| | 箭头布局 | 单边 chrome |
|---|---|---|
| `windowsvista`（Win10） | 一列 16px 上下叠 | 28px |
| **`windows11`** | **两个 24px 左右并排** | **58px** |

14 个框全部写死在 36–72px，不够。更糟的是 `SC_SpinBoxUp` 在框太窄时返回**负的 x**，
箭头直接画在数字上——所以屏幕上是糊成一团，不是整齐截断。

新增模块级 `_fit_spin()`，删掉 14 个 `setFixedWidth(常数)`。

**Qt 自己给的两个数都不能用：**

| 问法 | 答案 | 实测 |
|---|---|---|
| `sizeHint` / `sizeFromContents` | 86 | 虚报 +28 |
| `SC_SpinBoxEditField` 推算 | 34 | 少报 -24 |

少报是因为编辑区只扣掉了并排两个按钮中的**一个**。所以 `_fit_spin` 的做法是：拿编辑区的
答案，**检测到并排时（`up.x() != down.x()`）把漏掉的那个按钮加回来**。

交叉验证（宽度扫描 + 像素比对）：`windows11` 58（实测 58）、`windowsvista` 27（28）、
`Fusion` 24（26），差的 1–2px 落在 6px 可读间隙里。**没有写死任何常数**，换 DPI 或
主题会跟着变。宽度按各自**能显示的最宽值**算，不是当前值——否则 Bins 现在是 120，
调到 300 又糊。

14 框合计 695 -> 1132px。最宽那行（Indicators）1277px，窗口最小宽度地板 1391px，
**溢出 chevron 不可达，余量 114px**。

### 复核时改掉的四处

1. **`setMinimumWidth(widest + 16)` 量的是一个界面从来没处于过的状态** —— 它在
   `_build_toolbar` 末尾算，既在样式表之前、也在 `_fit_spin` 之前。抽成
   `_set_toolbar_width_floor()`，fit 之后重算一次。这是整个改动最脆的一处：它现在
   只是碰巧比需要的大 114px，而这个余量的符号正是被这次改动翻过来的。
2. **`_fit_spin` 的 docstring 理由写反了** —— 写的是「polish 之前量会少 10px」，
   实测是**多 18px**（无样式表 100 / 有 82）。顺序对，理由错。
3. **`max(texts, key=len)` 按字符数挑最宽** —— 带 prefix/suffix 或比例字体时长的不一定更宽。
   改成按 `horizontalAdvance`。
4. `QToolBar` 的 chevron 在这个 Qt 版本上**确实会出现**（1270px 出现、1277px 不出现）。
   源码里「chevron 不可靠」那条注释至少在这个版本上不成立。

### 测试

新增 `tests/analysis/test_spin_fit.py`，12 个，**全部是性质断言，不含任何像素数值**
（箭头 x 不得为负、最宽文本必须让开箭头、每个框都被 fit 过、输入控件亮度差 > 60 且底色够深、
地板必须等于 fit 之后的最宽行）。全仓 **1773 -> 1784**。

变异测试 8 点 6 中。**两个存活，而且是真的测不到**：测试跑在 offscreen = Fusion = 箭头堆叠，
**并排那条分支永远走不到**，而「并排补偿」和「按宽度挑最宽文本」只在并排时才咬人。
这两件事写进了测试文件的 docstring。

同理，指示器被盖掉这件事在 Fusion 下也不复现（圆点照样画得出来，只是灰的），所以那一半
改成在**样式表层面**断言：没有任何规则用 `QWidget` 选择器画背景。

### 没做的

同一个 bug 的其余部分还在别的窗口里，`_fit_spin` 目前是 `trade_viewer_qt.py` 的私有函数：

| 文件 | 情况 |
|---|---|
| `liq_hm_window.py` | **12 个 spinbox 差 44–52px**，没有窗口级样式表，比主窗口当初还严重 |
| `dom_window.py:342` | 仍带 `QWidget` catch-all，**指示器问题原样存在**；3 个 spinbox 差 24–31px |
| `multi_vp_window.py` | 3 个，差 40–42px |
| `replay_trainer.py` | 3 个疑似（推算，没构造那个窗口验证） |

另：全部验证在 96 DPI / dpr 1.0 单一配置下做的，125%/150% 缩放和跨 DPI 拖动没测；
`setFixedWidth` 不会在运行中字体变更时重算。

## v0.89.7 - 逐笔面板的重绘搬到定时器上，顺手修掉 DCVD 的 UnboundLocalError (2026-11-12)

报告是「鼠标在主图移动时经常出现卡顿」。**卡的是横扫，不是垂直移动**，而且是周期性的——
默认 9.97 像素一根 bar，每跨一根就重建一次右侧逐笔面板。

### 先否掉的几个猜测

- **不是「鼠标事件没限频」。** pyqtgraph 自己就有 `'mouseRateLimit': 100`
  (`__init__.py:41`)，scene 在 emit 之前就丢事件，仓库里没有覆盖它。实测连发 10 个
  鼠标事件，handler 只跑 1 次。加 `SignalProxy` 只会把 100 降到 60，再给十字线
  加一层延迟。`trade_viewer_qt.py` 那条注释里的 *on every mouse-move event* 本来就
  不准确（scene 先丢过一遍），顺手改掉了。
- **不是两条 profile 同步线。** 横扫时 y 不变，而 `InfiniteLine.setPos` 第 252 行
  `if self.p != newPos:` 才动——实测 y 不变时两条线合计 **2.3 µs**，不触发任何重绘。
- **不是 DOM/热力图同步块没被 bar 守卫保护。** 实测只值 10 µs，而且
  `DomWindow.pin_timestamp` 的相等检查在 `_refresh()` 之前，同 bar 根本不查库。

### 实际做的

`_draw_tick_profile` 单次 **5.16 ms**（order-flow，med；net 5.30、vp 5.39）。scene 把
被接受的鼠标事件间隔撑到 ≥10 ms，而 ~1000 px/s 的横扫在这段时间里走过的距离超过
一根 bar 的 9.97 px —— 所以几乎每个事件都跨 bar。事件率的天花板就是上面那条
`mouseRateLimit=100`，所以改动前的绘制率是 **63–100 次/秒**，合成台架上对应
**GUI 线程 33–52% 的时间在画这个面板**。

改成单发定时器：handler 只把目标 bar 存进 `_pending_profile_idx`，
`_PROFILE_COALESCE_MS = 16`（一个 60 Hz 帧）后由 `_on_profile_timer` 画。
**62 次/秒只是名义上限**：真实节奏是「16 ms + 5.16 ms 阻塞绘制 + 等下一个被接受的事件」，
合成台架实测 **32–44 次/秒，GUI 占用降到 16–23%**。

**绘制代码一行没动** —— 面板里五处 `clear()`、图元复用、brush/brushes 的陈旧状态问题
全部回避掉了，现有测试一个都没红。

三条性质是这个改动安全的前提，各自都有测试，因为各自的失败模式都比原来的卡顿更糟：

1. **定时器不得在运行中重新装填。** `QTimer.start()` 对已激活的定时器会重置倒计时，
   连续移动时重新装填等于**永远不触发**，面板会停更到手停下为止。
2. **后续移动要跟「已排队的 bar」比，不只是跟屏幕上那根比。** 扫出去再扫回来时，
   屏幕上那根仍等于 `_last_hover_idx`，不这样比的话过期的排队值会赢，面板停在
   光标已经离开的 bar 上。
3. **空队列触发必须什么都不画，触发后必须清空队列**，否则下一次触发会重画光标
   早就离开的那一根。

### 顺带修掉的崩溃

`_on_indicator_toggle` 里 `code` 只在 KD、CVD、A/D 三个分支里赋值，却被第四个
（DCVD）分支使用，三个都关、DCVD 开着时抛 `UnboundLocalError`。出厂配置
（`config/viewer_qt.toml`：`kd=false, cvd=true, adi=false, dcvd=true`）**只要取消勾选 CVD
就踩中**，不用先关三个。

异常从 Qt 槽里逃出去，但 `import pyqtgraph` 换掉了 `sys.excepthook`，所以进程不死，
只打一条 traceback。抛出点在 `self._plot_dcvd.setTitle(...)`：**它之前** KD/MAVOL/CVD/A-D
四行的可见性已经切完了，失效的是 DCVD 行本身、heatmap/OB 两个 legend、
`_ob_max_count`/`_fvg_min_pct` 的 enable 和收尾的 `_redraw()`。把那次读取提到函数开头。

### 测试

新增 `tests/analysis/test_hover_coalesce.py`，18 个，驱动真实控件（离屏）。

7 个预设变异点全部被杀：定时器重启式装填、只跟屏幕上那根比、不清队列、
定时器改成重复触发、handler 恢复同步绘制、间隔拉到 100 ms、`code` 挪回 KD 分支内。

复核时又找到**两个存活的**，各补了一个测试：① 把 `timeout.connect` 那行删掉——面板
永远不更新，原来 16 个测试全绿，因为每个测试都是手工调 `_on_profile_timer` 的；
② 真实绘制不再写 `_last_hover_idx`——唯一依赖它的测试自己把这个值喂了进去。
这不是穷尽的，只是这 9 个点有覆盖。

全仓 **1755 → 1773**。

### 还没做的

图元复用（`clear()`+新建 → `setOpts`）实测能把单次 draw 再压 **61%**（5.16 → 2.00 ms），
但它要同时改掉面板上**五处** `clear()`，漏一处就是面板永久空白；还要处理
`brush`↔`brushes` 的陈旧状态（会在 paint 期间抛 `IndexError`）、`_draw_tick_vp` 的
提前返回会从「空白」变成「显示上一根 K 线的数据」，以及三个现有测试文件。
先看这一版的体感再决定。

## v0.89.6 - gamma 出厂值改回 5.0，并把钉死这个选择的三个测试改掉 (2026-11-11)

v0.89.4 把 gamma 从 5.0 改到 1.0，理由是「每翻一倍等亮度」。在屏幕上两种都看过之后，
**选择 5.0**。这是显示偏好，不是测量结论，所以改回来。

代价没有变，仍然是实测的，注释里照写：1.0 是对数线性的，任何量级翻一倍都买到同样的
12.7/180 亮度；5.0 在底部只有 4.3、顶部 45.9，**约 10 倍偏向大单**，最差的 12 分钟窗口里
有 19% 的非零格 alpha ≤ 4（看不见）。换来的是一张更暗、对比更强、只有厚档发光的图。

有一条值得记住：**这不只是观感**。`_draw_wall_labels` 用 **gamma 之后**的亮度挑候选，
所以这个值会改变**哪些墙拿到文字标签**（数量不变，硬上限每侧 4 个）。

### 三个测试改了，没有静默失效

v0.89.4 加的测试里有三个断言「出厂 gamma 必须是对数线性的那一档」。那是一个**设计主张**，
现在被推翻了。把它们**改写**而不是删掉：

- **机制测试原样保留** —— γ1 平坦、γ5 偏顶，两条都还是真的，也还是实测的。
  配置注释里的说法因此仍然被钉着，选择保持知情。
- 去掉的是「出厂值必须是平坦的那个」。换上三条**无论设成多少都得成立**的性质：
  1. 出厂值必须落在滑块够得着的范围内（配置值超出控件范围 = UI 里撤不回来的陷阱）
  2. **toml 和兜底值不许分叉** —— 这正是之前变异测试里唯一存活过的那个点
  3. **中位档位必须看得见**（alpha > 40），而且**在 γ1 和 γ5 两端都要成立**，
     免得这条靠「出厂值恰好是宽松的那个」混过去

第 3 条顺带修掉我自己测试里的一个毛病：原来那个「典型档位可见性」用的参考值是合成的
500,000 股，比真实 p99（修好的网格上 17,486 股）高一个量级，等于在问一个屏幕上不存在的
问题。现在用真实参考，中位 bin 取 2,110 股——**在这个参考下 γ5 也能让中位档位保持可读，
这才是这个偏好负担得起的真正原因。**

变异测试 7 点 7 中（M4/M5 现在测的是两处出厂值分叉）。全仓 **1754 → 1755**。

## v0.89.5 - 看跌失衡竖条从酒红改成浅粉，它本来有一半看不见 (2026-11-11)

报告的原话是「卖方 imbalance 的酒红色看不清楚，和红色的条带对比度不够」。量了一下，确实如此，
而且是个**不对称**：

| 标记 vs 它自己那层热力图（最亮处，alpha 180） | OKLab ΔE ×100 |
|---|---|
| 多头 Lime A200 `#b2ff59` 对 teal 带 | **37.4** |
| 空头 Pink A200 `#ff4081` 对红带 | **15.7** |

看跌标记的分离度**不到看涨标记的一半**。原因是 `#ff4081` 和 ask 层的 `#ef5350` 同属红系、
亮度也接近，只差色相。更糟的是红带越亮它越糊（暗处 44.2，亮处 15.7），而**失衡恰恰最容易
出现在挂单最厚、也就是带子最亮的地方**。

改成 **Pink 100 `#f8bbd0`**：保留「粉 = 看跌」的语义，但靠**亮度**而不是色相跟红带拉开。
ΔE **15.7 → 29.5**，离多头 lime 还有 26.2，不会混。

两个分离度更高的候选被排除，理由不是好看不好看：

- **白色（43.1）** —— 已经是价格线、十字线和墙标签的颜色，白竖条会被读成价格线的一部分。
- **黄色（39.7）** —— 离多头 lime 只有 **11.5**。多空是唯一绝对不能混淆的一对，这个数不够。

### 测试

新增 `tests/analysis/test_liq_hm_marker_contrast.py`，7 个。钉住的是性质不是常量：

- 每根竖条对**它自己那层**热力图的 ΔE 下限（20）
- **两者不能相差太远**——这次的缺陷是不对称，所以不对称本身也被钉住（弱的那个不得低于强的一半）
- 多空两根之间 ΔE ≥ 15
- 两根都不能撞上白色（价格线/十字线/墙标签）或紫色（iceberg）
- **图例的色块必须等于真正画出来的颜色**

最后一条是针对这个仓库反复出现的一类缺陷：代码画着浅绿和粉，文档却说了几个月的「蓝色竖条 /
橙色竖条」。顺带把 `doc/ORDER_FLOW_GUIDE.md` 10.2 和 `README.md` 里那段话改对了。

把旧颜色放回去，7 个测试里 3 个失败（对比度下限、不对称、图例一致），不是摆设。

全仓 **1747 → 1754**。

## v0.89.4 - 热力图：一个格子装不下的量不再被丢掉，gamma 回到 1.0，MinVol 不再污染失衡检测 (2026-11-11)

三处独立的缺陷排在同一条链路上，每一处都在下一处能帮忙之前先把画面弄坏了。

### 1. 格子是覆盖不是累加（最要紧的一条）

`_paint_column` 对每个价位做的是 `grid[col, p_bin] = volume`。但**一个价格 bin 比一个
tick 宽**——价格带至少是 mid 的 ±1%，再除以 `n_price = 100`，SOXL 上实测中位 **2.76 分钱**，
而 tick 是 1 分钱。所以一个 bin 通常装着 2–3 个盘口档位，**谁最后被写入谁就独占这个格子**。

23 个交易日实测（改前）：

| | |
|---|---|
| 非零 bin 里装了不止一个档位的 | **90.1%** |
| 画出来的股数 / 带内真实挂单股数 | **39.0%** |
| spearman(显示, 真实) | **0.612** |
| 被画小一半以上的格 | 66.0% |

秩相关 0.61 是这里唯一要紧的数字:**这是排序错误,不是缩放**,后面任何归一化都救不回来。

改成 `+=` 之后在 20 个窗口、716,255 个非零 bin 上复测：每格比值 p10 = p50 = p90 = **1.0000**，
带内股数比 **1.0000**，秩相关 **1.0000**，被画小的格 **0.00%**。

`+=` 的安全性查了三条路径：`_paint_column` 开头把整列清零，所以重绘同一列不会累计；
回放路径喂进来的是 `bucketed_snapshots` 每桶 `MAX(rowid)` **一张**快照，不会把一桶叠成一列；
7 天 2143 万行里重复 `(ts, side, price)` **0 行**，所以 `+=` 只会把**不同价位**加进同一个 bin。

**仍然存在、这次没碰的**：整个可见盘口有 **8.1% 的量落在价格带之外**，从来没被画过。
那是 `_near_touch_cutoff` + ±1% 带宽的设计后果，不是 bug——但「热力图显示的就是盘口上的量」
这句话只在带内成立。

### 2. gamma 出厂值 5.0 → 1.0

`norm ** gamma` 之后才施加硬截断和四段色带的分段点。log 刻度存在的理由只有一个：
**每翻一倍拿到同样的亮度增量**，而 gamma ≠ 1 正好把它花掉。

在修好的网格上实测（满量程 180）：

| 该量级 | γ=1.0 | γ=5.0 |
|---|---|---|
| 100 股 | 12.7 | 4.3 |
| 1,000 股 | 12.8 | 19.5 |
| 10,000 股 | 10.3 | 45.9 |
| alpha 中位 | **139** | 49 |

γ=1 在各量级恒定 12.7；γ=5 偏袒顶部约 10 倍。两组互不重叠的日子上，
非零格落进 alpha 10–175 可分辨区间的比例 **96.6% / 96.7%**（γ5 是 92.8% / 91.1%，
最差的那张图只有 70.0%）；alpha ≤ 4 的隐形格 **0.0%，132 张图张张为 0**。

**滑块范围保持 0.2–10.0**，没有收窄：toml 从不写回，每次启动都复位到 1.0，
一次临时实验不会变成永久默认。

`norm < 0.02` 那条硬截断现在等于不存在（阈值 0.2 股，最小档位 1 股），不用动。
四段色带终于罩住了真实分布——中位 bin（2,110 股）落在第三段，γ5 时它还卡在第一、二段之间。
但这条改善**只有切到合并视图才看得到**，出厂的 `bid_ask = true` 走单色路径，只有 alpha 在编码。

### 3. MinVol 不再喂给失衡检测器

`_min_vol_spin` 是热力图的显示滤镜，却同时被传给 `detect_stacked_imbalance`，
在那里它的含义完全不同：**低于阈值的档位被从列表里删掉，下面的档位整体上移一个 rank**，
于是 rank k 不再表示「离触碰价第 k 档」，而**按 rank 配对**这件事的全部前提就是它。
再往上走，某一侧档数不足 `max_depth` 时触发零填充，缺失的 rank 按 0 量算，
除出无穷大比值，记作完全失衡。

两次实测（SOXL RTH，5 秒一张，7 天 / 1 天）：

| MinVol | 0 | 500 | 1000 | 2000 | 3000 |
|---|---|---|---|---|---|
| 7 天 | 16.8% | 5.2% | 4.5% | **37.2%** | — |
| 1 天 | 4.5% | 1.7% | 0.4% | 2.1% | **43.1%** |

形状一致、**拐点不一致**——取决于当天盘口有多深。这正是问题所在：这个控件是非单调的，
而且转折点会移动，用户不可能从旋钮上预见。现在检测器拿到的是 `min_vol=0.0`，
每一档都按真实量参与；**检测器自己的 `min_vol` 参数保留**，只是不再接那个显示滤镜。

### 顺带

- `_draw_simb_markers` 的 docstring 写着「Opacity encodes mean_ratio strength」，
  但 `mean_ratio` 解包后从未使用，画笔是常数 220。删掉这句假话。
- `detect_stacked_imbalance` 的 docstring 把「整侧档数不足」和「被 min_vol 过滤掉」
  混为一谈，加了限定。
- `doc/ORDER_FLOW_GUIDE.md` 11.1 的 Gamma 范围 0.2–5.0 与代码 0.2–10.0 不符，已对齐。

### 撤回上一轮的三个数

v0.89.4 的审查过程中，上一轮报给我的「MinVol=500 时 57.6% 的档位被读成空档、
触发率翻倍到 30%」被证明是**向量化复制品的行为，不是仓库里这个检测器的行为**——
真检测器是 `continue`（删掉），不是置零。决定本身（传 0.0）是对的，证据内容换了。

同样，「γ5 下 13.4% 的非零格隐形」是在**失真网格**上算的；`+=` 修好之后
γ5 自己就降到 2.5–4.0%。gamma 改成 1.0 的理由因此**换成了「每翻一倍等亮度」这一条**，
它在修好的网格上复现得出来。

### 副作用：墙标签

`_draw_wall_labels` 用 **gamma 之后**的亮度 < 0.05 挑候选，所以 gamma 会影响标签内容。
实测：过闸的 bin 从中位 26 升到 29，但**实际画出的标签数不变**（每侧中位 2，上限由
`len(placed) >= top_n + 2` 硬限在 4）。变的是挑中了谁——标签集合完全一致的只有 32%，
动的主要是 "brightest" 那一条（`mean(norm**γ)` 里 mean 与幂不可交换）。
γ1 下的「最亮」= 这一行整段时间里亮了多久，正是该函数 docstring 自己说它想要的意思。

### 测试

新增 `tests/analysis/test_liq_hm_grid_fidelity.py`，25 个。全仓 **1722 → 1747**。
变异测试 7 个点 7 个被抓（首轮 `viewer_config` 的兜底 gamma 存活过——toml 带这个键时
兜底根本走不到，已补测试）。

### 还没做的

- 买卖两张图仍各算各的 p99 参考，「哪边更厚」在约 1/3 的窗口里读不准。
- 参考值仍逐窗口重算，同一个 5,000 股档位在不同 12 分钟窗口亮度不可比。
- 堆叠失衡这个覆盖层本身没动。它被 `log(bid0/ask0)` 一个数压过（同事件率下
  +0.454 vs +0.303 bps）、中位寿命 1 秒、幅度约 1/17 个价差。这次只是把 MinVol 的
  污染摘掉——它现在**干净地**显示一个信息量很小的东西。

## v0.89.3 - 热力图吸收气泡的默认 MinΔ 提到 6000 (2026-11-11)

默认阈值 `absorb_min_vol` 从 **500 提到 6000**，两处同步：

- `config/viewer_qt.toml` 的 `[liq]`（实际读的那份）
- `analysis/viewer_config.py` 的 `_DEFAULTS`（TOML 缺键时的兜底）

只改默认值，气泡的检测和绘制代码一行未动。滑块范围仍是 10–100,000，
手调随时生效；没有 QSettings 之类的持久化，TOML 是唯一来源，
所以每次开窗都从 6000 起。

**这个阈值是按列算的**（`liq_hm_window.py` 自己的提示：「MinΔ is per column,
so raise it for wide buckets」）。默认 `col_secs = 1` 时它是**每秒**净 delta 的
门槛，6000 在一秒列宽下相当严，气泡数量会明显少于在 10s/30s 列宽下的同一数值。
这条是提醒，不是缺陷。

没有测量支撑「6000 比 500 更准」——`project_absorption_inverted` 记的结论仍然成立：
吸收标记单独看没有边缘。这次只是把默认档位调到他要的位置。

## v0.89.2 - 逐笔分桶搬进 SQLite，一天的峰值从 925 MB 降到 148 MB (2026-11-11)

### 先撤回 v0.89.1 里两个错的数

v0.89.1「遗留」一节写的 **「一个逐笔日约 170 MB」和「这个缓存填满就是 ~2 GB」
都不成立**，由它们推出的结论一并作废。

错因是量尺坏了：当时那个 `rss_mb()` 用 ctypes 调 `GetProcessMemoryInfo` 没设
`argtypes`/`restype`，**静默返回 0**。打印出来的 "RSS delta 0.0 MB" 就在眼前，
被当成分配器复用糊弄过去了，于是全部内存论断只剩下一个 deep walk 支撑，
而 deep walk 在这个场景**低估 4 倍**（它只数对象自身，不含 pymalloc 的 arena）。

改用 `psutil` 实测（US.SOXL 2026-11-06 1m offex，204,890 价位，两轮复现到 ±1 MB）：

| 口径 | MB |
|---|---|
| deep walk payload | 109.8 |
| **真实常驻（旧加载器）** | **448.7** |
| v0.89.1 写的 | ~~170~~ |

12 槽实测约 1.26 GB，不是 2 GB；而且**第 3 天起每槽只再加 8 MB**，前两天就是高水位。

更要紧的一条：`config/viewer_qt.toml` 的 `range = "1d"`，而 **最新一天按设计永不入
缓存**（`load_tick_days` 的 `if fresh and not is_newest`）。**默认档位下
`_tick_day_cache` 是空的**，围绕它做的淘汰策略实测释放 0.0 / 5.6 MB。
真正的大头不在缓存里，在加载过程本身。

### 改了什么

`_query_ticks` → `_size_thresholds` → `_bucket_ticks` 这条链删掉，换成
`_query_tick_bins`：两条 `GROUP BY`，分桶、分方向、分 S/M/L 全在 SQLite 里完成。

旧路把窗口里**每一笔**读成 Python 对象再求和——SOXL 一天 **133 万行**，
约 861 MB 的 dict / str / datetime，建出来只为加起来然后丢掉。而
`load_day_live` 在桶数翻倍时全量重读（`_LIVE_RELOAD_GROWTH = 2.0`，一个交易日
**约十次**），所以这个峰值反复出现，进程的工作集就是这么钉上去的。

| 一天（2026-11-06 1m offex） | 旧 | 新 |
|---|---|---|
| 常驻 | 448.7 MB | **144.3 MB** （−68%） |
| **峰值（超基线）** | **924.6 MB** | **148.1 MB** （−84%） |
| 热盘加载 | 7.4 s | **8.7 s** （+1.3 s，+18%） |

内存两边各量三轮，抖动 ±1 MB。时间那一行取交替六轮的结果（2026-11-04 上是
+1.2 s / +14%），**只在热盘成立**——冷盘下这个差值被 I/O 完全淹没，不要引用
任何「冷盘更快」的对照：那种比法里新的一轮总跑在旧的后面，页缓存已经被捂热了。

这 1.3 秒不在 GUI 线程上（`load_tick_days` 跑在 `DataFetcher` worker 里），
落点是换标的、换周期、Range 调整，以及 live 的全量重读——后者一个交易日约十次，
期间实时图的刷新间隔从约 7.5 s 变成约 9 s。

- 场外买卖在 `tick_mid.db` 里单独聚合，再按 (桶, 价位) 加回去。**不用 ATTACH**——
  那会把侧文件的锁放进每一次逐笔读的路径（`TickMidStore.load` 不这么做也是这个
  原因）。这和原来的逐行 join 等价需要**两个**前提，代码里都没有强制：
  (1) 被签名的那笔是 NEUTRAL；(2) **每条侧记录背后都有一笔成交**——孤儿记录会落到
  同 (桶,价位) 的别的成交上被多算，而旧路是**从成交出发**去查侧表的，天生不会有孤儿。
  两条都成立，因为 `scripts/classify_ticks.py` 只签它读到的 NEUTRAL 成交；钉住第 (1)
  条的是 `tests/scripts/test_classify_ticks.py::test_a_tagged_print_is_never_touched`。
  真库上核过 6 个 code/day：**1,920,270 条侧记录，全部 NEUTRAL，0 孤儿**。
- 一次加载用了 3–4 个读事务（计数、两个序统计量、聚合、last_ts），旧路只有 1 个，
  所以它们可能看到正在被写入的 tape 的不同状态。**接受而不修**：表只增不减，
  last_ts 偏大会被下一轮的整桶替换自愈。
- SQL 的列**从 `_new_tick_bin()` 直接推导**（`_BIN_KEYS`），不是手写常量，两边没法跑偏。
- `_bucket_sql` 把 `candle_start` 的三个分支都实现了，含 240 分钟和 1440 分钟。
- 阈值走**命名参数**绑定，不拼字符串：`inf` 拼进 SQL 会被当成列名。
- 结果**按游标边读边建**，不用 `fetchall()`——同时攥着 20.5 万个结果元组和它们
  变成的 bin，白搭约 46 MB 峰值（实测 190 → 144 MB）。

### 正确性

和被删掉的那套实现**逐格对照**，跑了两轮（中间改过一次读法）：

```
2026-11-06  1m / 5m / 4h / 1d   offex=True
2026-11-06  1m                  offex=False
2026-11-05  15m / 30m / 1h      offex=True
2026-11-08  1m / 1d             offex=True   （薄日）
2019-01-02  1m                  offex=True   （两边都空）
```

**9 个配置、3 个真实交易日，逐格 0 差异**，桶键、阈值、last_ts 也全等。
（格数算出来是 1850 万，但别拿那个数当功效：绝大多数格子是结构性的零，
真正独立的是这 9 个配置。）4h 和 1d 此前没有人核对过。

另外补了一条**真实逐笔上的增量读**：整日加载 → 冻结阈值 → 从桶边界重读 →
整桶替换。`verify_sql_agg.py` 只跑整日窗口，而 `test_tick_incremental.py`
把 `_query_tick_bins` 整个 monkeypatch 掉了，**所以这条真正的生产路径此前
从没在真实数据上跑过**。2026-11-06 的 1m/5m/15m、三个不同切点，与一次性加载
0 差异；边界桶确实重叠了恰好一个（837+601 → 1437），说明这条路真的被走到了。

### 测试

被删掉的那套实现**原样留作参照物**：`tests/analysis/_tick_ref.py`（仓库里
`test_bar_flow_offex.py` 已有的做法）。新代码唯一的规格就是「旧代码做了什么」，
手写一条断言去描述它只是复述，不是那个东西本身。

新增 `tests/analysis/test_tick_sql_agg.py`（87 项，tmp_path 里自建库，schema 取自
生产的 store 而不是抄一份 DDL）。`test_tick_incremental.py` 的接缝换成新签名，
原有 11 项一字未动、新增 1 项。全仓 **1634 → 1722 passed（+88）**。

变异测试 **35 个点，33 个被抓**。存活过的都是真缺口：

- **侧文件不存在时的那句 `exists()` 守卫去掉，测试全过** —— `mode=ro` 打开不存在的
  文件抛的是 `sqlite3.Error`，被同一个 except 吃掉，**数字一模一样**，只有日志不同。
  没跑过分类器的机器上那行会在每次加载每一天时打一遍。
- **没有任何测试管过增量读是否沿用冻结的 S/M/L 边界。** 原有的
  `test_totals_match_a_full_load_exactly` 比的是 buy/sell/neutral **总量，总量看不见
  分档**；边界被重新推导的话总量分毫不差，而 tick profile 上那三根柱子的含义
  从一次刷新到下一次悄悄变了。
- **`_sql_thresholds` 的 lerp 分支也是空过的。** numpy 的插值在 `t ≥ 0.5` 时换公式，
  这边第一版恒用一支，约 1.5% 的情况差 1 ulp（近穷举 7866 万组，**76 组会翻一档**，
  约百万分之一，真实稠密日够不到——相邻序统计量基本相等，两式都精确）。
  补上分支之后，**两个针对它的变异点仍然全部存活**：原有的 `==` 断言全靠固定 seed
  侥幸。现在的用例是搜出来的——n=6、成交量 `[1,1,14,15,15,15]`，朴素式给
  9.450000000000001、numpy 给 9.450000000000003——并且带一条守卫断言
  「这组输入仍然能区分两支」，免得哪天它悄悄退化成空过。

剩下 2 个存活判定为**等价变异**，不为它们造测试，两个都经独立复核确认：

- 把桶键缓存的查找键换成价位：`seen` 的键恒为 str，float 查 str 跨类型不可能命中，
  于是每次重算，**算得完全正确只是慢**（缓存本就行为中性）。顺带量出来这个缓存
  **值 1.47 s**（87 ms → 1559 ms，17.9 倍）——没有它，这次改动的时间代价要翻倍。
- 把整桶替换改成按价位合并：重读从桶边界开始覆盖整桶，`fresh ⊇ old`，必然同值；
  真实逐笔上也对照过，0 差异。要注意这是个**不变量而不是定理**——它依赖「逐笔只增
  不删且窗口 end 不变」，中途 prune 会打破它。

### 还没做

- **列式的 bin**（144 → 约 45 MB，再 8 倍）要动 5 个渲染路径和 4 个生产方，
  单独做。注意两个具体回归点：`_draw_tick_profile` 靠
  `"buy_s" in next(iter(pd_.values()))` **嗅探形状**，`_draw_cvd` 用的是桶的**真值性**。
- **`self._profile_cache` 持有桶 dict 本身**，只在超过 5 万条时才 clear，
  换标的换周期都不清。任何缓存淘汰方案在它面前都是空转。
- `_tick_day_cache` 的上界和淘汰策略**当正确性防护保留**，不当内存方案：
  `sorted(cache)[:-12]` 跨 code/tf 时按字典序丢是错的，但改掉**省不回内存**。
- 时间 +1.8 s/天。把列式结果按列存成 `.npy` 再 `mmap_mode='r'` 能还回来，
  并且常驻会变成 file-backed；**不要用 `np.savez`**（实测读 609 ms）。

### 口径

只有 SOXL 有可用的逐笔历史，「MB/天」没法外推——各日价位数 168k–371k，
单日数字本身摆动 ±50%（11-05 是 264 万行，11-06 是 133 万行）。
Qt 那边占多少不在这些数里（全程离屏无窗口），所以报的是**下界**。

---

## v0.89.1 - 一帧的开销砍掉三分之二，安静盘几乎不耗 CPU (2026-11-11)

### 实测（同进程同帧前后对照，不是分项相加）

SOXL 2026-11-06 真实逐笔，204,890 个价位，4321 根，默认叠加层：

| | 改前 | 改后 | |
|---|---|---|---|
| `_render`（vol 关，默认） | 150.3 ms | **47.5 ms** | −68% |
| `_render`（vol 开） | 182.8 ms | **61.2 ms** | −67% |
| **安静盘**每次推送 | 10/10 重绘，166.8 ms | **0/10 重绘，0.24 ms** | |
| 活跃盘每次推送 | 10/10 重绘，151.5 ms | 10/10 重绘，**65.4 ms** | −57% |

按一次推送/秒折算占空比：安静盘 **16.7% 一核 → 0.024%**，活跃盘 **15.2% → 6.5%**。
全部离屏，是**下界**；但前后同进程同帧，偏向同向抵消，所以比值比绝对值可信。

### 改动

1. **`_ingest_kline` 不再 bump `_tick_seq`。** v0.89.0 里那个「无变化推送不拷贝」的
   短路**一分钱都没省**——暂存成功就 bump，`_on_redraw_tick` 的 `not changed` 判断
   被架空，安静盘每秒白烧一次满额重绘。`_tick_seq` 的含义是「成交动了」，而成交永远
   值得重绘；一根 bar 值不值得，要等 `_fold_pushed_bar` 比完才知道。
2. **成交量子图加 `if self._ind("vol")` 守卫。** 那段**从来没有守卫**，而 `vol` 在
   `config/viewer_qt.toml` 里默认是**关**的——默认配置下每帧白烧约 50 ms 画一个
   没人看得见的子图。
3. **off_buy/off_sell 折进 `_bar_flow` 的增量 pass**，`_draw_cvd` 里那个循环删掉。
   原来每帧重新累加整天每一个价位（cProfile 里占 61%），而且**循环在
   `if have_off and self._ind("offex")` 之前**——关掉场外线只省了画，没省算。
4. **成交量画刷改成两个模块级常量**，不再每帧建 4321 个。**按颜色命名不按多空**：
   `red_up` 是个能点的勾选框，哪个颜色代表多头在进程运行期间会变。
5. **`_flow_cache` 加帧序号。** 现存潜伏 bug：某一帧所有要 `_bar_flow` 的叠加层
   全关时它不被调用，**那帧的桶变化永远进不了缓存**，实测静默丢失。
6. **`_retire_fetcher` 的竞态。** 线程在 `isRunning()` 和 `connect()` 之间结束的话，
   `finished` 已经发过，`_release` 永不执行——那条 worker **连同整个 klines 帧和
   逐笔 dict 钉到进程结束**。

### 为什么折进 `_bar_flow` 是安全的

不是因为「buy/sell 已经在承担同一个风险」——那个说法把保护机制说成了风险，是错的。
真正的理由是 **`_dirty_bars` 逐 bar 比对桶 price-dict 的对象身份**，而 off_* 就装在
同一个 dict 里；加载器只整桶替换，从不原地改写已交出去的桶。

`.get("off_buy", 0)` 是**承重的**：`_live_ticks` 的工厂只有 buy/sell/neutral，
实测改成下标会在实盘 Live 渲染路径上 KeyError。

### 内存

`_flow_cache` 多存两个数组 = **+67.5 KB**，相对一个逐笔日约 170 MB 是 0.04‰。
推送路径实测无泄漏：2000 次混合推送，tracemalloc 176.4 → 179.0 KB，RSS 不动。

### 遗留（未修，需单独决定）

- **`_tick_day_cache` 上界是 12 天。** 实测一个逐笔日约 **170 MB**，Range=1W 约
  **+1.1 GB**，这个缓存填满就是 **~2 GB**。这是 11-09 卡死最可能的那只手。
  按天数封顶应改成按价位总数或字节封顶。
- 成交量柱拆成两个单色 `BarGraphItem` 可再从 13.7 ms 降到约 2.7 ms，但要动
  `_vol_label` hover 和图例，且只在用户主动打开 vol 时兑现，单独做。
- `_render` 若可重入，`_frame_dirty` 这个单槽会被内层调用覆盖。**先于本次改动存在**，
  帧序号既没加重也没减轻。

### 测试

新增 `tests/analysis/test_bar_flow_offex.py`（20 项，含把被删掉的循环留作参考实现
逐值对照）、`tests/analysis/test_vol_subplot_guard.py`（11 项）。全仓 **1634 passed**。
变异测试 **21 个，零存活**。

第一轮变异 5 个存活，**全是测试的毛病**：`off_seen` 的断言算在测试里而不是驱动
`_draw_cvd`；桶消失时 off_* 的清零没测；帧里坏值那条路径没测；`_retire_fetcher`
两个方向都没测。另外写测试时自己踩了两个坑——**kline 的 time_key 是 bar 的 END**，
第一版自造桶键全落空，比的是两组全零；以及 `all()` 会在更早的列上短路，让坏值
根本读不到。都已改掉。

## v0.89.0 - 接上实时 K 线推送，主图不再等 15 秒 (2026-11-11)

### 背景

viewer 一直在订阅 K 线 SubType（`SubType.K_1M` 等）——moomoo 要求订阅后
`request_history_kline` 才返回分钟线。但**从来没有注册 `CurKlineHandlerBase`**，
所以 OpenD 推来的 bar 被 SDK 解包后直接丢掉，蜡烛只能等 15 秒一次的轮询。

实测这条推送（US.SOXL，夜盘，120 秒）：

```
pushes            : 98
gap between pushes: min 0.19s  median 0.81s  p90 2.70s  max 5.62s
正在形成的那根在更新: 95 / 98   (volume 每次都涨，close 变了 71 次)
新 bar 诞生        : 3        (到达时 V=0、C=前收)
```

重绘定时器本来就跑在 0.5 s，一次重绘占 GUI 线程 226–258 ms。**在实测的那个夜盘
窗口里，消费这条推送不增加 CPU**——那些帧本来就在画，只是画的是 15 秒前的蜡烛。

机制（也就是这句话的适用边界）：那 98 次推送里**没有一次是「无变化推送」**，95 次
volume 在涨、3 次新 bar，所以 `_tick_seq` 本来就被逐笔顶着跑，重绘帧确实本来就在
画。而 `changed` 是按对象身份判的——**一次等量推送同样会 `df.copy()` → `changed=True`
→ 强制一次 226–258 ms 的重绘**。样本里这种推送是 0 次，所以结论成立，但它依赖
「有量在走」这个体制。RTH 没有留出样本。

### 改动

| | |
|---|---|
| `_KlinePushHandler` | 模块级，不嵌在 `_start_live` 里，这样测试能驱动真货 |
| `_ingest_kline(rows, code)` | SDK 回调线程。只往 `_pending_kl` 暂存、bump `_tick_seq` |
| `_drain_pushed_klines()` | GUI 线程排干并合并，返回 `(changed, appended)` |
| `_fold_pushed_bar(df, row)` | 模块级纯函数，**承诺永不原地改入参** |
| `_follow_right_edge(...)` | 从 `_on_data_ready` 原样抽出，推送和拉取来的新 bar 共用 |

**线程**：回调线程绝不碰 `self._klines`——GUI 线程要拿着它渲染约 200 ms，fetcher
线程同时把它当 top-up 缓存读。暂存 → GUI 排干 → 重绑定，修改全在一个线程上。

**谁更新**：同一根 bar 拉取和推送都可能给一份，**用 volume 定先后**（一根 bar 内
volume 只增不减，量大的是更晚的观测），不信任任何一方的时间戳。这挡住了"每轮
Refresh 落地时正在形成的蜡烛往回跳"。

### 审查中发现并修掉的（全部由 analyzer 独立复核）

1. **致命：handler 第一行就抛异常，推送一次都进不来。**
   `CurKlineHandlerBase.on_recv_rsp` 返回的是 **DataFrame**（SDK 用自己的
   `col_list` 建的），不是 `CurKlinePush.unpack_rsp` 给它的 list。原来写的
   `if not data` 对 DataFrame 必抛 `ValueError`，而 OpenD 的推送线程会接住并
   记日志——净效果 = 改动前的行为 + 每秒约一条带 traceback 的 warning。
   现在显式 `to_dict("records")`，并补了驱动真 handler 的测试。
2. **`_fold_pushed_bar` 的强转会让进程 abort。** 原来 try 只包了 volume 的比较，
   没包写入；append 分支根本没守卫。这些跑在 QTimer 槽里，**槽里漏出异常
   = 进程 abort**。现在两个分支的强转都在守卫内，并且拒绝非有限值
   （`float("nan")` 不抛，不拦就会把 NaN 折进帧里）。
3. **1d 周期上折叠完全失效。** fetcher 把 K_DAY 的 time_key 归一成
   `"YYYY-MM-DD 00:00:00"`，推送给的是裸日期，两者永不相等；跨日时裸日期字典序
   反而更大，会 append 一行下游没人能解析的 time_key。新增 `_norm_time_key`。
4. **`int(volume)` 保护的东西不存在，而且会截断。** 推送和拉取两条路都取
   `hpVolume`（protobuf double），DataFetcher 全程没有 `astype("int64")`，
   所以生产帧的 volume 是 **float64**。去掉 `int()`，测试 fixture 也改成 float。
5. **`_last_kl_push` 会把一次向下修正永久钉住。** 它每次 fetch 落地都重贴一遍，
   没有生命终点；若某根 bar 的 volume 被交易所下修，钉住的推送会在每个
   Refresh 周期盖掉修正值。现在那根 bar 不再是帧的最后一根时就释放。
6. 加固：按位置写（`iloc`）而非按标签；append 时缺列从上一根继承而非填 `None`
   （后者会把数值列翻成 object，改掉帧的 schema）。

### 测试

`tests/analysis/test_kline_push.py`（78 项）。变异测试 **38 个，零存活**。

第一轮变异 4 个存活、第二轮 2 个存活，**全部是测试的毛病不是代码的毛病**：断言
`140.0 == 140` 等于没断言；`setCurrentText` 会触发槽进而清掉暂存，守卫在不在都过；
`_follow_right_edge` 的守卫只被间接驱动；以及**没有任何测试驱动 `_start_live` 的
注册**——删掉 `set_handler` 那行全绿，正是本次致命 bug 的同一形状。都补了。

### 遗留

- 0.81 s 这个速率只有一个夜盘窗口，**没有 RTH 的留出**。它决定"不增加 CPU"
  这句话的适用范围。
- `_draw_cvd` 每帧重算整天价位（77 ms）和成交量画刷每帧重建（35 ms）两处浪费
  未修，见下一步。

## v0.88.1 - 十字线价格标签不再被上下边缘切掉 (2026-11-09)

### 症状

光标靠近图表上下边缘时，价格标签被切掉一半甚至整个看不见。实测（451 px 高
的蜡烛图）：

| 光标位置 | 金色 SOXL 标 | 蓝色 SOXS 标 |
|---|---|---|
| 顶端 0.5% | 93% 在视野外 | 完好 |
| 中间 | 完好 | 完好 |
| 底端 95% | 完好 | 92% 在视野外 |
| 底端 99.5% | 完好 | 整个看不见 |

### 原因

`ViewBox` 把子项裁剪到自己的矩形（`ItemClipsChildrenToShape`），而 `TextItem`
**位置是数据坐标、尺寸是像素**。金标 anchor `(0,1)` 从价格往上长 19 px，蓝标
anchor `(0,0)` 往下长 19 px，所以光标离边缘不到一行高时必被切——**和缩放无关**，
盒子不随量程缩小。

同一个毛病在 OHLC 浮框上更重：那个框 **60 px 高**，而它原先的夹取只留了视野
跨度的 2%（451 px 画布上 ≈ 9 px）。留的是跨度百分比，盒子是固定像素，对不上，
而且窗口一改大两者越差越远。

### 改动

新增 `_fit_tag_y(vb, y, above_px, below_px)`：用 `boundingRect()` 量像素高度，
`viewPixelSize()[1]` 换成数据单位，再把价格夹进视野。远离边缘时**原样返回**，
所以常态下标签仍然正正贴在十字线上，只在最后十几像素里让开；打印的数字始终
是光标真实价格，动的只是盒子。

成对时**两个标签一起夹**，移同样的量。各夹各的会在底边把金标留在原地、把蓝
标往上挪——直接挪进金标里；它们是夹着那条线的一整块。

OHLC 浮框改用同一个计算，顺带先 `setText` 再定位（量的高度得是这根 K 线的
文本）。

### 遗留

同一个毛病还在六个子图读数标签上（`_vol_label` / `_kd_label` / `_cvd_label` /
`_adi_label` / `_offex_label` / `_dcvd_label`），它们各在自己的 ViewBox 里，
这次没动。

测试 `tests/analysis/test_tag_fit.py`（31 项）。变异测试 14 个全被抓，无存活。

## v0.88.0 - 拉取途中发出的请求改为排队，不再丢弃 (2026-11-05)

### 症状

拉取进行中切周期/切模式/改日期，工具栏变了而图没变，只在日志里留一行
"Fetch in progress, please wait…"。

### 原因

`_trigger_fetch` 撞上在跑的拉取就直接 return。**Live 下一个刷新周期内自己会
补上**（`_refresh_timer` 定期重发），**Historical 下永远不补**——`_stop_live()`
已经把那个定时器停了，图会一直停在旧数据上直到你再动一次。最容易踩中的
路径是 Live → Historical：`_on_mode_changed` 先停定时器、再发那个被丢掉的
请求。

### 改动

一个 bit，不是队列：撞上在跑就记 `_refetch_pending`，当前拉取 `finished`
时补发一次。期间切了几次只补一次，**补发时重新读工具栏**，看到的是你最终
停在哪，而不是回放每一步。

挂 `finished` 而不是 `ready`：`DataFetcher.run` 多处把 `error` 当警告发完继续
跑，致命时又跳过 `ready`，两者都不是每次恰好一次，只有 `finished` 是。

三条安全条件，各有测试：

1. **刷新定时器不许排队**（`_on_refresh_tick`，忙则跳过这一拍）。否则拉取
   一旦超过刷新间隔，每一拍都排一次，上一次刚结束下一次立刻开始，变成贴着
   历史 K 线限频的连续拉取。
2. **非当前 fetcher 的 `finished` 必须忽略**（发送者身份检查）。否则它会把
   正在跑的那次的 in-flight 标志清掉，补发再开第二个 `DataFetcher`——同一个
   `OpenQuoteContext`、同时原地改写 `_tick_live_state`，正是这次保留下来的不
   变量。
3. **关窗要停掉补发**（`_closing`）。

在飞判断改用 `_fetch_inflight`，不再用 `isRunning()`：Qt 是**先发 `finished`
再清那个标志**的，槽里读它是在和 worker 的收尾竞争。

### 顺带修掉的三个

- **载入复盘交易会按错误日期拉取。** 设置 combo 本身就会触发拉取，而日期是
  在 combo 之后才写的，于是它们触发的 Historical 拉取用的是**上一个**日期；
  唯一拿对全套参数的那次，恰好是被在飞判断丢掉的那次。日期改到 combo 之前写。
- **区间单选按钮一次点击发两次。** `toggled(False)` 先到，此时**没有任何一个
  按钮是选中的**，`_get_range_val()` 退回默认 `"1d"`——所以跑掉的那次用的是
  错区间，对的那次反而被丢。现在只响应 `checked=True`。
- **放掉还在跑的 fetcher 会让 Qt abort 进程**（审查带出）。`_retire_fetcher`
  比照 `liq_hm_window.py` 的做法：断开信号，线程没结束就持有引用到 `finished`
  为止。这条在改动前就存在（两处 `self._fetcher = None`）。

### 验证

`tests/analysis/test_fetch_queue.py` 21 项；14 个变异 13 个被抓。

唯一幸存的 P9（放弃 fetcher 时不断开 `finished`）是**设计上的等价变异**：
`_fetcher` 置空后，`_on_fetch_finished` 的身份检查已经会拒掉它，那行断开只是
纵深防御。代码注释里写明了这一点，没有假装它有测试覆盖。

全量 1477 passed。

## v0.87.2 - 切周期后自动归位不再被中途的重绘吃掉 (2026-11-05)

### 症状

切换时间周期后画面不回正，必须手动点 Home（⌂）才看得到图。

### 原因

自动归位每换一张新图触发一次，判据是 `chart_key`，而它**整个读自工具栏**：

```python
chart_key = (code, tf, date_str)
```

工具栏先动。选中 5m 的瞬间 combo 就变了，K 线还是旧的 1m——要等拉取回来。
而 Live 模式下重绘定时器每一两秒重画一次：**那一次画的是旧柱子、带的是新
周期**，于是把「5m 已归位」记了账。真正的 5m 数据到达时 key 一比相同，
不归位。

不是「位置偏一点」：`_reset_view` 顺手设的 `setLimits(xMax=n+5)` 用的也是
旧根数，1m 390 根对 5m 78 根，图会整个落在视野外且**拖不回来**。

### 改动

key 改成**正在画的那批柱子的身份**，由 `_on_data_ready` 从拉取结果记下
（worker 本来就回传 `code` / `tf` / `date_str` / `historical`）：

```python
self._klines_key = (code, tf, date_str, historical)
chart_key = self._klines_key
```

中途那次重绘画的是旧柱子、带的就是旧 key，骗不到新数据那一次。
换标的（`_code_edit` 同样是工具栏）是同一个毛病，一并修好。

`historical` 在 key 里是审查带出来的：Historical 是多日回看、Live 是单
日，标的/周期/日期三项可以完全相同而根数差几百，少了这一项，
Historical → Live 这条路照样被吃。

### 验证

`tests/analysis/test_tf_switch_view_reset.py` 6 项，含两条反向的（普通重绘
不许归位、实时多出一根不许归位，否则会跟手动缩放打架）；6 个变异全部被抓，
无幸存，其中 N1 即是改回读工具栏；全量 1456 passed。

### 已知未改

`_trigger_fetch` 在已有拉取在跑时直接返回（只打一行 "Fetch in progress"），
所以拉取途中切周期不会重新拉，combo 变了图没变。症状不同，未并入本次。

## v0.87.1 - 热力图价格带重建后从库里补回整窗，连泡泡一起 (2026-11-05)

### 症状

盘中突然整张图清空，只剩两分钟数据。2026-11-05 SOXL 开盘四分钟内发生两次：
09:31 `too_wide`（带宽 7.36 → 1.57），09:34 `touch_outside`（56.52–57.63 →
55.30–56.90）。重启窗口能把图找回来，干等不行。

### 原因

和交易时段无关，`liq_hm_window.py` 里没有任何按时段重绘的逻辑。清空来自
`_maybe_init_price_range` 的价格带重建——分箱尺寸变了，旧列必须丢。问题在
它丢完之后什么都不做：启动走数据库预填充（0.37 秒填满整窗），**重建不走**，
只能靠实时推送一秒一列重画，默认窗口要 12 分钟。「重启就好」正是这个差别。

### 改动

重建后排一次预填充，和启动同一条路：

- `_clear_columns()` / `_start_prefill()` 抽出来，重建和启动共用
- 600 ms 去抖：开盘连续重建只花一次查询
- 去抖期间停掉列定时器，省掉会被重填覆盖的列
- `_on_bulk_ready` 落地前先清列，并用 `_in_bulk_fill` 挡住它自己那次定带宽
  触发的重建，否则每次重填触发下一次

### 补回的泡泡

第一版重填出来的历史列没有 aggressor 泡泡。`_load_absorb_ticks()` 用
`_absorb_last_ts` 决定查整窗还是查增量，清列时只清了 tick、没清这个高水位，
于是它只要「比现在更新」的 tick——而重填画上去的列全都更旧。现在清列时
一并清掉高水位，并退役在飞的 tick 查询（它会带着自己的水位落地）。
泡泡的检测与绘制代码未改动。

### 审查带出的三处

- `_start_prefill` 原来用 `isRunning()` 判在飞。worker 发完结果到回调执行之间
  线程已停、槽还占着，第二个 worker 会被放行，随后第一个回调把槽清空、
  丢掉正在跑的那个线程的最后一个引用 —— Qt 直接 abort 进程。改判 `is not None`。
- `_reset_grid()` 和 `closeEvent()` 没有停 `_refill_timer`：换标的后它会打进新
  网格，关窗后它会对着正在析构的窗口开数据库 worker。
- 原注释称停掉列定时器就不会有列插进来，不对：`_col_ts` 一空 `_on_push` 自己
  就会补一列。真正保证顺序的是 `_on_bulk_ready` 画之前的清列。

### 验证

`tests/analysis/test_liq_hm_refill.py` 17 项；16 个变异全部被抓，无幸存；
全量 1450 passed。

## v0.87.0 - 逐笔分布面板:多空各标 N 档最大，不再假装在标失衡 (2026-11-05)

工具栏上的 `Imb:` 换成 **`Top:`**（整数 1–10，默认 3），配置键
`tick_imb_ratio` → `tick_top_n`。

### 原来那个旋钮做不到它说的事

`ratio = dominant / max(minor, 1.0)`，但**原始成交价上只有 8.4% 的档同时有
买量和卖量**，所以除数基本都是那个 1 股的地板，不是真的对立方。
默认 3.0 时每根 K 线约 **89 档**合格、**每一根都顶到三档上限**，而且
**72.7% 的情况下画出来的三档就是成交量最大的三根 bar**。
用户以为在调失衡门槛，实际在看「本根最大的三根」。现在代码说的就是它在做的事。

### 为什么不是改成足迹图的对角线

查过了：足迹的惯例是对角线比（`ask[P]` 对 `bid[P−1]`），默认 300%，
堆叠 ≥3 档才算数，而且所有资料都强调**成交量门槛比倍数更重要**。
但那套约定的四个前提在这份数据上一个都不成立：

| 期货前提 | SOXL |
|---|---|
| 单一交易所，盘口即 NBBO | 库里的盘口大概率不是 NBBO（顶档价差 1c 只占 33.5%） |
| tick 大，一档就是下一档 | 一天 **29,209 个**不同成交价，整分价只有 494 个 |
| 每笔由交易所标 bid/ask | **53.6% 是 NEUTRAL**；BUY 只有 38.4% 真落在卖一 |
| 无 sub-penny、无场外 | sub-penny 占已分类成交量 29% |

实测也证实了：把 K 线内的买卖标签随机打乱，对角线命中率是 **1.01×**；
只看分母真的 >0 的那些档，实际比零假设**还少**（0.95×，按交易日自助显著）。
它挑的不是「买方压倒卖方」，是「下一档碰巧没有卖单」。公平起见也测了现在
这个横向标记，同样没有前瞻信息（留出段 r = −0.006/−0.022/−0.030）——
**两个都是「看这里」的装置，不是信号**，所以新口径只做纯描述，不带任何
「买方控制」之类的措辞。

### 口径

买侧按买量取前 N，卖侧按卖量取前 N，**两条独立**。池化取前 N 会让单边
K 线把名额全花在本来就显眼的那一侧，安静的那一侧一个标记都没有。
两个边界：**没成交的档永远不标**（否则给空 bar 描金边，读起来像「这里什么
都没有」值得注意）；并列用**稳定排序**取低价那档，否则面板每次悬停重画时
金边会在相同数据上跳。

Net 模式一行只有一根 bar，只能认一侧，所以**标签跟着描边走而不是跟着并集**
——审查时抓到的：原来一个档位可能有标签没描边，而且标签还是反方向的颜色。

9 条纯函数测试 + 4 条接线测试（构造真窗口，把 BarGraphItem 的 pen 读回来，
数据故意让两侧最大档不同，买卖接反必红）。9 个变异 8 个被抓，剩的
`n<=0` → `n<0` 是等价变异（`order[:0]` 本来就是空切片）。

## v0.86.0 - 热力图重绘加 1h 档 (2026-11-04)

`Live / 30m / 1h / 2h / 6h / 1d / All`。

**1h 是最长的、在默认 `Col(s)` 下仍然逐秒一列的档**（3600 列 @ 1 秒桶）。
2h 已经要被 `MAX_HIST_COLS = 4000` 压到 2 秒桶，6h 压到 6 秒。
查询实测 **0.37 秒**，比 6h 的 0.69 秒还快。

`HIST_RANGES` 的下标**就是下拉框的下标**（`_on_hist_range_changed` 直接
`HIST_RANGES[idx]`），所以 Live 必须留在第一个 —— 这条耦合以前只存在于
代码里，现在有测试守着。另外守一条「标签和秒数要对得上」：这是这里唯一
一种程序行为完全正确、只是名字写错的错误，任何行为测试都抓不到。

确认过没有任何地方持久化下拉框的选中项，所以插在中间不会错位。

## v0.85.0 - 盘口改用服务器时戳对齐；错位的原因是本机时钟 (2026-11-04)

盘口和成交对不上这件事追了一个月：−0.50（10-30）、−0.68（11-02 RTH）、
−1.35（11-02 夜盘）。热力图列宽 `col_secs = 1`，**错位已经超过一整列**，
而冰山、吸收、spoof、level flow 全建在这个对齐上。

**原因不是 moomoo、不是网络、不是协议，是这台机器的石英晶振。**
`W32Time` 是触发启动，每天或隔天才跑一次，中间本机钟自由跑
**−39 ± 1 ms/h ≈ −0.95 秒/天**。五路独立证据：

- Windows System 日志 Kernel-General id 1：`11-03 03:54:23` 向前跳 **+1.59792 秒**
  （`SynchronizeTime` 任务干的）。**这是断点的权威清单**，
  已知还有 `11-01 10:26:40 −1.647s`、`11-02 03:54:20 +0.0005s`（空操作）。
- 外部 SNTP 五服务器实测本机慢 **0.409 秒**，彼此一致到 1.5 ms。
- 04:10–14:40 共 11 小时中位数 OLS：**−40.2 ms/h，max 残差 5.3 ms**。
- 事件日志 41.46 小时长基线：**−38.5 ms/h**，和当天实测差 4%。
- 样本外：用斜率外推 11-02 RTH，**事前**预测 −0.61~−0.69，重测 **−0.65**。

### 改法

两个钟都存下来，**读的时候交回对齐后的那个**：

- `ob_snapshots` 加 `svr_bid_ts` / `svr_ask_ts`（`svrRecvTime*Timestamp`），
  `ticks` 加 `recv_ts` / `feed_ts`。**这四个字段 SDK 全都不给到采集器** ——
  盘口只读 string 版，`TickerHandlerBase` 建 DataFrame 时 col_list 把它们滤掉，
  所以是直接读 protobuf 拿的。
- `OrderBookStore` 的 `_rows` / `_snapshots` 交回 **`svr − SERVER_LEAD_SECS`**，
  没有服务器时戳的行（2026-11-03 00:46 之前）原样退回 `ts`，行为不变。
- **分桶键也改成对齐钟**。用一个钟贴标签、用另一个钟决定列的内容，
  正是要消掉的那个错位本身。
- 扫描范围仍走 `(code, ts)` 索引（加宽后精确裁剪），`latest_ts` / `earliest_ts`
  留在存储帧 —— 索引建在上面。
- 热力图的实时推送路径不走数据库，单独改；`_clock_corr` 让定时器补的
  填充列和真实列待在同一个钟上。

`SERVER_LEAD_SECS = 0.22` 是**交易所时戳 → 富途服务器收到**的传输延迟，
US.SOXL 11-03 09:35–13:35 五个窗口 +0.20~+0.25、**sd 0.02 且四小时内不漂**；
同期按本机钟打分的同样窗口从 +0.05 单调滑到 −0.05。

### 没有建立的事

- **跨日稳定性只有 4.5 小时数据**，是「没被证伪」不是「被证实」。
- `Qot_UpdateOrderBook.proto:15` 明写 `svrRecvTime*Timestamp`
  **只支持港股**。SOXL 上 100% 有值且行为正确，但这在协议保证之外 ——
  新增 `missing_server_ts_rate()`，因为它一旦被撤回，对齐会**静默**退回
  漂移的本机钟，什么都不会报错。**目前还没有调用方。**
- **修不了历史数据**：00:46 之前没有这两列。
- **没有动系统时钟。** 故意分开：把 W32Time 修对会把联结滞后从今天的
  ~0.00 推到 +0.22（今天的 0.00 是 时钟误差 −0.21 + 行情传输 +0.26 抵消出来的），
  两个常数同时动就分不清是谁动的。

### 顺带更正

`ticks.recv_ts` 的注释原来写成「服务器接收时间、和盘口的
`svrRecvTime*Timestamp` 同一个钟」，**写反了**。proto 原文是
「收到推送数据的本地时间戳」—— 03:54 那次跳变它跟着 Windows 时钟走 +1.587，
而 `svr − ts` 反向走 −1.563，两个字段在时钟误差的**两侧**。
`tick_collector.py` 和 `order_book_merge.py` 里「不用标定」的说法一并更正。

另外修掉一个本次引入的隐患：预填充拿 `latest_ts()`（存储帧）当锚点交给按
对齐帧裁剪的查询，原来 `+1 秒` 的边界在时钟漂过 1 秒后会**静默丢掉最新一列**。

1416 条测试；22 个变异全部被抓，无漏网。

## v0.84.0 - 档位上的挂单变化拆成 成交/新挂/撤单 (2026-11-04)

现有的 `detect_icebergs` 只看「这个价位的挂单量有没有反复补回来」，
**完全不看有没有成交**。一个被撤掉又挂回来的单子和一个被吃掉又补上的单子，
在它眼里一模一样 —— 而只有后者才是冰山。

`analysis/orderflow_detect.py` 新增 `attribute_level_flow()`：把每个档位
显示量的每一次变化拆成三份 —— **traded / added / cancelled**，并返回一份
`FlowAudit` 说明这条成交带有多大比例真的落到了某个档位上、落在第几档。

三个容易踩的地方写进了签名里：

- **`book_lag_secs` 没有默认值，必须显式给。** 从 `OrderBookStore` 读出来的
  盘口传 `0.0`（时间戳已经对齐）；直接读 `ts` 列的要给标定值 —— 那是本机钟，
  自由跑 −39 ms/h。
- **`books` 必须是「一个快照一项」，而且要 `ORDER BY ts, rowid`。**
  两个快照可以共享同一个时间戳（见 `ob_snapshots` 的 DDL 注释），
  **实际有 16% 的行是这样**，按时间戳压平会把两个盘口融成一个不存在的幻影。
- **`max_gap_secs = 5.0`**：feed 每场会停超过 5 秒 **147 到 204 次**，
  跨过这种停顿的量差没法归因给任何东西，所以不拆。

25 条测试。**目前还没有生产调用方** —— `detect_icebergs` 一个字节没动，
viewer 调的还是它。接上去要先有一个能过零假设的判据，以及大约 12 个
交易日的盘口数据。

## v0.83.0 - 逐笔存下 feed 自己的编号，插入数不再是提供数 (2026-11-02)

`db/ticks.db` 装下的成交量，对着同一场次的 1 分钟 kline 只有 **55%–96%**，
而且逐日摆动（19 个交易日，中位 0.59）。已排除的解释：kline 分母重复入库
（每天 distinct/rows = 1.00）、采集掉线（最大相邻成交间隔 3–9 秒）、
少了某类成交（0.963 和 0.545 两天的 ttype/direction 构成几乎一样）、
负载（Spearman = −0.135）。**原因仍未找到。**

能丢成交的只有两处：feed 没发，或者这里的 `UNIQUE(code, ts, price, volume)`
把它扔了。而这两处当时都不可观测 —— `insert_ticks` 返回的是 `len(data)`，
也就是**提供数**，所以采集器的 `session_count` 一直在数「收到多少」
而不是「写进去多少」。

两条都补上：

- **`insert_ticks` 返回 `cur.rowcount`**（`INSERT OR IGNORE` 下就是真实写入数，
  验证过：6 行里 2 行重复 → 返回 4）。采集器同时记
  `session_offered` 和 `session_dropped`，差值就是 UNIQUE 扔掉的量。
- **存下 moomoo 每笔推的 `sequence`**（`tick_collector.py` 原来丢掉了）。
  编号断口说明缺口在本进程**上游**。

`seq` **故意不进 UNIQUE 键** —— 进了就挡不住重连时的窗口重放。

顺带钉住一件事：**同毫秒、同价、同量的多笔只活下来一笔**，而「同尺寸重复打印」
正是冰山的经典签名。审查量过这个损失是 **1.2–1.6%**（近邻对照 dt=1,2,3；
外推上限 3–4%），所以不值得为它改 schema —— 但现在它是一个记在测试里的
决定，不是一个意外。

## v0.82.5 - SOXL 盘口保留从 1 天提到 5 天 (2026-11-02)

见 `analysis/order_book_collector.py` 的注释。24h 买到的是一个完整交易日
加几段碎的；盘口只能往前攒，裁掉的 session 回不来。


## v0.82.4 - 列内的到达顺序被当成了成交量排序 (2026-11-02)

审查冰山检测时掉出来的。`detect_icebergs` / `detect_spoofs` 把快照排进
`(ts, bar_idx, volume)` 再 `entries.sort()`,而 live 路径
(`liq_hm_window.py:1231`)给一列里**每一次推送**都盖上这一列的时间戳 ——
前两项于是全部相同,排序**落到了 volume 上**。列内的到达顺序被换成了一条
由小到大的斜坡。

实证:真实顺序 1000→60→1000→60 连续四列,正确给 **7** 次补回,
生产路径给 **3** 次。而那段代码的注释当时写的是「now sees every refresh the
feed reports」—— 它看到的是按大小排过序的。

加一个 `seq` 到达计数器。没有 `seq` 的快照(从库里回放的、测试构造的)时间戳
本来就互不相同,行为不变 —— 这一点单独有测试钉着。

两处过期引用一并改掉:

- `orderflow_detect.py` 的 `GAP_SECS` 注释还把 `_MIN_WRITE_INTERVAL = 2.0s`
  当现行事实,那个常量**已经被删了**;实测 US.SOXL 盘中 **6.6–6.9 条/秒**、
  快照间隔中位 **4 毫秒**。5 秒地板现在挡的不是采集节流,是 feed 自己的停顿
  (样本内最大 7.96 秒)。
- CHANGELOG v0.8.0 说 `detect_spoofs` 「cross-references ticks.db to confirm
  non-fill」—— 它从来没有,用的是价差穿越代理。

**冰山检测本身没有修,因为它不是参数问题。** 同一次审查测到:默认参数下
贴盘口档位的 **92%** 被标成冰山(两个交易日,124/135 和 85/95);把输入的
时间顺序打乱重跑,标记数**不降反升**(真实 383 vs 置换 423.4,14/14 个窗口);
深度缩量里 **83%** 是撤单不是成交;标记档位的「成交量 ÷ 最大显示量」中位 **0.14**,
正好是冰山签名的反面。覆盖层默认本来就是关的,保持关闭。


## v0.82.3 - 「算不出来」被画成了「流量不够」 (2026-11-02)

两处同一个形状的 bug,而且都落在开盘那一小时 —— 他最可能盯盘的时候。

流量门槛 `G` 要等滚动中位和滚动分位各自攒够 20 根、再各自 shift 一次才成立,
也就是**每场开盘后约 40 分钟它根本没有值**(清淡的场次更久,因为低于
`MIN_SIGNED` 的根不计入任一窗口)。实测 SOXL 最早 10:11 才有。

viewer 把那段折进 `False`:

```python
self._dcvd_gate = (xf.abs() >= gate).fillna(False).to_numpy()
```

drill 的 `flowGate` 同理 —— `out` 初始化成 `false`,算不出来的根 `continue`
跳过,于是保持 `false`。两边于是用**同一个灰**说了两件不同的事:
「流量不大」和「我还不知道」。

改成两个数组:`_dcvd_gate` / `_heavyOk`(页面侧 `flowOk(q)`,必须走它而不是
直接读字段 —— `_heavy` 的缓存会提前返回,companion 就是 undefined)。

显示上:
- viewer 的 Δ 柱从两组变三组。门槛未成立的柱子**仍按暗档画**(它的高度是比值,
  那个是有效的),但加一圈中性描边。**不用第三档透明度** —— 更淡的柱子读起来
  像「流量更小」,正好是反话。
- viewer 徽标多一个分支 `flow n/a`,色相保留(读数本身有效),不再掉进那个
  表示「这里没东西」的灰。
- drill 的柱子加中性虚线描边,和大流量那圈金色分开。

冒烟测试立刻抓到:可见的 179 根里 **20 根(11%)**门槛根本没成立。
另加一行防止「两种描边不重叠」那个检查变成空跑 —— 坐标缺失会让 NaN 比较
永远为假,filter 返回空,然后无论页面怎么画都通过。

`test_dcvd_flow_gate.py` 加了一个测试类。写的时候踩了一次:`steady()` 是
完全平坦的带子,所有 |x| 并列、`>=` 全部放行,**热身之后没有「判过且拒掉」的
柱子** —— 换成有起伏的带子才测得出来。


## v0.82.2 - drill:W/S 调止损时线是反着走的 (2026-11-01)

用户:「SL 控制的快捷键改成线条运动方向要和箭头按钮一致而不是相反,
现在 SL 是反的,TP 是相同的」。确认属实,而且原因很直接。

两个滑块存的都是**距离**(ATR),而距离是朝着「离进场价更远」的方向增长 ——
对多头的目标那是**向上**,对多头的止损那是**向下**:

```
stop   = entry - stopAtr x atr     值变大 -> 线往下
target = entry + tgtAtr x atr      值变大 -> 线往上
```

`kbNudge(+1)` 一律给滑块加值,所以 W/ArrowUp 把目标抬上去、却把止损按下去。
目标之所以是对的,只是因为它的距离方向恰好和按键一致。

改成 `dir` 表示**屏幕方向**(+1 上、-1 下),再按几何折算成值的增减。
符号是推出来的而不是写死的 —— 题库现在全是 long,空头两边都要反过来,
哪天池子里混进空头这条不能悄悄变错。

界面文案一并改:`W/→ 加　S/← 减` -> `W/→ 上移　S/← 下移`,
顶部说明里的「W/S 加减」同理。手是放在线上的,不是放在那个数字上的。

### 测试

原来那条断言钉的是**滑块的数**(`W should add one step`),所以它钉住的正是
这个 bug。改成断言**线的价格**:W 之后 `levels().stop` 必须变大,S 之后变小,
步长仍按 0.05 ATR 核对;目标那一侧也补了一条,防止修止损时把它反过来。
撤掉修复重跑会报「W 是向上键,止损线却从 246.61 走到 246.58」。

`→/←` 那条测试原本也钉了方向(`→ should nudge the slider` 期望加值),
改成只断言「动了一步」—— 方向是 W/S 那条测试的职责,在两处编码止损的几何
正是这次出错的形态。

smoke 全过,Python 全量 1318 过。

## v0.82.1 — 更正 v0.82.0:宽度和放法被我当成了一件事,机制也说反了 (2026-11-01)

> **整节作废,2026-11-14。** 下面所有带绿灯池的数字 —— `+0.440 / +0.077`、
> `+0.417 / +0.100`、`+0.253`、`−0.104`、`778/932` —— 都建立在一个用**读了
> 下一分钟的 `dr1`** 选出来的池子上。见 v0.92.0。这不是换个标签的问题:绿灯
> 是按交易入场后紧接着那一分钟的走势挑出来的,而那恰好就是止损比较要回答的
> 事情 —— 下一分钟强买的交易,系统性地更不容易先碰到一个贴身的结构止损,所以
> 泄漏很可能**专门抬高结构止损那一边**。配对区间是池内统计量,它的有效性以池
> 为条件,而一个按未来路径选出来的池子不是任何可执行规则的样本。
> **方向可能仍然对,但没有人在修好的对齐上重测过。** 下面原文保留不删。

新建的 analyzer 子代理审 v0.82.0 那个结论,挑出两处错。我独立重写脚本复算,
**数字到小数点后三位完全一致**,两条都成立。

### 错一:混淆了「止损更窄」和「止损放在结构位」

v0.82.0 比的两个 arm 同时变了**两样**东西:放法(结构 vs 固定)和宽度
(0.96 ATR vs 2.37 ATR)。把宽度固定住、只换放法:

```
留出段 385 笔 / 56 日，R:R 2，按交易日自助
                        胜率    毛每笔R          按日 95% CI      净(扣 0.03)
结构 近10低−0.1ATR      50.1%   +0.440   [+0.273,+0.608]        +0.253
固定 0.96 ATR（同宽）   43.9%   +0.313   [+0.136,+0.496]        +0.196
固定 1.00 ATR           43.1%   +0.290   [+0.107,+0.481]        +0.177
固定 2.37 ATR           45.7%   +0.077   [−0.054,+0.223]        +0.030

结构 减 同宽 0.96 ATR   +0.127 R  [−0.023,+0.278]   跨零
结构 减 固定 2.37 ATR   +0.363 R  [+0.202,+0.530]   显著
```

**+0.363 里约 0.24 来自把止损收窄,只有约 0.13 可能来自放在结构位 ——
而那 0.13 跨零,扣掉价差只剩 +0.056。**

被证据支持的是「**别用 2.37 ATR 配 R:R 2**」,不是「结构止损更好」。
而 v0.82.0 改的恰恰是「按结构放」那个按钮。按钮留着(它是个方便的起点),
但 tooltip 和代码注释改成说实话。

### 错二:机制说反了

原文写「41.5% 两边都没碰到,只能按收盘拿零头」。实际拆开:

```
固定 2.37 ATR  385 笔  整体 +0.077 R
  tp     65 笔  16.9%   +2.000 R   贡献 +0.338
  sl    175 笔  45.5%   −1.000 R   贡献 −0.455
  none  145 笔  37.7%   +0.516 R   贡献 +0.194   ← 第二大的正贡献
结构 近10低−0.1ATR
  tp    168 笔  43.6%   sl 170 笔 44.2%   both 13 笔   none 34 笔 8.8%
```

那 37.7% 平均赚 **+0.516 R**,是撑着这个 arm 不亏钱的部分,不是零头。
宽止损差的真正原因是**可达性不对称**:R:R 2 把目标推到 4.74 ATR,
30 根内只够到 **16.9%**,而 2.37 ATR 的止损照样被打到 **45.5%**;
窄止损的目标在 1.92 ATR,够到 43.6%。

41.5% / 11.3% 这两个数本身复现得出来(37.7% / 8.8%,题库重生成过),
是**解释**错了。

### 顺带三条,一并记下

- **引用要带净值和单位**。+0.417 R 是毛的。按页面自己的 `SPREAD = 0.03`
  (index.html:1718)扣完:结构 +0.253 R,配对差 +0.223 R。
  换成等股数(ATR 单位)口径,配对差跨零 —— 只有按固定风险额下单时 R 才是
  对的单位。
- **前提不能剥离**。「15 根内亮绿灯就进」覆盖 778/932 = 83% 的题。
  同样的结构止损,不等灯、全在形态那根进是 **−0.104 R**。这个结论只在
  绿灯池里成立。
- **题库换过了**。10-30 21:00 重新生成,914 → 932 题。v0.82.0 里的
  +0.417 / +0.100 对应的是已经不存在的那版;当前题库上是 +0.440 / +0.077,
  方向不变。以后引用要带题库版本。

### 还不知道的

结构放法到底有没有增量,56 个交易日分辨不了。按日间 SD 0.726 R 算,
要把这个幅度测准到 ±0.15 R 需要约 **90 个交易日**。
`SPREAD = 0.03` 自己只有 2 个交易日的盘口快照支撑,价差到 0.05 的话
结构 arm 的净值从 +0.25 掉到 +0.13。

代码没有回滚 —— 拖线、R:R、锁都和这次更正无关,它们本来就不依赖
「结构位更好」这个论断。改的只有那条 tooltip 和那段注释。

## v0.82.0 - drill:止损改成图上拖,目标按 R:R (2026-10-30)

> **更正见 v0.82.1。** 下面把「止损更窄」和「止损放在结构位」
> 当成了一件事,而且机制说反了。数字本身复现得出来,解释不对。

用户:「我想进行一致性训练看看全从绿灯入场的效果,和我只 TP/RR 策略,
因为我并不是用死板 ATR 标准」。

先把效果量出来。c1 全池,凡是 15 根内亮过绿灯就进(771 题,占 83%),
按交易日切一半,**留出段**:

```
止损放法                     后半 n    胜率     每笔 R        95% CI
近 10 根最低下 0.1 ATR · R:R 2   383   49.3%   +0.417   [+0.270,+0.560] *
近 10 根最低下 0.1 ATR · R:R 3   383   40.5%   +0.399   [+0.224,+0.576] *
低点下 0.3 ATR        · R:R 2   241   46.9%   +0.305   [+0.132,+0.488] *
ATR 1.0              · R:R 2   383   42.8%   +0.281   [+0.124,+0.430] *
ATR 2.37（上一轮的宽度）· R:R 2   383   46.7%   +0.100   [-0.018,+0.223]
```

结构止损减去 2.37 ATR,留出段按交易日配对 **+0.317 R [+0.173, +0.463]**,
显著。机制在 30 根结算窗:2.37 ATR 配 R:R 2,目标在 4.74 ATR 之外,
**41.5% 的交易两边都没碰到**,只能按收盘拿个零头;结构止损只有 11.3%。

所以「不用死板 ATR」这件事,数据站在用户那边。

### 改了什么

两条 ATR range **仍然是模型** —— `levels()`、`settle()`、存下来的每一条
记录都说 ATR,换掉它等于作废全部历史答案。变的是怎么驱动它们:

- **止损在图上拖**。鼠标移到那条红虚线上变成上下箭头,拖到哪是哪;
  `setStopAtPrice()` 把价格折回 ATR 写进滑块。只在组装入场时能抓,
  已答的题是记录不是草稿。超出滑块量程的价格被收住,而不是写进一条
  存不下来的记录。
- **按结构放**按钮:近 10 根最低点下方 0.1 ATR。做成按钮而不是默认值 ——
  拖线的意义就在于那是个判断,一个会偷偷顶掉判断的默认值就是换了名字的
  ATR 规则。
- **目标按 R:R**,配一个**锁 R:R**(默认开):拖止损时目标跟着走、盈亏比
  不变,这才是按 TP/RR 下单的样子。关掉回到旧行为。
  v0.63 当初把目标从 R 改成独立 ATR 距离是有理由的(拉止损会把目标拖着
  走),所以这里做成开关而不是直接翻回去。
- 手动拖目标滑块、或用键盘微调目标,都会**自动松开锁** —— 否则下一次
  syncOut 会按 R:R 重算,那一下操作等于没发生。

### 测试

六条新断言:价格↔ATR 来回换算对得上;锁住时拖止损 R:R 不变且目标跟着走;
解锁时目标纹丝不动;按结构放确实落在近 10 根最低点下方;超量程被收住;
放过状态下抓不住止损线。

smoke 全过,Python 全量 1318 过。

## v0.81.2 — drill:清空确认时说清楚「顺序不变」 (2026-10-30)

用户问「每次清空记录会重新排序吗」,接着问「reset 和洗牌不是一样的吗」。
两个按钮看着像一回事,实际上几乎正交:

```
                答案      出题顺序            种子
清空重做  reset    全清      不变              不变
重新洗牌  reshuffle 保留      896/902 个位置变  重新抽
```

实测(902 题):清空后重载,顺序与原始顺序**完全一致,0 个位置不同**;
洗牌后已答记录仍在,题目集合不变但顺序几乎全换。两个都做才是「完全重来」,
先后次序无所谓。

所以清空之后遇到的是**同一批题、同样的次序** —— 想重新练的人会撞上记忆
效应,而原来的 tooltip 只写「清空所有答案,重新开始」,反而强化了误解。

改动:

- 确认态(点第一次之后那 4 秒)旁边显示一行提示:
  「顺序不变——同一批题会按同样的次序再来一遍。想换顺序,另点「重新洗牌」。」
  放在这个时机而不是 tooltip 里:手已经在按钮上的人不会去悬停
- `b-reset` 的 tooltip 一并改掉,并说明只清**当前这一套**
- 文案写在 `RESET_HINT` 常量里由 `armReset()` 注入,不写死在 HTML ——
  和它描述的逻辑放在一起,也才能被测试断言
- 新增 `armReset(on)`:原来三处分别翻转按钮文字和状态,再加一个提示元素
  就是三处各翻两样东西,迟早漏掉一处让提示留在屏幕上

### 测试

清空流程**此前完全没有覆盖**。新增一组:第一次点击只进入确认态、不清空;
确认态下提示可见且指向「重新洗牌」;第二次点击才清空,并且按钮和提示都
复位;最后重载,断言 902 题顺序与清空前**一个位置都没变** —— 把提示语
承诺的那件事本身钉住。去掉注入提示那一行重跑会报
「提示没有指向「重新洗牌」」。

smoke 全过,Python 全量 1318 过。

## v0.81.1 — drill:换题时表头还带着上一题走过的根数 (2026-10-30)

用户:「为什么规则和红绿灯矛盾」—— 截图里第 1 题,图上绿灯「做多」、下方
红灯「别做」,表头 `Δr −0.52` 和右侧 `Δr1 +0.54` 也对不上。

`render()` 里的顺序错了:

```js
renderMeta(q, markOf(q));   // markOf() 读 step0
pick = null;
step0 = 0;                  // ← 重置在后面
```

`markOf()` = `q.mark + step0`。换题时 `step0` 还是**上一题**的值,所以表头
按 `mark + 15` 渲染,而随后 `step0 = 0`、`draw()` 画的是 `mark`。于是:

```
表头 / 下方实时灯   读 mark+15  →  dr1 −0.52  →  红灯「别做」
图上徽章 / 右侧标签  读 mark     →  dr1 +0.54  →  绿灯「做多」
```

四个数字分成两组,互相矛盾。

**这个顺序至少在四个提交之前就是错的**,不是 v0.81.0 改出来的 —— 但在
那之前它只让表头几个数字读错一根,没人看得出来;把实时灯挂到 `renderMeta`
上之后,它变成了两盏灯当面打架。

把 `pick = null; step0 = 0;` 挪到 `renderMeta` 之前。

### 测试

新增:在一题上走 k 根,跳到下一题,然后要求 ——
表头**不许**出现 `+N 根`、实时灯等于 `ruleLight(q2, q2.mark)`、
图上画的字和下方面板一致。把修复撤掉重跑会报
「换题后表头还带着上一题走过的根数:+7根」,确认它挡得住。

smoke 全过,Python 全量 1318 过。

## v0.81.0 — drill:灯改成答题前就亮,跟着当前那根走 (2026-10-30)

用户:「这个灯应该显示当前的蜡烛,不是答题后才出现,因为实盘也是根据灯判断」

这推翻了代码里原本写死的一条设计理由:

> a light burning while you are still deciding is a button to follow,
> not a question to answer

那条理由本身没错,但它输给一件更要紧的事:**实盘这盏灯是在入场之前读的**。
把它藏到答题之后,drill 复现的就是一个谁都不会跑的流程。

### 改了什么

- 主图右下角那个灯**不再等揭晓**,一直画,并且按 `dm`(= `markOf(q)`)算,
  所以按 ▶ 下一根 它会跟着变
- 画布下方新增 `#lv`,答题前显示同一盏灯和它的理由文字,挂在
  `renderMeta(q, m)` 里 —— 表头和灯读的是同一根 `m`,不会走偏
- 提交后 `#lv` 清空,交给揭晓面板那一份(冻结在决策那根),
  避免两盏灯同时在屏幕上、其中一盏还随着未来移动
- 脚注分两种措辞:答题前说「读的是当前这根(12:34,已走 11 根)——
  按 ▶ 下一根 它会跟着变」,答题后说「读的是你决策那一根」

### 代价,写进成绩页而不是留着不说

灯提前可见之后,成绩量的是「你 + 规则」,不再是「你」。成绩页顶上加了一条:

> **规则灯在答题前就亮着。**所以下面这些数字量的是「你 + 规则」,不是
> 「你」。这是故意的 —— 实盘就是看着灯做决定 —— 但它有两个后果:和
> **答题前看不到灯**的那些旧记录不能直接比;跟着灯走时,这里的成绩会向
> 规则本身的基准率靠拢。

**已经答过的记录是在旧规矩下做的**,和之后的不能混在一起读。

### 测试

两条断言是反过来写的,所以直接改掉:

```
旧  the chart light is drawn before answering     → 现在必须画
旧  规则红绿灯：…且答题前不显示                    → 揭晓面板仍隐藏，
                                                     但实时灯必须亮
```

另外新增:走 k 根之后图上的灯必须变成 `ruleLight(q, mark+k)` 那个字;
提交后实时灯必须让位,不能和揭晓面板并存。

smoke 全过,Python 全量 1318 过。

## v0.80.1 — drill:图上那个灯说的是形态那一根的事 (2026-10-30)

用户:「你红绿灯是按我入场的时刻算的吗?」—— 不是。

`ruleLight(q, m)` 的 `m` 默认是**形态那一根**。两处调用不一样:

```js
683:   const L = ruleLight(q);              // 图上的灯 → 用了默认值
1430:  const L = ruleLight(q, markOf(q));   // 下方面板 → 实际决策那一根
```

于是**只要等过几根,同一页上的两个灯就在回答不同分钟的问题**,而且会互相
矛盾。用户截图那道题就是:

```
2026-06-11_1223_浅回调_c1    等了 11 根
  drs1[12:23] = −0.197   → 负 → 图上画「别做」
  drs1[12:34] = +0.494   → ≥0.4，但前两根 0.253 / 0.418 都不是负的
                         → 不算翻转 → 下方面板画「不触发」
```

图上烧着红灯,说的是 11 分钟以前的事。

把图上那一处改成传 `dm`(draw 里已有的 `markOf(q)`)。

### 影响范围

拿用户那份 localStorage 记录对了一遍 c1 的 82 题:

```
等过的            55 题
图上的灯读错      25 题（占等过的 45%）
  其中进场的       8 题（共 17 笔）

  画「别做」，该画「做多」    8 题   ← 最误导的方向
  画「做多」，该画「不触发」  4 题
  画「不触发」，该画「别做」  4 题
  画「别做」，该画「不触发」  4 题
  其余                        5 题
```

这个灯只在**答题之后**显示,所以它没有影响当时的入场决定 —— 但它是复盘
反馈,而复盘正是这个 drill 存在的理由。

### 测试

smoke.mjs 新增一条:自动找一道「等 k 根之后灯会变色」的题,等满 k 根、
答题,然后要求图上画出的字与 `ruleLight(q, mark+k)` 一致,**并且**下方面板
说的是同一件事。把修复撤掉重跑,这条会报
「等了 1 根后,图上的灯还在说形态那根的事」—— 确认它挡得住。

## v0.80.0 — drill:流量门槛改成看得见的描边,热力图整块拆掉 (2026-10-30)

用户:「你做的红绿灯太小了,流量也看不清…而且热力图用处不大,热力图并不是
跟着 K 线走的真图像,看不清楚」

三条意见都量化过,其中第二条直接解释了前一天那次 3/17。

### 流量门槛原来只是一个 alpha 值

入场规则问的是「这一根成交量大不大」,而页面把这个**二值开关**编码成
Δr 柱子的透明度:

```js
g.globalAlpha = hv[i] ? .95 : .28;     // 在一根约 4px 宽的柱子上
```

柱子的**高度**是 delta_r(比值),**亮度**才是规则用的流量大小 —— 两个不同
的问题挤在一个图元上。2026-10-29 那轮逐笔核对的结果:

```
17 笔入场里，门槛真正亮着的只有 5 笔
65 题放过里，门槛亮着的有 36 题
   → 门槛亮：进 12%     门槛没亮：进 29%
落脚那根的 x 中位数 +0.18，当时门槛线在 0.24–0.95
```

**实际执行成了规则的反面**,而本人以为自己在按「只在强流量入场」做。

现在门槛另给一道金色描边(`GATE_EDGE`),**第二遍单独画**,否则相邻柱子的
填充会盖掉它。图例也写清楚:高度 = 比值,描边 = 量够。

### 热力图拆掉,272px 还给上面两个面板

它占着第二大的面板,但是:

- **88% 的题根本没有挂单热力图**(只有 115/924 带 `hm`),其余画的是成交量
  网格,填充率 3%、纵向中位只用掉 42%
- 横轴是 30 分钟 × 10 秒一列,上方主图是 120 分钟 × 1 分钟一根
- 纵轴取整个 session 的价格范围,不是这 30 分钟的
- 代码自己的图注就写着「**与上方价格图不同轴**」

三条轴没一条对得上,所以它不是「跟着 K 线走的真图像」。整块移除。

```
PRICE_H  360 → 480
DR_H     104 → 220
画布高     958 → 890   （面板更大，反而更矮）
```

顺带修掉一个会咬人的东西:`CH` 原来写成 `520 + DR_H + …`,那个 520 里
**烘死了 PRICE_H = 360** —— 改 PRICE_H 只会把面板整体下移而画布不跟着长,
最下面那块就跑出画布。现在按各部分求和。

题库文件里的 `hm` / `tvp` / `bub` 字段还在(两个 29MB),下次重新生成题目时
可以不再写入,能省掉大部分体积 —— 这次没动生成器。

### 规则灯

24px 高的框、13px 字、5.5px 圆点,比旁边的坐标轴标签还小,在 1040px 宽的
图上要找。现在 44px 框 / 21px 字 / 9px 圆点,下方 HTML 面板那个同步放大。
仍然只在答题后显示 —— 答题前亮起来的灯是按钮,不是题目。

smoke.mjs 加了四组断言:条带及其常量不许回来、腾出的高度确实给了两个面板、
描边数必须和亮着的柱子数**完全相等**且画在填充之后、灯不许缩回去。
录制器补上 `strokeRect`(带颜色),否则描边根本测不到。

smoke 全过,Python 全量 1318 过。

## v0.79.0 — Qt viewer 的开图默认值搬进 config,不再改代码 (2026-10-28)

用户:「我希望新的 QT viewer 也是从一个 config 读取,而不是动代码」

上一版(v0.78.1)为了换一套开图布局改了四处 Python。新增
`config/viewer_qt.toml` + `analysis/viewer_config.py`,把这些值搬出代码。

### 覆盖范围

```
[indicators]  25 个勾：SMC 三个、Indicators 行十四个、red_up、
              逐笔 S/M/L + VP/Net、Options 两个
[session]     四个时段选哪些 + Range（1d/2d/3d/7d）
[numbers]     13 个工具栏 spinbox
[liq_hm]      热力图 7 个勾 + 12 个数值（含 Gamma、Wall N）
```

`analysis/viewer_config.py` 里的 `DEFAULTS` 同时是**schema 和兜底值**:
文件缺失、读不出、或者没提某个键,都退回它。所以删掉配置文件,行为和
现在一模一样。

### 为什么要 schema

**一个拼错的键什么都不做,比没有配置文件更糟** —— 它看起来生效了。
所以 `DEFAULTS` 不认识的键、类型不对的值、不存在的时段名或 Range,
都会在开图时写进状态栏,而不是悄悄忽略:

```
viewer_qt.toml: unknown key [indicators] absorbb
viewer_qt.toml: [indicators] ob = 'yes' has the wrong type; keeping True
viewer_qt.toml: [session] range = '9d' is not one of ['1d','2d','3d','7d']
```

这几行一度自己就是崩溃点:报告写在 `_build_toolbar` 里,而 `_log` 要用
状态栏,状态栏在工具栏之后才建。配置文件没毛病时 `problems()` 是空的,
那个循环从来没执行过 —— **第一个写错键的人会拿到 AttributeError 而不是
提示**。改成在 `__init__` 末尾报告,并补了回归测试。

### 不进 config 的

`Liquidity Heatmap` / `Multi-Day VP` / `DOM` / `Range Profile` /
`Scanner Signals` 五个浮窗按钮仍然硬编码为关。让它们能配置等于开图就自动
弹窗、起 worker、连库,是另一回事,没顺手做。

### 顺带:一条跑十次失败六次的测试

`tests/analysis/test_collector_targets.py` 的 `cfg` fixture 把 mtime 设成
「文件当前 mtime + 10」。一个测试里的两次写入落在同一个时钟刻度时,两次
+10 得到同一个戳,reloader 比 mtime 认为没变,`ctx.subs` 是空的,测试以
IndexError 失败。**在 HEAD 上十次跑失败六次**,和本次改动无关,只是被导入
时序推了一下才暴露。改成让戳在 fixture 内单调递进,十次全过。

(修之前我一度以为是自己的改动引起的——HEAD 上头三次恰好都过了。)

15 个新测试,其中四个是拿写好的配置去起真窗口再把控件读回来,因为只测
loader 证明不了界面在听它。全量 1318 个测试,连跑五次全过。

## v0.78.1 — 改开图默认值:BOS/CHoCH 关,OB/ABS 开,四个时段全选 (2026-10-28)

用户指定的开图布局。

`analysis/trade_viewer_qt.py`:

```
_default_checked   去掉 bos_choch,加上 ob 和 absorb
Session 四个勾      Regular / Pre / Post / Night 全部默认勾上
                   （原来只有 Regular，成交量 profile 丢掉盘前和夜盘）
```

`analysis/liq_hm_window.py`:

```
Gamma   3.0 → 5.0
Wall N  3   → 2
```

顺带修一个本来看不见、现在会看见的毛病:`_ob_max_count` 和
`_fvg_min_pct` 两个 spinbox 在构造时写死 `setEnabled(False)`,真正的
启用状态只在 `_on_indicator_toggle` 里纠正。原来两个指标都默认关,所以
没人发现;OB 一旦默认开,它的配额框就会画出来却是灰的,要随便拨一下别的
勾才活过来。改成跟着 `_default_checked` 取初值。

`test_it_is_off_by_default` 改名 `test_it_is_on_by_default` —— 它的前提
（「不是标准读图的一部分」）被这次改动推翻了。隔壁那条守着工具提示里
「NOT AN ENTRY」和 −0.361R / −0.566R 的测试没动,默认开不等于能当入场用。

离屏起了一次真窗口核对 14 个勾和两个 spinbox,全量 1301 个测试通过。

## v0.78.0 — 回滚吸收标记的时段门槛:它的前提在 viewer 里不成立 (2026-10-28)

用户:「能把 `_absorption_flags` 先回滚到你改动之前吗？」

v0.75–v0.76 那三个提交把吸收标记的 scale 和 gate 从「尾随 60 根」改成
「前若干个交易日的同一时段」,理由是开盘 25 倍的量灌进百分位窗口会把门槛
顶高一个小时。离线数据上这是对的。**在 app 里不是。**

### 前提不成立

时段门槛要「至少 2 个历史交易日的同桶样本」才给出 gate。viewer 的 Range
控件决定加载多少天逐笔:

```python
RANGE_DAYS = {"1d": 1, "2d": 2, "3d": 3, "7d": 5}
```

默认 1 天。`_abs_seed_profile` 本来是补这个洞的 —— 从 delta-bar 缓存里
读没加载的历史 —— 但它问的是 `self._code`,那是 OptionChainFetcher 的属性,
在真实帧上一直是 `None`(83ca770 修过一次)。于是实际加载天数对标记数:

```
加载 1 天 → 9 个标记      （全覆盖离线跑是 206 个）
加载 2 天 → 仍然大面积空
```

而我之前拿来比较两套门槛的所有统计量,全部假设逐笔全覆盖。**那些数字量的
是一个用户永远看不到的配置。**

### 顺带重测,两个版本都没有方向性

把尺子修好(横截面开到 1–90 分钟,RTH 和盘外分开,按**交易日**而不是按标记
做 bootstrap),两个版本跑同一批会话:

| 版本 | 标记 | +1m | +30m |
|---|---|---|---|
| v0.76.x 时段门槛 | 863,全 RTH | −0.024% [−0.051,+0.001] | −0.111% [−0.262,+0.036] |
| 回滚后尾随 60(RTH 子集) | 2958 中 1026 | −0.014% [−0.042,+0.013] | −0.015% [−0.149,+0.106] |

**所有区间都跨 0。** 30 根内的 MFE/MAE,已标记的 bar(RTH 0.99)和随机 bar
配随机方向(1.03)也没有区别。

早先记下的「反向 −0.257% [−0.318,−0.200]」**在它自己的算法上复现不出来**,
差一个数量级。旧数字作废,不要再引用。

那个版本看着管用的日子不稀罕:RTH 标记 +30 分钟的每日胜率中位数 50%、
四分位 43–62%,**≥8 个标记的交易日里有 12% 能到 70% 以上**,大约八天一次。

### 聚集成水平位的读法也测了

用户的实际用法不是单点入场,是「同一水平上几个同向标记 → 这里守得住」。
这是另一个假设,单独测:首次触及 ±0.6%(240 根内,按标记方向记分,零假设
0.5),事件 = 某标记在尾随 60 根内有 ≥2 个同向标记落在 0.40% 带宽内。

```
RTH 全样本   邻居=1  49.3%   =2  57.4%   =3  66.7%   会话内置换 p=0.032
前 51 个交易日   66.7% [57,76]  p=0.002
后 52 个交易日   49.1% [38,61]  p=0.572   ← 留出段,单调性消失
```

月度 60/73/53/56/48,在跳不在衰减;前半段的胜来自恰好包住 6、7 两个月
(砍掉最好的 5 天仍有 61.3%)。另外标记画出的价位看着「粘」(比位移 0.5%
的线多 0.50 次触碰),换成**同窗口内价格最接近、但没有标记**的 bar 做对照
后变成 +0.01 [−0.07,+0.08] —— 那是「标记就在当前价附近」造成的假象。

没被证伪(留出段 CI 上沿到 62%),但没被证实。聚集每天才约 2 次,要收到
±5pp 还得攒约一年。

### 所以

两个版本在数据上分不出高下,那就回到改动前的行为。代价是标记从 8.2/天
(全 RTH)回到 28/天,其中三分之二在盘外 —— 盘前成交 96% 落在可见盘口之外、
delta 符号常常是反的,所以盘外那部分当噪音看。

删掉 `ABS_RTH_*` / `ABS_TOD_*` 五个常量、`_abs_seed_profile`,
`_absorption_flags` 退回尾随 60 根的版本。`_abs_series` 在 `scale/gate/
atr0/prev` 都为 `None` 时与老的 `_abs_day` 逐行一致,所以保留;
`feeds/delta_bars.load_cached` 也保留,其他地方在用。

回滚不改回测输出,不动 `smc_v` 标签。

10 个吸收测试 + 全量 1301 个测试通过。

## v0.77.0 — CVD 面板:72% 是假的平线,而且 Y 轴不跟着看 (2026-10-27)

用户:「CVD 的友好显示一直是一个问题」,截图里 CVD 面板左边三分之二没有线,
x≈34% 处一根竖直跳变,右边三分之一才开始画。

量了一遍(3,980 根 K 线 + 1 个交易日的逐笔,也就是 Range=1D 的真实组合):

```
CVD 共 3980 点
  恰好等于 0 的点：2881（72%）  ← 「没有逐笔」，不是「买卖平衡」
  第一个非 0 点在第 72% 处      ← 那根竖线
  取值范围：-80,831 → 1,549,798
```

三件事叠在一起:

### 1. 没有逐笔的 bar 画成 0

原来的注释写得很清楚,而且是**刻意的**:「bars with no tick coverage
contribute 0 (the line holds flat rather than gapping)」。问题是图上保留的
K 线是**取回来的全部天数**,而 Range 控件只加载 1–5 天的逐笔 —— 于是那条
「平线」是面板的大部分,它读作「多空平衡」,实际是「不知道」。而且曲线从那条
假零爬进第一个真值时,画出一根竖直笔画,**整个 Y 轴的刻度是被它定的**。

同一个函数里的盘外流量那条线早就不这么干了,理由也写在那儿:「a flat line
reads as "off-exchange flow is steady at -22K" when it means "not known
since last night"」。主线反而是反着的。

改成 `NaN` + `connect="finite"`:没有就不画。填充区仍然用 0(填充基准也是 0,
一段 0 画出来没有面积),否则 pyqtgraph 会把多边形跨着缺口合上。

### 2. Y 轴只在加载和新 bar 时重算

`_autorange_cumulative_subplots` 只有两个调用点:`_reset_view()` 和
`_on_data_ready()`。**平移和缩放都不重算。** 一个交易日的 CVD 能走 150 万股,
所以随便拖几下,窗口还停在原处而曲线已经走出去了 —— 面板看起来是空的,或者
只在曲线穿过窗口的地方留一笔竖线。这个症状连函数自己的 docstring 都写了
(「making the panel look empty」),只是没接到平移上。

接到 `_on_main_range_changed`,和逐笔剖面的 Y 同步走同一条路。

### 3. NaN 把 Y 轴算崩

`vis.min()` 遇到 NaN 返回 NaN,`setYRange(NaN)` 直接让面板空白。改用
`nanmin/nanmax`,并在整段都是 NaN 时**不动**窗口(而不是设成 NaN)。

悬停读数同理:没有逐笔的那根不再报一个累计值 —— 那是平线的文字版。

### 测试

`test_cvd_range_anchor.py` 12 → **15**。

有一条旧测试 `test_bars_without_tick_coverage_hold_the_line_flat` **把旧行为
钉死了**。这次改的就是那个行为,所以改的是它:名字换成
`..._are_not_drawn`,断言那根是 NaN、其余不受影响,并把 72% 这个数写进
docstring,免得下次有人觉得平线更"稳"。

变异 5 个,第一轮**漏了一个**:`min/max` 换成 `nanmin/nanmax` 没被抓住 ——
因为全 NaN 的守卫只管「整段都是 NaN」,而我没有测**一半有一半没有**的窗口,
那恰恰是最常见的情况(覆盖边界就落在加载的 K 线中间)。补了
`test_a_window_straddling_the_coverage_edge_still_fits`,5 个全抓住。

全量 1309 → **1312**。

### 没做的

曲线的绝对高度仍然没有意义(累计值的锚点是 Range 块的起点)。真正好读的做法
是**以屏幕左缘为 0 重新起算**,这样 0 永远在屏幕上、填充永远有效、读数变成
「自左缘以来的净 delta」。这会改变悬停读数的含义,留给用户定。

---

## v0.76.2 — 种子问的是 viewer 没有的那个属性,所以全天一个标记都没有 (2026-10-27)

v0.76.1 修完,用户回报:**还是没有,全天没有标注。**

```python
code = getattr(self, "_code", None)      # ← 永远是 None
if not code:
    return {}, {}
```

`self._code` 是 **`OptionChainFetcher`** 的属性(它在 2016 行附近的 `__init__`
里),**不是 `TradeViewerQt` 的**。这个窗口里符号放在工具栏那个输入框
`self._code_edit`,其它所有 overlay 读的都是它。于是种子在真实的每一帧上都返回
空,行为和 v0.76.1 之前一模一样。

### 为什么测试没抓到

```python
viewer._code = "US.TEST"        # ← 测试自己把这个属性造了出来
```

**测试制造了它本该发现的前提。** 这是今天第三次「测试因为错误的原因通过」,
而且是最深的一次:前两次是 fixture 盖不住要测的性质,这次是 fixture 把生产里
不存在的东西凭空补上了。

改法:`code = self._code_edit.text().strip()`,和窗口里其它地方一致;测试改成
`viewer._code_edit.setText("US.TEST")`,并加一条断言 —— **种子问缓存要的符号,
必须等于工具栏里那个**。

实测(走真实的 `_code_edit`,不再手动设属性):

```
加载的交易日数   标记   最后一天的标记
1               6        6
2              18        8
3              31        8
```

### 教训

这一类 bug 的识别特征:**测试里出现了一行"把生产代码依赖的东西准备好"的赋值,
而那行赋值本身没有被任何断言覆盖。** 只要那行是 `viewer.<私有属性> = ...`,
就要回头确认这个属性在生产路径上真的存在、真的由谁设。

变异 2 个全部抓住(symbol 读 `self._code` / symbol 写死)。全量 1309 passed。

---

## v0.76.1 — 吸收标记在 1 天/2 天的加载范围里全没了 (2026-10-27)

v0.75.0 把吸收的门槛改成按时段取,在 **112 个离屏交易日**上验证通过。用户当天
就报:「今天的 K 线,所有的吸收标志都没有了」。

**我验证的是统计,没验证 viewer 实际喂进来多少。**

```python
RANGE_DAYS = {"1d": 1, "2d": 2, "3d": 3, "7d": 5}
```

viewer 最多只给 **5 个交易日**的逐笔,默认 **1 天**。而一个桶要 **2 个之前的
交易日**才有门槛。实测:

```
加载的交易日数   标记   最后一天的标记
1               0        0     ← 默认设置
2               0        0
3               3        3
5              23        7
```

### 改法:门槛从图上没加载的交易日里取

`_abs_seed_profile()` 用 `delta_bars.load_cached()` 读过去最多 20 个交易日的
每分钟买卖量,按桶算出量尺和门槛,喂给 `_absorption_flags` 当起点。按
(代码, 日期, 桶宽) 记忆,因为它是在重绘里读的。

**新加的 `load_cached` 绝不重建**:`load` 在请求超出缓存时会回 ticks.db 重建,
那张表光 SOXL 就 4900 万行 —— 在一次重绘里是几分钟。读不到就返回 `None`,
调用方照旧降级,只是少掉早盘那几个标记。缓存命中 0.13 秒,之后 0.01 秒。

**只取被判定那天之前**:种子的 `end` 是 `before_day - 1 分钟`,不碰当天。

修完:

```
加载的交易日数   标记   最后一天的标记
1               6        6
2              18        8
3              31        8
5              43        8
```

最后一天 6 → 8 的差是 λ 和 ATR 的续窗仍然需要帧内的上一个交易日;只加载一天
时这两个要在当日内热身,所以早盘少两个。门槛这条路已经通了,这个留着。

### 测试

`test_absorption_marker.py` 14 → **21**,`test_delta_bars_cache.py` 4 → **7**。

两条是**变异抓出来我漏了的**:

- 「种子不切 RTH」漏掉,因为我的 fixture 全是 RTH 的行,**它根本分辨不了**。
  改成每个交易日带一根 09:30(盘前最后一根)、量大到 RTH 里没有可比的,再断言
  它没有进第一个 RTH 桶 —— 顺带钉住 `mins > lo` 和 `mins >= lo` 的区别。
- 「种子被调用方改掉」漏掉。种子是记忆过的,而调用方往里 append 帧内的交易日:
  不拷贝就会把**这一帧的当天**喂进**下一帧的门槛**,等于一帧之后自己参与设定
  判定自己的阈值。改成断言重绘两次之后缓存里的长度不变。

变异 6 个全部抓住。

### 一处没查清

全量跑第一遍时 `test_collector_targets.py::test_subscribe_kwargs_are_passed_through`
挂了一次,单独跑过、随后两遍全量也过(1306 passed)。那条测试比较文件 mtime,
和这次改的东西没有交集,暂时记在这里而不是当作没发生。

---

## v0.76.0 — 采集器加单实例锁：上一代 scheduler 的孤儿还在写同一个库 (2026-10-27)

### 怎么发现的

用户贴来一段 `[ob_collector]` 的 traceback,问 scheduler 出了什么事。
**scheduler 没事** —— 它还活着,而且就在报错 49 秒后正常启动了当晚的采集器。
那段 traceback 是 `logging` 自己的 `handleError` 打的,不是崩溃。

倒着读才是因果链。被记录的那条消息在最后一行:

```
Push callback use too much time: conn=... proto=3013 time=9.530991554260254
```

推送回调卡了 9.5 秒 → SDK 写这条 WARNING → `TimedRotatingFileHandler` 去
rename 共享日志文件 → 被别的 moomoo 进程占着 → `PermissionError: [WinError 32]`
→ logging 把错误打出来继续跑。

`order_book_collector.py` 里早有一段注释说明 `%APPDATA%\com.moomoo.OpenD\Log\
py_*.log` 是机器上所有 moomoo 进程共用的,并且用 `set_futu_debug_model(False)`
把 DEBUG 级的每条推送关掉了 —— 但 "Push callback use too much time" 是
**WARNING**,过不了那个滤网,旧的缓解措施挡不住。

进程表才是答案:

```
tick_collector       16184   10/25 20:19   父进程 22092 ← 已经死了（孤儿）
order_book_collector 14680   10/25 20:19   父进程 22092 ← 已经死了（孤儿）
main.py scheduler    29988   10/26 13:31
tick_collector       29596   10/27 18:11   父进程 21020 ← 当前 scheduler
order_book_collector 37492   10/27 18:11   父进程 21020 ← 当前 scheduler
```

两代采集器在同时跑。`order_book_store` 是 **SQLite**(不是 DuckDB),多写者在
写锁上排队,而 `insert_snapshot` 是**同步跑在 SDK 推送回调线程上**的 —— 回调
被写锁堵住就成了 9.5 秒,同时两边还往同一张表里写重复快照。

顺带纠正之前记录里的一条:进程表里每个逻辑进程是两条,venv 的 `python.exe`
和它 exec 出来的 uv `python.exe`。那是 shim,不是重复。**真正的重复是跨代的
孤儿。**

### 根因

```python
if self._ob_proc is None or self._ob_proc.poll() is not None:
```

`_launch_collector` 的守卫只知道**自己这一代 scheduler 启的进程**。上一代
scheduler 没走 `_kill_collector` 就没了(崩了或直接关窗),它的采集器留在那儿,
新 scheduler 看不见,照样再起一个。

### 改法

`core/single_instance.py`:对一个打开的文件加**建议锁**(Windows 用
`msvcrt.locking`,其它平台用 `fcntl.flock`),两个采集器各持一个名字。

**不是 pid 文件**:锁由内核在持有者退出时释放,无论它是正常退出还是被 kill,
所以被杀掉的进程不会留下陈旧的锁。pid 文件会,而从那种状态恢复要靠猜一个
记下来的 pid 是不是还是同一个程序。pid 另写一个文件,**只用于报错信息**。

`wait_s=8.0`:scheduler 杀掉旧的紧接着就起新的,如果在半秒的重叠上直接失败,
结果是一个都不剩。

拿不到锁 → `exit(2)`,错误信息里带上持有者 pid。

### 测试

`tests/core/test_single_instance.py`,8 条,**全部跨进程**:同进程内的检查在
一个只靠模块级变量记状态的实现上也会通过。

持有者进程**自己报 pid**,不用 `proc.pid` —— venv 的 `python.exe` 是 shim,
真正拿锁的是它 exec 出来的子进程。这一条是写测试时踩出来的,和进程表里每个
采集器都显示两次是同一回事。

变异 7 个全部抓住(锁没加 / 拿不到也不报错 / `wait_s` 被忽略 / `wait_s=0` 死等 /
pid 不写 / pid 写失败就崩 / 不同名字共用一把锁)。

另外跑了一次端到端:锁被占着时,真正的脚本 `exit=2` 并打印 already running;
锁空着时同样的命令 `exit=1` 卡在 config —— 所以拒绝的是锁,不是别的。

全量 1291 → **1299**。

### 还没做

- 推送回调里同步写 SQLite 这件事本身没动。孤儿清掉之后争用没了,但一个写者
  遇到长 checkpoint 仍然会堵住回调。要彻底解,得把 `insert_snapshot` 挪到队列
  后面的写线程里。
- scheduler 这边没加「启动时扫一遍有没有同名旧进程」。有了锁就不需要了 ——
  旧的还在跑,新的自己会退,日志里说得清清楚楚。

---

## v0.75.0 — 吸收标记的门槛改成按时段自适应；红绿灯换回红绿 (2026-10-27)

### 1. 为什么 10:30 那根明明是 −0.87 的大流量却没有标记

用户报的现象:「基本只有开盘那一会有标注,后面的时段都没有」。量出来的原因
不是严格,是**门槛被开盘炸出来的值顶住了**。当天 SOXL:

```
时段          量尺中位    |x| 中位   G 中位   过门根数
04:00-09:30    2,097      0.38     1.21      101
09:31-10:00   10,409      3.13     3.60       14   ← 标记几乎全在这
10:01-10:30   55,451      0.12     4.21        0   ← 用户问的那根在这
```

`|x|` 的中位数是 0.12,门槛 4.21 —— **门槛是当时典型流量的 35 倍**。那根
delta_r −0.87 已经是极端单边,但 `x = 净流量 / 量尺`,量尺这时已经 55,451,
再单边 `|x|` 也就 1 左右。门根本过不去,后面两条压根没轮到。

根因在 `_absorption_flags`:它**按交易日切,不按交易时段切**,而 `_render`
不调 `_filter_sessions`(那函数只有成交量剖面在用,`_active_sessions()` 现在
还返回空集)。于是盘前和夜盘的 bar 和盘中装在同一批滚动窗口里,两者的量差
**25 倍**:

1. **开盘爆发** —— 09:31 量跳上去,`scale`(滚动中位数)还全是盘前 2,000 股
   的 bar 拼的,`x` 冲到 9.47、20.37
2. **开盘后死区** —— `G` 是 `|x|` 近 60 根的 80 分位,那批炸出来的值要在
   窗口里待满 60 根,于是 10:01–11:00 的门槛被顶在 2–4

全样本 136 个交易日:**55% 的标记落在 RTH 之外**(盘前 35% + 盘后 20%),而
10:01–10:30 一共 **1 个标记**。

而 `backtest/absorption.py:116` 写得很清楚:

```python
hh = g.index.hour + g.index.minute / 60
r = g[(hh > 9.5) & (hh <= 16.0)]      # "RTH 09:31–16:00，夜盘与盘前不参与"
```

**研究排除盘前夜盘,viewer 没有。** 画在图上的东西和它引用的测量不是一回事。

### 2. 改法:量尺和门槛都按时段取

- `scale(t)` = 同一个 15 分钟桶、过去若干个交易日的总量中位数
- `G(t)` = 同一个桶、同样那些交易日的**净流量** 80 分位 ÷ scale
- λ、残差标准差、ATR **跨交易日续窗**,只有 `dp` 不跨 —— 隔夜跳空是流量
  解释不了的价格移动,所以每个交易日的第一根永远不标

两个细节是跑出来才发现的:

- 门槛原本想取「过去几天同一桶 `|x|` 的 80 分位」,但 `|x|` 要先有 scale,
  scale 又要先有历史 —— **自举了两轮,到第五个交易日才有门槛**。改成取
  **净流量**的分位再除以 scale:scale 在相邻交易日里是平的,两者是同一个
  检验,而原始量不依赖任何东西。
- 光有时段门槛,**09:45 之前仍然一个标记都没有** —— `ATR14` 在当日内从头
  算,前 14 根 `y = Δclose/ATR` 是 NaN。ATR 也跨日接上(当日第一根的 TR 取
  `high − low`,不让跳空进去)之后才有。

参数几乎无所谓:桶宽 10/15/30 分钟 × 回看 5/10/20 个交易日,九种组合都落在
每天 6.3–6.6 个标记、11:00 之前占 16–18%。回看 5 个交易日就够,这点对 viewer
很重要 —— 加载范围不一定有三个月。**至少要 3 个交易日**才会出现任何标记,
写进 checkbox 的 tooltip 了。

跑在 112 个交易日上(经 `_absorption_flags` 本身,不是复制品):

```
757 个标记，每天 6.8（原 814 / 7.3）
   09:31-10:00    26   0.23/天    ← 原来 0
   10:01-10:30    23   0.21/天    ← 原来 136 天共 1 个
   10:31-11:00    72   0.64/天
   11:01-16:00   636   5.7 /天
```

### 这个标记仍然是反的，而且更明显了

| 视野 | ▲ 空头吸收（名字说该涨） | ▼ 多头吸收（名字说该跌） |
|---|---|---|
| 1 根 | **−0.257** [−0.318,−0.200] | **+0.263** [+0.207,+0.322] |
| 5 根 | −0.302 [−0.437,−0.185] | +0.264 [+0.194,+0.348] |
| 10 根 | −0.268 [−0.433,−0.127] | +0.264 [+0.145,+0.381] |

(修之前是 −0.193 / +0.204。)把盘前垃圾和开盘那批假信号清掉之后,幅度更大、
区间更窄 —— 它不是噪声,是**稳定地反着**。和「量到的是滞后,不是承接」一致。
画它的理由没变:提醒哪里值得看,不拿它决策。

### 3. 红绿灯的金色被读成黄灯

v0.74.9 修「负值却是绿的」时**矫枉过正**:当时把方向色整个禁掉,换成热力图
那套金/紫(`_UP` / `_DOWN`),理由是「任何会被读成方向的颜色都不合适」。但这
个徽章是当**红绿灯**用的,金色在红绿灯里就是**黄灯** —— 一个 `+0.88 heavy
flow` 看起来像在警告。

真正该修的是让色相跟着符号走,不是取消色相:**零上 candle 绿、零下 candle
红,亮度仍然表示闸门过没过**。金/紫留在它该在的地方(热力图和 delta 标签的
买方/卖方主导)。

### 测试

`test_absorption_marker.py` 10 → **14**,`test_dcvd_flow_gate.py` 19 条重写两条。

新增的四条各管一条性质:

- `test_only_rth_is_marked` —— 盘前塞一根铁定的吸收 bar,不许被标
- `test_the_first_bar_of_a_session_is_never_marked` —— 每个交易日第一根都
  做成「如果跳空算涨跌就会被标」的样子。**不这么做这条是空转的**:本来没有
  哪根第一根碰巧够格,变异测试才说得清是哪一种
- `test_a_session_is_marked_before_its_sixtieth_bar` —— 续窗的意义
- `test_the_open_does_not_set_the_gate_for_the_whole_morning` —— 盘前 + 盘中
  两段的 fixture,一个交易日一个 plant(同一天塞五个,后面几个会被前面抬高的
  ATR 和残差标准差吃掉),对照组跑整天滚动窗口

fixture 本身也踩了一次:原来的薄盘前用 `_quiet(vol=2000/25)`,而 `_quiet` 的
不平衡量是固定 400 股 —— 在盘前量级上把 buy/sell 打成**负数**,每根都掉到
300 股地板以下,于是污染根本没发生,对照组是空过的。

变异:吸收 7 个全抓住(不过滤 RTH / ATR 不接 / λ 不接 / 门槛退回滚动 /
跳空当涨跌 / 方向写反 / 门槛不除量尺),红绿灯 4 个全抓住。

全量 1287 → **1291**。

### 4. typing

用户问「代码缺乏数据类型的 typing 限制?」—— 这次新写的三个函数确实一个注解
都没有,已补齐(`np.ndarray` / `tuple[np.ndarray, ...]` / `dict[int,
list[np.ndarray]]`)。全文件 209 个函数里 171 个参数与返回都标了、20 个标了
一部分、18 个基本没标(多数是 `__init__` 和早期的小工具函数)。

---

## v0.74.12 — 多日 VP 的价位被自己的线划掉了 (2026-10-27)

VAH / POC / VAL 的标签锚点是 `(1.0, 0.5)` —— **垂直居中在自己的价位上**，而线
就画在那个价位。7pt 等宽字号下，一条 1–2px 的线从数字正中间横穿过去，
`93.12` 读起来像 `93.12` 被划掉。POC 更糟：它的线宽是 2，一半在价位上方。

三处一起改：

- 锚点改成 `(1.0, 1.0)` —— 标签**坐在**价位上方，线变成它自己的下划线，
  而不是删除线。线本身一根都没断。
- 加 `fill`（画布背景色 alpha 225）—— 每段最宽的那根剖面条正好结束在标签
  锚点上，标签又是向左展开的，所以剖面条**按构造**就压在数字底下，不是
  碰巧。价格路径也从这里穿过。
- `setZValue(20)` —— 价格路径和下一段的 bar 都是在标签之后画的，z 相同时
  会盖在数字上。

`_place_labels()` 再抬 3px：锚点在底边，而 POC 的 2px 线有一半在价位上方，
正好啃掉标签的最后一行像素。抬升用像素算（和那里的 11px 挤开间距一样），
因为「贴着」是屏幕距离，不是价格距离。

### 测试

`test_multi_vp_window.py` 19 → **24**。

关键是**字形和线是同一个颜色**（`color=_qc(col)`），所以数颜色像素分不出
删除线和数字本身。分得出的是**连续性**：删除线是横贯整个标签的一段不断的
像素，而 7pt 数字的任何一行都不是。所以量的是每一行最长的连续段。
修之前 100%，修之后 5–6%（那是竖笔画）。

带一个**对照**：同样的量法沿着 VAH 线自己量一遍，必须量到 ≥25px 的连续段。
没有它，上面那条会因为**什么都没量到**而通过 —— 这一季已经栽过三次了。
对照用像素不用比例：价格路径每段都要穿过价位线几次，连续段被切成几块，
重点是其中一块远长于数字竖笔的 5–6px。

底色那条是**声明式检查，不是像素检查**，而且是故意的：标签框里保持背景色的
比例确实能分开两种情况（离屏渲染 87% 对 61%），但同一对数字在真实显示器上
是 77% 对 65% —— 子像素抗锯齿给字形边缘上了色。阈值卡在 65 和 77 之间等于
在断言字体渲染栈。z 序那条才是让底色盖在 bar 上而不是被盖住的保证。

变异五个全部抓住，每个都正好被负责那条性质的测试抓住：锚点退回居中 →
`test_the_label_clears_its_own_level`；去掉底色 → `test_every_label_carries_a_backdrop`；
去掉 zValue → `test_a_label_is_painted_over_everything_it_names`；抬升归零 →
`test_no_row_inside_a_label_is_an_unbroken_line`；抬升过头 →
`test_a_clear_label_stays_on_its_level`。

值得记一笔：**只加底色就能让删除线消失**（底色在 z=20 上，把框内那段线盖掉
了），锚点那一改在像素上是冗余的。留着是因为那样线会被啃掉一段，而现在
线一根不断、标签也不挡自己标注的那个价位。

---

## v0.74.11 — 调止损止盈会把图退回去；吸收标记进 drill (2026-10-27)

### 1. 调滑块会丢掉「再看一根」走过的根

`syncOut()` 为了把止损止盈线画出来，临时塞一条 `ans` 记录：

```js
ans[q.id] = {choice:"enter", stop, target, targetR:rr, preview:true};
draw(q, false); delete ans[q.id];
```

而 `markOf()` 一看到 `ans[q.id]` 存在就改读 `a.waited | 0` —— **这条预览记录
没有 `waited`，读成 0，图当场退回原始决策根**。同一行上面的
`levels(q, sa, ta)` 也不传 `m`，于是**止损止盈的价格是按没走之前那根的入场价
算的**。

`submit()` 一直是对的（`const m = q.mark + step0`），所以**存档里的答案是对的，
屏幕上显示的是错的** —— 这是最坏的一种形状，因为 drill 是靠屏幕教的。

修法：先取 `markOf(q)` 再塞预览，把 `m` 传给 `levels()`，并给预览记录补上它
代表的那个 `waited`。

### 2. 吸收标记上 drill

viewer 的 `_abs_day` 原样跑在**整个交易日**上（λ、残差标准差、流量门槛都是
60 根回看，从题目那 181 根窗口中间起算会把整个预热期算进题里），结果按
`ab: [[▲ 下标], [▼ 下标]]` 写进题库 —— 两个下标数组比 181 长的 0/1 数组小
一个量级。

**迁移不是重建**：`heatmap()`/`bubbles()` 读的 `order_book.db` 只留几天，题库
靠 `--append` 攒着老交易日的快照。题目 `id` 不动，已答的题一条不丢。
c0 869 / c1 867 / mine 121 道的窗口内有标记。

画法和 viewer 一致：**▲ 金色在 K 线下方 = 空头吸收**（空头**被**吸收，重卖
但价格不跟，买方吃掉了），**▼ 紫色在上方 = 多头吸收**。空心，不盖住它要
标注的那根。只画到 `last` —— 未揭晓那段的标记会泄题。

### 这个标记是反的，而且测得很干净

109 个交易日、814 个标记，**八个视野全部、三个时段全部，符号一致地反着**：

```
  视野      ▲空头吸收（名字说该涨）        ▼多头吸收（名字说该跌）
   1 根   -0.193 [-0.237,-0.151]     +0.204 [+0.170,+0.243]
   5 根   -0.239 [-0.330,-0.160]     +0.215 [+0.161,+0.274]
  10 根   -0.228 [-0.354,-0.108]     +0.216 [+0.133,+0.307]
  30 根   -0.163 [-0.358,+0.018]     +0.208 [+0.052,+0.378]
  60 根   -0.320 [-0.630,-0.029]     +0.371 [+0.049,+0.688]
```

区间是按**交易日**自助法算的（同一天的标记共享绝大部分未来窗口，按标记重抽
会把区间报窄好几倍）。▼ 那一列**每个视野都不跨零**。

讲得通：λ 是 60 根回归，一根「重卖而价格没跟上」的 bar，残差为正不代表卖压被
吃掉，更可能是**价格还没跟上来**。所谓吸收，量到的是滞后，不是承接。

所以它仍然只是个**提醒哪里值得看**的标记，不是方向信号 —— 画它的理由没变。

### 测试

drill 冒烟 85 → **92**。

两处**本来会蒙混过关**的，都是变异测试抓出来的：

- 「未揭晓的标记不画」原本包在 `if (future.length)` 里，而选中的那道题恰好
  没有未来标记，**整条空转**。改成专门挑一道决策根两侧都有标记的题。
- 探针按 `n === 3`（三点路径）筛三角形。但画在 `last` 之外的标记读到的是
  `undefined` 价格，描的是 NaN 路径，记录器把非有限点滤掉后 `n` 是 0 ——
  **恰好漏掉了能证明泄题的那些**。改成按颜色筛，形状另外断言。
- 「图没退回」原本数两点描边的根数，但剖面轨、止损止盈线、决策线都是两点
  描边，常数大到退回三根仍然过关。给录制器加上 x，改成量**K 线**画到多右；
  canvas 全局最大 x 是剖面轨那条横线钉死的 918，看不见任何退回。

变异七个全部抓住。

---

## v0.74.10 — drill：2 + 空格直接提交，止损止盈根本没机会调 (2026-10-27)

`kbConfirm` 的规则是「确认手上这一步」，而选完入场之后，手上那一步被算成了
**提交**。于是 `2` 然后空格当场交卷，两个滑块一次都没碰。

### 这个默认值从来没对过

查了存档里的 192 笔入场：

```
  两个滑块都保持默认 1.00 / 2.00 的： 0 笔   （0.0%）
  止损保持 1.00 的：                  3 笔   （1.6%）
  止损取值 46 种，止盈 68 种
```

**一次都没有。** 所以「一下空格就提交」不是一条快路，是一条每次都会把正在
练的那部分答案丢掉的路。

### 空格改成走一格

```
  选好 ──空格──> 调止损 ──空格──> 调目标 ──空格──> 待提交 ──空格──> 提交
```

`3` / `4` 仍然直接跳到某一格，`5` 仍然从任何位置立刻提交 —— 想用默认值的
快路还在，只是不再是手滑就会走上的那条。**放过没有滑块，仍然一下空格就提交**，
便宜的答案没有变贵。

提示行跟着报当前在哪一格（`空格 去调止损 → 目标 → 提交`），因为一个没有可见
状态的模态键盘，正是「想调目标结果动了止损」的来源。

### 自己改出来的一个回归

`submit()` 之后 `#sl` 仍然留在画面上，所以新加的那一支在揭晓后依然成立，
回车于是走回止损滑块而不是翻页。用处理器其余部分已有的 `!$("b-go").hidden`
（还在答题）挡住。**是旧的那条「揭晓后回车该翻页」抓到的** —— 那一段本来就是
为这类键位冲突写的。

### 测试

drill 冒烟 80 → **85**。新增：2+空格不提交、空格走完四格、放过仍然一下提交、
`5` 从入场直接提交。

另外修了两条**本来会蒙混过关**的旧断言：老的「空格退出滑块」在新行为下依然
为真（只是含义变了），而紧接着的 `4` 测试会从它本该自己创建的状态开始 ——
两条都重写成断言新的落点。

变异四个全抓住：退回原 bug、止损之后不去目标、放过也被迫走三下、调完目标
就直接提交。

---

## v0.74.9 — DCVD 灯：负读数画成了涨的颜色；标签也漏了中文 (2026-10-27)

截图里是 `● DCVD -0.72  大流量`,**青色**。两个毛病,都是 v0.74.7 带进来的。

### 1. 色相在说反话

上一版把「过流量门槛」画成 `#26a69a` —— 这就是阳线的颜色。于是一个
**重卖**的读数,用这张图里处处表示「涨」的颜色宣布自己。号称不编码方向的
徽章,实际上编码了,而且方向是反的。

根子在于当时的想法是「红绿都取消,用第三种颜色表示强度」,但挑的那第三种
颜色恰好是本图已有的方向色。**在一张已经有配色约定的图上,没有中立的颜色。**

改成跟全图一致的两通道读法:

| 通道 | 含义 |
|---|---|
| **色相** | 符号 —— 金=买、紫=卖,和热力图格子、Δ 柱、远距离蜡烛填色、ABS 标记同一套 |
| **亮度** | 流量状态 —— 过闸门满亮(alpha 255),够 0.4 但量不足减暗(150) |

都不满足时才是灰色(没有值得上色的符号)。绿和红彻底不出现。

```
                      旧            新
  重卖 + 大流量       青 #26a69a    紫 #ab47bc  alpha 255
  重买 + 大流量       青 #26a69a    金 #ffa005  alpha 255
  够 0.4 量不足（卖）  琥珀 #ffa726   紫 #ab47bc  alpha 150
  够 0.4 量不足（买）  琥珀 #ffa726   金 #ffa005  alpha 150
  都不满足            灰            灰
```

注意旧的前两行**同色** —— 买和卖长得一模一样,这才是 bug 的全貌。

### 2. 标签是中文,周围全是英文

`大流量` / `量不足` 混在 BOS、CHoCH、Put Wall 中间。换成 `heavy flow` /
`thin volume`。顺带把注释里引用旧标签的那句中文也清掉了 —— 源码里不留中文。

### 测试

`TestTheLight` 重写,其中一条就是这次报的 bug:**负读数不得画成方向色**,
而且同时禁掉青和红两种,不只是实际发货的那一种 —— 任何会被读成方向的色相
在这里都是错的。另外三条分别钉住「色相跟符号走」「闸门体现为亮度而非另一个
色相」「标签是英文且不含中日韩字符」。

`isascii()` 第一版写错了:徽章开头的 `●` 本来就是非 ASCII,断言把它和要禁的
中文一起拒了。改成只查中日韩字符区段。

变异四个全抓住:退回绿灯(挂 3 条)、色相不跟符号(挂 2 条)、亮度不分档、
标签退回中文。

python 全量 1280 → **1282 passed**。

---

## v0.74.8 — 蜡烛热力图看不清：量占比是挤在低端的，线性映射把它全压成了一团 (2026-10-27)

反馈是「heatmap 颜色看不清楚，能不能调得显著一点」。先量，再改。

### 问题在哪：不是颜色，是 alpha 的映射

每个格子的不透明度来自 `vol_frac = 本格成交 ÷ 本根最大格`，映射是线性的
`alpha = 60 + 170 × vol_frac × (0.4 + 0.6×imbalance)`。

把一整个 SOXL 交易日的 **11,262 个实际画出来的格子** 逐个算一遍：

```
  vol_frac   p10 0.02   p50 0.20   p90 0.83
  alpha      p25 70     p50 86     p90 168
  面积加权平均 alpha                98
  alpha < 100 的占画出来面积的      66.2%
  触顶 (230) 的格子                  2.6%
```

**一根蜡烛内的成交量是挤在一两个价位上的，不是摊开的。** 所以中位格子只占最大
格的 20%，线性映射把它放在 alpha 86 —— 三分之二的画面面积在 alpha 100 以下，
金和紫在深色背景上都化成同一团暗斑。整条曲线的上半段几乎没用上。

顺带一提，`imbalance` 这一项基本在空转：单个价位上的成交几乎总是一边倒，
中位 |ratio| 是 **0.95**。

### 改法：给占比加 gamma，不是给颜色加亮度

```
alpha = 90 + 155 × vol_frac^0.45 × (0.55 + 0.45 × imbalance)
```

和流动性热力图的 gamma 滑块是同一个动作：把挤在低端的分布拉开，**不改变任何
排序**。代价是顶端的动态范围——1% 的格子和 20% 的格子比以前接近了——这是明知
故犯，因为 alpha 120..245 之间的排序还读得出来，63 那一档读不出来。

同一天同一批格子，新旧逐格配对：

```
                     旧      新
  p5                 61     108
  p50                86     153
  p95               208     233
  面积加权均值        98     155
  面积 alpha<100   66.2%    1.5%
  触顶比例          2.6%    2.6%
  成对序关系保持            97.3%
```

翻转的 2.7% 全是原本就几乎相等的格子（旧值中位差 3，新值中位差 2）。

渲染出来量，不只是算：把一根蜡烛画到真正的背景色上取像素，

```
  占比   旧 alpha  离背景   新 alpha  离背景      金紫间距（旧→新）
  0.02      63      58       116     105          45 → 83
  0.20      94      85       165     149          67 → 118
  1.00     230     206       245     220
```

金紫之间的距离也接近翻倍——「两种颜色分不开」和「看不见」是同一个病因。

### 测试

`TestBinLegibility` 四条，断言落在**渲染出来的像素**上而不是公式上，阈值全部
写死、**不从 `_HM_GAMMA` 这些常数推导**——一条用被测常数算期望值的测试，常数
改成什么它都过。

变异测试四个全部抓住：整条旧公式、去掉 gamma、只抬地板不加 gamma（三条挂），
以及「一律画满」的常数 alpha（单调性那条挂——它就是为这个写的）。

python 全量 1276 → **1280 passed**。

---

## v0.74.7 — 大流量时 delta_r 不需要到 0.4；viewer 的灯改了，drill 的没改 (2026-10-26)

盘中观察:多次底部反转大幅拉升,而 `delta_r` 只有 0.35 左右、够不到验过的 0.4,
但每次都伴随明显放量。问题因此成立:**大流量时 0.4 还是必要条件吗?**

### 结论:不是。信息在量里,比值只提供方向

`dr1` 是**比值**,`x = (主买−主卖) ÷ median(主买+主卖, 近60根)` 是**量级**。
一根清淡 bar 和一根巨量 bar 可以有相同的 `dr1`。0.4 这条线从来没有量过量级。

60 天样本外(23,400 根),高流量群体内 `|dr1|` 分桶:

```
  0.15-0.25   256   56.2%   +0.310      低流量同桶  +0.069
  0.25-0.35   557   54.6%   +0.269                 +0.111
  0.35-0.45   818   54.5%   +0.270                 +0.084
  0.45-1.00  3139   57.8%   +0.345                 +0.134
```

最低格和最高格**一个量级**,中间格反而最低——非单调、区间重叠,是噪声的形状。
研究截止之后的 5 天新数据独立复现。

增益与频次(对方向匹配的无条件基准,单仓位贪心取):

```
  A: |dr1|>=0.4     11.0 笔/天   +0.293 R   增益 +0.373   3.21 R/天
  B: 高流量          10.3 笔/天   +0.389 R   增益 +0.470   4.00 R/天
  只有 A             9.6 笔/天   +0.157 R                 1.50 R/天
  A ∪ B                         +0.228 R   ← 比 B 单独还差
```

A 的信号多 60%,但持仓重叠,**可取笔数两者都是约 10 笔/天**。并集被「只有 A」
拖低——新数据上那一格是 −0.266。

**和反转没有依赖关系**:高流量里逆势 +0.266 / 顺势 +0.356 / 横盘 +0.312,三种
情形全赚,顺势不比逆势差;高流量里只有 34% 属于逆势。

### viewer:绿灯换成流量门槛

`DCVD_LIGHT` 的三段档位换成三个状态:

| 灯 | 条件 | 标签 |
|---|---|---|
| 绿 | 过流量门槛 | `● DCVD +0.35  大流量` |
| 黄 | `\|DCVD\| ≥ 0.4` 但量不足 | `● DCVD +0.42  量不足` |
| 灰 | 都不满足 | `● DCVD +0.12` |

并集没有采用。0.4 的参考线保留——仍是通用标准,只是不再单独决定绿灯。红色取消:
它编码的是方向,而方向已经在数字的符号和柱子的颜色里,也不是灯该管的事。

灯读的是**同一根** bar 的值和门槛标志:分别取「最后一个有效值」和「最后一个门槛
标志」会在 tape 有缺口的日子把一根的值配上另一根的量。

### drill:灯没改——而这是本次最该记住的一条

> **同一条规则,在「全部 RTH 分钟」上更好,在「已经挑选过的形态」上更差。**

drill 的绿灯原本是「`dr1 ≥ 0.4` **且**身后有翻转」。按流量门槛改写后,在题库
自己的数据上(2:1 口径):

```
             旧绿灯                   新绿灯              该库基准
c0  green    118 题 46.6% +0.398  →   58 题 44.8% +0.345   31.5%
c1  green    105 题 40.0% +0.200  →   77 题 29.9% −0.104   33.6%
```

**c1 上新绿灯低于基准,等于没有信息。** 改动因此撤回。

原因是群体不同:题库每道题的 `mark` 都是**已经被结构条件筛过**的位置,而回测
的群体是每一根 RTH 分钟。在已经条件化的位置上,翻转带着流量门槛没有的信息。
一个在全体上更强的变量,不保证在子群体上更强。

### drill:能看见流量了

题库原本只有比值,没有量级,所以配色怎么改都变不出来。

**迁移而不是重建。** `heatmap()` 和 `bubbles()` 读 `order_book.db`,它只保留几天;
题库是靠 `--append` 一天天攒起来的,存着老交易日的盘口快照。全量重建会把那些
静默换成空的。所以脚本只给每道题补一个 `xs` 数组,其余字段一个字不动,题目 `id`
不变——**已答过的题一条不丢**。覆盖率 92% / 92% / 85%。

`drill_gen.py` 同步加了 `flow_mag_series`,以后 `--append` 的新题自带。

Δr 面板按 `|x| ≥ G` 分亮暗(亮 0.95 / 暗 0.28),和 viewer 的 DCVD 面板同一套
读法:**柱高是比值,亮度是量**。

### 文档

`doc/ORDER_FLOW_GUIDE.md` 新增附录 B,含完整数据、保留意见,以及上面那条
「全体更强 ≠ 子群体更强」。

### 测试

drill 冒烟 78 → 80,python 全量 1276 passed。

- **流量门槛**:7,240 根逐根对照一个独立写的分位数实现,并检查命中率确实在前
  五分之一附近(全相等的数组会满足自比较)
- **流量上图**:锁定**连续一段** fillRect 的 alpha。第一版只问「0.28 这个 alpha
  在不在」,**变异测试直接放行**——heatmap 的格子里恰好也有 0.28。改成找最长的
  连续段再断言亮暗并存,变异立刻被抓
- **viewer 的灯**:三个状态用的是两条规则**真正分歧**的那两格(0.4 以下的大流量、
  0.4 以上的小量),不是随便三个数;标签文字也钉住(颜色是要背的约定,词不是)

四处变异全部验过。

## v0.74.6 — 关掉主窗口，多日 VP 还在；远距离的 heatmap 换成 delta 填色 (2026-10-26)

### 一、关掉 viewer，多日 VP 留在屏幕上，进程不退

三个浮动窗口（LiqHm、DOM、Multi-VP）建的时候**都没给 parent**，所以每个
都是独立顶层窗口，主窗口关掉不会带走它们。`closeEvent` 里专门有一段逐个
关掉它们，注释也写明了为什么：

> Close child floating windows first so their timers/workers stop before
> the moomoo context is torn down. Without this the app event loop keeps
> running (quitOnLastWindowClosed won't fire while they're still open).

**三个里漏了 Multi-VP。** 后果是一串：窗口留在屏幕上没有归属 →
`quitOnLastWindowClosed` 永不触发，进程不退 → 它的 30 秒定时器继续跑，而
主窗口已经把 moomoo context 拆了 → **而 v0.74.3 之后那个定时器是
`force_refresh` 的**，所以一个没人看得见的孤儿窗口会每半分钟开一个新连接
去打 API，一直打下去。

最后这点是 v0.74.3 刚放大的：在那之前它只是空转读缓存。

### 二、远距离时，蜡烛实体改用 delta 填色

heatmap 在一根 0.7 宽的 K 里画逐价位的格子。整天视野下那根只有三个像素，
格子糊成一片——面板开着、每次烘焙都在画它，而什么也看不出来。

delta 的数字标签早就有同样的处理（低于 18 px/根就不画）。这里是实体的同
一个做法：低于 **8 px/根**，实体按该根 delta 的符号实心填充，**金色净买、
紫色净卖，边框保留蜡烛自己的涨跌色**——方向和流向成为两个独立的读数。拉
近就回到 heatmap。

`delta == 0`（那根没有有向成交）保持蜡烛原色，不染金也不染紫：tape 有缺口
不能被读成「买卖平衡」。

**判定在 `paint()` 而不是 `_bake()`。** 图片是按 chunk 烘好、跨缩放复用的，
所以跨过那条线的那一刻，才是它们失效的唯一时刻。

实测（1440 根、每根 20 个价位层）：

```
set_data 交接数据（不烘焙）       5.9 ms
全量重烘 · heatmap 模式         202.3 ms
全量重烘 · delta 模式            91.2 ms
```

**没有重新取数、没有重算 _bar_flow、没有重建 buckets**——delta 数组在
`set_data` 时一次交进去，而 `_bar_flow` 本来就是三个 overlay 共用的缓存。
切换掉的只有烘好的 QPicture，而且只在跨线那一次付钱；同一模式内缩放为 0。

拉远反而更便宜（91 ms），因为整个逐价位 overlay 被跳过了。

暂未做：两套图片各留一份。那样反复拉远拉近从第二次起是 0 ms，代价是内存
翻倍、`set_data` 的脏位失效要同时处理两套。

### 测试

+9，全量 1275 passed。

子窗口那两条钉的是收尾名单：三个全部被关闭并释放，以及 Multi-VP 单独一条
（「关掉 viewer 它还在」就是报上来的现象）。

切换那七条钉的是**代价**，也就是这次真正要保证的东西：同模式内连续缩放三
次重烘 0 次；跨线一次，重烘数量**精确等于** chunks + part + last；阈值两侧
各 0.5 px 验证防常量漂移；`delta=None` 或 heatmap 关掉则永不切换。

两条变异：删掉 `closeEvent` 里的 Multi-VP 收尾 → 子窗口那两条挂；跨线时不
清 chunks → 计数那条挂。后者一开始是**假过**的，因为它只断言「重烘过」，而
`_part` 和 `_last` 本来就每次重烘，改成精确计数才抓得住。

## v0.74.5 — 吸收标记上图，顺带把 DCVD 的亮暗说清楚 (2026-10-26)

起因是一段看不懂的行情：10-26 12:49–13:07，SOXL 涨 1.9%，而几乎每一根
1 分钟 K 的 delta 都是负的。查下来：

- **不是买盘藏在场外**——场外侧签出来 +21,380，交易所侧 −139,988，合计仍为负
- **不是方向标签反了**——中点规则独立签出的方向和 feed 标签一致率 77–78%
- **就是主动卖更多**：窗口内卖方笔数多 34%、单笔重 11%，而价格在涨

也就是教科书意义上的吸收：价格上涨发生在**被动侧**，而 delta 只量「谁跨过
价差」，挂单那一侧它一个字都看不见。

### 一、吸收标记（新增 `ABS` 指标，默认关闭）

金色空心三角在 K 线下方 = 重卖没砸下去；紫色在上方 = 重买没拉上去。触发
条件是 `backtest/absorption.py` 预注册的那个，一字未改：`|x| ≥ G` 且
`|A| ≥ 1.5`。

**它不是入场信号，tooltip 里写死了**：60 个 walk-forward 样本外交易日，
照这些标记做是 −0.361 R（多）和 −0.566 R（空），无条件基准 −0.101/−0.072；
同一道门槛顺着流走是 +0.352/+0.285。画它是因为「看见重卖正在被吃掉」本身
值得知道，不是因为它能用来下单。

两件实现上的事：

- **约 60 根热身期。** 三层滚动窗口串联：20 根才有成交量基准 → 再 20 根 λ
  才有拟合 → 再 20 根残差才有标准差。所以一节行情前 ~60 根永远没有标记，
  不足 60 根的交易日一个都没有。这是正确行为，但不说出来会被当成坏了。
- **按交易日切开算。** 窗口都是回看的，跨过 20:00 会拿昨天的流量拟合今天，
  隔夜跳空还会作为「没有流量解释的位移」混进来。

### 二、DCVD 的亮暗终于有了解释

`_draw_dcvd` 里本来就在算 `x = (buy−sell) / median(buy+sell, 60)` 和
80% 分位门槛 `G`，用途是给柱子分亮度（alpha 215 / 70）。常量和研究里逐字
相同，而 `DCVD_LOOKBACK = 1` 时 `sign(DCVD) == sign(x)`——**那条 +0.352 R
的规则一直就画在屏幕上**。

但 tooltip 只讲了高度那条规则（+0.207/+0.247），对亮暗只字未提，而亮暗
对应的那条明显更强。所以本来打算新建的 FLOW 子图没做：它早就存在，缺的
只是一句话。

### 测试

新增 12 项（marker 10 + tooltip 2），全量 1266 passed。

常量测试直接比对 `backtest.absorption` 的 `WIN` / `FLOW_PCT` / `A_MAIN` 和
`MIN_SIGNED`——以后谁调研究里的参数而不改 viewer，测试就报错，tooltip 里
引用的数字不会变成谎话。

两条变异：去掉流量门槛 → 「大位移小流量」那条挂；改掉 `DCVD_FLOW_PCT` 的
文案插值 → tooltip 那条挂。

过程中有两条测试一开始是**假过**的：一条靠 `x` 恰好为 0 绕开了门槛，一条
在什么都没触发时自动成立。都是变异测试逼出来的。

### 顺带记下来的两个 null

- **A 反过来用**没有用。门槛内 A≥1.5 做空 +0.300，而剩下的 2,138 根 +0.359。
  当初那个 −0.361 不是 A 在反着指路，是「在一个 +0.35 的顺势优势上站了反面」。
  信息从头到尾都在门槛里。
- **λ 分边**（`asym = (λ+−λ−)/(|λ+|+|λ−|)`）也是 null。单独用打不过无条件
  基准（−0.127 vs −0.101）；加在门槛上买方 +0.294 vs +0.287。10-26 那次
  λ− 塌陷、λ+ 飙升是对那个片段的真实描述，不是可预测的状态。

## v0.74.4 — 改了采集目标，正在跑的采集器永远不知道 (2026-10-26)

界面上 Stocks 写着 `US.QQQ, US.SOXL`，`config/schedule.json` 里也是，
**而 ticks.db 里 QQQ 一共 21 笔**，全在 10-25 21:42 的 48 秒内——那是手动
测试留下的，不是采集器采的。

问 OpenD 自己：

```
total_used: 4,  remain: 1996
TICKER: ['US.SOXL']   ORDER_BOOK: ['US.SOXL']
QUOTE:  ['US.SOXL']   K_1M:       ['US.SOXL']
```

四条通道全只有 SOXL。额度剩 1996，所以不是配额、不是权限、不是 QQQ 特殊。

| | 时间 |
|---|---|
| `config/schedule.json` 最后修改 | 10-25 **21:58:53** |
| 两个采集器启动 | 10-25 **20:19:58 / 20:20:38** |

采集器比配置早启动 1 小时 39 分。`tick_collector` 只在 `main()` 里读一次
config，之后看门狗重订阅用的是内存里那份 `codes` 闭包——**改配置对活着的
进程毫无影响，而界面不给任何提示**。这和多日 VP 那个「每 30 秒刷新」是同
一类病：UI 报的是意图，不是实际状态。

### 热覆盖

看门狗本来就每 60 秒醒一次，而且 `codes` 是个 list，`_try_subscribe`、
`_rebuild_ctx`、保留期 prune 读的都是同一个对象。所以热加载就是**原地改
这个 list**：比 mtime → 读 targets → 求差 → unsubscribe 掉的、subscribe
新的。其它三处自动跟上，不用各自知道有这回事。

新模块 `analysis/collector_targets.py`，两个采集器各接一行。

拒绝的情况比正常路径更要紧：

- **空 targets 不执行**——照做就会退掉所有订阅。短暂过期好过停止采集。只警告一次
- **半写入的文件不执行**——scheduler 是整文件重写，poll 可能正落在中间
- **subscribe 被拒 → 不记录为已应用**，下一个 tick 重试
- **unsubscribe 失败 → 照样从清单移除**——已经不要了，留着只会被 `_try_subscribe` 加回去

scheduler 存盘后多一行日志，说清楚是热生效还是要等下次启动。

### 测试

新增 17 项。调用记录改成 tuple 子类，原有断言（`start, end = calls[0]`、
`calls == []`）一个字没改。其中两项跑真正的看门狗循环，而不是只测那个类——
把 `reloader.poll(...)` 换成 `None` 做变异，它们立刻挂。

### 已知遗留

当时还同时跑着**两份** tick_collector 和两份 order_book_collector
（20:19:58 一份、20:20:38 一份），都往同一个 SQLite 写。`_launch_collector`
的条件是「进程不存在或已退出」，所以活着的永远不会被重启，但也拦不住第二次
启动。本次未处理。

## v0.74.3 — 多日 VP 的「实时」其实一整天都在重播早上那一份 (2026-10-26)

面板每 30 秒刷一次，图却一动不动：现价 87，当日 slab 还停在 82。

缓存里的证据是干净的 —— SOXL 1m 当日只有 **53 根，最后一根 00:52**，正是凌晨
打开面板那一刻。之后每一次刷新都是缓存命中。

```
2026-10-23   1201 根   .. 2026-10-23 20:00
2026-10-25    239 根   .. 2026-10-25 23:59
2026-10-26     53 根   .. 2026-10-26 00:52   ← 之后再无新数据
```

链条在 `KlineStore.missing_days`，而且是写在它自己的文档里的：

> Today is treated as present if it already holds a bar, which keeps
> repeated intraday calls off the API without ever freezing a partial
> day into the coverage table.

live 窗口问的是 10-25 → 10-27：10-27 在今天之后被跳过，10-25 已覆盖，10-26
**有 bar 就算在** → 不缺 → `fetch_klines` 直接返回缓存。

这条规则对回测是对的（否则每次调用都打 API），**所以不去改 store**，改在调用方：
整个程序里只有这个面板要的是「尾巴」，那就由它自己说出来。live tick 现在带
`force_refresh=True`。

### 顺带一个一直在的性能坑

`Days` 调到超过数据源能给的天数时，缓存永远填不满，于是
`len(self._cache) < want` 恒为真，**每一次 30 秒的 tick 都会去拉整个窗口** ——
Days=6 就是 26 天，而且是在主图共用的那条 GUI 线程上。把 live 分支提到最前面，
顺手修掉：tick 永远只问 2 天。

### 状态栏现在报最后一根的时间

「refreshed every 30s」是对定时器的承诺，不是对数据的承诺 —— 喂死了的数据长得
一模一样。现在写成 `· = in progress, last bar 00:52, refreshed every 30s`，
这次这种情况扫一眼就看得见。

### 测试

17 → 21 项。调用记录改成 tuple 子类，原有断言（`start, end = calls[0]`、
`calls == []`）一个字没动。四条新的：tick 必须要 fresh、真正发请求的 reload
不许 force、`Days` 超出数据源时 tick 仍只问 2 天、状态栏含最后一根的钟点。
把 `force_refresh=fresh` 改回 `False` 做变异，第一条立刻挂。

已知遗留：这个文件里有测试失败时，模块级 `qapp` 的 teardown 在
`processEvents()` 上会 abort，把失败信息盖掉一半。先前就有，与本次改动无关。

## v0.74.2 — 等过之后图跟着决策那根走；「再看一根」改用 d，上限 15 根 (2026-10-26)

### 快捷键没撞，但按钮在骗人

`.` 和下一题并不冲突：翻题是 `→`/`Enter`/`n`，`.` 在答题前走一根、答完走揭晓
的 K，两边靠播放条的显隐隔开，不会同时触发。真正撞的是**按钮上印着 `→`**
（`→ 再看一根`），而 `→` 去的是下一题 —— 照着按钮按，就翻页了。

给它自己的键 `d`，按钮上的箭头去掉。顺手把 `.` 的双重身份也取消：一个键按状态
变意思，正是会按错的那个键。

### 图还停在形态那一根

等待功能把**算术**挪到了决策那根 —— `entryOf`、`settle`、表头都读等后的 K ——
但**画图没挪**。于是规则线、加粗的那根蜡烛、RSI 和 Δr 的圆点、入场线、结算视野，
全都留在原地，而引用的价格来自别处。**图说一套，判定说另一套，而决定的时候
你只看得见图。**

其中两处不是观感问题，是真 bug：

| 位置 | 症状 |
|------|------|
| 命中箭头 | `settle()` 没传决策根，等过的题按形态根重算，箭头画在错的蜡烛和错的价位上 |
| 结算视野遮罩 | FWD 从形态根起算，暗区开始得太早，交易真正走过的 K 看起来在界外 |

共 11 处改为决策根。留在形态根上的：`low0` 和确认位让价（它们描述的是形态本身），
另外等过之后在形态根上保留一条很淡的竖线 —— 新到的那几根是对着它读的。

### 可以等的根数 10 → 15

天花板是 **30**，不是口味问题：每道题带 60 根未来，结算视野 FWD=30，等 k 根
只在 k ≤ 30 时还留得下完整窗口。超过之后，等过的题会在一个被截短的窗口上结算，
然后**继续和没等过的题放在一起比**——这种退化不会报错，只会让数字慢慢失真。
15 留了一半余量。

### 测试

冒烟 76 → 78 项。新增的一条钉的是**图**而不是算术：录下 canvas 的 `fillText`，
入场标签上的价格必须等于决策根的 `entryOf`。把 `ep` 改回 `q.entry` 做变异，
这条立刻报 `the entry line still quotes the setup bar: fillText:入场 248.53`。

键盘那条改成：答题前 `d` 走一根、答完 `d` 不再生效、`.` 任何时候都不碰决策根。

另一条钉的是上面那个天花板本身，而且钉的是**不变量不是数字**：遍历全部题库，
`未来根数 ≥ WAIT_MAX + FWD`。把上限改成 40 做变异，它报
`2026-06-17_1334_浅回调_c1: 60 bars of future cannot carry WAIT_MAX 40 + FWD 30`
—— 以后谁再想往上抬，先过这一关。

## v0.74.1 — 多日 VP 的「RTH only」改为默认关闭 (2026-10-26)

周一凌晨 00:56 打开面板，它停在上周五 10-23，看起来像是落后了三天。查下来
每一步都是对的：10-24/25 是周末，今天 10-26 的夜盘从周日 20:00 已经走了 292
根，但**盘中一根都没有**（09:30 开盘还有八个半小时），而「RTH only」勾着时
15 根的门槛算的是盘中根数。

```
交易日        全部根数   其中RTH   时间范围
2026-10-23     1200      390    10-23 00:00 → 19:59
2026-10-24        1        0    10-23 20:00            ← 周五收盘后的孤儿，被门槛挡掉
2026-10-26      292        0    10-25 20:01 → 00:52    ← 今天，纯夜盘
```

每一条规则都对，合起来的结果是**一个停在三天前的日期，而面板没说为什么**。
这个开关存在的理由（盘外成交稀薄、会把价值区拉宽）是真的，但它不值得用
"大半天时间里面板看起来是坏的"来换。改成默认关闭；要那个过滤的时候再勾。

### 测试

两条，钉的是默认值**和它的理由**：默认必须是关的；一个只有夜盘的交易日在
关闭时出现、勾上时消失。后者直接复现了这次的情形。

## v0.74.0 — 习题可以「再看一根」：最多等 10 根再决定 (2026-10-26)

题目原本逼你在形态出现的那一根上二选一。那不是实际做的决定 —— 真实的念头是
「再等五分钟看看会不会回踩」，而页面没有任何方式表达它。**所以它测的是一个
挨着决策的东西，不是决策本身。**

### 不用重新生成题库

```
每题 181 根，mark = 120  →  决策后有 60 根
结算窗 FWD = 30 根
所以等 k 根仍有完整窗口，只要 k ≤ 29；这里封顶 10
```

`levels()` 只依赖 entry/atr/dir，`settle()` 的起点就是 `mark+1`，`drs1`/`drs5`/
`rsi` 都是整窗数组。换成「决策那一根」是参数化的事，不是重算数据。

### 什么跟着走，什么不动

**跟着走**：入场价、结算窗口、规则红绿灯、顶部读数 —— 它们描述的是你**在哪一根
上做决定**。

**不动**：`mark` 那条竖线。它标的是形态出现的位置，看着后面几根相对它怎么走，
正是等待这件事的全部内容。

### 顶部读数必须跟着，否则是在骗人

等了 5 根还显示形态那根的收盘价和 Δr，就是把过期数字当现价给你。`rsi`、`drs1`、
`drs5` 有整窗序列，跟着走；**`dr15` 和 `rsi5` 只有形态那一根的标量，等待之后
显示「—」** —— 没有读数好过一个伪装成当前值的旧读数。

### 揭晓给出反事实

两种结算都来自同一组数组，所以这个对照是免费的：

```
你等了 10 根。入场价 150.99 → 151.40（等到了更好的价）
同样的 1.00 / 2.00 ATR，形态那一根就进是 −1.00 R（第 6 根触及止损），
你这笔是 +2.00 R —— 这次等对了（差 +3.00 R）。
```

**没有这一段，等待就学不到东西** —— 你永远不知道那次等待是赚是赔。

### 等过之后不引用基准率

测出来的命中率量的是「在形态那一根入场」。延迟入场是另一个总体，页面明确说
「等过之后没有基准率」，用的是「我的交易」那套题已有的 `nobase` 规则。

### 入场价的一个小不一致，是刻意保留的

形态那一根仍用 `q.entry`（三位小数），等待后的用 `q.c[m]`（两位）。生成器就是
这么存的，而**已有的 817 条答题全是按前者结算的** —— 统一精度会让它们的历史
统计全部漂移。延迟入场没有历史包袱，用数组值。

### 操作

工具栏多一个「**→ 再看一根 (k/10)**」，快捷键 **`.`**。一次一根，因为等待本来
就是这么发生的:每一根都是一次「要不要继续等」的小决定。**不能回退** —— 看过的
K 线收不回去，能撤销的等待不是等待。

`.` 在答题前后是同一个动词(再走一根)，答题前走的是决策那根，答完归播放。

### 测试

smoke.mjs 增加 WAIT 一段 10 项，全量 76 项，另用 3 个 `SMOKE_SEED` 跑过。
七个故意的变异（不封顶、settle 忽略决策根、不记 waited、基准率不屏蔽、
markOf 忽略记录、表头不跟着走、不给反事实）各自都被抓住。

其中一条专门钉**向后兼容**：没等过的题不写 `waited` 字段，结算结果与改动前
逐位相同。

## v0.73.0 — profile 标签泄漏修复：一条常驻连接取代每次重建的闭包 (2026-10-25)

v0.72.0 用 5 秒限流把这个泄漏压住了，没有修它。现在修掉了。

### 症状

`_rebuild_session_profile` 每次重建定义四个 pin 闭包、连接到 ViewBox 的
`sigRangeChanged`、并断开上一次的四个。断开之后那些闭包**仍然可达**，连带把
它们捕获的标签一起留住：**每次重建漏 4 个 TextItem**。

### 为什么——五个假设全部被证伪

| 假设 | 验证 | 结果 |
|---|---|---|
| pyqtgraph 的 `GraphicsItem` 自己连到 view，被丢弃时不断开 | 手动断那两条连接 | +40 还是 +40 |
| 两个面板共用 `_profile_pin_conns`，断到了别的 ViewBox 上 | 查两处的 widget | 同一个 |
| `disconnect` 静默失败 | 给它插桩 | 0 次失败，且旧闭包确实不再被触发 |
| PyQt 的槽代理要等延迟删除 | 显式派发 `DeferredDelete` | 无变化 |
| `connect(lambda)` + `disconnect(conn)` 普遍泄漏 | 隔离测试，普通 QObject 和真实 ViewBox 各 20 轮 | 都干净释放 |

**根因仍然不明。** 所以这次不是修症状，是**去掉这个模式**。

### Changed: 一条常驻连接 + 一个每次替换的列表

构造时连一次 `vb.sigRangeChanged -> self._pin_profile_labels`，此后不再有任何
connect / disconnect。重建只往 `self._profile_pins` 里放 `(kind, item, y)`，
处理器读这个列表。三种 kind：`"r"` 贴右边缘（各级别标签，避开从 x=0 长出来的
柱子）、`"l"` 贴左边缘（前一日开/收）、`"tl"` 左上角（区间面板的统计表头）。

既然没有东西被 connect/disconnect，也就没有东西会被滞留。

```
320 次渲染   TextItem 1468 → 1468   （修复前 +4.00/次）
```

### 还没解决的

RSS 仍以每次渲染约 20–120 KB 增长（320 次共 +25 MB），**和修复前完全一样**，
所以那部分与标签无关、也早于这次改动。曲线在衰减，像分配器台阶多于泄漏，
但样本长度不足以断言是零。

### 测试

`test_profile_throttle.py` 里原来那条"重建会漏、跳过不漏"**反过来写了** ——
它当初是把限流的理由钉成测量，现在理由变了，就该钉新的事实：8 次强制重建一个
TextItem 都不多出来、重建里不得再出现闭包、pin 列表是被替换而不是追加。

`test_profile_label_side.py` 抓到了这次重构的一个真 bug：旧代码在创建后立刻
pin 一次，我漏了，标签停在 x=0。范围最终没变化时信号不会发，所以首次定位不能
交给信号。

## v0.72.0 — profile 面板限流：堵住被 0.5 秒重绘放大的内存泄漏 (2026-10-25)

窗口跑着跑着死了。查下来是一个**本来就存在**的泄漏，被我上一轮加的 0.5 秒
重绘定时器放大了 30 倍。

### 测到了什么

按创建点统计一次渲染新建的 TextItem，以及它们活不活到下一次渲染：

```
每次渲染新建 13 个：
  9 个  _draw_option_wall_line      其中 2 个活下来
  4 个  _rebuild_session_profile    POC / VAH / VAL / Last —— 4 个全活下来
```

拿**本轮改动之前**的提交（c13b62d）跑同一个压测：

```
改动前：TextItem +4.00/渲染   RSS +207 KB/渲染
改动后：TextItem +4.00/渲染   RSS +306 KB/渲染
```

**泄漏速率一模一样 —— 不是这轮引入的。** 但 `_render` 以前只在取数时跑
（默认 15 秒一次），现在重绘定时器 0.5 秒一次：

| | 渲染间隔 | 泄漏 |
|---|---|---|
| 以前 | 15 s | ~50 MB/小时 |
| v0.66–v0.71 | 0.5 s | **~2.2 GB/小时** |

一两个小时就能把内存吃光，和「窗口突然死了」对得上。

### 根因没拿下，两个假设都被自己的验证否掉了

- **「pyqtgraph 的元件把自己连在 ViewBox 的 `sigRangeChanged` 上、被丢弃时
  不断开」** —— 手动断开那两条连接，泄漏一点没变（+40 还是 +40）。
- **「两个面板共用 `_profile_pin_conns`，断错了 ViewBox」** —— 两处用的是
  同一个 widget。

引用链指向一个 `cell`（闭包）和 `TradeViewerQt.__dict__`，但 viewer 身上
**没有任何属性在变长**。留给下一轮。

### Changed: profile 面板最多 5 秒重建一次

既然每次重建漏 4 个，就别每 0.5 秒建一次。`_PROFILE_MIN_MS = 5000`。
**不是单纯的优化，是泄漏的限速阀** —— 所以它有测试，被悄悄去掉会付内存的账
而不是速度的账。

帧不是上一帧的简单延伸时（`_frame_dirty is None`：换标的、换周期、换日期）
**立即重建** —— 那时 profile 真的不一样，等 5 秒是 bug。

```
TextItem 泄漏   4.00 → 0.10 /渲染     （40 倍）
RSS            306 → 119 KB/渲染
一次刷新        220 → 139 ms          （profile 那 82ms 摊掉了）
```

320 次渲染的 RSS 曲线是**衰减**的（163 → 110 → 52 → 25 → … → 18 KB/次），
不是线性泄漏，但也没完全平：合计 +23 MB。剩下的部分还没定性。

### 测试

`tests/analysis/test_profile_throttle.py`（7 项）。其中一条直接把限流的**理由**
钉成测量：被跳过的那几帧不新增滞留标签，而强制重建的那几帧会 —— 一个去掉
限流的改动会在这里失败。三个故意的变异（去掉限流、新帧也要等、永远不重建）
各自都被抓住。

## v0.71.0 — 多日 VP：当日标成进行中、15 分钟就出现、30 秒只刷当日 (2026-10-25)

### 先说「从主图 VP 取避免重复计算」为什么不做

量了一次才知道瓶颈在哪：

```
一次 reload              9922 ms
  其中 _sessions（取数）   9913 ms
  其中 profile 计算 ×6        4.7 ms
```

**计算只占 0.05%**，省下来没有意义。而且两者不是同一个量：主图是把**逐笔**
经 `_compute_profile_bins` 分箱（tick 优先、OHLCV 回退）、覆盖它自己的 Range
选择；这里是把 **1m K 线**按交易日经 `compute_volume_profile` 分箱。换过来会
改变这个面板的含义，而且只能给出一天，给不出 N 天。

真正重复的是那 ~26 个自然日的取数，而其中只有最新一天会变。

### Changed: 已完成的交易日缓存起来

按 `(code, RTH)` 缓存，三条路径：

| 触发 | 取数 | 实测 |
|---|---|---|
| 首次 / 天数调大 | 整个窗口 | 10.8 s |
| 30 秒实时刷新 | 2 个自然日 | **145 ms** |
| 改 Bins / VA% / Join / 标价位 | **不取数** | **48 ms** |
| ↻ 按钮 | 清缓存后整取 | 9.9 s |

实时刷新取 2 个自然日而不是 1 个：交易日从前一晚 20:00 起算，会跨日期。
4 天要 929ms，2 天只要 145ms —— 取数成本对跨度是强非线性的。

**窗口不可见时跳过刷新。** 取数是阻塞 GUI 线程的，而主图和它共用一个线程，
一个没人看的面板不该每半分钟卡住主图一次。

### Fixed: 八个控件把信号参数塞进了 reload

`_days`/`_bins`/`_va`/`_rth`/`_join`/`_shared`/`_labels` 和 ↻ 全都是
`connect(self.reload)`。加上 `span_days` 参数之后，`valueChanged` 传出的那个
int 会被当成 `span_days` 收下。全部改成显式 lambda，↻ 单独走 `reload_all()`。

（在这之前它们也各自触发一次完整的 10 秒取数 —— 改一下 Bins 要等 10 秒。）

### Changed: 当日 15 分钟就出现，并标成进行中

原来的 60 根门槛是用来挡节假日残桩的，但它让当日要等开盘一小时才出现。
改成：**进行中的那一天 15 根，已完成的仍然 60 根**。真正的半日市也有 210 根
RTH K 线，放宽这一档放不进任何残桩；而一个已收盘却不足 60 根的交易日是坏
数据，照旧剔除。

当日那一列现在画**虚线轮廓**，横轴刻度后面带一个 `·`，状态栏写明
`· = in progress, refreshed every 30s`。一个只建了 15 分钟的价值区会整天移动，
和完成日画成一模一样，正好会误导这个面板最想回答的那个问题。

### 测试

`tests/analysis/test_multi_vp_live.py`（15 项）。覆盖 20:00 交易日边界、当日
15 根放行而完成日仍按 60 根、虚线与刻度标记、以及四条取数路径各自取了多少天
—— `fetch_klines` 被替换并计数，所以「没有取数」是断言而不是指望。

六个故意的变异各自都被抓住：不放宽到 15 根、实时刷新改成整取、画图参数也
重取、当日不画虚线、刻度不加点、刷新按钮不清缓存。

## v0.70.0 — 没有逐笔归档的题直接不出 (2026-10-25)

v0.69.0 把这 44 道题标了出来、排到桶尾，理由是「它们仍然能练结构判读」。
实际用法不是这样 —— 看到就跳过，所以一道被跳过的题只是挡路。改成在加载时
直接滤掉。

```
893 → 871（c1）     「我的交易」129 题不受影响，它们全都有 Δr
```

题库文件**没有动**。过滤是在页面加载时做的，所以哪天那几天的逐笔补回来了，
这些题会自己回来。

题号栏会写明排除了多少道，而不是让题目悄悄消失。

### 对历史成绩的影响

已有的 817 条答题里有 14 条落在被排除的题上，**14 条全是「放过」** —— 和
「这类我都会跳过」完全对上。因为全是放过、R 都是 0，**总 R、入场笔数、入场
后胜率都不变**，只有答题总数从 817 变成 803。

### Removed: 两处随之失效的代码

v0.69.0 加的四档取题顺序（有 Δr 且不同场次 → 有 Δr → 无 Δr 且不同场次 →
无 Δr）里后两档再也到不了，退回两档。Δr 面板那条「这一天没有逐笔归档」的
整窗提示同理删掉 —— 能走到绘制的题，现在一定至少有一个读数。

逐根的「可定向成交太少」灰带保留：那 40 道真实清淡时段的题还在。

### 测试

NOFLOW 一段改写成新契约（题不进 QS、数目对得上、题号栏有说明、「我的交易」
不被清空），全量 66 项，另用 3 个 `SMOKE_SEED` 跑过。

## v0.69.0 — 标出没有逐笔归档的题；`6` 直接放到结尾 (2026-10-25)

### 查清了：那 44 道题的数据不在库里

全库 1789 题里有 44 道整个窗口一个 Δr 读数都没有。对着 `db/ticks.db` 查了
这五天，**不是读取问题，是采集中断**：

| 日期 | ticks.db 里的小时分布 |
|---|---|
| 2026-05-20 | 只有 `09`（59k 笔），之后到 16:00 一片空白 |
| 2026-07-01 | 有 `00–10` 和 `16–23`，**11:00–15:00 整段没有** |
| 2026-07-15 | 只有 `00–03` 和 `21–23`，整个美股时段没有 |
| 2026-06-05 | 归档从 **12:41** 才开始 |
| （对照）2026-05-19 | `09–16` 连续 |

题目的决策点全部落在 11:00–14:00，所以这几天没有可恢复的东西，重新生成也
还是空面板。

### Changed: 面板说实话，缺口出题把它们排后

这类题的 Δr 面板原本会被逐根的灰带铺满，标签写「可定向成交太少」——
对它们来说理由是错的：不是成交稀薄，是**根本没有归档**。现在整窗无数据时
画一条带，写「这一天没有逐笔归档，Δr 全程不可用」。

delta_r 是这套题里唯一测出来分得开的变量（页面自己写着 ≥0 命中 40%、
<0 只有 27%），所以这些题练不了它们本该练的东西。「按缺口出题」改为在同一个
桶内**优先出有 Δr 的**，桶里没别的了才轮到它们 —— 它们仍然能练结构判读，
直接剔除反而亏。

桶内的取题顺序现在是四档：有 Δr 且不同场次 → 有 Δr → 无 Δr 且不同场次 →
无 Δr。

### Added: `6` 直接放到结尾

揭晓之后按 `6` 等于 ⏭ 全部，不走动画。按钮说明同步写上。答题前按 `6` 不动
—— 那时没有东西可放。

### 测试

smoke.mjs 增加 NOFLOW / PLAYALL 两段 5 项，全量 66 项，另用 3 个
`SMOKE_SEED` 跑过。其中一项是把同一个桶里有 Δr 的题全部答完，确认无 Δr 的
一道都没有被提前端出来。

## v0.68.2 — delta_r 空白带的说明改成实话 (2026-10-25)

delta_r 面板里的空白带原本标「无逐笔数据」。条件其实不是这个：生成器在
一根的 **BUY+SELL 成交量低于 `MIN_SIGNED`（300 股）** 时把该点置为 `None`，
而 NEUTRAL 既不计入 buy 也不计入 sell。这条 tape 有很大一部分被标成
NEUTRAL，所以一分钟完全可能有大量成交、却因为「可定向的那部分太少」而被
留白。标签声称的比条件多。

改成「可定向成交太少」。

## v0.68.1 — 箭头键改成翻题，走 K 线挪到 , . (2026-10-25)

`←` `→` 原本绑的是播放阶段走一根 K，按钮上也这么写着。改成翻题 —— 那才是
真正会去够的动作 —— 走 K 线挪到 `,` `.`，并保留 `Shift+箭头` 给已经放在那儿
的手。按钮说明跟着改了：一个指着自己已经不占的键的标签，比没有标签更糟。

箭头在三种状态下各管一件事，任何时刻只有一个含义：

| 状态 | ← | → |
|---|---|---|
| 正在调滑块（按过 3 或 4） | 减一步 | 加一步 |
| 其它答题时刻 | 上一题 | 下一题 |
| 揭晓播放中（`Shift+` 或 `,` `.`） | 退一根 K | 走一根 K |

调滑块时箭头归滑块:在调整当中跳到别的题，是把刚调好的值弄丢的一种难受方式。

`P` / `N` 原样保留，本来就能用，手上记着的人不该被动。

### 测试

smoke.mjs 增加 ARROWS 一段 5 项，全量 61 项，另用 4 个 `SMOKE_SEED` 跑过。
其中两项是分模式测的：顺序模式下 `→` 是 +1，而「按缺口出题」开着时 `→` 是
跳转 —— 这时要钉的是 `←` 仍然回到**来处**（返回栈），而不是 idx−1。

## v0.68.0 — 习题快捷键：不用鼠标也能答完一题 (2026-10-25)

```
1  放过      2  入场      5  提交
3  调止损    4  调目标    W / S 加减（按住 Shift 五倍）
空格 / 回车  确认这一步，并退出调整状态
```

3 和 4 把键盘**接进**某一个滑块，W/S 推动它，空格或回车退出来。当前状态写在
按钮右边的提示里，并给正在被驱动的滑块描一圈边 —— 一个没有可见状态的模式键盘，
正是「本想调目标却把止损推了」的来源。

步长用滑块自己的 0.05，所以值始终落在它的网格上；Shift 走五格。单纯 0.05 的话，
1.0 调到 2.0 要按二十下。值会夹在 `[min, max]` 内，并回到两位小数 ——
`1.00 + 3*0.05` 是 `1.1500000000000001`，ATR 读数会原样印出来。

### 两处和既有绑定的冲突，都让给先来的

**空格**在答完题之后已经绑给自动播放（那个处理器以 `#play` 可见为条件）。所以
空格只在答题阶段当确认用；揭晓之后它继续播放 K 线，**回车**才是翻到下一题。

**W/S 是普通字母**，而 P/N 已经是上一题/下一题。处理器会忽略落在文本框里的
按键 —— 否则跳转框就不能输数字了 —— 但不忽略 range 输入，所以焦点在滑块上时
W/S 照样有效。

### Fixed: 成交记录揭晓里的负号

`结果 亏损 -0.5 R。` —— 这一处直接把数字拼进文本，而别处都走 `sr()` 输出真正的
负号（U+2212）。改用 `sr()`。

这个 bug 是 v0.67.0 里给「负号必须用 −」那条检查加的上下文打印抓到的：当时它
时隐时现、定位不到，这次键盘那一段改变了被揭晓的题目，它就撞上来了，而打印出
的上下文直接指到了「我的交易」的揭晓文案。

### Fixed: 冒烟 harness 的三个窟窿

补这些检查时发现 harness 根本测不了键盘，也测不了样式状态：

- `document.addEventListener` 是个空函数，**所有 keydown 处理器都被丢掉了**。
  现在收集起来，`fireKey()` 按浏览器的方式回放一个。
- 元素桩没有 `classList`。给了一个真的小实现（Set 支撑），这样「哪个滑块在被
  驱动」这件事测得回来。
- 元素桩的 `min` / `max` / `step` 是空字符串，于是键盘的夹取会把值压到 0。现在
  **从 index.html 里把标签属性读出来**，而不是在 harness 里另抄一份 —— 抄一份
  就会和页面脱节，测的是没人发布的算术。

### 测试

smoke.mjs 增加 KEYS 一段共 11 项，全量 56 项。除默认种子外，另用 4 个
`SMOKE_SEED` 跑过。重点几条：输入框里的数字不会被抢走、揭晓后空格仍归播放、
只有一个滑块会被驱动、夹在 `[min, max]` 内、不漂出两位小数。

## v0.67.0 — 习题按缺口出题；月度胜率带上置信区间 (2026-10-25)

把 800 条答题记录算了一遍，结论和我之前随口说的「不同月份表现有差异」不一样。

### 月度差异站不住

```
月份      答题  入场  胜率   95%区间      每笔R
2026-05    42    4   50%  [15%, 85%]   -0.01
2026-06   106   18   56%  [34%, 75%]   +0.14
2026-07   135   20   70%  [48%, 85%]   +0.45
2026-08   187   61   52%  [40%, 64%]   +0.18
2026-09   191   45   49%  [35%, 63%]   +0.19
2026-10   136   23   43%  [26%, 63%]   -0.13
合计      797  171   53%  [45%, 60%]   +0.17
```

**六个区间全都包含总体的 53%。** 七月那个 70% 只有 20 笔，五月的 50% 只有
4 笔。月度之间看起来的差别和噪声分不开，而面板把它们当差别在展示。

胜率要做到 ±10 个点需要约 96 笔入场；按 21% 的入场率是约 460 道题，六个月
就是 2740 道 —— 是至今答题总量的 3.4 倍。所以按月份比较这件事本身该放弃。

### 真正分得开的是题型和结构

```
按结构   题库  已答  覆盖  入场  胜率  95%区间      每笔R
区间      741  328  44%   56  62%  [49%, 74%]   +0.42
上升      591  256  43%   80  52%  [42%, 63%]   +0.13
下降      455  212  47%   35  37%  [23%, 54%]   -0.16

按题型   题库  已答  覆盖
浅回调   1059  505  48%
深回落    520  271  52%
夹角      210   21  10%   ← 8月、9月各有 50 和 42 道，一道没答过
```

下降结构是唯一负期望的桶。而夹角 —— 使用者自己点名「很不会处理」的那一类 ——
覆盖率只有 10%：它是后加进生成器的，而出题顺序是固定的随机排列，那两个月早
刷过去了，新加的永远排在后面。

### Added: 「按缺口出题」开关（默认开）

下一题从「题型 × 结构」覆盖率最低的桶里取。每次取最小值就是注水式平衡：落后
很多的桶会连着出，追上之后各桶自己交替。

**基础顺序没有动。** 它是带种子的洗牌 + 跨 session 打散，稳定性是刻意的
（「第 N 题」明天得指同一道）。这里只改下一题跳到哪个下标，所以序号、
「跳到未答的」、「上一题」都照旧。

按当前记录推演，接下来约 70 道会全是夹角，之后才轮回其它桶。

**顺带修一个我自己造的回归**：`prev()` 原本是 `idx--`，在会跳转的 `next()`
之后就不再配对 —— 答完一题按「下一题」再按「上一题」会落到没去过的地方。
加了返回栈，两种模式下「上一题」都回到你来的地方。

### Added: 月度胜率的 Wilson 区间

表格里每个月的胜率后面跟上 95% 区间，并在所有月份都盖住总体胜率时直接写明
「月度胜率之间没有可读的差别」。小样本用 Wilson 而不是正态近似：4 笔入场的
那个月，正态区间会跑到 0 和 1 之外，而那正是最需要提醒的地方。

### Fixed: 冒烟测试本身不可复现

`orderFor` 在 localStorage 没有种子时用 `Math.random()` 取一个，于是
smoke.mjs 每次跑的题序都不同 —— 一条依赖「答了哪些题」的检查这次过下次挂。
现在在 harness 里把两套的种子钉死（`SMOKE_SEED` 可覆盖以扫描不同顺序），
并在「负号必须用 −」那条检查失败时打印上下文，否则只报一个匹配片段无从查起。

### 测试

smoke.mjs 增加 BALANCE / INTERVAL 两段共 7 项：缺口出题落在覆盖率最低的桶、
喂饱之后会换桶、关掉开关恢复顺序走、开关跟「跳到未答的」一起出现、月度带区间、
读法点明噪声、**样本越小区间越宽**（4 笔 70 个点 vs 25 笔 32 个点）。

期望的桶在测试里独立重算，不是从页面读回来的 —— 否则一个只会返回「第一道未答」
的实现会自己跟自己对上。

## v0.66.0 — 重绘与取数拆成两个定时器 (2026-10-25)

一个 live 周期以前在同一个定时器上做两件不相干的事：一次 `get_cur_kline`，
和一次完整 `_render`。但**盘口数据根本不来自那次调用** —— 逐笔是
`TickerHandlerBase` 推送进 `_live_ticks` 的，一直在流；ticks.db 由采集进程维护。
两次取数之间，delta / CVD / DCVD / heatmap 需要的东西早就在手里了。

所以现在是两个定时器。工具栏多一个 **Redraw (s)**，默认 0.5s，**API 调用次数
一次不增**。

| | 作用 | 默认 |
|---|---|---|
| Refresh (s) | 取 K 线，一次 `get_cur_kline` | 15s |
| Redraw (s) | 从已收到的逐笔重画 | 0.5s |

下限定在 0.5s 而不是更小：一次渲染约 220ms，0.3s 就是 GUI 线程 73% 占空比，
鼠标底下会发粘。挡在 0.3s 前面的是 `_rebuild_session_profile`（82ms）和
`_draw_cvd`（41ms）。

### 这里有个会咬人的地方

`_render` 会把**合并后**的映射写回 `self._ticks`，而它的合并逻辑是：

```python
for bk, pd_ in self._live_ticks.items():
    if bk in buckets:
        continue
```

所以把 `self._ticks` 再喂回 `_render`，最新的那个桶就被冻住了 —— 而那正是唯一
还在动的桶，也正是重绘的全部意义。原始映射另存为 `self._db_ticks`，重绘只喂它。
测试里有一条专门把这个陷阱演一遍，免得它看起来像是臆想出来的防御。

### 静默时不花钱

空转一次重绘是 220ms 画一张一模一样的图，而安静时段大多数半秒里一笔成交都
没有。推送处理器每帧把 `_tick_seq` 加一，`_render` 记下它画的是哪一版，定时器
在没变化时直接跳过。

### Changed: 逐笔摄取从订阅回调里抽出来

`_ingest_ticks(data, candle_mins)` 现在是 viewer 的方法，处理器只剩三行解包。
原因很实在：把计数器递增删掉，这个文件里**其它测试一条都不挂** —— 而它不递增
的后果是图永远不重绘，功能悄无声息地什么也不做。抽出来才测得到。

### 测试

`tests/analysis/test_redraw_timer.py`（16 项）。五个故意的变异各自都被抓住：
重绘喂回 `_ticks`、`_render` 不记录版本、处理器不递增计数器、按行而不是按帧
递增、未知方向当成买。

## v0.65.0 — delta 标签按可读性显示 + 蜡烛方向边框，拖动 117ms → 45ms (2026-10-25)

两个看起来无关的问题，背后是同一个测量。

### Changed: delta 标签只在读得出来的地方显示

1440 个标签不管缩放到哪都待在场景里，而 Qt 是按**持有的元件**收费、不是按
屏幕上看得见的那些收 —— 拖动一步在 200 根缩放下 117ms，全天缩放下 147ms，
几乎一样。全天缩放下它们还挤在几个像素里，一个数都读不出来。

所以一条规则同时解决两件事：每根不足 `_DELTA_MIN_PX`（18 像素）就全部不显示，
否则只显示视野内那一屏。区间用 `searchsorted` 在标签的 K 线序号上取（天然升序），
每次拖动只动进出视野的那几个，不是 1440 次 `setVisible`。

`_clear_delta_items` 也只隐藏当前显示的那一段 —— 顺带去掉它每帧给 1440 个
标签挨个隐藏的 13.5ms。

```
拖动一步              2400根  600根  200根
  v0.64               149     77     76 ms
  现在                 99     52     45 ms

对照：把 delta 整个关掉  101     47     44 ms   ← 已经没有差别
```

最后那一行是结论：标签隐藏时真的不要钱了。

刷新也跟着降：`_draw_delta` 23 → 5.4ms，`_clear_delta_items` 13.5ms → 1ms 以下，
一次刷新 288 → 220ms。

**过程中踩到一个 bug 并修掉**：`pg.TextItem` 默认就是可见的。把
`setVisible(True)` 从绘制循环里拿掉之后，新建的标签从出生起就亮着，而剔除逻辑
只负责**改变**它跟踪的那一段，于是没被它点亮过的标签永远不会被熄灭。池里的标签
现在建出来就是隐藏的。是现有测试抓住的。

### Added: heatmap 覆盖的蜡烛加方向边框

heatmap 的分箱把实体整个重画成买卖色，K 线自己的涨跌方向就**没有任何地方
还看得见**。给这类实体加一圈 bull/bear 色的描边（width=0 的 cosmetic pen，
始终 1 像素），画在影线那一趟里，所以分箱盖不住它。

只在「heatmap 开着**且**这根有逐笔数据」时画 —— 没有桶的 K 线走的是实心
实体那条路，本来就看得出方向，再描一圈只是重复。

### 测试

delta 剔除 7 项（`test_delta_label_pool.py` 现 19 项）：太密时一个不显示、
放大后回来、只显示视野内的、拖动时窗口跟着移、**一次拖动只动 2 个元件**、
以及那个 bug 的回归 —— 新标签不得生来可见。

方向边框 4 项（`test_candle_chunks.py` 现 25 项）。K 线特意造成**没有影线**：
影线用的是同一个颜色，带影线的话这颜色本来就在图上，测试就白写了。把描边
去掉后 4 条里有 3 条挂 —— 第 4 条两边都过，因为它测的其实是「没有逐笔数据的
K 线仍是实心色」，所以改了名说实话。

### 累计

```
                起点   v0.61  v0.62  v0.63  v0.64  v0.65
刷新（新tick）  1068    479    360    288    288    220 ms
拖动（200根）    117    117    117    117     76     45 ms
```

## v0.64.0 — 视野外的 chunk 不重放，拖动 117ms → 76ms (2026-10-25)

前三轮优化的是**刷新**。但拖动走的是完全另一条路：`sigRangeChanged` 的 11 个
连接没有一个会调 `_render`，它们只重新定位钉住的标签，所以拖动不重算任何东西
—— 也因此完全没从那三个缓存里得到好处。

量出来的拖动代价（一次改视野到画完）：

```
                      2400根可见  600根  200根
默认那一组               147ms     115    117
  关掉 delta             106        88     86
  关掉 heatmap           130        91     83
全部指标关闭              40        37     35
```

关键是**代价几乎不随可见根数变化**。Qt 是在为场景里所有元件付钱，不是为屏幕上
看得见的那些：1440 个 delta 标签和整条 QPicture，缩放到哪都要过一遍。

### Changed: paint() 只重放视野覆盖到的 chunk

v0.61 的分块留下的现成红利 —— 每个 chunk 的 K 线区间是已知的，所以这是一次
查表而不是裁剪测试。200 根的缩放下，21 个 chunk 里有 19 个在屏幕外。

```
拖动一步     2400根  600根  200根
  改前        147     115    117 ms
  改后        149      77     76 ms
```

2400 根（几乎全可见）不变是对的 —— 没什么可剔的。

### 测试

之前那些像素测试走的是裸 `QPainter`，`viewRect()` 返回 `None`，**整条剔除路径
根本没被覆盖**。补了 9 项：重叠判断 `_spans` 的边界（含「视野正好停在首/末根上」
和「差一点点」各两组），以及一条在**真实视野**下的像素测试 —— 窄区间画出来的
必须和把 `_spans` 换成恒真的未剔除版本逐像素相同。

### 下一个

delta 标签现在是拖动里最大的单项：2400 根时 49ms，200 根时 29ms。它和
chunk 同理 —— 全天缩放下 1440 个标签挤在几个像素里，一个都读不出来。

## v0.63.0 — 增量渲染（三）：profile 逐桶数组缓存，实盘刷新 360ms → 288ms (2026-10-25)

`_compute_profile_bins` 每帧把全部 1440 个桶、每个桶里每个价位都读进六个
python 列表 —— 约 8.6 万次字典访问、约 50 万次 append，占剩余 360ms 里的
144ms。

### Changed: 一个桶只拆一次

桶的价位改为六个 numpy 数组，建一次就留着（`_bucket_arrays`）。缓存按桶键
存放，有效性靠**持有桶 dict 本身比对身份** —— 增量加载是整桶替换，没变的桶
还是同一个对象。持有对象本身也正是这个判断安全的原因：只存 `id()` 而不保活，
地址被回收复用后会误判成没变。

### Changed: 逐根的「落没落进区间」判断向量化

一根 K 线的价位若全部落在 `[lo, hi]` 之外，它**不算**有逐笔覆盖，要退回按
OHLCV 摊；所以这个判断必须在区间掩码之后做。原来是逐根判断，现在把所有桶
拼起来、一次掩码、`np.unique(owner[m])` 一次定出哪些根有覆盖。逐根循环只剩
一次字典查找和六次 append。

行为刻意保持不变，包括 `test_profile_bins.py` 钉住的那几条：区间外的价位是
丢弃而不是夹到端档、三个方向全为零的价位不算覆盖、没有可用价位的 K 线保留
OHLCV 回退。那 7 条对照朴素实现的等价性测试原封不动通过，是这次改写没走样的
主要证据。

```
一次刷新
  新 tick 落在最新桶      360 → 288 ms
  新 K 线开出             626 → 550 ms
  冷启动                  816 → 757 ms

  _rebuild_session_profile  144 → 83 ms
```

### 测试

`tests/analysis/test_profile_bucket_cache.py`（11 项）。其中一条是**契约而非
bug**：原地修改过的桶**不会**被重读。逐笔加载器只整桶替换、从不原地改
（`load_live_ticks` 的 `buckets.update(fresh)`），这正是身份判断成立的前提；
假装不是这样的测试，钉住的是缓存并没有做出的承诺。哪天这个前提变了，这条会
失败并指出该看哪里。

### 三轮累计

```
                 起点    v0.61   v0.62   v0.63
实盘刷新         1068     479     360     288 ms
冷启动           1068     987     816     757 ms
```

## v0.62.0 — 增量渲染（二）：逐桶聚合缓存，实盘刷新 479ms → 360ms (2026-10-25)

`_draw_delta`、`_draw_cvd`、`_draw_dcvd` 在算**同一件事** —— 每帧各自遍历
全部 1440 个桶、把每个价位的 buy/sell 加一遍。同样的两个和，一帧算三遍，
约 26 万次字典访问。

三者改为共用 `_bar_flow()`：逐桶的 buy/sell 总量跨帧保留，只重算
`_dirty_bars` 报告变动的那些 —— 稳态下就一根。

脏集合每帧只算一次并挂在实例上：`_dirty_bars` 会记下它见过的帧，再调一次
只会得到「什么都没变」。另外脏集合改为对**真实 buckets** 计算，而不是
heatmap 那份（关掉 heatmap 时它是 None），因为 `_bar_flow` 不管 heatmap
开不开都要用。

两个顺带：逐桶求和改为遍历一次 `pd_.values()` 同时累加两边，冷路径也受益；
每根的交易日（`_trading_day_of_bucket`）搭同一班车缓存 —— 它只是桶键的函数，
只有新增 K 线时才会变，而 `_draw_cvd` 以前每帧给 1440 根重算一遍。

```
一次刷新
  新 tick 落在最新桶      479 → 360 ms
  冷启动                  987 → 816 ms

  _draw_dcvd               48 → 6.7 ms
  _draw_delta              66 → 23  ms
  _draw_cvd                81 → 49  ms
```

剩下的 360ms 里最大一块是 `_rebuild_session_profile` 144ms，它还没动。

### 测试

`tests/analysis/test_bar_flow_cache.py`（10 项）。缓存对了是看不见的，缓存
陈旧则是图上安静地显示着过期的流向，所以每条都拿「显而易见地从头算一遍」的
参考实现来比，参考实现写在测试文件里，免得两边一起漂。

重点覆盖「只有最新一根会变」**不成立**的情形：场外成交迟到落进旧桶、桶整个
消失（必须归零而不是留着旧值）、时间戳解析不了、窗口起点移动、时间框架切换。
另有两条数「真的少扫了没有」—— 一个悄悄做全扫的缓存能通过上面每一条。

## v0.61.0 — 增量渲染（一）：蜡烛图分块，实盘刷新 1068ms → 479ms (2026-10-25)

目标从「把 1 秒压到 0.7 秒」换成了**实时盯盘**，那就不该是让整幅图更快，
而是让一次刷新的代价与「这一刻变了什么」成正比。

先量清楚一次默认渲染那 1068ms 花在哪：

```
557ms  CandlestickItem._build()   ← 不在阶段表里，paint 时惰性重建
       其中 heatmap 分箱 330ms（关掉 heatmap 只要 228ms）
151ms  _rebuild_session_profile
 78ms  _draw_cvd      62ms _draw_delta      45ms _draw_dcvd
~145ms 其余 paint
```

决定性的一条：`_build()` 画全部 2641 根要 557ms，**只画最后 1 根只要
0.60ms**。两次刷新之间变的就只有最后一根。

### Changed: 蜡烛图从一张 QPicture 变成一串

```
chunks[]   每 128 根一张，烤一次就不再动
part       最后一个整块之后、末根之前的那些，新 K 线开出时重烤
last       末根单独一张，每帧重烤（0.60ms）
```

`part` 攒满 128 根就晋升为 chunk，从此不再碰 —— **没有周期性的整幅重建**。

### Changed: 谁来说哪根变了

复用的前提是有人说得出什么变了，所以 `set_data` 多了 `dirty_bars`。
默认 `None`，含义是「全变了」，也就是改之前的行为；实盘路径由
`_dirty_bars()` 算出来。

两个来源缺一不可：K 线 OHLC 的改动用 numpy 整列比对；逐笔桶的改动用
**对象身份**判断 —— 增量加载是整桶替换（`buckets.update(fresh)`），没变的
桶还是同一个 dict 对象，所以一遍 `id()` 就能分开，不必看桶里面。这只在旧
dict 还活着时成立（地址会被回收复用），所以上一帧的 buckets 映射是**故意
留着引用**的。

### Changed: _build 里的 iterrows 和逐根 strptime

整帧一次性读进 numpy 数组，桶键改用 `bar_start_keys`（渲染别处本来就在用的
向量化版本）。这是非 heatmap 那部分开销的大头。

```
一次刷新
  新 tick 落在最新桶     1068 → 479 ms
  新 K 线开出（每分钟）         494 ms   （part 重烤 +13.4ms）
  冷启动（首帧/换标的）         987 ms

CandlestickItem 重烤      557 → ~1 ms（稳态）
```

剩下的 479ms 里 364ms 是 profile / cvd / delta / dcvd —— 它们每帧都把全部
1440 个桶重新聚合一遍，而变的只有一两个桶。那是阶段二。

### 测试

`tests/analysis/test_candle_chunks.py`（12 项）。复用的全部价值在于不重算，
全部风险在于**复用了不该复用的**，所以核心那条不是检查分块存在，而是：把
元件一根一根往前推进、沿途复用，最终画出来的**像素**必须和同一份数据一次
性重建完全相同。块该丢没丢，只有像素比对抓得住。

盘前盘后的场外成交确实会迟到、落进旧桶（doc/ORDER_FLOW_GUIDE.md），所以
「只有最后一根会变」不是安全假设，代码里也没这么假设 —— 有一条测试专门覆盖
迟到成交落进已冻结块的情况，外加一条守卫测试证明像素比对对该改动确实敏感
（否则前一条就是空的）。

## v0.60.0 — 渲染提速第二轮：delta 标签池化，默认组 1858ms → 1050ms (2026-10-25)

v0.59.0 把底噪从 2047ms 压到 502ms 之后，单个功能的增量第一次读得出来了：

```
delta    +739ms        heatmap  +333ms
cvd       +86ms        dcvd      +65ms        其余 24 项都在噪声内
```

### 先查噪声来自哪里

底噪那 502ms 里，`processEvents`（Qt 真正出画面）占 267ms。把它从计时区间里
拿掉，四分位距从 32ms 降到 14ms；关掉 GC，中位数几乎不变（475 vs 478），但
四分位距同样减半（32 → 16）。一次渲染触发 8–11 次垃圾回收。

抖动不是来自计算，是来自**每次渲染新建又丢弃上千个 QGraphicsItem**。

### Fixed: `_draw_delta` 每次渲染新建 1440 个 TextItem

按调用点统计 TextItem 的构造次数，一次默认渲染 1453 个里有 **1440 个出自
`_draw_delta`** —— 每根 K 线一个标签，建好、加进场景、下次渲染再整批移除。
所以「TextItem 复用」和「delta 太贵」本来就是同一件事。

改成池化：标签建一次就留在场景里，之后每帧只改 `setText` / `fill` /
`setPos` / `setVisible`，池子只涨到历史最高水位。`mkBrush` 也从每标签一次
改成两个模块级常量 —— 颜色只有两种取值。

**差点搞错的地方**：`_UP` / `_DOWN` 不是绿红，是热力图的**金色和紫色**
（`#ffa005` / `#ab47bc`），而且带 alpha 180。预建成绿红会悄悄改掉所有标签
的颜色而不报任何错，所以测试直接拿 `_qc(_UP, 180)`（旧代码逐标签 brush 的
原始表达式）来比。

同时删掉了我自己写进 `_draw_delta` 末尾的「清理尾巴」循环：`_clear_delta_items()`
在唯一的调用点前面无条件执行，进入时 `_delta_used` 必然是 0，那个循环永远跑
不到。隐藏的职责留在 clear 里，跟模块里其它 `_clear_*` / `_draw_*` 成对的写法
一致。

```
底噪       502 → 513 ms   （不变，底噪配置里 delta 本来就关着）
默认组    1858 → 1050 ms  (−43%)
全开      2081 → 1180 ms  (−43%)

delta 单项增量  +739 → +38 ms
```

两轮合计：默认那一组 2918 → 1050 ms，全开 3652 → 1180 ms。现在唯一还明显
突出的是 `heatmap +366ms`。

### 测试

`tests/analysis/test_delta_label_pool.py`（12 项）。复用只有在**元件仍留在场景里**
且**每一项可变状态都被刷新**时才是对的，所以这些测试驱动真实控件再把元件读回来：
池子预热后重绘不得新建任何元件、元件必须仍在场景中、短帧不得残留上一帧的标签、
文字/位置/填充都要跟着新帧走。

五个故意的变异（clear 不隐藏、复用后不 setVisible、不刷新 fill、brush 换成绿红、
不复用而是重建）各自都至少打挂一项。

## v0.59.0 — 渲染提速:底噪 2047ms → 502ms (2026-10-25)

### 先说审计结论

对 viewer 做了一次逐功能开销测量(2641 根 K 线、1440 个逐笔桶)。结果和预期
相反:**指标不是瓶颈,渲染本身才是**。

```
底噪（全部指标关闭）  2047 ms
默认那一组            2918 ms
全部开启              3652 ms
```

单个指标的增量当时全部淹没在噪声里(噪声地板约 400ms)。这也推翻了我在逐笔
增量之后说的那句「现在可以把 refresh 调到 3 秒」—— 逐笔读取确实从 2.8 秒降到
2–4 毫秒,但渲染要 2.7 秒,刷新下限根本不在数据那一侧。

**测量方法返工过一次**:第一版把底噪放在最先测,结果每个功能的增量都是**负的**
(−12% 到 −29%),因为第一个被测的配置承担了后面都不必再付的预热。改成多轮
交错、每轮内打乱顺序、取跨轮中位数。

### Fixed: `_compute_profile_bins` 把 np.digitize 当标量函数用

剖析显示单次渲染里 `np.digitize` 被调用 **9 万次** —— 1440 个桶 × 约 60 个
价位,每次付一遍 numpy 的分发开销(约 18µs)去放一个数。三次渲染的剖析里,
光这一条链(digitize + searchsorted + clip)就占 5.02 秒 / 8.13 秒。

改成循环内只读 dict、只 append,循环结束后**一次** `np.digitize` +
`np.bincount`。**语义刻意保持不变**:仍然把同一个 `bins` 数组交给同一个
`np.digitize`,所以恰好落在边界上的价位仍归到原来那一档。用 lo/step 直接算
索引会更快,但在边界上会差一档,不值得。

```
底噪      2047 → 502 ms   (−75%)
默认组    2918 → 1858 ms  (−36%)
全开      3652 → 2081 ms  (−43%)
噪声地板   ~400 → 43 ms
```

噪声降下来之后,各功能的开销第一次读得出来:

| 功能 | 增量 |
|---|---|
| delta | +739 ms |
| heatmap | +333 ms |
| cvd | +86 ms |
| dcvd | +65 ms |
| 其余 24 项 | 全在 43ms 噪声内 |

### tests/analysis/test_profile_bins.py（新增）

7 条。核心是**与参考实现逐值相等** —— 参考实现就是改之前那段慢而显然正确的
代码,放在测试里而不是模块里,免得两者一起漂移。改动一个 bin 的提速不算提速。

覆盖了几个容易在重写时丢掉的细节:range 外的价位要跳过而不是夹进端档
(夹进去会把外来成交量堆到一个真实价位上)、三个方向都为 0 的价位不算 tick
覆盖(否则该 bar 失去 OHLCV 回退、成交量凭空消失)、部分 bar 无逐笔时的回退。

还有一条**反退化**:统计 `np.digitize` 的调用次数必须 ≤ 2。计时断言在负载
机器上会飘,数调用次数不会。

## v0.58.1 — PDO / PDC 标签改英文，并说明它不跟 Range (2026-10-25)

标签从「前开 / 前收」改成 **PDO / PDC**，与 viewer 其余部分一致。

并把一个本来含混的点写进 docstring：**「前一日」是相对最后一根 K 线的交易日，
不跟 profile 的 Range 走**。所以 2D 模式下这两条线会落在正在绘制的分布**内部**
—— 这是刻意的：昨天从哪开盘，不随直方图累计了几天而改变。

## v0.58.0 — 主图 profile 标出前一交易日的开盘与收盘 (2026-10-25)

前一日的开盘价和收盘价是 profile 本身不携带的参照:直方图说的是成交堆在哪,
不是这一段从哪开始、交接在哪。其中任何一个落进今天的分布里,都值得和 POC、
价值区放在一起看。

**只在价格落在面板显示范围内时才画**,范围外的价位钉在视图边缘是把噪声说成
信息,还会把刻度拉歪。

标签钉在**左侧**,和右侧的 POC / VAH / VAL 分开 —— 五个标签挤同一个角落,
五个都读不成。

### 两个容易写错且仍然看起来合理的地方

**边界**:交易日按 `_trading_day` 的 20:00 划分,隔夜段算进它导向的那一天。
按日历日取的话,"前一日开盘"会从晚上 20:01 那根挪到次日 09:31 那根 —— 是另
一个价格、另一个含义。

**取哪个 frame**:从**未过滤**的 `self._klines` 取。直方图用的是按 session
过滤后的 frame,而「Night」没勾时那个 frame 里根本没有隔夜 K 线,前一日开盘
会悄悄变成它的 09:31 开盘。

### tests/analysis/test_prev_session_levels.py（新增）

6 条。`_prev_session_levels` 只读 `self._klines` 和 `self._candle_mins`,
所以用一个桩对象直接调,不必构造窗口(那需要 Qt 和 OpenD)。

盯的是上面两点:20:01 的开盘必须被认成次日的开盘,并且有一条**对照**要求它
不等于日历日分组会给出的那个答案 —— 否则边界被改掉时第一条还会过。另有周末
跨越(周一的前一交易日是周五)、单日数据、行数不足。

已验证把分组改成日历日会红(2 条)。

## v0.57.0 — 多日 VP:统一网格、价位标签、十字准星 (2026-10-25)

### Changed: 界面改英文

viewer 的其他窗口(LiqHm、DOM)一律英文标签和英文 tooltip,这个窗口原本是
中文,读起来像另一个程序。按钮改成 `Multi-Day VP`,窗内控件全部跟进。

### Fixed: 按交易日分组,不是按日历日

`fetch_klines` 带盘前盘后,而项目的统一定义是 **20:00 之后算下一个交易日**
(见 `_trading_day_of_bucket`,CVD 也按它重置)。原本按日历日分组,会把隔夜段
劈成两半:20:00–23:59 粘在前一天的尾巴上,00:00–09:30 归到后一天。

勾着「RTH only」时看不出来(09:30–16:00 本来就在同一个日历日内),**取消勾选
就会得到两份错的分布** —— 这也是它躲过第一轮的原因。实现是取日期前先加 4 小时,
19:59 不动、20:00 滚到次日。

### Added: 全窗口统一网格

原本每个交易日按自己的高低切档,于是宽幅日的一档比窄幅日宽,**同一个档号在
不同格里代表不同价格**。看单日形态没问题,但这个窗口的全部意义就是跨日比较。

`compute_volume_profile` 增加可选参数 `edges`。它是共享函数(回测引擎也用),
所以是加参数而不是改行为,默认路径不变;另一条路是在窗口里重写一遍「按跨越
档数均摊」的逻辑,那正是会在两份拷贝之间漂移的那种细节。网格外的 bar 被夹进
端档而不是丢弃,所以总量仍然等于当日成交量。

可以关掉(`Shared grid`):窄幅日单看时自己的网格更清楚。

### Added: 价位标签与十字准星

每个交易日的 POC / VAH / VAL 旁边标出价格(`Level prices` 可关)。
鼠标移动时画横竖准星,并报出**所在交易日**的 VAH / POC / VAL 以及光标在
价值区之上/之内/之下 —— 跨格比较时不用再去数轴。

缩放平移本来就有(pyqtgraph 默认),之前只是没有东西跟着光标。

### 测试

17 条。新增:交易日边界(隔夜段不许被切开,且 RTH 视图不受影响)、统一网格
下各日档宽必须一致**以及**关掉时必须不一致(否则前一条是空的)、外部网格不
丢量、价位标签的数量与开关。

「各日档宽不一致」那条第一次是红的,是夹具的错:三天用了同一个正弦形状,
只是平移,高低幅度相同 —— 控制组没有制造出它要控制的前提。现在各日波幅不同。

## v0.56.0 — 多日成交分布窗口 (2026-10-25)

### Added: analysis/multi_vp_window.py

主图工具栏新按钮「多日 VP」,另开一个窗口把最近几个交易日的成交分布并排画
出来。每个交易日占一格:分布柱从该格左缘向右生长,价格轨迹叠在上面,POC 金线、
价值区上下沿蓝线;相邻交易日的 VAH / VAL 之间连虚线。

主图那个分布面板回答「今天的量堆在哪」,它回答单日视图回答不了的那个问题:
**价值区在往哪边走**,以及某天的突破有没有被第二天的分布接住。

分布走的是主图同一套 `compute_volume_profile`(逐 bar 把成交量摊到它跨越的
价格档)和 `_compute_poc_vah_val`(标准市场剖面扩展法),所以这里的一条线和
主图上的同名线含义一致。用 K 线而不是逐笔:逐笔更细,但只有归档窗口内有,
而 K 线能回溯到 fetcher 缓存的全部范围。

可调:天数(2–30)、价格档数、VA%(50–95)、只看盘中、是否连接价值区。

VAH/VAL/POC 画成**线段**而不是 `LinearRegionItem` —— 后者横跨整个视图,
每个交易日的价值区会压到邻居头上。

### tests/analysis/test_multi_vp_window.py（新增）

9 条,用合成 K 线并替换掉 `fetch_klines`,不碰网络、不依赖缓存里恰好有哪几天。

盯的是「画出来了而且画对了」:每个交易日一组分布柱、线段数对得上
(3 条价位 + 1 条轨迹,每个间隔 2 条连线)、重绘不堆积图元(漏掉 `_clear()`
会让每次改参数都叠一层)、价值区必须 VAL ≤ POC ≤ VAH 且落在当日高低之内、
VA% 放大只能让区间变宽、以及**价位线不能跨格**。两种破法都验证过会红。

空数据和假交易日(不足 60 根的半日)分别有用例 —— 后者的单根价值区会把价格
坐标拖垮。

## v0.55.0 — backtest/book_pressure.py：挂单存量与消失归因 (2026-10-24)

### Added: 盘口的两个量，OFI 之外

`book_ofi.py` 测的是挂单的**变化**,结论是「是冲击的度量,不是预测」。这个
脚本测它没测的两个:

- **挂单存量不平衡** QI_N —— 离盘口最近 N 档的买卖挂单量之差
- **消失量的归因** —— 把 `analysis/liq_hm_window.py` 里单个墙的 `_wall_fate`
  推广到全部档位:某价位掉的量,减去该价位上能吃掉这一侧方向的成交量,余下
  的算撤单。拆出 `pulled_frac` / `eaten_imb` / `pulled_imb`

10 个归档交易日、3,690 个 RTH 分钟、留一日交叉验证的结果写在模块 docstring
里。三点:

1. **同期最强的是 `eaten_imb`(吃单不平衡),OOS R² 14.9%** —— 高于 QI20 的
   6.5%。符号为负,但那是算术不是发现:买侧被吃的分钟就是下跌的分钟。
2. **有信息的是「吃了多少、哪一侧」,不是「撤还是吃的比例」。** `pulled_frac`
   在三个深度上样本外 R² 全负。深处本来也没什么可吃:撤单占比中位 5 档
   72%、20 档 87%、60 档 96%。
3. **预测一律为零。** 13 个 变量×深度 组合,下一分钟相关全在 |0.03| 内,
   样本外 R² 全负。连同 OFI,这是四种独立构造的盘口压力,同期解释力 6%–47%,
   向前一致为零。

另外 QI 的符号值得记一笔:**买侧挂单越厚,这一分钟越跌** —— 把深度读成需求
是反的。而且深度确实有用(单看盘口一档只有 +0.046),但 20 档是峰值、60 档
更弱。

**10 天证明不了零假设。** 它能限定的是藏着的东西有多大:QI20 下一分钟高−低
的日级自助区间是 −0.033 ATR [−0.076, +0.043]。1 分钟 ATR 约 0.47 美元,所以
测不出的残差不到一分钱/分钟,而价差是三分钱 —— 归档再长也只是把区间减半,
不改变这个算术。

### tests/backtest/test_book_pressure.py（新增）

7 条,盯的是决定结论成立与否的那点算术:留一日拟合必须真的留了一日(日内
各自斜率、整体无一致方向的数据必须得分接近 0),自助必须**按日**重采样。

「按日比按行宽」那条第一版红了,是夹具的错:我让 x 与日期无关,日内共同冲击
在高低两组里各占一半、在差值里抵消,两种区间本就该一致。要让聚类影响统计量,
x 自己得带日级成分。改掉之后才测到真东西。

## v0.54.0 — 成绩报告增加「分时期」 (2026-10-24)

### Added: 按题目所属月份拆开，配当期走势

起因是检查「训练有没有进步」。曲线那两张图按**答题顺序**走,而答题是洗牌的
—— 实测这位用户答题序列的前后两半抽到的是几乎不相交的行情:

```
前半  2026-08 .. 2026-10
后半  2026-05 .. 2026-07 为主
```

机械全进 2:1 在前半是 +0.010 R/题、后半 +0.045 R/题。也就是说累计 R 曲线
那段上坡,**可能只是换了好做的月份**,而页面上原本没有任何东西会暴露这件事。

新面板按**题目的月份**(不是答题顺序)分组:每月一行,给出你每题 R、机械
每题 R、以及两者之差(超额);配一条当期走势线,底纹按超额正负着色。

走势线用的是**每天题目入场价的中位数**。所有题都在 11:31–14:30 决策,所以
那是一个**午盘价**,不是收盘价,界面上也这么写。线从整套题库取,不只取已答的
—— 否则跳过的日子会留下空洞。

### smoke.mjs

断言盯的是**坐标轴**:必须按题目月份分组、日历升序、且覆盖已答题涉及的每一个
月份。一个悄悄退回按答题顺序的面板看起来完全正常,却回答了另一个问题。

写第一版时这条断言红了,报「展示 2026-09,已答跨越 2026-08,2026-09」—— 是测试
自己的时序问题:它读的是更早一次 `report()` 留下的面板,而那之后又答了题。改成
先重新渲染再读。已验证把分组键改错会红。

## v0.53.0 — 先确认 OpenD 在，再去拉期权链 (2026-10-24)

### Fixed: OpenD 没运行时 viewer 打不开

`OpenQuoteContext` 在端口被拒时**不抛异常** —— 它在调用线程上无限重试。
而 `__init__` 末尾必须调一次 `_on_option_indicator_toggle()`(初始就勾上的
复选框不会发 `stateChanged`,不调的话期权墙永远不画),那一调就同步建 context。
结果:Options 开着而 OpenD 没起来时,**窗口根本不出现**。

实测 TCP 连接约 1ms 就被拒,而构造函数 20 秒后仍卡在 `network_manager.poll`。

现在先做一次 0.5 秒的端口探测,没人监听就直接跳过这一轮。期权定时器照常走,
`_trigger_option_fetch` 每个周期都会再调回来,所以 **OpenD 一起来就自己接上**
—— 不用点重连,也不用重开 viewer。

前后对比(把端口指向无人监听处):

```
HEAD      卡死（45 秒超时）
加探测后  2.96 秒建好，option_ctx=None，日志一行
```

日志只在状态变化时打 —— 每轮一行的话一分钟四条,等于没人看了。

探测只排除「没人监听」这一种情况,它便宜又常见;端口通着但 OpenD 自己卡住
仍然挡不住,那是另一回事。

### tests/analysis/test_opend_probe.py（新增）

8 条。核心那条测的不是「连接失败了」而是「**SDK 根本没被构造**」—— 因为
构造它本身就是卡死的原因,一个检查返回值的测试会连着卡 45 秒再红。

还有一条对齐探测和连接的地址:探一个端口、连另一个端口,上面每条都能过,
而线上照样卡死。

## v0.52.1 — 逐笔 profile 不再被主图压扁 (2026-10-24)

### Fixed: home 状态下右上角 profile 挤成一条

两个绘制路径结尾都有一句「把 Y 同步到主图视口,让 profile 在空间上对齐」。
这个对齐只在主图恰好缩放到这根蜡烛附近时才有意义,而在 home(重置)视图里
从来不是:一分钟的逐笔只有几分钱宽,主图的轴被期权墙撑到几十美元,于是所有
柱子落进同一条缝里。报上来时轴是 79–90,数据在 83。

现在按自己的柱子定范围:**这根蜡烛的高低 ∪ 实际成交过的价位,上下各留 10%**。
把蜡烛自身的高低并进来是有意的 —— 一段没有成交的影线是关于这根蜡烛的信息,
只按成交价定范围会把它悄悄裁掉。下面那个成交分布 profile 早就是这么做的,
这次只是把逐笔面板也拉齐。

单一价位(所有成交挤在一个价)会给一条自身千分之一宽的缝,否则零高度视图
什么都画不出来。

### tests/analysis/test_profile_y_fit.py（新增）

7 条。`_fit_profile_y` 不碰 `self`,所以直接从类里取出函数、传一个只记录
`setYRange` 的假面板 —— 不需要 Qt,也不需要构造真 viewer(见下)。

其中一条是读源码的:断言 `_draw_tick_profile` 的函数体里不再出现
`_plot_c.vb.viewRange()`。只测 `_fit_profile_y` 是不够的 —— 把那两行同步
加回它后面,同步仍然会说了算,而纯函数测试一条都不会红。

### 已知:OpenD 未运行时 viewer 构造会卡死（未修）

查这个 bug 时撞上的,和本次改动无关,HEAD 上也一样。`__init__` 末尾会调一次
`_on_option_indicator_toggle()`(因为初始就勾选的复选框不会发 stateChanged),
它同步构造 `OpenQuoteContext`。实测 OpenD 没监听时该构造**不抛异常**,而是
无限重试(20 秒仍在 `network_manager.poll`)。

后果:Options 指标开着而 OpenD 没启动时,viewer 窗口打不开;所有构造 viewer
的测试也会挂住 —— 这次 `tests/analysis` 的两个文件就是因此没能跑,其余 561
条测试通过。

## v0.52.0 — 当天逐笔改为增量读取 (2026-10-23)

### Changed: 刷新不再整天重读 ticks.db

过去的日子已经按天缓存,但**今天**不能缓存 —— 它还在写,所以每一轮刷新都
把整天重读一遍。实测单日 2.5–8.7s,而同样每轮都跑的 SMC 全套只要 250ms,
这一个读取是其余所有东西的十到三十倍。这就是 refresh 下不到 1 秒的原因。

改完之后(同一台机器、同一个库):

```
2026-10-23        首次 2845ms   增量   2ms   提速 1424x   总量/桶集合与全量一致
2026-10-23 offex  首次 3457ms   增量   3ms   提速 1009x   一致
2026-10-22        首次 5962ms   增量   4ms   提速 1639x   一致
2026-10-22 offex  首次 7144ms   增量   4ms   提速 1681x   一致
```

### 为什么不是「读 ts 比上次大的行」

多笔成交共用同一个时间戳。`ts >` 会丢掉那一秒剩下的笔,`ts >=` 会把它们
数两遍。所以改成**从最后一笔所在的那个桶的起点重读,并整桶替换** —— 重读
的只有当前这一个未完成的分钟,总量由构造保证精确,没有任何边界算术可错。

交出去的 dict 不会被就地改写:每次合并都新建顶层 dict,因为上一帧画图的
东西可能还拿着它。

### S/M/L 阈值:唯一的近似

分档阈值是全天成交量的 p33/p67。要对增量来的行分档就得有阈值,而重算阈值
又要把之前所有行重新分一遍 —— 那正是要避免的事。所以阈值在全量加载时冻结,
当天的桶数涨到两倍时再做一次全量重载(一个交易日约十次,而不是每 15 秒一次
的 240 次)。

代价只落在 Tick Profile 的 S/M/L 三个勾选框上,而且形式是「某些单子落到
相邻档位」。总量不受影响,所以热力图、CVD、DCVD、Δ 柱、OffEx 全部精确。
三个框都勾上时 `buy_s+buy_m+buy_l ≡ buy`,连这点差异也看不见。

**SMC 完全不受影响** —— BOS/CHoCH、FVG、OB 都只吃 K 线,不碰逐笔。

### tests/analysis/test_tick_incremental.py（新增）

11 条,其中三条专盯上面那个边界:共用同一秒的成交不能翻倍、当前桶里新来的
一笔必须被看见、交出去的 dict 不能被改写。另有总量必须与全量加载逐项相等、
换标的/换日期/换 offex 要重新开始、桶数翻倍要重新取阈值。

## v0.51.0 — DCVD 灯移到主图右下角 (2026-10-23)

原来是 7 磅字、钉在 DCVD 子图的右上角 —— 那个条带只有几十像素高,数字根本
看不清。当初的理由是「badge 不该挡住它描述的数据」,对于压在柱子上的标记这
是对的,但代价变成没人能读的时候就不成立了。

现在画在价格图右下角,13 磅加粗,文字带上「DCVD」三个字 —— 在子图里上下文
说明了它是什么,放到主图上就没有了。右下角原本是 Chandelier 标签的位置,
它在时灯往上错一行(和 OB 图例叠在热力图图例下面是同一套做法)。

关掉 DCVD 指标时会跟着隐藏,否则它会挂在那儿显示上一次画的值。

### 测试

原有的三条灯测试是从 `_dcvd_items` 里翻 TextItem 找它的,现在它是常驻项,
改成按名字取。新增一条钉住这次搬家本身:灯必须在 `_plot_c` 里、不在
`_plot_dcvd` 里,且 DCVD 面板里不再画第二个 —— 否则灯悄悄退回小字版本,
其余测试一条都不会发现。

## v0.50.1 — 黄灯的说明在一种情况下是假的 (2026-10-23)

### Fixed: 「身后两根都不是负的」有时身后就是负的

上一版把黄灯的理由统一写成这一句,但放宽规则之后多出一种情况:翻转在再前
一根,而紧接着那一根**已经越过 0.4** —— 绿灯在那一根亮过了,当前这根只是
延续。此时身后确实有负数,这句话会把你支去找一根图上明明就有的柱子。

测试报错时把它自己拆穿了:

```
身后两根 +0.89、−0.42 都不是负的，不算翻转。
```

现在分成三种理由:没到阈值 / 前面不够两根 / 翻转在再前一根但绿灯已经在中间
那根亮过(说明这根是延续)/ 身后两根确实都不是负的。

这种情况之所以存在,是因为**信号只亮一次**:一次翻转后连着两根都过阈值,
那是一个绿灯而不是两个,第二根必须说清自己是哪一种。

### Fixed: 开头说明里的 45% / 25% 也过期了

实际是 c1 39.8% / 27.0%、c0 41.6% / 23.4%。和写死的灯内计数同一个毛病,
同一个修法:从当前这套题的 rates 文件里读,文件到之前先不写数字。

## v0.50.0 — 绿灯的「翻转」允许晚一根 (2026-10-23)

### Changed: 翻转后晚一根才到 0.4，也算绿灯

原来要求 dr1 ≥ 0.4 **且前一根为负** —— 0.4 必须落在翻转那一根上。实测
这个限制没有依据:

| | n | 2:1 命中 | 平均 R |
|---|---|---|---|
| 翻转后立刻 ≥0.4 | 80 | 40.0% | +0.200 |
| 翻转后晚一根才 ≥0.4 | 25 | 40.0% | +0.200 |
| ≥0.4 但身后没有翻转 | 53 | 34.0% | +0.019 |
| 全部题目 | 893 | 33.6% | +0.008 |

差值 0.000,置换检验 p = 1.000。起作用的像是**翻转本身**,不是它发生在
哪一根:身后没有翻转的那组就掉回题库的基准率。

放宽后 c1 的绿灯样本 80 → 105。实盘上「翻转后第一根还没放量、第二根才
起来」很常见,原规则把这类全丢了。

**两点保留**:B 组只有 25 题,平均 R 的区间是 [−0.400, +0.800],正确的说法
是「测不出差别」而非「相同」;而且这是在题目自己的数据上挑规则,没有样本外
那一臂。所以放宽入选条件可以,但不该据此调高绿灯的预期。

### 绿灯和黄灯在 c1 上已经分不出来

顺带算出来的,写在这里免得以后又被当成新发现:

```
c1: green n=105 40.0% +0.200R   amber n=300 39.7% +0.190R   red n=430 27.0% −0.191R
c0: green n=118 46.6% +0.398R   amber n=235 39.2% +0.175R   red n=487 23.4% −0.298R
```

c1 上绿灯相对黄灯没有优势(40.0% vs 39.7%)。这套灯真正带信息的是**红灯
那一侧** —— 430 题、27.0%、平均 −0.191 R。c0 上绿灯仍然领先。

### Fixed: 灯里的数字不再写死

`44 题`、`186 题`、`386` 是手写进页面的,题库已经 893,每一个都错了。
现在 `drill_rates.py` 算出 `light` 段,页面从当前这套题的 rates 文件里读。
平均 R 仍由 `3p − 1` 得出而不单独存:凡是进了题库的题都触及过某一边障碍,
2:1 的交易只会付 +2 或 −1。

### tests/strategy/test_drill_rates.py（新增）

`light_of` 必须和页面的 `ruleLight` 一致,否则页面会拿一条规则的战绩去配
另一条规则的灯。九条用例盯的是两份实现最可能分叉的地方:中间那根必须**没到**
阈值(到了的话绿灯是它、不是这一根)、只放宽一根而不是「最近有过负的」、
以及 mark=0/1 时不能越过序列头部。

smoke 里加了对应的一条,并验证改回窄规则会红。

## v0.49.2 — 箭头离虚线远一点 (2026-10-23)

箭尖原本只留 2px,贴着价位线时两者读起来像同一个记号,箭头就不像在「指」
什么了。改成 8px。

## v0.49.1 — 标出成交在哪一根 (2026-10-23)

### Added: 绿箭头指目标、红箭头指止损

判词一直写着「第 4 根触及目标」,但要在图上找到那一根得从决策线开始数蜡烛,
而目标线横贯整张图,眼睛没有着力点。现在直接在那根上画箭头:绿色指目标、
红色指止损。同一根里两边都碰到的,按判词一致算止损,画红的。

**只在那根被揭示之后才画。** 后面的 K 线是一根一根放出来的,箭头如果提前
画在还没揭示的区域里,它不会看起来像坏了 —— 它只是悄悄把答案说了。

箭头的位置是用答案自己的 ATR 倍数**对着当前画出来的蜡烛重算**的,不是读
记录里存的结果。记录里的 `stop` / `target` / `r` / `how` 是答题那一刻冻结
的,题库重新生成后同一个 id 下的 bar 可能变 —— 箭头是对某一根蜡烛的断言,
必须由屏幕上的蜡烛推出来。

`settle()` 现在返回 `hit`("tp" / "sl" / "both" / "none"),不用再去解析判词
的中文字符串来判断是哪一边结束的。

### smoke.mjs

断言找一道窗口内确实触及的题(超时的题没有可指的那一根,会空过),比较
「结算前一根」和「结算那根」的箭头填充数。已验证两种破法都会红:整个不画,
以及去掉揭示闸门让它每根都画。

### 一则查错记录

起因是报「上影线突破 TP 却不算 TP」。查下来结算判据本身没问题 ——
`q.h[j] >= target`,用最高价,上影线是算的;当时读到的那条竖线是 30 根结算
边界。但顺带查出页面上那题的数据是旧的:屏幕显示入场 179.32,而原始 K 线
2026-07-14 13:19 的收盘是 179.4401。题库在答题之后变过,这正是上面不读冻结
记录的原因。

## v0.49.0 — 习题新增第三类：夹角 (2026-10-23)

### Added: 夹角（DK 快线压向慢线）

现有两类的触发都是「又破了个低」—— 练的全是接一个已经跌下来的东西。夹角
是另一种几何:快线转头向下、与慢线收拢,而价格多半**还没破低**,所以现有
判据整个扫不到它。

判据:快线 3 根内向下,间距 5 根内收窄,且间距收到 **0.25 ATR** 以内、或刚
从上方交叉。边沿触发 —— 这个状态一成立就会持续几十根,只有它第一次成立那
根算一道题,否则同一段行情会铺出一串几乎一样的图。

110 个交易日出 104 道,每天 0.9 道。两套题分别到 885 / 888。

**它不是更好的入场,只是一个你做不好的形状。** c1 的夹角 2:1 命中 32.7%、
1:1 命中 51.0%,对比全集的 33.5% / 47.2%,n=104 的标准误约 4.3pp —— 都在噪声
里。加它是为了练,不是为了多一个信号。

### 夹角走自己的间隔游标

回落题的 `GAP` 游标如果和夹角共用,一道夹角就会把 15 根之内的那道回落题挤掉
—— 那是已存在、答案挂在其 id 上的题,会在重新生成时无声消失。所以分开。
`test_adding_it_does_not_displace_a_single_dip` 钉这个:同一天分别跑「只回落」
和「回落+夹角」,要求回落那条流逐条相同。已验证把游标改回共用它会红。

### PINCH_DIP_GAP = 5,不是 GAP

第一版要求夹角距上一道回落题也有 15 根,结果 110 天只出 **26** 道。原因是
夹角紧跟回落 —— 中位间隔只有 6 根,80% 落在某道回落题的 15 根之内。放宽到
5 根得到 104 道,同时仍排掉贴着回落题 1–4 根、在 120 根历史里看起来几乎是同
一张图的那些。

按「避免重复题」定这个数,不按胜率。8 根那档量出 39.5% 看着诱人,但 n=86,
而且用胜率选参数就是在题目自己的数据上拟合。

### 一处先前说法的更正

之前报过夹角与现有题「重合 7%」—— 那是**同一根 bar** 的重合率。按 ±15 根算
是 80%。两个数不矛盾,但 7% 会让人高估它的时间独立性。

### 两个消失的 id

`--replace` 全量重跑后 c1 少了 `2026-09-01_1356_浅回调` 和
`2026-09-10_1332_深回落`。一度以为是夹角顶掉的,关掉夹角单跑证伪:没有夹角
时那道深回落照样落在 13:35。这两行是更早版本生成、靠 append 合并一路带过来
的陈旧行,当前判据根本不产生它们,这次才被清掉。c0 的 784 个 id 全部保留。

## v0.48.1 — 习题 DK 的快慢线颜色是反的 (2026-10-23)

### Fixed: 快线应该蓝、慢线应该金

viewer 里 `mid1`（快）用 `#42a5f5` 蓝，`mid2`（慢）用 `_UP` 金；习题反了。
而且不止反了 —— viewer 其实有**三个**色在**两个角色**上：填充是金（快在上）
/ 紫（快在下），线是蓝快 / 金慢，蓝只属于快线、在填充里根本不出现。习题把
四个角色压成了两个颜色，又顺手对调。

现在对齐：深色主题直接用 viewer 的那三个十六进制值，浅色主题用压暗版本
（白底上 1.4px 的线需要对比度）。下方填充从蓝改成 viewer 的紫 —— 蓝色填充
配蓝色快线会糊成一坨。

### Fixed: viewer 自己的 docstring 和它下面的代码相反

`_draw_kd_band` 的注释写的是「mid1 line (gold) / mid2 line (blue)」，而代码
给 mid1 上的是蓝、mid2 上的是金。习题那版就是照着这段注释写的。改掉注释，
顺便把 alpha-30 更正为代码实际用的 35。

### smoke.mjs

颜色此前在测试里**完全不可见** —— harness 的 `getComputedStyle` 对所有自定义
属性一律返回 `#ffffff`，于是全页面的颜色都是同一个字符串，这次的错配才会跑完
整轮绿灯。改成把 `--*` 原样回显成自己的名字，每个 token 就成了自己的哨兵值
（已确认页面不解析颜色值：没有十六进制切片、没有从 token 拼 rgba）。

第一版断言只检查「两个 token 都出现过」，而两条线互换颜色时两个都还在 —— 正是
报上来的那个 bug，它照样绿。stroke 调用不带参数，所以让 harness 记下 moveTo /
lineTo 的 y：喂一条快线全程在慢线上方的通道，蓝线的平均 y 必须更小（画布上更高）。
已验证互换会红。

## v0.48.0 — 习题主图叠加 DK 多空通道 (2026-10-23)

### Added: DK（多空通道）画在主图上

习题原先只有裸 K 线，而实盘图上一直有这条带子 —— 练的图和看的图不是
同一张。现在把它叠回主图：快慢两条 EMA 通道中线，中间填色，快线在上
填金、在下填蓝，画在蜡烛**之后面**（它是背景，盖在影线上就挡住了要读
的东西）。填充在交叉处断开，免得一段带子串了它刚离开那一侧的颜色。

只画到已揭示的那根柱子为止 —— 再往后是这道题正在问的未来，画出来等于
把答案写在图上。

参数 25/90，和 `analysis/trade_viewer_qt.py` 一致。担心过 span-90 的 EMA
在单日 RTH（约 390 根）里来不及收敛，于是拿 5 个交易日和「用前一日预热」
的版本对照：决策位中位差 2% ATR，相关 0.979，方向 5/5 一致。不值得为此
多一套参数、让习题和它正在训练你读的那张图读数不同。

每题 +2.51 KB（两条线各取两位小数 —— 这是图上的价格不是统计量，多的位
数白白多 0.5 MB），两套题各约 22 MB。

### 命名

项目里一直叫「KD」，但那会和随机指标 KD 混。新字段直接叫 `dk1`/`dk2`，
不把旧名带进新代码。老的配置键和 `backtest/db.py` 的列名没有动 —— 那些
改起来要迁数据，而歧义只存在于人读的地方。

### 重新生成

两套题按同一时间范围重跑：c0 784 题 / 110 天，784 个 id 全部保留；
c1 781 题 / 110 天，779 个保留 —— 另外 2 题位移 1–3 分钟，大概是那几天
原本由 cron 单日生成、这次是整段一起跑。

### smoke.mjs

色带是 path fill 加两次 stroke，不留文字也不留 fillRect，原本所有记录
器都看不见它；于是 harness 开始记 `fill`/`stroke` 和当时的 alpha。

断言第一版写反了顺序：它拿「文件当前状态」当没有通道的基线，而这只在
题库还没有 DK 数据时成立。题重新生成之后基线自己就含色带，再注入一条只
交叉一次的合成通道反而段数更少（8 → 7），功能是好的、测试却红了。改成
先把 `dk1`/`dk2` 清掉取基线再注入 —— 不管磁盘上有没有数据都成立，这本
来就该是它的性质。已验证把读字段的名字改错会红（10 → 10）。

## v0.47.6 — 缺席的那条线要说进度，不只说规则 (2026-10-20)

### Fixed: 「入场超过 20 笔才画」读起来仍像故障

上一版把门槛说清楚了，但只陈述规则、不说你现在站在哪里。11 笔入场时
看到这句话，那条线仍然像坏了而不是「还没到」。

改成报出当前笔数和差额：

```
最近 20 笔：现在 11 笔入场，还差 10 笔开始画 —— 在那之前它与累计完全重合
```

### smoke.mjs

断言写成算术自洽（现在笔数 + 还差 = 21）而不是钉死字面数字 —— 前面的
测试块一改，入场计数就变，钉死的数字会无谓地红。已验证把门槛写错一位
会红，并在消息里报出两个数。

## v0.47.5 — 「最近 20 笔」几乎整条都不画 (2026-10-20)

### Fixed: 滚动胜率只剩一个点

门槛写的是「入场满 10 笔」，但窗口是 `rs.slice(-20)` —— **入场不超过
20 笔时，它就是全部入场**。于是滚动胜率与累计胜率逐点相等，橙线正好压在
青线上把后者盖掉；而在恰好第 10 笔那一刻只有一个点、没有线段可连，看起来
就是「线没画出来」。

报这个问题的那套只有 10 笔入场（56 题），所以整条线只剩末端一个点。

门槛改为 **入场超过 20 笔**，也就是窗口确实是个窗口之后才画。未达门槛时
图例不再留一个指向空无的色块，改成说明：「最近 20 笔：入场超过 20 笔才画，
在那之前它与累计完全重合」。

### smoke.mjs

断言分两头：12 笔入场处「不画，且图例说明理由」，37 笔处「线和色块都回来」。

12 这个数是挑过的 —— 它落在旧门槛 `n >= 10` 与新门槛 `n > 20` 的**分歧
区间**内。第一版把检查点写在 2 笔处，把门槛回退成 `n >= 10` 照样全绿，
等于没测到；改到 12 笔之后回退才会红。

## v0.47.4 — 主图红绿灯被结算灰罩盖住 (2026-10-20)

### Fixed: 「别做」连字一起虚化

结算视野的灰罩从第 30 根一直刷到价格面板右边缘，alpha 0.62，用来区分
「规则看的」和「只是画出来的」。红绿灯就在那个面板的**右下角** ——
正在灰罩里面 —— 而且画在灰罩**之前**，于是连同它后面的 K 线一起被压到
38% 的可见度。

红绿灯是对整道题的判定，不属于被搁置的那段未来，所以应该在灰罩之上。
把那段绘制移到灰罩之后，一行逻辑没改。

### smoke.mjs：桩现在懂 alpha 和绘制顺序

「`fillText` 调用过了」看不见一个随后被别的东西刷了一层的标签 ——
这个 bug 就是这么溜过去的。画布桩补上：

- 跟踪 `globalAlpha`，并通过 `save()` / `restore()` 的栈还原（只建模 alpha，
  够这件事用）
- 按**发出顺序**记录 `fillRect` 与 `fillText`，各带当时的 alpha

于是可以直接断言：红绿灯那次 `fillText` 的 alpha 是 1，且它之后没有任何
半透明 `fillRect` 覆盖到它的坐标。

已验证：在修复前这条断言会红，报的正是
`1 translucent fill(s) painted over the rule light (alpha 0.62)`。

## v0.47.3 — 切换决策位置看着像把进度清空了 (2026-10-20)

### 先说清楚：进度本来就是分开的，这是对的

三套题的 id 分别带 `_c0` / `_c1` / `mine_`。「最低点当根」和「最低点之后
1 根」问的是**不同的决策根** —— 对其中一套的回答不构成对另一套的回答，
所以答案不共享，切过去显示 0 是准确的。

### Fixed: 但它读起来像数据没了

刚做完 397 / 397，切一下就变成「已保存 0 / 399」，旁边紧挨着的按钮是
**清空重做**；与此同时「看成绩」和「跳到未答的」两个按钮一起消失 ——
`badge()` 在 `n === 0` 时把它们都藏了。屏幕上同时发生三件事，没有一件
说明另外两套还在。

两处改动：

- **说清楚钱没丢。** 当前这套一题未答、而别的套有进度时，进度行补一句：
  `已保存 0 / 399（本机）　这一套还没开始；最低点之后 1 根 397 题、
  我的单 18 题仍在`。计数直接数 localStorage 的键后缀，不去加载另外两个
  题库文件。
- **跳转按钮不再因为「没答过」而消失。** 它是卡片之外**唯一**能在题目间
  移动的控件（上一题/下一题都在成绩页会盖掉的那张卡片里）。改成只要有题
  就在。全答完时仍叫「回到题目」。

「看成绩」在一题未答时仍然隐藏 —— 那种情况下成绩页确实是空的。

### smoke.mjs

localStorage 桩补上 `length` 和 `key(i)`（`setCounts()` 要走键）。新增一块
放在最末尾：答完 c1 后切到 c0，断言 c1 的答案不被算作 c0 的、进度行读作 0
且点明另一套仍在并报出题数、跳转按钮仍在、卡片仍在屏幕上。

已验证两处改动各自独立被这块测试抓住。

## v0.47.2 — 做完全部题目之后没路可走 (2026-10-20)

### Fixed: 答完最后一题就出不来了

两个各自都能忍的毛病，正好在「397 / 397、成绩页打开着」这一刻撞在一起：

**一、`badge()` 把唯一的出口藏了。** 没有未答题时它隐藏「跳到未答的」，
看着合理 —— 但那是**唯一**能把题目放回屏幕的控件，上一题/下一题都在
成绩页盖掉的那张卡片里面。现在按钮留着，改名叫「回到题目」；
`jump()` 本来就有 `i < 0 ? QS.length-1 : i` 的兜底，功能不用改。

**二、跳转框绑在 `change` 上。** `change` 只在值与字段原有内容**不同**时
触发，而 `render()` 一直把该字段同步成当前位置 —— 所以在第 397 题上输入
397 再回车，**根本没有事件发生**。而这恰好就是成绩页开着、想把题目调回来
时会输入的数字。补了 `keydown` 的 Enter 分支，`change` 保留（失焦仍有效）。

任何一个单独存在都能绕过去，两个碰一起就是死路。

### smoke.mjs

新增一块，放在文件最末尾 —— 它会把剩下的题全部答完，放在前面会毁掉
partition 和 jump 那两组测试的前提。断言：全部答完后按钮仍可见且文案是
「回到题目」、点它能让卡片回来、在当前序号上回车也能回来、非 Enter 的键
不触发跳转。

已验证两个修复各自独立被这块测试抓住：单独回退任一个，它都会红。

## v0.47.1 — 曲线标注重叠；加上十字线 (2026-10-20)

### Fixed: 三个标签抢同一条槽

两条线的端点标注和盈亏平衡线的标注都写在右侧 70px 的空白里，两条线收尾
值接近时就叠在一起（截图里「近20」和「45%」糊成一团）。底部的「答题序号」
轴名又压在最后一个刻度上。

- 右边距 70 → 96
- 端点标注统一摆放：圆点留在数据上，文字按 15px 最小间距推开，并收在
  画布内
- 平衡线标注移到左端 —— 那是一条横贯全宽的参考线，没理由去挤右边那条槽
- 轴名占住横轴右端，会撞上它的刻度直接不画

### Added: 曲线的十字线

两张图之前是静态的，而上面那张题目图一直有十字线。现在按同一套写法做：
一个模块级游标下标、整幅重绘、读数画在画布内而不是浮层 div。悬停任一张，
两张都出十字线，读数给出第几题、是哪一天哪一分钟、当时的累计胜率与区间、
该题盈亏和累计 R。

### smoke.mjs：让测试能看见坐标

原来的桩只记下 `fillText` 的文字，所以「标签画了」能过、「标签叠在一起」
看不见 —— 这正是上面那个 bug 溜过去的原因。现在连 x、y 一起记，于是能
直接断言：

- 两个端点标注的 y 间距 ≥ 14px（按轴名把两张画布切开再比，否则会拿
  一张图的 y 去比另一张的）
- 平衡线标注 x < 200（在左边，不在右槽）
- 没有数字刻度落在轴名左侧 58px 内
- 悬停后两张图都出现「第 N 题」读数，移开就清掉

同一处标注重叠在本会话早先发布的那份独立报告里也存在，一并修了。

## v0.47.0 — 习题成绩页加入答题顺序曲线 (2026-10-20)

### Added: 答题记录带时间戳

`submit()` 现在写 `rec.at = Date.now()`。在此之前答题记录只有
`{choice, r, kind, id}`，而 `ans` 是按 id 索引的 —— **答题顺序在页面里
根本不可恢复**，`at` 只加在可选的云端那份上。

此前的答案由 `answer_order.js` 排序：从本机 Firefox localStorage 的
`data` 表 rowid 还原。那是普通 rowid 表（主键是 TEXT 不是 INTEGER），
rowid 按插入顺序发放、VACUUM 只重编号不重排，所以行序就是每条答案第一次
写入的次序。该文件逐机生成，与题库一样 gitignore。

### Added: 成绩页的两条曲线

累计胜率（Wilson 95% 区间画成色带）与累计 R，共用「答题序号」横轴。
胜率图上还有「最近 20 笔」和按实际均盈均亏算出的盈亏平衡线。

### 为什么页面要自己做重排检验

上面那些总计是**对一堆题求和，换个顺序不会变**；而曲线只有顺序 ——
回撤、什么时候翻正、近 20 笔那条线，全是一次抽签的结果。最大回撤尤其
容易被读成关于人的事实，其实是关于洗牌的事实。

所以页面自己把同样这些笔重排 2000 次，报告实际序列落在哪个百分位，
并做趋势的置换检验和总 R 的 bootstrap。这样随着题目增加，结论跟着更新，
而不是钉一个当时测过的数。

当前这 92 笔的实测：

```
胜率 45.7%（42/92）      95% 区间 [35.9%, 55.8%]
盈亏平衡需要 44.7%        均盈 +1.19R / 均亏 −0.96R
累计 +1.96 R             bootstrap 95% [−19.1, +23.9]
最大回撤 −7.85 R          重排 20000 次后落在第 85 百分位（比典型更浅）
趋势相关 −0.006          置换检验 p = 0.95
前后两半每笔差 +0.012 R   置换检验 p = 0.96
```

出题的随机打散对统计是好事：它让题目难度与答题位置脱钩，真出现趋势时
那是答题者的变化，不是题目先易后难。代价是横轴是顺序，不是日历。

`smoke.mjs` 补了四条断言。`drawCurves` 包在 try/catch 里（一张图挂掉不该
带走成绩单），这意味着静默失败是可能的 —— 断言是那个 catch 能留着的前提。

### 已知未修：ticks.db 里有重放脏数据

查 2026-09-21 11:51 那题热力图上「一长串垂直红泡」时发现的。
11:42:00–11:45:30 这 3 分半里有 **21,380 笔**成交：全部 `SELL`、
单笔量中位数 **1 股**（有一笔 0 股）、`ttype` 全空、价格 132.66–138.45
而当时市价 139.8。

按到达次序排开，价格是 `132.70 → 131.17 → … → 136.58 → 137.88`，
与到达次序相关 **+0.851**；对照当天真实走势 09:35 是 130.70、10:00 是
134.39、10:30 是 136.49 —— **它在用 3 分半重放当天早上那段路，
盖上「现在」的时间戳**，量被压成 1 股、方向一律记 SELL。

当天 11 点那个小时「≤2 股且 SELL」占 21.9%，相邻小时只有 2.4–2.7%。

污染直接打到 Δr：

```
Δr1  (11:50–11:51)  原始 −0.065   剔除 <138.5 后 −0.065
Δr5  (11:46–11:51)  原始 −0.035   剔除 <138.5 后 −0.035
Δr15 (11:36–11:51)  原始 −0.462   剔除 <138.5 后 −0.022
```

那道题显示的 `15m −0.46` 整个是重放造出来的（41.7 万卖量里 25.7 万是假的）。
要不要在读路径上过滤「远离市价的微型单向簇」是个需要定调的决定 ——
它会改动所有历史统计，所以先记下来不动。

## v0.46.0 — 场外分类改成增量：17.3 分钟 → 1.2 秒 (2026-10-20)

### Fixed: 夜盘 OffEx 一直显示 N/A

起因是用户报「场外 OFFEX 显示 N/A」。三个库对了一下时间：

```
ticks.db       最后一笔  23:40:50
order_book.db  最后快照  23:40:50     ← 原料是齐的
tick_mid.db    最后一笔  20:30:04     ← 只有这个停了
```

`tick_classify` 的 cron 是 `30 20 * * 1-5`，一天跑一次。20:30 正好卡在
盘后收盘（20:00 ET）刚过，而夜盘 20:00–04:00 还在收数据——**结构上就
覆盖不到紧随其后的八小时**。viewer 把曲线停在最后一根有分类的 bar、
后面填 NaN（这是 v0.44.0 故意做的，不让未分类的 bar 当 0 累加、看着像
「场外流量稳定在 −22K」），于是整夜悬停都读 `off n/a`。

### 为什么一天要 17 分钟

量出来的，不是估的：

```
今日盘口快照  384,119 条（约 5 次/秒）
单条 JSON     约 1,481 字节
一次运行要 json.loads 0.57 GB —— 而且每次都从 00:00 重来
```

`_midpoints()` 把一整天的 `ob_snapshots` 全读出来逐条解析，只为取最优
买卖价两个数。docstring 里写的「约 22 秒」早就不成立了。

顺带暴露：每晚 `--days 3` ≈ 52 分钟，而 scheduler 的
`communicate(timeout=1800)` 是 30 分钟——**每晚都超时**，记一条 failed
但子进程没被 kill、继续写库，日志与实情相反。那 3 天里有 2 天早就签完，
`put` 是 REPLACE，算出来一模一样，白跑 35 分钟。

### Added: 断点续跑

`classify_ticks.py` 默认从**这一天已经签到的最后一笔**往后算，只解析
上次运行之后新增的那段盘口。当天一条都没签过时仍然整天跑，所以频繁的
cron 不需要额外的 seed 作业。

窗口往回多读 `RESUME_OVERLAP = 5 分钟`。逐笔不是按到达顺序严格有序的，
一笔 tick 可能在运行扫过它的时间点之后才落进 ticks.db；没有这段重叠，
下一次从它后面开始，它就永远签不上。五分钟的盘口约 1,500 条，相对一天
的 384,000 条等于不要钱。

新增 `--full`（整天重算，即原行为）和 `--since`（显式指定窗口起点）。
`TickMidStore.last_ts()` 用 `ORDER BY ts DESC LIMIT 1` 而不是 `MAX(ts)`：
主键以 (code, ts) 开头，只走一个索引项，空区间返回无行而不是一行 NULL。

### Changed: cron `30 20 * * 1-5` → `*/20 * * * *`，days 3 → 2

续跑之后，没有新数据的一次运行只要几秒，cron 就不必稀疏了。去掉
weekday 限制是因为周五夜盘跨到周六，那些 tick 落在周六这个日历日上，
`1-5` 永远不会去看。days 降到 2 覆盖跨午夜，三天那是用来兜住漏跑的，
20 分钟的节奏兜得更好。

### 实测

```
--days 2 整天重算   1,036.5 秒
--days 2 续跑           1.2 秒
```

补跑后 `tick_mid` 最后一笔 00:15:32，`ticks.db` 00:15:41 —— **落后 8 秒**。

### 已知未修

scheduler 超时不 kill 子进程、日志与实情相反那个 bug 还在
（`analysis/scheduler.py` `_run_classify`）。续跑之后单次运行只有秒级，
触发条件基本消失，但隐患还在。

## v0.45.2 — DCVD 横轴印的是 bar 序号 (2026-10-19)

### Fixed: DCVD 面板横轴显示 4320 这类数字

那是**第 4320 根 bar 的序号**，不是时间、价格或成交量。

`_set_xaxis_ticks()` 给主图配时间标签，再给每个副图配一份「只有位置、
文字为空」的刻度——副图本来就 `setXLink` 到主图，位置自然对齐，空文字
是为了不让时间重复四遍挤在一起。vol / KD / CVD / A/D 各有一行，DCVD
是 v0.44.0 才加的面板，只进了布局没进这个函数。

关键在于**漏掉不会退化成空白**，而是退化成 pyqtgraph 的自动刻度——
横轴数据是 bar 下标，于是自动刻度就把下标印了出来。

修法是补上那一行。同时加 `tests/analysis/test_subplot_xaxis.py`：五个
副图逐一断言刻度文字全空、位置与主图一致，并反过来断言主图确实印的是
时间而不是数字。已验证去掉修复后该测试会红。

## v0.45.1 — 主图渲染快 2.5 倍：同一份桶键算了五遍 (2026-10-19)

### Fixed: 主图刷新延迟

实测 4,081 根 1 分钟 bar，`_render` 从 **1.6–1.9 秒降到 0.63–0.81 秒**，
其中 Python 侧只剩 169 ms，剩下的是 Qt 真正画图的时间。

起因是用户反馈「主图设成 1s 更新，延迟比 moomoo 还是明显大，远超 10s」。
分步计时抓到三个怪事：`_draw_cvd` 520 ms、`_draw_dcvd` 274 ms、
`_draw_delta` 259 ms —— 而 `_draw_delta` 这一轮**一个图元都没生成**。
不画东西还要花四分之一秒，说明时间不在画上。

四个绘制函数加区间 profile，各自用 `iterrows()` + `strptime` + `candle_start`
逐根重建**同一份** bar→tick 桶键列表。单次实测 240 ms（其中 `iterrows`
134 ms、`strptime` 约 106 ms），一次渲染重复五遍，约一秒。

改成算一次：新增模块级 `bar_start_keys()` 做向量化，`_bucket_keys()` 按
`(行数, 首尾 time_key, cm)` 记忆化。五处循环改为按下标取。

`bar_start_keys()` 是逐分支抄 `candle_start()` 的，**没有**用 pandas 的
`floor()`——`floor()` 按 epoch 对齐，`candle_start()` 在小时内对齐，两者
只在「60 能被周期整除」时一致。`TIMEFRAME_MAP` 里八个周期碰巧都满足，
所以抄近路今天能过，等哪天加了 45m 会静默错。`tests/analysis/
test_bar_start_keys.py` 把等价性钉死：八个在用周期逐一对拍
`candle_start()`，外加 45/90 这种不整除小时的；还有一条测试在新周期进了
`TIMEFRAME_MAP` 却没进测试列表时直接报错。

### 已知未修

剩下的约 460 ms 在 Qt 画图本身（每根 bar 一个 `mkBrush`，12k 次/次渲染），
以及逐价位 `sum()`。profile 已经很平，没有单个热点，要再快得减少
QGraphicsItem 数量——是另一类改动。

## v0.45.0 — 规则定型为三变量；红绿灯；一批否定结论 (2026-10-19)

### 规则定型

```
dr1  = (主买 − 主卖) / (主买 + 主卖)        要求 主买+主卖 ≥ 300 股
做多   dr1 ≥ +0.4  且  前一根 dr1 < 0
止损 1.0 × ATR14   目标 1.5 × ATR14   30 根时间止损
```

**是三个变量，不是两个。** 「翻转」此前被漏掉：同一门槛下，翻转
+0.282 对延续 +0.172（dr1≥0.4），+0.157 对 +0.074（dr1≥0）。两个门槛
下增量都是 +0.08~+0.11 R，比流量量级的贡献还大。

这与马尔可夫阶数检验自洽：记忆恰好一阶。`flip` 是一阶，`k`（连了几根）
是二阶以上，实测确实没用。

### Added: 习题的规则红绿灯

判定区与主图右下角各一个，三态同源（共用 `ruleLight()`）。**答题后才亮**
——答题前亮起来的灯不是训练，是照着灯按按钮。

本题库：绿 44 题 +0.250 R，红 186 题（**48%**）−0.234 R。习题按回调低点
挑题，而低点那一刻主动卖通常仍占上风，所以题库系统性地过采样了规则要你
避开的情形。

### Added: 六个研究模块，结论多为否定

> **⚠️ 下表五行已于 2026-11-14 撤回或改写**，见本文件顶部 v0.92.0 那条。
> 这些模块把 K 线（戳在分钟结束）和 `delta_bars`（戳在分钟开始）直接 join，
> 每根 K 读到的是**下一分钟**的订单流。原文保留，不要照着它做决策。
> 判定逐行标在下面。

| 模块 | 问的问题 | 答案 | 2026-11-14 |
|---|---|---|---|
| `run_length.py` | 「多根红后转绿」里，连根次数有用吗 | **符号序列是一阶马尔可夫**：知道上一根 +6.9 个点，知道更多根 +0.02~0.08。游程不含额外信息 | **仍成立**。条件概率在两种对齐下两位小数内相同、最大差 0.003（.536/.573/.589/.573/.636/.590 对 .536/.574/.590/.570/.637/.591；delta 对 delta，两边同步移位） |
| `run_regress.py` | 控制跌幅后 k 还剩多少 | 系数 +0.014，下界 +0.0001，哑变量非单调（k7 为负）。增量 R² +0.00034 | 未重测 |
| `price_location.py` | 价格在剖面里的位置有用吗 | **只有下边界有用**：VAL +0.432、筹码峰下界 +0.227；POC +0.015、筹码峰峰值 +0.058 | **部分撤回**。绝对 R 值全部作废。VAL 在**受控回归**里活下来且几乎不动（`at_val` +0.3444 → +0.3447），因为位置是纯价格量；**筹码峰下界从来没立住** —— 受控系数 +0.111 [−0.016,+0.249] → +0.093 [−0.059,+0.253]，**修正前后都跨零**。它当初能进表是因为只看了桶均值（+0.227）没看受控系数。注意不要写成「掉到 −0.013」：那个 −0.013 是新对齐的**桶均值**，和 +0.111 这个**受控系数**不是同一个量，混着比会把跌幅放大 |
| `level_states.py` | 来向重要吗 | **重要**。「跌到此并收复」只在下边界管用；「自下方到达未破」六个价位全有效；「向上突破」最弱 | **撤回**。登记候选从 5 格掉到 1 格，而且是**另一格** |
| `approach_split.py` | 「未破」那格是哪一半在贡献 | **被打回去越狠越好**，与原机制相反；但一大半是通用的入场时点效应（收在本根下 1/3 +0.157 vs 上 1/3 +0.041，与价位无关） | **撤回**。+0.337 [+0.203,+0.469] → **+0.011 [−0.120,+0.136]** |
| `ml_screen.py` | 模型能打赢规则吗 | **分辨不出**。六个配对比较区间全部跨零，最大差 +0.019 [−0.032, +0.068] | 结论**形式上仍成立**（新对齐下 6 个里仍有 5 个跨零），但**对标的那条规则本身在新对齐下没有优势**，所以这个比较不再支撑任何推论。另：+0.019 这个发表值复现不出来，重写时不要再抄 |

### 为什么不做 GRU

> **⚠️ 这一节的论证已于 2026-11-14 作废。** 它的支点是「树与三变量规则打平」，
> 而那条三变量规则在正确对齐下是 −0.152 R —— **打平的是一个没有优势的东西**，
> 推不出「没有线性之外的结构」。
>
> **结论（不做 GRU）暂时保留，但它目前没有一个干净的依据。** 本节这版论证已废；
> 2026-11-01 那版（40,275 根、±0.005 AUC，记忆 `project_seq_model_no_headroom`）
> **同样不干净** —— 它的池子是「`ok14` 且 `dr1` 有定义的每一根 RTH 分钟」，列名
> 和区间都来自 `backtest/delta_atr_matrix.py`，走的是旧 join。标签 `R14_150` 是
> 纯价格量、干净，但被比较的两边（`dr1` 单变量 AUC 0.617 与 30 根原始 delta 窗口
> 的 GBM 0.621）**用的都是泄漏的流量**。所以那个零结果真正说的是「在泄漏的窗口上，
> 灵活学习器相对泄漏的单根没有增量」，推不出「在正确对齐的流量上没有增量」。
>
> **重跑成本不高**：同一个 `build()` 换成 `load_bar_end` 即可。在那之前，不要把
> 「不做 GRU」当成有证据支持的结论 —— 它现在只是一个未被推翻的默认。

约束在样本不在架构：45 个样本外交易日对上千参数。梯度提升树拿到全部 25 个
特征、能找任意交互作用，与三变量规则打平——那说明这些变量里没有线性之外的
结构，换架构不会变出来。另有两条旁证：LSTM 吃订单流序列 AUC 0.528（单变量
0.639），以及上面的马尔可夫阶数检验。

### 过程中纠正的三处自身错误

- **`absorption.py` 的前视泄漏**：`x = OFI / S` 的 S 漏了 `.shift(1)`，
  四个滚动窗口三个排除当根、第四个不排除。影响小且保守，结论不变。
- **把规则说成两变量**：模型的特征里也没有翻转，所以「树拿到全部特征都
  打不过」是对一个模型没见过的规则说的。
- **笔数未对齐就比较**：拿 GBM 和两条不同笔数的规则比，说法在中间换了。
  对齐并配对之后，六个比较全部「分辨不出」。

## v0.44.0 — 吸收研究；DCVD 补上「量」这一维；订单墙标注与习题热力图 (2026-10-19)

### Added: `backtest/absorption.py` — 吸收信号，事先登记，结论是否定的

把「量大价不动」写成可检验的形式。不是比值 `dp/成交量`（量趋零时爆炸，
且把安静的 bar 算成吸收），而是对**局部价格冲击的残差**：

```
y = dp/ATR            x = OFI / 前 60 根总量中位数
λ = y 对 x 的回归斜率（前 60 根，过原点）
A = (y − λx) / sd     正为看涨吸收
G = 前 60 根 |x| 的 80 分位     触发 |x| ≥ G
```

四个滚动量（S、λ、σ、G）窗口上界都是 t−1，bar t 不参与评判自己的那条线。

**吸收不只是无效，是反的。** 60 个前推样本外交易日：

| 规则 | 笔数 | 每笔 R |
|---|---|---|
| 基准（多/空） | 19196 | −0.101 / −0.072 |
| **吸收做多** | 261 | **−0.361** |
| **吸收做空** | 227 | **−0.566** |
| **大卖量顺势做空** | 2399 | **+0.352** |
| **大买量顺势做多** | 2178 | **+0.285** |

同一道流量门槛，顺势 +0.35、逆势 −0.36，三个阈值两个方向全部同号。
事先登记的尖锐问题（吸收做多必然 dr1<0，与已验证规则正面冲突）答案是
**符号不翻转**。A 与 dr1 相关系数 −0.012，所以这个否定不是「A 只是 dr1
换个写法」——它是独立维度，携带的是负信息。

**事后发现（已标注，未经留出集验证）**：作为对照登记的「大流量顺势」成了
全研究最强的数字。2×2 显示两者都有增量，流量门槛 +0.239 是 dr 的两倍。
区别在 dr1 是**比值**而 x 是**相对自身常态的量级**——一根 dr1=0.5 的清淡
bar 和一根 dr1=0.5 的巨量 bar，前者没有推动力，dr1 分不开而 x 分得开。

报告含「计算公式」九段完整链条，每条右侧写明为何这么定义。

### Added: `backtest/serial_sim.py` — 带仓位约束的串行模拟

此前每笔 R 都是按**机会**计价的。本轮按时间顺序走、只在空仓时接信号。
> **⚠️ 撤回 2026-11-14。** 对齐修正后重跑：**2826 笔 / 每天 47.1 笔 /
> 每笔 −0.085 [−0.128, −0.038]**，最大回撤从 **21.1 R 变成 262.2 R**。
> 「预期会变差，没有」这句话本身被推翻了 —— 它之所以没变差，是因为被比较的
> 两个数都带着同一个前视泄漏。
> **仍然成立的**：持仓中位 3–4 根、0% 走到 30 根时间止损、成交价假设约值
> 0.01 R/笔。这几个不依赖流量判据。

**预期会变差，没有**：2687 笔 / 每天 44.8 笔 / 每笔 +0.258
[+0.203, +0.312]，与按机会计价的 +0.207/+0.247 区间大面积重叠。原因是
持仓中位只有 4 根、0% 走到 30 根时间止损。成交价假设（收盘 vs 下一根
开盘）只值 −0.010 R/笔。信号接受率 32.8%。

### Changed: DCVD 补上「量」这一维

DCVD 是比值，对量一无所知：500 股和 50,000 股的 bar，只要三分之二是买，
读数都是 0.5。现在柱子的**实/淡**表示 `|x| ≥ G`，颜色和高度仍表符号与
比值——透明度是那一栏唯一空着的通道。于是 2×2 直接可读：实心柱越过
±0.4 线就是 +0.351 那一格，而原来的面板只能看到 +0.112 那一格。

两层滚动窗口串联，每天开盘约 40 根没有门槛，这也解释了研究里基准为何
只覆盖 82% 的分钟。

### Fixed: DCVD 的窗口按「根」，而标定全按「分钟」

`DCVD_LOOKBACK = 1` 是 1 根不是 1 分钟。5m 图上它是五分钟读数，而
`DCVD_SCALE` 按分钟实测、±0.4 也只在一分钟的流上验证过。新增
`_dcvd_minutes() = 根数 × 周期`，轴标签改 `DCVD(1m)`，决策线只在窗口
确实等于一分钟时才画，换周期会重算刻度。

### Fixed: DCVD 纵轴显示 500 而真值是 0.5

pyqtgraph 把「范围小于 1」当成换毫单位的理由，又因为没设单位，退化成
`(x0.001)` 后缀。十字光标（不走轴缩放）显示 0.45 而同高度刻度写 500。
后果不是难看是会读错：刚加的 0.40 决策线，在写着 400 的刻度旁边看上去
像 400。`enableAutoSIPrefix(False)`。

### Fixed: 默认勾选的指标不会自己打开

一开始就勾上的 QCheckBox 永远不发 stateChanged，而「揭开子图行」和
「启动期权轮询」都只写在那个回调里。子图行的初始可见性原本是写死的
字面量、靠手工和 `_default_checked` 同步（`# CVD on by default` 就是
那次同步的痕迹）。改成循环读 `self._ind(key)`。

### Changed: 默认 1m、DCVD 开、Option Walls 开

三者互相绑定：±0.4 只在一分钟成立，所以 DCVD 默认开只有在默认周期是
1m 时才说得通。Alerts 不默认开——默认打开一个显示是无害的，默认起一条
没人要的通知流不是。

### Added: 流动性热力图的三项

- **最亮的条带永远带标注**，不受距离与数量约束。原本只按距离排序，
  唯一例外按**峰值**算；而亮度（这一行在窗口里有多大比例被点亮）和峰值
  会反向——一道站了四分钟的中等墙，亮度远高于只活十秒的大墙。
- **鼠标悬停显示该行读数**，与钉住的标注逐字相同（抽出共用的
  `_row_label()`，两处不同写法是面板开始自相矛盾的起点）。
- **工具栏可整体折叠**：状态栏的 `▲ Toolbars` 或 `Ctrl+M`。控件放状态栏
  是因为那是唯一不会被这次折叠带走的一条。

### Fixed: 订单墙「pulled 100%」的分母不是整笔挂单

`300 / 1,020  pulled 100%` 算得没错——走掉的 720 股全是撤单——但 100%
紧挨着「300 / 1,020」，最自然的读法是「整笔都撤了」。改为
`−720  86% pulled / 14% eaten`：两个加起来 100% 的数字本身声明了它们在
瓜分某样东西，而 −720 就在旁边说明瓜分的是什么。

同时与尺寸列对齐：尺寸列在损失不足 10% 时只印峰值（视作完好），后缀却
照样报损失，于是出现「925 −70 pulled」——一个损失，对着一个标签上根本
没出现的峰值，紧挨着一个说什么都没少的字段。

### Changed: 习题热力图改用实盘那套画法

量化从「按 max 线性」改为**对数**——线性量化把一个字节几乎全花在量程顶部，
50,000 股的墙面前 400 股落在 255 分之 2，信息在页面看到它之前就没了。
亮度参考系改为 **99 百分位**，gamma 3.0（同实盘默认）。色标按 bid/ask
**分两层**（青绿/红）——合成一张之后，一道买盘墙和它上方的卖盘墙颜色
一模一样，面板就回答不了它唯一要回答的问题。价格档位 48 → 96，
面板高度 150 → 272。

### Fixed: 习题的三处

- **Δr 的 1 根读数改柱状**，5 根降为背景紫线。每个读数属于它自己那一分钟，
  折线会凭空发明中间那段，窗口越短发明的占比越大。
- **±0.4 决策线**加上，移除与它撞在一起的 p75（0.52，两条读成一条带）。
- **画出结算视野**：图画 60 根未来而规则只看 30 根，目标在第 49 根触及时
  判定说「没碰到」，看起来像算错。第 30 根处画线标「结算到此为止」，
  其后压暗，判定文字点名那一根。

### Fixed: 串行模拟的信号接受率恒为 100%

计数器写在行走循环里，而循环成交后直接从入场跳到出场，被跳过的那些 bar
恰恰就是接不到的信号，从来没进过分母。真实接受率 32.8%。

### Removed: 卖方衰竭标记（Exh）

从一开始就没有预测力，而且是自己的注释记下来的：2,758 个五秒窗口上，
rho +0.02、分位非单调、每一档区间都跨零。图上一个没有后续含义的标记，
实际效果就是噪声。viewer 减 231 行，连带去掉它那套按日缓存（繁忙日要扫
七十多万行逐笔）。

### Fixed: 吸收研究自身的一处前视泄漏

`x = OFI / S` 里的 S 起初没有 `.shift(1)`，而 λ、σ、G 三个都有——四个
窗口三个排除 t、第四个不排除。影响小且保守（吸收做多 −0.390→−0.361），
全部结论不变，但三个排除一个不排除是没人记得住的不一致。

## v0.43.1 — DCVD 窗口改回 1 根，画成柱状 (2026-10-17)

### Fixed: 选 5 根的理由本身是错的

v0.42.0 把窗口从 10 改成 5，理由写在注释里：「1 根窗口下 14.7% 的 bar 顶在
\|DCVD\| > 0.9」。那个数是在**全时段**上算的——盘前盘后 88,418 根稀薄 bar
把它撑到 17.3%，而这个时段不交易。

| 范围 | \|dr1\| > 0.9 |
|---|---|
| 全时段（含盘前盘后） | 12.6% |
| 仅盘前盘后 | 17.3% |
| **仅 RTH** | **1.6%** |

它还和同一个文件里隔几行的 `DCVD_SCALE` 自相矛盾：1 根的 p99 是 0.93，
容不下 14.7% 的读数超过 0.9。两个数不可能同时成立。

### Changed: 窗口 5 → 1

只有 1 根能预测。60 个前推样本外交易日（v0.43.0）：

| 规则 | 净 R/笔 |
|---|---|
| 基准：每一分钟做多 | −0.101 |
| **\|DCVD\| ≥ 0.4 做多** | **+0.207** |
| 基准：每一分钟做空 | −0.062 |
| **\|DCVD\| ≤ −0.4 做空** | **+0.247** |

同一条规则换成 5 根窗口一文不值（边际中位 +0.005）：对五分钟取平均，
把它要测的那个失衡本身抹掉了。

### Changed: 填充折线 → 柱状 + 背景线

每个读数属于它自己那一分钟。两点之间连线画出的是**没有人测量过的线段**，
窗口越短被凭空发明的部分占比越大——这才是 1 根窗口下面板看起来像噪声的
原因，不是窗口的错。5 根读数降级为背景折线（`DCVD_CONTEXT`）。

### Added: `DCVD_MIN_SIGNED = 300`

与回测同一门槛。低于它时一笔小单就能把比值推到 ±1。代价极小（38,049 根
RTH bar 里只有 87 根，0.2%），但它保证面板显示的是回测真正交易过的那个量。
不足的 bar 画成**空缺而非 0**——0 是在宣称「买卖均衡」，那是关于盘面的
论断，不是「没有盘面」。门槛加在**窗口总量**上而非单根上，所以放宽窗口后
稀薄 bar 仍能累积出有效读数。

### Added: 决策线 ±0.4，移除 p75

两侧都画，因为空头侧实测对称（相对各自基准的增量 +0.308 / +0.309，
三个盈亏比上一致）。移除 p75：1 根窗口下它在 0.517，和 0.4 挤成一条带，
两条都认不出来。p90 在 0.700，留着当「异常」标记。

配色三个色系互不重叠：柱用图表自身的买卖绿红，背景线用全图别处没用过的
淡紫（`#b39ddb`，免得被读成第三个方向），决策线用更暖的黄（`#ffd54f`）——
参考线与数据序列同色正是之前那版面板含混的原因。

### Tests

新增 15 个：门槛（含「刚好到门槛要读得出」「门槛加在窗口总量而非单根上」）、
缺口不污染后续 bar、柱而非线、背景线在 `look ≥ 5` 时不重复画、±0.4 两侧都在、
p75 已移除。原有测试的成交量量级（100）全在门槛之下，统一上调。

另修一个既有缺陷：`test_a_longer_window_narrows_the_axis` 把 spinbox 拨到 30
后不还原，状态漏给后续测试，只是靠执行顺序碰巧没出事。加 autouse 夹具回零。

**需重启 viewer 生效。**

## v0.43.0 — 全量回测：delta_r × ATR 矩阵与前推验证 (2026-10-17)

回测此前只跑习题集那 386 个事件，而那套事件定义经过结构类别、时段
（`BEFORE=120` 使题目只出现在 11:30 之后）和 15 根间隔锁三重筛选。
该定义本身此前已测出没有优势，去掉它不损失什么，却把样本换成
**每一个 RTH 分钟：40,110 分钟 / 105 个交易日**。

### Added: `backtest/delta_atr_matrix.py`

ATR 此前被当成一个维度测，实际是四个：

| 维度 | 取值 |
|---|---|
| 周期 | Wilder n = 5 / 7 / 10 / 14 / 21 / 30 |
| 平滑度 | 原始 / SMA5 / SMA10 / EMA10 / EMA20 |
| 判定形式 | 差分 1/5/10 根、OLS 回归斜率 10/20 根、高于 60 根中位 |
| 风险单位 | 定义止损、目标、标签与价差占比的那个周期（7/14/21） |

交叉 delta_r（窗口 1/5 × 阈值 0/0.2/0.4）与盈亏比 1:1..1:3，
共 **18,990 个组合**。输出 plotly 报告与全量 `cells.csv`。

回归斜率用闭式解：30 条序列做 rolling polyfit 要几分钟，而斜率是滚动和
的比值、且只需符号，分母恒正可以直接丢弃。

### Added: `backtest/walk_forward.py`

单次切分把 70 天用于挑选、只剩 35 天检验，而相邻分钟的 30 根前瞻窗口几乎
完全重合——**有效样本接近交易日数，不是分钟数**。改为训练窗 ≥45 天、
其后 15 天计分、滚动 4 折，样本外加厚到 **60 天**。锚定与滚动两种模式都跑，
只在其中一种下成立的规则不算站住。

同时测两件不同的事：**规则**（每折相同，汇总即一次更长的样本外读数）与
**挑选这个动作本身**（每折重新排序取第一名——这才是实际会做的事，也是
网格通常死掉的地方）。

### 结果

| 规则 | 笔数 | 净 R (1:1.5) | 95% 区间 |
|---|---|---|---|
| 基准：每一分钟 | 22500 | −0.101 | [−0.141, −0.064] |
| dr1 ≥ 0 | 11053 | +0.100 | [+0.059, +0.143] |
| **dr1 ≥ 0.4** | 3897 | **+0.207** | [+0.147, +0.266] |
| **dr1 ≤ −0.4（做空）** | 4256 | **+0.247** | [+0.196, +0.300] |

两侧相对各自基准的增量是 **+0.308 / +0.309**，三个 RR 上一致——
delta_r 对两个方向的预测力相同。空头净 R 更高是因为三倍杠杆 ETF 的波动
衰减给空头一个结构性顺风，不是信号更好。

**ATR 的四个维度全部单调改善**（周期越长、平滑越重、越不判方向越好），
但作为边际贡献清不过噪声：固定 `dr1≥0.4` 后，事先选定的
`ATR14 原始 斜率10` 增量是 +0.081 [+0.003, +0.161]，勉强擦线。
三条单调性合起来说明 ATR 在这里不是择时信号，只是个慢速的波动率状态开关。

**基准胜率贴着打平线**（49.4% / 44.3% / 40.0% / 36.7% / 33.7%
对 50.0% / 44.4% / 40.0% / 36.4% / 33.3%）。无漂移随机游走先碰到 +k 倍止损
距离的概率恰好是 1/(1+k)，与 +k 赔 1 的打平胜率相等——这是三重标签没有
漏进未来信息的签名，也解释了为什么从历史价格派生的 ATR 变换不出信息。

### 两处贯穿始终的统计约束

- 自助法**一律重采样交易日而非分钟**。
- 「某一项值不值」是差值，用**同一次重采样配对**计算；两个各自的区间是否
  重叠回答不了这个问题。

30 根内未触及任何障碍的交易按收盘了结（时间止损），而不是丢弃——丢弃会让
样本随目标变化，且只有事后才知道哪些分钟会了结。

详见 `backtest/results/20261017_0303_delta_atr_matrix/REVIEW.md`
与 `backtest/results/20261017_0322_walk_forward/REVIEW.md`。

## v0.42.1 — DCVD 的标签和提示改回英文 (2026-10-17)

轴标签是一条旋转过的窄条，CJK 在那个宽度上几乎糊成一团，而且 viewer 其余
UI 字符串本来就都是英文。`DCVD 5根` → **`DCVD(5)`**，tooltip 同样改英文。

顺带清掉第 940 行那条中文注释（`# True = 红涨绿跌`）——它违反 CLAUDE.md
的「注释和 docstring 必须英文」，是上次改红绿蜡烛时留下的。文件里现在
零个 CJK 字符。

## v0.42.0 — DCVD 看不清：窗口太长，刻度全错 (2026-10-17)

DCVD 就是 `sum(buy−sell)/sum(buy+sell)`，和习题里的 delta_r 是同一个量。
它在图上常年贴着 0.1 附近，两个原因叠加。

实测 38,049 个 RTH 分钟 / 104 个交易日（SOXL，2026-05-19..10-16）：

| 窗口 | \|值\| 中位 | p90 | p99 | 超过 0.5 |
|---|---|---|---|---|
| 1 根 | **0.316** | 0.700 | 0.93 | 26.8% |
| 5 根 | 0.187 | 0.448 | 0.68 | 6.5% |
| **10 根（原默认）** | **0.148** | 0.365 | 0.56 | **2.4%** |
| 30 根 | 0.103 | 0.270 | 0.42 | 0.3% |

### Fixed: 纵轴写死 ±1.05，而数据只住在 ±0.15

参考线画在 ±0.5，**97.6% 的时间碰不到**；典型读数只占面板高度的七分之一。

不能改自动缩放——原注释那条理由是对的，归一化的意义就是「0.4 在任何一天都
是同一个意思」，自动缩放会毁掉它。所以改成**按窗口固定**：纵轴取该窗口的实测
p99，参考线取 p75 和 p90。5 根时是轴 ±0.71、参考线 ±0.32 / ±0.45。

### Changed: 窗口可调，默认 10 → 5

实测区分力：**1 根 +13.1 点，5 根 +7.2 点，15 根 +1.5 点**。原来的 10 根正落在
信号已经衰减大半的区间。工具栏 DCVD 旁边加了 spinbox（1–30），换窗口时纵轴
和参考线跟着重算，所以短窗口不会削顶、长窗口不会压扁。

`tests/analysis/test_dcvd_scale.py` 15 个测试钉住实测表（分位有序、窗口越长
越平、插值、越界截断、p75 必须在面板的 25% 高度以上）。原来那个「轴必须
±1.0」的测试改写成测真正的性质：**喂进完全不同的数据，轴不许动**。

## v0.41.2 — 成绩页显示进场与 delta_r 的吻合度 (2026-10-17)

参数网格扫完之后加的。扫描结论是**不要调参数**：止损 × 目标 56 个格子、
三个分组，按交易日自助法的区间**无一例外跨 0**，包括 深回落 上那个
+0.147 R／题的最优格（区间 [−0.238, +0.585]）——它是从 56 个格子里挑出来
的，零均值里最大的那个本来就好看。

既然参数调不动，值得知道的就变成：**进场直觉是不是已经在做 delta_r 做的
事。** delta_r 是整场唯一反复活下来的特征（42.8% 对 25.3%），而当前成绩的
42% 胜率恰好在那个水平。两种可能：直觉已经复制了它（那这个指标没有增量），
或者两者独立（那可以叠加）。

新增一行，拿**你进场的题里 delta_r ≥ 0 的比例**和**题库整体的比例**比——
和 50% 比没有意义，题库本身就不是一半一半。

## v0.41.1 — 盈亏平衡胜率算错了，和总 R 自相矛盾 (2026-10-17)

### Fixed: 用计划目标算盈亏平衡，而不是实际拿到的

```
入场后胜率              22 / 53 = 42%
这个盈亏比的盈亏平衡胜率   39%  ✓ 够了
你的总 R                −3.74            ← 同一张表上
```

39% 是拿**平均目标 1.57 R** 算的，等于假设每笔盈利都吃满目标。实际吃不满：
既没碰止盈也没碰止损的单子在第 30 根按收盘结算，只拿到一个零头，它们算进
胜率却几乎不贡献 R。所以这张卡会在亏 3.74 R 的同时宣布"够了"。

现在用**实际的平均盈利和平均亏损**算，并把两个数直接列出来：

```
实际 平均盈利 / 平均亏损    +1.18 R / −1.00 R （计划目标 1.57 R）
按实际盈亏算的盈亏平衡胜率   46%  ✗ 还不够
```

计划和实际差 10% 以上时，「读法」里会写明机制：止损 1.99 ATR 配 1.57 R 等于
把止盈放到 **3.12 ATR** 之外，而 30 根内走到 +2 ATR 的概率只有约三成。

## v0.41.0 — 做过的题排到最前，跳题改为按身份定位 (2026-10-16)

### Changed: 已答的题全部排到最前面

`next()` 是单纯的 `idx++`，不看答没答过，所以从任何位置往前走都会撞上已经
做完的题——上次会话答的，或者跳过去答的。现在**已答的全部排到最前**，未答
的在后面连成一段，往前走只会遇到新题；已答的仍可用 `← 上一题` 和跳题框回看。

分区**只在加载时做一次**，不在每次提交后重做——否则光标下的那道题会被挪走。

**未答那一段会重新铺开按交易日**。把整个列表铺开再切两半是不够的：前半段抽走
的题，正是原本把后半段同一天两题隔开的那些。

### Fixed: 分区会让跳题的序号跨会话错位

位置序号只在**本次加载内**稳定。今天记下「第 52 题」，明天重新加载时 51 道
已答的排到前面，52 指向的就不是那一题了。

所以跳题框现在**两种都收**：

- **纯数字** → 位置序号（越界两端都收住）
- **`10-15 11:32`** → 按题目自己的日期时间定位，**重排之后仍然命中同一题**

找不到会提示，而不是静默跳到别处。

`smoke.mjs` 钉了五条：已答的在最前、未答区间内相邻同日仍为 0、按时间跳题命中、
重排后仍命中、不存在的时间会提示。

## v0.40.1 — 条带字幕压在数据上 (2026-10-16)

### Fixed: 两行字幕画在框内，和成交量分布、气泡重叠

字幕画在条带**框内**的左上角，而那正是成交量分布和气泡所在的位置，两者直接
叠印，都看不清。字幕属于框外。现在一行、放在框上方的空隙里，左右分开排，
不会伸进中间。多留了 `CAP_H = 18` 给它、`AXIS_H = 16` 给底部刻度。

`smoke.mjs` 把版面算术钉住：字幕基线必须在框上沿之上、条带不许压 RSI 面板、
底部刻度不许掉出画布。

### Fixed: 确认那一根收在低点之下时，文案和符号都不对

```js
const give = q.entry - q.low0;   // 可以是负的
`让掉了 ${fmt(give)}`            // → "-0.12"，ASCII 连字符
```

确认那一根**可以收在被标记的低点之下**，那种情况等待不但没有代价，还买到了
更好的价——写成「让掉了 −0.12」既是错的符号也是错的话。现在分开说，负的那
一侧写「反而比低点还低 0.12，等待没有付出代价」。

顺带把「距 POC」和基准率里的 `delta_r(1m)` 也接进 `sr()`——它们都能是负数，
之前还在手搓符号。

## v0.40.0 — 订单流条带对齐决策线，成交量分布补上空白，上一题／跳题 (2026-10-16)

### Fixed: 条带右侧压在未被揭晓的 K 线下面，看起来像泄露

数据上没有泄露——气泡和热力的窗口都是 `(决策−30分, 决策]`，一个点都不越界。
但条带**铺满整个绘图宽度，而价格图的决策线只在 66% 处**，所以条带右边那三分之
一正好压在被隐藏的未来区底下，眼睛会把它读成"提前显示了"。

**一个让你怀疑自己是不是看到了答案的训练工具，无论数据多干净都是坏的。**

所以条带的右边缘现在**对齐决策线**（宽度取自决策那根 K 的 x），未来区下方保持
空白。30 分钟铺在约 580px 上仍有每列 3px——当初叠加在 K 线上时只有 0.8px，那才
是真正看不清的原因。

另加：条带底部有自己的刻度（`−30分 −20分 −10分 决策`），右边缘是实的粗线，
标题直接写明"这一条的时间轴和上方价格图不同轴"。

`tests/strategy/test_drill_gen.py::TestFlowStripShowsNoFuture` 四个测试按性质
写：把决策之后的成交量改成 500 万股、价格推到区间顶，断言气泡和成交量分布
**输出完全不变**。

### New: 没有挂单归档的日子，背景画成交量分布

挂单归档从 2026-10-12 起（`depth_bars` 更短，只有 2 天），**10-12 之前的挂单
没被采集过，也补不回来**——`order_book.db` 按行数修剪，一天多就删光。

但**成交量分布可以从逐笔重建**，五个月全有。所以没有挂单的日子背景改画它，并
在标题里区分清楚：

| | 画的是 |
|---|---|
| 挂单热力 | 当时**挂着等**的量（27/378 题） |
| 成交量分布 | 当时**实际成交掉**的量（346/378 题） |

两者不能互相替代——只看成交看不出有没有人在接。条带有内容的题从 27 升到 373。

成交量分布**稀疏存**（只记非零格）：它的格子约 95% 是空的，稠密 base64 每题
要 11.5 KB、全套多 4 MB；稀疏之后只多 1.3 MB。

### New: 上一题、跳题

原先只能往前。现在 `← 上一题`（快捷键 P）、`N` 下一题、顶部可直接跳到第 n 题。

**回看已答的题会带着结果显示**，不会让你重答——重答会覆盖第一次的答案，而被
统计的是第一次那个。

## v0.39.0 — 订单流独立成一条带，主动成交气泡，价差修正 (2026-10-16)

### New: 订单流不再叠在 K 线上，自己一条带

叠加本来就不成立：**挂单热力覆盖决策前 30 分钟、每列 10 秒共 180 列，而价格
图横跨三小时**。硬叠就是把 180 列压进最后 30 根蜡烛，两边都看不清。

现在它在 RSI 下面有自己的 150px 带，横轴独占那 30 分钟。里面两样：

- **背景**：挂单热力（归档从 2026-10-12 起，27/378 题有）
- **气泡**：每 10 秒一列，`|主动买 − 主动卖| ≥ 5000 股` 画一个，位置在该列
  最后成交价，绿买红卖，**半径取成交量的平方根**（让面积而非宽度表示大小）

和 viewer 的 `detect_aggressor_bubbles` 同一个定义，同样的 10 秒列。

**气泡只要逐笔，不要盘口** —— 逐笔有五个月，所以 **359/378 题（95%）有气泡**，
而挂单热力只有 27 题。每题气泡数中位 6，范围 1–89（阈值是绝对量，淡日自然
少）。「我的交易」那套 127/129 有。

没有归档的日子带里会写明「这一天没有挂单归档，只有成交气泡」，而不是留白。

### Fixed: 价差成本高估 2.7 倍

```js
const SPREAD = 0.04;                                  // 拍的
const costOf = (q, s) => 2 * SPREAD / (s * q.atr);    // 扣了两个
```

**一轮来回只付一个价差**：买在卖一是高于中间价半个，卖在买一是低于半个，
加起来正好一个。扣两个是重复计算。而且 0.04 是拍的——实测 RTH 中位是
**0.030**（154,263 张盘口快照，p25 0.02 / p75 0.04 / p90 0.05，2 个交易日）。

两处加起来高估 **2.7 倍**。基准线同样被高估，所以相对比较不受影响，但「扣价差
后」那几个绝对值全都偏悲观。

### Changed: 平均 R 给两个分母

「每题平均 R」除的是**所有答过的题，含放过的**——它和「全部放过 0.00」「全部
进场」同分母，否则三者没法比。但只给这一个会误导：只挑两题进、赚 4 R 的人，
每题平均 +0.20、每笔平均 +2.00。现在两个都列，分母写在标签里。

## v0.38.0 — 出题顺序打乱，且相邻两题不同场 (2026-10-16)

### Changed: 题目不再按时间顺序出

题库按日期时间排序，所以照文件顺序走，连着几题来自同一场的相邻分钟——第二题
图就已经眼熟了，**练的是记忆不是判断**。

不只是随机打乱：纯随机偶尔仍会把同一天的排在一起，所以打乱之后还做一次
**按交易日的铺开**（贪心地每次从剩余最多、且不等于上一题的那一天里取）。
实测 378 题，**相邻同日 0 对**。

顺序是**带种子的**，种子存在 localStorage：否则每次刷新顺序都变，「跳到未答
的」明天就指向别的地方了。新增「重新洗牌」按钮重新抽一个种子，**已答的记录
不受影响**（答案按 id 存，和顺序无关）。

`smoke.mjs` 断言三件事：顺序确实不等于文件顺序、相邻同日为 0、重新加载后顺序
不变。

## v0.37.3 — 正负号读不出来 (2026-10-16)

### Fixed: `入场 — +0.50 R` 看不出是正是负

破折号正好落在负号该在的位置，扫一眼 `入场 — +0.50` 和 `入场 — −0.50` 一样。
**改成冒号**：`入场：+0.50 R`。成绩页里用作项目符号的 `——` 也换掉了，那几行的
值同样是带符号的数字。

### Changed: 所有带符号的数字走同一个格式化函数

符号原先在十几处用 `x>=0?"+":""` 现搭，负号是 ASCII 连字符——比旁边加粗的
加号细一截，一眼就漏掉。统一成 `sr()`，负号用真正的减号 U+2212，**加减视觉
等重**。

`smoke.mjs` 断言标题不含破折号、负数不用 ASCII 连字符。

## v0.37.2 — 成绩页的分类统计从来没显示过，胜率补上分母和参照 (2026-10-16)

### Fixed: 按题型分的统计一行都没渲染过

`byKind` 的 key 用的是旧 schema 的 `real` / `decoy` / `mine`，而生成器早就
在写 `深回落` / `浅回调` / `我的交易`。三行全部匹配不上，于是**一行都不显示**
——一张少了几行的表看起来还是一张表。

修好之后每一类都带自己的胜率和基准。

### Changed: 胜率带上分母和盈亏平衡线

原来只有一个百分比。**60% 是好是坏取决于盈亏比**：目标 1.5R 时盈亏平衡需要
40%，目标 0.6R 时需要 63%。现在三行连着看：

```
入场后胜率              12 / 20 = 60%
这个盈亏比的盈亏平衡胜率   40%  ✓ 够了
放过的题里本可盈利的      7 / 14  （按 1 ATR 止损 / 2R 算）
```

最后一行是机会成本——只看进场的胜率，会漏掉"你放过了多少本来能赚的"。

### Changed: `smoke.mjs` 覆盖成绩页

答几题、调 `report()`、断言总 R / 带分母的胜率 / 盈亏平衡线 / 分类统计四样
都在。死 key 那种 bug 打开页面看不出来。

## v0.37.1 — SOXS 的单子按 SOXL 出题，止损滑块改到够得着的范围 (2026-10-15)

### Changed: SOXS 的交易全部以 SOXL 呈现

**决策输入是 SOXL 的订单流，SOXS 只是表达工具。** 所以这些题不需要 SOXS 的
逐笔数据（也没有），它们需要同一时刻 SOXL 的——那个有。

实测两者的反向关系（2026-09-01..10-10，10,920 个共同 RTH 分钟）：

| | |
|---|---|
| 1 分钟收益率相关 | **−0.9898** |
| 回归斜率 SOXS~SOXL | **−1.008** |
| 逐分钟方向相反 | 95.8% |
| SOXL 波动最大的 20% 分钟 | **100.0%** |

于是 62 题变 **129 题**，而且补上了做空（67 题）——生成的那批全是做多。
全部 129 题都有 delta。

三个坑，都是靠数据而不是靠假设爬出来的：

**`Direction` 记的是对市场的看法，不是在该标的上的持仓方向。** SOXS 的单子
目标 92.5% 在 SOXS 入场价上方（即做多 SOXS），而列里写的是 `short`。所以这
一列本来就是 SOXL 口径，不需要翻转。

**`Symbol` 列有 19% 对不上**（129 笔里 24 笔），比如 `SOXL` 行记着 51.98 的
止损——那是 SOXS 的价位。改成按解出的入场价和两个标的当时收盘价比，谁近算谁。

**成交价不在 ledger 里**，`Entry` 列基本是空的，而 `ShotTime` 是截图时间不是
成交时间。用那一分钟的收盘价当入场，会让止损跑到错误的一侧——SOXL 原单有
49% 如此。改用 `|target−entry| = rr × |entry−stop|` 从止损、目标、`INIT R/R`
反解入场价，**解出的价格 100% 落在止损和目标之间**。

最后不比绝对价位而是**比距离**：当时的止损离他自己的成交价多少个 ATR，再放到
这道题的入场价上。方向由构造保证，**129/129 全对**，而且和滑块同单位。

### Changed: 止损滑块范围 0.25–2.0 → 0.25–5.0 ATR

从 129 笔真实交易量出来的：

```
当时止损距离  中位 2.07 ATR   p10 1.01   p90 3.94
当时目标距离  中位 2.83 ATR   p10 1.29   p90 7.14
当时盈亏比    中位 1.49 R
```

**旧的上限 2.0 连中位数都够不到。** 目标滑块同步放到 8.0，默认值改成
1.00 / 2.00 ATR。

## v0.37.0 — 用自己做过的单出题，蜡烛分红绿，提交后自动播放 (2026-10-15)

### New: `strategy/drill_ledger.py` — 从交易记录出题

同一个入场点，你当时按下去过一次，现在不带记忆地再决定一次。记录里有而生成
的题给不了的三样：**入场点是人选的**（不是扫描器按规则找的）、**当时用的止损
止盈在档**、**多空都有**。

揭晓之后把两套参数放在同一个入场点上重算，这能分开两件事——以前混在一起看
不出来：

- 新参数救回来了 → **亏的是设置，不是位置**
- 换一套还是亏 → **问题在位置本身**

当时的止损止盈**提交后才显示**，否则直接锚定。

**只出 SOXL。** 采集目标里只有 `US.SOXL`：`ticks.db` 有 5,197 万笔 SOXL、
**5.2 万笔 SOXS（只有 2026-07-09 一天）**，`order_book.db` 里没有 SOXS。
SOXS 的题会完全没有 delta，而 delta_r 是唯一反复经得起对照的特征。
用户 470 笔交易里 200 笔是 SOXS——**这是一个采集缺口，不是出题的选择**。

每道题带 `nobase: True`：这些入场点不属于测过的「深回落」「浅回调」，页面
不会把那些命中率套在它们身上。

当前 62 题（37 盈 / 25 亏）。`--sessions` 可加夜盘（另有 75 笔），`--symbols`
可加别的标的——但在采集补上之前，加了也没有订单流。

### Fixed: 所有蜡烛都是黑的

涨跌都用 `ink`（近黑），唯一区别是涨空心、跌实心——而蜡烛只有 4 像素宽，
这个区别根本看不出来。现在 **颜色 + 空心/实心** 双重编码：涨绿空心、跌红实心。
不是只靠颜色，所以色觉异常和黑白打印也分得开。

### Changed: 提交后自动播放到最后一根

原来停在决策那根等你点。现在自动播，而且**播到窗口末尾而不是结算那一根**——
成交之后的几根才告诉你是出早了还是位置本来就不对。结算在第几根仍然写在计数
器里。◀ ▶ 和 ⏸ 随时接管。

## v0.36.1 — 每日出题的三个静默失败 (2026-10-15)

21:00 的出题任务第一次真正运行就崩了，查下去牵出三个 bug，共同点是**都不报错**
——调用方拿到一个看起来正常的结果，只是里面少了东西。

### Fixed: `--append` 读不回自己写出去的文件

输出早先改成 `window.DRILL_c1=[…];`（为了让页面在 `file://` 下用 `<script>`
加载），但读的那一端还在 `json.loads`，于是 `JSONDecodeError`。改了写没改读。
新增 `_read_set()` 两种格式都认，四个测试钉住往返。

### Fixed: `delta_bars.load` 把请求范围的最后一天切掉

```python
start, end = pd.Timestamp(start), pd.Timestamp(end)   # 裸日期 → 当天 00:00
return df.loc[start:end]                              # 最后一天只剩午夜那根
```

传 `end="2026-10-14"` 就只到 10-14 00:00，**那一整个交易日的盘中 bar 全没了**。

- 大批生成（`--end 2026-10-14`）→ 10-14 的题没有 delta
- 每日追加只生成一天，而那天就是最后一天 → **这个任务永远产不出带 delta 的题**

delta_r 是整个项目里唯一反复经得起对照的特征，缺了它的题没有意义。现在裸日期
自动延到当天 23:59，显式时间戳仍然尊重原值。

### Fixed: 重建缓存时整个覆盖，把五个月削成四天

`build()` 之后直接 `to_parquet`，缓存被替换成这次请求的范围。scheduler 的
`bottom_holdout` 每晚 20:45 用 `--days 3` 调它，于是缓存从 05-18..10-15 变成
`10-11 20:14 .. 10-15 20:45`。之后任何调用方拿到的都是近乎空的数据。

改成**只建缺口再合并**。`tests/feeds/test_delta_bars_cache.py` 四个测试覆盖
边界和不缩水两件事。

### New: `drill_gen --replace`

数据修好之后要重出已经生成过的日子，`--append` 会当成"已有"跳过。`--replace`
先丢掉区间内的旧题再生成。已用它重出 10-14 和 10-15。

**现状**：c1 378 题 / c0 380 题，98% 有 delta（剩下 2% 是成交低于 300 股阈值的
稀薄分钟，本来就该是 None），10-12 起共 27 题带挂单热力图。

## v0.36.0 — 习题逐根播放，止损与止盈解耦 (2026-10-15)

### Changed: 后续 K 线一根一根放，不再一次揭晓

提交之后图表停在决策那一根，按 **▶ 下一根**（方向键 →）走一根，**⏩ 自动**
（空格）自动播到结算那一根为止，**⏭ 全部** 直接看完。计数器写明「第 n / N 根
（第 k 根结算）」。

一次性揭晓只能告诉你对了还是错了；盘感要练的是看着它一根一根走出来。横轴
仍按整个窗口铺开，所以播放时蜡烛只在右侧填充，不会左右跳动。

### Fixed: 拉止损会把止盈一起拖走

目标原先以 **R** 为单位，而 R 是止损距离的倍数，所以动止损就等于动目标 ——
想「放宽止损但目标不变」做不到。

现在两条都按 **ATR** 独立设定：

    stop   = entry − stopAtr × ATR
    target = entry + tgtAtr  × ATR
    R      = tgtAtr / stopAtr        ← 由两者相除得出，不再是拨出来的

盈亏比变成显示值而不是输入值。结算逻辑不变：触及目标记 `+R`，触及止损记
`−1`，同一根里两边都碰到按最坏算，30 根内都没碰到按收盘价折算。成绩页的
1:1 / 2:1 基准线不受影响（1 ATR 止损 + 2 ATR 目标仍然就是 2R）。

### Changed: `strategy/drill/smoke.mjs` 加了这两件事的断言

冒烟测试现在直接验证「只动止损时目标纹丝不动、R 等于 tgtAtr/stopAtr」，以及
「播放从 0 开始、两端都收得住」。这两条都是肉眼看不出坏掉的那种。

## v0.35.1 — 墙消失原因的后缀在默认分辨率下永远不会出现 (2026-10-15)

### Fixed: `_wall_fate` 的价位带门槛够不着

判据是「价位带半宽 > 1 分钱就放弃」。但热力图的价格窗口至少是中间价的
±1%，再切成 `N_PRICE = 100` 个格：

| 标的 | 最小窗口 | bin | half | |
|---|---|---|---|---|
| SOXL ~103 | $4.12 | $0.0412 | $0.0206 | 永不显示 |
| SOXL ~116 | $4.64 | $0.0464 | $0.0232 | 永不显示 |

要显示得把格数调到 206 以上。**这个功能发出去就没在它本来要服务的标的上
出现过。**

门槛改成 `_WALL_FATE_MAX_HALF = 0.03`（美股最小跳动的 3 倍）。原来的理由仍
然成立——格子本身聚合了带内所有档位，拿同一条带内的成交去配它是自洽的，宽
到四分之一美元才会开始把邻档的量算到这堵墙头上——只是「几个跳动」不等于
「一分钱」。

新增 `TestTheGateIsReachable`：按 `_rebuild_grid` 的 span/bin 算术推出默认
配置下的半宽，断言 45/103/116/130 四个价位都能出后缀。钉的是算术不是常数，
再把门槛收窄会在这里挂掉。

## v0.35.0 — 盘感训练题库成为仓库模块，热力图标签改按盘口距离排序 (2026-10-15)

### New: `strategy/drill_gen.py` + `strategy/drill/` — 决策习题，每天自动出

把原先散在 scratchpad 里的出题脚本做成了正经模块。图表停在某一根，你选进场
还是放过、止损止盈放多少，由之后的真实走势结算。**只算 R，不判对错**。

重新在本模块自己选出的事件上测了一遍（2026-05-19..10-12，SOXL，713 个事件／
101 个交易日，按交易日自助法）：**深回落 33.3%、浅回调 33.0%，区间重叠**。
之前记的"浅回调比深回落高 22 个百分点"不成立于这批事件——旧数字来自不同的
选点口径（两类各自计间隔、窗口 60/40），换成现在共用间隔、窗口 120/60 之后
差异消失。页面上引用那个结论的文案已经改掉。

真正分得开的是 delta_r：1 分钟窗口 ≥0 命中 44.8%、<0 只有 25.3%。

每道题带的，都是实盘上看得见的东西：

- **delta_r 的 1 / 5 / 15 分钟窗口**。都是截至决策那根的回看窗口，不含任何
  未收盘的 K。三个窗口不是一回事：10-13 11:35 那根 1 分钟是 −0.235、5 分钟
  只有 −0.032，下一根 1 分钟翻到 +0.461 而 5 分钟才 +0.099。
- **RSI(6)，1 分钟和 5 分钟**。5 分钟那条按 bar 末对齐后直接 ffill，不再多
  shift 一格——原先那样会给出一个晚 5–7 分钟的读数。
- **当时能画出来的筹码分布**，只用到决策那根为止的成交。
- **结构读数**：摆动点、趋势、回撤比例、支撑测试次数，各带符号权重。
- **决策前 30 分钟的挂单热力图**，从 `feeds/book_ladder.py` 的逐秒档位归档
  重建。只有开始归档之后的交易日才有。

### Changed: 决策点默认落在最低点之后一根

低点要等它收了才知道是低点，在低点当根下单不是任何人做得到的决定。现在默认
`confirm=1`，图走到低点之后一根，入场价是那一根的收盘，并在揭晓时写明等这一
根让掉了多少 ATR。两套题（`questions_c0` / `questions_c1`）各自生成、各自测
基准率，页面右上角可切换——**一个在低点当根测出来的命中率不描述晚一根做的
决策**，所以基准率改成随题库一起加载的 `rates_c{0,1}.js`，不再写死在页面里。

### Fixed: `pivots` 在平段上把每一根都当成摆动点

原来的判据是 `H[j] == max(window)`，一段高点完全相同的行情里每一根都满足，
于是"结构"是从噪声里读出来的。现在要求同时严格高于两侧 k 根。

### New: scheduler 每天 21:00 追加新题

`drill` 任务按 ET 日期调 `drill_gen --append`，两套 confirm 设定一前一后跑
（同开 kline 缓存，DuckDB 单写者，并发会互相阻塞）。超过 `keep` 时整天整天
地丢，不会把一天切一半。

### Measured: 确认那一根要付的代价

同一套口径，两个设定各测一遍（n≈710，101 个交易日）：

| | 低点当根 | 确认后一根 |
|---|---|---|
| 全样本到 +2ATR | 33.1% | 34.6% |
| delta_r 1m ≥0 / <0 | 44.8% / 25.3% | 41.5% / 28.4% |
| delta_r 5m ≥0 / <0 | 44.2% / 30.6% | 40.4% / 33.2% |
| delta_r 15m ≥0 / <0 | 39.9% / 28.3% | 35.6% / 34.1% |
| 全进 1:1 期望 R | −0.015 | −0.045 |
| 全进 2:1 期望 R | −0.007 | +0.039 |

**delta_r 扛过了确认，但变钝**：1 分钟的差距从 19.5 点掉到 13.1 点，15 分钟
的直接没了（1.5 点）。窗口越长越落后，在转折点上尤其明显。

**结构读数没扛过去。** 低点当根是 看涨 34.6 / 中性 36.7 / 看跌 29.4——中性
已经排在看涨前面；确认后一根是 37.5 / 30.9 / 34.1，三档完全没有次序。之前记
的"看涨−看跌 +12.6，区间不跨零"同样不成立于这批事件。页面现在会自己判断三
档有没有分开，没分开就直接写出来，并说明结构理由只当解释看、不当信号用。

### Changed: 题库和基准率改用 `.js`，双击就能打开

`fetch()` 在 `file://` 下被 CORS 挡住，原先要先起一个本地 http server。现在
生成的是 `questions_c{0,1}.js` / `rates_c{0,1}.js`，内容是一句
`window.DRILL_c1 = […];`，页面用 `<script>` 标签注入——`file://` 允许这个。
题库是生成数据，不进 git；`rates_c*.js` 只有 1 KB 且是测量结果，跟代码一起走。

### New: `strategy/bottom_holdout.py` — delta_r 的 append-only 留出集

每个交易日收盘后把当天符合底部口径的事件追加进去，**只报条数，不报结果**。
`HOLDOUT_START = 2026-10-13`，研究样本截止 10-12，避免把已经看过的数据算进来。
边填边看的留出集不是留出集，所以读它是几个月之后的一次刻意动作。

### Fixed: scheduler 的 cron 不认 `*/N`，档位归档 20 小时没跑

`_cron_field_match` 只处理 `*`、数字和 `a-b`，`5 */6 * * *` 每秒抛一次
ValueError，归档从来没有真正执行过。现在支持 `*/N`、`8-20/4`、`3,*/6`。
同时把"这一分钟已经处理过"的认领移到字段匹配之前——原先匹配失败会直接
return，认领不到，下一秒再来一次。

### Changed: 热力图的墙标签改按到盘口的距离排序

原先按亮度挑，远处的大墙会一直占着标签位，而盘口附近真正在动的档位反而没有。
现在先用**当前快照自身档位的 90 分位**做门槛（不能用 Min.Vol——那个滑块同时
过滤网格和冰山／挂单失衡，调高会直接把热力图抹掉），过了门槛的按 |price − mid|
排序取最近的若干挡。另加一条：某一档显著高于其他（TOP1 且 ≥3 倍）无条件上标签。
换挡用"在任者"滞后（`rank - 2`）而不是多给名额——多出来的名额永远会被更近的
挡占满，等于没加。空置超时从 30 秒降到 5 秒：30 秒跟不上盘口。

被标注的墙归零时，标签后面写明是**撤单**还是**被吃**：拿该价位在消失窗口里的
成交量和减少量比。Aggressor 关着、没有 tick、或者价位带太宽时不给结论。

## v0.34.0 - the exit scanned the entry bar, and the book starts being kept (2026-10-14)

### Fixed: `backtest/session_vp_engine.py` -- exits scanned the entry bar

`_find_exit` was called with `from_bar=entry_idx`, and it scans from that bar
inclusive. The fill is the entry bar's CLOSE, so that bar's low happened before
the position existed -- yet it was tested against the stop. **20% of trades were
declared losers on their own entry candle.**

It bit hardest on the setups worth having. A strong reclaim closes near POC,
which makes `sl_dist` small, which puts the same bar's low below the stop. The
better the entry looked, the more likely the engine killed it on arrival.

    single combo, average R      -0.1418  ->  +0.0629
    validation grid, median R    -0.1530  ->  +0.0090

`backtest/engine.py`'s own call is different and correct -- it passes the
current loop bar for a trade opened on an earlier one, so that bar really is
part of the holding period. The fix is caller-side only; `_find_exit` is
unchanged. Seven tests in `tests/backtest/test_session_vp_exit.py` pin the
boundary, including the case where the entry bar's low is below the stop.

**Algo version.** This changes backtest output for every parameter set, so it
needs an `svp_v*` tag -- and none has ever existed. `_algo_version()` falls back
to `svp_unknown`, which is what every session_vp result in the database is
stamped with, under the broken exit. The first tag, `svp_v1.0`, marks the first
version whose trades are trustworthy. **Nothing stamped `svp_unknown` is
comparable with anything after it; treat those runs as void rather than as a
baseline.**

### New: `feeds/book_ladder.py` -- the order book, level by level, kept

`db/order_book.db` is pruned by ROW COUNT -- about 535,000 snapshots, roughly
1.4 days at the current rate. `feeds/depth_bars.py` already archived the book
but only as aggregates (band totals, the touch, the largest level), and those
cannot answer the question that matters most about a level that vanishes: were
the shares BOUGHT or WITHDRAWN. On 2026-10-13 a 42,019-share level at 118.00
disappeared while only 15,501 shares printed there -- about 63% withdrawn, and
no aggregate column can show it.

So the ladder itself is now archived, one row per price level per second,
append-only like `depth_bars`. The whole visible book is kept rather than a band
around the midpoint: the visible book is only about 146 levels, so a 0.3% band
would save barely half the space while freezing a choice later work cannot
undo. About 10 MB a day, against 4.6 MB for the aggregates.

Rescued what `order_book.db` still held: 2026-10-12 from 13:00, all of 10-13,
and 10-14 so far -- 18.1 million rows in 13.9 MB. The 10-12 session lows were
already gone.

### New: `analysis/scheduler.py` -- the ladder archive runs every six hours

Wired like `tick_classify`, config in `config/schedule.json`. Every six hours
rather than once a night: a single daily run leaves no margin against a 1.4-day
window, and one missed run loses a day for good. Re-runs are cheap --
`append_day` skips seconds already archived, so a second pass over a finished
day parses no JSON at all and returns in three seconds.

### New: `analysis/trade_viewer_qt.py` -- sell-exhaustion marks (`Exh`)

Marks a burst of aggressive selling that then stops, inside an oversold minute.
Both gates were chosen by how OFTEN the mark should appear -- about six a
session over 30 SOXL sessions -- and never by what price did afterwards.

    RSI(6) < 20          admits 3.3% of regular-session minutes
    burst >= 10x         the session's own median five-second selling
    then <= 15% of it    within thirty seconds

Either gate alone marks the wrong things: RSI alone let a 677-share "burst" in a
quiet oversold minute score the same as the 31,499-share flush at 2026-10-13
11:35; burst size alone marked mid-range flushes with no relation to a low.

1m only. The burst and the collapse both happen inside one minute -- at 11:35
the selling went from 31,499 shares to 1,582 within thirty seconds -- so a
coarser bar shows one heavy candle and hides the thing being marked.

**The mark is a fact about flow, not a signal to buy.** Over 2,758 five-second
windows the same collapse had no relationship to the next fifteen seconds of
price: rho +0.02, quintiles non-monotone, every band spanning zero.

### Fixed: `analysis/trade_viewer_qt.py` -- the OffEx line ran past its data

`db/tick_mid.db` only reaches the previous close (the classifier cron runs at
20:30), so the off-exchange curve drew a flat line at -22K across the whole of
the current day. It now stops at the last classified bar and the hover reads
`off n/a` beyond it.

### Fixed: `backtest/run_session_vp.py` -- `--fast` without `--config`

`RunConfig` left `workers` at 0, which `ProcessPoolExecutor` rejects.

### Housekeeping

* `pyproject.toml`: `pyarrow` was missing although `feeds/delta_bars.py`
  already wrote parquet.
* `.gitignore`: `db/cache/` -- derived parquet rebuilt from `db/*.db`.
* `doc/ivb_playbook.md`, `doc/level_touch_orderflow.md`: the execution
  checklist, and four rounds of null order-flow results with the thresholds
  that produced them.
* `config/backtest/session_vp_{systematic,warmup}_{train,test}.json`:
  hand-written grids (generated ones stay out of git).

## v0.33.0 - shelves that survive a change of bin count, and a cache that admits what it is missing (2026-10-14)

### Rewritten: `strategy/session_vp/profile.py` -- `find_nodes`

The old version read peaks off a histogram binned into the session's range, so
the bin count decided the answer: SOXL 2026-10-12 reported one shelf at 30 bins
and two at 100, and the main shelf's share of volume slid from 36% to 18% across
that range. Nothing about the session changed; an arbitrary parameter did.

Three faults, found by drawing the profile rather than by reasoning about it:

* **Bin width tracked the day's range.** A quiet session and a wild one were cut
  into bins several times apart, so no peak rule could behave the same way on
  both. Binning is now anchored to price (`bins_for_price`) and the smoothing is
  a Gaussian whose width is stated as a share of price. The bin count drops out:
  100 through 800 bins agree to within three cents, which is a test.

* **`min_peak_frac` measured peaks against the tallest one.** A shelf had to
  reach 35% of the session's busiest price to count, so a small, cleanly
  separated shelf never did. This is the same mistake as normalising the
  liquidity heatmap against its global maximum, which blacked out thin levels.
  Prominence replaces it -- how far the profile falls before it climbs again,
  which is local and is the question actually being asked.

* **Edges ran to half height without stopping at the valley.** A tall peak's
  skirt ran through the dip and up into its neighbour; the spans then overlapped
  and merged, so *lowering* the prominence threshold returned one shelf spanning
  $4 instead of several. Edges now stop at half height or the valley, whichever
  comes first, and shelves cannot overlap by construction.

`find_nodes` returns `Node(lo, hi, peak, share)` -- `peak` being the shelf's own
POC, which the old 3-tuple had no room for. Prominence 0.25 was set by eye
against two sessions, 2026-10-12 (one shelf with a shoulder above it) and
2026-10-07 (three), and both are reproduced.

The 60.2%-against-27.3% result for "did the entry land inside a node" in
`doc/session_performance.md` was computed with the old definition and needs
rerunning; the note there says so.

### Fixed: `feeds/fetcher.py`, `feeds/kline_store.py` -- cache coverage

`_cache_covers` compared the requested range against the first and last bar in
the cache. A cache with holes in the middle passed, `load()` returned short, and
nothing ever repaired it: once the endpoints are wide, every later request
matches. The seven-day boundary tolerance, meant for weekends, is longer than a
trading week, which is how a cache ending 2026-10-07 came to "cover" a request
running through 2026-10-12.

Six weekdays had gone missing this way between May and October 2026 --
2026-09-11, 09-29, 09-30, 10-01, 10-08 and 10-09 -- out of 106. They are
refetched and the window is now complete.

Coverage is recorded per day in a new `kline_coverage` table when a fetch
completes, which also settles holidays without a calendar: a day inside a span
that was fetched and holds no bars is a day the market was shut. An existing
cache seeds itself from the days that hold bars, so its holes stay visible and
repair themselves on the next request, and `force_refresh=True` clears coverage
for the range so a fetch that came back empty for the wrong reason can be
retried.

Sundays are checked as well as weekdays -- the week opens at 20:00 on Sunday and
those bars carry its date. Days from today onward are never required, and today
counts as present once it holds a bar, so repeated intraday calls stay off the
API without a partial session being frozen into the table.

### Fixed: `feeds/kline_store.py` -- a day fetched mid-session was frozen

`missing_days()` carefully refuses to call a running session complete.
`mark_covered()` walked straight past that and recorded every day in the fetched
range, today included. A fetch at 12:02 on 2026-10-13 stored 152 of the
session's 390 bars and marked the day covered, so every later call trusted the
cache and the afternoon never arrived. The day was invisible to anything that
required a full session -- which is how it was found: an RSI study reported no
oversold minutes at all on a day that had plenty.

`seed_coverage()` had the same hole and now takes the same guard. One day was
affected across 435 covered weekdays; its coverage was cleared and refetched.

A remaining limit is recorded in the tests rather than hidden: seeding knows
only whether a day holds bars, so it cannot tell a partial day from a whole
one. That is tolerable because seeding is a one-time migration that no-ops once
anything is covered -- which is why this truncation came from `mark_covered`.

## v0.32.0 - journal: September, an HTML report, and stops the account verifies (2026-10-12)

### New: `strategy/journal/report.py` -- one page, every setting

`output/report.html`, rebuilt by `build.py`. Each win rate is a dot with its
95% Wilson interval against the book's own rate, so a bucket that says nothing
looks like it says nothing -- which is most of them on two months of data.
Buckets under 20 trades are greyed. Three sections, because the sources answer
different questions: the account (unbiased), the journal (a selected sample),
and the screenshots (what was planned).

Two charts needed a form the tables could not give: a histogram of realised R,
where the shape is the finding -- a wall at -1R and a long thin tail -- and a
scatter of planned against realised, which shows the losers sitting on a flat
line at -1R whatever was planned.

### New: `strategy/journal/levels.py` -- were the entries where the notes say?

Rebuilds the volume profile as it stood at the fill and measures how far the
entry was from the level the write-up names. IVB anchors at the cash open, so a
regular-session trade is scored against the profile developing from 09:30 up to
the fill; outside it, the last completed cash session is carried forward.
A `side` column says above or below, because distance alone misreads a
breakout. Of 20 scorable trades the label matches the nearest level on 11.

### Fix: the statement caught two bugs nothing internal would have

**Slide numbers are per-deck.** Keying screenshots on the slide alone handed
October's trades September's designs -- a 51.30 SOXS stop on a 149.45 SOXL
entry. Found by checking stopped-out trades against their stop: the exit of a
stopped-out trade should land on the stop. Now keyed on (day, slide).

**Realised R used the first fill, not the weighted entry.** A buy filling at two
prices in the same second becomes one position; taking the first print put the
entry 9 cents below the average, shrank the denominator to a third of the real
stop distance and turned a 16R trade into a 56R one. Both ends now derive from
the position's own notional and P&L, which makes `R x risk = P&L` true by
construction -- it now holds on all 64 rows to within rounding.

With both fixed, 23 of 26 stopped-out trades exit within 0.1% of the recorded
stop, and the absurd 0.02-0.05% stop widths disappear: they were the
contamination, not the data. Stop widths run 0.10% to 1.54%, median 0.56%.

### Fix: R was being summed

`total R` and `mean R` are meaningless across trades whose dollar risk differs
23-fold -- an unweighted mean hands the loudest vote to the smallest bet. One
trade risking $13 owned the whole average. Replaced with the median and the
risk-weighted figure, `sum(R x risk) / sum(risk)`, which reduces to
`sum(P&L) / sum(risk)`: what one dollar of risk returned. It is +0.22R, against
the +1.12R the unweighted mean reported.

### Data: September transcribed, 197 of 197

Every September screenshot read: timeframe, planned R/R, stop, target, capture
time. Six carry no recoverable design -- three because the deck reuses an
earlier slide's image, two hand-cropped past the labels, one with three R/R
tools drawn at once after the target was raised.

Also: `Setup` split from `Context`. 夹角 is the KD bands pinching shut, a
condition on an indicator, not a strategy -- the trades taken there were
ordinary IVB entries at POC, and ranking it beside "3 touch" compared two
different axes. Direction calls (抄底, 抓反弹) moved to `Context` too. And 30
slides carry a hand-written index that drifts from deck order; deck order wins
and `output/journal_renumber.csv` lists the corrections.

## v0.31.0 — trade ledger: journal reconciled against the account (2026-10-11)

### New: `strategy/journal/`

Three records of the same trades, reconciled into one table: the daily
PowerPoint journal (42 trades), the moomoo trade confirmations (108 fills ->
49 positions), and the R/R designs read off the screenshots pasted in the deck.

```bash
uv run strategy/journal/build.py        # -> output/ledger.csv
```

Four things made this more than a join:

**The statement date is a trading day.** Every confirmation puts 20:00-04:00 ET
in the overnight session, the same boundary the journal uses -- but a position
opened before 20:00 and closed after it is split across two files. Inventory is
chained across the whole run; two positions in the current data would otherwise
be lost.

**Short exposure is long SOXS, never short SOXL.** Naive FIFO invents short
positions out of the opening sells that close carried-in inventory, and that
inversion flipped every derived statistic -- payoff ratio read 3.22 instead of
0.29 on 10/08. The share counts settle it: starting SOXL at the carried-in
quantity keeps every position non-negative and ends flat.

**Trades with a negligible result are not logged.** `SCRATCH_USD = 2.0`
separates them; the gap is clean, with scratches at 0.03-0.04% of notional and
the next real trade at 0.13%. They are carried in flagged rather than dropped.

**The trade index is not chronological** -- the day session is grouped by
instrument. A match is asserted only when count, win/loss sequence and
instrument sequence all agree, and written out as `NEEDS REVIEW` otherwise.
Four of six days match outright; the two that do not are both explained in the
README.

What the 24 fully reconciled trades show: execution is near exact (winners take
0.99 of plan, losers sit at -1.01R), and the binding constraints are the size
of the plan (median R/R 1.20 against a 0.81 break-even) and the size of the
risk unit (0.046% of equity where 0.5-2% is normal).

Nothing under `data/` or `output/` is tracked: the confirmations carry an
account number and home address, and this repository has a remote.

## v0.30.5 — the off-exchange classifier never ran (2026-10-09)

### Fix: a key the tick store does not return (`scripts/classify_ticks.py`)

Reported as the viewer's OffEx line being invisible. It was invisible because
there was nothing to draw: `db/tick_mid.db` stopped at 2026-10-07.

`classify_day` filtered on `t["feed_dir"]`, and `query_ticks` returns
`direction`. The key was wrong in the commit that introduced the script
(`a1e5727`) -- the rows that made it into the database came from a pre-commit
version of the file, so the committed one had never worked. The scheduler fired
it on time both nights, it died about two minutes in, and the traceback went to
`logs/analysis/scheduler.log`:

```
2026-10-07 20:30:00  [classify] US.SOXL (3d) ...
2026-10-07 20:32:17  [classify] KeyError: 'feed_dir'
2026-10-08 20:30:00  [classify] US.SOXL (3d) ...
2026-10-08 20:32:22  [classify] KeyError: 'feed_dir'
```

Backfilled 10-08 and 10-09: 424,915 and 137,173 prints signed, 94.9% and 89.4%
of each day's NEUTRAL volume. The viewer now has off-exchange flow for every
day order_book.db still covers.

### Fix: a crashed job read like a finished one (`analysis/scheduler.py`)

`_run_classify` logged the last three lines of the subprocess whatever its exit
code, so the tail of a traceback arrived looking like the tail of a results
table. It now checks the return code and says `FAILED (exit N) -- db/tick_mid.db
was not updated`, with eight lines of context instead of three.

### Tests: the script had none (`tests/scripts/test_classify_ticks.py`)

Nine tests driving `classify_day` against a real `ticks.db` and
`order_book.db` -- signing above and below the mid, leaving tagged prints
alone, skipping a stale or crossed book, and reusing the stored timestamp
string so the viewer finds the row again. Seven of them fail on the old key.
`tests/scripts/` had no `__init__.py`, which put the test's own directory on
`sys.path` instead of the repo root and turned `import scripts.classify_ticks`
into a silent skip.

## v0.30.4 — a wall label stops outliving its wall (2026-10-08)

### Fix: consumed levels kept their labels for minutes (`analysis/liq_hm_window.py`)

Reported from a live screenshot: a teal `B 156.82±0.02  0 / 2,303` sitting over
what had since become a solid red ask band, which reads as the label being in
the wrong place.

Ranking on mean rendered brightness has no notion of *now*. A level consumed
early in the view keeps its slot until its lit columns scroll off the left
edge, so the upper bound on a dead label was the whole visible window and the
measured worst case was **5/6** of it -- 603s of a 720s window. Over a 3-hour
replay, 35.6% of bid labels and 16.4% of ask labels were reading zero at the
moment they were drawn.

A candidate is now dropped if it has been completely empty for the whole grace
period, `max(30s, 5% of the visible span)` -- proportional so a day-long replay
still labels its history, with a floor so the live 4-minute window does not cut
to nothing. Driving the real draw across the same replay: labels reading zero
fall to **10.0%**, the longest-empty label goes from 603s to 36s, and nothing
exceeds the allowance.

This costs no labels. The freed slot goes to the next candidate essentially
every time -- 6.0 labels per position before and after, with the count over a
full pass moving 10,068 to 10,031. `current / peak` is unchanged, so a wall
eaten seconds ago still shows its `0 / peak`; only the stale ones go.

## v0.30.3 — wall labels mark the bands you can see (2026-10-07)

### Fix: ranking by peak size picked out flashes (`analysis/liq_hm_window.py`)

Reported as the labels not lining up with the bands. They were at their stated
prices -- the bug was which rows got labelled.

Walls ranked each price row by the largest size it ever reached, with a comment
claiming that stopped a one-snapshot flash outranking a standing wall. Peak
does the opposite: a flash is exactly a large momentary size. Measured live, a
single-column spike at $161.38 peaked at 1,578 and took third place with its
row averaging **0.04** brightness -- invisible -- while the solid band at
$160.26 averaged 0.16 and ranked fifth. The brightness gate did not catch it
either, because that also used the peak.

Rows are now ranked by **average** rendered brightness, taken from the same
`log -> percentile -> gamma` array the image is drawn from. The average is
literally how much of a band is painted, so it ranks what the eye picks out,
and Gamma still thins the labels with the picture since the average is taken
after the gamma curve. The floor moves from 0.5 to 0.05 to suit the new scale.

The size shown is still current / peak; only the choice of row changed.

## v0.30.2 — record the ticker type the feed was already sending (2026-10-07)

### Fix: the collector discarded moomoo's own trade-type field (`analysis/tick_collector.py`, `feeds/tick_store.py`)

The TICKER push carries a `type` alongside price, volume and direction, and the
collector had been dropping it. Its 32 values include `OTC_SOLD`,
`DERIVATIVELY_PRICED`, `AVERAGE_PRICE`, `BULK` and `CROSS_MARKET` -- the
standard conditions for a trade reported away from an exchange -- as well as
`AUTO_MATCH` for one that was not.

That is exactly what the off-exchange work spent a day inferring from sub-penny
prices, and the inference looks shakier next to it: in a 1000-trade sample
`AUTO_MATCH` carried sub-penny prices on 20.9% of trades against 7.2% for
`ODD_LOT`, the opposite way round from what the inference assumed. The sample
is small and from the closing minute, so it does not overturn appendix A's
conclusion, but it does retire the method.

`ttype` is stored from now on. Rows written before today have NULL and cannot
be filled -- the field was never kept. The column is added to the existing file
by `ALTER TABLE`, which is metadata-only, and failure to add it is survivable:
a reader that cannot take the write lock simply sees no column until the
collector next restarts.

doc/ORDER_FLOW_GUIDE.md gains appendix A.8 with the correction.

## v0.30.1 — the scheduler keeps the off-exchange sides current (2026-10-07)

### Feat: a nightly classify job (`analysis/scheduler.py`, `config/schedule.json`)

`scripts/classify_ticks.py` had to be run by hand, and it cannot be run late:
order_book.db retains a few days while ticks.db holds months, so a trading day
has to be classified while its book still exists. The scheduler now runs it on
its own cron -- `30 20 * * 1-5` by default, half an hour after the after-hours
session closes, for every configured target.

It reuses the cron matcher the S3 backup already had, so the field syntax is
the same. A run in progress is not started again; a day that is slow is slow
for every target.

## v0.30.0 — off-exchange flow as its own line (2026-10-07)

### Feat: `OffEx` draws off-exchange flow beside CVD (`analysis/trade_viewer_qt.py`, `feeds/tick_mid_store.py`, `scripts/classify_ticks.py`)

The feed leaves 57.5% of SOXL's volume NEUTRAL, and that volume is
off-exchange rather than noise: 43.9% of those prints carry sub-penny prices,
which only wholesaler price improvement produces. `scripts/classify_ticks.py`
signs them against the prevailing midpoint and stores the result in
`db/tick_mid.db`; the viewer draws the accumulation as a dashed purple line in
the CVD subplot.

**Beside CVD, not inside it.** Folding the two together was built first and
then measured: delta tracked price *worse*, +0.276 to +0.225 against the
minute's return. It also cancels the one thing this flow is good for -- on
2026-10-07 the price rose 3.5% while exchange flow accumulated +198K and
off-exchange flow -243K, a disagreement a merged line would have hidden.

**What it is and is not.** The side is real: scored against the feed's own
tags, the midpoint rule is 75.6% correct with a book under 0.2s old. But it is
not a direction signal -- its one-minute autocorrelation is -0.105 against
+0.209 for exchange flow, so nobody is working it, and off-exchange buying
leads the next minute's return at **-0.177**. Uninformed flow, which is what
makes a divergence with the exchange side worth looking at.

### Correction: the earlier case for merging was circular

An earlier measurement put the combined correlation at +0.320 against +0.276
for the feed's tags. That used midpoints of unlimited staleness. Against a
stale midpoint, "price above the mid" largely restates "price has risen since",
so correlating it with the return is close to tautological. Tightening the
limit shows it plainly:

| book staleness | neutral alone | combined |
|---|---|---|
| 0.2s | +0.056 | +0.225 |
| 1s | +0.149 | +0.255 |
| 5s | +0.196 | +0.284 |
| unlimited | +0.253 | +0.320 |

A better midpoint should classify better, not worse. It reads the other way
because the number was measuring the price move.

### Notes

`db/tick_mid.db` is separate from ticks.db on purpose: the tick collector holds
that file's write lock for the whole session -- 82 attempts over 40 seconds
with a 30s timeout, all refused -- and derived data that can be rebuilt has no
business contending for it.

Coverage is bounded by order_book.db's retention, a few days, while ticks.db
holds months. Older history has no line.

## v0.29.3 — the profile hover price was clipped (2026-10-07)

### Fix: the price label ran off the panel's left edge (`analysis/trade_viewer_qt.py`)

`166.74` rendered as `6.74`. `InfLineLabel` picks its anchors automatically and
for a horizontal line uses `[(0.5, 0), (0.5, 1)]` -- x centred on the position.
Placed near the panel's left edge, half the box sat outside and was clipped.

The label now anchors at x=0 so it grows inward from the position, with the y
pair left as pyqtgraph has it so its above/below flip still works.

## v0.29.2 — CVD fill stops washing out the panel (2026-10-07)

### Fix: zooming into CVD filled the whole subplot (`analysis/trade_viewer_qt.py`)

CVD's fill runs from the curve down to y=0, which reads as buy/sell bias at a
glance -- but only while 0 is on screen. A session's CVD drifts hundreds of
thousands of shares from zero, so any zoom into the recent shape leaves 0 far
below the window and the fill washes the panel one solid colour, hiding the
line it was meant to decorate.

The fill now hides itself when 0 leaves the y-range and returns when it comes
back. The curve is never hidden, so zooming in gives the shape instead of a
block.

A `numpy.bool_` nearly buried this: `ylo <= 0 <= yhi` yields one once anything
has set the range from numpy data, and PyQt6's `setVisible` rejects it. The
TypeError is raised inside a signal handler, where Qt prints it to stderr and
carries on, so the fill simply froze at whatever it last was -- invisible in a
GUI, and only found because the check drove the range with a numpy value.

### Change: session profile bins default to 120

Was 60. The range (20-300) is unchanged.

## v0.29.1 — profile panels track their own cursor (2026-10-07)

### Feat: hovering a profile panel drives its price line (`analysis/trade_viewer_qt.py`)

Both profile panels mirrored the main chart's crosshair, which is useless the
moment the cursor is over the panel: the line freezes wherever the chart last
left it while you read the histogram, and there is no way to tell what price a
bar sits at.

Each panel now takes over its own line while the cursor is inside it. They are
separate PlotWidgets with separate scenes, so the chart's handler is not firing
then and the two decouple on their own -- hovering a panel leaves the chart's
crosshair and the other panel exactly where they were.

Y only. The panels' X is volume, and moving the chart's vertical line from here
would scrub the chart while the user is reading a profile.

The price rides on the line as an `InfiniteLine` label rather than a separate
item: both panels `clear()` on every rebuild and re-add the line afterwards, in
seven places between them, and a second item would have to be re-added at each.

### Fix: the price label showed the previous value on first hover

`InfLineLabel.valueChanged` returns early while the label is hidden, so
positioning a hidden line and then showing it renders whatever it said before
-- `0.00` on the first hover of a session. Both call sites now make the line
visible before positioning it.

## v0.29.0 — DCVD, the CVD slope normalised to [-1, +1] (2026-10-06)

### Feat: a bounded order-flow oscillator (`analysis/trade_viewer_qt.py`)

CVD's slope says how hard flow is pushing, but its units are shares, so the
same reading means different things on a quiet day and a busy one. DCVD divides
that slope by the largest slope the same bars could have produced -- every
classified trade on one side:

    DCVD = sum(buy - sell) / sum(buy + sell)   over the last DCVD_LOOKBACK bars

Bounded by construction rather than by a fitted scale, so 0.4 reads the same in
any regime. A new subplot (indicator `DCVD`), green above zero, red below,
y-axis pinned to the bounds and mouse-zoom disabled on it -- auto-ranging would
undo the normalisation it exists for.

**Two choices the data settled, both measured on SOXL 1m over three days:**

*NEUTRAL is excluded from both halves,* matching the CVD delta. It is 57.5% of
the tape; in the denominator it damps the median bar to 0.08 and the range past
±0.5 goes unused. Excluded, the median is 0.19. The trade-off is that DCVD
describes flow that could be classified, not all of it.

*Lookback defaults to 10 bars.* At 1 bar, 14.7% of bars pin past |0.9| -- a
single minute's classified flow is often entirely one-sided, so the indicator
lives on its rails. At 10 bars that is 0.4%:

| lookback | median | p99 | past 0.9 |
|---|---|---|---|
| 1 | 0.477 | 1.000 | 14.7% |
| 5 | 0.241 | 0.892 | 0.9% |
| 10 | 0.190 | 0.768 | 0.4% |
| 30 | 0.143 | 0.744 | 0.0% |

Live over 4,161 bars it ranges -0.944 to +0.920 with 0.41% past |0.9|.

Bars with no tick coverage add to neither sum, so the line holds through a gap
instead of reading as balanced flow.

**Not a signal on its own:** correlation with the next bar's return is +0.011,
i.e. none. It measures what flow has done, not what price will do.

## v0.28.0 — walls show what is left of them (2026-10-06)

### Feat: wall labels print current size against the peak (`analysis/liq_hm_window.py`)

The label showed the largest size a level reached anywhere in the visible
window, which is the right basis for *ranking* -- a one-snapshot flash must not
outrank a standing wall -- but the wrong number to *read*. A wall eaten to
nothing kept both its rank and its old size until the column it peaked in
scrolled off, up to the whole History window.

A level still holding 90% of its peak prints one number as before. Below that
it prints `now / peak`:

```
B 164.80  222 / 2,243      most of it gone
A 164.70    0 / 1,531      fully consumed
A 165.20  1,726 / 2,425    still largely there
```

A wall trading far below its peak is itself worth seeing -- that is the wall
being consumed, which the single number hid.

Note the ratio depends on the window: live at History=240 compares against the
last 4 minutes, while a 30-minute replay compares one instant against half an
hour, so almost everything reads as eaten.

### Change: Walls, Imbalance and Aggressor default on

Three overlays that are wanted most of the time now start checked. Iceberg and
Spoof stay off -- they are for looking into something specific, not for
watching.

## v0.27.3 — wall labels move right and print white (2026-10-06)

### Fix: labels sat on the left in the band's own colour (`analysis/liq_hm_window.py`)

Teal text on a teal band and red on a red one is the same hue as the thing
being labelled, which is exactly where it is hardest to read. Labels now print
white with the side's colour on the box border, so the side still reads without
the text fighting the heatmap underneath. They also move to the right edge,
right-aligned, clear of the bid/ask quote tags already on the left.

Their x is a view coordinate, so it went stale on any zoom or pan. Live mode
re-renders every second and hid that; a replay is static and would have
stranded them off-screen. A `sigRangeChanged` hook now re-seats them -- moving
only the x, never re-running detection. It is the first range hook in this
window; the quote tags have the same latent issue and are left alone for now
since nothing static draws them.

## v0.27.2 — option walls default to 4 per side (2026-10-06)

### Change: `Walls` starts at 4 instead of 1 (`analysis/trade_viewer_qt.py`)

One wall per side shows only where GEX peaks, which says nothing about whether
that peak stands alone or sits in a cluster. Four per side reads as structure.
The control's range is unchanged, so 1 still gives the original single-wall
view.

## v0.27.1 — Walls labels follow the Gamma control (2026-10-06)

### Fix: labels ranked on raw size, independent of what rendered (`analysis/liq_hm_window.py`)

v0.27.0 picked walls by size alone, so the labels and the picture could
disagree: a level the current Gamma had faded to black still got a label, and
raising Gamma thinned the bands without thinning the labels.

A candidate now also has to render at `_WALL_MIN_BRIGHT` (0.5, the amber band
on the colour ramp's 0.25/0.5/0.75 scale), computed through the same
`log1p -> percentile -> gamma` pipeline as the image by calling the renderer's
own `_percentile_norm`, over whichever grid the active mode draws -- combined,
or one side. Measured on live book data, SOXL at 1800s:

| Gamma | combined | bid/ask |
|---|---|---|
| 0.5 - 2.0 | 10 labels | 10 |
| 3.0 | 4 | 6 |
| 5.0 | 1 | 6 |
| 8.0 | 1 | 3 |

Turning Gamma up now culls the labels along with the bands, leaving the one
wall that is actually there.

The normalisation reference spans the whole painted grid rather than the zoomed
slice, so panning does not relabel; ranking still uses the visible columns.

## v0.27.0 — label the thick walls with price and size (2026-10-06)

### Feat: a Walls overlay on the heatmap (`analysis/liq_hm_window.py`)

The heatmap shows where size sits but not what price that is -- reading a
bright band off a 100-bin axis is guesswork. A new **Walls** checkbox labels
the thickest resting levels outright: `B 164.00  21,852`, teal for bids, red
for asks, N per side (default 3).

Ranked on the largest size a price bin reached anywhere in the **visible
window**, not in the newest column. The bands that read as walls are the ones
that persisted, and a level that flashed for one snapshot should not outrank a
standing one. Adjacent bins are merged so a wall spanning two bins is labelled
once, at its heavier half.

The price is the bin's centre, since the grid knows nothing finer. That is
sub-penny while the band is narrow, but a day-long replay spreads ~$25 over 100
bins and a bare `164.00` would then mean anywhere in a quarter-dollar -- so
once half a bin exceeds a cent the label says so: `164.00±0.13`.

Verified against live book data: every label's price, side and size match the
grid peak at that bin, and the labelled levels are the actual top-N.

## v0.26.1 — collapse long expiry lists (2026-10-04)

### Fix: five daily expiries overflowed the stats column and filled the title (`strategy/option/gex.py`)

QQQ and SPY both list five expiries inside a week. Spelled out that is 68
characters, which ran out of the quarter-width "Key Strikes" column and printed
over the ITM Call stats next to it, and filled the title bar edge to edge with
no room for a sixth.

`_expiry_label` lists a few and collapses a longer run to its range plus a
count -- `2026-10-05 → 2026-10-09  (5)`. The panel collapses from three, the
title from four, so SOXL's three-expiry chart still spells them out where it
fits. Not wrapped to a second line: the hedging verdict row sits directly
below and would have been the next collision.

## v0.26.0 — GEX chart says whether the walls matter (2026-10-04)

### Feat: dealer hedging intensity against actual volume (`strategy/option/gex.py`)

GEX is an absolute number: it says how much gamma dealers carry, not whether
that is large against how much the stock trades. The same GEX is decisive on a
thin name and invisible on a liquid one, and nothing in the chart distinguished
the two.

A new full-width line converts GEX to **shares dealers must trade per 1% move**
(GEX is gamma x OI x 100 x spot, the delta change for a move of one whole spot,
so a percent of it is the per-1% figure) and divides by 20-day average volume,
with a verdict: negligible < 0.5% < minor < 2% < material < 5% < dominant.

On SOXL today the strongest strike needs 9.4K shares per 1% move, **0.02% of
average volume** -- negligible. All strikes combined reach 0.18%. Against 61M
shares a day the walls cannot pin anything, which is worth knowing before
trading off them. The same measure on a thinner name is where it earns its
place.

Also checked a second way, repricing gamma with Black-Scholes at spot = strike
to capture the rise as price approaches a wall: $165 goes from 15.3K to 16.9K
shares, still 0.03%.

The verdict line spans the full width under the stats panel. A first attempt
put it in a quarter-width column, where it printed over the next column's
stats -- the same class of collision v0.25.1 fixed.

## v0.25.1 — GEX chart labels stop overlapping (2026-10-04)

### Fix: three collisions in the option GEX chart (`strategy/option/gex.py`)

- **Spot against the Call Wall.** Both labels were pinned to the same y, so a
  spot of 163.71 under a 165 call wall printed the price through the wall's
  box. Top-of-chart labels now take the highest row still clear of every label
  already placed, "clear" being more than 7% of the plotted strike range away.
- **"Strike Price" clipped.** The axes bottom sat at 0.30 of figure height with
  the separator at 0.285, leaving the tick labels and the axis title nowhere to
  go. The figure is taller and the axes start higher.
- **The footnote printed over the stats.** It lived inside the stats panel on
  the same band as the "% 20d Avg Vol" row. It now has its own strip on the
  figure below the panel.

## v0.25.0 — the live heatmap fills its whole window on open (2026-09-30)

### Feat: pre-fill the rolling buffer from the database (`analysis/liq_hm_window.py`)

Leaving a replay dropped back to a near-blank panel that took `Max cols`
seconds to rebuild -- four minutes at the defaults -- losing whatever happened
in between. The pre-fill asked for the last **5 snapshots**, under a second of
chart at the feed's ~6/s.

`_WindowPrefillWorker` now fetches one snapshot per Col(s) bucket for the whole
visible window, reusing the `bucketed_snapshots` query the replay is built on.
Returning from any replay range repopulates all 240 columns -- a full four
minutes of chart -- in **0.3-0.4s**, and a cold open fills the same way instead
of starting empty. 240 columns measured 25ms at the database, 1440 columns
138ms, so the cost is in the thread hand-off rather than the query.

The band is now derived once from the newest snapshot rather than re-derived
per column. `_maybe_init_price_range` wipes the grid when it decides to
rebuild, so calling it 240 times mid-fill would have thrown away most of what
had just been painted -- harmless at 5 snapshots, not at 240.

`_BulkSnapshotWorker` and `_query_n_snapshots` are removed; nothing else used
them.

## v0.24.2 — load as many days of ticks as CVD accumulates over (2026-09-29)

### Fix: CVD was flat at zero before the current trading day (`analysis/trade_viewer_qt.py`)

v0.24.0 gave CVD a 2D/3D/1W window but left the tick loader at one day.
`load_local_ticks` spans the prior 20:00 through 23:59, so every bar older than
the current trading day had no bucket, contributed a delta of 0, and the curve
sat flat at zero until 20:00. Reported after switching to 2D/3D.

`load_tick_days` now loads as many days as the Range spans. Two things had to
be right, and the first attempt at each was wrong:

- **Caching.** Past days never change, and re-reading five of them measured
  13.3s against 0.2-2.8s for one -- far too slow on a fetch that runs on a 1s
  timer. Days are cached by (code, tf, date); the newest is always re-read
  since it is still growing, and empty days are not cached at all rather than
  spending a slot of a bounded cache on nothing. Warm, a 5-day load is 0.2s.
- **Counting trading days, not calendar days.** Stepping back three calendar
  days over a weekend reaches Sunday, leaving the oldest session empty. Then
  counting *non-empty* calendar days was still wrong: Sunday's file holds the
  20:00 buckets that open Monday's trading day, so it retired a slot without
  adding a session. The quota is now the number of distinct trading days the
  loaded buckets cover.

Changing Range also refetches rather than just redrawing -- the extra days'
ticks have to be on hand before the curve means anything.

Verified against live data: at 1D/2D/3D/1W every trading day in the block now
carries a real curve, where 3D previously left its oldest session at zero.

## v0.24.1 — the rest of the ways a replay could be wiped (2026-09-28)

### Fix: a symbol switch during a replay stranded the window (`analysis/liq_hm_window.py`)

`set_code` cleared the grid without clearing `_hist_secs`, so the window still
believed it was replaying. Every later `set_live()` then stood down -- the
guard added in v0.24.0 -- and the feed never came back. Worse than the bug that
guard was added for, and only reachable by changing symbol while replaying. It
now leaves replay mode and puts the combo back to Live.

`_on_push` stands down during a replay too. `_stop_push()` should mean nothing
arrives, but a push that slipped through would rebuild the grid against the
replay's much wider band, which is exactly the original failure.

### The check now enumerates the ranges instead of listing them

The v0.24.0 verification covered 30m/2h/6h/1d and silently skipped **All** --
a hand-written list that did not match `HIST_RANGES`. It now derives the cases
from `HIST_RANGES`, so a range added later is covered without anyone
remembering to. All five ranges pass four scenarios: the main viewer's
per-second `set_code`/`set_live`, a symbol switch, returning to Live, and
toolbar changes reloading rather than resetting.

## v0.24.0 — CVD anchors on the Range control (2026-09-28)

### Fix: a replay was wiped a second after loading (`analysis/liq_hm_window.py`)

Reported: the 1D replay flashed up and reverted to live, while 30m was fine.
The main viewer calls `set_live(True)` on the heatmap every refresh cycle --
once a second at the current floor -- which re-armed the feed underneath the
replay. The first live push carries a near-touch band a few dollars wide;
`_maybe_init_price_range` compared it against the replay's band (a day is
~$25), fired the `too_wide` rebuild, and zeroed the grid. 30m survived only
because its band is $1.75, close enough to live not to trip the check.

`set_live` and `_on_bulk_ready` now both return early while a replay is up. The
second one matters for short ranges: a pre-fill worker still in flight would
restart the timer after `_load_history` had stopped it.

### Feat: CVD accumulates over the Range window (`analysis/trade_viewer_qt.py`)

CVD reset at every trading-day boundary. It now resets per *block* of trading
days, where the block size comes from the same Range control that scopes the
session volume profile -- 1D (default, unchanged behaviour), 2D, 3D or 1W.

Blocks are counted back from the newest trading day, so the most recent block
always holds a full N days and its boundary does not move when the lookback
changes. That also puts the reset on the same bar the profile's window starts,
which is the point: a level read off the profile and the CVD under it now
describe the same stretch of tape.

`RANGE_DAYS` is now one map both read, and the trading-day rule the two share
is one function (`_trading_day_of_bucket`) instead of the expression CVD had
repeated.

## v0.23.1 — aggressor bubbles come back in replay (2026-09-28)

### Feat: the replay rebuilds aggressor bubbles (`analysis/liq_hm_window.py`)

v0.23.0 turned every order-flow overlay off while replaying. That was one
blanket rule for two different things. Iceberg, spoof and imbalance read
`_raw_snaps` and look for a level refreshing between consecutive books --
consecutive in a replay are a bucket apart, so the signal genuinely is not
there. Aggressor bubbles are built from ticks, which the bucketing never
touched, and `detect_aggressor_bubbles` assigns each tick to a column by
bisecting `col_ts`, so uneven bucket-wide columns are fine.

The replay now loads ticks for its whole range when Aggressor is checked --
644k ticks for a day, 1.2s -- and draws the bubbles across it: 1,949 of them
over a 6h replay, verified against the scatter item's own point count. With
the checkbox off no ticks are fetched at all, so the cost is opt-in. MinΔ is
per column, so a wide bucket needs a higher threshold; the status line says so.

### Fix: an empty `_raw_snaps` silently dropped the bubbles too

`_redraw_orderflow_markers` bailed out on `not self._raw_snaps` before reaching
the aggressor block at the bottom, so the replay detected bubbles and drew none
of them. The guard now gates only the three book-based detections. Caught by
counting drawn markers rather than detected bubbles -- the detection was right
all along.

## v0.23.0 — heatmap replays history from the database (2026-09-28)

### Feat: a Replay control redraws the heatmap from stored snapshots (`analysis/liq_hm_window.py`, `feeds/order_book_store.py`)

The heatmap kept a rolling 240-column buffer -- four minutes at Col(s)=1 --
and everything older was gone. Measuring first showed the destructive
price-window rebuild was not the cause: over 15.4 minutes of real data it fired
**zero** times. It was simply the buffer rolling.

Panning already worked; there was just nothing to pan to. Rather than hold the
history in RAM (a day at 1s is 138MB of grid plus ~600MB of raw levels), the
new **Replay** control re-draws it from the collector's database, which has
been storing every snapshot all along: 30m / 2h / 6h / 1d / All, about 6MB and
under 1.3s each.

`OrderBookStore.bucketed_snapshots()` returns one snapshot per time bucket --
the newest in each, matching what the live path paints. The bucket is coarsened
so a range lands under 4000 columns, which is also about where columns stop
being a pixel wide. Measured on the full 535k-snapshot table: 0.46s at a 60s
bucket, 0.61s at 5s, but **73s and 192MB at 1s**, so long ranges must coarsen
rather than be capped afterwards. Selecting by a materialised id list collapses
the same way: `rowid IN (?,?,…)` with 11k parameters measured 51s against 42ms
at 3.8k, hence the nested subquery.

Live updates stop while replaying, and order-flow overlays are off: iceberg and
spoof look for a level refreshing between consecutive books, and consecutive
here are a bucket apart, so the signal is not there to find.

### Fix: junk levels were setting the price scale (`feeds/order_book_merge.py`)

The feed emits padding levels at price 0.0, and the stored history holds one at
66568.05. 63 such levels among 3.1M, and they never mattered -- until the replay
took a min()/max() over a day of book and stretched a $12 session into a $158
band, crushing the chart into a sliver. The replay band now comes from the mid
path at the 0.5/99.5 percentiles, and `parse_side` drops non-positive prices so
no more of them are stored.

## v0.22.1 — profile level labels moved to the right edge (2026-09-28)

### Fix: Last / POC / VAH / VAL sat on top of the histogram (`analysis/trade_viewer_qt.py`)

All three profile panels draw horizontal bars growing rightward from x=0, so
the left edge is the one x every bar passes through -- and that is where the
level labels were pinned, over the bars they describe. Reported as the blue
`Last` tag occluding the profile.

They now sit right-aligned on the right edge, which the X range already keeps
clear: it is pinned to 15% past the longest bar. Covers the session profile
(POC trail, VAH/VAL, Last), the single-candle tick VP panel (POC/VAH/VAL) and
the range profile panel (POC/VAH/VAL/Last).

The range panel's Tot/Buy/Sell/Neu readout stays top-left: it is a panel
header rather than a price level, and leaving it there keeps it from colliding
with the four that moved. The main chart's inline range labels were already on
the right and are unchanged.

`tests/analysis/test_profile_label_side.py` drives the real widgets offscreen
and reads the placed items back, since the claim is geometric -- an anchor
change without the matching x coordinate still renders, just wrongly.

## v0.22.0 — pair estimate anchors on the live quote (2026-09-25)

### Feat: anchor the inverse-pair estimate on the live pair, not the previous close (`analysis/trade_viewer_qt.py`)

The error in the estimate is drift accumulated since whatever moment both legs
were last known together, so a fresh anchor is worth a lot. The anchor is now
the live pair from the market snapshot each fetch cycle already requests --
at Refresh=1s that is a one-second-old anchor.

Measured on 1m and 5m bars, regular session, 2026-08-01..09-25, the two
timeframes agreeing throughout:

| anchor | median | p90 |
|---|---|---|
| previous close | $0.030 | $0.138 |
| live, 1m old | **$0.011** | $0.035 |
| live, 15m old | $0.021 | $0.081 |
| live, 60m old | $0.029 | $0.139 |

Against a fresh anchor the error scales with how far the hovered level sits
from the live price, which is what matters when reading a level off the chart:
within 0.1% it is $0.009 median / $0.022 p90, rising to $0.027 / $0.080 at
0.5-1% away. Roughly a 3x improvement on the levels actually being read.

`_pair_refs` drops BOTH legs to previous close when either has no live print,
rather than pairing one leg's live price with the other's close -- two
different moments make the ratio meaningless. That happens pre-market, when
one leg has traded and the other has not.

### Note on validating this against history

moomoo's daily and 5m series are split-adjusted while 1m is raw. Mixing a
daily prev_close into 1m bars manufactures a constant ~$0.58 offset that reads
as model error; an earlier pass of this measurement hit exactly that.

## v0.21.1 — fix: the pair tag took the whole price readout down (2026-09-25)

### Fix: `_pair_implied` read a `self._code` the window does not have (`analysis/trade_viewer_qt.py`)

v0.21.0 shipped with the crosshair raising `AttributeError` on every mouse
move: the viewer keeps its symbol in the code box, not in a `_code` attribute,
so the lookup threw and aborted the handler before it could show anything --
taking the ordinary gold price tag with it. Reported as no price showing at all.

The tests did not catch it because they built a bare object and assigned
`_code` themselves, inventing the very state the window lacks. They now
construct a real `TradeViewerQt` and set the symbol through the code box, and
a new `TestCrosshairLabels` drives the actual mouse-move handler -- including
the case that broke, an ordinary symbol still showing its price. Only
`_pair_anchor` is set directly, since it comes from a live market snapshot.

The anchor also carries its base code now. `_trigger_fetch` returns early on a
live code change, so the previous symbol's anchor outlives the switch until
the next load; matching the stored code against the box keeps it from being
read against the wrong symbol in that window.

## v0.21.0 — inverse-pair price on the crosshair (2026-09-25)

### Feat: hovering a SOXL level also shows where SOXS would be (`analysis/trade_viewer_qt.py`)

The crosshair's price tag now splits in two on SOXL: the gold tag lifts just
above the line and a purple one hangs just below it with the SOXS price
implied by that same level, so a level picked on one leg can be read straight
off as a level on the other. Both tags carry their ticker, which they do not
in single-symbol mode -- with one number there is nothing to disambiguate.

Both funds are +/-3x the same index and reset daily from the previous close,
so from that shared anchor a SOXL return of 3r implies a SOXS return of -3r:

    SOXS = SOXS_prev_close * (2 - SOXL / SOXL_prev_close)

Checked against live quotes (SOXL 151.845 / prev 146.33, SOXS 32.350 / prev
33.63): predicted 32.362 against 32.350 actual, 0.04% off. The leverage
cancels, so a SOXL move of +4% reads as SOXS -4%. Tracking error and fund
drift make this an estimate, not an arbitrage relation.

The pair's prev_close rides along in the market snapshot the viewer already
requests on each load, so the feature costs no extra round trip. Nothing is
drawn when there is no anchor, on symbols outside `_INVERSE_PAIR`, or in
historical mode, where the anchor would be today's close rather than the
displayed date's -- no tag beats a silently wrong one.

`tests/analysis/test_gui_window_smoke.py` now also constructs the main viewer,
so the crosshair items are covered by the suite rather than only by opening it.

## v0.20.2 — overlay markers re-anchor on every column roll (2026-09-23)

### Fix: quiet book left the bubbles pinned while the grid scrolled (`analysis/liq_hm_window.py`)

Reported in the after-hours session: the price path kept advancing but the
aggressor bubbles stayed where they were drawn.

`_on_snap_ready` (the DB-poll path) rolls a column on **every** tick -- when
the book has not changed it forward-fills, so the time axis keeps moving -- but
it only called `_redraw_orderflow_markers()` / `_load_absorb_ticks()` when the
snapshot carried new data. Overlays are positioned by column index, so an
unchanged book still moves every marker's correct position one column left.
After-hours is where this shows: the book can sit still for many ticks at a
stretch, and a stale push feed (>90s) falls back to this same path.

The push path had the identical bug and was fixed earlier by redrawing in
`_on_tick`; the comment there claimed the poll path already did this, which was
only true for the ticks that happened to carry new data.

`tests/analysis/test_liq_hm_marker_refresh.py` drives the real widget offscreen
and pins one redraw per column roll whatever the mix of quiet and active ticks.

## v0.20.1 — order-book retention sized in hours (2026-09-21)

### Fix: retention was still sized for the throttled write rate (`analysis/order_book_collector.py`)

`_RETENTION_KEEP_OVERRIDE = {"US.SOXL": 60_000}` was chosen when the collector
wrote one snapshot per 2s, where it meant 33 hours of history. Removing the
throttle raised the rate ~12x and the same constant quietly became **2.7
hours** -- the heatmap's pre-fill and any order-book backtracking could only
reach that far.

The counts are now derived from an hours target (`_keep_for_hours`) rather
than written down, so a future rate change is a one-line edit with a visible
consequence instead of a silent one. SOXL keeps **24 hours** (535,680
snapshots, ~1.1 GB); other codes keep one regular session, 6.5 hours
(145,080, ~0.3 GB each). Sizing uses the regular-session rate, the densest
one, which makes the hours target a floor across every session.

## v0.20.0 — one row per order-book snapshot (2026-09-21)

### Feat: the collector stores every push instead of one every 2s (`feeds/order_book_store.py`, `analysis/order_book_collector.py`)

The old schema stored one row per price level and the collector rate-limited
writes to one snapshot per code per 2s, because 140 levels x every push was
judged too much to write. A push-rate probe run against the live feed settled
what that was costing: ORDER_BOOK arrives on a fixed ~300ms cadence (p90 =
0.302s in all three samples) with activity-dependent bursting, and **zero
duplicate books** -- 1.0 push/tick overnight, 2.25 at the open. Nothing was
being deduplicated away; the throttle was discarding distinct books.

`ob_snapshots` now holds one row per snapshot, with the two sides as JSON, and
the throttle is gone. **12x more snapshots stored** -- 0.5/s before, 6.2/s
measured after, median inter-snapshot gap 0.291s.

Identity is `rowid`, deliberately not `(code, ts)`. An intermediate version
used that as a primary key with `INSERT OR REPLACE` and lost books: the feed
bursts several distinct books 12-19ms apart while `datetime.now()` on Windows
only advances in ~15.6ms steps, so 30 pushes stored 9. Reads order by
`ts DESC, rowid DESC` and `prune` counts rows, not timestamps.

### Fix: a locked book is not a crossed book (`feeds/order_book_merge.py`)

The cross guard tested `best_bid >= best_ask`, throwing away every snapshot
where the two sides quoted the same price. That is a routine state -- two
venues on the same price before the trade prints -- and it clusters around the
open, which is when the heatmap can least afford a hole. Only `bid > ask` is
physically impossible.

It surfaced now because removing the write throttle let all ~6 pushes/s reach
the merger, filling the console with
`crossed book bid=141.44 >= ask=141.44 (both/neither side fresh), skipping`.
Warnings for genuine crosses are now throttled to one per code per 5s with a
suppressed count on the next one through; throttling the log never affects
whether the snapshot is skipped.

### Fix: definitions lost to an index-based refactor (`analysis/liq_hm_window.py`)

The refactor that routed every read through `OrderBookStore` replaced a block
between two text anchors by index, and the end anchor sat further down the file
than intended. It also took `_TICK_DB_PATH`, `_query_ticks` and four
`QThread`/`QObject` classes -- among them `_PushBridge`, which `__init__`
instantiates. Opening the heatmap raised `NameError` while the whole suite
still passed, because nothing in it ever built the window.

`tests/analysis/test_gui_window_smoke.py` now constructs `LiqHmWindow` and
`DomWindow` offscreen. Confirmed to fail if `_PushBridge` goes missing again.

### Fix: two scripts were reading a frozen table (`scripts/check_db.py`, `scripts/analyze_absorb_price_change.py`)

Both still queried `order_book_snapshots` directly after it stopped being
written, so they reported a 325-snapshot pruning remnant as if it were live
data. Adds `earliest_ts()` and `codes()` to the store, which is what they were
hand-rolling as `MIN(ts)` and `SELECT DISTINCT code`.

### Migration

`order_book_snapshots` is no longer read or written. `OrderBookStore.
drop_legacy_table()` removes it; a `VACUUM` afterwards reclaims the freed
pages (96% of a 308MB file in practice). Neither runs automatically.

## v0.19.0 — incremental live kline fetch, Refresh down to 1s (2026-09-21)

### Feat: live cycles top up a cached frame instead of re-pulling the window (`analysis/trade_viewer_qt.py`)

Every live refresh re-fetched the whole lookback window: four paginated
`request_history_kline` calls (1m looks back 5 days, ~7200 bars at 2000/page).
That dominated the cycle and is why `Refresh(s)` had a 5s floor -- at 1s it
would have been ~240 history calls a minute, well past the API's limits.

A live cycle now hands last cycle's frame back to the fetcher, which tops it
up with a single `get_cur_kline` and merges. **One API call per cycle instead
of four**, and no re-parse of bars that have not changed. **`Refresh(s)`'s
floor drops from 5s to 1s**, validated live at 1s.

Correctness rests on two things:

- `_merge_klines` **overwrites** on an equal `time_key` rather than appending
  only unseen ones. The newest bar is still forming, so the same key returns
  with a different close/high/low/volume; keeping the first copy would freeze
  the live bar. The old `get_cur_kline` supplement had exactly that blind spot
  -- it filtered to unseen keys -- which went unnoticed only because the full
  re-pull replaced the frame every cycle anyway.
- Gaps are **detected, not predicted**. `get_cur_kline` returns the most
  recent `_CUR_KLINE_BARS` (200) bars, so it can only bridge a shorter gap.
  Rather than reason about elapsed time, the fetcher compares its oldest
  returned bar against the cache's newest and falls back to a full fetch when
  bars are missing between them -- correct however long the app was asleep,
  paused or disconnected.

The cache is `_klines` itself, keyed by `(code, tf)`, so a symbol or timeframe
switch cannot top up a frame with the wrong bars. Historical mode never tops
up; its window is pinned to a date rather than rolling. The merged frame is
trimmed to the same rolling start the full fetch would have used, so it does
not grow all session. A full fetch still happens on connect, on a code or
timeframe switch, and on any detected gap.

### Known: the remaining cost at 1s

The API cost is solved, but the per-cycle local work is not: `load_local_ticks`
re-reads the whole day's ticks (~181ms measured) and `_render()` repaints
1500 bars with all overlays (~205ms). At Refresh=1s that is roughly 20% of
wall-clock spent redrawing. Usable -- confirmed at 1s -- but the next
bottleneck if it needs to go lower is the tick reload, which could be made
incremental the same way.

## v0.18.1 — the forming candle's tick profile follows the chart (2026-09-21)

### Fix: top-right tick profile went stale on the newest candle (`analysis/trade_viewer_qt.py`)

The tick profile panel is hover-driven: it repaints when the cursor moves to a
different candle, when an S/M/L/Net/VP/Imb toggle changes, or on a range
selection. `_render()` never touched it.

That is correct for a closed candle -- its ticks cannot change -- but the
newest candle is still forming. Resting the cursor on it in Live mode showed
the book as it was at the moment the cursor arrived, and it stayed there while
the candle beside it kept growing; the only way to refresh was to move the
mouse away and back.

`_render()` now repaints the panel when the hovered candle is the last one, so
it advances on the same cycle as the bar it describes (Refresh(s), default
15s). Older indices are left alone -- they are finished, and repainting them
would be pure waste. Range mode is unaffected, since `_show_tick_profile`
already returns immediately there.

Verified offscreen: redrawn when hovering the last candle, not when hovering
an older one, not when nothing is hovered; when a new candle arrives the
previous last stops refreshing and the new one starts; range mode leaves the
panel untouched; and end to end, a tick added to the forming bar shows up
without any mouse movement.

## v0.18.0 — push-driven Liquidity Heatmap (2026-09-20)

### Feat: the heatmap consumes the ORDER_BOOK push feed directly (`analysis/liq_hm_window.py`)

The heatmap used to read the collector's database on a 1s timer, so its
latency was the collector's 2s write throttle plus that poll: up to ~3s from
a book change to a pixel. It now subscribes to ORDER_BOOK itself and repaints
on the push.

Measured during the 2026-09-20 overnight session with the new probe: moomoo
pushes on a **~300ms cadence** (2,001 pushes in 600s; p10 0.294 / median 0.300
/ p90 0.306 -- regular enough that it is clearly a fixed server-side interval,
not market activity), and the collector's throttle was discarding **85.7%** of
them. End-to-end latency goes from ~1.5-3s to ~300ms, which is the feed's own
floor.

- `_PushBridge` carries snapshots from the SDK's socket thread to the GUI
  thread via a queued signal; the handler only merges and emits.
- Merging is `feeds.order_book_merge.OrderBookMerger`, shared with the
  collector, so partial pushes, side staleness and crossed books are handled
  by the one implementation that has been through production.
- The rightmost column is repainted in place while the Col(s) timer still
  rolls a new one on schedule, so the x axis stays a uniform time grid with a
  live edge. Appending per push would make it non-uniform and unreadable.
- Every push now lands in `_raw_snaps`, where before only the throttled writes
  did -- iceberg and spoof detection look for volume refreshing at a price, so
  they see every refresh the feed reports instead of one sample per 2s.
- A watchdog re-subscribes after `_PUSH_STALE_SECS` (90s) of silence from a
  feed that had been delivering. An OpenD subscription can stop delivering
  with no error surfacing, and a frozen heatmap looks exactly like a quiet
  book. Silence *before* the first push does not count, so opening the window
  hours before the session starts does not churn.
- The DB is still read for the cold-start pre-fill, and the old polling path
  survives as a fallback when the subscription fails or has not delivered yet.

### Refactor: shared ORDER_BOOK merge module (`feeds/order_book_merge.py`)

`order_book_collector.py`'s partial-push handling, side-staleness window and
crossed-book attribution move into `OrderBookMerger`, shared by the collector
and the heatmap. Pure by design: a push goes in, a complete snapshot or None
comes out; throttling and persistence stay with the collector. Verified
behaviour-identical to the inline original over 7 hand-built cases and 40
randomised push sequences, comparing the full write series.

### Fix: overlay markers froze on the push path (`analysis/liq_hm_window.py`)

Found during live validation. The push path did not call
`_redraw_orderflow_markers()` / `_load_absorb_ticks()`, so aggressor bubbles
stayed on the column they were first drawn on while the grid scrolled out from
under them. They now refresh on the column roll -- a push moves no column, and
redrawing at 3.3/s would be wasted work. `Reset` repaints the overlays too; it
only rescaled the axes before, which is why it appeared to do nothing.

### Tooling: ORDER_BOOK push-rate probe (`analysis/ob_push_probe.py`)

Times every push and reports the gap distribution plus what the collector's
throttle would discard. Writes nothing, so it runs alongside the collector.
`order_book.db` cannot answer this on its own -- every gap measured there is
floored by the throttle, not by the feed.

### Test: throttle coverage the collector never had (`tests/analysis/test_order_book_collector.py`)

`test_handler_accumulates_session_count` had been failing for as long as the
throttle existed: it called `on_recv_rsp` twice back to back and asserted both
writes landed. It now isolates accumulation from the throttle, and two new
tests cover the throttle itself (a burst inside the window produces one write;
the throttle keys on code). Confirmed by mutation.

### Known, not addressed

`order_book_snapshots` stores one row per price level, so a snapshot is ~120
rows, and `prune(keep=1000)` is row-based -- each code retains only 8-9
snapshots (~18s of history). That is why the pre-fill is so short. Removing
the collector's throttle is not viable until this changes: at the measured
3.3 pushes/s the current schema would write 400 rows/s (~0.94 GB per regular
session per code), which is what the throttle was added to prevent. One row
per snapshot would make it 3.3 rows/s.

## v0.17.1 — fix blank tick panel after using VP mode (2026-09-13)

### Fix: turning `VP` off left the tick profile panel blank (`analysis/trade_viewer_qt.py`)

Once VP mode had been used, switching back to the order-flow view showed an
empty panel with a volume-scale X axis (reported with a screenshot: axis
reading 5K-20K while nothing was drawn).

- Cause: VP mode pins its X range with `setXRange`, and pyqtgraph's `setRange`
  disables auto-range for that axis as a side effect (`disableAutoRange`
  defaults to `True`). Nothing turned it back on, so the order-flow view kept
  VP's range -- tens of thousands wide -- while its own log-scale bars span
  roughly +/-10, collapsing them into an invisible sliver at the left edge.
- Fix: `_draw_tick_profile` re-enables X auto-range on every draw, and the
  order-flow branch calls `updateAutoRange()` once its bars are in place.
  Re-enabling alone is not enough -- that only sets a flag, and the range is
  not recomputed until something forces it (verified directly against
  pyqtgraph: `enableAutoRange` left the stale range untouched,
  `updateAutoRange` restored it). Recomputing is preferred over pinning an
  explicit range so the view keeps the padding behaviour it always had.
- Verified on real ticks.db data (SOXL 2026-09-10): the order-flow X range
  comes back to within 0.01 of its never-visited-VP value, holds across eight
  alternating toggles, works when VP is the first mode drawn, and behaves in
  both hover and range-accumulation modes.

## v0.17.0 — volume-profile mode for the tick panel (2026-09-12)

### Feat: `VP` mode on the tick profile panel (`analysis/trade_viewer_qt.py`)

The top-right panel had one view of a candle's ticks: the order-flow split
(diverging buy/sell bars, log-scaled, imbalance highlighting, delta title),
which answers "who was aggressing at each price". The new `VP` checkbox
switches it to the market-profile question instead -- "where did the volume
actually trade" -- for the same hovered candle or selected range.

- One bar per price level for total volume (buy + sell + neutral), with
  POC / VAH / VAL drawn and labelled. Levels inside the value area take the
  saturated colour; the tails fade back.
- Bars are linear, not log-scaled like the order-flow view: a profile is read
  by comparing bar lengths, which log scaling destroys.
- Makes the two right-hand panels read the same way at two zoom levels -- the
  session profile below already answers this question for a whole session.
- Tick-only. A candle with no tick coverage never reaches the renderer, so
  unlike the session panel there is no OHLCV fallback: a level shown here is a
  price that genuinely traded, not one a bar's range merely spanned.
- The S/M/L order-size filters still apply. The Imb highlight does not -- it
  compares the two sides this mode merges. `VP` takes precedence over `Net`.
- Works in both single-candle hover and range-accumulation modes.

## v0.16.0 — session-profile POC hysteresis + POC trail (2026-09-10)

### Feat: POC switch hysteresis and a POC1/POC2 trail in the session profile (`analysis/trade_viewer_qt.py`)

The session profile's POC is a from-scratch `argmax` on every rebuild with no
memory of the last one, so on a two-cluster profile it teleports between the
peaks as their totals cross. Observed on SOXL 2026-09-10: four flips across
$5 (123.8 <-> 118.7) inside twelve minutes, and 91 POC changes over the day.

- **Hysteresis** (`Hold:` spinbox, default 5%, 0 disables): a rival cluster
  must hold that much more volume than the one the POC currently sits in
  before the POC moves. On the day above this takes 91 switches down to 4,
  and removes the 12-minute flip-flop entirely, leaving one decisive move.
- The comparison is over a **cluster**, not a bin. A single bin's volume is
  far too noisy to gate on: the profile is re-binned from scratch over a
  lo/hi that grows with the session, so a peak bin routinely hands a big
  slice of its volume to a neighbour. Measured rival/held single-bin ratios
  of 1.6-2.3 inside what was visually one stable cluster, which a percentage
  margin cannot separate from a real move. `_cluster_mass()` sums a fixed
  price window (`_POC_CLUSTER_PCT`, 0.5%) around each candidate instead.
- A held POC is reported at its own stored price rather than re-snapped to
  the nearest bin centre each rebuild, which would make it jitter a few cents
  on its own as the bin boundaries shift.
- **POC trail** (`POCs:` spinbox, default 2, up to 6): POC1 is the current
  level, POC2 the one it moved off, and so on, newest first — the pair reads
  as a direction of travel. Older entries fade and are dotted; levels closer
  than half a bin count as the same level. The trail resets when the profile
  is redefined (symbol / date / mode / range / bins / session filter), since
  a POC over a different set of bars is not a previous position of this one.
- `_compute_poc_vah_val()` takes an optional `poc_idx` so the value area
  expands from the held bin, keeping POC and VAH/VAL agreeing on the peak.
  VAH/VAL are widened to contain the held POC when the area collapses onto
  its own bin — a sub-bin correction that restores VAL <= POC <= VAH.

## v0.15.0 — indicator-alert rule disable + session value-area proximity alerts (2026-09-10)

### Feat: per-rule enable/disable for indicator alerts (`analysis/indicator_alert_watcher.py`, `analysis/signal_scanner.py`)

- Rules in `config/scanner/indicator_alert_params.json` take an optional
  `"enabled": false` to be parked without deleting them. A missing key means
  enabled, so every config written before this flag keeps working untouched.
- Distinct from the existing Mute button, which stays as it was: mute is a
  temporary silence the scanner auto-lifts once the reading goes negative
  again, and a muted rule keeps being evaluated so its row stays live in the
  table. A disabled rule is skipped by the scan entirely — no kline fetch, no
  DB row, no notification — until it is switched back on.
- Disabling deletes the rule's `indicator_alert_state` row and clears its
  notify-throttle timestamp, so it leaves no frozen last reading behind in the
  Live tab and re-enabling alerts immediately instead of waiting out a repeat
  window measured from before it was switched off.
- `_rule_id()` (now public as `rule_id()`) deliberately excludes `enabled` from
  a rule's identity, so toggling off and back on lands on the same row rather
  than orphaning the old one.
- The rules dialog gains a leading "On" checkbox column.

### Feat: `session_va` indicator — price proximity to the current session's POC / VAH / VAL (`analysis/indicator_alert_watcher.py`)

- New entry in `INDICATOR_REGISTRY`, so it reuses the whole existing alert
  path unchanged: no DB migration, no scanner dispatch change, and the generic
  rules dialog already edits it.
- Builds the volume profile of the session occurrence the latest bar belongs
  to and reports where price sits relative to it. Params: `session` (only run
  while that session is active; omit to follow whichever one is), `warmup_minutes`
  (freeze the profile over the session's first N minutes, default 30 — set 0
  for a developing whole-session profile), `n_bins` (default 50), `va_pct`
  (default 0.70).
- Fields per level (`poc` / `vah` / `val`): `dist_*_pct` and `dist_*_abs` are
  the unsigned gap, for proximity rules (`condition: below`); `off_*_pct` and
  `off_*_abs` are signed (+ above / − below), for break rules against a
  threshold of 0. Distance is therefore configurable as either a percentage or
  an absolute price. `poc`/`vah`/`val`/`price` are exposed as fields too.
- Frozen (`warmup_minutes > 0`) is the default because a developing VAH tracks
  price as price makes new highs, so a "near VAH" rule on a rolling profile
  self-triggers on the breakout it is meant to anticipate. The rolling mode is
  kept for watching a level that is still forming.
- OHLCV-based (`strategy.smc.fvg.compute_volume_profile` +
  `strategy.session_vp.profile.compute_value_area`), no `ticks.db` dependency —
  the same choice `strategy/session_vp` makes, since the scanner runs on
  symbols and dates that may have no tick coverage.
- Returns full-length arrays with only the last bar filled: `scan_indicator_alert()`
  reads `series[-1]`, and a true per-bar series would rebuild the profile once
  per bar for a value nothing reads.
- Tests: `tests/analysis/test_indicator_alert_watcher.py` (18 cases).

### Fix: overlapping Call/Put Wall labels rendered as an illegible smudge (`analysis/trade_viewer_qt.py`)

- Option wall labels were all right-anchored at the last bar, so walls at the
  same or adjacent strikes (a call and a put wall on one strike, or ranks #2/#3
  one strike apart) drew their text on top of each other.
- New `_pin_option_wall_labels()` lays them out in columns: labels stay glued
  to their own price (moving one vertically would misattribute it to the wrong
  level) and a label too close to the one above it shifts one column leftward.
  Recomputed on `sigRangeChanged`, since the pixel gap between two prices
  depends on the current Y zoom.
- Label text is no longer alpha-faded by wall rank — only the dashed line is.
  Same rule the AVWAP sigma-band labels already follow: a faint line is visual
  hierarchy, faint text is just unreadable. Labels also gained the `_BG_TIP`
  background fill used by the POC/VAH/VAL labels, went 7pt → 8pt, and sit at
  `zValue=55` above the candles.

## v0.14.1 — live tick handler fixes (2026-07-06)

### Fix: Live mode Δ Delta / CVD / Tick Profile / heatmap never updated from live ticks (`analysis/trade_viewer_qt.py`)

- `_TickHandler.on_recv_rsp` (inside `_start_live`) read `row["direction"]` from
  the live TICKER push DataFrame, but the moomoo SDK names that column
  `ticker_direction`. This raised `KeyError` on every single tick since the
  handler was first added (2026-05-26) — not a regression from the
  moomoo-api 10.5.6508 → 10.7.6708 bump, the old wheel already used
  `ticker_direction` too. The exception was silently swallowed by the SDK's
  callback executor (logged as a warning only), so `_live_ticks` stayed
  permanently empty and the bug went unnoticed: `ticks.db`, kept fresh by
  the separate `analysis/tick_collector.py` collector process, backfilled
  the gap within a refresh cycle in normal use. Only the newest 1-3
  still-forming bars — not yet covered by that backfill — visibly showed no
  delta/heatmap.
- Fixed: read `row["ticker_direction"]` instead.

### Fix: Live Δ Delta briefly showed absurdly inflated (M/B-scale) values after the above fix (`analysis/trade_viewer_qt.py`)

- Fixing the field-name bug above exposed a second, more serious bug: two
  places (`DataFetcher.run()` and `_render()`) merged the in-process live
  tick accumulator (`_live_ticks`) by ADDING it on top of the freshly
  reloaded `ticks.db` data for any bucket present in both — double-counting
  the same real trades, since ticks.db is independently kept live-updated by
  the external collector process on the same feed.
- Worse, `_render()` writes its merged result back into `self._ticks`, and
  is also invoked from `_on_indicator_toggle` (any checkbox toggle) using
  whatever `self._ticks` currently holds — so every re-render (not just
  every fetch cycle) added another full copy of the ever-growing
  `_live_ticks` on top, compounding without bound over a long-running
  session.
- Fixed: both merge sites now treat `ticks.db` as authoritative once a
  bucket appears there — `_live_ticks` only fills buckets `ticks.db` doesn't
  have yet, never adds to one already present.
- Also: `_on_tf_changed` now clears `_live_ticks` (previously cleared only
  on code switch). Bucket keys are aligned to `candle_mins`, so switching
  timeframe changes the alignment and stale entries from the old alignment
  could otherwise collide with a new timeframe's bucket key.

## v0.14.0 — CVD/A-D subplots, Range Profile direction stats, pin-to-top (2026-06-29)

### Feat: Cumulative Volume Delta (CVD) subplot (`analysis/trade_viewer_qt.py`)

- New "CVD" indicator toggle adds a subplot below the candle chart, X-linked
  to the main chart like the existing KD/MAVOL subplots.
- Per-bar delta = buy_vol - sell_vol from tick-tagged trades (same bucket
  source as the Δ Delta overlay), cumulatively summed from the start of the
  loaded klines (no per-session reset). Bars with no tick coverage contribute
  0 (line holds flat rather than gapping).
- Caveat: moomoo's `ticker_direction` tags a large share of same-price prints
  NEUTRAL (~68.5% of volume observed on SOXL), which the delta excludes — CVD
  here only reflects the tagged subset of volume, not the full tape.

### Feat: Accumulation/Distribution Line subplot (`analysis/trade_viewer_qt.py`)

- New "A/D" indicator toggle adds a second subplot using `ta.volume.AccDistIndexIndicator`
  (close position within each bar's high-low range, weighted by volume).
- Pure OHLCV indicator — no tick data required, so it has no NEUTRAL-volume
  blind spot, but it's a price-action proxy for direction rather than actual
  tagged trade sides. Intended to be read alongside CVD: agreement between
  the two (real tagged flow vs. price-action proxy) is a stronger signal
  than either alone.

### Fix: CVD / A-D subplots rendered as a flat line (`analysis/trade_viewer_qt.py`)

- Both are unbounded running cumulative sums (no per-session reset), so
  PyQtGraph's default bounding-rect Y autorange fit the *entire* loaded
  history. The default 150-bar view is a small slice of that history, so its
  real variation was dwarfed by the full-history range and rendered as a
  near-flat line — same class of bug the Volume subplot was already fixed
  for (see `_reset_view` docstring).
- Fixed: `_reset_view` now also derives CVD/A-D Y range from the visible
  bars only, mirroring the existing Volume subplot fix.

### Feat: Buy/Sell/Neutral/Medium volume stats in Range Profile (`analysis/trade_viewer_qt.py`)

- `_compute_profile_bins` now also returns a `stats` dict (`total`, `buy`,
  `sell`, `neutral`, `medium`) alongside the existing price-bin histogram.
- Range Profile panel header shows `Tot / Buy / Sell / Neu / Mid*` for the
  selected range, with a hover tooltip explaining the relationships.
- `total` = `buy + sell + neutral` from tick-covered bars only (a closed,
  self-checkable sum); `medium` (`Mid*`) is a buy_m+sell_m size breakdown
  *within* buy+sell, not a separate additive bucket.

### Feat: Pin-to-top button on main viewer (`analysis/trade_viewer_qt.py`)

- Added a "📌 Pin" toggle button to the main toolbar (same
  `WindowStaysOnTopHint` pattern already used by the Liquidity Heatmap window).

### Fix: LiqHm window could crash the whole process on close (`analysis/liq_hm_window.py`)

- `_reset_grid()` (stale-worker discard on code switch) and `set_live()`
  (prefill restart) dropped the last Python reference to a still-running
  `QThread`, which destroys the C++ object while the OS thread is alive —
  Qt aborts the process with "QThread: Destroyed while thread is still
  running". `closeEvent` previously masked this with `terminate()`, which
  carries its own risk of corrupting the GIL if the kill lands while the
  thread holds it (observed as the main window going unresponsive after
  repeatedly closing the heatmap window).
- Fixed: new `_retire_worker()` disconnects the result signal and, if the
  worker is still running, holds a module-level reference until its own
  `finished` signal confirms the thread actually exited — no `terminate()`,
  no dropped live references.

### Chore: moomoo-api 10.5.6508 → 10.7.6708 (`pyproject.toml`, `uv.lock`)

- Picks up the `order_book_type` param on `get_order_book` (NORMAL/ODD board)
  and `SubType.ORDER_BOOK_ODD`; verified backward compatible with all
  existing `ORDER_BOOK` push call sites (no code changes needed).

## v0.13.7 — live mode fixes + aggressor bubble performance + WAL stability (2026-06-15)

### Fix: Range profile missing lower half when tick coverage is partial (`analysis/trade_viewer_qt.py`)

- `_compute_profile_bins` used all-or-nothing tick logic: if any bar had tick data
  all bars without tick coverage were silently dropped, biasing the profile toward
  the most recently loaded dates.
- Fixed: per-bar hybrid approach — tick data used where available, OHLCV proportional
  fill applied for bars with no tick coverage, so the full price range always contributes.

### Fix: Volume profile disappeared after get_cur_kline supplement (`analysis/trade_viewer_qt.py`)

- `get_cur_kline` returns fewer columns than `request_history_kline` (missing `change_rate`).
- `pd.concat` produced NaN columns, breaking downstream profile processing.
- Fixed: `cur_new.reindex(columns=df.columns)` aligns columns before concat.

### Fix: Aggressor bubbles lag 5-6 minutes during active markets (`analysis/liq_hm_window.py`)

- Worker re-queried the entire 2-hour tick window on every heatmap update, causing
  slow DB scans during high-volume sessions (e.g. 6M+ ticks in ticks.db).
- Fixed: incremental loading — full query on first load, then only fetch ticks after
  `_absorb_last_ts` on subsequent calls; cache trimmed to visible window.
- Added `_absorb_reload_pending` flag: if `_on_tick` is blocked by a running worker,
  re-triggers immediately after the worker finishes so bubbles stay current.
- `_query_ticks` now uses `TickStore` (WAL-aware) instead of raw `sqlite3.connect`
  to avoid silent failures under write pressure.

### Fix: WAL file grows unboundedly and degrades read performance (`analysis/tick_collector.py`)

- tick_collector had no periodic WAL checkpoint, unlike ob_collector.
- Fixed: watchdog runs `PRAGMA wal_checkpoint(PASSIVE)` every 10 ticks (~10 min).

### Fix: OB timestamps could be wrong if system timezone is not ET (`analysis/order_book_collector.py`, `analysis/liq_hm_window.py`)

- `datetime.now()` depended on system timezone; changed to explicit
  `datetime.now(ZoneInfo("America/New_York")).replace(tzinfo=None)` so OB
  timestamps are always in US Eastern time regardless of where the code runs.

### Improvement: Tick profile delta moved to panel title (`analysis/trade_viewer_qt.py`)

- Delta total `Δ ±NNK` label was placed as a floating `TextItem` at the top of the
  buy bars, causing it to be obscured by profile bars during busy sessions.
- Moved into the panel's top label alongside the header (e.g. `09:35  Δ +12K`);
  floating TextItem removed.

## v0.13.6 — tick collector auto-reconnect + imbalance color improvements (2026-06-11)

### Fix: Tick collector silently drops subscription (`analysis/tick_collector.py`)

- Added two-tier watchdog auto-reconnect:
  1. Re-subscribe on existing ctx (handles silent subscription drop).
  2. If that fails (e.g. `WinError 10054` / `_init_connect_sync` timeout),
     close the dead ctx and rebuild a fresh `OpenQuoteContext`, re-set handler,
     and re-subscribe. `ctx` is held in a `ctx_holder` list so the watchdog
     thread can replace it without breaking main()'s shutdown path.
- Watchdog check interval reduced to 60 s (was `timeout_sec`), so reconnect
  fires faster after detection.
- Fixed watchdog loop stall: after re-subscribe, `last_resub_time` used as
  elapsed clock instead of `last_tick_time = None` silently skipping checks.

### Fix: Imbalance bars hard to see against heatmap background (`analysis/liq_hm_window.py`)

- Bullish bar: Material Blue 300 → **Lime A200** `(178,255,89)`.
- Bearish bar: Deep-Orange 400 → **Pink A200** `(255,64,129)`.
- Line width 4 → 5; opacity 200 → 220.
- Added missing Imbalance entry to the legend bar.

## v0.13.5 — fix aggressor bubbles disappearing after first tick update (2026-06-11)

### Fix: Aggressor bubbles vanish after first live data update (`analysis/liq_hm_window.py`)

- `_on_absorb_ready` was unconditionally overwriting `_absorb_ticks` with the
  worker's result, including empty lists when the tick collector has no data in
  the current window.  Bubbles disappeared after the first reload cycle.
- Fixed: only replace `_absorb_ticks` when the worker returns a non-empty result;
  stale/empty reloads keep the last good cache so existing bubbles stay visible.
- `_reset_grid()` now also disconnects and clears `_absorb_worker` (mirrors the
  existing `_bulk_worker` pattern) and explicitly clears `_absorb_ticks`, so
  switching symbols can't leave a stale worker calling back with the old code's ticks.

## v0.13.4 — fix bid/ask label anchor order (2026-06-11)

### Fix: A/B price label vertical order was swapped (`analysis/liq_hm_window.py`)

- `_bid_label` anchor was `(0, 1.0)` (bottom) → text floated upward into the spread.
- `_ask_label` anchor was `(0, 0.0)` (top) → text floated downward into the spread.
- With a tight spread the text heights exceeded the gap, making "B" appear above "A".
- Fixed: bid label anchor → `(0, 0.0)` (floats below bid line);
  ask label anchor → `(0, 1.0)` (floats above ask line).
- A is now always above B regardless of spread width; dashed line colors unaffected.

## v0.13.3 — LiqHm aggressor overlay + bid/ask line fixes (2026-06-11)

### Refactor: Absorb → Aggressor detection (`analysis/liq_hm_window.py`, `orderflow_detect.py`)

- Overlay renamed from "Absorb" to "Aggressor"; checkbox tooltip updated.
- New `detect_aggressor_bubbles()` — same bucketing as absorption but no
  price-movement filter; direction interpretation left to user.
- Gold = net BUY aggression; purple = net SELL aggression.
- MaxΔP spinbox removed; MinΔ threshold retained.
- `_on_bulk_ready` now calls `_load_absorb_ticks()` so the overlay populates
  after prefill (previously never triggered after bulk load).

### Fix: Bid/ask spread lines now visible (`analysis/liq_hm_window.py`)

- Lines were invisible (teal/red blended into Bid/Ask heatmap colormap).
- Changed to colored dashed lines + `TextItem` price labels ("B …" / "A …")
  pinned to the left edge of the view via `_set_quote_line()`.
- Default colors match heatmap Bid/Ask colormap: ask=RED, bid=TEAL.
- Colors automatically follow the main viewer's "Red Up" toggle via
  `set_red_up()`: red-up=True → ask=RED bid=TEAL; red-up=False → ask=TEAL bid=RED.

### Feat: Default symbol from config (`analysis/trade_viewer_qt.py`)

- `_default_code()` reads `default_code` from `config/schedule.json` instead
  of hardcoding "US.SNDK".

### Fix: Tick collector 24H coverage (`analysis/tick_collector.py`)

- Added `session=Session.ALL` alongside `extended_time=True` to the TICKER
  subscription — required for overnight US ticks (OpenD ≥ 9.2.4207).
  Without it the collector silently collected zero ticks outside regular hours.

## v0.13.2 — LiqHm absorb + price path fixes (2026-06-08)

### Fix: Absorption bubble color mapping inverted (`analysis/liq_hm_window.py`)

- BUY-absorbed events now render purple (bearish); SELL-absorbed render gold
  (bullish) — was previously swapped.
- Tooltip and legend text updated to match corrected semantics.

### Fix: Price path (Lo→Hi) lagging behind best bid/ask dashed lines

- `update_quote()` now sets `_live_mid = (bid+ask)/2` and immediately appends
  it as a trailing point at `x = n` via `_update_price_path()`.
- The price path now updates at quote-tick frequency, in sync with the bid/ask
  spread lines, instead of waiting for the next column push (every `col_secs` s).

### Fix: `ModuleNotFoundError: No module named 'PyQt5'` in absorb hover tooltip

- `_on_absorb_hovered()` was importing from PyQt5; changed to PyQt6.

### Improve: MaxΔP filter for absorption detection

- `detect_absorption_bubbles()`: new `max_price_move` parameter — caps the
  allowed mid-price move per column for an event to qualify as true absorption.
  Filters out false positives (e.g. spike-down with dip buyers).
- LiqHmWindow: new MaxΔP spinbox (0–9.99, default 0.10; 0 = ∞).

## v0.13.1 — LiqHm UX + DuckDB fixes (2026-06-08)

### Fix: DuckDB 1.5.2 internal assertion in signal scanner (`feeds/kline_store.py`)

- `KlineStore.date_range()`: replaced `SELECT MIN/MAX … fetchone()` with two
  `ORDER BY … LIMIT 1` queries — avoids the DuckDB 1.5.2 internal assertion that
  fires on aggregate functions applied to empty filtered result sets.
- `KlineStore.has_data()`: replaced `SELECT COUNT(*) … fetchone()` with
  `SELECT 1 … LIMIT 1` for the same reason.
- Root cause: DuckDB 1.5.2 throws `INTERNAL Error: Attempted to access index 0
  within vector of size 0` inside `.execute()` itself (not `.fetchone()`) when
  `MIN`/`MAX`/`COUNT` are applied to a WHERE-filtered empty result set.

### Improve: Liquidity Heatmap UX (`analysis/liq_hm_window.py`)

- **Two-row toolbar**: core display controls (Bid/Ask, Gamma, Price, Min.Vol,
  Col(s), History, Reset) on row 1; detection overlays (Iceberg, Spoof,
  Imbalance, Absorb) on row 2 — no more horizontal scrolling to reach controls.
- **Gamma range** extended from 5.0 to 10.0 for stronger contrast suppression.
- **Col(s) minimum** reduced from 5 s to 1 s; step changed to 1 s for
  fine-grained refresh-rate control.
- Default window size adjusted to 1000 × 460 px.

### Fix: Scanner error traceback logging (`analysis/signal_scanner.py`)

- Per-symbol scan errors now log the full Python traceback (not just the
  exception message) to aid debugging.

## v0.13.0 — SMC Signal Scanner (2026-06-07)

### New: Signal Scanner (`analysis/signal_scanner.py`, `uv run main.py scanner`)

- Standalone PyQt6 app that monitors a configurable watchlist and detects
  SMC entry setups using the same strategy logic as the backtest engine.
- `SignalDetector`: pure (no Qt) class — directly unit-testable; detects BOS/CHoCH
  trend, unfilled FVGs, swing-based SL/TP, RR filter.
- `ScanWorker(QThread)`: per-symbol bar cache (skips unchanged bars), deduplication
  against open signals in DB, `QApplication.beep()` alert on new signal.
- `ParamsDialog`: Auto mode (queries BacktestDB for highest-PF run) or Manual mode
  (key BacktestParams fields as a form); "Preview match" button shows live DB result.
- `SignalScanner` main window: watchlist table, recent-signals table (last 50),
  log area, status bar, toolbar (Connect / Scan / Interval / Sound / Add / Remove /
  Edit Params).

### New: System tray notifications + click-to-open viewer (`analysis/signal_scanner.py`)

- `QSystemTrayIcon` with teal icon; each new signal shows an 8-second OS-level
  balloon notification with symbol, direction, entry zone, and RR.
- Clicking the balloon (or double-clicking a row in the signals table) launches a
  new `trade_viewer_qt` process in Historical mode for that symbol and trend TF,
  positioned at the signal date.

### New: Signals persistence layer (`db/signals.py`)

- `SignalsDB`: SQLite WAL-mode database at `db/signals.db`.
- Schema: signal_id, symbol, direction, signal_time, trend/entry TF, entry zone,
  SL, TP, RR, BOS price, strategy, params_json, algo_version, source, status,
  closed_at, created_at.
- `insert_signal`, `update_status`, `query_signals`, `get_open_signals`,
  `get_all_open_signals`; context-manager support.

### New: BacktestDB.get_best_params() (`backtest/db.py`)

- Queries DuckDB for the highest-PF completed run for a symbol within a
  configurable lookback window (default 3 months, min 5 trades, min PF 1.5).
- Used by `ScanWorker` auto-params mode and `ParamsDialog` preview.

### New: Scanner Signals overlay (`analysis/trade_viewer_qt.py`)

- "Scanner Signals" toggle button in Row 3 toolbar.
- Reads open signals from `db/signals.db` for the current symbol; overlays
  entry zone band (teal/red, α=35), SL dashed line, TP dashed line, and
  direction + RR label on the main chart.

### Fix: Viewer — Enter key in code field (`analysis/trade_viewer_qt.py`)

- `installEventFilter` on `_code_edit` intercepts `Key_Return / Key_Enter`
  before `QToolBar` can consume them on Windows (where `returnPressed` alone
  is unreliable inside a toolbar).
- Added log messages for two previously silent-return paths in `_trigger_fetch`:
  "Fetch in progress" and "Live: switched to X".

### Fix: Viewer — subplot titles show current symbol (`analysis/trade_viewer_qt.py`)

- Vol and KD subplots now display `"{symbol}  Vol"` / `"{symbol}  KD"` as titles,
  updated on every render, so multiple open viewer windows are easy to distinguish.

### New: Entry point (`main.py`)

- `uv run main.py scanner` launches the signal scanner.

### Tests

- `tests/db/test_signals_db.py`: 9 unit tests for SignalsDB CRUD.
- `tests/analysis/test_signal_detector.py`: 13 unit tests for SignalDetector
  (guards, allow_short filter, min_rr filter, signal dict structure, mock-based).

---

## v0.12.0 — Viewer: Range Volume Profile + daily TF + per-TF historical lookback (2026-06-07)

### New: Range Volume Profile (`analysis/trade_viewer_qt.py`)

- Drag-selectable region on the candle chart renders a tick/OHLCV volume profile
  in the right panel with POC / VAH / VAL lines and an inline overlay on the chart.
- 31 unit tests for `_compute_profile_bins` and `_compute_poc_vah_val`.

### New: Daily timeframe (`analysis/trade_viewer_qt.py`, `core/time_utils.py`)

- Added `"1d"` (K_DAY) to `TIMEFRAME_MAP` — now available in the TF dropdown.
- Historical lookback: 2000 calendar days; Live lookback: 730 days.
- K_DAY `time_key` normalised to `"YYYY-MM-DD 00:00:00"` on fetch so all
  downstream `[:16]` slices and `strptime("%Y-%m-%d %H:%M")` calls work uniformly.
- X-axis labels show full `"YYYY-MM-DD"` for daily (vs `"MM-DD HH:MM"` for intraday).
- `candle_start` extended to handle 240-min (4h) and 1440-min (1d) candles correctly.

### New: Per-TF historical lookback (`analysis/trade_viewer_qt.py`)

- Replaced fixed 8-day lookback with `_HIST_LOOKBACK_DAYS` dict:
  `1m→3d, 3m→5d, 5m→10d, 15m→20d, 30m→30d, 1h→90d, 4h→500d, 1d→2000d`.
- 4h now fetches ~570 bars; 1h ~440 bars instead of the previous ~13 / ~56 bars.

---

## v0.11.0 — Absorption bubble fixes + hover tooltip + scheduler zombie watchdog (2026-06-05)

### Fix: Absorption bubble tick bucketing (`analysis/orderflow_detect.py`)

- Replaced half-window bisect logic with direct `bisect_right - 1` bucketing.
  Each column owns `[col_ts[i], col_ts[i+1])`; no half-window clipping needed.
  Fixes tick drops on column boundaries that caused bubbles to disappear.

### Fix: MinΔ spinbox response latency (`analysis/liq_hm_window.py`)

- MinΔ change now redraws immediately from cached ticks instead of re-querying `ticks.db`.
  DB reload only occurs when ticks are not yet cached or the display window shifts.
- MinΔ range lowered to 10–100 000 (was 100), step 10 (was 100).

### New: Absorption bubble hover tooltip (`analysis/liq_hm_window.py`)

- Hovering a bubble shows a `QToolTip` with direction and absorbed Δvol:
  `Buyers absorbed by sellers (bearish) / Δvol: N`
- Uses `pg.ScatterPlotItem(spots=…, hoverable=True)` + `sigHovered`.

### New: Absorption bubble legend entry (`analysis/liq_hm_window.py`)

- Legend bar now shows gold/purple colour swatches with passive-voice labels
  when the `Absorb` checkbox is checked; hidden when unchecked.

### New: Tick collector zombie watchdog (`analysis/scheduler.py`)

- `_tick_db_stale_minutes()`: checks WAL file mtime (O(1)) to detect DB write stalls.
- If the collector process is alive but no DB write for > 30 min, the scheduler
  terminates and restarts it automatically.

### Config

- `config/schedule.json`: added `US.AVGO` to monitored targets.

---

## v0.10.0 — Liquidity Heatmap enhancements: contrast, price path, depth tooltip, absorption bubbles (2026-06-03)

### New: Gamma contrast spinbox (`analysis/liq_hm_window.py`)

- `Gamma:` spinbox (range 0.2–5.0, default 1.0) added to toolbar next to the `Bid/Ask` toggle.
- Applied after log-normalisation in `_hot_rgba()` and `_single_rgba()` via `norm^gamma`.
- gamma > 1 suppresses sparse zones — only the densest order clusters remain bright.
- gamma < 1 boosts dim zones — reveals weaker order concentration.
- `_on_gamma_changed` only calls `_render()`, skipping the heavier overlay recalculation.

### New: Mid-price path line (`analysis/liq_hm_window.py`)

- `Price` checkbox (default on) draws a white `PlotCurveItem` connecting `(bid+ask)/2`
  for every column (ZValue=8 — above heatmap, below detection markers).
- Per-column mid-price stored in `_mid_prices` list; synced with grid rolling and price
  range resets.  `None` entries render as `np.nan` (line breaks at missing data).
- `_calc_col_mid(snap)` extracted as a module-level pure function for testability.

### New: Depth-to-cursor annotation (`analysis/liq_hm_window.py`)

- Price label now shows the cumulative resting volume between the current spread and
  the cursor position:
  - `eat↑ N` — N shares of ask liquidity to consume to push price to cursor.
  - `eat↓ N` — N shares of bid liquidity to consume to push price to cursor.
  - `[spread]` — cursor is inside the bid-ask spread.
- Uses the most recent OB snapshot cached in `_latest_snap` (updated every tick).
- `_calc_depth_label(snap, best_bid, best_ask, target)` extracted as a pure function.

### New: Absorption bubble overlay (`analysis/liq_hm_window.py`, `analysis/orderflow_detect.py`)

- `Absorb` checkbox + `MinΔ:` spinbox (default 500) added to toolbar.
- `detect_absorption_bubbles(ticks, col_ts, mid_prices, col_secs, min_delta_vol)`:
  for each column, computes `delta = buy_vol − sell_vol` from tick data and compares
  the delta direction against the mid-price movement:
  - **Gold bubble** — aggressive buyers absorbed (delta > 0, price flat/down).
  - **Purple bubble** — aggressive sellers absorbed (delta < 0, price flat/up).
  - Bubble size (8–30 px) encodes the absorbed delta volume.
- `_AbsorbTickWorker(QThread)` loads `ticks.db` in the background; triggered every
  time a new column arrives.  Main thread is never blocked.

### Tests

- `tests/analysis/test_liq_hm.py` (new, 23 tests): gamma correction, mid-price
  calculation, and depth-to-cursor annotation — no Qt dependency.
- `tests/analysis/test_orderflow_detect.py` (13 new tests): `detect_absorption_bubbles`
  covering absorption/non-absorption cases, threshold filtering, None mid-price, multiple columns.
- Total: 92 tests, all passing.

---

## v0.9.1 — Stacked imbalance detection + overlay; scheduler/viewer reliability fixes (2026-06-02)

### New: Stacked imbalance detection (`analysis/orderflow_detect.py`)

- `detect_stacked_imbalance()`: flags N consecutive depth ranks where bid/ask volume ratio ≥
  threshold as a bullish zone, or ask/bid ≥ threshold as a bearish zone.
- Bid/ask levels are paired by depth rank (rank 0 = best bid vs best ask).  Missing side
  within `max_depth` ranks counts as 0 (infinite ratio), not truncated.
- `max_depth` parameter restricts analysis to top-of-book levels (default 10); deep-book
  orders beyond this rank are ignored as noise.
- 53 unit tests total (17 new covering stacked imbalance edge cases).

### New: Stacked imbalance overlay (`analysis/liq_hm_window.py`)

- **Blue vertical bar** = bullish stacked imbalance (bid dominates N consecutive depth levels).
- **Orange vertical bar** = bearish stacked imbalance (ask dominates N consecutive depth levels).
- Toolbar controls: **Imbalance** checkbox + **Lvl** (min consecutive levels, default 3) /
  **Ratio** (bid/ask threshold, default 3.0) / **Depth** (max ranks analysed, default 10) spinboxes.

### Enhancement: 3 m timeframe (`analysis/trade_viewer_qt.py`)

- `3m` added to `TIMEFRAME_MAP` and the TF combo; now available alongside 1m / 5m / 15m / 30m / 1h / 4h.

### Fix: LITE account spread lines (`analysis/trade_viewer_qt.py`)

- `_trigger_fetch` now polls `get_market_snapshot()` for real NBBO bid/ask prices; previously
  relied on OB snapshot data which is unavailable on LITE accounts.

### Fix: Viewer close hang (`analysis/trade_viewer_qt.py`, `analysis/liq_hm_window.py`)

- `closeEvent` now explicitly closes `_liq_hm_window` and `_dom_window` before the main
  window exits, preventing Qt from destroying widgets while their threads are still running.
- `LiqHmWindow.closeEvent` stops the per-tick timer and drains both `_SnapshotWorker` and
  `_BulkSnapshotWorker` QThreads before returning.

### Fix: Scheduler watchdog OB restart (`analysis/scheduler.py`)

- `elif → if` fix: OB collector restart was silently skipped whenever the tick collector
  was alive, because both checks shared the same `elif` chain.
- **Zombie OB detection**: if the OB process is alive but the DB has received no new writes
  for > 15 min, the watchdog force-restarts it.

### New: Scheduler autostart & Windows startup toggle (`analysis/scheduler.py`)

- On launch, if the market session is ACTIVE or STARTING SOON, collectors auto-start after a
  200 ms delay — no manual click needed.
- Windows startup toggle: registers / removes a `pythonw.exe` entry in `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`
  so the scheduler starts with Windows.

### Fix: DOM staleness indicator (`analysis/dom_window.py`)

- `_ts_lbl` turns red with `"STALE (Xm)"` when live data is > 60 s old, making stale feeds
  immediately visible.

---

## v0.9.0 — Heatmap pre-fill, profile Y-sync, OB stability fixes (2026-06-01)

### New: Heatmap historical pre-fill (`analysis/liq_hm_window.py`)

- On startup (or code switch), `LiqHmWindow` fetches the **last 5 distinct OB
  snapshots** from SQLite in a background `_BulkSnapshotWorker` thread before
  starting the normal per-tick timer.  Heatmap is no longer blank at open.
- Historical columns use the actual DB timestamps so the time axis is accurate.
- `_push_column()` accepts an optional `ts` parameter for pre-fill vs live use.
- `_reset_grid()` cancels any in-flight bulk worker and stops the timer; the
  `_needs_init` flag gates bulk-vs-single fetch in `set_live()`.
- `_on_max_cols_changed()` re-triggers `set_live(True)` after the grid reset so
  the new wider/narrower grid is also pre-filled.

### Fix: Spoof marker triangle orientation (`analysis/liq_hm_window.py`)

- Replaced PyQtGraph string symbols (`"t"`, `"t2"`) with explicit `QPainterPath`
  triangles — unambiguous across all PyQtGraph versions.
- **Bid spoof ▲** (apex at y = −0.5 = screen top): false buy pressure lures
  longs → marker points up.
- **Ask spoof ▼** (apex at y = +0.5 = screen bottom): false sell pressure lures
  shorts → marker points down.

### Enhancement: Crosshair labels brighter (`analysis/liq_hm_window.py`)

- Price and time labels changed from muted `#b0bec5` to white (`#ffffff`) with a
  semi-transparent dark fill so they read clearly over the heatmap image.
- Crosshair lines also brightened to white.

### Fix: Session volume profile Y-range drift (`analysis/trade_viewer_qt.py`)

- `_on_main_range_changed` now syncs `_profile_widget` Y range to the main
  chart's visible Y range on every pan/zoom — profile never drifts out of view.
- `_rebuild_session_profile()` also sets the profile Y range immediately from the
  main chart's current range (covers the first render before `_reset_view` fires).
- `poc_line` and `va_line` (`InfiniteLine` decorators) marked `ignoreBounds=True`
  so they no longer skew PyQtGraph's auto-range calculation.

### Fix: Chart view drift after code switch (`analysis/trade_viewer_qt.py`)

- `_reset_view` deferred via `QTimer.singleShot(0, ...)` so it fires after
  PyQtGraph's own deferred `updateAutoRange` calls (triggered by
  `prepareGeometryChange()` in each `set_data()`), guaranteeing our explicit
  range overrides auto-range instead of the reverse.
- `_reset_view` moved after `_rebuild_session_profile()` in `_render`.

### Fix: Live code switch / Stop→Connect reliability (`analysis/trade_viewer_qt.py`)

- `_live_code` tracks the actually subscribed code; `_stop_live` unsubscribes
  the correct code instead of the new (already updated) code field value.
- `_connect_opend` and the disconnect branch of `_on_connect_toggle` both discard
  any stuck `DataFetcher` (disconnect its signals, set to `None`) so
  `isRunning()` never blocks a fresh fetch after reconnect.
- `_last_chart_key` cleared on reconnect to force a view reset on next render.
- Code-change branch of `_trigger_fetch` returns after `_start_live()` to avoid
  concurrent `ctx.subscribe()` + `ctx.request_history_kline()` deadlock.

### Fix: OB collector WAL runaway & no-data recovery (`analysis/order_book_collector.py`, `feeds/order_book_store.py`)

- **Write rate-limit**: minimum 2 s gap per code (`_MIN_WRITE_INTERVAL`) prevents
  high-frequency pushes from growing the WAL unboundedly.
- **Prune**: `OrderBookStore.prune(keep=1000)` deletes old rows, keeping the most
  recent 1 000 rows per code; called every watchdog tick.
- **WAL checkpoint**: `PRAGMA wal_checkpoint(PASSIVE)` run every 10 watchdog
  ticks (`_CHECKPOINT_INTERVAL`) to keep the WAL file small.
- **Re-subscribe**: watchdog automatically calls `ctx.subscribe()` with
  `subscribe_push=True` after `timeout_minutes` of no data, then resets the
  `warned` flag so the next timeout triggers another retry.

### Minor: Logging cleanup & read_only support

- `tick_collector.py`: removed verbose total-row-count log at startup and exit.
- `tick_store.py`: `TickStore(read_only=True)` skips DDL to avoid RESERVED lock
  contention with the writer process.
- `config/schedule.json`: added `US.SOXS` to targets.

## v0.8.1 — Iceberg & spoof detection fixes (2026-06-01)

### Fix: Iceberg segment reset on level disappearance (`orderflow_detect.py`)

- A time gap > 1.5 × col_secs between consecutive snapshots at a price level
  now splits the history into independent segments; each segment runs a fresh
  state machine (running_peak / depleted reset).
- Breakthrough → reappearance correctly starts a new iceberg search rather than
  continuing the previous one.  Multiple segments at the same level each produce
  their own `(first_bar, last_bar, price, n_ref)` tuple → separate cyan segments.
- `col_secs` added as a parameter to `detect_icebergs`; passed from
  `_col_secs_spin` in `LiqHmWindow`.

### Fix: Spoof detection — execution proxy replaces missing tick data (`orderflow_detect.py`)

- Removed `raw_ticks` parameter (was always `[]` in the HM context, making the
  execution filter completely ineffective).
- Execution is now inferred from **spread movement**: if the best bid (BID order)
  fell below the price level, or the best ask (ASK order) rose above it, between
  appearance and disappearance, the order was consumed — not a spoof.
- `min_vol=0` auto-computes the threshold as the **median volume** of the most
  recent OB snapshot, adapting to each ticker's liquidity automatically.
- Each reappearance of a large order after a prior spoof/disappearance is treated
  as an independent new event with its own ▲/▼ marker.

## v0.8.0 — Liquidity Heatmap floating window (2026-06-01)

### New: Standalone Liquidity Heatmap window (`analysis/liq_hm_window.py`)

- `LiqHmWindow(QWidget)` — independent floating window showing resting order book
  depth as a price × time heatmap (X = wall-clock time, Y = price).
- Each column = one OB snapshot; columns scroll left as new data arrives.
- **Combined mode** (default): black → purple → amber → yellow hot colormap
  encodes total (bid + ask) resting volume per price level.
- **Bid/Ask mode**: teal = bid depth, red = ask depth, shown separately.
- **Best bid / ask lines**: teal and red dashed horizontal lines mark the current
  top-of-book spread (盘口) and update every tick.
- **Iceberg overlay**: cyan `--` segments mark price levels where resting volume
  repeatedly drops then refreshes — now correctly restricted to within 2 price
  bins of the best bid (bid side) or best ask (ask side).
- **Spoof overlay**: orange ▲/▼ triangles (size 15, white outline) mark large
  orders that appear and vanish without execution.
- **Crosshair**: local mouse hline + vline with price and time labels; vline also
  synced from main chart crosshair via `pin_timestamp()` in historical mode.
- **Legend bar**: dedicated row below toolbar showing colormap stages, best
  bid/ask line colors, and active overlay indicators.
- **⟲ Reset button**: restores zoom to full data range; double-click also resets.
- **Background polling**: `_SnapshotWorker(QThread)` fetches latest snapshot
  asynchronously — never blocks the UI thread.
- Immediate first tick on `set_live(True)` — heatmap populates within seconds.
- Standalone usage: `uv run analysis/liq_hm_window.py`

### Integration with `analysis/trade_viewer_qt.py`

- Replaced embedded heatmap ImageItems + iceberg/spoof overlays on the main chart
  with a single **Liquidity Heatmap** toggle button that opens/closes `LiqHmWindow`.
- Removed OB data loading from `DataFetcher.run()` — the 55 M-row DB query was
  blocking the fetcher thread and preventing chart rendering and stock switching.
- Crosshair sync: in historical mode, moving the cursor pins the heatmap vline
  to the matching column via `liq_hm_window.pin_timestamp(bar_ts)`.

### Fix: Iceberg detection proximity filter (`analysis/orderflow_detect.py`)

- **Bug**: previously detected icebergs at any depth in the book, including levels
  far from the spread where no executions occur — producing many false positives.
- **Fix 1**: group snapshots by `(side, price_bin)` instead of `price_bin` alone;
  mixing BID and ASK volumes at the same level was generating phantom drop/recover
  signals.
- **Fix 2**: only flag levels within `max_spread_bins=2` bins of the best bid
  (BID side) or best ask (ASK side) — passive orders deep in the book are never
  consumed and cannot produce genuine iceberg signals.

### Other

- `config/schedule.json`: added `order_book_enabled` flag and `remote_backup`
  config block (S3/Wasabi weekly snapshot).
- `scripts/check_db.py`: quick DB diagnostic (row count, codes, latest ts per code).

## v0.7.0 — DOM (Depth of Market) window (2026-05-31)

### New: Depth of Market window (`analysis/dom_window.py`)

- `DomWindow(QWidget)` — independent floating window showing resting order book
  bid/ask depth as vertical bar chart (price on X, volume on Y).
- Teal bars = bids (resting buy orders); red bars = asks (resting sell orders).
- Dashed vertical lines mark the best bid and best ask prices.
- **Depth selector**: 10 / 20 / 30 / 50 levels per side (combo box).
- **Live mode**: refreshes every 1 s from `db/order_book.db` (latest snapshot).
- **Historical mode**: crosshair-synced — moving the cursor in the main chart
  updates the DOM window to the order book snapshot closest to that bar's time.
- **Hover tooltip**: hover over any bar to see:
  - Side (BID / ASK) and price
  - Volume at that level
  - Cumulative volume from the best price to this level ("how much to eat through")
  - Number of levels from best to hovered price
- Status bar: live best bid/ask, total depth, and spread.
- Standalone usage: `uv run analysis/dom_window.py --code US.SNDK`

### Integration with `analysis/trade_viewer_qt.py`

- New **DOM** toggle button in the indicators toolbar (tb2, after Spoof controls).
- Clicking DOM opens/closes `DomWindow` as a separate floating window.
- Closing the DOM window unchecks the toolbar button automatically.
- Code, live/historical mode, and candle timeframe stay in sync with the main viewer
  on each data load (`set_code`, `set_live`, `set_timeframe`).

### New: Absorption detection (`analysis/orderflow_detect.py` + DOM window)

Detects price levels where large passive orders held against significant aggressive
flow within a single bar window.  Three conditions must all pass:

1. **Passive wall** ≥ `avg_tick_vol × Pass` (resting order large enough to matter)
2. **Aggressive volume** ≥ `avg_tick_vol × Act` (real pressure applied — split orders
   accumulate naturally, so fragmented aggression is captured equally)
3. **Hit ratio** = `agg_vol / pass_vol` ≥ `Hit%` (meaningful fraction was attempted)
4. Resting volume at window end > 0 (level still present = not broken through)

Window is bar-aligned: `[candle_start(now, tf), now]` in live mode;
`[time_key − tf, time_key]` in historical mode (moomoo time_key = bar end).

`avg_tick_vol` = session average volume per trade — adaptive to instrument
liquidity without manual calibration.

DOM toolbar controls: `[✓ Absorb]  Pass:[3.0]×  Act:[1.0]×  Hit:[30]%`

Display: gold outline = ASK absorption (sell wall held); blue outline = BID
absorption (buy wall held).  Hover tooltip shows aggressive vol, passive vol,
and hit ratio for flagged levels.

`tests/analysis/test_orderflow_detect.py`: 17 new tests for `detect_absorption`
covering edge cases, each threshold condition, split-order accumulation,
direction filtering, and simultaneous bid/ask detection (36 total, all pass).

---

## v0.6.0 — Scheduler: order book collector + remote backup (2026-05-31)

### New: Order Book Collector integration

- `analysis/scheduler.py`: new **Collectors** panel with an Order Book Collector
  toggle (default enabled). When the scheduler is running, `order_book_collector.py`
  starts and stops alongside `tick_collector.py` at session boundaries.
- Setting persisted to `config/schedule.json` as `order_book_enabled`.

### New: Remote Backup panel

- Cron-based upload of `ticks.db` and `order_book.db` to S3/Wasabi.
- UI fields: enable toggle, cron expression (default `0 20 * * 1-5`), S3 path,
  AWS profile, endpoint URL (blank = standard AWS S3).
- **Backup Now** button for immediate manual trigger.
- Uses `aws s3 sync` — skips files unchanged since last upload.
- Streams `aws s3 cp/sync` output to the log panel in real time; shows file size
  before upload starts.
- Profile `"default"` or blank omits `--profile` flag, allowing env-var auth.
- 600 s per-file timeout with background kill timer.
- Settings persisted to `config/schedule.json` under `remote_backup` key.

---

## v0.5.0 — Gap-fill filter (smc_v2.5) (2026-05-31)

### smc_v2.5 — Gap-fill filter (Step 5c)

- New `gap_fill_lookback` parameter (default 0 = off): scans the N LTF bars ending
  at (and including) the first FVG touch for an opening gap in the fill direction.
  Bear FVG: rejects if `open > prev_close × (1 + gap_fill_min_pct)`.
  Bull FVG: rejects if `open < prev_close × (1 - gap_fill_min_pct)`.
- New `gap_fill_min_pct` parameter (default 0.001): minimum gap size threshold.
- `label()` emits `gf{N}` tag when active.
- Rejection log reason: `gap_fill_filter` (added to `fvg_inspect._OUTCOME_META`).
- Validated against two NVDA losses (`e186dbcc` 2025-06-16, `8227aabd` 2025-09-18)
  — both bear FVGs opened with upward session gaps (+0.97% / +2.16%) and were losses.
- `fvg_inspect.py`: added `--gap-fill-lookback` and `--gap-fill-min-pct` CLI args.
- `config/backtest/cross_stock_grid_v3.json` + `soxl_grid_v2.json`: added
  `gap_fill_lookback: [0, 3, 5]` and `gap_fill_min_pct: [0.001]` to `param_grid`.

### Docs

- `doc/smc_v2.5_strategy.md`: new change note.
- `doc/smc_v2_strategy.md`: version timeline and quick-reference table updated.
- `strategy/smc/STRATEGY.md`: Step 5c and parameter reference added.
- `doc/FILE_INDEX.md`: new — index of all important files and update checklist.

---

## v0.4.1 — Docker HPC pipeline fixes (2026-05-31)

- `docker/entrypoint.sh`: results-dir detection now filters on `YYYYMMDD_*` pattern,
  preventing `backtest/results/checkpoints/` from being mistaken as the run output dir
  (caused uploads to go to `s3://.../results/checkpoints/` and DB named `backtest_checkpoints.duckdb`)
- `docker/entrypoint.sh`: always create a run-tagged local copy
  `db/backtest_<run_tag>.duckdb` on the bind-mounted volume after each run
- `backtest/engine.py`: `_algo_version()` checks `ALGO_VERSION` env var before
  `git describe`; fixes `smc_unknown` stamping in Docker where `.git/` is absent
- `docker/backtest.env.example`: document `ALGO_VERSION` setting

---

## smc_v2.4 — LTF trend-bar confirmation (2026-05-30)

- New `require_ltf_trend_bar` parameter (Step 6b): entry bar close must move in
  trend direction (`close > open` bull; `close < open` bear).  Looser alternative
  to `require_ltf_confirmation`; independent and combinable with it.
- `label()` emits `mb` tag when active, `ltf+mb` when combined with CHoCH+BOS filter.
- Rejection log reason: `ltf_trend_bar`.

---

## v0.4.0 — Order Flow Overlays (2026-05-30)

### New: Order book data pipeline
- `feeds/order_book_store.py` — SQLite WAL storage for resting order book snapshots
- `analysis/order_book_collector.py` — push-based `OrderBookHandlerBase` subscriber;
  writes every depth change to `order_book.db`; watchdog thread mirrors tick_collector design

### New: Liquidity Heatmap (`analysis/trade_viewer_qt.py`)
- Resting limit order concentration displayed as background image (z=-10, behind candles)
- Combined mode: black → purple → amber → yellow colormap
- Bid/Ask split mode: teal (bids) / red (asks) separately
- Toolbar controls: `Liq.HM: Show`, `Bid/Ask`, `Min.Vol:` spinbox

### New: Iceberg order detection
- `analysis/orderflow_detect.py::detect_icebergs()` — detects hidden large orders by
  scanning for repeated volume drop→recover cycles at the same price level
- Cyan horizontal line segments on the heatmap; brightness encodes refresh count
- Toolbar: `Iceberg` checkbox + `Min.Ref:` spinbox (default 3)

### New: Spoofing detection
- `analysis/orderflow_detect.py::detect_spoofs()` — detects large orders that appear
  then vanish without execution
  <!-- 2026-11-02: this line used to end "cross-references `ticks.db` to confirm
  non-fill". It never did. detect_spoofs reads the book only and uses a spread
  proxy (_spread_moved_through) to guess whether the level was executed. Left
  the entry itself alone -- it records what shipped -- but the claim had to go,
  because the same audit found 78% of depth drops in this book are cancels, so
  a detector that cannot tell a fill from a cancel is the whole question. -->
- BID spoof → orange ▲ (pushing price up); ASK spoof → orange ▼ (pushing down)
- Dotted orange duration line from order appearance to cancellation bar
- Toolbar: `Spoof` checkbox + `Max.Dur:` spinbox (default 30 s)

### Refactor + tests
- Detection logic extracted to `analysis/orderflow_detect.py` (no Qt dependency)
- `tests/analysis/test_orderflow_detect.py` — 19 unit tests covering both detectors

---

## Trade Viewer Qt (2026-05-29)

### New viewer: `analysis/trade_viewer_qt.py`

Full rewrite of the chart tool using **PyQt6 + PyQtGraph**, replacing the
Matplotlib/Tkinter-based `trade_viewer.py`.  Key improvements: native GPU
rendering, smooth zoom/pan, and a richer panel layout.

**Launch:**
```bash
uv run main.py trade_viewer_qt                              # Live mode
uv run main.py trade_viewer_qt --code US.NVDA --tf 15m
uv run main.py trade_viewer_qt --mode Historical --date 2026-05-15
```

**Panels:**
- Candlestick with per-bin tick heatmap colouring (gold = buy pressure,
  purple = sell pressure) and Delta Δ annotations per candle.
- EMA overlays (20 / 50 / 200), each independently toggleable.
- BOS / CHoCH structure markers + FVG zone overlays + Order Block overlays
  (regular / mitigation / breaker subtypes).
- MAVOL subplot (volume bars + 20-period volume MA).
- KD channel spread subplot (bull / bear / flat colour-coded).
- Session Vol Profile panel (right side): POC + Value Area; 1D / 3D / 1W
  date-range selector anchored to the rightmost visible bar.
- Single-candle Tick Profile (hover to reveal, S/M/L size filter).
- Full-panel crosshair sync + non-clipping OHLCV tooltip.
- Session filter checkboxes: Pre / Regular / Post / Night.
- Trade Review mode: enter a Trade ID → jump to entry bar, show HTF
  FVG + BOS context, entry/exit/SL/TP markers.
- Colour scheme toggle: 🔴涨🟢跌 (CN) / 🟢涨🔴跌 (US).

**`main.py` dispatch fix:** `main()` and `_parse_args()` now accept an
optional `argv` parameter so the unified `main.py` entry point can forward
leftover CLI args correctly (`uv run main.py trade_viewer_qt --code US.NVDA`
no longer raises `TypeError`).

The old `trade_viewer.py` (Matplotlib) is kept as legacy and remains
accessible via `uv run main.py trade_viewer`.

---

## smc_v2.3 (2026-05-29) — patched 2026-05-29

### Bug fixes (post-release, tag moved to HEAD)

- **`detect_fvg` default `require_displacement=True` → `False`**: The parameter
  was accidentally left as `True`, silently filtering all FVGs unless a
  displacement candle was present — independent of `params.displacement_required`.
  Backtest engine now passes `require_displacement=params.displacement_required`
  explicitly.  Previously all v2.3 backtests produced 0 trades due to this bug.

- **`compare_versions._run_one` used `result.to_summary_dict()`**: Correct
  method is `result.summary_dict()`.  Caused every worker to fail silently with
  AttributeError and report 0 for all metrics.

- **`trade_viewer_qt` overlays (FVG / OB / BOS) invisible**: Three separate bugs:
  (1) BOS/OB signals used warmup-relative indices but the chart x-axis uses
  full-df indices — items were drawn off-screen to the far left.
  (2) `detect_fvg` called with `require_displacement=True`, hiding most FVGs.
  (3) BOS rendering capped at the last 8 signals — increased to show all warmup
  signals.  Also increased `_BOS_MAX_SPAN` / `_TREND_WINDOW` to viewer-appropriate
  values so structure spanning the full visible window is detected.

---

## smc_v2.3 (2026-05-29)

### Market Structure — `determine_trend` veto rule

**Old behaviour** (smc_v2.2): A CHoCH set `consecutive = 0`, requiring at least
one same-direction BOS in the rolling window before the trend was confirmed.
This was too strict and suppressed valid entries when no confirming BOS had yet
appeared.

**New behaviour**: CHoCH immediately confirms the trend (`consecutive = 1`), but
any BOS in the *opposite* direction that appears **after** the last CHoCH vetoes
the trend → `determine_trend` returns `None`.  This correctly rejects the
`[CHoCH bear, BOS bull]` pattern (market reclaimed the structural level) while
allowing clean CHoCH-only setups.

### Market Structure — BOS scan boundary fix (`detect_bos_choch`)

The inner break-scan now starts at the current swing bar itself (`sw["idx"]`,
inclusive) and stops before the next swing of the same kind.  Previously the scan
started at `sw["idx"] + 1`, which caused the scan to skip the swing bar even when
its close already exceeded the prior-swing wick — resulting in a BOS line drawn to
a lower, later bar that visually crossed over the obvious structural high.

### Backtest — per-stock output subdirectories

Each stock's log, CSV, PNG and HTML report are now written to a dedicated
subdirectory `<run_dir>/<CODE_slug>/` (e.g. `results/…/US_NVDA/`) instead of all
files landing flat in the run root.

### Backtest — self-contained HTML reports

`report.py` now embeds the full Plotly JS bundle inline (`get_plotlyjs()`) instead
of a CDN `<script>` tag.  Reports open correctly in air-gapped / restricted
networks and do not require an internet connection.  File size increases by ~3 MB.

### Backtest — UTF-8 config loading on Windows

`_load_json_config` in `run.py` now opens JSON files with `encoding="utf-8"`,
fixing a `UnicodeDecodeError` on Windows (GBK default locale) when config files
contain non-ASCII characters.

### Backtest — infinite `profit_factor` guard

`_cap_inf_pf()` in `report.py` replaces `float("inf")` in the
`profit_factor` column with the largest finite value before passing the DataFrame
to stats functions, preventing `RuntimeWarning: invalid value encountered in double_scalars`.

---

## smc_v2.2 (2026-05-25)

### Backtest — config refactor

- Backtest configs moved to `config/backtest/` with version-suffix filenames.
- Per-stock parameter grids extracted from `run.py` into config JSON
  (`param_grid` field); `--mu` flag removed.

### Strategy — `kd_sl_fallback`, direction-mismatch logging, screener dollar volume

- `kd_sl_fallback`: when `True`, the KD slow-channel `lo2`/`up2` boundary is used
  as a fallback SL/TP anchor when swing-based levels are missing or exceed `max_sl_pct`.
- FVG events whose direction differs from the current trend are now logged as
  `"direction_mismatch"` in `fvg_inspect` rejection output.
- `screener.py`: dollar volume filter added to surface only liquid symbols.

---

## v0.2.0 (2026-05-25)

### SMC Detection Fixes

- **CHoCH detection bug fix** (`market_structure.py`): `trend_started_at` now resets to the
  reference-swing index (`from_idx`) instead of the break bar. Swings formed between the
  reference swing and the break bar remain valid reference points in the new trend context.
  This fixes missed CHoCH signals such as SNDK 15m 2026-05-22 16:00.
- **Session-aware BOS/CHoCH filtering**: added `_session_key()` helper that classifies each
  bar into `pre / regular / post` within the same calendar date. `max_session_gap=0` now
  correctly prevents cross-session breaks even when pre-market and regular bars share the
  same date string.
- **`max_session_gap` stored in `config/chart.json`**: per-TF defaults (`0` for intraday
  TFs ≤ 30m, `null` for 1h+) so the parameter is not forgotten between sessions.
- **Natural-time calibration** for `_BOS_MAX_SPAN` and `_TREND_WINDOW` in `trade_viewer.py`:
  mapped to trading-equivalent bar counts (1m/3m/5m → 1 h, 15m → 1 trading day, etc.)
  instead of a fixed bar count.

### Trade Viewer — Profile Range Selector

- **New `Range` radio buttons** in the toolbar (`1D / 3D / 1W`): select the date range
  over which the POC and VA are computed, independently of the viewport scroll position.
- Profile anchors to the **rightmost visible bar's date** and updates automatically on scroll.
- The session filter (Regular / Pre / Post / Night) stacks on top of the range filter.
- **Fetch window extended to 8 calendar days** so `3D` and `1W` ranges always have
  sufficient data. (For 1m charts the API `max_count=2000` cap still applies; the anchor
  date's candles are always included.)

---

## v0.1.0 (baseline)

### Trade Viewer

- Hybrid volume profile (tick data + OHLCV estimate) with POC and Value Area overlay.
- Session filter checkboxes (Regular / Pre / Post / Night) with zoom-responsive rebuild.
- Neutral-order checkbox; adaptive tight y-axis on profile and tick panels.
- BOS / CHoCH overlay with `max_span_bars` and `trend_window` tuning.
- FVG and Order Block overlays.
- KD channel trend overlay.
- Trade Review mode: load a backtest or live trade by UUID; renders HTF context + LTF entry.

### Backtest Engine

- Multi-process runner with checkpoint/resume and DuckDB persistence.
- Random parameter search and exhaustive grid search (`--grid`).
- Sharpe / Sortino / trade-count stats; versioned results folders.
- `ALGO_VERSION` derived from git tag; `migrate_algo_version.py` for re-tagging.
- FVG stored in trades DB; `fvg_inspect` audit tool.
- Adaptive KD segmentation, ATR-normalised momentum filter.

### Strategy (`strategy/smc/`)

- `market_structure.py`: swing detection, BOS/CHoCH, CHoCH displacement filter.
- `fvg.py`: Fair Value Gap detection.
- `order_blocks.py`: Order Block detection.
- `kd_trend.py`: KD channel trend detector.
