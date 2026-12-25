# github-daily-report

把 GitHub Trending（日 / 周 / 月榜）抓下来，渲染成一份说人话的中文 HTML 日报，
并加了一层「每日任务」：差异对比、累计进榜统计、互斥的关注 / 屏蔽状态、可撤销的本地按钮与跨设备同步。
日报末尾还有一块「拓展发现」，从 GitHub 之外补 8 个信息源（新项目、求贡献、PyPI/npm 下载量、
Hacker News、Lobsters、Product Hunt、HelloGitHub），任何一个源挂了只影响自己那一格。

## 目录

```
github-daily/                         本项目主体
├── render/                           渲染层（上游脚本的分支，可自由改）
│   ├── fetch_trending.py               抓取日/周/月榜
│   ├── build_report.py                 版面：卡片、黑名单折叠、关注动态、差异、名单同步
│   └── assets/report_template.html     版式与全部 CSS/JS
├── scripts/run_daily.py              编排：校验 → 抓取 → 派生 → 渲染 → 状态交付
├── scripts/state_store.py            唯一名单状态机、撤销、旧冲突与三方同步
├── scripts/local_server.py           本地按钮服务 v2：落盘、合并重绘、离线补同步
├── scripts/discover.py               拓展发现：8 个信息源（可单独跑）
├── scripts/candidate_trial.py        R2 候选补位试验与曝光计数（默认关闭）
├── scripts/watch_tracking.py         R3 更新证据的时间基线与待复核队列
├── tests/                            差异自测、交付自检、R0–R3 隔离回归
├── vendor/bs4/                       无外网环境下的极简解析替身
└── requirements.txt
github-trending-daily/                上游原始副本（只作参考，运行时不读）
```

## 快速开始

```bash
python -m pip install -r github-daily/requirements.txt
python github-daily/scripts/run_daily.py            # 抓取 + 渲染 + 差异
python github-daily/scripts/run_daily.py --no-fetch # 补完注解后重渲染
python github-daily/scripts/run_daily.py --only-diff
python -X utf8 github-daily/tests/selftest_r0123.py # 只用合成数据和临时目录
```

产物：`github-daily/data/latest.html`，并复制到 `<输出目录>/<日期>.html`
（默认 `~/Desktop/日报/github`，可用 `--outdir` 或 `GITHUB_DAILY_OUTDIR` 覆盖）。

## R0–R3：可信交付、名单状态与有证据的更新

2026-12-24 的本地开发版已完成并验证：

- **R0 分层**：写盘前校验原始三榜，缺榜 / 空榜 / 无效标识整批拒绝并保留上一份有效基线；
  原榜完整但名单过滤后为零是正常成功交付，会显示“已屏蔽 + 已关注 + 剩余”的去向。
  拓展源失败明确标出，不沿用旧缓存。交付状态单独写入 `run_status.json`。
- **R1 唯一状态机**：页面、CLI、同步包统一操作 `normal / watch / block`，不再分别追加两份
  名单。关注转屏蔽保留原备注并可撤销；旧冲突先列出、逐项选择，绝不静默清理。页面离线
  操作只暂存浏览器并明确说明尚未写入，恢复后确认同步；同步包带基线，冲突不会覆盖新选择。
- **R2 候选补位试验**：默认关闭。不新增 API 请求，在已取回的候选经过屏蔽、关注和重复
  过滤后补位，每栏最多 5 条；近期成功发布日展示过的后置。`exposure_history.json` 只记录
  最终实际展示及本地 A/B 计数，同日重绘不重复。开关：`--r2-refill on|off|status`，
  汇总：`--r2-report`。
- **R3 只讲有证据的变化**：分开记录上次上三榜、上次出现、上次成功核实；关键事实来源
  不完整时标“本次未核实”，不推进核实成功时间。旧版 `changes`、安装步骤、只涨星和
  重复版本不算新更新；缺本期说明或待复核会打印，补写并重渲染后清除。

完整命令、状态文件、验收与限制见 [github-daily/README.md](github-daily/README.md)。
`selftest_r0123.py` 的 87 项断言只使用临时目录、合成快照与假 API，不读写本机个人数据。

## 拓展发现（星数之外）

日报末尾的「拓展发现」由 `scripts/discover.py` 取数，`run_daily.py` 默认会调它，也可以单独跑：

```bash
python github-daily/scripts/discover.py --out github-daily/data/discover.json [--force]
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

设计上刻意做了三件事：任何一个源失败只把该模块标成「暂时取不到」，不影响其它模块和整份日报；
能认出 GitHub 仓库的条目照旧带 ☆ / ×（进关注名单 / 黑名单），纯外链条目只有 ×（写 `muted_links.json`）；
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
