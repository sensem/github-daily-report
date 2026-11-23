# github-daily-report

把 GitHub Trending（日 / 周 / 月榜）抓下来，渲染成一份说人话的中文 HTML 日报，
并加了一层「每日任务」：差异对比、累计进榜统计、黑名单 / 关注名单、本地按钮服务。

## 目录

```
github-daily/                         本项目主体
├── render/                           渲染层（上游脚本的分支，可自由改）
│   ├── fetch_trending.py               抓取日/周/月榜
│   ├── build_report.py                 版面：卡片、黑名单折叠、关注动态、差异、名单同步
│   └── assets/report_template.html     版式与全部 CSS/JS
├── scripts/run_daily.py              编排：抓取 → 派生数据 → 渲染 → 发布
├── scripts/local_server.py           本地按钮服务（127.0.0.1:8765）
├── tests/                            自检（差异 8 项 / 交付 41 项）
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
```

产物：`github-daily/data/latest.html`，并复制到 `<输出目录>/<日期>.html`
（默认 `~/Desktop/日报/github`，可用 `--outdir` 或 `GITHUB_DAILY_OUTDIR` 覆盖）。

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

- 仓库**不含**运行期数据：`data/`（抓取快照、注解、黑白名单、报表）、`*.log`、token 文件均已 gitignore
- 所有凭证只从环境变量或本地 gitignore 的 token 文件读取，不落库
- 本地按钮服务只绑定 `127.0.0.1`，只接受 block / watch 两个动作，仓库名做格式校验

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
