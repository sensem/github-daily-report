# github-daily-report

把 GitHub Trending 日榜、周榜、月榜整理成中文 HTML 日报。个人版对比上次成功抓取的榜单，展示关注动态和 8 个拓展来源。分享版只保留公开三榜。

## 快速开始（单目录）

使用独立数据仓库的任务请先看 [DSH 双库运行](#dsh-双库运行) 和[变更记录](CHANGELOG.md)。

在仓库根目录使用 Python 3.10 或更高版本运行以下命令。依赖只需安装一次。

```bash
python -m pip install -r github-daily/requirements.txt
python github-daily/scripts/run_daily.py
```

打开 `github-daily/data/latest.html` 查看个人版。新项目的中文简介、标签和当期导读需要[补写后重绘](github-daily/README.md#中文注解与可选调度)。

| 需要做什么 | 在仓库根目录执行 |
| --- | --- |
| 仅用本地缓存重绘 | `python github-daily/scripts/run_daily.py --offline` |
| 复用原榜，同日允许补采失败的来源 | `python github-daily/scripts/run_daily.py --no-fetch` |
| 查看上一次差异 | `python github-daily/scripts/run_daily.py --only-diff` |

日常生成无需运行回归。修改代码时，可按需选择[测试命令](github-daily/README.md#测试)。

## DSH 双库运行

**已有定时任务先读本节。** 程序、依赖和测试在本仓库的 `github-daily/`。个人配置、名单、历史、中文注解和生成物留在仓库外的独立数据项目。两个目录并列放置，避免嵌套、联接和把数据复制进程序库。[查看本版改动及升级注意事项](CHANGELOG.md)。

1. 保留现有任务与执行时间。先确认待同步操作，停止旧的本机按钮服务，备份原有数据。仅在工作区干净时用 `git pull --ff-only` 更新程序库，安装依赖。上游参考目录 `github-trending-daily/` 不是执行入口。
2. 将任务入口改成公开程序项目的 `scripts/run_daily.py`。在每次调用的同一进程环境中设置 `GITHUB_DAILY_HOME`，值为**含 data/ 的目录**的绝对路径。保留原来明确配置的输出目录。不要使用全局环境变量去绑定多份副本。
3. 先在有历史数据的副本中验收，再更新旧的合并仓库。旧仓库一旦移除脚本，旧的相对路径将无法启动。只需更新已有任务，不要新建第二个同一时段的任务。

以下 PowerShell 示例从本仓库根目录运行，假设相邻的数据目录名为 `personal-state`。按实际位置替换，所有命令用同一 Python 环境。

```powershell
$ErrorActionPreference = 'Stop'
$env:GITHUB_DAILY_HOME = (Resolve-Path -LiteralPath '../personal-state').Path
Set-Location -LiteralPath './github-daily'
python -B -X utf8 scripts/run_daily.py --check-home
if ($LASTEXITCODE -ne 0) { throw '数据目录检查失败，已停止' }
python -B -X utf8 scripts/run_daily.py --require-home
if ($LASTEXITCODE -ne 0) { throw '日报生成失败，检查本次状态' }
```

- `--check-home` 是只读检查。分别核对输出的 `data`、`outdir`、`instance` 和 `port`。`--require-home` 可避免调度器遗失变量后误用空名单。无此变量的普通单目录用法仍然受支持。
- 当期摘要和中文注解写入数据项目的 `data/`。按[注解步骤](github-daily/README.md#中文注解与可选调度)补写后，在同一环境执行 `python -B -X utf8 scripts/run_daily.py --require-home --offline`。仅在当天需要补采时使用 `--no-fetch`。
- 在同一环境执行 `python -B -X utf8 tests/selftest_output.py` 验收成品。它只检查现有成品，无需每天跑开发回归。检查 `data/run_status.json` 的本次 `last_attempt.result` 为 `success`、`data_at` 对应本次抓取，且 `last_success.stage` 为 `published`、`outputs.outdir_ok` 为真。`workspace_only` 表示外部目录未更新，不能把旧文件当作本期成品。
- 不要在调度过程中自动提交程序库，也不要在公开仓库粘贴个人 HTML、名单、运行日志或同步包。确需分享时仅用本次生成的 `.share.html`。

## 目录

```
github-daily/                         本项目主体
├── render/                           渲染层（上游脚本的分支，可自由改）
│   ├── fetch_trending.py               抓取日/周/月榜
│   ├── build_report.py                 版面：卡片、黑名单折叠、关注动态、差异、名单同步
│   └── assets/report_template.html     版式与全部 CSS/JS
├── scripts/run_daily.py              编排：校验 → 抓取 → 派生 → 渲染 → 状态交付
├── scripts/state_store.py            唯一名单状态机、撤销、旧冲突与三方同步
├── scripts/local_server.py           本地按钮服务 v3，同源交互、合并重绘、离线补同步
├── scripts/publication.py            副本隔离、文件提交和中断恢复
├── scripts/discover.py               拓展发现：8 个信息源（可单独跑）
├── scripts/candidate_trial.py        R2 候选补位试验与曝光计数（默认关闭）
├── scripts/watch_tracking.py         R3 更新证据的时间基线与待复核队列
├── tests/                            差异自测、交付自检、R0–R3 隔离回归
├── vendor/bs4/                       三榜抓取与自检使用的精简 HTML 解析器
└── requirements.txt
github-trending-daily/                上游原始副本（只作参考，运行时不读）
```

## 输出与升级

默认输出目录为 `~/Desktop/日报/github/<项目目录名>-<实例标识前8位>`，可用 `--outdir` 或 `GITHUB_DAILY_OUTDIR` 指定独立目录。双库模式按数据根目录分配实例、默认端口和输出目录。程序拒绝覆盖其他实例的日报。

- 个人版位于 `github-daily/data/latest.html` 及输出目录的 `<日期>.html`。点击「打开本机交互页」可直接保存选择。文件页操作需要在交互页核对并确认。
- 对外只分享新生成的 `<日期>.share.html`，工作区副本位于 `github-daily/data/share/<日期>.html`。其中只保留公开三榜。历史 HTML 可能内嵌完整个人名单，升级不会自动重写它们。
- 生成失败保留上次成功基线。跨日重绘沿用抓取日。同日 `--no-fetch` 仍可联网补核，完全离线请使用 `--offline`。两个开关都会写入成品。
- 已关注仓库的备注通过 `python github-daily/scripts/run_daily.py --offline --update-watch demo/tool --note "本期建议" --note-date 2026-11-23` 保存，请替换示例仓库、内容与日期。避免直接改写名单文件。命令行使用 `owner/name`，完整网址会被拒绝。
- 升级后请重启本机服务并打开新版日报。若名单写入成功但页面过期，可点“离线重绘”恢复。交互页重绘会核对最近的输出目录及其归属。

## R0–R3：可信交付、名单状态与有证据的更新

- **R0 分层**：写盘前校验原始三榜，缺榜 / 空榜 / 无效标识整批拒绝并保留上一份有效基线；
  原榜完整但名单过滤后为零是正常成功交付，会显示“已屏蔽 + 已关注 + 剩余”的去向。
  提交前会核对模板、三榜、抓取时间和分享版，异常时保留上一次成品。
  逐榜核对候选行和仓库标题，拒绝部分解析。合并同日各成功批次，按仓库和榜单分别去重，日内掉榜后重回仍保留早先记录。
  拓展源失败明确标出，不沿用旧缓存。交付状态单独写入 `run_status.json`。
- **R1 唯一状态机**：页面、CLI、同步包统一操作 `normal / watch / block`，不再分别追加两份
  名单。关注转屏蔽保留原备注。若操作后又改过备注或更新说明，撤销会保留新内容并提示冲突。
  离线选择经浏览器写入并回读后才标为已暂存，恢复后需确认同步。暂存失败时可重试或在页尾复制命令。
  旧冲突需逐项选择。首次导入使用完整快照，增量同步使用双方确认过的基线。应用时逐项校验版本。
  同仓库的连续点击按顺序处理，大小写别名和分批同步的暂存操作沿用已确认的前项版本。
  接收端记录每个仓库的已见版本。恢复备份后，若共同基线无法核实，保留本机修改并提示冲突。
  三份名单文件一起提交。中断后自动恢复，个人状态读不出来时停止相关写入并报告文件名。
- **R2 候选补位试验**默认关闭。每栏最多 5 条，优先展示近期未出现过的候选。
  `exposure_history.json` 保留当日首发，同日后续有效展示写入 `exposure_latest.json`。
  `--r2-report` 每天只取最后一次八个来源都成功的展示。使用 `--r2-refill on|off|status` 切换或查询。
- **R3 只讲有证据的变化**：分开记录上次上三榜、上次出现、上次成功核实；关键事实来源
  不完整时标“本次未核实”，不推进核实成功时间。旧版 `changes`、安装步骤、只涨星和
  重复版本不算新更新；缺本期说明或待复核会打印，补写并重渲染后清除。
  提交每轮最多核实 5 页。未查完时显示下限并保存页码，下次沿用原时间窗口继续核实。
  续查中看到的较新版本会保留，等核实窗口覆盖其发布时间后再提示。
  首次离线关注保留精确观测时间，同日复用原榜也能补查。已撤回版本只保留历史说明。
  交付自检按三榜和拓展来源核对关注区，名单当天没有命中时允许省略。

完整命令、状态文件、验收与限制见 [github-daily/README.md](github-daily/README.md)。
`selftest_r0123.py` 的 87 项断言只使用临时目录、合成快照与假 API，不读写本机个人数据。

## 拓展发现（星数之外）

日报末尾的「拓展发现」由 `scripts/discover.py` 取数，`run_daily.py` 默认会调它，也可以单独跑：

```bash
cd github-daily
python scripts/discover.py --retry-failed  # 只补采当天同一批次的失败来源及不完整的旧候选
python scripts/discover.py --out data/discover.json --force
```

| 模块 | 数据源 | 口径 |
| --- | --- | --- |
| 新项目速报 | GitHub 搜索 API | 近 30 天新建、500 星以上 |
| 求贡献榜 | GitHub 搜索 API | help-wanted issue 多、1000 星以上，已归档的剔除 |
| PyPI 下载量 | PyPI JSON + pypistats | 只认元数据里 GitHub 链接指回本仓库的包 |
| npm 下载量 | npm registry API | 同上，只认 `repository` 指回本仓库的包 |
| Hacker News | Algolia HN API | 近 3 天的 Show HN，60 分以上 |
| Lobsters | `lobste.rs/hottest.json` | 按分数 |
| Product Hunt | 官方 Atom feed | 最新 5 条 |
| HelloGitHub | 官方 v1 API | 精选页第一页 |

同日 `--no-fetch` 会自动补采失败来源。候选保存在个人名单过滤之前，解除屏蔽后可从同批候选重新展示。
单个来源失败时，对应模块会标明「暂时取不到」，其余模块仍可展示。
能认出 GitHub 仓库的条目照旧带 ☆ / ×（进关注名单 / 黑名单）。纯外链条目只有 ×。
本机交互页会保存隐藏选择，可在页尾逐条取消隐藏。离线文件只在当前页隐藏，刷新即可恢复。
已关注的项目不留在模块里，统一挪到页面末尾的「关注项目动态」。

## 相对上游改了什么

| 项 | 上游 | 本仓库 |
| --- | --- | --- |
| 仓库链接 | `BASE + href` 拼成 `github.com/trending/o/r`（404） | 源头拼 `github.com/o/r` |
| 星数解析 | 只认 `1,234` | 支持 `1.2k / 3.4m` |
| 卡片版式 | 项目名与语言同一行 | 名字独占第一行，第二行放徽标/语言/☆ × |
| 期星口径 | 固定 GitHub 的今日/本周/本月 | 日榜用本地快照算「近N日 +X」，周/月榜保持 GitHub 口径 |
| 文案转义 | intro / takeaway / lead 原样插入 | 统一 `html.escape` |
| 页面组装 | 只有卡片与板块 | 追加黑名单折叠、关注项目动态、差异区块、名单同步区块 |

## 隐私

- 仓库**不含**运行期数据：`github-daily/data/`（抓取快照、个人名单、备注、注解、曝光/核实状态、报表）、`*.log`、锁与 token 文件均已 gitignore
- 所有凭证只从环境变量或本地 gitignore 的 token 文件读取，不落库
- 本地按钮服务只绑定 `127.0.0.1`，动作白名单为 watch / block / unwatch / unblock / resolve / undo 及外链 mute，仓库名做格式校验

## 许可证与来源

**本仓库分两部分，许可不同：**

| 部分 | 许可 |
| --- | --- |
| `github-daily/` 中除 `render/` 外的内容（编排、测试、服务、文档） | **Apache License 2.0**，见 [LICENSE](LICENSE) |
| `github-daily/render/`（上游脚本的修改版）与 `github-trending-daily/`（上游原样） | **不在本项目的 Apache-2.0 范围内** |

后两者来自 [zhuweijun1003-source/zhuwj-skills](https://github.com/zhuweijun1003-source/zhuwj-skills)
的 `github-trending-daily` 目录，上游仓库未附 LICENSE（默认保留所有权利）。
`github-trending-daily/` 未做任何改动；`github-daily/render/` 是在其基础上的修改版，
仅作学习与研究引用，如需再分发请先取得原作者授权。第三方归属说明见 [NOTICE](NOTICE)。

```
Copyright 2026 sensem

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0
```
