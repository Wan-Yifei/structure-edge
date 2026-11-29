# 期权逐笔采集：第一场怎么跑

**原文写于 2026-11-23（周一），标的 SOXL。**

> ## 2026-11-29 更新：这份手册还能用,但有三处会骗人
>
> **下一个「第一场」是 2026-11-30 的 SPY。**原文里的具体数字是 SOXL 那场的,
> 照抄会读错:
>
> **一、`subscribed N of 200` 现在是 `of 100`。**200 曾被当成账户给的合约上限,
> 它不是 —— 账户额度的单位是**期权链**(同标的同到期日,全行权价+双边算一条),
> 200 条,两个标的 ×8 个到期日只花 16 条。**合约数厂商根本不限**,现在每个标的
> 100 个合约是我们自己定的本地上限(`option_window.quota`)。所以下面所有
> 「of 200」请读成「of 你自己的 --quota」,「掉到 150 以下」请读成
> 「掉到你 quota 的 75% 以下」。详见 CHANGELOG v0.107.0。
>
> **二、`DATA RECEIVED` 不是「推送通了」的证据。**原文说它开盘一分钟内必须出现 ——
> 它**一定会**出现,因为**订阅后的回补走同一个 handler**。实测 2026-11-27 07:30:04,
> 订阅后四秒,一条 **2026-11-25 16:10** 的陈年成交从这里进来。
> 同一个回补还永久满足了 `check_not_blind` 的 `ticks > 0` 守卫,所以
> **全日志里 `NO PRINTS` 出现过 0 次,而且不会为「整天没成交的标的」出现**。
>
> 要确认这一场的 tape 真的开始了,查当场自己的第一笔:
> ```sql
> SELECT MIN(t.ts) FROM option_ticks t JOIN option_contracts c ON c.code = t.code
>  WHERE c.underlying = 'US.SPY' AND substr(t.ts,1,10) = '2026-11-30';
> ```
> 已测基准:QQQ 07:30:01–07:30:02,SOXL 恒为 09:30:00(它盘前不成交)。
> **SPY 未测。**
>
> **三、那次 210 → 60 仍然没有解释,但它不是配额。**链额度两个标的只用 16/200,
> 挤出不可能来自配额。原文把它当成「订阅被踢」的证据,现在它的状态是
> **UNEXPLAINED** —— 真遇到短缺,查传输、查退市合约,**不要去降 `--quota`**,
> 那只会采得更少并把问题盖住。
>
> **新增一行可看的遥测**:`own_option_used=N our_chains=M other_chains=K`。
> 其中 `our_chains` 是本采集器持有的链数,正常应当等于 `own_option_used`。
> 还有一行只打一次的 `unit guard: sharp arm live` 或 `WEAK ARM ONLY`,
> 它告诉你单位护栏实际在用哪条判据。

这一场的目的不是"开始采数据"，是**回答六个今天不存在的数**。整合进 scheduler
的每一个参数都要用到它们，照猜的值写完明天重写，比等一天贵。

> **期权逐笔事后补不回来。** `get_rt_ticker` 每合约上限 1000 笔 —— 活跃合约约
> 25 分钟。这一场漏了就是漏了。

---

## 开盘前必须做的三件事

Windows 计划任务已经取消了，**全部走 scheduler**。所以 09:15 什么都不会发生，
除非下面三件都做了：

| # | 做什么 | 怎么确认 |
|---|---|---|
| 1 | **重启 scheduler** | 日志里 `Scheduler started.  v0.97.x` 的时间戳是重启之后的 |
| 2 | **勾上 Option tape 勾选框** | 面板右侧状态灯从 `off` 变成 `outside window` |
| 3 | **确认 Start 已按下** | `■ Stop` 可点、`▶ Start Scheduler` 变灰 |

**第 1 条不能省。** 11-22 23:13 之后改了 `_tail_opt_proc`（后台线程直接碰 Tk
控件 → 日志会**静默停止**，而停掉的正好是这一场要看的全部输出）和 Start 门控。
跑着旧代码的 scheduler 这两条都没有。

**第 3 条是新行为**：`active = _collector_running and 窗口开着`。按 Stop 之后
期权采集器也会停——否则 Stop 会留下一个屏幕上没有任何东西交代的进程。

---

### 开盘前再确认一次：OpenD 上只剩该在的东西

```bash
powershell -NoProfile -Command "Get-NetTCPConnection -RemotePort 11111 -State Established | ForEach-Object { \$p = Get-CimInstance Win32_Process -Filter \"ProcessId=\$(\$_.OwningProcess)\"; \"\$(\$_.OwningProcess)  \$(\$p.CommandLine)\" }"
```

应该**只有** `tick_collector.py` 和 `order_book_collector.py` 两条。多出来的
每一条都在和期权采集器抢同一个账户的订阅额度。

**已经发生过一次**：两个跑完但没退出的 pytest 全套各自挂着一个 quote
context，孤儿状态（父进程早没了），活了五十分钟。全套里的 GUI 测试会构造
`TradeViewerQt`，那是会订阅的。

**所以：09:15–16:25 之间不要跑全套。** `telemetry: subscribed N of <quota>` 是
今天的头号指标，多一个 quote context，那行读数就解释不了。

---

## 时间表（美东，本机时区就是 ET）

全自动，不需要手动介入。

| 时刻 | 发生什么 | 在哪看 |
|---|---|---|
| **09:15** | scheduler 拉起采集器 | 状态灯 → `running pid NNNNN`；日志 `[opt] ...` |
| 09:30 | 开盘 | 日志里 `[opt] ... DATA RECEIVED` |
| 全天 | 每约 30 分钟一行 `telemetry:` | 日志 |
| **16:25** | 窗口关闭，scheduler 发 CTRL_BREAK | 日志 `[opt] window closed`、`Option collector stopped cleanly` |
| **16:50** | 对账（独立进程） | 日志 `[opt-reconcile] coverage ...` |

**为什么 09:15 而不是 09:35**：开盘后头五分钟的流量最重，尤其在周五 −31.8%
之后。代价是选合约时 `last_price` 还是周五收盘价（30.88，而夜盘已到 35+），
但 ±80% 的窗口是 $6.18–$55.58，宽到覆盖所有会成交的行权价 —— 排序可能略偏，
窗口不会漏。

**为什么 16:50 而不是收盘即跑**：**5.6% 的笔数、7.8% 的张数在 16:00 之后**
（迟报，拖到约 16:15），券商的当日 `volume` 那之前没结清。跑太早比率会读错。

**为什么是 CTRL_BREAK 而不是 terminate()**：Windows 上 `terminate()` 调
`TerminateProcess`，**不走 handler 也不走 `finally`** —— 退订、对账、prune、
WAL checkpoint 全部跳过。CTRL_BREAK 能到达，前提是子进程用
`CREATE_NEW_PROCESS_GROUP` 起（漏了这个 flag，事件会打回 scheduler 自己，
实测把它和两个正股采集器一起打死）。

对账**跑两次**，故意的：采集器退出时一次（即时反馈），16:50 的 cron 一次
（兜底）。采集器崩了、被杀了、压根没启动时，只有后者会跑——而那恰恰是最需要
对账的情形。`INSERT OR REPLACE` 保证不写重。

---

## 它没起来怎么办（兜底）

09:15 过了状态灯还是 `outside window` 或 `in window, not running`，就手动跑：

```bash
uv run analysis/option_tick_collector.py --code US.SOXL
```

这会开一个可见控制台。**收工时在那个窗口里按 Ctrl-C，不要点叉** —— SIGINT
能跑到清理代码，关窗口不能。然后：

```bash
uv run analysis/option_tick_collector.py --code US.SOXL --reconcile-only
```

手动起的那份和 scheduler 不会打架：`single_instance` 锁在选合约**之前**，
后到的八秒内就退出，一次 `get_option_chain` 都不烧。但 scheduler 到 16:25
杀不掉它（它手上的 `_opt_proc` 是那个失败者），所以手动起的就得手动停。

---

## 盯什么

控制台里三类行：

```
DATA RECEIVED  US.SOXL261127C33000  ts=...  px=...  vol=...  BUY
    ！不是活性信号。回补走同一个 handler，所以订阅后几秒内它一定出现，
      哪怕那笔成交是两场之前的（实测 11-27 07:30:04 收到 11-25 16:10 的）。
      看 ts 是不是今天；要确认 tape 真开了，用顶部那条 MIN(ts) 查询。

telemetry: subscribed 100 of 100 requested  option_used=16 option_remain=184
           own_option_used=8 our_chains=8 other_chains=8
    ★ 最关键的一行。N 掉下去 = 订阅被踢。
      option_used 的单位是链不是合约：两个标的各 8 个到期日 = 16。
      读到接近合约数（100）就是单位变了，护栏会自己喊。
      周日探测见过 210 → 60（加订第二个标的之后），但同一轮里
      unsubscribe_all 也没生效、数字还会自己衰减，所以分不清是真踢了
      还是收市时的脏读。这一场是唯一能分清的机会。

telemetry: greeks lag min  p50=... p90=... p99=... max=...
    ★ 盘中 now − update_time 的分布。收盘后的快照只给排序不给绝对值。
      这个数决定 delta 能错多少，进而决定采样频率该是多少。
```

---

## 收盘后记下这六个数

| # | 数 | 从哪读 | 它决定什么 |
|---|---|---|---|
| 1 | 覆盖率 % | 对账输出 | 这一场的数据能不能用 |
| 2 | `subscribed N of <quota>` 全天最低值 | telemetry 行 | 单标的 / 多标的；要不要做订阅自检 |
| 3 | greeks lag 的 p50 / p90 | **不要用 telemetry 那行**，用下面的 SQL | 采样频率、以及陈旧 delta 的修正要不要做 |
| 4 | ticks/min，以及**最长无成交间隔** | telemetry 行 + `option_ticks` | 僵尸判定阈值 |
| 5 | 两张表的行数、文件大小 | `option_ticks` / `option_greeks` | 保留期、eps 要不要调 |
| 6 | `dropped` / `snap_fail` / `handler_err` | 退出时的 session totals | 有没有静默丢数据 |

现成的查询：

```bash
uv run python -c "
import sqlite3
c = sqlite3.connect('db/option_ticks.db')
for q, lbl in [
    (\"select count(*), sum(volume) from option_ticks where substr(ts,1,10)='2026-11-23'\", 'ticks / contracts'),
    (\"select count(*) from option_greeks where substr(ts,1,10)='2026-11-23'\", 'greeks rows'),
    (\"select count(*) from option_greeks where nogreeks=1 and substr(ts,1,10)='2026-11-23'\", 'rows with no greeks'),
]:
    print(f'{lbl:22}', c.execute(q).fetchone())
print('coverage:', c.execute(
    \"select count(*), sum(our_vol), sum(feed_vol) from option_coverage where session='2026-11-23'\").fetchone())
print('longest gap between prints (minutes):', c.execute('''
    select max(gap) from (
      select (julianday(ts) - julianday(lag(ts) over (order by ts))) * 1440 as gap
      from option_ticks where substr(ts,1,10)='2026-11-23')''').fetchone())
"
```

### greeks 滞后要用这个查，不要用 telemetry 那一行

telemetry 读的是写缓存，**最多高估一个心跳（300 秒），而且偏差正好落在活跃
合约那一端** —— 真实滞后一分钟的合约可能被报成六分钟。它只能看方向。

无偏的数在库里：对**真正发生变化的行**（排除纯心跳行），`ts − upd` 就是那一刻
的滞后。

```bash
uv run python -c "
import sqlite3
c = sqlite3.connect('db/option_ticks.db')
rows = c.execute('''
  WITH g AS (
    SELECT code, ts, upd, delta, oi,
           LAG(delta) OVER (PARTITION BY code ORDER BY ts) pd,
           LAG(oi)    OVER (PARTITION BY code ORDER BY ts) po
    FROM option_greeks
    WHERE substr(ts,1,10)='2026-11-23' AND nogreeks=0 AND upd<>'')
  SELECT (julianday(ts)-julianday(upd))*1440 FROM g
  WHERE pd IS NULL OR delta<>pd OR oi<>po''').fetchall()
v = sorted(r[0] for r in rows if r[0] is not None)
q = lambda p: v[min(len(v)-1, int(p*len(v)))]
print(f'n={len(v)}  p50={q(.5):.2f}  p90={q(.9):.2f}  p99={q(.99):.2f}  max={v[-1]:.2f} min')
"
```

---

## 出事了怎么办

| 症状 | 判断 | 动作 |
|---|---|---|
| 开盘一分钟没有 `DATA RECEIVED` | **先查库再下判断** | 见下面那段。**不要先重起** |
| `subscribed N of <quota>` 里 N 在掉，但 N ≥ quota 的 75% | 订阅在被踢 | **记录 15 分钟**，然后重起一次看会不会再掉。衰减曲线看更久没有新信息，而「只掉过一次」和「总是会掉」是两回事 |
| N 掉到 **quota 的 75% 以下** | 已经在丢数据 | **立刻重起**，别等满 15 分钟 |
| `handler_err` 在涨 | 处理器在抛异常 | 控制台里有前 5 次的 traceback，抄下来 |
| 对账报 `NOT COMPARABLE` | 日期对不上 | `--session 2026-11-23` 显式指定 |
| 对账报 `caught NOTHING` 的合约很多 | 订阅掉了 | 这一场的数据作废，但**这个结论本身就是收获** |

### 「没有 DATA RECEIVED」不等于没在采

**这一条是用代价换来的。** 开发时有过一个 bug：handler 里一句
`time.time()` 因为导入遮蔽抛了 `AttributeError`，被 try/except 接住。
症状是 `DATA RECEIVED` 永远不打印、telemetry 永远报 `0 ticks = 0.0/min`
—— **而数据库一直在正常写入**，因为落库发生在抛异常之前。

按「没有 DATA RECEIVED → 推送没通 → 重起」处理，会去重启一个完全健康的
采集器，甚至可能得出「200 路订阅根本不工作」的错误结论。

**所以先查库，别信日志：**

```bash
uv run python -c "
import sqlite3; c = sqlite3.connect('db/option_ticks.db')
print(c.execute(\"select count(*), max(ts) from option_ticks where substr(ts,1,10)='2026-11-23'\").fetchone())
"
```

- **行数在涨** → 采集器是好的，坏的是计数器/日志。**不要重起**，记下来收盘后查。
- **行数是 0 且不动** → 推送真的没通。Ctrl-C 重起一次。还不行就记下来，
  **不要反复重起** —— 每次重起要跑 6–8 次 `get_option_chain`，会撞限流。

**一条提醒：** 周日探测时在 OpenD 上留下过几路 SOXL/QQQ 期权订阅，显式退订
没生效（数字自己从 130 衰减到 30）。周一起采集器时如果看到订阅数不对，先想到
这件事，重启 OpenD 可以清掉。

---

## 这一场之后才做的事

1. **指标**（期权版 CVD）—— 覆盖率站不住的话写了也白写
2. **接进 scheduler** —— 必须用 cron 机制（`09:15 起 / 16:25 停 / 16:45 对账`），
   **不能挂会话状态机**：实测那个状态机一天 24 小时没有空档，挂上去的采集器
   永远不会被停、因此**永远不会重选合约**，周五还握着周一的近月，而那个近月
   已经到期了
3. 采样频率 / eps / 保留期按第 3、5 两个数调
