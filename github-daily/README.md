# GitHub 趋势日报 · 每日任务

把 GitHub Trending 变成每个工作日 08:00 自动跑一次的日报任务，并把「与上一次的差异」放进日报和对话里。

渲染层是上游脚本的**分支**（`render/`），已按本地需求改过；上游原始副本留在 `../github-trending-daily/` 只作参考，运行时不读它。

---

## 目录

```
github-daily/
├── render/                 渲染层（上游分支，可自由改）
│   ├── fetch_trending.py   抓取日/周/月榜（url 已在源头拼对，星数支持 k/m 缩写）
│   ├── build_report.py     渲染 HTML：卡片两行版式、近N日新增、转义、黑名单/关注/差异/同步区块
│   └── assets/
│       └── report_template.html   版式与全部 CSS/JS（改样式只改这里）
├── requirements.txt        运行时依赖
├── scripts/
│   ├── run_daily.py        编排：校验 → 抓取 → 派生数据 → 渲染 → 差异 → 交付状态
│   ├── state_store.py      唯一名单状态机：watch/block/undo、冲突、三方同步
│   ├── local_server.py     本地按钮服务 v2：落盘、合并重绘、离线补同步
│   ├── candidate_trial.py  R2 候选补位试验（默认关闭）与曝光记录
│   ├── watch_tracking.py   R3 关注事实的时间基线与待复核队列
│   └── discover.py         拓展来源原始采集（保留本次候选池）
├── vendor/bs4/             内置最小 BeautifulSoup（本机装不了 bs4）
├── data/
│   ├── annotations.json    注解缓存（owner/name → intro/tags），跨天累积、只增不减
│   ├── blacklist.json      屏蔽名单的兼容视图（权威状态见 list_state.json）
│   ├── watchlist.json      关注名单的兼容视图；note/changes 仍由助手直接写这里
│   ├── list_state.json     R1 权威名单状态、revision 与操作日志（首次写操作生成）
│   ├── watch_state.json    R3 上次上三榜/上次出现/上次成功核实的基线
│   ├── exposure_history.json R2 每个成功发布日的最终展示集合与 A/B 本地计数
│   ├── settings.json       R2 本地开关（缺省关闭）
│   ├── run_status.json     最近一次尝试与最近一次成功交付的状态
│   ├── watch_facts.json    关注项目的更新事实缓存（当天复用，避免重复打 API）
│   ├── render_context.json 交给渲染层的完整上下文（快照 + 名单 + 统计 + 差异）
│   ├── last_raw.json       最近一次抓取结果，同时是下一次的对比基线
│   ├── snapshots/          每次运行的存档（YYYYMMDD-HHMMSS.json）
│   ├── diff/               差异：<日期>.md、latest.md、latest.html、latest.json
│   ├── reports/            每日日报（<日期>.html）
│   ├── stats.csv           累计进榜统计（仓库 × 日/周/月榜次数）
│   └── latest.html         最新日报固定路径，直接打开就能看
└── tests/
    ├── selftest_diff.py    差异算法自测（构造数据，验证四类变化都能识别）
    ├── selftest_output.py  交付自检（结构、链接、注解、写作规范、差异注入等）
    └── selftest_r0123.py   R0–R3 隔离回归（只用合成数据和临时目录）
```

## 渲染层改了什么

| 改动 | 原来（上游） | 现在 |
| --- | --- | --- |
| url 拼接 | `BASE + href` 拼成 `github.com/trending/o/r`（404），下游再修正 | 源头拼 `github.com/o/r` |
| 星数解析 | 只认 `1,234`，遇到 `1.2k` 会算成 12 | 支持 `k/m` 缩写 |
| 卡片版式 | 项目名和语言同一行 | 名字独占第一行，`card-sub` 第二行放语言/按钮 |
| 期星口径 | 固定用 GitHub 的「今日/本周/本月」 | 日榜优先用 `star_3d` 渲染「近N日 +X」，周/月榜保持 GitHub 口径 |
| 文案转义 | intro / takeaway / lead 原样插入 | 统一 `html.escape` |

`run_daily.py` 不再做 HTML 字符串手术，只负责：抓取 → 算派生数据（`star_3d` 等）→ 组装 `render_context.json` → 调渲染层 → 发布。徽标、☆/× 按钮、黑名单折叠、关注动态、差异区块、名单同步都由渲染层一次出页面。

## 依赖

```bash
python -m pip install -r github-daily\requirements.txt
```

- `requests`：抓取 + GitHub API
- `beautifulsoup4`：解析 Trending 页面；装不上时 `run_daily.py` 会自动把 `vendor/bs4`（极简实现，只覆盖用到的 5 个选择器）加进子进程的 `PYTHONPATH`

## 三条命令

```bash
# 1. 完整跑一次：抓取 + 渲染 + 与上次对比（每日任务用的就是这条）
python github-daily\scripts\run_daily.py

# 2. 补完注解后重渲染，不重新抓取
python github-daily\scripts\run_daily.py --no-fetch

# 3. 只看最近一次的差异，不抓取不渲染
python github-daily\scripts\run_daily.py --only-diff

# 4. 黑名单：加 / 移除 / 查看（加完会自动重渲染，不用再抓一次）
python github-daily\scripts\run_daily.py --block owner/name
python github-daily\scripts\run_daily.py --unblock owner/name
python github-daily\scripts\run_daily.py --list-blocked

# 5. 关注名单：加 / 移除 / 查看
python github-daily\scripts\run_daily.py --watch owner/name
python github-daily\scripts\run_daily.py --unwatch owner/name
python github-daily\scripts\run_daily.py --list-watched
```

## 排序规则

每个板块（今日/本周/本月）里卡片顺序是：

```
新进榜（历史上首次出现） → 重回榜（掉过又回来） → 其余（保持原榜名次）
```

所以当天真正的新项目永远在板块最前面，往下才是常客。组内仍按原榜单名次排，不会打乱相对顺序。

卡片版式：**第一行只有项目名**；第二行是徽标（新进榜/重回榜/已关注）、语言标签、☆ / × 按钮；再往下依次是简介、技术标签、星数与累计上榜次数。

### 卡片上的星数口径

| 数字 | 来源 | 窗口 |
| --- | --- | --- |
| **近3日 +N**（日榜卡片） | 本地快照相减：当前总星 − 3 天前那次抓取的总星 | 取离「今天−3 天」最近的一次快照，实际 2–4 天时仍标「近3日」（`title` 里写明基线日期） |
| 本周 +N / 本月 +N（周/月榜卡片） | GitHub Trending 页面文案原样 | GitHub 自己的 7 / 30 天滚动统计 |
| `12,345 星` | 页面 `/stargazers` 链接文本 | 抓取那一刻的总星数 |

日榜改成「近3日」是为了压掉单日波动：一个项目某天暴涨或某天几乎不动，三天窗口更能看出真实热度。今天才首次进榜、没有基线的项目，仍显示 GitHub 的「今日 +N」，并用 `title` 说明原因。

> 注意：差异模块里的「星数 +N」是**两次运行之间**的差（周一就是三天累计），和卡片上的「近3日」在基线不同时会不一样——前者对比上次运行，后者对比三天前那天。

## 黑名单

三种加法：

1. **卡片右上角的圆形 ×**：优先走本地按钮服务（见下节），**确认写入后**才改变名单；服务没在运行时只进入本浏览器的待同步区，并明确标出尚未落盘，不会假装已永久屏蔽。
2. `python github-daily\scripts\run_daily.py --block owner/name`：写进 `data/blacklist.json` 并立即重渲染。
3. 直接告诉我「屏蔽 xxx」，我用上面两条命令之一处理。

被屏蔽的仓库：

- 不出现在任何板块的卡片里（也就不再占版面）
- 只在所属板块**末尾**以折叠列表保留名字（默认收起，和差异区块一样的交互），点开仍可跳 GitHub
- 差异区块里也不再提它（掉榜/排名/星数噪声一并过滤）
- `进榜统计.csv` 仍保留历史计数，只是多一列「已屏蔽」标记为「是」——统计是事实，不该被屏蔽改掉
- `--unblock` 解除后下次渲染即恢复卡片

同一台浏览器离线点过的操作会保存在 localStorage 待同步区；只有确认写入状态机后才对后续日报生效。服务恢复后的合并规则见下文 R1。

## 本地按钮服务（让 × / ☆ 真正一键生效）

静态 HTML 不能直接写磁盘，这是浏览器沙箱的硬限制，所以另起了一个只监听本机的小服务：

```bash
python github-daily\scripts\local_server.py            # 默认 127.0.0.1:8765
python github-daily\scripts\local_server.py --port 8790
```

- 报告里的 × / ☆ / 撤销 / 待同步批次走本地服务 v2（`/action`、`/batch`、`/state`，兼容旧 `/add`；处理了 `file://` 的 `Origin: null` CORS）
- 服务通过唯一状态机原子落盘，再由合并协调器跑 `--no-fetch` 重绘；同仓所有卡片、计数、末尾列表和同步基线一起更新
- **每次生成日报时自动检查**：服务没在跑就后台拉起（独立进程，不阻塞本次日报），日志里会打印「本地按钮服务：已在运行 / 已自动启动」
- 不想让它自动起：`python github-daily\scripts\run_daily.py --no-server`
- 服务输出写到 `data/local_server.log`；换端口用 `--port` 或环境变量 `GITHUB_DAILY_SERVER_PORT`
- 服务不在时操作只暂存在当前浏览器，状态栏可复制命令或恢复后“确认写入待同步操作”；关闭页面前能看到最后一次点击有没有落盘
- 名单状态、revision 和操作日志在 `github-daily/data/list_state.json`，`blacklist.json` / `watchlist.json` 同步写成兼容视图；服务挂了不影响第二天 08:00 的定时任务
- 只监听 `127.0.0.1`；动作限 watch / block / unwatch / unblock / resolve / undo 及纯外链 mute，仓库名做格式校验；不要改成监听 `0.0.0.0`

## 关注名单

和黑名单相反：关注的项目**照常显示卡片**，但每次它重新上榜时，会在该板块末尾（**已屏蔽列表之前**）单独给一块「关注项目动态」，回答一个问题——**这段时间它有没有重大更新**。

三种加法（与黑名单对称）：

1. 卡片上的 **☆**（在 × 左边）：同 ×，优先走本地服务一键写入；服务不在时退回复制命令。
2. `python github-daily\scripts\run_daily.py --watch owner/name`
3. 直接告诉我「关注 xxx」。

### 每条关注动态包含什么

从上到下四层，先解决「这名字是啥」再谈更新：

| 行 | 内容 | 来源 |
| --- | --- | --- |
| 项目名 + 胶囊 | 上次上榜、星数变化、提交数、最近推送、最新版本 | 本地快照 + GitHub API |
| **是什么** | 一句话说明这个项目做什么、给谁用 | `annotations.json` 的 `intro`；没有注解时退回 GitHub 仓库简介（截 140 字） |
| 建议 | 这段时间有没有重大更新、值不值得看 | `watchlist.json` 的 `note` |
| 这段时间更新 | 新版本具体改了什么（2–3 句） | `watchlist.json` 的 `changes`；缺失时退回版本说明摘录 |

### 更新事实从哪来

脚本只对**当天在榜**的关注项目取两类事实：

| 来源 | 指标 |
| --- | --- |
| 本地历史快照（不联网） | 上次上榜日期、距今天数、期间星数变化 |
| GitHub API（失败可降级） | 最近推送时间、自上次上榜以来的提交数与前 15 条标题、最新 release（含版本说明正文）、是否归档、issue 数 |

API 优先用环境变量 `GITHUB_TOKEN` / `GH_TOKEN`；没设的时候自动读本目录下 `<项目>/.github-token-write.txt`（gitignore）里的 token。都没有就退回匿名额度（60 次/小时），撞限流时区块里标「更新详情获取失败」，仍显示本地事实。同一份数据当天重渲染直接读 `watch_facts.json` 缓存，不重复调用。

### 建议说明与「这段时间更新了什么」

事实由脚本给，**判断由 Agent 写**：`watchlist.json` 里每个仓库有两个字段：

```json
{"repos": {"mvanhorn/last30days-skill": {
  "since": "2026-11-17",
  "note": "3 天涨 1,915 星、22 次提交，版本从 v4.3.2 跳到 v4.6.0；有实质迭代，值得看版本说明。",
  "note_date": "2026-11-23",
  "changes": "v4.6.0 补齐了 TikTok 和 Instagram 的评论抓取：只对报告里保留下来的帖子花评论额度……",
  "changes_date": "2026-11-23"
}}}
```

- `note`（1–2 句）：有没有重大更新、值不值得看
- `changes`（2–3 句）：**这段时间到底改了什么**，风格与豆腐块的简介一致；只在窗口内确实发了新版本时才写
- 日期字段不是当天时，报告里会标「（写于 X，今日未复核）」

没写本期 `changes` 时，只有**本次核实到、且晚于上次基线的正式新版本**才从版本说明正文挑最多 3 条要点作为摘录；安装步骤、往期说明、同一版本的反复出现和只涨星都不算更新证据。细则见下文 R3。

未填写时区块显示「建议待补」并打印待补清单，补完跑 `--no-fetch` 即可刷新。

卡片上带蓝色「已关注」徽标；板块内顺序是：**卡片 → 关注动态 → 已屏蔽列表**。

## 名单同步（跨设备）

旧版复制“屏蔽：… / 关注：…”纯文本清单的方式已由带基线的第 2 版 JSON 同步包取代。页面嵌入的 `window.__GD_LISTS__` 包含 `revision`、当前名单基线与未解决冲突；点「一键复制同步」得到 `base`（页面基线）和 `desired`（含本页待同步操作）的同步包。把它保存成文件，在接收设备上先 `--sync-preview sync.json` 查看安全项与冲突，再 `--sync-apply sync.json` 只应用安全的三方合并项。旧包不会静默覆盖本机较新的不同选择；冲突要逐项明确操作，详见下文 R1。

## R0–R3：可信交付、可撤销名单与有证据的更新（2026-12-24）

这一版先修“源数据、展示结果、交付状态”混在一起的问题，再把名单操作做成
可撤销、可跨设备合并的状态机，最后落实 R2 候选补位试验和 R3 证据分级。
以下行为以本目录运行代码为准。

### R0 原始榜校验与两种“零卡片”

- 抓取后、计算差异和任何写盘之前，先校验**原始**日/周/月三榜：缺榜、空榜、
  仓库标识缺失或无效、同榜重复都会整批拒绝（退出码 3）。这时只更新
  `data/run_status.json` 的失败尝试，`last_raw.json`、快照、差异、统计和 HTML
  全部保持上一份有效版本。恢复后不会把整榜误报成新增/重回。
- 原始三榜完整，只是被名单过滤成零张卡片，是**正常成功交付**。页面会写
  “今日已全部处理”，并列出原榜数 = 已屏蔽 + 已关注 + 剩余 0；原始统计照常计入。
- 拓展发现失败会在页面上明确写“本次未取得”，没有沿用旧缓存的条目；接口报错
  与“条目都被过滤”是不同提示。交付状态在 `data/run_status.json`，区分
  `workspace_only` 与 `published`。

### R1 唯一名单状态与离线补同步

- `data/list_state.json` 是权威状态（`normal / watch / block`，另可暂时标记
  `conflict`）。`blacklist.json`、`watchlist.json` 仍是同步写出的兼容视图；
  助手直接写进 `watchlist.json` 的 `note/changes` 等备注会在读取时合回。
- 页面、命令行、同步包都调用 `scripts/state_store.py` 的同一个状态转换，不再
  分别向两份名单追加。关注转屏蔽会保留原备注并给撤销标识；取消关注/解除屏蔽、
  旧同步包冲突和旧名单交集都不会静默覆盖。旧的 `watchlist` 与 `blacklist`
  同时含某仓库时，先列为 `conflict`，用 `--resolve-conflict` 逐项选择。
- 本地服务 v2 的写入、页面重绘、临时离线操作分开报告。写入先原子落盘，再由
  合并协调器重绘；忙时新操作继续保存，当前轮结束后用最新名单补绘一次，HTTP
  请求等到对应 revision 的页面出来才返回。重绘失败会明确说“已写盘、页面未更新”。
- 新增/更新的命令：

```bash
python github-daily/scripts/run_daily.py --undo-last
python github-daily/scripts/run_daily.py --list-conflicts
python github-daily/scripts/run_daily.py --resolve-conflict owner/name watch   # 或 block / normal
python github-daily/scripts/run_daily.py --sync-preview sync.json   # 只读预览
python github-daily/scripts/run_daily.py --sync-apply sync.json     # 只应用安全项
```

- 页面的“一键复制同步”现在复制带 `base` 基线、`desired` 目标与 `revision`
  的第 2 版 JSON 同步包；另存文件后，在另一设备先预览再应用。旧包尝试改某个
  本机已改成不同状态的仓库时会列为冲突，**不会覆盖**；需要先用 `--watch` /
  `--block` / `--unwatch` / `--unblock` 明确选择。同步包不含备注正文或凭证。
- 服务不可用时页面把操作放进本浏览器待同步区（localStorage），状态栏明确写
  “仅暂存，尚未写入日报名单”，可复制对应命令或点“确认写入待同步操作”。
  恢复写入时逐项核对离线点击看到的状态；磁盘已被别的操作改过的项报冲突并
  保留本机选择。纯外链条目仍按 URL 进入 `muted_links.json`，不伪装成仓库。
- 页面改用同一来源的 `server_port`，修改本地服务端口后按钮请求仍指向正确端口，
  不再写死 8765。**旧版本地服务进程不会热加载新代码，本次升级后需手动重启一次**
  （`python github-daily/scripts/local_server.py`）；以后生成日报会按新版本自动拉起。

### R2 拓展候选补位试验（默认关闭）

- 只影响“新项目速报、求贡献榜、HelloGitHub”三栏选哪些条目：保留本次接口已经
  返回的候选，在屏蔽、关注和重复过滤之后，从同批候选中补位；近期 5 个成功
  发布日内展示过的仓库后置。每栏最多 5 条，不够就少放，三榜与关注区顺序不变。
- **不翻页、不新增 API 调用**。对照（旧版）与试验（补位）用同批候选离线各算
  一遍，计数写入 `exposure_history.json`，只看最终实际展示，不把后台扫描过或
  按钮重绘当作曝光。首次成功写出当日日报才记录一次，同日重绘/重跑不覆盖。
- 开关存在 `settings.json`，缺省 `false`；环境变量 `GITHUB_DAILY_R2_REFILL=1/0`
  可临时覆盖。切换后需重绘才在页面上生效：

```bash
python github-daily/scripts/run_daily.py --r2-refill status
python github-daily/scripts/run_daily.py --r2-refill on
python github-daily/scripts/run_daily.py --no-fetch     # 让当前页切到试验组
python github-daily/scripts/run_daily.py --r2-report    # 最近10个发布日本地汇总
python github-daily/scripts/run_daily.py --r2-refill off
```

### R3 只讲有证据的变化

- `watch_facts.json`（schema 3，按日期与抓取批次绑定）分别记录：上次上三榜、
  上次在任一模块出现、上次成功核实事实的时间。API 的元数据、最新正式 Release、
  自上次成功核实以来的提交三者完整才标“已核实”；任一关键来源失败标“本次未核实”，
  并保留旧的 `last_success_check` 基线，不会声称“没有变化”。
- 只有“本期核实到新版本或新提交 + `changes_date` 是本期”的手写更新说明才显示为
  “这段时间更新”；往期 `changes` 不再展示、不再排在关注区最前。缺手写说明时，
  只有本次核实到的新版本才从版本说明提取要点，安装/快速开始/致谢等章节跳过。
  只有星数变化、同一 `release.id` 重复出现，都不算更新证据。首次建立基线也不
  用来声称“上次以后有变化”。
- 日报真正写出后才更新 `data/watch_state.json` 并推进成功核实基线；缺当天建议、
  有变化但缺更新说明、本次未核实会进入待复核并打印在交付回报里。助手补写
  `note/note_date`、`changes/changes_date` 后跑 `--no-fetch` 即可清除对应待办。
  纯拓展项目也曾出现过的，同样有准确的上次展示时间；取消关注后停止记忆。

### 隔离自测

```bash
python -X utf8 github-daily\tests\selftest_r0123.py
```

测试只复制源码到临时目录、使用合成快照/假 API/临时端口，覆盖空榜恢复、
有效全过滤、状态机与同步合并、本地 HTTP 并发写入和失败重绘、R2 A/B 计数、
R3 证据分级与补写闭环。不会读写本目录的 `data/` 或凭证。

## 差异是怎么算的

对比对象是 `data/last_raw.json`（上一次运行），不是「昨天」——所以同一天跑两次也能看出盘中变化。

按 今日 / 本周 / 本月 三张榜分别输出四类变化：

| 类型 | 判定 |
| --- | --- |
| 首次进榜 | 本次有、上次没有，且**历史上从未上过任何一张榜** |
| 重回榜 | 本次有、上次没有，但以前上过（掉过又回来） |
| 掉榜 | 上次有、本次没有 |
| 排名变化 | 两期都在榜，名次差值 ≠ 0（↑ 上升 / ↓ 下降） |
| 星数变化 | 两期都在榜，总星数差值 ≠ 0 |

另存「待补注解」清单。差异会写进两处：`data/diff/<日期>.md`（纯文本，适合贴消息）和日报 HTML 顶部的「与上次的差异」区块。

**差异区块是可折叠的**：今日/本周/本月各占一行摘要（仓库数 + 首次/重回/掉榜/排名变动计数），点一下展开缩进的明细列表。用原生 `<details>` 实现，不依赖 JS，离线可用；默认全部收起，避免一进页面就是一长条。

## 拓展发现（星数之外）

日报末尾有一块「拓展发现」，8 个模块各自独立取数，任何一个源挂了只影响自己那一格，报告里标「暂时取不到」。

| 模块 | 数据源 | 口径 | 为什么加 |
| --- | --- | --- | --- |
| 新项目速报 | GitHub 搜索 API | `created:>近30天 stars:>500`，按星排序 | Trending 只会给你已经很热的项目，这个能捞到刚冒头的 |
| 求贡献榜 | GitHub 搜索 API | `help-wanted-issues:>20 stars:>1000` | 想找项目练手时直接可用；已归档的会被剔除 |
| PyPI 下载量 | PyPI JSON + pypistats | 今日榜里的 Python 项目，**只有 PyPI 元数据里 GitHub 链接指回本仓库才算数** | 星数不等于有人装 |
| npm 下载量 | npm registry + api.npmjs.org | 今日榜里的 JS/TS 项目，同样只认 `repository` 指回本仓库的包 | 前端项目的真实安装量 |
| Hacker News | Algolia HN API | `Show HN`，近 3 天、60 分以上 | 比 GitHub 早半天到一天 |
| Lobsters | `lobste.rs/hottest.json` | 按分数 | 技术向、噪声少 |
| Product Hunt | 官方 Atom feed | 最新 5 条 | 产品化程度高的项目 |
| HelloGitHub | 官方 v1 API | 精选页第一页 | 中文编辑推荐，常有冷门好货 |

### 和三榜一致的卡片

拓展发现里的条目也是豆腐块：第一行项目名/标题，第二行模块标签 + 星数/分数 + ☆ / ×，下面是简介。

- **能认出 GitHub 仓库的条目**（新项目、求贡献、PyPI、HelloGitHub，以及 HN/Lobsters 里链接指向 GitHub 的帖子）都带 ☆ / ×，行为和三榜完全一样：× 写进黑名单（下次抓取时该模块就不再出现，渲染时还会二次过滤，点完立刻消失），☆ 写进关注名单。
- **纯外链条目**（HN 文章、Lobsters 讨论、Product Hunt 新品）没有 ☆（关注要有仓库才能追踪更新），但有 **× 隐藏**：
  点一下写进 `data/muted_links.json`，当天重渲染和后续抓取都会跳过这条；服务没起时只在本页隐藏（记在 localStorage），刷新可能回来。
  想恢复：删掉 `muted_links.json` 里对应的链接即可。
- **已关注的条目不会留在模块里**：它会被挪到页面最后的「关注项目动态」，模块里剩下的就是「还没关注、值得看一眼」的东西。
- **中文说明**：拓展发现里的仓库卡片和三榜一样，显示 `annotations.json` 里的中文 intro + 2 个标签；注解没写上时退回原始英文描述并标「（原文，待补中文）」。所以每日任务的「待补注解」清单现在也包括拓展发现里的仓库。
- **社区条目**（HN / Lobsters / Product Hunt）的中文说明写在 `data/community_notes.json`，按 URL 索引，每天由助手补写；没写的时候卡片只显示原标题，不会编造中文。

每个模块最多 5 条，卡片竖排；模块本身仍是两列网格。

几个刻意的取舍：

- **PyPI 严查归属**：按仓库名匹配会撞车（`anthropics/skills` 会命中无关的 `skills` 包），所以只认元数据里 `project_urls` / `home_page` 指回本仓库的包；一条都核实不到时，报告里直说「今日 8 个 Python 项目没有一个能核实到归属」。
- **缓存按抓取批次失效**：`discover.json` 除了日期还记 `snap_fetched_at`，当天重跑抓取后会刷新，不会拿旧批次的数据凑数。
- **Product Hunt / HelloGitHub 用的是非官方接口**（Atom feed 与 v1 API），随时可能变；失败会降级成「暂时取不到」，不影响其它模块。

## 关注项目动态（统一在末尾）

三个榜单和七个拓展模块里**已关注的项目不再显示卡片**，统一挪到页面最后的「关注项目动态」：

- 列表形式和以前一样：项目名 + 胶囊（上次上榜 / 星数变化 / 提交数 / 最近推送 / 最新版本）+ 是什么 + 建议 + 这段时间更新
- 每条上方多一行「出现在：日榜 · 月榜 · PyPI」——今天它上过哪几个模块，多个并列显示
- 排序：**有「这段时间更新」的排在前面**；同组内按出现的模块数从多到少
- 只出现在拓展发现、从没上过三榜的，胶囊会写「还没上过三榜」，而不是误报成「首次上榜」
- 榜单标题里会标注 `另有 N 个已关注 → 见末尾`，点一下跳到该区块

## 累计进榜统计

`data/stats.csv`（对外同步到输出目录的 `进榜统计.csv`）记录每个仓库累计进过多少次榜：

| 列 | 含义 |
| --- | --- |
| 仓库 | `owner/name` |
| 日榜次数 / 周榜次数 / 月榜次数 | 分别在三张榜里出现过多少**天** |
| 合计 | 三项之和 |
| 首见日期 / 最近日期 | 第一次、最后一次上榜的日期 |
| 语言 / 链接 | 最近一次抓到的语言和仓库地址 |
| 已屏蔽 | 该仓库是否在黑名单里（仅标记，历史计数照常保留） |

口径说明：

- **按天去重**：同一天跑多次（比如补注解后重渲染）只算一天；统计源是 `data/snapshots/*.json` 与 `data/last_raw.json` 的全部历史。
- **含本次**：当天这次抓取已经计入，所以「日榜次数」至少为 1 的仓库就是今天在榜的。
- 编码 `utf-8-sig`，Excel 双击打开不乱码；按「合计」降序排列。

每张卡片会显示 `上榜 日N · 周N · 月N`；本次进榜的卡片另加标记——**历史上从未出现过**才标绿色「新进榜」，以前上过、这次回来的标琥珀色「重回榜」。所以「掉榜几天后又回来」不会被误报成新项目。

## 日报输出位置

每次运行会把成品 HTML 与统计表复制一份到输出目录（默认 `~/Desktop/日报/github`，可用 `--outdir` 或环境变量 `GITHUB_DAILY_OUTDIR` 覆盖）：

```
<输出目录>/<日期>.html         # 例：2026-11-16.html
<输出目录>/进榜统计.csv         # 累计统计表（每次覆盖为最新）
```

- 文件名就是抓取当天日期（`YYYY-MM-DD`），按名排序即时间顺序
- 工作区里同时保留 `data/reports/<日期>.html`、`data/latest.html` 和 `data/stats.csv`
- 写入该目录失败时不会中断任务，只降级为「仅工作区副本」并打印警告
- 想换目录：改 `scripts/run_daily.py` 顶部 `DEFAULT_OUTDIR`，或用环境变量 `GITHUB_DAILY_OUTDIR`，或加 `--outdir <路径>`

## 定时任务

- 位置：会话级定时提醒（DSH 的 schedule 机制）
- 规则：`0 8 * * 1-5`，`Asia/Shanghai`，即**工作日 08:00**
- 行为：到点后自动执行上面的第 1 条命令；若有待补注解，按 SKILL.md 的规矩补写后跑第 2 条；然后把差异、日报路径、注解处理情况回复到对话里

查看 / 改时间 / 暂停：

```text
schedule_list                                  # 看当前提醒
schedule_update(id=..., cron={expression, time_zone})   # 改时间
schedule_delete(id=...)                        # 取消
```

注意：这是宿主侧的定时器，DSH 没运行时会漏掉当次，下次启动补跑最近一次（不会连补多次）。如果希望完全脱离 GUI 由 Windows 计划任务驱动，可以把 `run_daily.py` 包一层 `schtasks`，但注解那一步需要 Agent 参与，纯脚本只能复用已有注解、新仓库会落在「待补」。

## 已知取舍

- **注解缓存只增不减**：历史上写过的仓库永远命中，不会重复花钱写。仓库改名/换了定位时需要手动改 `data/annotations.json`。
- **新进榜仓库当天会先显示「待补注解」**：定时任务会现场补齐，然后再重建一次；手工跑时需要自己补。
- **抓取失败不动基线**：网络失败直接报错退出，`last_raw.json` 和上次日报保持原样，不会用空数据污染对比基线。
- **url 修正在本层做**：skill 的 `fetch_trending.py` 仍会产出 `https://github.com/trending/x/y` 这类错误链接，`run_daily.py` 抓到后统一改写成 `https://github.com/x/y`，不改 skill 源文件。

## 测试

```bash
python github-daily\tests\selftest_diff.py      # 差异算法（8 项）
python github-daily\tests\selftest_output.py    # 在完整交付副本上做结构/注解/排序等自检
python -X utf8 github-daily\tests\selftest_r0123.py  # R0–R3 隔离回归；只用合成数据
```

`selftest_output.py` 默认读取当前目录下的 `github-daily/data`，应在完整交付数据上运行；
想在不碰真实名单/日报的情况下验证，可把源码和合成数据放进临时目录后在那个目录运行。
`selftest_r0123.py` 会自行创建临时副本，只复制源码、不读本目录的 `data/` 或凭证。
